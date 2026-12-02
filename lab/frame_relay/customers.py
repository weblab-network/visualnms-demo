"""Attach the five customer PCs from the VisualNMS preview to the campus."""
import json
import os
from pathlib import Path

from campus import configure_existing
from verify import command, inspect, wait_until


# Customer names, attachment ports and subnet numbers in the demonstration campus.
SITES = (
    ('VPS', 'R1', 'eth3', 1, None),
    ('Cust-5-Loc-1', 'R5', 'eth2', 2, None),
    ('VPN-C-HQ', 'R5', 'eth3', 3, 'VPN_C'),
    ('VPN-A-Site-A', 'R4', 'eth3', 4, 'VPN_A'),
    ('VPN-C-Site-A', 'R4', 'eth4', 5, 'VPN_C'),
)
VRFS = {'VPN_A': '1101', 'VPN_C': '1103'}


def provision(container, routers, state, image):
    service_router_names = sorted({r for _, r, _, _, _ in SITES})
    pids = {r: str(inspect('container', routers[r])['State']['Pid']) for r in service_router_names}
    pcs = {}
    created = set()
    for name, router, port, subnet, vrf in SITES:
        pc = pcs[name] = container(name, image, ['--cap-drop', 'ALL', '--entrypoint', '/bin/sleep'],
                                   'infinity', network='none')
        pc_pid = str(inspect('container', pc)['State']['Pid'])
        router_ip = ('nsenter', '-t', pids[router], '-n', '--', 'ip')
        pc_ip = ('nsenter', '-t', pc_pid, '-n', '--', 'ip')
        command('ip', 'link', 'add', 'name', port, 'netns', pids[router],
                'type', 'veth', 'peer', 'name', 'eth0', 'netns', pc_pid)
        if vrf:
            if (router, vrf) not in created:
                command(*router_ip, 'link', 'add', vrf, 'type', 'vrf', 'table', VRFS[vrf])
                command(*router_ip, 'link', 'set', vrf, 'up')
                command(*router_ip, 'route', 'add', 'table', VRFS[vrf], 'unreachable',
                        'default', 'metric', '4278198272')
                created.add((router, vrf))
            command(*router_ip, 'link', 'set', port, 'master', vrf)
        command(*router_ip, 'link', 'set', port, 'alias', name)
        command(*router_ip, 'link', 'set', port, 'up')
        command(*router_ip, 'addr', 'add', f'10.89.{subnet}.1/24', 'dev', port)
        command(*pc_ip, 'link', 'set', 'eth0', 'up')
        command(*pc_ip, 'addr', 'add', f'10.89.{subnet}.2/24', 'dev', 'eth0')
        command(*pc_ip, 'route', 'add', 'default', 'via', f'10.89.{subnet}.1')
        if not vrf:
            configure_existing(routers[router], [f'interface {port}', ' ip router isis CORE', ' isis passive', 'exit'])
        # The probe runs from inside the PC namespace even though its container drops CAP_NET_RAW.
        command('nsenter', '-t', pc_pid, '-n', '--', 'ping', '-c', '1', '-W', '2', f'10.89.{subnet}.1')
        if vrf:
            if command(*router_ip, 'route', 'show', 'table', 'main', f'10.89.{subnet}.0/24'):
                raise RuntimeError(f'{name} customer route leaked into the global table')
            if port not in command(*router_ip, 'route', 'show', 'table', VRFS[vrf], f'10.89.{subnet}.0/24'):
                raise RuntimeError(f'{name} connected route missing from {vrf}')

    for r in service_router_names:
        output = state / r / 'services'
        output.mkdir()
        os.chown(output, 65534, 65534)
        source = Path(__file__).with_name('linux_services.py')
        command('docker', 'cp', str(source), routers[r] + ':/tmp/visualnms-services.py')
        command('docker', 'exec', '-d', '--user', '65534:65534', routers[r],
                'python3', '-B', '/tmp/visualnms-services.py', '/run/visualnms-fr/services')
        expected = {n: v for n, router, _, _, v in SITES if router == r}
        def observed():
            path = output / 'status.json'
            if not path.exists():
                return False
            values = json.loads(path.read_text())
            return {i['name']: next(iter(i['vrfs']), None) for i in values['customerInterfaces']} == expected
        wait_until(r + ' customer interfaces and Linux VRF membership', observed, 20)

    def reachable():
        pid = str(inspect('container', pcs['VPS'])['State']['Pid'])
        try:
            command('nsenter', '-t', pid, '-n', '--', 'ping', '-c', '1', '-W', '1', '10.89.2.2')
            return True
        except RuntimeError:
            return False
    wait_until('IS-IS reachability from VPS to Cust-5-Loc-1', reachable, 60)
    print('Five customer PCs reached their gateways; VPS reached Cust-5-Loc-1 across the routed campus. '
          'Linux reported all five customer ports and three local VRF instances.', flush=True)
