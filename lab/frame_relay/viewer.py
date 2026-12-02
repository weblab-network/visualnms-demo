#!/usr/bin/env python3
"""Loopback VisualNMS viewer for a private Frame Relay fixture."""
import argparse
from contextlib import ExitStack
import ctypes
from dataclasses import replace
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import stat
import sys
import tempfile
import time

from monitor_source import source
sys.path.insert(0, str(source()))
from aiohttp import web
from classic_ports import CLASSIC_PORTS
from collector import Collector, SNMP, parse_inventory
from device_access import AccessSettings
from inband_transport import open_terminal
from server import WEB, create_app


def fresh_snapshot(directory, max_age):
    """Only consume small, recent telemetry files from the configured router mount."""
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open('status.json', flags, dir_fd=directory)) as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 16384:
                return None
            state = json.load(handle)
        if not 0 <= time.time() - state['updated'] < max_age:
            return None
        return state
    except (OSError, ValueError, KeyError, TypeError):
        return None


def read_state(directory):
    state = fresh_snapshot(directory, 8)
    if state is None:
        return None
    try:
        lmi = state['lmi']
        if (lmi['type'] != 'ANSI Annex D' or lmi['state'] not in ('up', 'down')
                or any(type(lmi[k]) is not int or lmi[k] < 0 for k in ('sent', 'received'))):
            return None
        circuits = {}
        for number, pvc in state['pvcs'].items():
            if (not number.isdecimal() or not 16 <= int(number) <= 1007
                    or not isinstance(pvc['interface'], str) or len(pvc['interface']) > 15
                    or pvc['state'] not in ('active', 'inactive')
                    or any(type(pvc[k]) is not int or pvc[k] < 0 for k in ('tx_frames', 'rx_frames'))):
                return None
            circuits[number] = {k: pvc[k] for k in ('interface', 'state', 'tx_frames', 'rx_frames')}
        public_lmi = {k: lmi[k] for k in ('type', 'state', 'sent', 'received')}
        if lmi.get('interface') == 'serial0':
            public_lmi['interface'] = lmi['interface']
        return {'lmi': public_lmi, 'pvcs': circuits}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


class FrameRelayCollector(Collector):
    def __init__(self, devices, seed, interval, snmp, state_dirs, service_dirs):
        super().__init__(devices, seed, interval, snmp)
        self.state_dirs = state_dirs
        self.service_dirs = service_dirs
        self.wan = {}
        self.services = {}

    async def publish(self):
        self.wan = {ip: read_state(fd) for ip, fd in self.state_dirs.items()}
        self.services = {ip: fresh_snapshot(fd, 15) for ip, fd in self.service_dirs.items()}
        await super().publish()

    def state(self):
        snapshot = super().state()
        for node in snapshot['nodes']:
            if node['id'] in self.state_dirs:
                node['frameRelay'] = self.wan.get(node['id'])
            services = self.services.get(node['id'])
            if services and valid_services(services):
                node['vrfs'] = services['vrfs']
                node['customerInterfaces'] = services['customerInterfaces']
                node['serviceSource'] = 'Local Linux interfaces and VRF membership'
            observed = self.nodes[node['id']].unpeered_ports
            matches = [{'name': name, 'port': port} for owner, port, name in CLASSIC_PORTS
                       if self.devices[node['id']].name == owner and port in observed]
            if matches:
                node['classicInterfaces'] = matches
        return snapshot


def valid_services(state):
    def is_name(value):
        return isinstance(value, str) and 0 < len(value) <= 256

    def names(values):
        return isinstance(values, list) and all(is_name(v) for v in values)

    try:
        return (isinstance(state['vrfs'], list) and isinstance(state['customerInterfaces'], list)
                and all(is_name(v['name']) and names(v['ports']) for v in state['vrfs'])
                and all(is_name(i['name']) and is_name(i['port']) and names(i['vrfs'])
                        for i in state['customerInterfaces']))
    except (TypeError, KeyError):
        return False


def enter_network_namespace(pid):
    libc = ctypes.CDLL(None, use_errno=True)
    with open(f'/proc/{pid}/ns/net', 'rb', buffering=0) as namespace:
        if libc.setns(namespace.fileno(), 0x40000000) < 0:  # CLONE_NEWNET
            raise OSError(ctypes.get_errno(), 'Cannot enter the fixture network namespace')
    if libc.prctl(38, 1, 0, 0, 0) < 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), 'Cannot drop privilege escalation')


def run(args):
    inventory = json.loads(args.config.read_text())
    devices, seed, interval = parse_inventory(inventory)
    access = AccessSettings.from_inventory(inventory)
    pins = Path(access.known_hosts).read_bytes() if access.known_hosts else None
    secret = args.community_file.read_text().strip()
    account = pwd.getpwnam('nobody')
    with ExitStack() as stack:
        def open_dir(path):
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            return fd

        state_dirs = {ip: open_dir(args.states / d.name) for ip, d in devices.items()
                      if d.name in ('R1', 'R2', 'R3')}
        service_dirs = {ip: open_dir(args.states / d.name / 'services') for ip, d in devices.items()
                        if d.name in ('R1', 'R4', 'R5') and (args.states / d.name / 'services').is_dir()}
        assets = open_dir(WEB)
        if args.listener_fd is None:
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(('127.0.0.1', args.port))
        else:
            listener = stack.enter_context(socket.socket(fileno=args.listener_fd))
        enter_network_namespace(args.observer)
        os.setgroups([])
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)
        os.chdir('/')
        # aiohttp resolves static paths. Stage the public web tree so the service needs no
        # access to the operator's home or private checkout after dropping privileges.
        workspace = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='visualnms-fr-web-')))
        public = workspace / 'web'
        shutil.copytree(f'/proc/self/fd/{assets}', public, copy_function=shutil.copyfile)
        if pins:
            known_hosts = workspace / 'known_hosts'
            known_hosts.write_bytes(pins)
            access = replace(access, known_hosts=str(known_hosts))
        collector = FrameRelayCollector(devices, seed, interval, SNMP(secret), state_dirs, service_dirs)
        web.run_app(create_app(collector, access, opener=open_terminal, web_root=public), sock=listener, access_log=None)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--observer', type=int, required=True, help='fixture observer PID')
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--community-file', type=Path, required=True)
    parser.add_argument('--states', type=Path, required=True)
    parser.add_argument('--port', type=int, default=18769)
    parser.add_argument('--listener-fd', type=int, help=argparse.SUPPRESS)
    run(parser.parse_args())
