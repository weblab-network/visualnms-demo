#!/usr/bin/python3 -I
"""Interactive operational commands for the demo's observer account."""
import os
from pathlib import Path
import resource
import signal
import socket
import subprocess
import sys
import tempfile


SELF = '/usr/local/libexec/readonly-cli.py'
SWITCH = Path('/usr/local/bin/ll2sh').is_file()
COMMANDS = (
    ('show version', 'show status', 'show interfaces', 'show spanning-tree', 'show vlan',
     'show mac address-table', 'show management', 'show lldp neighbors',
     'show lldp neighbors detail', 'show lldp interface')
    if SWITCH else
    ('show version', 'show interface', 'show interface brief', 'show interface description',
     'show ip route', 'show ip route isis', 'show ipv6 route', 'show vrf',
     'show isis neighbor', 'show isis interface', 'show isis database',
     'show lldp neighbors', 'show lldp neighbors detail')
)
if not SWITCH:
    for port in ('serial0', 'serial1'):
        if (Path('/sys/class/net') / port).is_dir():
            COMMANDS += ('show interface ' + port,)
    if socket.gethostname() in ('R1', 'R2', 'R3', 'R7', 'Internet'):
        COMMANDS += ('show bgp summary', 'show bgp ipv4 unicast', 'show ip route bgp')
MAX_LINE = 128
MAX_OUTPUT = 64 * 1024
DENIED = '% Read-only session. Type ? for available commands.'


def query():
    # This fixed-argument doas entry reads one bounded command from a pipe. Only the
    # literal from this device's table reaches either native implementation.
    line = sys.stdin.buffer.readline(MAX_LINE + 1)
    cmd = next((c for c in COMMANDS if line == c.encode() + b'\n'), None)
    if cmd is None:
        return 1
    os.chdir('/')
    os.environ.clear()
    os.environ.update(PATH='/usr/sbin:/usr/bin:/sbin:/bin', HOME='/var/empty',
                      VTYSH_PAGER='/bin/cat', TERM='dumb', LC_ALL='C')
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT, MAX_OUTPUT))
    signal.alarm(15)
    if SWITCH:
        # Read the switch's committed state and native counters without taking
        # ll2sh's exclusive configuration lock for a viewing session.
        sys.path.insert(0, '/usr/share/ll2s')
        from ll2s.cli import Shell
        Shell().execute(cmd)
        return 0
    return subprocess.run(['/usr/bin/vtysh', '-H', '/dev/null', '-c', cmd],
                          stdin=subprocess.DEVNULL, timeout=8).returncode


def display(cmd):
    # Bound output on disk before rendering it, including output from a native
    # command. The only elevated entry is the single-query process.
    with tempfile.TemporaryFile() as output:
        try:
            result = subprocess.run(['/usr/bin/doas', '-n', '-u', 'root' if SWITCH else 'frr',
                                     SELF, '--query'], input=cmd.encode() + b'\n', stdout=output,
                                    stderr=subprocess.DEVNULL, timeout=20)
        except subprocess.TimeoutExpired:
            print('% Device query timed out.')
            return
        output.seek(0)
        raw = output.read(MAX_OUTPUT)
    # Device descriptions and LLDP names are data. Keep terminal controls out.
    text = raw.decode('utf-8', 'replace')
    text = ''.join(c for c in text if c.isprintable() or c in '\n\t').rstrip()
    if text:
        print(text)
    elif not result.returncode:
        print('No entries.')
    if len(raw) == MAX_OUTPUT:
        print('% Output limited to 64 KiB.')
    elif result.returncode:
        print('% Device query unavailable.')


def main():
    if sys.argv[1:] == ['--query'] and not sys.stdin.isatty():
        return query()
    if len(sys.argv) != 1 or not sys.stdin.isatty() or not sys.stdout.isatty():
        return 1
    hostname = socket.gethostname()
    print('Read-only device CLI. Type ? for available commands.')
    while True:
        try:
            print(hostname + '> ', end='', flush=True)
            raw = sys.stdin.buffer.readline(MAX_LINE + 1)
            if not raw or len(raw) > MAX_LINE:
                return 0
            cmd = raw.rstrip(b'\r\n').strip(b' ').lower().decode('ascii', 'replace')
            if cmd in ('exit', 'logout', 'quit'):
                return 0
            if cmd in ('help', '?'):
                print('\n'.join((*COMMANDS, 'exit')))
            elif cmd in COMMANDS:
                display(cmd)
            elif cmd:
                print(DENIED)
        except KeyboardInterrupt:
            print()


if __name__ == '__main__':
    sys.exit(main())
