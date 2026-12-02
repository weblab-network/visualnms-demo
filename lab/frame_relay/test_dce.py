"""Annex D and PVC cross-connect behavior, using manually encoded wire fixtures."""
import unittest

from dce import configuration, Switch


def fixture():
    ports = {f'R{i}': {'bind': ['127.0.0.1', 31000 + i], 'peer': ['127.0.0.1', 41000 + i]}
             for i in (1, 2, 3)}
    return {'ports': ports, 'circuits': [[['R1', 120], ['R2', 110]], [['R1', 130], ['R3', 110]],
                                         [['R2', 130], ['R3', 120]]]}


def poll(tx, ack, full=True):
    return bytes.fromhex('00 01 03 08 00 75 95 01 01') + bytes((0 if full else 1, 3, 2, tx, ack))


class FrameRelaySwitch(unittest.TestCase):
    def setUp(self):
        _, routes = configuration(fixture())
        self.switch = Switch(routes, timeout=5)

    def receive(self, port, packet, t):
        return self.switch.receive(port, packet, t)

    def start(self, routers=('R1', 'R2', 'R3')):
        for router in routers:
            self.receive(router, poll(1, 0), 0)
            self.receive(router, poll(2, 1), 1)

    def test_annex_d_status_layout_and_remote_status(self):
        _, first = self.receive('R1', poll(65, 0), 0)
        self.assertEqual(first.hex(' '), '00 01 03 08 00 7d 95 01 01 00 03 02 01 41 '
                                         '07 03 07 c0 80 07 03 08 90 80')
        self.receive('R1', poll(66, 1), 1)
        self.start(('R2',))
        _, update = self.receive('R1', poll(67, 2, full=False), 2)
        self.assertEqual(update.hex(' '), '00 01 03 08 00 7d 95 01 01 00 03 02 03 43 '
                                          '07 03 07 c0 82 07 03 08 90 80')
        _, steady = self.receive('R1', poll(68, 3, full=False), 3)
        self.assertEqual(steady.hex(' '), '00 01 03 08 00 7d 95 01 01 01 03 02 04 44')

    def test_circuit_rewrite_is_bidirectional_and_preserves_flags(self):
        # CR, FECN, BECN and DE set. Payload content has no effect on the cross-connect.
        ingress = bytes.fromhex('1e 8f 03 00 80 00 80 c2 00 07 aa bb cc')
        egress = bytes.fromhex('1a ef') + ingress[2:]
        self.assertIsNone(self.receive('R1', ingress, 0))
        self.start()
        self.assertEqual(self.receive('R1', ingress, 2), ('R2', egress))
        self.assertEqual(self.receive('R2', egress, 2), ('R1', ingress))
        self.assertEqual(self.receive('R3', egress, 2), ('R1', bytes.fromhex('22 2f') + ingress[2:]))
        # Absent DLCI, three-octet addresses, empty payload, reserved DLCI, malformed enquiry.
        for invalid in ('24 01 03', '1d 81 03', '1c 80 03', '1c 81', '00 f1 03', '00 01 03'):
            self.assertIsNone(self.receive('R1', bytes.fromhex(invalid), 2))

    def test_stale_or_duplicate_enquiries_do_not_extend_liveness(self):
        self.start()
        data = bytes.fromhex('1c 81 03 aa')
        # At t=1 line R2 received 2 as the DCE sequence in reply to its second enquiry.
        self.assertIsNone(self.receive('R2', poll(2, 1), 4))
        self.assertIsNotNone(self.receive('R2', poll(3, 99), 5))
        self.receive('R1', poll(3, 2), 5)
        self.receive('R3', poll(3, 2), 5)
        self.assertIsNone(self.receive('R1', data, 6))
        self.assertIsNone(self.receive('R2', bytes.fromhex('18 e1 03 aa'), 6))
        self.assertIsNotNone(self.receive('R1', bytes.fromhex('20 21 03 aa'), 6))
        _, down = self.receive('R1', poll(4, 3, full=False), 6)
        self.assertEqual(down[14:], bytes.fromhex('07 03 07 c0 80 07 03 08 90 82'))
        self.receive('R2', poll(4, 3), 7)
        self.assertEqual(self.receive('R1', data, 7), ('R2', bytes.fromhex('18 e1 03 aa')))
        _, up = self.receive('R1', poll(5, 4, full=False), 7)
        self.assertEqual(up[14:], bytes.fromhex('07 03 07 c0 82 07 03 08 90 82'))

    def test_expired_ack_or_restarted_peer_requires_fresh_handshake(self):
        self.start()
        self.receive('R2', poll(3, 2), 8)  # Echo of a response sent at t=1.
        self.assertFalse(self.switch.live('R2', 8))
        self.receive('R2', poll(4, 3), 9)
        self.assertTrue(self.switch.live('R2', 9))
        self.receive('R2', poll(1, 0), 10)
        self.assertFalse(self.switch.live('R2', 10))
        self.receive('R2', poll(2, 5), 11)
        self.assertTrue(self.switch.live('R2', 11))

    def test_sequence_wrap_and_invalid_lmi(self):
        last = 0
        for i in range(1, 260):
            seq = (i - 1) % 255 + 1
            _, response = self.receive('R1', poll(seq, last), i)
            last = response[12]
            self.assertEqual(last, seq)
        for bad in (poll(0, 1), poll(5, 1) + b'\x00', poll(5, 1)[:9] + b'\x02' + poll(5, 1)[10:]):
            self.assertIsNone(self.receive('R1', bad, 260))

    def test_reject_ambiguous_or_reserved_configuration(self):
        spec = fixture()
        spec['circuits'].append([['R1', 120], ['R3', 200]])
        with self.assertRaises(ValueError):
            configuration(spec)
        spec = fixture()
        spec['circuits'][0][0][1] = 0
        with self.assertRaises(ValueError):
            configuration(spec)
        spec = fixture()
        spec['ports']['R3']['bind'] = spec['ports']['R2']['bind']
        with self.assertRaises(ValueError):
            configuration(spec)


if __name__ == '__main__':
    unittest.main()
