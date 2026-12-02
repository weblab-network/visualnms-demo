"""Classic WAN identities and live routing checks for the three Frame Relay routers."""
import json
import time

def loopback(router):
    return f'10.0.0.{int(router[1:])}'


def wan_isis_config(name, ports):
    lines = ['router isis CORE', f' net 49.0001.0172.0016.000{name[1:]}.00', ' is-type level-1-2',
             ' hostname dynamic', 'exit',
             'interface lo', f' ip address {loopback(name)}/32', ' ip router isis CORE', ' isis passive', 'exit']
    for port in ports:
        lines.extend([f'interface {port}', ' ip router isis CORE', ' isis network point-to-point',
                      ' isis hello-interval 2', 'exit'])
    return lines


def verify_isis(routers, command, circuits, *, up=True):
    """Check only the WAN ports. Campus neighbors may use other interfaces."""
    expected = {name: {} for name in routers}
    for first, second in circuits:
        for local, remote in ((first, second), (second, first)):
            expected[local[0]][local[2]] = remote[0]
    deadline = time.monotonic() + 65
    while True:
        pending = []
        for router, peers in expected.items():
            cid = routers[router]
            def show(cmd):
                return json.loads(command('docker', 'exec', cid, 'vtysh', '-c', cmd))
            try:
                neighbors = show('show isis neighbor json')
                routes = show('show ip route isis json') if up else {}
                fib = json.loads(command('docker', 'exec', cid, 'ip', '-j', 'route', 'show', 'proto', 'isis')) if up else []
            except (RuntimeError, json.JSONDecodeError) as error:
                # Optional routing daemons may still be starting when the DTEs first report active.
                pending.append(f'{router} FRR: {error}')
                continue
            areas = [area for area in neighbors.get('areas', []) if area.get('area') == 'CORE']
            if not areas:
                pending.append(f'{router} has no running CORE instance')
                continue
            adjacencies = {c.get('interface'): c for area in areas for c in area.get('circuits', [])
                           if c.get('state') == 'Up'}
            for interface, peer in peers.items():
                adjacency = adjacencies.get(interface)
                if not up:
                    if adjacency:
                        pending.append(f'{router} {interface} still Up')
                    continue
                if not adjacency or adjacency.get('adj') != peer or adjacency.get('level') != 3:
                    pending.append(f'{router} {interface} wants {peer} L1/L2, saw {adjacency}')
                prefix = loopback(peer) + '/32'
                if not any(r.get('protocol') == 'isis' and r.get('selected') and r.get('installed')
                           and any(n.get('interfaceName') == interface and n.get('active') for n in r.get('nexthops', []))
                           for r in routes.get(prefix, [])):
                    pending.append(f'{router} missing installed IS-IS {prefix} via {interface}')
                if not any(r.get('dst') in (loopback(peer), prefix) and r.get('dev') == interface for r in fib):
                    pending.append(f'{router} Linux FIB missing {prefix} via {interface}')
        if not pending:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError('WAN IS-IS convergence timed out: ' + ', '.join(pending))
        time.sleep(1)
    if not up:
        print('FRR withdrew all six WAN IS-IS neighbor observations.', flush=True)
        return
    # Link carrier can recover before the kernel has resolved the newly selected nexthop.
    # Require one clean pass of all six directions after the control plane converges.
    deadline = time.monotonic() + 60
    while True:
        missing = []
        for router, peers in expected.items():
            for peer in peers.values():
                try:
                    output = command('docker', 'exec', routers[router], 'ping', '-I', loopback(router),
                                     '-c', '2', '-i', '0.2', '-W', '2', loopback(peer), timeout=8)
                    if ' 0% packet loss' in output:
                        continue
                except RuntimeError:
                    pass
                missing.append(f'{router} to {peer}')
        if not missing:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError('Loopback-sourced pings failed: ' + ', '.join(missing))
        time.sleep(1)
    print('FRR formed both L1/L2 adjacencies on every WAN router, installed each remote /32 via its PVC, '
          'and passed all six loopback-sourced ping checks.', flush=True)
