import unittest

from classic_ports import CLASSIC_PORTS
from campus import IPV4, LINKS, SWITCH_IPS, router_config, switch_config


class CampusConfigurationTests(unittest.TestCase):
    def test_cabling_has_no_shared_ports_and_spares_management_and_wan(self):
        ends = [(name, port) for a, ap, b, bp in LINKS for name, port in ((a, ap), (b, bp))]
        self.assertEqual(len(ends), 22)
        self.assertEqual(len(set(ends)), 22)
        self.assertFalse(any(port == 'eth0' for _, port in ends))
        self.assertFalse(any(name in ('R1', 'R2', 'R3') and port in ('eth1', 'eth2') for name, port in ends))

    def test_six_open_ports_are_switch_ports_outside_the_connected_graph(self):
        linked = {(name, port) for a, ap, b, bp in LINKS for name, port in ((a, ap), (b, bp))}
        open_ports = {(name, port) for name, port, _ in CLASSIC_PORTS}
        self.assertEqual(len(open_ports), 6)
        self.assertFalse(linked & open_ports)
        for name, port, label in CLASSIC_PORTS:
            self.assertIn(f'{name}_', label)
            config = switch_config(name, '192.0.2.2', 'test')
            self.assertIn(f'interface {port}\n switchport mode access\n no shutdown\nexit', config)
            self.assertNotIn(f'interface open-{port}', config)

    def test_tagged_router_ports_match_their_switch_trunks(self):
        for router, ports in IPV4.items():
            for port in ports:
                if '.' not in port:
                    continue
                parent, vlan = port.split('.')
                sw, sw_port = next((b, bp) for a, ap, b, bp in LINKS if (a, ap) == (router, parent))
                block = switch_config(sw, '192.0.2.2', 'test').split(f'interface {sw_port}\n')[1].split('exit')[0]
                self.assertIn('switchport mode trunk', block)
                allowed = next(line.split()[-1] for line in block.splitlines() if 'allowed vlan' in line)
                self.assertIn(vlan, allowed.split(','))

    def test_management_has_an_svi_and_a_route_back_through_r2(self):
        for name, ip in SWITCH_IPS.items():
            config = switch_config(name, '192.0.2.2', 'test')
            self.assertIn(f'management vlan 100\nmanagement ip address {ip}/24', config)
            self.assertIn('ip default-gateway 172.16.100.1', config)
            self.assertIn('snmp-server source 192.0.2.2/32', config)
            self.assertNotIn('interface eth0\n', config)
        self.assertIn(' ip address 172.16.100.1/24', router_config('R2'))
