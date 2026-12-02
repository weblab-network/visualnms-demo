#!/usr/bin/env python3
"""Static Frame Relay PVC switch. Serial and UDP access lines share the same Annex D and PVC switching engine."""
import argparse
from contextlib import ExitStack
from dataclasses import dataclass
import errno
from ipaddress import IPv4Address
import json
import math
from pathlib import Path
import selectors
import signal
import re
import socket
import time

# Two-octet Q.922 address for DLCI 0, UI, Q.933, call reference 0,
# STATUS ENQUIRY / STATUS, followed by the ANSI T1.617 Annex D locking shift.
ENQUIRY = bytes.fromhex('00 01 03 08 00 75 95')
STATUS = bytes.fromhex('00 01 03 08 00 7d 95')
TRANSIENT = {errno.EAGAIN, errno.ENOBUFS, errno.ECONNREFUSED, errno.EHOSTUNREACH,
             errno.ENETDOWN, errno.ENETUNREACH, errno.EMSGSIZE}


def udp_address(pair):
    if not isinstance(pair, list) or len(pair) != 2:
        raise ValueError('UDP endpoints require [IPv4, port]')
    host, port = pair
    if not isinstance(host, str) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Invalid UDP address or port')
    ip = IPv4Address(host)
    if ip.is_unspecified or ip.is_multicast or int(ip) == 0xffffffff:
        raise ValueError('Bind and peer addresses must be explicit unicast IPv4 addresses')
    return str(ip), port


def configuration(spec):
    if not isinstance(spec, dict) or set(spec) != {'ports', 'circuits'}:
        raise ValueError('Expected ports and circuits')
    if not isinstance(spec['ports'], dict) or len(spec['ports']) < 2:
        raise ValueError('Expected at least two ports')
    ports = {}
    bindings = set()
    for name, entry in spec['ports'].items():
        if isinstance(name, str) and re.fullmatch(r'R[1-3]', name) and entry == {'serial': True}:
            ports[name] = None
            continue
        if not isinstance(name, str) or not name or not isinstance(entry, dict) or set(entry) != {'bind', 'peer'}:
            raise ValueError('Each named port requires a bind and peer address')
        bind, peer = udp_address(entry['bind']), udp_address(entry['peer'])
        if bind in bindings or bind == peer:
            raise ValueError('Each line requires a separate local bind and remote peer')
        bindings.add(bind)
        ports[name] = (bind, peer)

    if not isinstance(spec['circuits'], list) or not spec['circuits']:
        raise ValueError('Expected at least one circuit')
    routes = {name: {} for name in ports}
    for circuit in spec['circuits']:
        if not isinstance(circuit, list) or len(circuit) != 2:
            raise ValueError('A circuit requires two ends')
        for end in circuit:
            if not isinstance(end, list) or len(end) != 2:
                raise ValueError('Expected a [port, DLCI] pair at each end')
            name, dlci = end
            if not isinstance(name, str) or name not in ports or type(dlci) is not int or not 16 <= dlci <= 1007:
                raise ValueError('Unknown port or invalid user DLCI')
            if dlci in routes[name]:
                raise ValueError('Port/DLCI is already in use')
        (left, a), (right, b) = circuit
        if left == right:
            raise ValueError('A PVC must join two different ports')
        routes[left][a] = (right, b)
        routes[right][b] = (left, a)
    return ports, routes


@dataclass
class Line:
    tx: int = 0
    last_request: bytes = b''
    sent_at: float = -math.inf
    verified_at: float = -math.inf
    reported: tuple = ()


class Switch:
    def __init__(self, routes, timeout):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Line timeout must be finite and positive')
        self.routes = routes
        self.lines = {port: Line() for port in routes}
        self.timeout = timeout

    def live(self, port, now):
        return now - self.lines[port].verified_at < self.timeout

    def enquiry(self, port, frame, now):
        if len(frame) != 14 or not frame.startswith(ENQUIRY + b'\x01\x01') or frame[10:12] != b'\x03\x02':
            return None
        report, tx, ack = frame[9], frame[12], frame[13]
        if report not in (0, 1) or tx == 0:
            return None
        line = self.lines[port]
        recent = now - line.sent_at < self.timeout
        if recent and line.last_request[12:14] == frame[12:14]:
            return None
        # Only a fresh echo of our last sequence verifies the bidirectional line.
        # A stale incoming poll can elicit a reply but cannot keep a PVC active.
        verified = ack != 0 and ack == line.tx and recent and tx != line.last_request[12]
        if verified:
            line.verified_at = now
        elif ack == 0:
            line.verified_at = -math.inf
        line.tx = line.tx % 255 + 1
        line.last_request, line.sent_at = frame, now
        local_up = self.live(port, now)
        states = tuple((dlci, local_up and self.live(peer, now))
                       for dlci, (peer, _) in sorted(self.routes[port].items()))
        # Promote an integrity-only request to a full report when status changes.
        full = report == 0 or not verified or states != line.reported
        response = bytearray(STATUS)
        response.extend((1, 1, 0 if full else 1, 3, 2, line.tx, tx))
        if full:
            for dlci, active in states:
                response.extend((7, 3, dlci >> 4, 0x80 | (dlci & 15) << 3, 0x82 if active else 0x80))
            line.reported = states
        return port, bytes(response)

    def receive(self, port, frame, now):
        if len(frame) < 3 or frame[0] & 1 or not frame[1] & 1:
            return None
        dlci = ((frame[0] >> 2) << 4) | frame[1] >> 4
        if dlci == 0:
            return self.enquiry(port, frame, now)
        target = self.routes[port].get(dlci)
        if target is None or not self.live(port, now) or not self.live(target[0], now):
            return None
        peer, out_dlci = target
        # Preserve C/R, FECN, BECN, DE and both EA bits when replacing the local DLCI.
        address = bytes(((out_dlci >> 4) << 2 | (frame[0] & 3),
                         (out_dlci & 15) << 4 | (frame[1] & 15)))
        return peer, address + frame[2:]


def serve(ports, switch):
    with ExitStack() as stack:
        selector = stack.enter_context(selectors.DefaultSelector())
        sockets = {}
        for port, (bind, peer) in ports.items():
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            sock.bind(bind)
            sock.connect(peer)  # Kernel rejects datagrams from other addresses or ports.
            sock.setblocking(False)
            selector.register(sock, selectors.EVENT_READ, port)
            sockets[port] = sock
        while True:
            for key, _ in selector.select():
                try:
                    frame = key.fileobj.recv(65535)
                    out = switch.receive(key.data, frame, time.monotonic())
                    if out is not None:
                        port, data = out
                        sockets[port].send(data)
                except OSError as error:
                    if error.errno not in TRANSIENT:
                        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--timeout', type=float, default=35, help='Seconds before an unverified line expires')
    parser.add_argument('--serial-dir', type=Path, help='Directory containing the three serial access lines')
    args = parser.parse_args()
    try:
        ports, routes = configuration(json.loads(args.config.read_text()))
        switch = Switch(routes, args.timeout)
        if args.serial_dir:
            from serial_line import serve_switch
            if any(value is not None for value in ports.values()):
                raise ValueError('Serial mode requires serial ports')
            reload_requested = False
            def reload_signal(signum, frame):
                nonlocal reload_requested
                reload_requested = True
            signal.signal(signal.SIGHUP, reload_signal)
            def refresh():
                nonlocal reload_requested
                if reload_requested:
                    reload_requested = False
                    updated, routes = configuration(json.loads(args.config.read_text()))
                    if updated != ports:
                        raise ValueError('A live update may only change PVC cross-connects')
                    switch.routes = routes
            serve_switch(ports, switch, args.serial_dir, refresh)
        else:
            if None in ports.values():
                raise ValueError('Serial ports require --serial-dir')
            serve(ports, switch)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
