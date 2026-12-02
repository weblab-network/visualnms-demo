import unittest

from cdp_mib import BASE, lookup
from hdlc import advertisement, neighbor


class HDLCDiscovery(unittest.TestCase):
    def test_learned_neighbor_and_mib_expiry(self):
        message = advertisement('R7', 'serial0')
        entry = neighbor(message[4:])
        self.assertEqual((entry['device'], entry['port']), ('R7', 'serial0'))
        entry['ifindex'] = 5
        port_oid = BASE + (7, 5, 1)
        self.assertEqual(lookup('-g', port_oid, entry, entry['expires'] - 1)[2], 'serial0')
        self.assertIsNone(lookup('-g', port_oid, entry, entry['expires']))
        self.assertIsNone(neighbor(message[4:-1]))
        self.assertIsNone(neighbor(bytes([message[4] ^ 16]) + message[5:]))
