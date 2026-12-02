#!/usr/bin/env python3
"""Verify three FRR routers across an isolated switched Frame Relay cloud."""
import argparse
import asyncio
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
LABEL = 'visualnms.frame-relay.verify'
FRR_IMAGE = 'ghcr.io/weblab-network/weblab-frr:10.7.1-wl1'
# Each endpoint has its own local DLCI, logical Ethernet port and IP address.
CIRCUITS = (
    (('R1', 120, 'eth1', '192.0.2.1'), ('R2', 110, 'eth1', '192.0.2.2')),
    (('R1', 130, 'eth2', '198.51.100.1'), ('R3', 110, 'eth1', '198.51.100.2')),
    (('R2', 130, 'eth2', '203.0.113.1'), ('R3', 120, 'eth2', '203.0.113.2')),
)
ROUTERS = ('R1', 'R2', 'R3')


def command(*args, stdin=None, timeout=30):
    result = subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=timeout)
    if result.returncode:
        # Never echo stdin, which can contain the disposable SNMP credential.
        raise RuntimeError(f'{args[0]} {args[1]} failed: {result.stderr.strip() or result.stdout.strip()}')
    return result.stdout.strip()


def inspect(kind, name):
    return json.loads(command('docker', kind, 'inspect', name))[0]


def remove_owned(kind, name, owner):
    result = subprocess.run(['docker', kind, 'inspect', name], capture_output=True, text=True)
    if result.returncode:
        if 'No such' in result.stderr:
            return
        raise RuntimeError(result.stderr)
    obj = json.loads(result.stdout)[0]
    labels = obj['Config']['Labels'] if kind == 'container' else obj['Labels']
    if labels.get(LABEL) != owner:
        raise RuntimeError(f'Refusing to remove a resource with another owner: {name}')
    flags = ['-f', '-v'] if kind == 'container' else []
    command('docker', kind, 'rm', *flags, obj['Id'])


def wait_until(description, callback, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if callback():
            return
        time.sleep(.5)
    raise RuntimeError(f'Timed out waiting for {description}')


def local_ports(name, circuits):
    return [end for circuit in circuits for end in circuit if end[0] == name]


def inventory(addresses):
    return {'seed': addresses['R1'], 'interval': 2,
            'devices': [{'ip': ip, 'name': name, 'kind': 'switch' if name.startswith('SW') else 'router'}
                        for name, ip in addresses.items() if name != 'collector']}


def device_config(name, addresses, community, circuits):
    from isis import wan_isis_config

    lines = ['frr defaults traditional', f'hostname {name}', 'interface eth0',
             ' no lldp transmit', ' no lldp receive', 'exit']
    for _, _, port, address in local_ports(name, circuits):
        lines.extend([f'interface {port}', f' ip address {address}/30', 'exit'])
    lines.extend(wan_isis_config(name, [port for _, _, port, _ in local_ports(name, circuits)]))
    lines.extend([f'snmp-server listen {addresses[name]}', f'snmp-server source {addresses["collector"]}/32',
                  f'snmp-server community {community} ro', 'snmp-server enable', 'lldp run', 'end'])
    return '\n'.join(lines) + '\n'


def status(state, name):
    path = state / name / 'status.json'
    if not path.exists():
        return {}
    report = json.loads(path.read_text())
    return report if time.time() - report['updated'] < 5 else {}


def write_private(path, text):
    with open(path, 'x', opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        file.write(text)


def check_peer_loss(routers, state, active, circuits):
    """Freeze R1's DTE and check the switch maintains the independent R2–R3 circuit."""
    command('docker', 'container', 'pause', routers['R1'])
    try:
        def isolated():
            for router in ('R2', 'R3'):
                report = status(state, router)
                if report.get('lmi', {}).get('state') != 'up':
                    return False
                for end_a, end_b in circuits:
                    if router not in (end_a[0], end_b[0]):
                        continue
                    local, remote = (end_a, end_b) if end_a[0] == router else (end_b, end_a)
                    expected = 'inactive' if remote[0] == 'R1' else 'active'
                    if report['pvcs'][str(local[1])]['state'] != expected:
                        return False
            return True
        wait_until('the R2/R3 PVCs to R1 inactive while their mutual circuit stays active', isolated, 45)
        a, b = circuits[2]
        for src, dst in ((a, b), (b, a)):
            out = command('docker', 'exec', routers[src[0]], 'ping', '-I', src[2], '-c', '3', '-W', '2', dst[3])
            if ' 0% packet loss' not in out:
                raise RuntimeError('Packet loss on the surviving R2–R3 circuit')
        print('R1 outage took down only its PVCs; R2 and R3 kept LMI up and exchanged six successful pings.', flush=True)
    finally:
        command('docker', 'container', 'unpause', routers['R1'])
    wait_until('all six PVC endpoints after R1 resumes', active, 45)
    print('Resuming R1 restored all six active PVC endpoints.', flush=True)


def check_serial_pvc(routers, state, active, circuits, switch, config, cloud):
    """Withdraw exactly one cross-connect while both DLCIs share R1's serial port."""
    def install(routes):
        replacement = config.with_suffix('.next')
        replacement.write_text(json.dumps({**cloud, 'circuits': routes}))
        replacement.chmod(0o444)
        replacement.replace(config)
        command('docker', 'kill', '--signal=HUP', switch)
    try:
        install(cloud['circuits'][1:])
        def isolated():
            for a, b in circuits:
                for name, dlci, port, address in (a, b):
                    report = status(state, name)
                    if report.get('lmi', {}).get('state') != 'up':
                        return False
                    wanted = 'inactive' if (a, b) == circuits[0] else 'active'
                    if report.get('pvcs', {}).get(str(dlci), {}).get('state') != wanted:
                        return False
            return True
        wait_until('only the R1–R2 PVC withdrawn', isolated, 25)
        for index, (a, b) in enumerate(circuits):
            for src, dst in ((a, b), (b, a)):
                result = subprocess.run(['docker', 'exec', routers[src[0]], 'ping',
                                         '-I', src[2], '-c', '2', '-W','1', dst[3]],
                                        capture_output=True, text=True, timeout=8)
                if index == 0:
                    if result.returncode != 1 or '100% packet loss' not in result.stdout:
                        raise RuntimeError('Withdrawn PVC still forwarded, or ping did not execute')
                elif result.returncode or ' 0% packet loss' not in result.stdout:
                    raise RuntimeError(f'Unrelated PVC {src[0]}–{dst[0]} lost traffic')
        print('Only R1–R2 stopped forwarding; both other PVCs and all serial LMI sessions stayed up.', flush=True)
    finally:
        install(cloud['circuits'])
    wait_until('the restored R1–R2 PVC', active, 30)


def hold_viewer(state, keeper_pid, addresses, community, listener, routers, cleanup, access_mode):
    from demo_access import provision_access

    config, secret = state / 'inventory.json', state / 'community'
    port = listener.getsockname()[1]
    data = inventory(addresses)
    data['access'] = provision_access(routers, addresses, state, port, cleanup, mode=access_mode)
    write_private(config, json.dumps(data))
    write_private(secret, community + '\n')
    viewer = subprocess.Popen([sys.executable, str(HERE / 'viewer.py'), '--observer', str(keeper_pid),
                               '--config', str(config), '--community-file', str(secret), '--states', str(state),
                               '--listener-fd', str(listener.fileno())], pass_fds=(listener.fileno(),))
    try:
        print(f'VisualNMS viewer: http://127.0.0.1:{port}/  (Ctrl+C to remove this demo).', flush=True)
        print(f'Device login: sudo make demo-login DEMO_PORT={port}', flush=True)
        if viewer.wait() != 0:
            raise RuntimeError('Viewer exited with a nonzero status')
    finally:
        if viewer.poll() is None:
            viewer.terminate()
            try:
                viewer.wait(timeout=8)
            except subprocess.TimeoutExpired:
                viewer.kill()
                viewer.wait()


async def collect(config):
    """Run with the host's collector and net-snmp binaries inside the dedicated management namespace."""
    from monitor_source import source
    sys.path.insert(0, str(source()))
    from collector import Collector, SNMP, parse_inventory

    addresses = config['addresses']
    circuits = config['circuits']
    devices, seed, interval = parse_inventory(inventory(addresses))
    wan = {frozenset((end[0], end[2]) for end in circuit) for circuit in circuits}
    expected = wan | {frozenset(((a, ap), (b, bp))) for a, ap, b, bp in config['campus_links']}
    snmp = SNMP(config['community'])
    try:
        collector = Collector(devices, seed, interval, snmp)
        deadline = time.monotonic() + 80
        while True:
            await collector.discover()
            actual = {frozenset(((devices[l.a].name, l.aPort), (devices[l.b].name, l.bPort)))
                      for l in collector.links.values()}
            if actual == expected and len(collector.nodes) == len(devices) and len(collector.links) == len(expected):
                break
            if time.monotonic() > deadline:
                observed = sorted(sorted(pair) for pair in actual)
                raise RuntimeError(f'Discovery saw {len(collector.nodes)} nodes; observed links: {observed}')
            await asyncio.sleep(2)
        serial = config.get('cdp_link')
        for link in collector.links.values():
            pair = frozenset(((devices[link.a].name, link.aPort), (devices[link.b].name, link.bPort)))
            is_serial = serial and pair == frozenset(((serial[0], serial[1]), (serial[2], serial[3])))
            if link.protocols != ({'CDP'} if is_serial else {'LLDP'}):
                raise RuntimeError(f'Unexpected discovery protocol for {sorted(pair)}')
        print(f'SNMP discovery from R1 found {len(devices)} devices and all {len(expected)} exact port pairs.', flush=True)
        await collector.poll()
        for a, b in circuits:
            for source, dest in ((a, b), (b, a)):
                output = command('docker', 'exec', config['routers'][source[0]], 'ping', '-I', source[2],
                                 '-c', '4', '-W', '2', '-s', '512', dest[3], timeout=12)
                if ' 0% packet loss' not in output:
                    raise RuntimeError(f'Packet loss from {source[0]} {source[2]} to {dest[0]} {dest[2]}')
        print('All six directed data-plane pings succeeded (four replies each).', flush=True)
        await collector.poll()
        for link in collector.links.values():
            sample = link.samples[-1]
            pair = frozenset(((devices[link.a].name, link.aPort), (devices[link.b].name, link.bPort)))
            rates = [sample['inBps'], sample['outBps']]
            if not all(isinstance(rate, (int, float)) and rate >= 0 for rate in rates):
                raise RuntimeError(f'Missing sampled IF-MIB counter rates for {sorted(pair)}')
            if pair in wan and min(rates) <= 0:
                raise RuntimeError(f'Expected both IF-MIB counters to advance on WAN link {sorted(pair)}')
        print(f'All {len(expected)} links returned IF-MIB rates; bidirectional WAN traffic advanced on every PVC.', flush=True)
    finally:
        snmp.close()


def run(args):
    from isis import verify_isis

    if os.geteuid() != 0:
        raise RuntimeError('Run as root to enter the disposable collector network namespace.')
    programs = ['docker', 'nsenter', 'snmpget', 'snmpbulkwalk']
    if args.campus:
        programs.extend(['ip', 'ping'])
    for binary in programs:
        if not shutil.which(binary):
            raise RuntimeError(f'Required host program missing: {binary}')
    if args.campus and not Path('/sys/module/openvswitch').is_dir():
        raise RuntimeError('LL2S requires the host openvswitch kernel module to be loaded.')
    if not Path('/dev/net/tun').is_char_device():
        raise RuntimeError('Missing /dev/net/tun')
    if not (HERE / 'dte.py').is_file():
        raise RuntimeError('Missing dte.py beside this verification script')
    frr_base = inspect('image', args.frr_image)['Id']
    frr_image = frr_base
    switch_image = inspect('image', args.switch_image)['Id'] if args.switch_image else None
    if args.campus:
        import campus
        import customers
        ll2s_image = inspect('image', args.ll2s_image or campus.LL2S_IMAGE)['Id']
        pc_image = inspect('image', args.pc_image)['Id']
    owner = secrets.token_hex(6)
    prefix = 'vnms-fr-' + owner
    community = secrets.token_hex(16)
    with ExitStack() as cleanup:
        if args.hold:
            listener = cleanup.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            # Reserve the endpoint before provisioning and creating resources.
            try:
                listener.bind(('127.0.0.1', args.port))
                listener.listen()
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE:
                    raise SystemExit(f'Loopback port {args.port} is in use. Choose a different DEMO_PORT.') from exc
                raise
            from demo_access import vty_image
            frr_image = vty_image(frr_base)
            if args.campus:
                ll2s_image = vty_image(ll2s_image)
        state = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix=prefix + '-')))
        for name in ROUTERS:
            (state / name).mkdir()
            (state / name).chmod(0o755)  # Viewer receives this directory fd; its parent remains private.
        serial = args.switch_image is None and not args.udp
        extended = args.campus and args.topology == 'isp'
        isp_line = state / 'isp-line'
        if extended:
            import isp
            isp_line.mkdir(mode=0o755)
        circuits = CIRCUITS
        lines = state / 'lines'
        if serial:
            lines.mkdir(mode=0o755)
            for name in ROUTERS:
                (lines / name).mkdir(mode=0o755)
        network = prefix + '-mgmt'
        if args.demo:
            print(f'Creating demo instance {prefix}.', flush=True)
        cleanup.callback(remove_owned, 'network', network, owner)
        # Docker allocates the internal subnet. Leave its bridge unnumbered on the host.
        command('docker', 'network', 'create', '--internal', '--opt', 'com.docker.network.bridge.inhibit_ipv4=true',
                '--label', f'{LABEL}={owner}', network)

        def container(role, image, options, *arguments, network=network):
            name = prefix + '-' + role.lower()
            cleanup.callback(remove_owned, 'container', name, owner)
            cid = command('docker', 'container', 'create', '--name', name, '--hostname', role,
                          '--network', network, '--label', f'{LABEL}={owner}', '--pids-limit', '160',
                          *options, image, *arguments)
            command('docker', 'container', 'start', cid)
            return cid

        keeper = container('collector', frr_base, ['--cap-drop', 'ALL', '--entrypoint', '/bin/sleep'], 'infinity')
        keeper_pid = inspect('container', keeper)['State']['Pid']
        namespace = command('docker', 'exec', keeper, 'readlink', '/proc/self/ns/net')
        if os.readlink(f'/proc/{keeper_pid}/ns/net') != namespace:
            raise RuntimeError('The Docker daemon and the demo must share the local Linux host.')
        routers = {}
        for name in ROUTERS:
            routers[name] = container(name, frr_image, [
                '--device', '/dev/net/tun', '--cap-add', 'NET_ADMIN', '--cap-add', 'SYS_ADMIN',
                *(['--mount', f'type=bind,src={isp_line},dst=/run/isp-line'] if extended and name == 'R1' else []),
                '--mount', f'type=bind,src={HERE / "dte.py"},dst=/opt/frame-relay/dte.py,readonly',
                *(['--mount', f'type=bind,src={HERE / "serial_line.py"},dst=/opt/frame-relay/serial_line.py,readonly',
                   '--mount', f'type=bind,src={lines / name},dst=/run/serial-line'] if serial else []),
                '--mount', f'type=bind,src={state / name},dst=/run/visualnms-fr', '--entrypoint', '/bin/sh'
            ], '-c', 'while [ ! -e /run/start-frr ]; do sleep 0.2; done; exec /usr/lib/frr/docker-start')

            if extended:
                isp.enable_bgp(routers[name])
                if name == 'R1':
                    isp.install_endpoint(routers[name])

        def address(cid):
            return inspect('container', cid)['NetworkSettings']['Networks'][network]['IPAddress']

        addresses = {name: address(cid) for name, cid in routers.items()}
        addresses['collector'] = address(keeper)
        cloud_opts = ['--read-only', '--tmpfs', '/tmp:mode=1777', '--cap-drop', 'ALL',
                      '--security-opt', 'no-new-privileges']
        if switch_image:
            switch = container('switch', switch_image, cloud_opts, *(addresses[name] for name in ROUTERS))
        else:
            cloud_dir = state / 'cloud'
            cloud_dir.mkdir()
            cloud_dir.chmod(0o755)
            switch_program = cloud_dir / 'dce.py'
            shutil.copyfile(HERE / 'dce.py', switch_program)
            switch_program.chmod(0o444)
            if serial:
                shutil.copyfile(HERE / 'serial_line.py', cloud_dir / 'serial_line.py')
                (cloud_dir / 'serial_line.py').chmod(0o444)
            switch = container('switch', frr_base, [*cloud_opts, '--user', '65534:65534', '--entrypoint', '/bin/sh',
                '--mount', f'type=bind,src={cloud_dir},dst=/etc/frame-relay,readonly',
                *(['--mount', f'type=bind,src={lines},dst=/lines,readonly'] if serial else [])],
                '-c', 'while [ ! -r /etc/frame-relay/switch.json ]; do sleep 0.2; done; '
                      'exec python3 -B /etc/frame-relay/dce.py --config /etc/frame-relay/switch.json --timeout 8'
                + (' --serial-dir /lines' if serial else ''))
        switch_ip = address(switch)
        if not switch_image:
            cloud = {'ports': {name: {'bind': [switch_ip, 31001 + i], 'peer': [addresses[name], 40200]}
                               for i, name in enumerate(ROUTERS)},
                     'circuits': [[[a[0], a[1]], [b[0], b[1]]] for a, b in circuits]}
            if serial:
                cloud['ports'] = {name: {'serial': True} for name in ROUTERS}
            config = cloud_dir / 'switch.json'
            write_private(config, json.dumps(cloud))
            config.chmod(0o444)  # Readable by the unprivileged switch after the complete file is written.
        for number, (name, cid) in enumerate(routers.items(), 1):
            pvc = [word for _, dlci, port, _ in local_ports(name, circuits) for word in ('--pvc', f'{dlci}:{port}')]
            command('docker', 'exec', '-d', cid, 'python3', '/opt/frame-relay/dte.py',
                    *(['--serial-dir','/run/serial-line'] if serial else
                      ['--bind', addresses[name] + ':40200', '--peer', f'{switch_ip}:{31000 + number}']),
                    '--status', '/run/visualnms-fr/status.json', *pvc)
            wait_until(name + ' data interfaces', lambda: bool(status(state, name)), 20)
            for _, _, port, _ in local_ports(name, circuits):
                command('docker', 'exec', cid, 'ip', 'link', 'set', port, 'up')
            command('docker', 'exec', '-i', cid, 'sh', '-c',
                    'umask 027; cat > /etc/frr/frr.conf && chown frr:frr /etc/frr/frr.conf && '
                    'sed -i "s/^isisd=no/isisd=yes/" /etc/frr/daemons && touch /etc/frr/vtysh.conf && '
                    'chmod 0644 /etc/frr/vtysh.conf && touch /run/start-frr',
                    stdin=device_config(name, addresses, community, circuits))
        def active():
            for name in ROUTERS:
                stat = status(state, name)
                if stat.get('lmi', {}).get('state') != 'up' or any(
                        stat.get('pvcs', {}).get(str(dlci), {}).get('state') != 'active'
                        for _, dlci, _, _ in local_ports(name, circuits)):
                    return False
            return True
        wait_until('three Annex D sessions and six active PVC endpoints', active, 60)
        wan_routers = dict(routers)
        verify_isis(wan_routers, command, circuits)
        if serial:
            for name, cid in wan_routers.items():
                dlcis = [str(end[1]) for end in local_ports(name, circuits)]
                command('docker', 'exec', '-w', '/opt/frame-relay', cid, 'python3', '-c',
                        'import sys; from serial_line import verify_frames; verify_frames(sys.argv[1:])', *dlcis)
            print('Observed LMI and both data DLCIs on each Linux serial0 interface.', flush=True)
        if serial and args.check_peer_loss:
            check_serial_pvc(wan_routers, state, active, circuits, switch, config, cloud)
        if args.check_peer_loss:
            check_peer_loss(wan_routers, state, active, circuits)
            verify_isis(wan_routers, command, circuits)
        if args.campus:
            campus.provision(container=container, address=address, keeper=keeper, routers=routers, addresses=addresses,
                             state=state, frr_image=frr_image, ll2s_image=ll2s_image, community=community)
            customers.provision(container, routers, state, pc_image)
        if extended:
            isp.provision(container, address, routers, addresses, frr_image, community, isp_line)
        if args.demo:
            hold_viewer(state, keeper_pid, addresses, community, listener, routers, cleanup, args.access)
            return
        setup = {'addresses': addresses, 'circuits': circuits, 'community': community, 'routers': wan_routers,
                 'campus_links': list(campus.LINKS) + ([isp.HDLC, isp.UPLINK] if extended else []) if args.campus else [],
                 'cdp_link': isp.HDLC if extended else None}
        # nsenter changes networking only; use the checked-out collector and installed Net-SNMP client.
        result = subprocess.run(['nsenter', '-t', str(keeper_pid), '-n', '--', sys.executable, __file__, '--collect'],
                                input=json.dumps(setup), text=True, timeout=170)
        if result.returncode:
            raise RuntimeError('Isolated discovery/data-plane check failed.')
        for name in ROUTERS:
            stat = status(state, name)
            for _, dlci, port, _ in local_ports(name, circuits):
                pvc = stat['pvcs'][str(dlci)]
                if pvc['interface'] != port or not all(pvc[key] > 0 for key in ('tx_frames', 'rx_frames')):
                    raise RuntimeError(f'No bidirectional PVC traffic on {name} DLCI {dlci}')
                print(f'{name} {port} DLCI {dlci}: {pvc["tx_frames"]} frames sent, {pvc["rx_frames"]} received.')
        command('docker', 'container', 'stop', '-t', '2', switch)
        def lost():
            return all(stat.get('lmi', {}).get('state') == 'down'
                       and len(stat.get('pvcs', {})) == 2
                       and all(p['state'] == 'inactive' for p in stat['pvcs'].values())
                       for stat in (status(state, name) for name in ROUTERS))
        wait_until('LMI loss at all three routers after stopping the switch', lost, 75)
        verify_isis(wan_routers, command, circuits, up=False)
        print('Stopping the Frame Relay switch took all three LMI sessions down and all six PVC endpoints inactive.')
        command('docker', 'container', 'start', switch)
        if address(switch) != switch_ip:
            raise RuntimeError('The switch management address changed on restart.')
        wait_until('LMI and all PVCs recovering after the switch restart', active, 60)
        verify_isis(wan_routers, command, circuits)
        for a, b in circuits:
            for src, dst in ((a, b), (b, a)):
                output = command('docker', 'exec', routers[src[0]], 'ping', '-I', src[2], '-c', '2', '-W', '2', dst[3])
                if ' 0% packet loss' not in output:
                    raise RuntimeError(f'Data did not recover on {src[0]} to {dst[0]}')
        print('Restarting the switch restored all six PVC endpoints and bidirectional IP on every circuit.')
        if args.hold:
            print('Routers:', *(prefix + '-' + r.lower() for r in ROUTERS), flush=True)
            hold_viewer(state, keeper_pid, addresses, community, listener, routers, cleanup, args.access)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frr-image', default=FRR_IMAGE, help='locally installed Weblab LLDP/SNMP FRR image')
    parser.add_argument('--udp', action='store_true', help='use the legacy datagram access lines')
    parser.add_argument('--switch-image', help='use the optional local Dynamips image instead of the Python switch')
    parser.add_argument('--check-peer-loss', action='store_true', help='also test selective R1 loss on the Python switch')
    parser.add_argument('--topology', choices=('isp','classic'), default='isp')
    parser.add_argument('--campus', action='store_true', help='also provision and discover the FRR/LL2S campus')
    parser.add_argument('--ll2s-image', help='locally installed LL2S image to use with --campus')
    parser.add_argument('--pc-image', default='alpine:3.23', help='locally installed Alpine image for the campus PCs')
    parser.add_argument('--demo', action='store_true', help='start the full campus and viewer without the DCE outage test')
    parser.add_argument('--hold', action='store_true', help='keep the verified lab and its localhost viewer until Ctrl+C')
    parser.add_argument('--access', choices=('read-only', 'full'), default='read-only',
                        help='SSH and Telnet device access for --hold or --demo (default: read-only)')
    parser.add_argument('--port', type=int, default=18769, help='localhost viewer port for --hold (default: 18769)')
    parser.add_argument('--collect', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.demo:
        args.campus = args.hold = True
    if not 1 <= args.port <= 65535:
        parser.error('Choose a TCP port between 1 and 65535.')
    if args.check_peer_loss and args.switch_image:
        parser.error('--check-peer-loss checks the Python switch\'s per-peer liveness')
    if args.collect:
        asyncio.run(collect(json.load(sys.stdin)))
        return
    def terminate(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGHUP, terminate)
    try:
        run(args)
    except KeyboardInterrupt:
        print('Stopped and removed the demo network and containers.')
        if args.demo:
            return
        raise SystemExit(130)
    print('Removed the disposable network and containers.')


if __name__ == '__main__':
    main()
