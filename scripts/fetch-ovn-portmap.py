#!/usr/bin/env python3
"""Install only portmap from a pinned, checksum-verified upstream CNI archive."""
import argparse
import hashlib
import io
import os
from pathlib import Path
import platform
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen

VERSION = '1.9.0'
CHECKSUMS = {
    'amd64': '58c03705426e929658f45a851df15a86d06ef680cacbf3f2dc127731ca265c28',
    'arm64': '2596ef56329dd1269026f46b8df262f09ba43c92dbfb940e1e69fbccccd30a29',
}


def install(arch, output, archive=None):
    output = Path(output)
    if output.exists() or output.is_symlink():
        raise ValueError('Refusing to replace an existing binary: ' + str(output))
    name = f'cni-plugins-linux-{arch}-v{VERSION}.tgz'
    if archive:
        content = Path(archive).read_bytes()
    else:
        url = f'https://github.com/containernetworking/plugins/releases/download/v{VERSION}/{name}'
        with urlopen(url, timeout=120) as response:
            content = response.read(100 * 2**20)
    if hashlib.sha256(content).hexdigest() != CHECKSUMS[arch]:
        raise ValueError('CNI archive SHA-256 mismatch')
    with tarfile.open(fileobj=io.BytesIO(content), mode='r:gz') as package:
        entries = [entry for entry in package if entry.name.lstrip('./') == 'portmap']
        if len(entries) != 1 or not entries[0].isfile():
            raise ValueError('Expected exactly one regular portmap binary')
        data = package.extractfile(entries[0]).read()
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix='.vxnip-portmap-', dir=output.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), 0o755)
        version = subprocess.check_output([temporary, '--version'], stderr=subprocess.STDOUT,
                                          text=True, timeout=10)
        if f'plugin v{VERSION}' not in version:
            raise ValueError('Unexpected portmap version or architecture')
        # link() also refuses an existing destination instead of overwriting it.
        os.link(temporary, output)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--arch', choices=tuple(CHECKSUMS),
                        default={'aarch64': 'arm64', 'x86_64': 'amd64'}.get(platform.machine()))
    parser.add_argument('--output', default='/opt/cni/bin/vxnip-portmap')
    parser.add_argument('--archive', help='Use an offline archive with the same pinned SHA-256')
    args = parser.parse_args()
    if not args.arch:
        parser.error('Specify a supported native Linux architecture')
    install(args.arch, args.output, args.archive)


if __name__ == '__main__':
    main()
