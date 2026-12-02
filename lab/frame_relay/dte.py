#!/usr/bin/env python3
"""One emulated synchronous WAN access line, with a Linux TAP per bridged Frame Relay PVC."""
import argparse
from contextlib import ExitStack
import errno
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import selectors
import socket
import struct
import tempfile
import time

# RFC 2427 bridged Ethernet, without the LAN FCS. UDP carries one complete Q.922 frame.
BRIDGED = bytes.fromhex('03 00 80 00 80 c2 00 07')
# DLCI 0, UI, Q.933, call reference 0, ANSI T1.617 Annex D message and locking shift.
ENQUIRY = bytes.fromhex('00 01 03 08 00 75 95')
STATUS = bytes.fromhex('00 01 03 08 00 7d 95')
POLL_SECONDS = 2
TRANSIENT = {errno.EAGAIN, errno.ENOBUFS, errno.ECONNREFUSED, errno.ENETDOWN, errno.ENXIO, errno.ENETUNREACH,
             errno.EHOSTUNREACH, errno.EMSGSIZE}


def address(dlci):
    return bytes(((dlci >> 4) << 2, ((dlci & 15) << 4) | 1))


def frame_dlci(frame):
    if len(frame) < 2 or frame[0] & 1 or not frame[1] & 1:
        return None
    return ((frame[0] >> 2) << 4) | (frame[1] >> 4)


def next_sequence(value):
    return value % 255 + 1


def enquiry(sequence, received):
    # Request a full report each poll so removals and new PVCs are observable promptly.
    return ENQUIRY + bytes((1, 1, 0, 3, 2, sequence, received))


def status_report(frame, expected_ack):
    """Return the switch sequence and advertised PVCs on a fresh complete full-status reply."""
    if not expected_ack or not frame.startswith(STATUS):
        return None
    pos = len(STATUS)
    report = sequence = None
    circuits = {}
    while pos < len(frame):
        if pos + 2 > len(frame):
            return None
        kind, size = frame[pos:pos + 2]
        value = frame[pos + 2:pos + 2 + size]
        if len(value) != size:
            return None
        if kind == 1:
            if report is not None or value != b'\x00':
                return None
            report = value
        elif kind == 3:
            if sequence is not None or len(value) != 2 or not value[0] or value[1] != expected_ack:
                return None
            sequence = value[0]
        elif kind == 7:
            if len(value) != 3 or not value[1] & 0x80 or not value[2] & 0x80:
                return None
            dlci = ((value[0] & 0x3f) << 4) | ((value[1] >> 3) & 15)
            if dlci in circuits:
                return None
            circuits[dlci] = bool(value[2] & 2) and not value[2] & 4
        pos += size + 2
    return (sequence, circuits) if sequence is not None and report is not None else None


class Circuit:
    def __init__(self, name, tap):
        self.name = name
        self.tap = tap
        # This TAP is the local Ethernet handoff. Remote PVC/LMI state gates both
        # forwarding directions without tearing down the router's local interface.
        self.active = False
        self.tx_frames = self.rx_frames = 0

    def state(self):
        return {'interface':self.name, 'state':'active' if self.active else 'inactive',
                'tx_frames':self.tx_frames, 'rx_frames':self.rx_frames}

    def deliver(self, ethernet):
        if len(ethernet) < 14:
            return
        try:
            if self.tap.write(ethernet) == len(ethernet):
                self.rx_frames += 1
        except OSError as error:
            # A live PVC can receive before Linux brings its TAP up.
            if error.errno != errno.EIO:
                raise


def write_status(path, state):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.fr-status-', delete=False) as out:
        name = out.name
        try:
            json.dump(state, out, separators=(',', ':'))
            out.write('\n')
            # Only telemetry resides here. The viewer holds a directory FD inside the private lab.
            os.fchmod(out.fileno(), 0o644)
            out.close()
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)


def endpoint(value):
    try:
        host, port = value.rsplit(':', 1)
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
        return str(ipaddress.IPv4Address(host)), port
    except ValueError as error:
        raise argparse.ArgumentTypeError('Expected IPv4:port') from error


def mapping(value):
    try:
        dlci, name = value.split(':', 1)
        dlci = int(dlci)
        if not 16 <= dlci <= 1007 or not re.fullmatch('[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}', name):
            raise ValueError
        return dlci, name
    except ValueError as error:
        raise argparse.ArgumentTypeError('Expected DLCI (16–1007) and TAP name, e.g. 120:eth1') from error


def run(args):
    with ExitStack() as stack:
        selector = stack.enter_context(selectors.DefaultSelector())
        if args.serial_dir:
            from serial_line import router_port
            wire = router_port(stack, selector, args.serial_dir)
        else:
            wire = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            wire.bind(args.bind)
            wire.connect(args.peer)
        wire.setblocking(False)
        selector.register(wire, selectors.EVENT_READ)
        circuits = {}
        for dlci, name in args.pvc:
            tap = stack.enter_context(open('/dev/net/tun', 'r+b', buffering=0))
            # TUNSETIFF, IFF_TAP | IFF_NO_PI | IFF_TUN_EXCL. Only create new interfaces.
            fcntl.ioctl(tap, 0x400454ca, struct.pack('16sH22x', name.encode(), 0x9002))
            os.set_blocking(tap.fileno(), False)
            circuits[dlci] = Circuit(name, tap)
            selector.register(tap, selectors.EVENT_READ, dlci)

        tx_seq = rx_seq = pending = sent = received = 0
        last_reply = None
        next_poll = next_status = 0
        while True:
            now = time.monotonic()
            if last_reply is not None and now - last_reply >= 3 * POLL_SECONDS:
                last_reply = None
                rx_seq = 0
                for pvc in circuits.values():
                    pvc.active = False
            if now >= next_poll:
                next_poll = now + POLL_SECONDS
                tx_seq = next_sequence(tx_seq)
                pending = tx_seq
                try:
                    wire.send(enquiry(tx_seq, rx_seq))
                    sent += 1
                except OSError as error:
                    if error.errno not in TRANSIENT:
                        raise
            if now >= next_status:
                next_status = now + 1
                write_status(args.status, {'updated':time.time(), 'lmi':{
                    **({'interface': 'serial0'} if args.serial_dir else {}),
                    'type':'ANSI Annex D', 'state':'up' if last_reply is not None else 'down',
                    'sent':sent, 'received':received, 'tx_sequence':tx_seq, 'rx_sequence':rx_seq},
                    'pvcs':{d:c.state() for d,c in circuits.items()}})
            for event, mask in selector.select(max(0, min(next_poll, next_status) - time.monotonic())):
                try:
                    if callable(event.data):
                        event.data(mask)
                    elif event.fileobj is wire:
                        frame = wire.recv(65535)
                        dlci = frame_dlci(frame)
                        if dlci == 0:
                            reply = status_report(frame, pending)
                            if reply is not None:
                                rx_seq, advertised = reply
                                pending = 0
                                last_reply = time.monotonic()
                                received += 1
                                for number, pvc in circuits.items():
                                    pvc.active = advertised.get(number, False)
                        elif dlci in circuits and circuits[dlci].active and frame.startswith(BRIDGED, 2):
                            circuits[dlci].deliver(frame[2 + len(BRIDGED):])
                    else:
                        dlci = event.data
                        ethernet = event.fileobj.read(65535)
                        if ethernet and circuits[dlci].active:
                            wire.send(address(dlci) + BRIDGED + ethernet)
                            circuits[dlci].tx_frames += 1
                except OSError as error:
                    if error.errno not in TRANSIENT:
                        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument('--bind', type=endpoint)
    transport.add_argument('--serial-dir', type=Path)
    parser.add_argument('--peer', type=endpoint)
    parser.add_argument('--pvc', type=mapping, action='append', required=True)
    parser.add_argument('--status', type=Path, required=True)
    args = parser.parse_args()
    if bool(args.bind) != bool(args.peer):
        parser.error('UDP lines require --bind and --peer together')
    if len(dict(args.pvc)) != len(args.pvc) or len({name for _,name in args.pvc}) != len(args.pvc):
        parser.error('Each PVC needs a unique local DLCI and TAP')
    run(args)


if __name__ == '__main__':
    main()
