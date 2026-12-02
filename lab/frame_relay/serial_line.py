"""Virtual synchronous HDLC access line carried as packed wire bits over a raw PTY."""
import binascii
from contextlib import ExitStack
import errno
import fcntl
import os
from pathlib import Path
import pty
import selectors
import socket
import struct
import subprocess
import termios
import time
import tty

FLAG = b'01111110'
MAX_FRAME = 2048
MAX_BITS = (MAX_FRAME + 2) * 10
REVERSE = bytes(int(f'{i:08b}'[::-1], 2) for i in range(256))
HDLC = 0x0019  # Linux ETH_P_HDLC
PI = struct.pack('!HH', 0, HDLC)


def bits(data):
    value = int.from_bytes(data.translate(REVERSE), 'big')
    return format(value, f'0{len(data) * 8}b').encode('ascii')


def octets(digits):
    return int(digits, 2).to_bytes(len(digits) // 8, 'big').translate(REVERSE)


def fcs(data):
    crc = binascii.crc_hqx(data.translate(REVERSE), 0xffff) ^ 0xffff
    return crc.to_bytes(2, 'big').translate(REVERSE)


def encode(frame):
    if not 2 <= len(frame) <= MAX_FRAME:
        raise ValueError('Invalid Q.922 frame length')
    stuffed = bits(frame + fcs(frame)).replace(b'11111', b'111110')
    packet = FLAG + stuffed + FLAG
    # Mark idle between frames; each subsequent opening flag starts at an octet boundary.
    return octets(packet + b'1' * (16 + (-len(packet) % 8)))


class Decoder:
    def __init__(self):
        self.buffer = b''
        self.in_frame = False
        self.errors = 0

    def feed(self, data):
        if not data:
            return []
        parts = (self.buffer + bits(data)).split(FLAG)
        self.buffer = parts.pop()
        frames = []
        for body in parts:
            if self.in_frame and body and body.strip(b'1'):
                payload = body.replace(b'111110', b'11111')
                if (len(body) > MAX_BITS or not 32 <= len(payload) <= (MAX_FRAME + 2) * 8
                        or len(payload) % 8 or payload.replace(b'11111', b'111110') != body):
                    self.errors += 1
                else:
                    block = octets(payload)
                    if block[-2:] == fcs(block[:-2]):
                        frames.append(block[:-2])
                    else:
                        self.errors += 1
            self.in_frame = True
        if not self.in_frame or len(self.buffer) > MAX_BITS:
            self.errors += int(self.in_frame)
            self.in_frame = False
            self.buffer = self.buffer[-7:]
        return frames


class Line:
    """Bounded, nonblocking serial output. Preserve partially written frame boundaries."""
    def __init__(self, fd, selector, receive):
        self.fd, self.selector, self.receive = fd, selector, receive
        self.decoder = Decoder()
        self.pending = bytearray()
        os.set_blocking(fd, False)
        selector.register(fd, selectors.EVENT_READ, self.service)

    def send(self, frame):
        if len(self.pending) > 65536 or not 2 <= len(frame) <= MAX_FRAME:
            return
        self.pending.extend(encode(frame))
        self.selector.modify(self.fd, selectors.EVENT_READ | selectors.EVENT_WRITE, self.service)

    def service(self, mask):
        if mask & selectors.EVENT_READ:
            try:
                data = os.read(self.fd, 8192)
                if not data:
                    raise OSError(errno.EIO, "Serial line closed")
            except BlockingIOError:
                data = b''
            for frame in self.decoder.feed(data):
                self.receive(frame)
        if mask & selectors.EVENT_WRITE and self.pending:
            try:
                del self.pending[:os.write(self.fd, self.pending)]
            except BlockingIOError:
                return
            if not self.pending:
                self.selector.modify(self.fd, selectors.EVENT_READ, self.service)


def router_port(stack, selector, directory):
    # All Q.922 frames cross the Linux parent interface, in both directions. The
    # protocol-info prefix lets a TUN device carry a non-IP link protocol.
    device = stack.enter_context(open('/dev/net/tun', 'r+b', buffering=0))
    fcntl.ioctl(device, 0x400454ca, struct.pack('16sH22x', b'serial0', 0x8001))  # TUNSETIFF: TUN | EXCL
    fcntl.ioctl(device, 0x400454cd, 15)  # TUNSETLINK: ARPHRD_DLCI (Frame Relay)
    subprocess.run(['ip', 'link', 'set', 'serial0', 'mtu', '1600', 'up'], check=True)
    os.set_blocking(device.fileno(), False)

    def ingress(frame):
        try:
            device.write(PI + frame)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EIO):
                raise

    line = offer_line(stack, selector, directory, ingress)

    def egress(mask):
        packet = device.read(4096)
        if packet and packet[2:4] == PI[2:4]:
            line.send(packet[4:])

    selector.register(device, selectors.EVENT_READ, egress)
    upper = stack.enter_context(socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(HDLC)))
    upper.bind(('serial0', HDLC))
    return upper


def offer_line(stack, selector, directory, ingress):
    master, slave = pty.openpty()
    stack.callback(os.close, master)
    stack.callback(os.close, slave)
    tty.setraw(slave)
    line = Line(slave, selector, ingress)
    # Pass a duplicate of the DCE end once per connection. No data frames go
    # through this socket. The switch can restart and reclaim the same line.
    path = directory / 'line.sock'
    listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET))
    path.unlink(missing_ok=True)
    listener.bind(str(path))
    stack.callback(path.unlink, missing_ok=True)
    os.chown(path, -1, 65534)  # Dedicated unprivileged switch in the shared fixture mount.
    os.chmod(path, 0o660)
    listener.listen(1)
    def offer(mask):
        conn, _ = listener.accept()
        with conn:
            termios.tcflush(slave, termios.TCIOFLUSH)
            line.pending.clear()
            selector.modify(slave, selectors.EVENT_READ, line.service)
            line.decoder = Decoder()
            try:
                socket.send_fds(conn, [b'L'], [master])
            except (BrokenPipeError, ConnectionResetError):
                pass
    selector.register(listener, selectors.EVENT_READ, offer)
    return line


def switch_fd(path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(1)
        client.connect(str(path))
        data, fds, flags, _ = socket.recv_fds(client, 1, 1)
        if data == b'L' and len(fds) == 1 and not flags & socket.MSG_CTRUNC and os.isatty(fds[0]):
            return fds[0]
        for fd in fds:
            os.close(fd)
        raise ValueError('Expected one serial PTY descriptor')


def serve_switch(ports, switch, directory, refresh):
    with ExitStack() as stack:
        sel = stack.enter_context(selectors.DefaultSelector())
        lines = {}
        def deliver(port, frame):
            out = switch.receive(port, frame, time.monotonic())
            if out and out[0] in lines:
                lines[out[0]].send(out[1])
        while True:
            refresh()
            for port in ports.keys() - lines.keys():
                try:
                    fd = switch_fd(directory / port / 'line.sock')
                except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
                    continue
                lines[port] = Line(fd, sel, lambda frame, p=port: deliver(p, frame))
            try:
                for key, mask in sel.select(0.5):
                    try:
                        key.data(mask)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        port = next(p for p, line in lines.items() if line.fd == key.fd)
                        sel.unregister(key.fd)
                        os.close(lines.pop(port).fd)
            except BaseException:
                for line in lines.values():
                    os.close(line.fd)
                raise


def verify_frames(dlcis):
    """Observe LMI and both PVCs at the router's shared Linux Frame Relay interface."""
    interface = Path('/sys/class/net/serial0')
    if (interface / 'type').read_text().strip() != '15':
        raise RuntimeError('Expected a Linux Frame Relay interface')
    remaining = {0, *map(int, dlcis)}
    deadline = time.monotonic() + 15
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(HDLC)) as observer:
        observer.bind(('serial0', HDLC))
        while remaining:
            observer.settimeout(max(0.01, deadline - time.monotonic()))
            frame = observer.recv(4096)
            if len(frame) >= 3 and not frame[0] & 1 and frame[1] & 1:
                remaining.discard((frame[0] >> 2) << 4 | frame[1] >> 4)
            if remaining and time.monotonic() >= deadline:
                raise RuntimeError(f'Missing DLCIs on serial0: {sorted(remaining)}')
    for counter in ('rx_packets', 'tx_packets'):
        if int((interface / 'statistics' / counter).read_text()) <= 0:
            raise RuntimeError(f'Missing serial0 {counter}')
