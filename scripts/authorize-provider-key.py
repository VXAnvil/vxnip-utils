#!/usr/bin/env python3
"""Append one restricted public Provider key; preserve existing SSH authorization."""
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys


def authorize(user, key_path, any_key_type=False):
    account = pwd.getpwnam(user)
    home = Path(account.pw_dir)
    if not str(home).startswith('/home/') or home.is_symlink():
        raise ValueError('Worker account must have a real /home directory')
    key = Path(key_path).read_text().strip()
    # The VM script also takes operator keys of other types.
    key_type = r'(?:ssh-|ecdsa-|sk-)\S+' if any_key_type else r'ssh-ed25519'
    if not re.fullmatch(key_type + r' [A-Za-z0-9+/]+={0,3}(?: [^\n]*)?', key):
        raise ValueError('Expected one Ed25519 public Provider key' if not any_key_type
                         else 'Expected one public SSH key')
    subprocess.run(['ssh-keygen', '-l', '-f', str(key_path)], check=True, capture_output=True)
    directory = home / '.ssh'
    if directory.is_symlink():
        raise ValueError('Refusing a symlink SSH directory')
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.stat().st_uid != account.pw_uid and directory.stat().st_uid != 0:
        raise ValueError('SSH directory has another owner')
    file = directory / 'authorized_keys'
    if file.is_symlink():
        raise ValueError('Refusing a symlink authorized_keys')
    before = file.read_bytes() if file.exists() else b''
    line = ('restrict ' + ' '.join(key.split()[:2])).encode()
    # Earlier VM preparation kept the key comment on the line.
    if not any(entry.split()[:3] == line.split() for entry in before.splitlines()):
        with file.open('ab') as stream:
            if before and not before.endswith(b'\n'):
                stream.write(b'\n')
            stream.write(line + b'\n')
            stream.flush()
            os.fsync(stream.fileno())
    os.chown(directory, account.pw_uid, account.pw_gid)
    os.chmod(directory, 0o700)
    os.chown(file, account.pw_uid, account.pw_gid)
    os.chmod(file, 0o600)


if __name__ == '__main__':
    args = sys.argv[1:]
    any_key_type = args[:1] == ['--any-key-type']
    if any_key_type:
        args = args[1:]
    if len(args) != 2:
        sys.exit('Usage: authorize-provider-key.py [--any-key-type] ssh-user provider-public-key')
    authorize(args[0], args[1], any_key_type)
