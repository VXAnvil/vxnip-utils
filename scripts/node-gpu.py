"""Automatic NVIDIA preparation for a fresh, unallocated Ubuntu Worker."""
import csv
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from stat import S_ISLNK
import time
from urllib.request import urlopen

TOOLKIT_VERSION = '1.20.2-1'
KEY_URL = 'https://nvidia.github.io/libnvidia-container/gpgkey'
KEY_SHA256 = 'c880576d6cf75a48e5027a871bac70fd0421ab07d2b55f30877b21f1c87959c9'
CDI_ROOT = Path('/var/lib/vxnip-gpu/cdi')
RUNTIME_CONFIG = Path('/etc/vxnip-nvke/containerd.toml')
RUNTIME_UNIT = Path('/etc/systemd/system/vxnip-nvke-containerd.service')
PRIVATE_CONFIG = Path('/var/lib/vxnip-gpu/config/nvidia-container-runtime/config.toml')
PRIVATE_WRAPPER = Path('/usr/local/libexec/vxnip-nvidia-runtime')
BASE_CONFIG = '''version = 3
[plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.runc]
  runtime_type = "io.containerd.runc.v2"
[plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.runc.options]
  SystemdCgroup = true
'''
GPU_CONFIG = BASE_CONFIG + '''[plugins.'io.containerd.cri.v1.runtime']
  enable_cdi = true
  cdi_spec_dirs = ['/var/lib/vxnip-gpu/cdi', '/etc/cdi', '/var/run/cdi']
[plugins.'io.containerd.cri.v1.runtime'.containerd]
  default_runtime_name = 'runc'
[plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.nvidia]
  runtime_type = 'io.containerd.runc.v2'
  pod_annotations = ['cdi.k8s.io/vxnip-device-plugin']
[plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.nvidia.options]
  BinaryName = '/usr/local/libexec/vxnip-nvidia-runtime'
  SystemdCgroup = true
'''
TOOLKIT_PACKAGES = ('nvidia-container-toolkit', 'nvidia-container-toolkit-base', 'libnvidia-container-tools', 'libnvidia-container1')


class RebootRequired(RuntimeError):
    waiting_for_reboot = True


class GPU:
    def __init__(self, state, run, save, secure_directory, activity, say, mode='auto', atomic_file=None, prepared=False):
        self.root = state
        self.file = state / 'gpu.json'
        self.state = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.run_command, self.save_file, self.secure_directory = run, save, secure_directory
        self.activity, self.say, self.mode = activity, say, mode
        self.atomic_file = atomic_file
        self.prepared = prepared

    def save(self, **values):
        self.state.update(values); self.save_file(self.file, self.state)

    def query(self, args, check=False):
        result = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
        with (self.root / 'gpu-probe.log').open('a') as output:
            os.fchmod(output.fileno(), 0o600)
            output.write('GPU probe: ' + args[0] + '\n' + result.stdout + result.stderr)
        if check and result.returncode:
            raise RuntimeError('GPU probe failed: ' + args[0] + '; private log: ' + str(self.root / 'gpu-probe.log'))
        return result

    def pci(self):
        found = []
        for path in sorted(Path('/sys/bus/pci/devices').glob('*')):
            try:
                if (path / 'vendor').read_text().strip() == '0x10de' and (path / 'class').read_text().strip().startswith('0x03'):
                    found.append(path.name)
            except FileNotFoundError:
                continue
        return found

    def driver(self):
        if not shutil.which('nvidia-smi'):
            return None
        result = self.query(['nvidia-smi', '--query-gpu=uuid,driver_version', '--format=csv,noheader,nounits'])
        if result.returncode:
            return None
        rows = list(csv.reader(result.stdout.splitlines(), skipinitialspace=True))
        if not rows or any(len(row) != 2 or not re.fullmatch(r'GPU-[0-9a-fA-F-]{36}', row[0].strip()) for row in rows):
            return None
        uuids = [row[0].strip() for row in rows]
        if len(uuids) != len(set(uuids)):
            raise RuntimeError('NVIDIA driver returned duplicate GPU UUIDs.')
        return {'uuids': uuids, 'versions': sorted({row[1].strip() for row in rows})}

    def boot(self):
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()

    def driver_packages(self):
        result = self.query(['dpkg-query', '-W', '-f=${binary:Package} ${db:Status-Status}\n', 'nvidia-driver-*', 'nvidia-headless-*', 'nvidia-dkms-*'])
        return [line.split()[0] for line in result.stdout.splitlines() if line.endswith(' installed')]

    def driver_utilities(self):
        packages = self.state.get('installedDriverPackages', [])
        branches = set()
        for name in packages:
            match = re.fullmatch(r'nvidia-(?:driver|headless(?:-no-dkms)?|dkms)-(\d+(?:-server)?)(?:-open)?(?::(?:amd64|arm64))?', name)
            if match:
                branches.add(match.group(1))
        if len(branches) != 1:
            raise RuntimeError('Cannot determine the installed NVIDIA driver branch for matching utilities.')
        name = 'nvidia-utils-' + branches.pop()
        self.apt([name], allowed=[name])
        self.save(driverPhase='installed')

    def apt(self, packages, allowed=()):
        env = dict(os.environ, DEBIAN_FRONTEND='noninteractive', NEEDRESTART_MODE='l', LC_ALL='C')
        self.run_command(['apt-get', 'update', '-qq'], env)
        plan = self.query(['apt-get', '-s', '--no-remove', 'install', *packages], check=True).stdout
        if re.search(r'(?m)^Remv ', plan):
            raise RuntimeError('GPU dependency installation would remove existing packages; inspect the private log.')
        for package in re.findall(r'(?m)^Inst (\S+) \[', plan):
            name = package.split(':')[0]
            protected = re.match(r'^(?:nvidia-(?:driver|dkms|kernel|headless)|libnvidia-(?!container)|linux-(?:image|modules)|docker|moby|containerd|runc$|systemd$|kubelet$)', name)
            if protected and name not in allowed:
                raise RuntimeError('GPU dependency installation would upgrade a protected driver or shared service: ' + name)
        self.run_command(['apt-get', '-y', '--no-remove', '-o', 'Dpkg::Options::=--force-confold', 'install', *packages], env)

    def reboot_message(self):
        secure = self.query(['mokutil', '--sb-state']).stdout if shutil.which('mokutil') else ''
        suffix = ' Secure Boot is enabled; complete firmware MOK enrollment if prompted. Secure Boot was not disabled.' if 'enabled' in secure.lower() else ''
        return 'NVIDIA packages are installed, but the driver is not usable yet. Reboot this machine; VXNIP resumes automatically.' + suffix

    def prepare_driver(self):
        current = self.driver()
        if current:
            previous = self.state.get('driver')
            if previous and set(previous['uuids']) != set(current['uuids']):
                raise RuntimeError('GPU identities changed during preparation; original state is preserved.')
            self.save(driver=current, driverPhase='ready')
            self.say('✅ NVIDIA driver is healthy; preserving version ' + ', '.join(current['versions']))
            return
        if self.state.get('driverPhase') == 'utilities':
            self.driver_utilities()
        if self.state.get('driverPhase') in ('installed', 'waiting-reboot'):
            if self.state.get('driverBoot') == self.boot():
                raise RebootRequired(self.reboot_message())
            self.query(['modprobe', 'nvidia'])
            if self.driver():
                return self.prepare_driver()
            self.save(driverPhase='waiting-reboot')
            raise RebootRequired('NVIDIA driver is still unavailable after reboot. ' + self.reboot_message() + ' Check journalctl -k for module-signature or hardware errors.')
        installed = self.driver_packages()
        if not installed and self.state.get('driverPhase') != 'installing' and (
                shutil.which('nvidia-uninstall') or Path('/proc/driver/nvidia/version').exists()):
            raise RuntimeError('An existing unmanaged NVIDIA driver is unhealthy. It was not replaced; inspect the local driver before continuing.')
        if installed and self.state.get('driverPhase') != 'installing':
            self.query(['modprobe', 'nvidia'])
            if self.driver():
                return self.prepare_driver()
            self.save(driverPhase='waiting-reboot', driverBoot=self.boot(), preservedDriverPackages=installed)
            raise RebootRequired(self.reboot_message())
        with self.activity('Installing Ubuntu NVIDIA driver support'):
            self.apt(['ubuntu-drivers-common', 'mokutil'])
            candidates = self.query(['ubuntu-drivers', 'list', '--gpgpu'], check=True).stdout
            packages = re.findall(r'(?m)^\s*(nvidia-driver-[a-zA-Z0-9.-]+)', candidates)
            if not packages:
                raise RuntimeError('Ubuntu has no supported NVIDIA compute driver for this hardware/kernel. No driver was forced.')
            self.save(driverPhase='installing', driverCandidates=packages, driverBoot=self.boot())
            self.run_command(['ubuntu-drivers', 'install', '--gpgpu'], dict(os.environ, DEBIAN_FRONTEND='noninteractive', NEEDRESTART_MODE='l', LC_ALL='C'))
            self.save(driverPhase='utilities', installedDriverPackages=self.driver_packages())
            self.driver_utilities()
            self.query(['modprobe', 'nvidia'])
            if not self.driver():
                self.save(driverPhase='waiting-reboot')
                raise RebootRequired(self.reboot_message())
        self.prepare_driver()

    def toolkit_ready(self):
        if not all(shutil.which(name) for name in ('nvidia-ctk', 'nvidia-container-runtime', 'nvidia-cdi-hook')):
            return False
        result = self.query(['nvidia-ctk', '--version'])
        version = re.search(r'\b(\d+)\.(\d+)\.(\d+)\b', result.stdout)
        return result.returncode == 0 and version is not None and tuple(map(int, version.groups())) >= (1, 18, 0)

    def own_file(self, path, data, mode=0o644):
        self.secure_directory(path.parent)
        if path.exists() or path.is_symlink():
            stat = path.lstat()
            if path.is_symlink() or stat.st_uid != 0 or stat.st_mode & 0o022 or path.read_bytes() != data:
                raise RuntimeError('Existing GPU setup file differs; it was not overwritten: ' + str(path))
            return
        with path.open('xb') as output:
            os.fchmod(output.fileno(), mode); output.write(data)

    def configure_fresh_runtime(self, runtime_root='/var/lib/vxnip-nvke-containerd'):
        # Called only after this installer completed fresh CPU preparation.
        # It also supports old managers whose node bundle predates GPU setup.
        with self.activity('Configuring the isolated GPU runtime'):
            self.secure_directory(RUNTIME_CONFIG.parent)
            st = RUNTIME_CONFIG.lstat()
            if RUNTIME_CONFIG.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
                raise RuntimeError('Isolated runtime configuration is not root-protected.')
            current = RUNTIME_CONFIG.read_text()
            if current not in (BASE_CONFIG, GPU_CONFIG):
                raise RuntimeError('Isolated runtime configuration differs from this installer; original configuration is preserved.')
            runtime_root=str(runtime_root)
            if not re.fullmatch(r'/[A-Za-z0-9_./-]+',runtime_root) or '..' in Path(runtime_root).parts:
                raise RuntimeError('Invalid isolated runtime storage path; configuration is preserved.')
            for path in [Path(runtime_root),*Path(runtime_root).parents]:
                st=path.lstat()
                if S_ISLNK(st.st_mode) or st.st_uid!=0 or st.st_mode&0o022:
                    raise RuntimeError('Isolated runtime storage is not root-protected.')
            expected='ExecStart=/opt/vxnip/runtime/bin/containerd --config /etc/vxnip-nvke/containerd.toml --address /run/vxnip-nvke-containerd/containerd.sock --root '+runtime_root+' --state /run/vxnip-nvke-containerd/state'
            commands=[line.strip() for line in RUNTIME_UNIT.read_text().splitlines() if line.strip().startswith('Exec')]
            dropins=RUNTIME_UNIT.with_name(RUNTIME_UNIT.name+'.d');st=RUNTIME_UNIT.lstat()
            if RUNTIME_UNIT.is_symlink() or st.st_uid!=0 or st.st_mode&0o022 or commands!=[expected] or \
                    dropins.is_symlink() or dropins.exists() and any(dropins.iterdir()):
                raise RuntimeError('Isolated containerd service identity differs; no runtime was restarted.')
            private = '''accept-nvidia-visible-devices-envvar-when-unprivileged = false
[nvidia-container-runtime]
mode = 'cdi'
runtimes = ['/opt/vxnip/runtime/bin/runc']
[nvidia-container-runtime.modes.cdi]
annotation-prefixes = ['cdi.k8s.io/']
default-kind = 'nvidia.com/gpu'
spec-dirs = ['/var/lib/vxnip-gpu/cdi', '/etc/cdi', '/var/run/cdi']
'''
            self.own_file(PRIVATE_CONFIG, private.encode())
            wrapper = '''#!/bin/sh
export NVIDIA_CTK_CONFIG_FILE_PATH=/var/lib/vxnip-gpu/config/nvidia-container-runtime/config.toml
export XDG_CONFIG_HOME=/var/lib/vxnip-gpu/config
exec /usr/bin/nvidia-container-runtime "$@"
'''
            self.own_file(PRIVATE_WRAPPER, wrapper.encode(), 0o755)
            self.save(runtimePhase='configuring', runtimeSHA256=hashlib.sha256(GPU_CONFIG.encode()).hexdigest())
            if current != GPU_CONFIG:
                self.atomic_file(RUNTIME_CONFIG, GPU_CONFIG.encode(), 0o644)
            self.run_command(['systemctl', 'restart', 'vxnip-nvke-containerd.service'])
            deadline = time.monotonic() + 60
            while True:
                result = self.query(['crictl', '--config=/dev/null', '--runtime-endpoint', 'unix:///run/vxnip-nvke-containerd/containerd.sock', '--timeout', '2s', 'info'])
                try:
                    info = json.loads(result.stdout) if result.returncode == 0 else {}
                    ready = any(c.get('type') == 'RuntimeReady' and c.get('status') is True
                                for c in info.get('status', {}).get('conditions', []))
                except (ValueError, TypeError, AttributeError):
                    ready = False
                if ready:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError('The isolated GPU container runtime is not Ready after 60s; inspect ' + str(self.root / 'gpu-probe.log'))
                time.sleep(1)
            self.save(runtimePhase='ready')

    def validate_prepared_runtime(self, check_binaries=True):
        def protected(path):
            for parent in [path, *path.parents]:
                st = parent.lstat()
                if parent.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
                    raise RuntimeError('Existing GPU runtime path is not protected: ' + str(parent))
        protected(RUNTIME_CONFIG)
        text = RUNTIME_CONFIG.read_text()
        for imports in re.findall(r'(?m)^imports\s*=\s*(\[[^\n]*\])\s*$', text):
            for name in ast.literal_eval(imports):
                path = Path(name)
                if not path.is_absolute():
                    raise RuntimeError('Existing GPU runtime import is not absolute.')
                protected(path); text += '\n' + path.read_text()
        if not all(re.search(pattern, text) for pattern in (
                r'enable_cdi\s*=\s*true', r'runtimes\.nvidia\]',
                r'cdi\.k8s\.io/vxnip-device-plugin')):
            raise RuntimeError('Existing prepared runtime has no verified NVIDIA/CDI handler. CPU runtime retrofit is not automatic; original configuration is preserved.')
        matches = re.findall(r'BinaryName\s*=\s*[\x27\x22](/usr/bin/nvidia-container-runtime|/usr/local/libexec/vxnip-nvidia-runtime)[\x27\x22]', text)
        if not matches:
            raise RuntimeError('Existing NVIDIA runtime binary cannot be verified.')
        if not check_binaries:
            return
        for binary in matches:
            protected(Path(binary))
            if not os.access(binary, os.X_OK):
                raise RuntimeError('Existing NVIDIA runtime binary is not executable.')
        if str(PRIVATE_WRAPPER) in matches:
            protected(PRIVATE_CONFIG)

    def repository(self):
        sources = list(Path('/etc/apt/sources.list.d').glob('*.list')) + list(Path('/etc/apt/sources.list.d').glob('*.sources'))
        for source in sources:
            text = '\n'.join(line for line in source.read_text().splitlines() if not line.lstrip().startswith('#'))
            if 'https://nvidia.github.io/libnvidia-container/stable/deb/' in text:
                if 'trusted=yes' in text or re.search(r'(?im)^Trusted:\s*yes', text):
                    raise RuntimeError('Existing NVIDIA repository disables signature verification; fix that source first.')
                self.say('Using the existing signed NVIDIA Container Toolkit repository.')
                return
        self.apt(['gpg'])
        with urlopen(KEY_URL, timeout=30) as response:
            if not response.url.startswith('https://'):
                raise RuntimeError('NVIDIA repository key redirected away from HTTPS.')
            key = response.read(128 * 1024)
        if hashlib.sha256(key).hexdigest() != KEY_SHA256:
            raise RuntimeError('NVIDIA repository signing key changed. Update the verified installer; no unverified key was trusted.')
        armored = self.root / 'nvidia-repository.asc'
        self.own_file(armored, key)
        keyring = self.root / 'nvidia-repository.gpg'
        if not keyring.exists():
            self.run_command(['gpg', '--batch', '--yes', '--dearmor', '--output', str(keyring), str(armored)])
        self.own_file(Path('/usr/share/keyrings/vxnip-nvidia-container-toolkit.gpg'), keyring.read_bytes())
        arch = self.query(['dpkg', '--print-architecture'], check=True).stdout.strip()
        if arch not in ('amd64', 'arm64'):
            raise RuntimeError('Unsupported NVIDIA Container Toolkit architecture.')
        line = 'deb [arch=' + arch + ' signed-by=/usr/share/keyrings/vxnip-nvidia-container-toolkit.gpg] https://nvidia.github.io/libnvidia-container/stable/deb/' + arch + ' /\n'
        self.own_file(Path('/etc/apt/sources.list.d/vxnip-nvidia-container-toolkit.list'), line.encode())

    def prepare_toolkit(self):
        with self.activity('Preparing NVIDIA Container Toolkit and CDI'):
            if not self.toolkit_ready():
                self.repository()
                self.apt([name + '=' + TOOLKIT_VERSION for name in TOOLKIT_PACKAGES], allowed=TOOLKIT_PACKAGES)
                if not self.toolkit_ready():
                    raise RuntimeError('NVIDIA Container Toolkit installation did not provide the required runtime and CDI tools.')
            else:
                self.say('✅ NVIDIA Container Toolkit is already usable; preserving installed packages.')
            self.secure_directory(CDI_ROOT)
            self.run_command(['nvidia-ctk', 'cdi', 'generate', '--format=json', '--output', str(CDI_ROOT / 'vxnip-nvidia.json')])
            spec = json.loads((CDI_ROOT / 'vxnip-nvidia.json').read_text())
            names = {device['name'] for device in spec.get('devices', [])}
            if spec.get('kind') != 'nvidia.com/gpu' or 'all' not in names:
                raise RuntimeError('Generated NVIDIA CDI specification has no all-GPU device.')
            self.save(toolkitPhase='ready', cdiDirectory=str(CDI_ROOT))

    def prepare(self):
        if self.mode == 'off':
            self.save(enabled=False); self.say('GPU auto-preparation is disabled.'); return False
        detected, current = self.pci(), self.driver()
        if not detected and not current:
            if self.mode == 'required':
                raise RuntimeError('GPU mode is required, but no NVIDIA display/compute device was detected.')
            self.save(enabled=False); self.say('No NVIDIA GPU detected; continuing as a CPU Worker.'); return False
        if self.prepared:
            # Check ownership and configuration before package changes, but
            # allow auto-installation to restore a missing Toolkit binary.
            self.validate_prepared_runtime(check_binaries=False)
        self.save(enabled=True)
        self.prepare_driver()
        before = self.state['driver']
        if detected and len(detected) != len(before['uuids']):
            raise RuntimeError('Not all detected NVIDIA PCI devices are usable by the driver.')
        self.prepare_toolkit()
        if self.prepared:
            self.validate_prepared_runtime()
        if self.driver() != before:
            raise RuntimeError('GPU driver or device identity changed during Toolkit preparation; inspect the private log.')
        self.say('✅ GPU dependencies are ready; driver and Toolkit verified.')
        return True
