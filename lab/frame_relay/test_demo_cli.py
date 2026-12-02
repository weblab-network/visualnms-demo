import contextlib
import io
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import demo
import verify


ROOT = Path(__file__).resolve().parents[2]


class DemoCLI(unittest.TestCase):
    def test_make_launches_read_only_by_default_and_full_on_request(self):
        for target in (['demo'], ['up', 'DEMO=1']):
            for overrides, expected in (([], 'read-only'), (['DEMO_ACCESS=full'], 'full')):
                with self.subTest(target=target, overrides=overrides):
                    call = ['make', '-s', *target, *overrides, 'DEMO_PYTHON=echo']
                    output = subprocess.check_output(call, cwd=ROOT, text=True, env={'PATH': '/usr/bin:/bin'})
                    self.assertEqual(output.split(), ['lab/frame_relay/demo.py', '--access', expected])

    def test_direct_verifier_uses_matching_modes(self):
        for options, expected in (([], 'read-only'), (['--access', 'full'], 'full')):
            with (self.subTest(options=options), patch.object(sys, 'argv', ['verify.py', '--hold', *options]),
                  patch('verify.run') as run, patch('verify.signal.signal'), contextlib.redirect_stdout(io.StringIO())):
                verify.main()
                self.assertEqual(run.call_args.args[0].access, expected)

    def test_invalid_access_is_rejected_before_setup(self):
        for program in (demo, verify):
            with (self.subTest(program=program.__name__), patch.object(sys, 'argv', ['run', '--access', 'invalid']),
                  contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error):
                program.main()
            self.assertEqual(error.exception.code, 2)

    def test_owner_login_prints_only_expected_fields(self):
        record = {'username': 'test-observer', 'password': 'test-value', 'mode': 'full', 'extra': 'internal'}
        arguments = ['demo.py', '--show-login', '--login-role', 'observer', '--port', '13104']
        with (patch.object(sys, 'argv', arguments), patch('demo.os.geteuid', return_value=0),
              patch('demo_access.get_login', return_value=record) as login, contextlib.redirect_stdout(io.StringIO()) as output):
            demo.main()
        login.assert_called_once_with(13104, 'observer')
        self.assertEqual(output.getvalue().splitlines(), ['Mode: full', 'Username: test-observer', 'Password: test-value'])

    def test_live_switch_requires_root_and_uses_the_selected_port(self):
        arguments = ['demo.py', '--set-access', 'read-only', '--port', '13104']
        with patch.object(sys, 'argv', arguments), patch('demo_access.set_running_access') as change:
            with (patch('demo.os.geteuid', return_value=65534), contextlib.redirect_stderr(io.StringIO()),
                  self.assertRaises(SystemExit) as error):
                demo.main()
            self.assertEqual(error.exception.code, 2)
            change.assert_not_called()
            with patch('demo.os.geteuid', return_value=0):
                demo.main()
            change.assert_called_once_with(13104, 'read-only')


if __name__ == '__main__':
    unittest.main()
