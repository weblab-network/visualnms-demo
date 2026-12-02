import unittest

from linux_services import services
from viewer import valid_services


class ServiceEvidence(unittest.TestCase):
    def test_real_membership_and_numbered_attachments(self):
        links = [{'ifname': 'VPN_C', 'linkinfo': {'info_kind': 'vrf'}},
                 {'ifname': 'eth4', 'master': 'VPN_C', 'ifalias': 'Site A', 'flags': ['UP']},
                 {'ifname': 'eth1', 'ifalias': 'Spare', 'flags': ['UP']},
                 {'ifname': 'eth2', 'ifalias': 'Old', 'flags': []}]
        addresses = [{'ifname': p, 'addr_info': [{'family': 'inet'}]} for p in ('eth4', 'eth2')]
        report = services(links, addresses)
        self.assertTrue(valid_services(report))
        self.assertEqual(report['vrfs'], [{'name': 'VPN_C', 'ports': ['eth4']}])
        self.assertEqual(report['customerInterfaces'], [{'name': 'Site A', 'port': 'eth4', 'vrfs': ['VPN_C']}])
        self.assertFalse(valid_services({'vrfs': [], 'customerInterfaces': [{'name': 42}]}))
