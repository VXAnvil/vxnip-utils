#!/usr/bin/env python3
"""Pin a verified Ed25519 host key for one address; never replace existing trust."""
import re
import subprocess
import sys


def trust(address, key, known):
    if not re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/]+={0,3}', key):
        sys.exit('Invalid host key for ' + address)
    found = subprocess.run(['ssh-keygen', '-F', address, '-f', known], capture_output=True, text=True, check=False)
    if found.returncode == 0:
        keys = [' '.join(line.split()[1:3]) for line in found.stdout.splitlines()
                if line and not line.startswith('#')]
        if key not in keys:
            sys.exit('Existing SSH trust differs for ' + address)
    elif found.returncode == 1:
        with open(known, 'a') as stream:
            stream.write('\n' + address + ' ' + key + '\n')
    else:
        sys.exit('Unable to read SSH trust in ' + known)


if __name__ == '__main__':
    if len(sys.argv) != 4:
        sys.exit('Usage: trust-host-key.py address "ssh-ed25519 KEY" known-hosts')
    trust(*sys.argv[1:])
