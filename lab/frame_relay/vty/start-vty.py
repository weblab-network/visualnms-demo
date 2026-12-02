#!/usr/bin/python3
"""Provision interactive device logins inside one disposable lab node."""
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import pwd
import select
import signal
import socket
import subprocess
import sys
import time


STATE = Path('/run/visualnms-vty')
ACCOUNT = 'visualnms'
SHELL = '/usr/local/libexec/device-shell'
OBSERVER = 'observer'
OBSERVER_SHELL = '/usr/local/libexec/readonly-cli.py'


def command(argv, **kwargs):
    return subprocess.run(argv, check=True, stdout=subprocess.DEVNULL, **kwargs)


def listening(address, port, process):
    deadline = time.monotonic() + 5
    while process.poll() is None and time.monotonic() < deadline:
        try:
            with socket.create_connection((address, port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f'Device listener on {address}:{port} did not start')


def processes():
    """PPID, session, controlling TTY, start ticks, state and real UID in this device."""
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            row = (proc / 'stat').read_bytes().rsplit(b') ', 1)[1].split()
            uid = next(int(s.split()[1]) for s in (proc / 'status').read_bytes().splitlines()
                       if s.startswith(b'Uid:'))
            yield int(proc.name), (int(row[1]), int(row[3]), int(row[4]), row[19], row[0], uid)
        except (FileNotFoundError, ProcessLookupError):
            continue


def revoke_maintenance():
    """Close only terminals of the maintenance account, including elevated LL2S children."""
    uid = pwd.getpwnam(ACCOUNT).pw_uid
    deadline = time.monotonic() + 5
    stopped = {}
    terminals = set()
    try:
        # Freeze parents before rechecking descendants. A child spawned just
        # before its parent stopped is included on the following pass.
        while time.monotonic() < deadline:
            stable = True
            for pid, (parent, session, tty, started, state, owner) in processes():
                if state in (b'X', b'Z'):
                    continue
                if owner == uid and tty:
                    terminals.add((session, tty))
                if owner != uid and parent not in stopped and (session, tty) not in terminals:
                    continue
                if pid not in stopped:
                    try:
                        fd = os.pidfd_open(pid)
                        # Pin the identity before sending signals across UID boundaries.
                        try:
                            current = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b') ', 1)[1].split()
                            if current[19] != started:
                                os.close(fd)
                                continue
                            signal.pidfd_send_signal(fd, signal.SIGSTOP)
                        except (OSError, IndexError):
                            os.close(fd)
                            raise
                        stopped[pid] = fd
                    except (FileNotFoundError, ProcessLookupError):
                        continue
                    stable = False
                if state not in (b'T', b't'):
                    stable = False
            if stable:
                return
            time.sleep(0.02)
        raise RuntimeError('Maintenance login is disabled but session revocation did not settle.')
    finally:
        exits = select.poll()
        remaining = set()
        try:
            for fd in stopped.values():
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                    exits.register(fd, select.POLLIN)
                    remaining.add(fd)
                except ProcessLookupError:
                    continue
            # An acknowledged downgrade also releases LL2S's configuration lock.
            until = time.monotonic() + 3
            while remaining:
                ms = int((until - time.monotonic()) * 1000)
                if ms <= 0:
                    raise RuntimeError('Maintenance login is disabled but an existing terminal is still closing.')
                for fd, _ in exits.poll(ms):
                    remaining.remove(fd)
                    exits.unregister(fd)
        finally:
            for fd in stopped.values():
                os.close(fd)


def set_access(mode):
    if mode not in ('full', 'read-only'):
        raise ValueError('Expected full or read-only access.')
    gate = STATE / 'maintenance-enabled'
    with (STATE / 'access.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        field = next(row.split(':')[1] for row in Path('/etc/shadow').read_text().splitlines()
                     if row.startswith(ACCOUNT + ':'))
        if mode == 'read-only':
            gate.unlink(missing_ok=True)
            if not field.startswith('!'):
                command(['passwd', '-l', ACCOUNT])
            revoke_maintenance()
        else:
            gate.touch(mode=0o600)
            if field.startswith('!'):
                command(['passwd', '-u', ACCOUNT])


def start(address, mode):
    if address.is_unspecified or address.is_multicast or address.is_loopback or address == ipaddress.IPv4Address('255.255.255.255'):
        raise ValueError('Provide a unicast management IPv4 address.')
    # The caller generates a secret for this fixture. It never travels in argv or the image.
    raw = sys.stdin.buffer.readline(1025)
    credentials = json.loads(raw)
    if (len(raw) > 1024 or not isinstance(credentials, dict) or set(credentials) != {OBSERVER, ACCOUNT}
            or credentials[OBSERVER] == credentials[ACCOUNT]):
        raise ValueError('Expected separate observer and maintenance credentials.')
    for password in credentials.values():
        if (not isinstance(password, str) or not 16 <= len(password) <= 128
                or not all(33 <= ord(c) <= 126 and c != ':' for c in password)):
            raise ValueError('Invalid device credential.')
    # telnetd delegates ordinary password authentication to login(1).
    for row in Path('/etc/shadow').read_text().splitlines():
        name, field, *_ = row.split(':')
        if not field.startswith(('!', '*')):
            raise RuntimeError(f'Unexpected unlocked login account: {name}')

    os.umask(0o077)
    STATE.mkdir(mode=0o700)
    # Users may test the maintenance flag. They cannot list the directory,
    # read the key, or create, overwrite or remove any files here.
    STATE.chmod(0o711)
    command(['adduser', '-D', '-H', '-h', '/var/empty', '-s', SHELL, ACCOUNT])
    command(['adduser', '-D', '-H', '-h', '/var/empty', '-s', OBSERVER_SHELL, OBSERVER])
    if Path('/usr/bin/vtysh').is_file():
        command(['addgroup', ACCOUNT, 'frrvty'])
    command(['chpasswd', '-c', 'sha512'], input=''.join(f'{u}:{p}\n' for u, p in credentials.items()).encode())
    set_access(mode)
    key = STATE / 'host_ed25519'
    command(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', '', '-f', str(key)])
    config = STATE / 'sshd_config'
    config.write_text(f'''ListenAddress {address}:22
HostKey {key}
PidFile {STATE}/sshd.pid
AllowUsers {ACCOUNT} {OBSERVER}
AuthenticationMethods password
PasswordAuthentication yes
PermitEmptyPasswords no
PubkeyAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
DisableForwarding yes
PermitTunnel no
PermitUserRC no
PermitUserEnvironment no
LoginGraceTime 30
MaxAuthTries 3
MaxSessions 4
MaxStartups 4:50:8
PrintMotd no
''')
    command(['/usr/sbin/sshd', '-t', '-f', str(config)])
    daemons = []
    try:
        for argv, port in ((['/usr/sbin/sshd', '-D', '-f', str(config)], 22),
                           (['/usr/sbin/telnetd', '-F', '-K', '-b', f'{address}:23',
                             '-f', '/dev/null', '-l', '/bin/login'], 23)):
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
            daemons.append(proc)
            listening(str(address), port, proc)
        print(' '.join(key.with_suffix('.pub').read_text().split()[:2]), flush=True)
    except BaseException:
        for proc in daemons:
            proc.terminate()
            proc.wait()
        raise


if __name__ == '__main__':
    try:
        if os.geteuid() != 0:
            raise ValueError('Device access management requires root.')
        if len(sys.argv) == 3 and sys.argv[1] == '--set-access':
            set_access(sys.argv[2])
        elif len(sys.argv) in (2, 3):
            mode = sys.argv[2] if len(sys.argv) == 3 else 'read-only'
            if mode not in ('full', 'read-only'):
                raise ValueError('Expected full or read-only access.')
            start(ipaddress.IPv4Address(sys.argv[1]), mode)
        else:
            raise ValueError('Expected an IPv4 address and optional access mode, or --set-access MODE.')
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f'Device login setup: {error}')
