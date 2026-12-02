"""Report the local router's described, numbered interfaces and VRF memberships."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


def services(links, addresses):
    vrfs = {l['ifname']: [] for l in links if l.get('linkinfo', {}).get('info_kind') == 'vrf'}
    numbered = {a['ifname'] for a in addresses
                if any(i.get('family') == 'inet' for i in a.get('addr_info', []))}
    customers = []
    for link in links:
        port = link['ifname']
        master = link.get('master')
        memberships = []
        if master in vrfs:
            vrfs[master].append(port)
            memberships.append(master)
        if port in numbered and link.get('ifalias') and 'UP' in link.get('flags', ()):
            customers.append({'name': link['ifalias'], 'port': port, 'vrfs': memberships})
    return {'vrfs': [{'name': v, 'ports': sorted(p)} for v, p in sorted(vrfs.items())],
            'customerInterfaces': customers}


def observe(directory):
    while True:
        links = json.loads(subprocess.check_output(['ip', '-j', '-d', 'link', 'show'], timeout=4))
        addrs = json.loads(subprocess.check_output(['ip', '-j', '-4', 'address', 'show'], timeout=4))
        state = services(links, addrs)
        state['updated'] = time.time()
        with tempfile.NamedTemporaryFile('w', dir=directory, delete=False) as dst:
            json.dump(state, dst)
            os.fchmod(dst.fileno(), 0o644)
        os.replace(dst.name, directory / 'status.json')
        time.sleep(5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    observe(parser.parse_args().directory)
