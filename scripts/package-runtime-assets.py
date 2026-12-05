#!/usr/bin/env python3
"""Publisher-only packaging of clean, verified NVKE runtime outputs."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import platform
import re
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/vxnip-cluster/scripts'))
import artifacts  # noqa: E402
from cluster import RELEASE  # noqa: E402


def sha256(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def checkout_sources():
    """Pins of a runtime published from this checkout: its provider pin and its own commit."""
    provider = json.loads((ROOT / 'config/provider-pin.json').read_text())['commit']
    utils = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    sources = {'provider': provider, 'utils': utils, 'nvke': RELEASE['nvke']}
    if not all(re.fullmatch(r'[a-f0-9]{40}', revision) for revision in sources.values()):
        raise ValueError('Publisher requires exact provider and vxnip-utils source commits')
    return sources


def validate_hostport(directory):
    binary = directory / 'vxnip-portmap'
    checksums = [line.split() for line in (directory / 'SHA256SUMS').read_text().splitlines()]
    expected = [row[0] for row in checksums if len(row) == 2 and row[1].lstrip('*') == binary.name]
    if binary.is_symlink() or not binary.is_file() or len(expected) != 1 or sha256(binary) != expected[0]:
        raise ValueError('Node artifacts require a verified vxnip-portmap binary')
    version = subprocess.check_output([str(binary), '--version'], stderr=subprocess.STDOUT, text=True, timeout=10)
    if 'CNI portmap plugin v1.9.0\n' not in version:
        raise ValueError('Node artifacts require portmap 1.9.0')


def pack(directory, role, arch, output, tag, sources=None):
    sources = RELEASE if sources is None else sources
    root_name = 'management-bundle' if role == 'manager' else 'artifacts'
    selected = []
    if role == 'manager':
        for path in sorted(directory.rglob('*')):
            if path.is_symlink():
                raise ValueError('Symlinks are not shipped in runtime assets')
            if path.is_file():
                selected.append((path, path.relative_to(directory)))
    else:
        selected.append((directory / 'SHA256SUMS', Path('SHA256SUMS')))
        for line in (directory / 'SHA256SUMS').read_text().splitlines():
            digest, name = line.split(maxsplit=1)
            name = name.removeprefix('*')
            if not re.fullmatch(r'[0-9a-f]{64}', digest) or '/' in name or name in ('.', '..'):
                raise ValueError('Invalid node runtime checksum entry')
            path = directory / name
            if path.is_symlink() or not path.is_file() or sha256(path) != digest:
                raise ValueError('Unverified node artifact: ' + name)
            selected.append((path, Path(name)))
    metadata = json.dumps({'schema': 1, 'role': role, 'arch': arch, 'sources': sources}, sort_keys=True).encode()
    total = len(metadata)
    archive_path = output / f'vxnip-{role}-{arch}.tar.gz'
    with tarfile.open(archive_path, 'x:gz', compresslevel=6) as tar:
        info = tarfile.TarInfo('asset.json')
        info.size, info.mode = len(metadata), 0o644
        tar.addfile(info, io.BytesIO(metadata))
        for path, relative in selected:
            if any(part in ('site', 'tenant', '.git', '__pycache__') for part in relative.parts) or path.name.endswith(('.kubeconfig', '.key')):
                raise ValueError('Private state is not a runtime asset: ' + str(relative))
            info = tar.gettarinfo(str(path), str(Path(root_name) / relative))
            if not info.isfile():
                raise ValueError('Only regular runtime files are published')
            info.uid = info.gid = info.mtime = 0
            info.uname = info.gname = ''
            info.mode = 0o755 if info.mode & 0o111 else 0o644
            total += info.size
            with path.open('rb') as stream:
                tar.addfile(info, stream)
    if archive_path.stat().st_size >= 2**31:
        raise ValueError('Runtime asset exceeds the GitHub release per-file limit')
    digest = sha256(archive_path)
    archive_path.with_suffix('.gz.sha256').write_text(digest + '  ' + archive_path.name + '\n')
    return {'role': role, 'arch': arch, 'size': archive_path.stat().st_size,
            'unpacked_size': total, 'sha256': digest,
            'url': artifacts.ORIGIN + tag + '/' + archive_path.name}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workspace', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--arch', required=True, choices=('amd64', 'arm64'))
    parser.add_argument('--tag', required=True)
    args = parser.parse_args()
    native = {'x86_64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine())
    if native != args.arch or not re.fullmatch(r'runtime-v[0-9A-Za-z.-]+', args.tag):
        raise ValueError('Publish on the native architecture with a versioned runtime tag')
    sources = checkout_sources()
    for checkout, revision in sources.items():
        actual = subprocess.check_output(['git', '-C', str(args.workspace / checkout), 'rev-parse', 'HEAD'], text=True).strip()
        if actual != revision:
            raise ValueError('Workspace source revision differs: ' + checkout)
    manager = args.workspace / 'management-bundle'
    validate_hostport(args.workspace / 'artifacts')
    subprocess.run(['sha256sum', '--quiet', '-c', 'SHA256SUMS'], cwd=manager, check=True)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    assets = {}
    for role, directory in (('manager', manager), ('node', args.workspace / 'artifacts')):
        assets[role + '-' + args.arch] = pack(directory, role, args.arch, args.output, args.tag, sources=sources)
    (args.output / ('manifest-' + args.arch + '.json')).write_text(json.dumps({'schema': 1, 'sources': sources, 'assets': assets}, indent=2))


if __name__ == '__main__':
    main()
