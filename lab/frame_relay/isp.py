"""An unnumbered HDLC spoke, an ISP route reflector and a local eBGP transit peer."""
import json
from pathlib import Path
import subprocess

from verify import command, inspect, wait_until

HERE = Path(__file__).resolve().parent
HDLC = ('R1', 'serial1', 'R7', 'serial0')
UPLINK = ('R7', 'eth1', 'Internet', 'eth1')
ISP_AS, TRANSIT_AS = 64496, 64497
CUSTOMER, SERVICE = '10.89.1.0/24', '198.18.0.53/32'
MIB = '.1.3.6.1.4.1.9.9.23.1.2.1.1'


def put(cid, path, text):
    command('docker', 'exec', '-i', cid, 'tee', path, stdin=text)


def install_endpoint(cid):
    for name in ('hdlc.py', 'cdp_mib.py', 'serial_line.py'):
        command('docker', 'cp', str(HERE / name), cid + ':/opt/' + name)
    # Extend the image's existing source-restricted read-only community with just
    # the CDP neighbor table. The image continues managing its own SNMP config.
    put(cid, '/etc/hdlc-cdp.conf', f'view weblab_monitor included {MIB}\n'
        f'pass {MIB} /usr/bin/python3 -I /opt/cdp_mib.py\n')
    command('docker', 'exec', cid, 'mv', '/usr/sbin/snmpd', '/usr/sbin/snmpd.net-snmp')
    put(cid, '/usr/sbin/snmpd', """#!/bin/sh
if [ "$#" = 5 ] && [ "$4" = "-c" ]; then
    exec /usr/sbin/snmpd.net-snmp "$1" "$2" "$3" -c "$5,/etc/hdlc-cdp.conf"
fi
exec /usr/sbin/snmpd.net-snmp "$@"
""")
    command('docker', 'exec', cid, 'chmod', '0755', '/usr/sbin/snmpd')


def enable_bgp(cid):
    command('docker', 'exec', cid, 'sed', '-i', 's/^bgpd=no$/bgpd=yes/', '/etc/frr/daemons')


def bgp(name):
    rid = '198.18.0.53' if name == 'Internet' else '10.0.0.' + name[1:]
    lines = []
    if name in ('R7', 'Internet'):
        inbound, outbound = (SERVICE, CUSTOMER) if name == 'R7' else (CUSTOMER, SERVICE)
        lines += [f'ip prefix-list FROM-PEER permit {inbound}', f'ip prefix-list TO-PEER permit {outbound}']
    lines += [f'router bgp {TRANSIT_AS if name == "Internet" else ISP_AS}', f' bgp router-id {rid}']
    peers = {'R1': ['10.0.0.2', '10.0.0.3', '10.0.0.7'], 'Internet': []}.get(name, ['10.0.0.1'])
    for peer in peers:
        lines += [f' neighbor {peer} remote-as {ISP_AS}', f' neighbor {peer} update-source lo']
    if name in ('R7', 'Internet'):
        external = '192.0.2.250' if name == 'R7' else '192.0.2.249'
        lines.append(f' neighbor {external} remote-as {TRANSIT_AS if name == "R7" else ISP_AS}')
    lines.append(' address-family ipv4 unicast')
    if name in ('R1', 'Internet'):
        lines.append(f'  network {CUSTOMER if name == "R1" else SERVICE}')
    for peer in peers:
        if name == 'R1':
            lines.append(f'  neighbor {peer} route-reflector-client')
        if name == 'R7':
            lines.append(f'  neighbor {peer} next-hop-self')
    if name in ('R7', 'Internet'):
        lines += [f'  neighbor {external} prefix-list FROM-PEER in', f'  neighbor {external} prefix-list TO-PEER out']
    return lines + [' exit-address-family', 'exit']


def provision(container, address, routers, addresses, frr_image, community, line_dir):
    for name in ('R7', 'Internet'):
        options = ['--cap-add', 'NET_ADMIN', '--cap-add', 'SYS_ADMIN', '--entrypoint', '/bin/sh']
        if name == 'R7':
            options += ['--device', '/dev/net/tun', '--mount', f'type=bind,src={line_dir},dst=/run/isp-line']
        cid = routers[name] = container(name, frr_image, options, '-c',
            'while [ ! -e /run/start-frr ]; do sleep 0.2; done; exec /usr/lib/frr/docker-start')
        addresses[name] = address(cid)
        enable_bgp(cid)
    install_endpoint(routers['R7'])
    for name, interface in [('R1', 'serial1'), ('R7', 'serial0')]:
        cid = routers[name]
        command('docker', 'exec', '-d', cid, 'python3', '/opt/hdlc.py', interface, *(['--offer'] if name == 'R1' else []))
        def ready():
            probe = 'test -S /run/isp-line/line.sock' if name == 'R1' else 'test -d /sys/class/net/serial0'
            return subprocess.run(['docker', 'exec', cid, 'sh', '-c', probe], capture_output=True).returncode == 0
        wait_until(name + ' HDLC interface', ready, 15)
    pids = {n: str(inspect('container', routers[n])['State']['Pid']) for n in ('R7', 'Internet')}
    command('ip', 'link', 'add', 'name', 'eth1', 'netns', pids['R7'], 'type', 'veth', 'peer', 'name', 'eth1', 'netns', pids['Internet'])
    for name, octet in [('R7', 249), ('Internet', 250)]:
        cid = routers[name]
        command('docker', 'exec', cid, 'ip', 'link', 'set', 'eth1', 'up')
        lines = ['frr defaults traditional', f'hostname {name}', 'interface eth0', ' no lldp transmit',
                 ' no lldp receive', 'exit', 'interface eth1', f' ip address 192.0.2.{octet}/30', 'exit',
                 'interface lo', ' ip address ' + ('10.0.0.7/32' if name == 'R7' else SERVICE), 'exit',
                 f'snmp-server listen {addresses[name]}', f'snmp-server source {addresses["collector"]}/32',
                 f'snmp-server community {community} ro', 'snmp-server enable', 'lldp run', *bgp(name), 'end']
        command('docker', 'exec', '-i', cid, 'sh', '-ec',
                'umask 027; cat > /etc/frr/frr.conf; chown frr:frr /etc/frr/frr.conf; touch /etc/frr/vtysh.conf /run/start-frr',
                stdin='\n'.join(lines)+'\n')
    wait_until('R7 loopback', lambda: '10.0.0.7/32' in command('docker', 'exec', routers['R7'], 'ip', '-4', 'addr', 'show', 'lo'), 30)
    for name, iface, local, peer in [('R1', 'serial1', '10.0.0.1', '10.0.0.7'), ('R7', 'serial0', '10.0.0.7', '10.0.0.1')]:
        command('docker', 'exec', routers[name], 'ip', 'addr', 'add', local, 'peer', peer+'/32', 'dev', iface)
    from campus import configure_existing
    for name in ('R1', 'R2', 'R3'):
        lines = bgp(name)
        if name == 'R1':
            lines += ['ip prefix-list SERIAL-PEER permit 10.0.0.7/32', 'route-map SERIAL-PEER permit 10',
                      ' match ip address prefix-list SERIAL-PEER', 'exit', 'router isis CORE',
                      ' redistribute ipv4 connected level-1 route-map SERIAL-PEER',
                      ' redistribute ipv4 connected level-2 route-map SERIAL-PEER', 'exit']
        configure_existing(routers[name], lines)
    check(routers)


def check(routers):
    def selected(name, prefix):
        data = json.loads(command('docker', 'exec', routers[name], 'vtysh', '-c', f'show bgp ipv4 unicast {prefix} json'))
        return next((p for p in data.get('paths', []) if p.get('bestpath', {}).get('overall')), {})
    def converged():
        for name in ('R1', 'R2', 'R3', 'R7'):
            path = selected(name, SERVICE)
            if path.get('aspath', {}).get('string') != str(TRANSIT_AS):
                return False
            if name in ('R2', 'R3') and ('10.0.0.1' not in path.get('clusterList', {}).get('list', [])
                                         or path.get('originatorId') != '10.0.0.7'):
                return False
        return selected('Internet', CUSTOMER).get('aspath', {}).get('string') == str(ISP_AS)
    wait_until('iBGP reflection and both eBGP export policies', converged, 100)
    for name, peer, prefix in [('R7', '192.0.2.250', CUSTOMER), ('Internet', '192.0.2.249', SERVICE)]:
        advertised = command('docker', 'exec', routers[name], 'vtysh', '-c',
                             f'show bgp ipv4 unicast neighbors {peer} advertised-routes json')
        if set(json.loads(advertised)['advertisedRoutes']) != {prefix}:
            raise RuntimeError(f'{name} advertised an unexpected prefix to {peer}')
    for name, interface, remote in [('R1', 'serial1', '10.0.0.7'), ('R7', 'serial0', '10.0.0.1')]:
        route = json.loads(command('docker', 'exec', routers[name], 'ip', '-j', 'route', 'get', remote))[0]
        if route['dev'] != interface or route.get('prefsrc') != ('10.0.0.1' if name == 'R1' else '10.0.0.7'):
            raise RuntimeError(f'{name} did not select its borrowed loopback on {interface}')
        command('docker', 'exec', routers[name], 'ping', '-c', '3', '-W', '1', remote)
    command('docker', 'exec', routers['R1'], 'ping', '-I', '10.89.1.1', '-c', '3', '-W', '2', '198.18.0.53')
    command('docker', 'exec', routers['Internet'], 'ping', '-I', '198.18.0.53', '-c', '3', '-W', '2', '10.89.1.2')
    print('Loopback-borrowed HDLC forwarded in both directions. R2/R3 learned the transit prefix via R1; '
          'the emulated Internet reached the customer PC over eBGP and HDLC.', flush=True)
