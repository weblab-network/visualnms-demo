import os
import pty
import tty
import unittest

from serial_line import Decoder, FLAG, bits, encode, fcs, octets


class SerialWireTest(unittest.TestCase):
    def test_wire_order_and_crc_and_fragmented_pty_stream(self):
        self.assertEqual(fcs(b'123456789'), bytes.fromhex('6e90'))
        frames = [bytes.fromhex('0001030800759501010003020100'), bytes(range(256)), b'\xff'*100]
        stream = b''.join(encode(frame) for frame in frames)
        master, slave = pty.openpty()
        try:
            tty.setraw(slave)
            self.assertEqual(os.write(master, stream), len(stream))
            decoder = Decoder()
            received, left = [], len(stream)
            while left:
                chunk = os.read(slave, min(7, left))
                received.extend(decoder.feed(chunk))
                left -= len(chunk)
            self.assertEqual(received, frames)
            self.assertEqual(decoder.errors, 0)
        finally:
            os.close(slave)
            os.close(master)

    def test_corruption_discard_and_resync(self):
        frame = bytes.fromhex('0001030800759501010003020100')
        pkt = bytearray(encode(frame))
        pkt[3] ^= 0x10
        decoder = Decoder()
        self.assertEqual(decoder.feed(bytes(pkt) + encode(frame)), [frame])
        self.assertEqual(decoder.errors, 1)
        decoder.feed(b'\x00' * 10000)
        self.assertLessEqual(len(decoder.buffer), 7)
        self.assertEqual(decoder.feed(encode(frame)), [frame])
