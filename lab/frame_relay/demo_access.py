"""Build the demo VTY layer and enroll the managed devices for SSH and Telnet."""
import base64
import binascii
from contextlib import contextmanager
import fcntl
import hashlib
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile

BUILD = Path(__file__).resolve().with_name('vty')
BUILD_FILES = ('Dockerfile', 'device-shell', 'll2s-shell', 'readonly-cli.py', 'start-vty.py')
LOGIN_DIR = Path('/run/visualnms-demo')
ACCOUNTS = {'read-only': 'observer', 'full': 'visualnms'}


def _image_id(reference):
    return subprocess.check_output(['docker', 'image', 'inspect', '--format', '{{.Id}}', reference],
                                   text=True, stderr=subprocess.DEVNULL).strip()


def vty_image(base):
    """Cache each local derivative by the exact base image and its reviewed build context."""
    source_id = _image_id(base)
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', source_id):
        raise RuntimeError('Expected a local Docker image ID')
    digest = hashlib.sha256(source_id.encode())
    # Build from a fresh context containing exactly the inputs hashed here.
    with tempfile.TemporaryDirectory(prefix='visualnms-vty-build-') as directory:
        context = Path(directory)
        for name in BUILD_FILES:
            path = BUILD / name
            if not path.is_file() or path.is_symlink():
                raise ValueError(f'Missing or invalid VTY build input: {name}')
            data = path.read_bytes()
            digest.update(path.name.encode() + b'\0' + hashlib.sha256(data).digest())
            (context / path.name).write_bytes(data)
        stamp = digest.hexdigest()
        tag = 'visualnms-vty:' + stamp
        try:
            return _image_id(tag)
        except subprocess.CalledProcessError:
            pass
        # OCI FROM accepts a repository reference. Tag the pinned local image for classic
        # Docker builders that try to resolve a bare sha256:* as a Docker Hub repository.
        alias = 'visualnms-vty-base:' + source_id.removeprefix('sha256:')
        subprocess.run(['docker', 'image', 'tag', source_id, alias], check=True)
        subprocess.run(['docker', 'build', '--build-arg', 'BASE_IMAGE=' + alias,
                        '--tag', tag, str(context)], check=True)
        return _image_id(tag)


def _check_directory():
    LOGIN_DIR.mkdir(mode=0o700, exist_ok=True)
    info = LOGIN_DIR.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError('The demo login directory must be owned by root with mode 0700')


def _write_record(path, data):
    with tempfile.NamedTemporaryFile('w', dir=LOGIN_DIR, delete=False) as file:
        staged = Path(file.name)
        try:
            json.dump(data, file)
            file.write('\n')
            file.flush()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


@contextmanager
def _control(port):
    path = LOGIN_DIR / f'{port}.control'
    with open(path, opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
            raise RuntimeError('Invalid permissions on the demo control record')
        fcntl.flock(file, fcntl.LOCK_EX)
        if not os.path.samestat(info, path.lstat()):
            raise RuntimeError('The demo was replaced; retry against the current instance')
        yield json.load(file)


def _publish_mode(port, control, mode):
    result = {'instance': control['instance'], 'mode': mode}
    if mode in ACCOUNTS:
        account = ACCOUNTS[mode]
        result.update(username=account, password=control['credentials'][account])
    _write_record(LOGIN_DIR / f'{port}.json', result)


def _record_login(port, mode, credentials, devices, cleanup):
    _check_directory()
    control = {'instance': secrets.token_hex(16), 'devices': dict(devices), 'credentials': credentials}

    def remove():
        try:
            with _control(port) as current:
                if current['instance'] == control['instance']:
                    (LOGIN_DIR / f'{port}.json').unlink(missing_ok=True)
                    (LOGIN_DIR / f'{port}.control').unlink(missing_ok=True)
        except FileNotFoundError:
            pass

    _write_record(LOGIN_DIR / f'{port}.control', control)
    cleanup.callback(remove)
    _publish_mode(port, control, mode)


def get_login(port, role=None):
    _check_directory()
    if not (LOGIN_DIR / f'{port}.control').exists():
        # Demos started by the original single-account launcher can still serve their current login.
        legacy = json.loads((LOGIN_DIR / f'{port}.json').read_text())
        if role is None and set(legacy) == {'username', 'password'} and legacy['username'] == 'visualnms':
            return {'mode': 'full', **legacy}
        raise RuntimeError('Start this demo with the current launcher to enable observer access.')
    with _control(port) as control:
        active = json.loads((LOGIN_DIR / f'{port}.json').read_text())
        if active.get('instance') != control['instance'] or active.get('mode') not in ACCOUNTS:
            raise RuntimeError('Access change incomplete. Set the access mode again to reconcile the devices.')
        if role == 'observer':
            return {'mode': active['mode'], 'username': 'observer', 'password': control['credentials']['observer']}
        if role is not None:
            raise ValueError('The optional login role is observer')
        return active


def _change_devices(devices, mode):
    failed = []
    for name, cid in devices.items():
        if not re.fullmatch(r'(R[1-7]|SW[1-4]|Internet)', name) or not re.fullmatch(r'[0-9a-f]{64}', cid):
            raise ValueError('Invalid enrolled device identity')
        try:
            result = subprocess.run(['docker', 'exec', cid, '/usr/local/sbin/visualnms-start-vty',
                                     '--set-access', mode], capture_output=True, timeout=30)
            if result.returncode:
                failed.append(name)
        except (OSError, subprocess.TimeoutExpired):
            failed.append(name)
    return failed


def set_running_access(port, mode):
    if mode not in ACCOUNTS:
        raise ValueError('Select full or read-only access')
    _check_directory()
    if not (LOGIN_DIR / f'{port}.control').exists() and (LOGIN_DIR / f'{port}.json').exists():
        raise RuntimeError('This demo predates access modes. Start it with the current launcher before switching.')
    with _control(port) as control:
        # No active credential is advertised until all enrolled devices acknowledge the change.
        _publish_mode(port, control, 'changing')
        failed = _change_devices(control['devices'], mode)
        if failed:
            still_open = _change_devices(control['devices'], 'read-only')
            if still_open:
                raise RuntimeError('Could not confirm read-only access on ' + ', '.join(still_open) +
                                   '. Restore connectivity and run demo-access again.')
            _publish_mode(port, control, 'read-only')
            raise RuntimeError('Access update failed on ' + ', '.join(failed) +
                               '. All devices have returned to read-only.')
        _publish_mode(port, control, mode)
    print(f'Demo on port {port} is in {mode} mode.')


def _host_key(text):
    words = text.strip().split()
    if len(words) < 2 or words[0] != 'ssh-ed25519' or '\n' in text.strip():
        raise ValueError('Device did not return an Ed25519 public host key')
    try:
        decoded = base64.b64decode(words[1], validate=True)
    except binascii.Error as err:
        raise ValueError('Invalid device host key') from err
    if not decoded.startswith(b'\0\0\0\x0bssh-ed25519\0\0\0\x20') or len(decoded) != 51:
        raise ValueError('Invalid Ed25519 public key encoding')
    return ' '.join(words[:2])


def provision_access(routers, addresses, state, port, cleanup, mode='read-only'):
    """Enable listeners on each enrolled management IP and pin the keys supplied locally by Docker."""
    if mode not in ACCOUNTS:
        raise ValueError('Select full or read-only access')
    credentials = {account: secrets.token_urlsafe(21) for account in ACCOUNTS.values()}
    pins = []
    for name, cid in routers.items():
        if not re.fullmatch(r'(R[1-7]|SW[1-4]|Internet)', name):
            raise ValueError('Expected a managed campus device')
        ip = str(IPv4Address(addresses[name]))
        result = subprocess.run(['docker', 'exec', '-i', cid, '/usr/local/sbin/visualnms-start-vty', ip, mode],
                                input=json.dumps(credentials) + '\n', text=True, capture_output=True, timeout=30)
        if result.returncode:
            # The enrollment input contains a secret; keep it out of errors and service logs.
            raise RuntimeError(f'VTY enrollment on {name} exited with status {result.returncode}')
        pins.append(ip + ' ' + _host_key(result.stdout))
    known = state / 'known_hosts'
    with open(known, 'x', opener=lambda p, flags: os.open(p, flags, 0o600)) as file:
        file.write('\n'.join(pins) + '\n')
    _record_login(port, mode, credentials, routers, cleanup)
    print(f'SSH and Telnet enabled on {len(pins)} devices in {mode} mode.',
          flush=True)
    return {'mode': 'production', 'protocols': ['ssh', 'telnet'], 'knownHosts': str(known)}
