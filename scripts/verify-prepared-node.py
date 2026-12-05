#!/usr/bin/python3
"""Validate preparation; optionally start only its verified isolated runtime."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

SOCKET = Path('/run/vxnip-nvke-containerd/containerd.sock')
# Exact helper shipped by provider 5a6ac9f. Only idle reinstall may replace it.
PREDECESSOR_HELPERS = {'e27be0a8fc190547e7e9aa3075b2bb65541ce47fbd01fe0b923bd9d5493b2125'}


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


def validate(artifacts, allow_active=False, start_runtime=False, host_root=Path('/'), source_root=None):
    def installed(path):
        return host_root / path.lstrip('/')
    if allow_active and start_runtime:
        raise ValueError('--allow-active inspection cannot start a runtime')
    if not allow_active:
        for path in ['/etc/kubernetes/kubelet.conf', '/etc/kubernetes/bootstrap-kubelet.conf', '/var/lib/vxnip-kubeadm/current.json']:
            if installed(path).exists():
                raise ValueError('Release the active allocation before reusing preparation')
    subprocess.run(['sha256sum', '--quiet', '-c', 'SHA256SUMS'], cwd=artifacts, check=True)
    root = source_root or Path(__file__).resolve().parents[1]
    protected(root)
    pairs = [(root / 'scripts/vxnip-kubeadm', installed('/usr/local/sbin/vxnip-kubeadm')),
             (artifacts / 'nvke-agent', installed('/usr/local/bin/nvke-agent')),
             (artifacts / 'spire-agent', installed('/usr/local/bin/spire-agent')),
             (artifacts / 'vxnip-portmap', installed('/opt/cni/bin/vxnip-portmap')),
             (root / 'scripts/ovn-portmap.py', installed('/usr/local/libexec/vxnip-ovn-portmap')),
             (root / 'config/vxnip-ovn-portmap.service', installed('/etc/systemd/system/vxnip-ovn-portmap.service'))]
    helper_upgrade = None
    for expected, current in pairs:
        protected(current)
        if digest(expected) != digest(current):
            if current == installed('/usr/local/sbin/vxnip-kubeadm') and start_runtime and not allow_active and digest(current) in PREDECESSOR_HELPERS:
                helper_upgrade = (expected,current)
            else:
                raise ValueError('Prepared node binary differs from verified input: ' + str(current))
    watcher = installed('/etc/systemd/system/vxnip-ovn-portmap.service')
    watcher_dropins = watcher.with_name(watcher.name + '.d')
    if start_runtime and (watcher_dropins.is_symlink() or (watcher_dropins.exists() and any(watcher_dropins.iterdir()))):
        raise ValueError('Prepared portmap watcher has custom drop-ins; it was not enabled')
    unit = installed('/etc/systemd/system/vxnip-nvke-containerd.service')
    protected(unit)
    pattern = r'^ExecStart=(/usr/bin/containerd|/opt/vxnip/runtime/bin/containerd) --config /etc/vxnip-nvke/containerd.toml --address /run/vxnip-nvke-containerd/containerd.sock --root (/[A-Za-z0-9_./-]+) --state /run/vxnip-nvke-containerd/state$'
    matches = re.findall(pattern, unit.read_text(), re.MULTILINE)
    if len(matches) != 1:
        raise ValueError('Unrecognized prepared containerd service; original configuration was retained')
    binary, runtime_root = matches[0]
    protected(installed(binary)); protected(installed(runtime_root))
    version = subprocess.check_output([str(installed(binary)), '--version'], text=True)
    if not re.search(r'\bv?2\.2\.1\b', version):
        raise ValueError('Prepared runtime must use the supported containerd 2.2.1')
    config = installed('/etc/vxnip-nvke/containerd.toml')
    protected(config)
    for name in re.findall(r'(?m)^imports = \["(/[A-Za-z0-9_./-]+)"\]$', config.read_text()):
        protected(installed(name))
    # Compare packaged Kubernetes binaries without installing Debian packages.
    arch = subprocess.check_output(['dpkg', '--print-architecture'], text=True).strip()
    package = artifacts / ('nvke-kubeadm-distro-1.36.3_1_' + arch + '.deb')
    with tempfile.TemporaryDirectory(dir=artifacts.parent, prefix='.verify-prepared-') as tmp:
        subprocess.run(['dpkg-deb', '--extract', str(package), tmp], check=True)
        for name in ['kubeadm', 'kubelet', 'crictl']:
            current = installed('/usr/bin/' + name); protected(current)
            if digest(Path(tmp) / 'usr/bin' / name) != digest(current):
                raise ValueError('Prepared Kubernetes binary differs: ' + name)
    # Every binary/configuration check above must finish before starting a
    # stopped runtime. Inspection callers retain the original read-only mode.
    if start_runtime:
        directives = [line.strip() for line in unit.read_text().splitlines() if line.strip().startswith('Exec')]
        dropins = unit.with_name(unit.name + '.d')
        if directives != ['ExecStart=' + matches[0][0] + ' --config /etc/vxnip-nvke/containerd.toml --address ' +
                          '/run/vxnip-nvke-containerd/containerd.sock --root ' + runtime_root + ' --state /run/vxnip-nvke-containerd/state'] or \
                dropins.is_symlink() or (dropins.exists() and any(dropins.iterdir())):
            raise ValueError('Prepared runtime has custom service commands; it was not started')
        if helper_upgrade:
            expected,current = helper_upgrade
            backup = current.with_name(current.name+'.before-address-recovery')
            if backup.exists() and (backup.is_symlink() or digest(backup) != digest(current)):
                raise ValueError('Previous helper backup differs; original helper is preserved')
            if not backup.exists():
                with backup.open('xb') as output:
                    os.fchmod(output.fileno(),0o600); output.write(current.read_bytes()); output.flush(); os.fsync(output.fileno())
            fd,temporary = tempfile.mkstemp(prefix='.vxnip-kubeadm-',dir=current.parent)
            try:
                with os.fdopen(fd,'wb') as output:
                    os.fchmod(output.fileno(),0o755); output.write(expected.read_bytes()); output.flush(); os.fsync(output.fileno())
                Path(temporary).replace(current)
            finally:
                Path(temporary).unlink(missing_ok=True)
        subprocess.run(['systemctl', 'start', unit.name], check=True)
    subprocess.run(['systemctl', 'is-active', '--quiet', unit.name], check=True)
    runtime_socket = installed(str(SOCKET))
    shared = installed('/run/containerd/containerd.sock')
    deadline = time.monotonic() + (60 if start_runtime else 0)
    while True:
        if shared.exists() and runtime_socket.exists() and \
                (shared.stat().st_dev, shared.stat().st_ino) == (runtime_socket.stat().st_dev, runtime_socket.stat().st_ino):
            raise ValueError('Prepared CRI is not isolated from the shared runtime')
        if runtime_socket.is_socket():
            try:
                info = json.loads(subprocess.check_output(['crictl', '--config=/dev/null', '--runtime-endpoint',
                    'unix://' + str(SOCKET), '--timeout', '2s', 'info'], timeout=5, stderr=subprocess.PIPE))
                if any(c['type'] == 'RuntimeReady' and c['status'] is True for c in info['status']['conditions']):
                    break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                pass
        if time.monotonic() >= deadline:
            raise ValueError('Prepared isolated CRI is not Ready; runtime state is preserved')
        time.sleep(1)
    if start_runtime:
        subprocess.run(['systemctl', 'enable', '--now', watcher.name], check=True)
    print('Prepared binaries and isolated CRI verified; existing storage and GPU runtime configuration retained.', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifacts', type=Path)
    parser.add_argument('--allow-active', action='store_true', help='Read-only compatibility check before normal departure')
    parser.add_argument('--start-runtime', action='store_true', help='After validation, start the isolated runtime for reinstall')
    parser.add_argument('--source-root', type=Path, help='Original verified installer bundle whose binaries must match')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('Use the locally authorized administrator account')
    validate(args.artifacts, args.allow_active, args.start_runtime, source_root=args.source_root)
