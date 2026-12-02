"""Isolated FRR and LL2S campus attached to the three switched Frame Relay routers."""
import json
import subprocess
import time

from classic_ports import CLASSIC_PORTS
from verify import command, inspect, wait_until

LL2S_IMAGE = 'ghcr.io/weblab-network/ll2s:0.2.0-ovs-rstp1'
# eth0 is reserved for container management. These eleven links are the classic campus.
LINKS = (
    ('R2', 'eth3', 'SW1', 'eth1'), ('R3', 'eth3', 'SW2', 'eth1'),
    ('R4', 'eth1', 'SW2', 'eth2'), ('R4', 'eth2', 'SW4', 'eth2'),
    ('R5', 'eth1', 'SW3', 'eth1'), ('R6', 'eth1', 'SW4', 'eth1'),
    ('SW1', 'eth2', 'SW2', 'eth3'), ('SW1', 'eth3', 'SW3', 'eth2'),
    ('SW1', 'eth4', 'SW4', 'eth3'), ('SW2', 'eth4', 'SW4', 'eth4'),
    ('SW3', 'eth3', 'SW4', 'eth5'),
)
SWITCH_IPS = {f'SW{i}': f'172.16.100.{30 + 10*i}' for i in range(1, 5)}
# Per-router IPv4, dot1q subinterfaces, and NETs transcribed from the archived startup configs.
IPV4 = {'R2': {'eth3.100': '172.16.100.1'}, 'R3': {'eth3': '172.16.39.30'},
        'R4': {'eth1': '172.16.39.80', 'eth2': '172.16.49.80'},
        'R5': {'eth1.39': '172.16.39.90', 'eth1.49': '172.16.49.90'},
        'R6': {'eth1.49': '172.16.49.100'}}
NETS = {'R4': '49.0001.0172.0016.3980.00', 'R5': '49.0002.0172.0016.4990.00',
        'R6': '49.0002.0172.0016.4900.00'}
# This /30 lives only on a private veth between the observer and R2.
OBSERVER = '198.18.255.254'
OBSERVER_GATEWAY = '198.18.255.253'
ACCESS_PORTS = {('SW2', 'eth1'): 39, ('SW2', 'eth2'): 39, ('SW4', 'eth2'): 49}


def switch_config(name, observer_ip, community):
    lines = [f'hostname {name}', 'spanning-tree mode rstp', f'spanning-tree priority {4096 * int(name[2:])}',
             'vlan 39 name Transit39', 'vlan 49 name Transit49', 'vlan 100 name Management',
             'management vlan 100', f'management ip address {SWITCH_IPS[name]}/24',
             'ip default-gateway 172.16.100.1', f'snmp-server community {community} ro',
             f'snmp-server source {observer_ip}/32', 'lldp run']
    for a, ap, b, bp in LINKS:
        if name not in (a, b):
            continue
        port, neighbor = (ap, b) if name == a else (bp, a)
        lines.append(f'interface {port}')
        access = ACCESS_PORTS.get((name, port))
        if access:
            lines.extend([' switchport mode access', f' switchport access vlan {access}'])
        else:
            allowed = {'R2': '100', 'R5': '39,49', 'R6': '49'}.get(neighbor, '39,49,100')
            lines.extend([' switchport mode trunk', f' switchport trunk allowed vlan {allowed}'])
        if neighbor.startswith('R'):
            lines.append(' spanning-tree portfast')
        lines.append('exit')
    for switch, port, _ in CLASSIC_PORTS:
        if switch == name:
            lines.extend([f'interface {port}', ' switchport mode access', ' no shutdown', 'exit'])
    return '\n'.join(lines) + '\n'


def router_config(name):
    lines = []
    if name in NETS:
        lines.extend(['router isis CORE', f' net {NETS[name]}', ' is-type level-1-2',
                      ' hostname dynamic', 'exit', 'interface lo', f' ip address 10.0.0.{name[1:]}/32',
                      ' ip router isis CORE', ' isis passive', 'exit'])
    for port, ip in IPV4[name].items():
        lines.extend([f'interface {port}', f' ip address {ip}/24', ' ip router isis CORE',
                      ' isis passive' if name == 'R2' else ' isis hello-interval 2', 'exit'])
    return lines


def attach(routers):
    """Create links entirely inside disposable network namespaces, including both ends during creation."""
    pids = {name: str(inspect('container', cid)['State']['Pid']) for name, cid in routers.items()}
    for a, ap, b, bp in LINKS:
        command('ip', 'link', 'add', 'name', ap, 'netns', pids[a], 'type', 'veth', 'peer',
                'name', bp, 'netns', pids[b])
        for name, port in ((a, ap), (b, bp)):
            command('nsenter', '-t', pids[name], '-n', '--', 'ip', 'link', 'set', port, 'up')
    for name, port, label in CLASSIC_PORTS:
        attach_open_port(pids[name], port, label)
    for name, ports in IPV4.items():
        for port in ports:
            if '.' in port:
                parent, tag = port.split('.')
                cmd = ('nsenter', '-t', pids[name], '-n', '--', 'ip', 'link')
                command(*cmd, 'add', 'link', parent, 'name', port, 'type', 'vlan', 'id', tag)
                command(*cmd, 'set', port, 'up')


def attach_open_port(pid, port, label):
    # Leave the mate down and outside OVS, modeling an enabled port with nothing plugged into it.
    ns = ('nsenter', '-t', pid, '-n', '--', 'ip', 'link')
    command(*ns, 'add', 'name', port, 'type', 'veth', 'peer', 'name', 'open-' + port)
    command(*ns, 'set', 'dev', port, 'alias', label)


def check_open_ports(routers):
    for name in sorted({switch for switch, _, _ in CLASSIC_PORTS}):
        cid = routers[name]
        links = {item['ifname']: item for item in json.loads(command('docker', 'exec', cid, 'ip', '-j', 'link'))}
        ports = set(command('docker', 'exec', cid, 'ovs-vsctl', '--db=unix:/run/ll2s/ovs/db.sock',
                            'list-ports', 'br0').splitlines())
        neighbors = set()

        def observed():
            try:
                data = json.loads(command('docker', 'exec', cid, 'lldpcli', '-u', '/run/ll2s/lldp.sock',
                                          '-f', 'json0', 'show', 'neighbors'))
            except (RuntimeError, ValueError):
                return False
            neighbors.update(port['name'] for entry in data.get('lldp', []) for port in entry.get('interface', []))
            return bool(neighbors)

        wait_until(f'{name} live LLDP neighbors to compare with open ports', observed, 35)
        for switch, port, label in CLASSIC_PORTS:
            if switch != name:
                continue
            iface = links[port]
            if (port not in ports or iface.get('ifalias') != label or 'UP' not in iface['flags']
                    or 'LOWER_UP' in iface['flags'] or 'UP' in links['open-' + port]['flags']
                    or 'open-' + port in ports or port in neighbors):
                raise RuntimeError(f'{name} {port} is not an enabled neighborless switch port')
    print('Six labeled LL2S access ports are enabled, have no carrier and have no LLDP neighbor.', flush=True)


def observer_path(keeper, r2):
    # Docker's internal management bridge drops forwarded traffic with off-subnet endpoints.
    # Reach VLAN100 through R2 on a separate routed veth; neither end participates in LLDP.
    observed = str(inspect('container', keeper)['State']['Pid'])
    gateway = str(inspect('container', r2)['State']['Pid'])
    command('ip', 'link', 'add', 'name', 'to-campus', 'netns', observed, 'type', 'veth',
            'peer', 'name', 'to-observer', 'netns', gateway)
    for pid, port, address in ((observed, 'to-campus', OBSERVER), (gateway, 'to-observer', OBSERVER_GATEWAY)):
        ns = ('nsenter', '-t', pid, '-n', '--', 'ip')
        command(*ns, 'address', 'add', address + '/30', 'dev', port)
        command(*ns, 'link', 'set', port, 'up')
    command('nsenter', '-t', observed, '-n', '--', 'ip', 'route', 'replace', '172.16.100.0/24',
            'via', OBSERVER_GATEWAY, 'dev', 'to-campus')


def configure_existing(cid, lines):
    # Load the campus interfaces after watchfrr has finished loading the WAN's startup file.
    def ready():
        cp = subprocess.run(['docker', 'exec', cid, 'vtysh', '-c', 'show isis neighbor json'],
                            capture_output=True, text=True, timeout=6)
        return cp.returncode == 0 and '"areas"' in cp.stdout
    wait_until('FRR WAN routing daemons', ready, 45)
    cli = ['docker', 'exec', cid, 'vtysh', '-c', 'configure terminal']
    for line in lines:
        cli.extend(['-c', line.strip()])
    command(*cli)


def check_rstp(routers):
    # Five inter-switch links form two cycles. LLDP must still see both RSTP alternate ports.
    trunks = {(name, port) for a, ap, b, bp in LINKS if a in SWITCH_IPS and b in SWITCH_IPS
              for name, port in ((a, ap), (b, bp))}

    def tree():
        states = []
        for name in SWITCH_IPS:
            data = json.loads(command('docker', 'exec', routers[name], 'ovs-vsctl',
                                      '--db=unix:/run/ll2s/ovs/db.sock', '--format=json',
                                      '--columns=name,rstp_status', 'list', 'Port'))
            for port, (_, pairs) in data['data']:
                if (name, port) in trunks:
                    status = dict(pairs)
                    states.append((status.get('rstp_port_state'), status.get('rstp_port_role')))
        return (len(states) == len(trunks) and states.count(('Discarding', 'Alternate')) == 2
                and sum(state == 'Forwarding' for state, role in states) == 8)

    wait_until('a converged four-switch RSTP tree', tree, 35)
    print('Four LL2S switches formed one RSTP tree across five links; two alternate ports are discarding.', flush=True)


def check_campus(routers):
    # Check the routes in the FIB and use a loopback source to check both directions through the campus.
    deadline = time.monotonic() + 90
    while True:
        missing = []
        for name in ('R1', 'R2', 'R3', 'R4', 'R5', 'R6'):
            try:
                routes = json.loads(command('docker', 'exec', routers[name], 'vtysh', '-c', 'show ip route isis json'))
            except (RuntimeError, ValueError):
                missing.append(name)
                continue
            for i in range(1, 7):
                prefix = f'10.0.0.{i}/32'
                if name != f'R{i}' and not any(route.get('installed') for route in routes.get(prefix, [])):
                    missing.append(f'{name}:{prefix}')
        if not missing:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError('Campus IS-IS did not converge: ' + ', '.join(missing))
        time.sleep(1)
    for i in (4, 5, 6):
        output = command('docker', 'exec', routers['R1'], 'ping', '-I', '10.0.0.1',
                         '-c', '2', '-W', '2', f'10.0.0.{i}')
        if ' 0% packet loss' not in output:
            raise RuntimeError(f'Loopback-sourced ping from R1 to R{i} lost packets')
    print('Campus IS-IS installed loopback routes across both areas; R1 reached R4, R5 and R6.', flush=True)


def provision(*, container, address, keeper, routers, addresses, state, frr_image, ll2s_image, community):
    # The founding three routers and the keeper are created by verify.py's resource owner.
    for name in NETS:
        options = ['--cap-add', 'NET_ADMIN', '--cap-add', 'SYS_ADMIN', '--entrypoint', '/bin/sh']
        if name in ('R4', 'R5'):
            directory = state / name
            directory.mkdir(mode=0o755)
            directory.chmod(0o755)
            options.extend(['--mount', f'type=bind,src={directory},dst=/run/visualnms-fr'])
        routers[name] = container(name, frr_image, options, '-c',
                                  'while [ ! -e /run/start-frr ]; do sleep 0.2; done; exec /usr/lib/frr/docker-start')
        addresses[name] = address(routers[name])
    for name, management in SWITCH_IPS.items():
        routers[name] = container(name, ll2s_image, ['--cap-add', 'NET_ADMIN', '--entrypoint', '/bin/sh'],
                                  '-c', 'while [ ! -e /run/start-switch ]; do sleep 0.2; done; exec ll2s-entrypoint')
        addresses[name] = management
    attach(routers)
    for name in SWITCH_IPS:
        # Only the tagged campus management SVI can answer discovery, including on the return path.
        command('docker', 'exec', '-i', routers[name], 'sh', '-ec',
                'ip link set eth0 down; ip -4 addr flush dev eth0; mkdir -p /etc/ll2s; '
                'umask 077; cat > /etc/ll2s/startup.conf; touch /run/start-switch',
                stdin=switch_config(name, OBSERVER, community))
    for name in NETS:
        lines = ['frr defaults traditional', f'hostname {name}', 'interface eth0', ' no lldp transmit',
                 ' no lldp receive', 'exit', *router_config(name), f'snmp-server listen {addresses[name]}',
                 f'snmp-server source {addresses["collector"]}/32', f'snmp-server community {community} ro',
                 'snmp-server enable', 'lldp run', 'end']
        command('docker', 'exec', '-i', routers[name], 'sh', '-ec',
                "umask 027; cat > /etc/frr/frr.conf; chown frr:frr /etc/frr/frr.conf; "
                "sed -i 's/^isisd=no$/isisd=yes/' /etc/frr/daemons; touch /etc/frr/vtysh.conf; "
                "chmod 0644 /etc/frr/vtysh.conf; touch /run/start-frr",
                stdin='\n'.join(lines) + '\n')
    for name in ('R2', 'R3'):
        configure_existing(routers[name], [*router_config(name), 'lldp run'])
    observer_path(keeper, routers['R2'])
    check_campus(routers)
    check_rstp(routers)
    check_open_ports(routers)
