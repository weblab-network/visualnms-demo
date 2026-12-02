import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from demo_access import _host_key, _record_login, get_login, provision_access, set_running_access


class Enrollment(unittest.TestCase):
    def test_enrollment_pins_the_device_key_before_recording_the_login(self):
        raw = b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20' + bytes(range(32))
        key = 'ssh-ed25519 ' + base64.b64encode(raw).decode()
        result = subprocess.CompletedProcess([], 0, stdout=key + ' fixture\n')
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            run = cleanup.enter_context(patch('demo_access.subprocess.run', return_value=result))
            record = cleanup.enter_context(patch('demo_access._record_login'))
            cleanup.enter_context(patch('builtins.print'))
            access = provision_access({'R1': 'router'}, {'R1': '192.0.2.1'}, Path(tmp), 18769, cleanup)
            self.assertEqual(access['protocols'], ['ssh', 'telnet'])
            pins = Path(access['knownHosts'])
            self.assertEqual(pins.read_text(), '192.0.2.1 ' + key + '\n')
            self.assertEqual(stat.S_IMODE(pins.stat().st_mode), 0o600)
            credentials = json.loads(run.call_args.kwargs['input'])
            self.assertEqual(set(credentials), {'observer', 'visualnms'})
            self.assertNotEqual(credentials['observer'], credentials['visualnms'])
            self.assertEqual(run.call_args.args[0][-2:], ['192.0.2.1', 'read-only'])
            record.assert_called_once_with(18769, 'read-only', credentials, {'R1': 'router'}, cleanup)

    def test_exact_ed25519_format(self):
        raw = b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20' + os.urandom(32)
        public = 'ssh-ed25519 ' + base64.b64encode(raw).decode()
        self.assertEqual(_host_key(public + ' lab\n'), public)
        for bad in ('ssh-rsa AAA', 'ssh-ed25519 XXX', public + '\nadditional line', public[:-4]):
            with self.subTest(key=bad), self.assertRaises(ValueError):
                _host_key(bad)

    @unittest.skipUnless(os.geteuid() == 0, 'operator credential store requires root')
    def test_credentials_are_private_and_cleanup_only_owns_its_run(self):
        with tempfile.TemporaryDirectory() as tmp, patch('demo_access.LOGIN_DIR', Path(tmp) / 'local'):
            location = Path(tmp) / 'local' / '13104.json'
            with ExitStack() as next_run:
                with ExitStack() as old_run:
                    _record_login(13104, 'full', {'visualnms':'first','observer':'view'}, {}, old_run)
                    self.assertEqual(stat.S_IMODE(location.stat().st_mode), 0o600)
                    _record_login(13104, 'full', {'visualnms':'second','observer':'view'}, {}, next_run)
                self.assertEqual(json.loads(location.read_text())['password'], 'second')
            self.assertFalse(location.exists())

    @unittest.skipUnless(os.geteuid() == 0, 'operator credential store requires root')
    def test_maintenance_switch_and_partial_failure_recovery(self):
        credentials = {'visualnms': 'admin-test', 'observer': 'guest-test'}
        devices = {'R1':'a' * 64, 'SW1':'b' * 64}
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            directory = Path(root) / 'local'
            stack.enter_context(patch('demo_access.LOGIN_DIR', directory))
            stack.enter_context(patch('builtins.print'))
            _record_login(13104, 'read-only', credentials, devices, stack)
            self.assertEqual(get_login(13104)['username'], 'observer')
            ok = subprocess.CompletedProcess([], 0)
            error = subprocess.CompletedProcess([], 1)
            outcomes = [ok, ok, ok, error, ok, ok, error, ok, error, ok, ok, ok]
            with patch('demo_access.subprocess.run', side_effect=outcomes):
                set_running_access(13104, 'full')
                self.assertEqual(get_login(13104)['password'], 'admin-test')
                self.assertEqual(get_login(13104, 'observer')['password'], 'guest-test')
                with self.assertRaisesRegex(RuntimeError, 'returned to read-only'):
                    set_running_access(13104, 'read-only')
                self.assertEqual(get_login(13104)['mode'], 'read-only')
                with self.assertRaisesRegex(RuntimeError, 'Could not confirm'):
                    set_running_access(13104, 'full')
                with self.assertRaisesRegex(RuntimeError, 'incomplete'):
                    get_login(13104)
                set_running_access(13104, 'read-only')
                self.assertEqual(get_login(13104)['password'], 'guest-test')
            self.assertNotIn('admin-test', (directory / '13104.json').read_text())
            self.assertEqual(stat.S_IMODE((directory / '13104.control').stat().st_mode), 0o600)
