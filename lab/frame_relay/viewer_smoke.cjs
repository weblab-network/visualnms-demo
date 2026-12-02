// Run against a held full campus fixture. This test only reads discovery and UI state.
const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

(async () => {
  const base = process.env.VISUALNMS_URL || 'http://127.0.0.1:18769';
  const isp = process.env.DEMO_TOPOLOGY !== 'classic';
  const baseCount = isp ? '12 devices · 16 links' : '10 devices · 14 links';
  const classicCount = isp ? '26 map objects · 30 connections' : '24 map objects · 28 connections';
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1500, height:950}});
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.goto(base);
    await page.waitForFunction(count => document.querySelector('#inventory-count')?.textContent === count, baseCount);
    const state = await (await page.request.get(base + '/api/state')).json();
    assert.equal(state.phase, 'monitoring');
    const byName = Object.fromEntries(state.nodes.map(n => [n.name, n]));
    for (const name of ['R1', 'R2', 'R3']) {
      const wan = byName[name].frameRelay;
      assert.equal(wan.lmi.state, 'up');
      assert.equal(wan.lmi.interface, 'serial0');
      assert.equal(Object.values(wan.pvcs).filter(p => p.state === 'active').length, 2);
    }
    if (isp) {
      const serial = state.links.find(l => [l.a, l.b].includes(byName.R7.id) && [l.a, l.b].includes(byName.R1.id));
      assert.ok(serial);
      assert.deepEqual([serial.aPort, serial.bPort].sort(), ['serial0', 'serial1']);
      assert.deepEqual(serial.protocols, ['CDP']);
      assert.ok(state.links.some(l => [l.a,l.b].includes(byName.R7.id) && [l.a,l.b].includes(byName.Internet.id)));
    }
    const r1 = byName.R1;
    await page.locator('.device-row[data-id=' + JSON.stringify(r1.id) + ']').click();
    const section = page.locator('#device-details .wan-circuits');
    const dlciCells = section.locator('tbody tr td:first-child');
    await dlciCells.filter({hasText:/^120$/}).waitFor();
    await dlciCells.filter({hasText:/^130$/}).waitFor();
    const sent = r1.frameRelay.lmi.sent;
    await page.waitForFunction(previous => {
      const text = document.querySelector('.wan-circuits p')?.textContent || '';
      return Number(text.match(/(\d+) enquiries sent/)?.[1]) > previous;
    }, sent, {timeout:12000});
    const edge = state.links.find(l => [l.a, l.b].includes(r1.id) && [l.a, l.b].includes(byName.R2.id));
    await page.locator('g.edge[data-id=' + JSON.stringify(edge.id) + ']').press('Enter');
    assert.match(await page.locator('#link-protocol').textContent(), /DLCI 120/);
    assert.match(await page.locator('#link-protocol').textContent(), /DLCI 110/);
    await page.keyboard.press('Escape');
    await page.locator('#show-logical').check();
    await page.waitForFunction(() => document.querySelector('#inventory-count').textContent.includes('8 logical'));
    assert.equal(state.nodes.flatMap(n => n.vrfs).length, 3);
    assert.equal(state.nodes.flatMap(n => n.customerInterfaces).length, 5);
    assert.equal(state.nodes.flatMap(n => n.classicInterfaces || []).length, 6);
    await page.locator('#show-logical').uncheck();
    await page.locator('#show-classic-ports').check();
    await page.waitForFunction(count => document.querySelector('#inventory-count').textContent.includes(count), classicCount);
    assert.equal(await page.locator('g.node.classic-port').count(), 6);
    assert.equal(await page.locator('path.logical-edge.classic-port').count(), 6);
    assert.equal(await page.locator('#show-logical').isChecked(), true);
    await page.locator('g.node.classic-port').first().press('Enter');
    assert.match(await page.locator('#device-details').textContent(), /SW[134]/);
    assert.deepEqual(errors, []);
    console.log('Playwright verified ' + baseCount + ', ' + classicCount + ', ' +
                'live LMI, endpoint DLCIs on the graph, and the current PVC table.');
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode = 1;});
