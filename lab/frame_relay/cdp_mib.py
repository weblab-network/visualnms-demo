"""Net-SNMP pass handler for the CDP neighbor actually heard over HDLC."""
import json
from pathlib import Path
import sys
import time

BASE = (1, 3, 6, 1, 4, 1, 9, 9, 23, 1, 2, 1, 1)


def lookup(op, requested, record, now):
    if op not in ('-g', '-n') or record['expires'] <= now:
        return
    for column, field in ((6, 'device'), (7, 'port'), (8, 'platform')):
        if not record.get(field):
            continue
        oid = BASE + (column, record['ifindex'], 1)
        if (op == '-g' and oid == requested) or (op == '-n' and oid > requested):
            return '.' + '.'.join(map(str, oid)), 'string', record[field]


if __name__ == '__main__' and len(sys.argv) == 3:
    try:
        record = json.loads(Path('/run/hdlc-neighbor.json').read_text())
        result = lookup(sys.argv[1], tuple(map(int, sys.argv[2].strip('.').split('.'))), record, time.monotonic())
        if result:
            print(*result, sep='\n')
    except (FileNotFoundError, ValueError, KeyError):
        pass
