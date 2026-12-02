"""DTE wire fixtures, independent of the Python DCE."""
import errno
import unittest
from unittest.mock import Mock

from dte import Circuit, address, enquiry, frame_dlci, next_sequence, status_report


class WireTest(unittest.TestCase):
    def test_frame_before_tap_admin_up(self):
        tap = Mock()
        tap.write.side_effect = [OSError(errno.EIO, 'TAP is down'), 14]
        circuit = Circuit('eth2', tap)
        circuit.deliver(bytes(14))
        self.assertEqual(circuit.rx_frames, 0)
        circuit.deliver(bytes(14))
        self.assertEqual(circuit.rx_frames, 1)

    def test_q922_address(self):
        for dlci, wire in ((110, '18 e1'), (120, '1c 81'), (130, '20 21'), (1007, 'f8 f1')):
            self.assertEqual(address(dlci), bytes.fromhex(wire))
            self.assertEqual(frame_dlci(address(dlci)), dlci)
        self.assertEqual(frame_dlci(bytes.fromhex('1e 8f')), 120)
        for malformed in (b'', b'\x00', bytes.fromhex('1d 81'), bytes.fromhex('1c 80')):
            self.assertIsNone(frame_dlci(malformed))

    def test_annex_d_enquiry_and_full_status(self):
        self.assertEqual(enquiry(65, 8).hex(), '0001030800759501010003024108')
        self.assertEqual(next_sequence(255), 1)
        frame = bytes.fromhex('00 01 03 08 00 7d 95 01 01 00 03 02 09 41 '
                              '07 03 07 c0 82 07 03 08 90 80')
        self.assertEqual(status_report(frame, 65), (9, {120: True, 130: False}))
        self.assertEqual(status_report(frame[:14], 65), (9, {}))  # Complete empty PVC report
        for damaged, ack in ((frame, 64), (frame, 0), (frame[:-1], 65), (frame[:10], 65),
                             (frame + frame[14:19], 65), (frame[:9] + b'\x01' + frame[10:], 65)):
            self.assertIsNone(status_report(damaged, ack))
