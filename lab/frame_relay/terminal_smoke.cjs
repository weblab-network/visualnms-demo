// Exercise real device logins from the same screen as a visitor, using a held local demo.
const assert = require('node:assert/strict');
const {execFile} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const {parseArgs, promisify} = require('node:util');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

async function screenContains(panel, expression) {
  const deadline = Date.now() + 12000;
  const rows = panel.locator('.xterm-rows');
  await rows.waitFor();
  while (Date.now() < deadline) {
    const lines = await rows.evaluate(e => [...e.children].map(row => row.textContent).join('\n').replace(/\u00a0/g, ' '));
    if (expression.test(lines)) return;
    await new Promise(resolve => setTimeout(resolve, 80));
  }
  // Screen contents can contain interactive login inputs.
  throw new Error('Expected terminal output matching ' + expression);
}

async function command(page, text) {
  await page.keyboard.type(text);
  await page.keyboard.press('Enter');
}

async function openSession(page, node, protocol, login, mode) {
  const title = protocol === 'ssh' ? 'SSH' : 'Telnet';
  const panel = page.getByRole('dialog', {name: title + ' · ' + node.name, exact:true});
  const details = page.locator('#device-details');
  await page.locator('.device-row[data-id=' + JSON.stringify(node.id) + ']').click();
  const nextSocket = () => page.waitForEvent('websocket', {
    predicate: socket => new URL(socket.url()).pathname === '/visualnms-api/terminal/' + node.id + '/' + protocol,
  });
  let socketReady = nextSocket();
  await details.getByRole('button', {name:title, exact:true}).click();
  if (protocol === 'ssh') {
    await panel.getByLabel('Username').fill(login.username);
    if (node.name === 'R1') {
      await panel.getByLabel('Password').fill(login.password + '-incorrect');
      await panel.getByRole('button', {name:'Connect', exact:true}).click();
      await socketReady;
      await panel.getByText('SSH authentication to the device was denied.', {exact:true}).waitFor();
      assert.equal(await panel.getByLabel('Password').inputValue(), '');
      assert.ok(await panel.getByRole('button', {name:'Keys', exact:true}).isDisabled());
      socketReady = nextSocket();
    }
    await panel.getByLabel('Password').fill(login.password);
    await panel.getByRole('button', {name:'Connect', exact:true}).click();
  }
  const socket = await socketReady;
  await panel.locator('.inband-state').getByText('Connected', {exact:true}).waitFor();
  const input = panel.locator('.xterm-helper-textarea');
  assert.ok(await input.evaluate(e => e === document.activeElement), 'Connected terminal should have focus');
  if (protocol === 'telnet') {
    await screenContains(panel, /(?:login|username):\s*$/im);
    await page.keyboard.type(login.username);
    await page.keyboard.press('Enter');
    await screenContains(panel, /password:\s*$/im);
    await page.keyboard.type(login.password);
    await page.keyboard.press('Enter');
  } else {
    assert.equal(await panel.getByLabel('Password').inputValue(), '');
  }
  const prompt = new RegExp('(?:^|\\n)' + node.name + (mode === 'read-only' ? '>' : '#') + '\\s*$');
  await screenContains(panel, prompt);
  if (mode === 'read-only') await screenContains(panel, /Read-only device CLI/i);
  await command(page, 'configure terminal');
  if (mode === 'read-only') {
    await screenContains(panel, /% Read-only session\. Type \? for available commands\./);
  } else {
    await screenContains(panel, new RegExp('(?:^|\\n)' + node.name + '\\(config\\)#\\s*$'));
    await command(page, 'exit');
  }
  await screenContains(panel, prompt);
  await command(page, 'show version');
  await screenContains(panel, node.kind === 'switch'
    ? /show version[\s\S]*LL2S\s+\S+[\s\S]*Linux Layer 2 Switch/i
    : /show version[\s\S]*FRRouting\s+\d/i);
  if (node.name === 'R7' || node.name === 'Internet') {
    await command(page, 'show bgp ipv4 unicast');
    await screenContains(panel, /198\.18\.0\.53\/32/);
    await screenContains(panel, /10\.89\.1\.0\/24/);
  }
  if (node.name === 'R7') {
    await command(page, 'show interface serial0');
    await screenContains(panel, /Interface serial0 is up/i);
  }
  return {panel, socket};
}

async function closeSession({panel, socket}) {
  const closed = socket.waitForEvent('close');
  await panel.getByRole('button', {name:'Close terminal', exact:true}).click();
  await closed;
  await panel.waitFor({state:'detached'});
}

async function checkDowngrade(page, byName, port, operator, observer) {
  const router = await openSession(page, byName.get('R3'), 'ssh', operator, 'full');
  const marker = 'demo-access-check-' + Date.now().toString(36);
  await command(page, 'configure terminal');
  await screenContains(router.panel, /R3\(config\)#\s*$/);
  await command(page, 'interface lo');
  await screenContains(router.panel, /R3\(config-if\)#\s*$/);
  await command(page, 'description ' + marker);
  await command(page, 'end');
  await screenContains(router.panel, /R3#\s*$/);
  const switchSession = await openSession(page, byName.get('SW2'), 'telnet', operator, 'full');
  const visitor = await openSession(page, byName.get('R3'), 'telnet', observer, 'read-only');
  await Promise.all([
    router.socket.waitForEvent('close', {timeout:60000}),
    switchSession.socket.waitForEvent('close', {timeout:60000}),
    promisify(execFile)('make', ['demo-access', 'MODE=read-only', 'DEMO_PORT=' + port], {
      cwd:path.join(__dirname, '../..'), timeout:60000,
    }),
  ]);
  // The marker was entered on the maintenance terminal. It has never appeared on this visitor terminal.
  await visitor.panel.locator('.xterm-helper-textarea').focus();
  await command(page, 'show interface description');
  await screenContains(visitor.panel, new RegExp('\\blo\\s+[^\\n]*' + marker));
  await closeSession(visitor);
  await router.panel.getByRole('button', {name:'Close terminal', exact:true}).click();
  await switchSession.panel.getByRole('button', {name:'Close terminal', exact:true}).click();
  await page.locator('.device-row[data-id=' + JSON.stringify(byName.get('R3').id) + ']').click();
  await page.locator('#device-details').getByRole('button', {name:'SSH', exact:true}).click();
  const retry = page.getByRole('dialog', {name:'SSH · R3', exact:true});
  await retry.getByLabel('Username').fill(operator.username);
  await retry.getByLabel('Password').fill(operator.password);
  await retry.getByRole('button', {name:'Connect', exact:true}).click();
  await retry.getByText('SSH authentication to the device was denied.', {exact:true}).waitFor();
  console.log('Downgrade ended both maintenance connections, denied a fresh login and preserved the visitor session and R3 loopback description.');
}

async function run() {
  const {values} = parseArgs({options:{
    'all-devices':{type:'boolean'}, 'check-downgrade':{type:'boolean'}, mode:{type:'string'},
  }});
  const mode = values.mode || process.env.DEMO_ACCESS || 'read-only';
  if (!['read-only','full'].includes(mode)) throw new Error('Expected --mode read-only or --mode full.');
  const origin = new URL(process.env.VISUALNMS_URL || 'http://127.0.0.1:18769');
  if (!['localhost','127.0.0.1','[::1]'].includes(origin.hostname) || origin.protocol !== 'http:' ||
      origin.username || origin.password || !origin.port) throw new Error('Use a loopback demo endpoint.');
  const file = process.env.VISUALNMS_DEMO_CREDENTIALS || '/run/visualnms-demo/' + origin.port + '.json';
  assert.equal(fs.statSync(file).mode & 0o077, 0, 'The login file must be private to its owner.');
  const login = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (!login.username || !login.password) throw new Error('The demo owner credential file is incomplete.');
  let observer;
  if (values['check-downgrade']) {
    if (mode !== 'full' || !process.env.VISUALNMS_URL || process.env.VISUALNMS_DEMO_CREDENTIALS) {
      throw new Error('--check-downgrade requires --mode full and VISUALNMS_URL pointing to a disposable local demo.');
    }
    const control = '/run/visualnms-demo/' + origin.port + '.control';
    assert.equal(fs.statSync(control).mode & 0o077, 0, 'The control file must be private to its owner.');
    observer = {username:'observer', password:JSON.parse(fs.readFileSync(control, 'utf8')).credentials.observer};
    if (!observer.password) throw new Error('The demo observer credential is missing.');
  }
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({viewport:{width:1500,height:950}});
    page.setDefaultTimeout(12000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(origin.origin);
    const names = ['R1','R2','R3','R4','R5','R6','SW1','SW2','SW3','SW4'];
    if (process.env.DEMO_TOPOLOGY !== 'classic') names.push('R7', 'Internet');
    await page.waitForFunction(count => document.querySelectorAll('.device-row').length === count, names.length);
    const state = await (await page.request.get(origin.origin + '/api/state')).json();
    assert.equal(state.access.mode, 'production');
    assert.deepEqual(state.nodes.map(n => n.name).sort(), names.sort());
    const byName = new Map(state.nodes.map(node => [node.name, node]));
    for (const node of state.nodes) {
      assert.deepEqual([...node.accessProtocols].sort(), ['ssh','telnet']);
      assert.ok(!Object.hasOwn(node, 'consoleId'));
    }
    // The five PCs are customer attachments; the management observer also has no management session.
    await page.locator('#show-logical').check();
    const pc = page.locator('g.node.attachment[aria-label^="VPS"]');
    await pc.press('Enter');
    assert.equal(await page.locator('#device-details .console-link').count(), 0);
    const unavailable = await page.request.get(origin.origin + '/visualnms-api/terminal/127.0.0.1/ssh',
                                                {headers:{Origin:origin.origin}});
    assert.equal(unavailable.status(), 404);
    const targets = values['all-devices'] ? [...byName.keys()].sort() : ['R1','SW1'];
    for (const name of targets) {
      for (const protocol of ['ssh', 'telnet']) {
        const session = await openSession(page, byName.get(name), protocol, login, mode);
        await closeSession(session);
        console.log(protocol + ' ' + name + ' · ' + mode + ' access and CLI version verified, session closed.');
      }
    }
    if (observer) await checkDowngrade(page, byName, origin.port, login, observer);
    assert.deepEqual(errors, []);
  } catch (error) {
    let message = String(error.message).split(login.password).join('[redacted]');
    if (observer) message = message.split(observer.password).join('[redacted]');
    throw new Error(message);
  } finally {
    await browser.close();
  }
}

run().catch(error => {console.error(error.message); process.exitCode = 1;});
