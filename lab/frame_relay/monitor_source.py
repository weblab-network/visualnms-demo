"""Locate the standalone VisualNMS runtime used by the optional campus."""
import os
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
UPSTREAM = 'https://github.com/weblab-network/visualnms.git'
REVISION = 'f7259f283dc45223611b7e830c2ea40233e373a5'


def source():
    if os.environ.get('VISUALNMS_ROOT'):
        return Path(os.environ['VISUALNMS_ROOT']).resolve() / 'preview'
    if (ROOT / 'preview/server.py').is_file():  # Combined development checkout
        return ROOT / 'preview'
    return ROOT / '.deps' / REVISION / 'preview'


def prepare():
    dest = source()
    managed = dest == ROOT / '.deps' / REVISION / 'preview'
    if managed and not dest.parent.exists():
        cache = dest.parent.parent
        cache.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as temporary:
            repo = Path(temporary) / 'monitor'
            subprocess.run(['git', 'init', '-q', str(repo)], check=True)
            def git(*args):
                subprocess.run(['git', '-C', str(repo), *args], check=True)
            git('fetch', '-q', '--depth=1', UPSTREAM, REVISION)
            git('sparse-checkout', 'set', 'preview')
            git('checkout', '-q', '--detach', REVISION)
            try:
                repo.rename(dest.parent)
            except OSError:
                if not dest.is_dir():
                    raise
    if managed:
        head = subprocess.check_output(['git', '-C', str(dest.parent), 'rev-parse', 'HEAD'], text=True).strip()
        if head != REVISION:
            raise RuntimeError('Cached VisualNMS revision differs from the demo pin')
    if not (dest / 'server.py').is_file():
        raise RuntimeError('VISUALNMS_ROOT must point to a VisualNMS checkout containing preview/server.py')


if __name__ == '__main__':
    prepare()
