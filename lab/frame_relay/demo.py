#!/usr/bin/env python3
"""Acquire the demo images and start the isolated VisualNMS campus."""
import argparse
from importlib.util import find_spec
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys


FRR = 'ghcr.io/weblab-network/weblab-frr@sha256:ac8f4c6c2764227d49c9d0170877ae9f01f1b33d4323321ca5c26fa2995ba67a'
LL2S = 'ghcr.io/weblab-network/ll2s@sha256:249fffc1c563a6be9c58a0c0f3c29b72f89f5c4a2ac178b167a50e14a083e799'
ALPINE = 'alpine@sha256:85fe1e81d6758c208f3e1eed4338a1997e19d4be002d4dd32d3100c9a8c010a0'
HERE = Path(__file__).resolve().parent


def local_image(reference, arch):
    result = subprocess.run(['docker', 'image', 'inspect', reference], capture_output=True, text=True)
    if result.returncode:
        print(f'Pulling {reference}', flush=True)
        subprocess.run(['docker', 'pull', '--platform', 'linux/' + arch, reference], check=True)
        raw = subprocess.check_output(['docker', 'image', 'inspect', reference], text=True)
    else:
        raw = result.stdout
    metadata = json.loads(raw)[0]
    if (metadata['Os'], metadata['Architecture']) != ('linux', arch):
        raise ValueError(f'{reference} must match the local linux/{arch} host')
    return metadata['Id']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--images-only', action='store_true', help='fetch the pinned images without starting the campus')
    mode.add_argument('--verify', action='store_true', help='run the discovery and failure/recovery suite, then clean up')
    mode.add_argument('--show-login', action='store_true', help='show the device login for this running demo')
    mode.add_argument('--set-access', choices=('read-only', 'full'), help='change device access on a running demo')
    parser.add_argument('--login-role', choices=('observer',), help='show the observer account with --show-login')
    parser.add_argument('--access', choices=('read-only', 'full'), default='read-only',
                        help='device access when starting the demo (default: read-only)')
    parser.add_argument('--topology', choices=('isp','classic'), default=os.environ.get('DEMO_TOPOLOGY', 'isp'))
    parser.add_argument('--port', type=int, default=os.environ.get('DEMO_PORT', '18769'))
    parser.add_argument('--frr-image', default=os.environ.get('DEMO_FRR_IMAGE', FRR))
    parser.add_argument('--ll2s-image', default=os.environ.get('DEMO_LL2S_IMAGE', LL2S))
    parser.add_argument('--pc-image', default=os.environ.get('DEMO_PC_IMAGE', ALPINE))
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error('Choose a TCP port from 1 to 65535.')
    if args.login_role and not args.show_login:
        parser.error('--login-role requires --show-login.')
    if args.set_access or args.show_login:
        if os.geteuid() != 0:
            parser.error('Use sudo to manage the running demo or read a device login.')
        from demo_access import get_login, set_running_access
        try:
            if args.set_access:
                set_running_access(args.port, args.set_access)
                return
            login = get_login(args.port, args.login_role)
        except FileNotFoundError:
            parser.exit(1, f'No managed demo access record for port {args.port}. Check the port and launcher.\n')
        except (RuntimeError, ValueError) as error:
            parser.exit(1, f'{error}\n')
        print('Mode:', login['mode'])
        print('Username:', login['username'])
        print('Password:', login['password'])
        return
    arch = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine())
    if platform.system() != 'Linux' or not arch:
        parser.error('Use a native Linux amd64 host; ARM64 requires native Weblab FRR and LL2S images.')
    if arch == 'arm64' and (args.frr_image == FRR or args.ll2s_image == LL2S):
        parser.error('Provide native DEMO_FRR_IMAGE and DEMO_LL2S_IMAGE on ARM64. See docs/demo.md.')
    if not shutil.which('docker'):
        parser.error('Install the Docker Engine CLI and start the local daemon.')
    if not args.images_only:
        if os.geteuid() != 0:
            parser.error('Run sudo make demo to provision the local network namespaces.')
        if find_spec('aiohttp') is None or (not args.verify and find_spec('asyncssh') is None):
            parser.error('Install python3-aiohttp and python3-asyncssh for the demo viewer. See docs/demo.md.')
    try:
        # The host utilities enter namespaces by Docker-reported PIDs, which must be local.
        endpoint = os.environ.get('DOCKER_HOST')
        if not endpoint or os.environ.get('DOCKER_CONTEXT'):
            endpoint = subprocess.check_output(['docker', 'context', 'inspect', '--format',
                                                '{{(index .Endpoints "docker").Host}}'], text=True).strip()
        if not endpoint.startswith('unix://'):
            parser.error('The demo requires a local Unix socket for Docker Engine.')
        security = json.loads(subprocess.check_output(
            ['docker', 'info', '--format', '{{json .SecurityOptions}}'], text=True)) or []
        if any(o.startswith(('name=rootless', 'name=userns')) for o in security):
            parser.error('The demo requires rootful Docker Engine without user namespace remapping.')
        frr, ll2s, pc = (local_image(ref, arch) for ref in (args.frr_image, args.ll2s_image, args.pc_image))
    except (ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f'Demo setup failed: {error}') from error
    from monitor_source import prepare
    prepare()
    if args.images_only:
        from demo_access import vty_image
        for base in (frr, ll2s):
            vty_image(base)
        print(f'Demo images ready for linux/{arch}.')
        return
    if args.verify:
        action = ['--campus', '--check-peer-loss']
    else:
        print(f'Provisioning the FRR/LL2S campus. When ready, open http://127.0.0.1:{args.port}/', flush=True)
        action = ['--demo', '--access', args.access]
    # Direct signals, including terminal interrupts, reach the owner of the lab resources.
    os.execv(sys.executable, [sys.executable, '-u', str(HERE / 'verify.py'), *action, '--topology', args.topology, '--frr-image', frr,
                              '--ll2s-image', ll2s, '--pc-image', pc, '--port', str(args.port)])


if __name__ == '__main__':
    main()
