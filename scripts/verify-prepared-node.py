#!/usr/bin/python3
"""Read-only validation before reusing an existing isolated VXNIP runtime."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

SOCKET = Path('/run/vxnip-nvke-containerd/containerd.sock')


def protected(path):
    for parent in [path, *path.parents]:
        st = parent.lstat()
        if parent.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError('Prepared runtime path is not protected: ' + str(parent))


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024**2), b''):
            value.update(chunk)
    return value.hexdigest()


def validate(artifacts, allow_active=False):
    if not allow_active:
        for path in ['/etc/kubernetes/kubelet.conf', '/etc/kubernetes/bootstrap-kubelet.conf', '/var/lib/vxnip-kubeadm/current.json']:
            if Path(path).exists():
                raise ValueError('Release the active allocation before reusing preparation')
    subprocess.run(['sha256sum', '--quiet', '-c', 'SHA256SUMS'], cwd=artifacts, check=True)
    root = Path(__file__).resolve().parents[1]
    pairs = [(root / 'scripts/vxnip-kubeadm', Path('/usr/local/sbin/vxnip-kubeadm')),
             (artifacts / 'nvke-agent', Path('/usr/local/bin/nvke-agent')),
             (artifacts / 'spire-agent', Path('/usr/local/bin/spire-agent')),
             (artifacts / 'vxnip-portmap', Path('/opt/cni/bin/vxnip-portmap'))]
    for expected, current in pairs:
        protected(current)
        if digest(expected) != digest(current):
            raise ValueError('Prepared node binary differs from verified input: ' + str(current))
    unit = Path('/etc/systemd/system/vxnip-nvke-containerd.service')
    protected(unit)
    pattern = r'^ExecStart=(/usr/bin/containerd|/opt/vxnip/runtime/bin/containerd) --config /etc/vxnip-nvke/containerd.toml --address /run/vxnip-nvke-containerd/containerd.sock --root (/[A-Za-z0-9_./-]+) --state /run/vxnip-nvke-containerd/state$'
    matches = re.findall(pattern, unit.read_text(), re.MULTILINE)
    if len(matches) != 1:
        raise ValueError('Unrecognized prepared containerd service; original configuration was retained')
    binary, runtime_root = matches[0]
    protected(Path(binary)); protected(Path(runtime_root))
    version = subprocess.check_output([binary, '--version'], text=True)
    if not re.search(r'\bv?2\.2\.1\b', version):
        raise ValueError('Prepared runtime must use the supported containerd 2.2.1')
    config = Path('/etc/vxnip-nvke/containerd.toml')
    protected(config)
    for name in re.findall(r'(?m)^imports = \["(/[A-Za-z0-9_./-]+)"\]$', config.read_text()):
        protected(Path(name))
    subprocess.run(['systemctl', 'is-active', '--quiet', unit.name], check=True)
    if not SOCKET.is_socket():
        raise ValueError('Prepared isolated CRI socket is unavailable')
    shared = Path('/run/containerd/containerd.sock')
    if shared.exists() and (shared.stat().st_dev, shared.stat().st_ino) == (SOCKET.stat().st_dev, SOCKET.stat().st_ino):
        raise ValueError('Prepared CRI is not isolated from the shared runtime')
    info = json.loads(subprocess.check_output(['crictl', '--config=/dev/null', '--runtime-endpoint', 'unix://' + str(SOCKET), '--timeout', '5s', 'info']))
    if not any(c['type'] == 'RuntimeReady' and c['status'] for c in info['status']['conditions']):
        raise ValueError('Prepared CRI is not Ready')
    # Compare packaged Kubernetes binaries without installing Debian packages.
    arch = subprocess.check_output(['dpkg', '--print-architecture'], text=True).strip()
    package = artifacts / ('nvke-kubeadm-distro-1.36.3_1_' + arch + '.deb')
    with tempfile.TemporaryDirectory(dir=artifacts.parent, prefix='.verify-prepared-') as tmp:
        subprocess.run(['dpkg-deb', '--extract', str(package), tmp], check=True)
        for name in ['kubeadm', 'kubelet', 'crictl']:
            installed = Path('/usr/bin') / name; protected(installed)
            if digest(Path(tmp) / 'usr/bin' / name) != digest(installed):
                raise ValueError('Prepared Kubernetes binary differs: ' + name)
    print('Prepared binaries and isolated CRI verified; existing storage and GPU runtime configuration retained.', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifacts', type=Path)
    parser.add_argument('--allow-active', action='store_true', help='Read-only compatibility check before normal departure')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('Use the locally authorized administrator account')
    validate(args.artifacts, args.allow_active)
