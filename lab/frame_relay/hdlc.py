"""IPv4 and CDP over a point-to-point software HDLC line."""
import argparse
from contextlib import ExitStack
import errno
import fcntl
import json
import os
from pathlib import Path
import selectors
import socket
import struct
import subprocess
import time

from serial_line import Line, offer_line, switch_fd

IP = bytes.fromhex('0f 00 08 00')
CDP = bytes.fromhex('8f 00 20 00')
CACHE = Path('/run/hdlc-neighbor.json')
TTL = 15


def checksum(data):
    padded = data + bytes(len(data) % 2)
    total = sum(v[0] for v in struct.iter_unpack('!H', padded))
    while total >> 16:
        total = (total & 65535) + (total >> 16)
    return 65535 - total


def advertisement(host, port):
    fields = ((1, host.encode()), (3, port.encode()), (4, bytes.fromhex('00000001')), (6, b'Linux'))
    data = b''.join(struct.pack('!HH', kind, len(value) + 4) + value for kind, value in fields)
    packet = bytes((2, TTL, 0, 0)) + data
    return CDP + packet[:2] + struct.pack('!H', checksum(packet)) + data


def neighbor(packet):
    if len(packet) < 4 or packet[0] not in (1, 2) or not packet[1] or checksum(packet):
        return None
    pos = 4
    fields = {}
    while pos < len(packet):
        if pos + 4 > len(packet):
            return None
        kind, length = struct.unpack_from('!HH', packet, pos)
        if length < 4 or pos + length > len(packet):
            return None
        if kind in (1, 3, 6):
            value = packet[pos + 4:pos + length]
            if not (0 < len(value) <= 64 and all(33 <= c < 127 for c in value)):
                return None
            fields[kind] = value.decode('ascii')
        pos += length
    if 1 in fields and 3 in fields:
        return {'device': fields[1], 'port': fields[3], 'platform': fields.get(6), 'expires': time.monotonic() + packet[1]}


def endpoint(port, directory, offer):
    with ExitStack() as stack:
        sel = stack.enter_context(selectors.DefaultSelector())
        tun = stack.enter_context(open('/dev/net/tun', 'r+b', buffering=0))
        fcntl.ioctl(tun, 0x400454ca, struct.pack('16sH22x', port.encode(), 0x9001))  # TUN, NO_PI, EXCL
        fcntl.ioctl(tun, 0x400454cd, 513)  # ARPHRD_CISCO
        subprocess.run(['ip', 'link', 'set', 'dev', port, 'up'], check=True)
        os.set_blocking(tun.fileno(), False)
        index = socket.if_nametoindex(port)
        iface = Path('/sys/class/net') / port
        CACHE.unlink(missing_ok=True)

        def receive(frame):
            if frame[:4] == IP and frame[4:5] and frame[4] >> 4 == 4:
                try:
                    tun.write(frame[4:])
                except OSError as error:
                    if error.errno not in (errno.EAGAIN, errno.EIO):
                        raise
            elif frame[:4] == CDP and is_up():
                entry = neighbor(frame[4:])
                if entry:
                    temporary = CACHE.with_suffix('.next')
                    temporary.write_text(json.dumps({**entry, 'ifindex': index}))
                    temporary.replace(CACHE)

        def is_up():
            return int((iface / 'flags').read_text(), 16) & 1

        if offer:
            line = offer_line(stack, sel, directory, receive)
        else:
            fd = switch_fd(directory / 'line.sock')
            stack.callback(os.close, fd)
            line = Line(fd, sel, receive)

        def outbound(mask):
            packet = tun.read(4096)
            if packet and packet[0] >> 4 == 4:
                line.send(IP + packet)

        sel.register(tun, selectors.EVENT_READ, outbound)
        next_ad = 0
        while True:
            if time.monotonic() >= next_ad:
                if is_up():
                    line.send(advertisement(socket.gethostname(), port))
                next_ad = time.monotonic() + 4
            for key, mask in sel.select(max(0, next_ad - time.monotonic())):
                key.data(mask)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('interface', choices=('serial0', 'serial1'))
    parser.add_argument('--offer', action='store_true')
    args = parser.parse_args()
    endpoint(args.interface, Path('/run/isp-line'), args.offer)
