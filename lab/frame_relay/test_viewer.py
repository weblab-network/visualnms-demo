"""Fresh local DTE evidence in VisualNMS."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
import time
import unittest

from viewer import read_state


class TelemetryTest(unittest.TestCase):
    def test_latest_reading_only(self):
        with tempfile.TemporaryDirectory() as directory:
            fd = os.open(directory, os.O_DIRECTORY)
            self.addCleanup(os.close, fd)
            path = Path(directory) / 'status.json'
            self.assertIsNone(read_state(fd))

            payload = {'updated': time.time(), 'lmi': {'type': 'ANSI Annex D', 'state': 'up',
                       'sent': 64, 'received': 60}, 'pvcs': {'120': {'interface': 'eth1',
                       'state': 'active', 'tx_frames': 13, 'rx_frames': 8}}}
            path.write_text(json.dumps(payload))
            self.assertEqual(read_state(fd)['pvcs']['120']['tx_frames'], 13)
            payload['updated'] -= 20
            path.write_text(json.dumps(payload))
            self.assertIsNone(read_state(fd))
            path.unlink()
            path.symlink_to('/dev/zero')
            self.assertIsNone(read_state(fd))


class TerminalStartupTest(unittest.TestCase):
    def test_transport_survives_loss_of_checkout_access(self):
        # A demo installed under /root cannot read Python source after changing to nobody.
        script = dedent('''
            import sys
            from pathlib import Path

            fixture = Path(sys.argv[1])
            sys.path.insert(0, str(fixture))
            from monitor_source import source
            preview = source()
            import viewer
            sys.path = [p for p in sys.path if Path(p) not in (fixture, preview)]
            from inband_transport import open_terminal, public_error
            assert callable(open_terminal)
            assert 'refused' in public_error(ConnectionRefusedError())
        ''')
        subprocess.run([sys.executable, '-I', '-c', script, str(Path(__file__).resolve().parent)],
                       check=True)
