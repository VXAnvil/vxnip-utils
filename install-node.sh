#!/bin/bash
# Generated installer. Bootstrap requires only standard Ubuntu Bash/apt/systemd.
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run the installer with sudo bash.' >&2; exit 1; }
export LC_ALL=C
command -v apt-get >/dev/null && command -v systemctl >/dev/null || {
    echo 'Ubuntu with apt and systemd is required.' >&2; exit 1;
}
missing=()
for package in python3 ca-certificates curl iproute2 procps util-linux; do
    [[ $(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true) == installed ]] || missing+=("$package")
done
if (( ${#missing[@]} )); then

    if ! command -v python3 >/dev/null; then
        for file in /etc/kubernetes/kubelet.conf /etc/kubernetes/bootstrap-kubelet.conf /var/lib/vxnip-kubeadm/current.json /var/lib/homelab-kubeadm/current.json /var/lib/etcd/member; do
            [[ ! -e $file ]] || { echo 'Existing cluster configuration found; original state is preserved.' >&2; exit 1; }
        done
    fi

    bootstrap_log=$(mktemp /tmp/vxnip-bootstrap.XXXXXXXX.log)
    chmod 600 "$bootstrap_log"
    bootstrap_run() {
        local label=$1 elapsed=0 pid status
        shift
        printf '⏳ %s; private log: %s\n' "$label" "$bootstrap_log"
        "$@" >>"$bootstrap_log" 2>&1 &
        pid=$!
        while kill -0 "$pid" 2>/dev/null; do
            sleep 1
            elapsed=$((elapsed + 1))
            if (( elapsed % 10 == 0 )); then printf '⏳ %s · %ss elapsed\n' "$label" "$elapsed"; fi
        done
        if wait "$pid"; then status=0; else status=$?; fi
        if (( status != 0 )); then
            printf '❌ %s failed; private log: %s\n' "$label" "$bootstrap_log" >&2
            return "$status"
        fi
        printf '✅ %s\n' "$label"
    }
    bootstrap_run 'Refreshing Ubuntu package metadata' apt-get update -qq
    bootstrap_run 'Installing base dependencies' env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y --no-remove --no-install-recommends "${missing[@]}"
fi

exec /usr/bin/python3 - "$@" <<'VXNIP_NODE_INSTALLER_PYTHON'
_VXNIP_GPU_SOURCE = '"""Automatic NVIDIA preparation for a fresh, unallocated Ubuntu Worker."""\nimport csv\nimport ast\nimport hashlib\nimport json\nimport os\nfrom pathlib import Path\nimport re\nimport shutil\nimport subprocess\nfrom stat import S_ISLNK\nimport time\nfrom urllib.request import urlopen\n\nTOOLKIT_VERSION = \'1.20.2-1\'\nKEY_URL = \'https://nvidia.github.io/libnvidia-container/gpgkey\'\nKEY_SHA256 = \'c880576d6cf75a48e5027a871bac70fd0421ab07d2b55f30877b21f1c87959c9\'\nCDI_ROOT = Path(\'/var/lib/vxnip-gpu/cdi\')\nRUNTIME_CONFIG = Path(\'/etc/vxnip-nvke/containerd.toml\')\nRUNTIME_UNIT = Path(\'/etc/systemd/system/vxnip-nvke-containerd.service\')\nPRIVATE_CONFIG = Path(\'/var/lib/vxnip-gpu/config/nvidia-container-runtime/config.toml\')\nPRIVATE_WRAPPER = Path(\'/usr/local/libexec/vxnip-nvidia-runtime\')\nBASE_CONFIG = \'\'\'version = 3\n[plugins.\'io.containerd.cri.v1.runtime\'.containerd.runtimes.runc]\n  runtime_type = "io.containerd.runc.v2"\n[plugins.\'io.containerd.cri.v1.runtime\'.containerd.runtimes.runc.options]\n  SystemdCgroup = true\n\'\'\'\nGPU_CONFIG = BASE_CONFIG + \'\'\'[plugins.\'io.containerd.cri.v1.runtime\']\n  enable_cdi = true\n  cdi_spec_dirs = [\'/var/lib/vxnip-gpu/cdi\', \'/etc/cdi\', \'/var/run/cdi\']\n[plugins.\'io.containerd.cri.v1.runtime\'.containerd]\n  default_runtime_name = \'runc\'\n[plugins.\'io.containerd.cri.v1.runtime\'.containerd.runtimes.nvidia]\n  runtime_type = \'io.containerd.runc.v2\'\n  pod_annotations = [\'cdi.k8s.io/vxnip-device-plugin\']\n[plugins.\'io.containerd.cri.v1.runtime\'.containerd.runtimes.nvidia.options]\n  BinaryName = \'/usr/local/libexec/vxnip-nvidia-runtime\'\n  SystemdCgroup = true\n\'\'\'\nTOOLKIT_PACKAGES = (\'nvidia-container-toolkit\', \'nvidia-container-toolkit-base\', \'libnvidia-container-tools\', \'libnvidia-container1\')\n\n\nclass RebootRequired(RuntimeError):\n    waiting_for_reboot = True\n\n\nclass GPU:\n    def __init__(self, state, run, save, secure_directory, activity, say, mode=\'auto\', atomic_file=None, prepared=False):\n        self.root = state\n        self.file = state / \'gpu.json\'\n        self.state = json.loads(self.file.read_text()) if self.file.exists() else {}\n        self.run_command, self.save_file, self.secure_directory = run, save, secure_directory\n        self.activity, self.say, self.mode = activity, say, mode\n        self.atomic_file = atomic_file\n        self.prepared = prepared\n\n    def save(self, **values):\n        self.state.update(values); self.save_file(self.file, self.state)\n\n    def query(self, args, check=False):\n        result = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)\n        with (self.root / \'gpu-probe.log\').open(\'a\') as output:\n            os.fchmod(output.fileno(), 0o600)\n            output.write(\'GPU probe: \' + args[0] + \'\\n\' + result.stdout + result.stderr)\n        if check and result.returncode:\n            raise RuntimeError(\'GPU probe failed: \' + args[0] + \'; private log: \' + str(self.root / \'gpu-probe.log\'))\n        return result\n\n    def pci(self):\n        found = []\n        for path in sorted(Path(\'/sys/bus/pci/devices\').glob(\'*\')):\n            try:\n                if (path / \'vendor\').read_text().strip() == \'0x10de\' and (path / \'class\').read_text().strip().startswith(\'0x03\'):\n                    found.append(path.name)\n            except FileNotFoundError:\n                continue\n        return found\n\n    def driver(self):\n        if not shutil.which(\'nvidia-smi\'):\n            return None\n        result = self.query([\'nvidia-smi\', \'--query-gpu=uuid,driver_version\', \'--format=csv,noheader,nounits\'])\n        if result.returncode:\n            return None\n        rows = list(csv.reader(result.stdout.splitlines(), skipinitialspace=True))\n        if not rows or any(len(row) != 2 or not re.fullmatch(r\'GPU-[0-9a-fA-F-]{36}\', row[0].strip()) for row in rows):\n            return None\n        uuids = [row[0].strip() for row in rows]\n        if len(uuids) != len(set(uuids)):\n            raise RuntimeError(\'NVIDIA driver returned duplicate GPU UUIDs.\')\n        return {\'uuids\': uuids, \'versions\': sorted({row[1].strip() for row in rows})}\n\n    def boot(self):\n        return Path(\'/proc/sys/kernel/random/boot_id\').read_text().strip()\n\n    def driver_packages(self):\n        result = self.query([\'dpkg-query\', \'-W\', \'-f=${binary:Package} ${db:Status-Status}\\n\', \'nvidia-driver-*\', \'nvidia-headless-*\', \'nvidia-dkms-*\'])\n        return [line.split()[0] for line in result.stdout.splitlines() if line.endswith(\' installed\')]\n\n    def driver_utilities(self):\n        packages = self.state.get(\'installedDriverPackages\', [])\n        branches = set()\n        for name in packages:\n            match = re.fullmatch(r\'nvidia-(?:driver|headless(?:-no-dkms)?|dkms)-(\\d+(?:-server)?)(?:-open)?(?::(?:amd64|arm64))?\', name)\n            if match:\n                branches.add(match.group(1))\n        if len(branches) != 1:\n            raise RuntimeError(\'Cannot determine the installed NVIDIA driver branch for matching utilities.\')\n        name = \'nvidia-utils-\' + branches.pop()\n        self.apt([name], allowed=[name])\n        self.save(driverPhase=\'installed\')\n\n    def apt(self, packages, allowed=()):\n        env = dict(os.environ, DEBIAN_FRONTEND=\'noninteractive\', NEEDRESTART_MODE=\'l\', LC_ALL=\'C\')\n        self.run_command([\'apt-get\', \'update\', \'-qq\'], env)\n        plan = self.query([\'apt-get\', \'-s\', \'--no-remove\', \'install\', *packages], check=True).stdout\n        if re.search(r\'(?m)^Remv \', plan):\n            raise RuntimeError(\'GPU dependency installation would remove existing packages; inspect the private log.\')\n        for package in re.findall(r\'(?m)^Inst (\\S+) \\[\', plan):\n            name = package.split(\':\')[0]\n            protected = re.match(r\'^(?:nvidia-(?:driver|dkms|kernel|headless)|libnvidia-(?!container)|linux-(?:image|modules)|docker|moby|containerd|runc$|systemd$|kubelet$)\', name)\n            if protected and name not in allowed:\n                raise RuntimeError(\'GPU dependency installation would upgrade a protected driver or shared service: \' + name)\n        self.run_command([\'apt-get\', \'-y\', \'--no-remove\', \'-o\', \'Dpkg::Options::=--force-confold\', \'install\', *packages], env)\n\n    def reboot_message(self):\n        secure = self.query([\'mokutil\', \'--sb-state\']).stdout if shutil.which(\'mokutil\') else \'\'\n        suffix = \' Secure Boot is enabled; complete firmware MOK enrollment if prompted. Secure Boot was not disabled.\' if \'enabled\' in secure.lower() else \'\'\n        return \'NVIDIA packages are installed, but the driver is not usable yet. Reboot this machine; VXNIP resumes automatically.\' + suffix\n\n    def prepare_driver(self):\n        current = self.driver()\n        if current:\n            previous = self.state.get(\'driver\')\n            if previous and set(previous[\'uuids\']) != set(current[\'uuids\']):\n                raise RuntimeError(\'GPU identities changed during preparation; original state is preserved.\')\n            self.save(driver=current, driverPhase=\'ready\')\n            self.say(\'✅ NVIDIA driver is healthy; preserving version \' + \', \'.join(current[\'versions\']))\n            return\n        if self.state.get(\'driverPhase\') == \'utilities\':\n            self.driver_utilities()\n        if self.state.get(\'driverPhase\') in (\'installed\', \'waiting-reboot\'):\n            if self.state.get(\'driverBoot\') == self.boot():\n                raise RebootRequired(self.reboot_message())\n            self.query([\'modprobe\', \'nvidia\'])\n            if self.driver():\n                return self.prepare_driver()\n            self.save(driverPhase=\'waiting-reboot\')\n            raise RebootRequired(\'NVIDIA driver is still unavailable after reboot. \' + self.reboot_message() + \' Check journalctl -k for module-signature or hardware errors.\')\n        installed = self.driver_packages()\n        if not installed and self.state.get(\'driverPhase\') != \'installing\' and (\n                shutil.which(\'nvidia-uninstall\') or Path(\'/proc/driver/nvidia/version\').exists()):\n            raise RuntimeError(\'An existing unmanaged NVIDIA driver is unhealthy. It was not replaced; inspect the local driver before continuing.\')\n        if installed and self.state.get(\'driverPhase\') != \'installing\':\n            self.query([\'modprobe\', \'nvidia\'])\n            if self.driver():\n                return self.prepare_driver()\n            self.save(driverPhase=\'waiting-reboot\', driverBoot=self.boot(), preservedDriverPackages=installed)\n            raise RebootRequired(self.reboot_message())\n        with self.activity(\'Installing Ubuntu NVIDIA driver support\'):\n            self.apt([\'ubuntu-drivers-common\', \'mokutil\'])\n            candidates = self.query([\'ubuntu-drivers\', \'list\', \'--gpgpu\'], check=True).stdout\n            packages = re.findall(r\'(?m)^\\s*(nvidia-driver-[a-zA-Z0-9.-]+)\', candidates)\n            if not packages:\n                raise RuntimeError(\'Ubuntu has no supported NVIDIA compute driver for this hardware/kernel. No driver was forced.\')\n            self.save(driverPhase=\'installing\', driverCandidates=packages, driverBoot=self.boot())\n            self.run_command([\'ubuntu-drivers\', \'install\', \'--gpgpu\'], dict(os.environ, DEBIAN_FRONTEND=\'noninteractive\', NEEDRESTART_MODE=\'l\', LC_ALL=\'C\'))\n            self.save(driverPhase=\'utilities\', installedDriverPackages=self.driver_packages())\n            self.driver_utilities()\n            self.query([\'modprobe\', \'nvidia\'])\n            if not self.driver():\n                self.save(driverPhase=\'waiting-reboot\')\n                raise RebootRequired(self.reboot_message())\n        self.prepare_driver()\n\n    def toolkit_ready(self):\n        if not all(shutil.which(name) for name in (\'nvidia-ctk\', \'nvidia-container-runtime\', \'nvidia-cdi-hook\')):\n            return False\n        result = self.query([\'nvidia-ctk\', \'--version\'])\n        version = re.search(r\'\\b(\\d+)\\.(\\d+)\\.(\\d+)\\b\', result.stdout)\n        return result.returncode == 0 and version is not None and tuple(map(int, version.groups())) >= (1, 18, 0)\n\n    def own_file(self, path, data, mode=0o644):\n        self.secure_directory(path.parent)\n        if path.exists() or path.is_symlink():\n            stat = path.lstat()\n            if path.is_symlink() or stat.st_uid != 0 or stat.st_mode & 0o022 or path.read_bytes() != data:\n                raise RuntimeError(\'Existing GPU setup file differs; it was not overwritten: \' + str(path))\n            return\n        with path.open(\'xb\') as output:\n            os.fchmod(output.fileno(), mode); output.write(data)\n\n    def configure_fresh_runtime(self, runtime_root=\'/var/lib/vxnip-nvke-containerd\'):\n        # Called only after this installer completed fresh CPU preparation.\n        # It also supports old managers whose node bundle predates GPU setup.\n        with self.activity(\'Configuring the isolated GPU runtime\'):\n            self.secure_directory(RUNTIME_CONFIG.parent)\n            st = RUNTIME_CONFIG.lstat()\n            if RUNTIME_CONFIG.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:\n                raise RuntimeError(\'Isolated runtime configuration is not root-protected.\')\n            current = RUNTIME_CONFIG.read_text()\n            if current not in (BASE_CONFIG, GPU_CONFIG):\n                raise RuntimeError(\'Isolated runtime configuration differs from this installer; original configuration is preserved.\')\n            runtime_root=str(runtime_root)\n            if not re.fullmatch(r\'/[A-Za-z0-9_./-]+\',runtime_root) or \'..\' in Path(runtime_root).parts:\n                raise RuntimeError(\'Invalid isolated runtime storage path; configuration is preserved.\')\n            for path in [Path(runtime_root),*Path(runtime_root).parents]:\n                st=path.lstat()\n                if S_ISLNK(st.st_mode) or st.st_uid!=0 or st.st_mode&0o022:\n                    raise RuntimeError(\'Isolated runtime storage is not root-protected.\')\n            expected=\'ExecStart=/opt/vxnip/runtime/bin/containerd --config /etc/vxnip-nvke/containerd.toml --address /run/vxnip-nvke-containerd/containerd.sock --root \'+runtime_root+\' --state /run/vxnip-nvke-containerd/state\'\n            commands=[line.strip() for line in RUNTIME_UNIT.read_text().splitlines() if line.strip().startswith(\'Exec\')]\n            dropins=RUNTIME_UNIT.with_name(RUNTIME_UNIT.name+\'.d\');st=RUNTIME_UNIT.lstat()\n            if RUNTIME_UNIT.is_symlink() or st.st_uid!=0 or st.st_mode&0o022 or commands!=[expected] or \\\n                    dropins.is_symlink() or dropins.exists() and any(dropins.iterdir()):\n                raise RuntimeError(\'Isolated containerd service identity differs; no runtime was restarted.\')\n            private = \'\'\'accept-nvidia-visible-devices-envvar-when-unprivileged = false\n[nvidia-container-runtime]\nmode = \'cdi\'\nruntimes = [\'/opt/vxnip/runtime/bin/runc\']\n[nvidia-container-runtime.modes.cdi]\nannotation-prefixes = [\'cdi.k8s.io/\']\ndefault-kind = \'nvidia.com/gpu\'\nspec-dirs = [\'/var/lib/vxnip-gpu/cdi\', \'/etc/cdi\', \'/var/run/cdi\']\n\'\'\'\n            self.own_file(PRIVATE_CONFIG, private.encode())\n            wrapper = \'\'\'#!/bin/sh\nexport NVIDIA_CTK_CONFIG_FILE_PATH=/var/lib/vxnip-gpu/config/nvidia-container-runtime/config.toml\nexport XDG_CONFIG_HOME=/var/lib/vxnip-gpu/config\nexec /usr/bin/nvidia-container-runtime "$@"\n\'\'\'\n            self.own_file(PRIVATE_WRAPPER, wrapper.encode(), 0o755)\n            self.save(runtimePhase=\'configuring\', runtimeSHA256=hashlib.sha256(GPU_CONFIG.encode()).hexdigest())\n            if current != GPU_CONFIG:\n                self.atomic_file(RUNTIME_CONFIG, GPU_CONFIG.encode(), 0o644)\n            self.run_command([\'systemctl\', \'restart\', \'vxnip-nvke-containerd.service\'])\n            deadline = time.monotonic() + 60\n            while True:\n                result = self.query([\'crictl\', \'--config=/dev/null\', \'--runtime-endpoint\', \'unix:///run/vxnip-nvke-containerd/containerd.sock\', \'--timeout\', \'2s\', \'info\'])\n                try:\n                    info = json.loads(result.stdout) if result.returncode == 0 else {}\n                    ready = any(c.get(\'type\') == \'RuntimeReady\' and c.get(\'status\') is True\n                                for c in info.get(\'status\', {}).get(\'conditions\', []))\n                except (ValueError, TypeError, AttributeError):\n                    ready = False\n                if ready:\n                    break\n                if time.monotonic() >= deadline:\n                    raise RuntimeError(\'The isolated GPU container runtime is not Ready after 60s; inspect \' + str(self.root / \'gpu-probe.log\'))\n                time.sleep(1)\n            self.save(runtimePhase=\'ready\')\n\n    def validate_prepared_runtime(self, check_binaries=True):\n        def protected(path):\n            for parent in [path, *path.parents]:\n                st = parent.lstat()\n                if parent.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:\n                    raise RuntimeError(\'Existing GPU runtime path is not protected: \' + str(parent))\n        protected(RUNTIME_CONFIG)\n        text = RUNTIME_CONFIG.read_text()\n        for imports in re.findall(r\'(?m)^imports\\s*=\\s*(\\[[^\\n]*\\])\\s*$\', text):\n            for name in ast.literal_eval(imports):\n                path = Path(name)\n                if not path.is_absolute():\n                    raise RuntimeError(\'Existing GPU runtime import is not absolute.\')\n                protected(path); text += \'\\n\' + path.read_text()\n        if not all(re.search(pattern, text) for pattern in (\n                r\'enable_cdi\\s*=\\s*true\', r\'runtimes\\.nvidia\\]\',\n                r\'cdi\\.k8s\\.io/vxnip-device-plugin\')):\n            raise RuntimeError(\'Existing prepared runtime has no verified NVIDIA/CDI handler. CPU runtime retrofit is not automatic; original configuration is preserved.\')\n        matches = re.findall(r\'BinaryName\\s*=\\s*[\\x27\\x22](/usr/bin/nvidia-container-runtime|/usr/local/libexec/vxnip-nvidia-runtime)[\\x27\\x22]\', text)\n        if not matches:\n            raise RuntimeError(\'Existing NVIDIA runtime binary cannot be verified.\')\n        if not check_binaries:\n            return\n        for binary in matches:\n            protected(Path(binary))\n            if not os.access(binary, os.X_OK):\n                raise RuntimeError(\'Existing NVIDIA runtime binary is not executable.\')\n        if str(PRIVATE_WRAPPER) in matches:\n            protected(PRIVATE_CONFIG)\n\n    def repository(self):\n        sources = list(Path(\'/etc/apt/sources.list.d\').glob(\'*.list\')) + list(Path(\'/etc/apt/sources.list.d\').glob(\'*.sources\'))\n        for source in sources:\n            text = \'\\n\'.join(line for line in source.read_text().splitlines() if not line.lstrip().startswith(\'#\'))\n            if \'https://nvidia.github.io/libnvidia-container/stable/deb/\' in text:\n                if \'trusted=yes\' in text or re.search(r\'(?im)^Trusted:\\s*yes\', text):\n                    raise RuntimeError(\'Existing NVIDIA repository disables signature verification; fix that source first.\')\n                self.say(\'Using the existing signed NVIDIA Container Toolkit repository.\')\n                return\n        self.apt([\'gpg\'])\n        with urlopen(KEY_URL, timeout=30) as response:\n            if not response.url.startswith(\'https://\'):\n                raise RuntimeError(\'NVIDIA repository key redirected away from HTTPS.\')\n            key = response.read(128 * 1024)\n        if hashlib.sha256(key).hexdigest() != KEY_SHA256:\n            raise RuntimeError(\'NVIDIA repository signing key changed. Update the verified installer; no unverified key was trusted.\')\n        armored = self.root / \'nvidia-repository.asc\'\n        self.own_file(armored, key)\n        keyring = self.root / \'nvidia-repository.gpg\'\n        if not keyring.exists():\n            self.run_command([\'gpg\', \'--batch\', \'--yes\', \'--dearmor\', \'--output\', str(keyring), str(armored)])\n        self.own_file(Path(\'/usr/share/keyrings/vxnip-nvidia-container-toolkit.gpg\'), keyring.read_bytes())\n        arch = self.query([\'dpkg\', \'--print-architecture\'], check=True).stdout.strip()\n        if arch not in (\'amd64\', \'arm64\'):\n            raise RuntimeError(\'Unsupported NVIDIA Container Toolkit architecture.\')\n        line = \'deb [arch=\' + arch + \' signed-by=/usr/share/keyrings/vxnip-nvidia-container-toolkit.gpg] https://nvidia.github.io/libnvidia-container/stable/deb/\' + arch + \' /\\n\'\n        self.own_file(Path(\'/etc/apt/sources.list.d/vxnip-nvidia-container-toolkit.list\'), line.encode())\n\n    def prepare_toolkit(self):\n        with self.activity(\'Preparing NVIDIA Container Toolkit and CDI\'):\n            if not self.toolkit_ready():\n                self.repository()\n                self.apt([name + \'=\' + TOOLKIT_VERSION for name in TOOLKIT_PACKAGES], allowed=TOOLKIT_PACKAGES)\n                if not self.toolkit_ready():\n                    raise RuntimeError(\'NVIDIA Container Toolkit installation did not provide the required runtime and CDI tools.\')\n            else:\n                self.say(\'✅ NVIDIA Container Toolkit is already usable; preserving installed packages.\')\n            self.secure_directory(CDI_ROOT)\n            self.run_command([\'nvidia-ctk\', \'cdi\', \'generate\', \'--format=json\', \'--output\', str(CDI_ROOT / \'vxnip-nvidia.json\')])\n            spec = json.loads((CDI_ROOT / \'vxnip-nvidia.json\').read_text())\n            names = {device[\'name\'] for device in spec.get(\'devices\', [])}\n            if spec.get(\'kind\') != \'nvidia.com/gpu\' or \'all\' not in names:\n                raise RuntimeError(\'Generated NVIDIA CDI specification has no all-GPU device.\')\n            self.save(toolkitPhase=\'ready\', cdiDirectory=str(CDI_ROOT))\n\n    def prepare(self):\n        if self.mode == \'off\':\n            self.save(enabled=False); self.say(\'GPU auto-preparation is disabled.\'); return False\n        detected, current = self.pci(), self.driver()\n        if not detected and not current:\n            if self.mode == \'required\':\n                raise RuntimeError(\'GPU mode is required, but no NVIDIA display/compute device was detected.\')\n            self.save(enabled=False); self.say(\'No NVIDIA GPU detected; continuing as a CPU Worker.\'); return False\n        if self.prepared:\n            # Check ownership and configuration before package changes, but\n            # allow auto-installation to restore a missing Toolkit binary.\n            self.validate_prepared_runtime(check_binaries=False)\n        self.save(enabled=True)\n        self.prepare_driver()\n        before = self.state[\'driver\']\n        if detected and len(detected) != len(before[\'uuids\']):\n            raise RuntimeError(\'Not all detected NVIDIA PCI devices are usable by the driver.\')\n        self.prepare_toolkit()\n        if self.prepared:\n            self.validate_prepared_runtime()\n        if self.driver() != before:\n            raise RuntimeError(\'GPU driver or device identity changed during Toolkit preparation; inspect the private log.\')\n        self.say(\'✅ GPU dependencies are ready; driver and Toolkit verified.\')\n        return True\n'
_VXNIP_PREPARED_SOURCE = '#!/usr/bin/python3\n"""Validate preparation; optionally start only its verified isolated runtime."""\nimport argparse\nimport hashlib\nimport json\nimport os\nfrom pathlib import Path\nimport re\nimport subprocess\nimport tempfile\nimport time\n\nSOCKET = Path(\'/run/vxnip-nvke-containerd/containerd.sock\')\n# Exact helper shipped by provider 5a6ac9f. Only idle reinstall may replace it.\nPREDECESSOR_HELPERS = {\'e27be0a8fc190547e7e9aa3075b2bb65541ce47fbd01fe0b923bd9d5493b2125\'}\n\n\ndef protected(path):\n    for parent in [path, *path.parents]:\n        st = parent.lstat()\n        if parent.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:\n            raise ValueError(\'Prepared runtime path is not protected: \' + str(parent))\n\n\ndef digest(path):\n    value = hashlib.sha256()\n    with path.open(\'rb\') as source:\n        for chunk in iter(lambda: source.read(1024**2), b\'\'):\n            value.update(chunk)\n    return value.hexdigest()\n\n\ndef validate(artifacts, allow_active=False, start_runtime=False, host_root=Path(\'/\'), source_root=None):\n    def installed(path):\n        return host_root / path.lstrip(\'/\')\n    if allow_active and start_runtime:\n        raise ValueError(\'--allow-active inspection cannot start a runtime\')\n    if not allow_active:\n        for path in [\'/etc/kubernetes/kubelet.conf\', \'/etc/kubernetes/bootstrap-kubelet.conf\', \'/var/lib/vxnip-kubeadm/current.json\']:\n            if installed(path).exists():\n                raise ValueError(\'Release the active allocation before reusing preparation\')\n    subprocess.run([\'sha256sum\', \'--quiet\', \'-c\', \'SHA256SUMS\'], cwd=artifacts, check=True)\n    root = source_root or Path(__file__).resolve().parents[1]\n    protected(root)\n    pairs = [(root / \'scripts/vxnip-kubeadm\', installed(\'/usr/local/sbin/vxnip-kubeadm\')),\n             (artifacts / \'nvke-agent\', installed(\'/usr/local/bin/nvke-agent\')),\n             (artifacts / \'spire-agent\', installed(\'/usr/local/bin/spire-agent\')),\n             (artifacts / \'vxnip-portmap\', installed(\'/opt/cni/bin/vxnip-portmap\')),\n             (root / \'scripts/ovn-portmap.py\', installed(\'/usr/local/libexec/vxnip-ovn-portmap\')),\n             (root / \'config/vxnip-ovn-portmap.service\', installed(\'/etc/systemd/system/vxnip-ovn-portmap.service\'))]\n    helper_upgrade = None\n    for expected, current in pairs:\n        protected(current)\n        if digest(expected) != digest(current):\n            if current == installed(\'/usr/local/sbin/vxnip-kubeadm\') and start_runtime and not allow_active and digest(current) in PREDECESSOR_HELPERS:\n                helper_upgrade = (expected,current)\n            else:\n                raise ValueError(\'Prepared node binary differs from verified input: \' + str(current))\n    watcher = installed(\'/etc/systemd/system/vxnip-ovn-portmap.service\')\n    watcher_dropins = watcher.with_name(watcher.name + \'.d\')\n    if start_runtime and (watcher_dropins.is_symlink() or (watcher_dropins.exists() and any(watcher_dropins.iterdir()))):\n        raise ValueError(\'Prepared portmap watcher has custom drop-ins; it was not enabled\')\n    unit = installed(\'/etc/systemd/system/vxnip-nvke-containerd.service\')\n    protected(unit)\n    pattern = r\'^ExecStart=(/usr/bin/containerd|/opt/vxnip/runtime/bin/containerd) --config /etc/vxnip-nvke/containerd.toml --address /run/vxnip-nvke-containerd/containerd.sock --root (/[A-Za-z0-9_./-]+) --state /run/vxnip-nvke-containerd/state$\'\n    matches = re.findall(pattern, unit.read_text(), re.MULTILINE)\n    if len(matches) != 1:\n        raise ValueError(\'Unrecognized prepared containerd service; original configuration was retained\')\n    binary, runtime_root = matches[0]\n    protected(installed(binary)); protected(installed(runtime_root))\n    version = subprocess.check_output([str(installed(binary)), \'--version\'], text=True)\n    if not re.search(r\'\\bv?2\\.2\\.1\\b\', version):\n        raise ValueError(\'Prepared runtime must use the supported containerd 2.2.1\')\n    config = installed(\'/etc/vxnip-nvke/containerd.toml\')\n    protected(config)\n    for name in re.findall(r\'(?m)^imports = \\["(/[A-Za-z0-9_./-]+)"\\]$\', config.read_text()):\n        protected(installed(name))\n    # Compare packaged Kubernetes binaries without installing Debian packages.\n    arch = subprocess.check_output([\'dpkg\', \'--print-architecture\'], text=True).strip()\n    package = artifacts / (\'nvke-kubeadm-distro-1.36.3_1_\' + arch + \'.deb\')\n    with tempfile.TemporaryDirectory(dir=artifacts.parent, prefix=\'.verify-prepared-\') as tmp:\n        subprocess.run([\'dpkg-deb\', \'--extract\', str(package), tmp], check=True)\n        for name in [\'kubeadm\', \'kubelet\', \'crictl\']:\n            current = installed(\'/usr/bin/\' + name); protected(current)\n            if digest(Path(tmp) / \'usr/bin\' / name) != digest(current):\n                raise ValueError(\'Prepared Kubernetes binary differs: \' + name)\n    # Every binary/configuration check above must finish before starting a\n    # stopped runtime. Inspection callers retain the original read-only mode.\n    if start_runtime:\n        directives = [line.strip() for line in unit.read_text().splitlines() if line.strip().startswith(\'Exec\')]\n        dropins = unit.with_name(unit.name + \'.d\')\n        if directives != [\'ExecStart=\' + matches[0][0] + \' --config /etc/vxnip-nvke/containerd.toml --address \' +\n                          \'/run/vxnip-nvke-containerd/containerd.sock --root \' + runtime_root + \' --state /run/vxnip-nvke-containerd/state\'] or \\\n                dropins.is_symlink() or (dropins.exists() and any(dropins.iterdir())):\n            raise ValueError(\'Prepared runtime has custom service commands; it was not started\')\n        if helper_upgrade:\n            expected,current = helper_upgrade\n            backup = current.with_name(current.name+\'.before-address-recovery\')\n            if backup.exists() and (backup.is_symlink() or digest(backup) != digest(current)):\n                raise ValueError(\'Previous helper backup differs; original helper is preserved\')\n            if not backup.exists():\n                with backup.open(\'xb\') as output:\n                    os.fchmod(output.fileno(),0o600); output.write(current.read_bytes()); output.flush(); os.fsync(output.fileno())\n            fd,temporary = tempfile.mkstemp(prefix=\'.vxnip-kubeadm-\',dir=current.parent)\n            try:\n                with os.fdopen(fd,\'wb\') as output:\n                    os.fchmod(output.fileno(),0o755); output.write(expected.read_bytes()); output.flush(); os.fsync(output.fileno())\n                Path(temporary).replace(current)\n            finally:\n                Path(temporary).unlink(missing_ok=True)\n        subprocess.run([\'systemctl\', \'start\', unit.name], check=True)\n    subprocess.run([\'systemctl\', \'is-active\', \'--quiet\', unit.name], check=True)\n    runtime_socket = installed(str(SOCKET))\n    shared = installed(\'/run/containerd/containerd.sock\')\n    deadline = time.monotonic() + (60 if start_runtime else 0)\n    while True:\n        if shared.exists() and runtime_socket.exists() and \\\n                (shared.stat().st_dev, shared.stat().st_ino) == (runtime_socket.stat().st_dev, runtime_socket.stat().st_ino):\n            raise ValueError(\'Prepared CRI is not isolated from the shared runtime\')\n        if runtime_socket.is_socket():\n            try:\n                info = json.loads(subprocess.check_output([\'crictl\', \'--config=/dev/null\', \'--runtime-endpoint\',\n                    \'unix://\' + str(SOCKET), \'--timeout\', \'2s\', \'info\'], timeout=5, stderr=subprocess.PIPE))\n                if any(c[\'type\'] == \'RuntimeReady\' and c[\'status\'] is True for c in info[\'status\'][\'conditions\']):\n                    break\n            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):\n                pass\n        if time.monotonic() >= deadline:\n            raise ValueError(\'Prepared isolated CRI is not Ready; runtime state is preserved\')\n        time.sleep(1)\n    if start_runtime:\n        subprocess.run([\'systemctl\', \'enable\', \'--now\', watcher.name], check=True)\n    print(\'Prepared binaries and isolated CRI verified; existing storage and GPU runtime configuration retained.\', flush=True)\n\n\nif __name__ == \'__main__\':\n    parser = argparse.ArgumentParser(description=__doc__)\n    parser.add_argument(\'artifacts\', type=Path)\n    parser.add_argument(\'--allow-active\', action=\'store_true\', help=\'Read-only compatibility check before normal departure\')\n    parser.add_argument(\'--start-runtime\', action=\'store_true\', help=\'After validation, start the isolated runtime for reinstall\')\n    parser.add_argument(\'--source-root\', type=Path, help=\'Original verified installer bundle whose binaries must match\')\n    args = parser.parse_args()\n    if os.geteuid() != 0:\n        parser.error(\'Use the locally authorized administrator account\')\n    validate(args.artifacts, args.allow_active, args.start_runtime, source_root=args.source_root)\n'
_VXNIP_INSTALLER_SOURCE = '#!/usr/bin/python3\n"""Install an outbound VXNIP node using only a manager address and invite."""\nimport argparse\nimport datetime\nimport errno\nimport fcntl\nimport getpass\nimport hashlib\nimport hmac\nfrom http.client import IncompleteRead\nimport ipaddress\nimport json\nimport os\nfrom pathlib import Path, PurePosixPath\nimport platform\nimport re\nimport secrets\nimport shutil\nimport socket\nimport ssl\nimport subprocess\nimport sys\nimport tarfile\nimport threading\nimport time\nimport types\nfrom urllib.error import HTTPError, URLError\nfrom urllib.parse import urlsplit\nfrom urllib.request import Request, urlopen\n\nSTATE = Path("/var/lib/vxnip-installer")\nDEFAULT_STATE = STATE\nSTATE_CANDIDATES = [DEFAULT_STATE, Path(\'/home/.vxnip-installer\')]\nCONFIG = Path("/etc/vxnip-agent/config.json")\nRUNTIME = Path("/opt/vxnip/runtime")\nAGENT_STATE = Path(\'/var/lib/vxnip-agent\')\nRETIRED_STATE = Path(\'/var/lib/vxnip-retired\')\nSYSTEM_UNITS = Path(\'/etc/systemd/system\')\nPACKAGES = ["ca-certificates", "curl", "iproute2", "iptables", "kmod", "openvswitch-switch",\n            "conntrack", "socat", "ethtool", "nftables", "procps", "util-linux", "openssl", "tar", "gzip"]\n# Exact published helper from Provider 3add6cdd; no arbitrary local programs.\nIDLE_HELPER_VERSIONS = {\'e27be0a8fc190547e7e9aa3075b2bb65541ce47fbd01fe0b923bd9d5493b2125\'}\nADDRESS_HELPER_SHA256 = \'ef5d4d2fe749db1c48d35502a619acc4182ed361f1eb8db6a1ccc76704ada616\'\n\n\nclass InstallError(Exception):\n    pass\n\n\nclass InvitationError(InstallError):\n    pass\n\n\nclass RebootPending(InstallError):\n    waiting_for_reboot = True\n\n\ndef gpu_source():\n    return globals().get(\'_VXNIP_GPU_SOURCE\') or Path(__file__).with_name(\'node-gpu.py\').read_text()\n\n\ndef prepared_source():\n    return globals().get(\'_VXNIP_PREPARED_SOURCE\') or Path(__file__).with_name(\'verify-prepared-node.py\').read_text()\n\n\ndef gpu_module():\n    value = types.ModuleType(\'vxnip_node_gpu\')\n    exec(compile(gpu_source(), \'vxnip-node-gpu\', \'exec\'), value.__dict__)\n    return value\n\n\ndef say(message):\n    print(message, flush=True)\n\n\nclass Activity:\n    """Keep quiet operations visibly alive without exposing command output."""\n    local = threading.local()\n\n    def __init__(self, label, interval=10):\n        self.label, self.interval = label, interval\n        self.detail = \'\'\n\n    def __enter__(self):\n        self.parent = getattr(self.local, \'current\', None)\n        self.local.current = self\n        if self.parent:\n            self.owner = self.parent.owner\n            self.previous = (self.owner.label, self.owner.detail)\n            self.owner.label, self.owner.detail = self.label, \'\'\n            say(\'⏳ \' + self.label)\n            return self\n        self.owner = self\n        self.initial = self.label\n        self.started = time.monotonic()\n        self.stopped = threading.Event()\n        say(\'⏳ \' + self.label)\n        self.thread = threading.Thread(target=self.pulse, daemon=True)\n        self.thread.start()\n        return self\n\n    def pulse(self):\n        while not self.stopped.wait(self.interval):\n            elapsed = int(time.monotonic() - self.started)\n            detail = (\' · \' + self.detail) if self.detail else \'\'\n            say(\'⏳ \' + self.label + detail + \' · \' + str(elapsed) + \'s elapsed\')\n\n    @classmethod\n    def update(cls, detail):\n        current = getattr(cls.local, \'current\', None)\n        if current:\n            current.owner.detail = detail\n\n    def __exit__(self, kind, value, traceback):\n        self.local.current = self.parent\n        if self.parent:\n            self.owner.label, self.owner.detail = self.previous\n            return False\n        self.stopped.set(); self.thread.join()\n        elapsed = int(time.monotonic() - self.started)\n        marker = \'✅ \' if kind is None else \'⚠️ \' if getattr(value, \'waiting_for_reboot\', False) else \'❌ \'\n        say(marker + self.initial + \' · \' + str(elapsed) + \'s\')\n        return False\n\n\ndef atomic(path, content, mode=0o600):\n    temporary = path.with_suffix(path.suffix + ".next")\n    with temporary.open("wb") as output:\n        os.fchmod(output.fileno(), mode)\n        output.write(content)\n        output.flush()\n        os.fsync(output.fileno())\n    temporary.replace(path)\n\n\ndef save(path, value):\n    atomic(path, json.dumps(value, sort_keys=True).encode())\n\n\ndef sync_directory(path):\n    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)\n    try:\n        os.fsync(descriptor)\n    finally:\n        os.close(descriptor)\n\n\ndef archive_private(source, destination):\n    """Retain private state durably before removing it across filesystems."""\n    if source.is_symlink() or not (source.is_file() or source.is_dir()):\n        raise InstallError(\'Unexpected private backup input; original state is preserved: \' + str(source))\n    if destination.exists() or destination.is_symlink():\n        raise InstallError(\'Private backup destination already exists; original state is preserved: \' + str(destination))\n    try:\n        source.rename(destination)\n    except OSError as error:\n        if error.errno != errno.EXDEV:\n            raise\n        temporary = destination.with_name(destination.name + \'.copying\')\n\n        def copy(path, target):\n            if path.is_symlink():\n                raise InstallError(\'Private backup contains a symlink; original state is preserved.\')\n            if path.is_dir():\n                secure_directory(target)\n                for child in path.iterdir():\n                    copy(child, target / child.name)\n                sync_directory(target)\n            elif path.is_file():\n                atomic(target, path.read_bytes())\n            else:\n                raise InstallError(\'Private backup contains an unsupported file; original state is preserved.\')\n\n        if temporary.exists() or temporary.is_symlink() or destination.exists() or destination.is_symlink():\n            raise InstallError(\'Private backup destination already exists; original state is preserved.\')\n        copy(source, temporary)\n        os.replace(temporary, destination)\n        sync_directory(destination.parent)\n        if source.is_dir():\n            shutil.rmtree(source)\n        else:\n            source.unlink()\n    sync_directory(destination.parent)\n    sync_directory(source.parent)\n\n\ndef secure_directory(path):\n    for parent in reversed([path, *path.parents]):\n        if parent.exists():\n            st = parent.lstat()\n            if parent.is_symlink() or not parent.is_dir() or st.st_uid != 0 or st.st_mode & 0o022:\n                raise InstallError("Unsafe installation directory permissions: " + str(parent))\n        else:\n            parent.mkdir(mode=0o700)\n\n\ndef architecture(machine=None):\n    machine = machine or platform.machine()\n    try:\n        return {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[machine]\n    except KeyError:\n        raise InstallError("Only AMD64 and ARM64 are supported.") from None\n\n\ndef endpoint(value):\n    value = value.strip()\n    shorthand = "://" not in value\n    if shorthand:\n        value = "https://" + value\n    parsed = urlsplit(value)\n    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:\n        raise InstallError("Enter an HTTPS manager address, for example https://manager.example:19443")\n    try:\n        port = parsed.port or (19443 if shorthand else 443)\n    except ValueError:\n        raise InstallError("Invalid manager port.") from None\n    if not 1 <= port <= 65535:\n        raise InstallError("Invalid manager port.")\n    host = parsed.hostname.lower()\n    if ":" in host:\n        host = "[" + host + "]"\n    canonical = "https://" + host + (":" + str(port) if port != 443 else "")\n    return canonical, parsed.hostname, port\n\n\ndef invitation(value):\n    parts = value.strip().lower().split(".")\n    if len(parts) != 3 or parts[0] != "vxnip1" or any(not re.fullmatch(r"[a-f0-9]{64}", p) for p in parts[1:]):\n        raise InstallError("Invalid invitation format. Use the complete code issued by the manager.")\n    return parts[1], parts[2]\n\n\ndef trust_manager(host, port, pin):\n    # This unauthenticated connection obtains only a certificate, never code or\n    # credentials. The invitation authenticates its exact DER SHA-256 digest.\n    pem = ssl.get_server_certificate((host, port), timeout=20)\n    observed = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()\n    if not hmac.compare_digest(observed, pin):\n        raise InstallError("Manager certificate does not match the invitation. No credential was sent and no software installed; check the address.")\n    context = ssl.create_default_context(cadata=pem)\n    return context, pem\n\n\ndef machine_identity():\n    value = Path("/etc/machine-id").read_text().strip()\n    if not re.fullmatch(r"[a-fA-F0-9]{32}", value) or int(value, 16) == 0:\n        raise InstallError("Invalid local machine-id. Complete OS initialization first.")\n    return hashlib.sha256(("vxnip:" + value).encode()).hexdigest()\n\n\ndef local_ip(host, port):\n    address = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]\n    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:\n        sock.connect(address)\n        result = sock.getsockname()[0]\n    ip = ipaddress.IPv4Address(result)\n    if not (ip.is_global or ip.is_private or ip in ipaddress.IPv4Network(\'100.64.0.0/10\')) or \\\n            ip.is_loopback or ip.is_link_local:\n        raise InstallError("Cannot automatically select a routable local IPv4 address.")\n    return result\n\n\ndef early_inventory(identity, node_ip):\n    return {"machine_id_hash": identity, "hostname": socket.gethostname(), "os": "Ubuntu",\n            "architecture": platform.machine(), "logical_cpus": os.cpu_count() or 1,\n            "interfaces": [{"addresses": [node_ip + "/32"]}]}\n\n\ndef ubuntu_version(root=Path(\'/\')):\n    release = dict(line.split("=", 1) for line in (root / "etc/os-release").read_text().splitlines() if "=" in line)\n    match = re.fullmatch(r\'(\\d+)\\.(\\d+)\', release.get(\'VERSION_ID\', \'\').strip(\'"\'))\n    if release.get(\'ID\', \'\').strip(\'"\') != \'ubuntu\' or not match:\n        raise InstallError(\'An Ubuntu installation with a valid VERSION_ID is required.\')\n    return tuple(map(int, match.groups()))\n\n\ndef preflight(root=Path("/"), check_space=True):\n    version = ubuntu_version(root)\n    if version != (22, 4) and version < (24, 4):\n        raise InstallError(\'Ubuntu 22.04 or Ubuntu 24.04 and newer is required.\')\n    for path in ["etc/kubernetes/kubelet.conf", "etc/kubernetes/bootstrap-kubelet.conf",\n                 "var/lib/vxnip-kubeadm/current.json", "var/lib/homelab-kubeadm/current.json", "var/lib/etcd/member"]:\n        if (root / path).exists() or (root / path).is_symlink():\n            raise InstallError("This machine is allocated. Release its current cluster allocation first; existing state is preserved.")\n    cni = root / "etc/cni/net.d"\n    if cni.exists() and any(p.name != ".kubernetes-cni-keep" for p in cni.iterdir()):\n        raise InstallError("Existing CNI configuration found. Check the current cluster ownership first.")\n    # The enrollment helper rejects these too. Detect old identities before\n    # reporting an installed Agent, while preserving all existing state.\n    old = ["etc/default/nke-agent", "etc/default/nvke-agent", "etc/nke/controller-ca.crt",\n           "etc/nvke/controller-ca.crt", "etc/spire-agent/agent.conf", "etc/spire-agent/initial-trust-bundle.pem",\n           "tmp/kubeadm-init-config.yaml", "tmp/kubeadm-join-config.yaml", "tmp/kubeadm-reset-config.yaml"]\n    for name in old:\n        p = root / name\n        if p.exists() or p.is_symlink():\n            raise InstallError(\'Previous NVKE/SPIRE state remains at \' + str(p) + \'. Retire the old installation before enrollment; existing state is preserved.\')\n    spire = root / \'var/lib/spire-agent\'\n    if spire.is_symlink() or (spire.exists() and any(p.is_symlink() or not p.is_dir() for p in spire.rglob(\'*\'))):\n        raise InstallError(\'Previous SPIRE identity remains in \' + str(spire) + \'. Retire the old installation before enrollment; existing state is preserved.\')\n    if root == Path("/"):\n        if subprocess.run(["systemd-detect-virt", "--container", "--quiet"], check=False).returncode == 0:\n            raise InstallError("Install on a physical host or VM. System containers are not supported.")\n        if check_space and shutil.disk_usage(STATE if STATE.exists() else STATE.parent).free < 10 * 1024**3:\n            raise InstallError("Node installation requires at least 10 GiB of free disk space.")\n\n\ndef validate_apt_plan(plan):\n    if re.search(r"(?m)^Remv ", plan):\n        raise InstallError("Dependency installation would remove existing packages. Resolve the package conflict first.")\n    # Ubuntu publishes matching libevent subpackages together. Installing OVS\n    # can require its small shared library to match the newly installed half.\n    # Do not turn this into an upgrade of host runtimes, drivers or services.\n    compatible = re.compile(r"^libevent-(?:core|extra|pthreads|openssl)-2\\.1-7(?:t64)?$")\n    upgrades = re.findall(r"(?m)^Inst (\\S+) \\[", plan)\n    if any(not compatible.fullmatch(name.split(":")[0]) for name in upgrades):\n        raise InstallError("Dependency installation would upgrade existing system components. Resolve the package conflict first.")\n\n\ndef sha256(path):\n    digest = hashlib.sha256()\n    with path.open("rb") as source:\n        for block in iter(lambda: source.read(1024 * 1024), b""):\n            digest.update(block)\n    return digest.hexdigest()\n\n\ndef download(url, target, expected, size=None, context=None, label="Component"):\n    with Activity(\'Downloading \' + label):\n        return _download(url, target, expected, size, context, label)\n\n\ndef _download(url, target, expected, size, context, label):\n    if urlsplit(url).scheme != "https":\n        raise InstallError("Download URLs must use HTTPS.")\n    if target.exists() and sha256(target) == expected:\n        say(label + ": verified cache reused.")\n        return target\n    partial = target.with_suffix(target.suffix + ".partial")\n    for attempt in range(4):\n        offset = partial.stat().st_size if partial.exists() else 0\n        if offset and size is not None and offset == size and sha256(partial) == expected:\n            partial.replace(target)\n            return target\n        if size is not None and offset >= size:\n            partial.unlink()\n            offset = 0\n        request = Request(url, headers={"User-Agent": "VXNIP-node-installer/1"})\n        if offset:\n            say(label + ": resuming at " + str(offset // 1024**2) + " MiB.")\n            request.add_header("Range", "bytes=" + str(offset) + "-")\n        try:\n            with urlopen(request, context=context, timeout=60) as response:\n                if urlsplit(response.url).scheme != "https":\n                    raise InstallError("Download redirected to a non-HTTPS URL.")\n                append = response.status == 206 and offset > 0\n                if append and not response.headers.get("Content-Range", "").startswith("bytes " + str(offset) + "-"):\n                    raise InstallError("Download resume range does not match.")\n                received = offset if append else 0\n                last_update = time.monotonic()\n                with partial.open("ab" if append else "wb") as output:\n                    while True:\n                        block = response.read(1024 * 1024)\n                        if not block:\n                            break\n                        received += len(block)\n                        if received > (size if size is not None else 256 * 1024**2):\n                            raise InstallError("Download exceeds the expected size.")\n                        output.write(block)\n                        if time.monotonic() - last_update >= 5:\n                            total = size or int(response.headers.get("Content-Length", "0")) + (offset if append else 0)\n                            percent = str(min(100, received * 100 // total)) + "% · " if total else ""\n                            Activity.update(percent + str(received // 1024**2) + " MiB received")\n                            last_update = time.monotonic()\n                    output.flush()\n                    os.fsync(output.fileno())\n            if (size is None or partial.stat().st_size == size) and sha256(partial) == expected:\n                partial.replace(target)\n                say(label + ": download complete and checksum verified.")\n                return target\n            # Keep short transfers for resuming, discard a complete bad file.\n            if size is None or partial.stat().st_size >= size:\n                partial.unlink()\n                raise InstallError("Download checksum failed. Nothing was executed; rerun the same installer.")\n        except HTTPError as error:\n            if error.code in {401, 403, 404, 410}:\n                raise InstallError(label + " is unavailable (HTTP " + str(error.code) + "). Progress is saved; ask the administrator to check the installer assets.") from None\n            if attempt == 3:\n                raise InstallError(label + " download failed. Progress is saved; rerun the same command later.") from None\n            say(label + " download failed; retrying (" + str(attempt + 1) + "/3)...")\n        except ssl.SSLCertVerificationError:\n            raise InstallError(label + " TLS verification failed. Check the system clock and network proxy; downloaded content was not executed.") from None\n        except (OSError, URLError, IncompleteRead) as error:\n            if isinstance(getattr(error, "reason", None), ssl.SSLCertVerificationError):\n                raise InstallError(label + " TLS verification failed. Check the system clock and network proxy; downloaded content was not executed.") from None\n            if attempt == 3:\n                raise InstallError("Download interrupted. Progress is saved; rerun after connectivity returns.") from None\n            say(label + " download interrupted; resuming (" + str(attempt + 1) + "/3)...")\n        time.sleep(min(attempt + 1, 3))\n    raise InstallError("Download incomplete. Progress is saved; rerun the same installer.")\n\n\ndef extract(archive, destination, limit):\n    with tarfile.open(archive, "r:gz") as source:\n        members = source.getmembers()\n        names = set()\n        total = 0\n        for member in members:\n            path = PurePosixPath(member.name)\n            if path.is_absolute() or ".." in path.parts or not path.parts or member.name in names or not (member.isfile() or member.isdir()):\n                raise InstallError("Installer archive contains unsafe paths or links.")\n            names.add(member.name)\n            total += member.size\n            if total > limit:\n                raise InstallError("Installer archive exceeds the expected extracted size.")\n        secure_directory(destination)\n        for member in members:\n            path = destination / member.name\n            secure_directory(path if member.isdir() else path.parent)\n            if member.isfile():\n                with source.extractfile(member) as stream:\n                    atomic(path, stream.read(), member.mode & 0o755)\n\n\nclass Installer:\n    def __init__(self, server, code, node_ip=None, reuse_prepared=False, gpu_mode=None):\n        self.server, host, port = endpoint(server)\n        secret, pin = invitation(code)\n        self.tls, self.ca = trust_manager(host, port, pin)\n        self.identity, self.arch = machine_identity(), architecture()\n        self.node_ip = node_ip or local_ip(host, port)\n        self.journal = STATE / "journal.json"\n        self.state = json.loads(self.journal.read_text()) if self.journal.exists() else {\n            "endpoint": self.server, "machineID": self.identity, "pin": pin,\n            "invitation": secret, "credential": secrets.token_hex(32), "steps": {}}\n        if any(self.state.get(k) != v for k, v in {"endpoint": self.server, "machineID": self.identity, "pin": pin}.items()):\n            raise InstallError("Another installation record exists. Preserve it and check the manager and invitation.")\n        self.state["invitation"] = secret  # A replacement invite keeps downloads and the local credential.\n        if reuse_prepared and self.state.get(\'steps\', {}).get(\'node\') == \'started\' and not self.state.get(\'reusePrepared\'):\n            raise InstallError(\'Previous runtime preparation has unconfirmed changes. Preserve the journal; reuse mode was not enabled.\')\n        # A clean journal can discover an existing prepared runtime. A journal\n        # that already recorded fresh preparation retains its original mode.\n        discovered = not self.state.get(\'steps\') and Path(\'/etc/systemd/system/vxnip-nvke-containerd.service\').is_file()\n        self.reuse_prepared = bool(reuse_prepared or self.state.get(\'reusePrepared\', discovered))\n        self.state[\'reusePrepared\'] = self.reuse_prepared\n        self.gpu_mode = gpu_mode or self.state.get(\'gpuMode\', \'auto\')\n        if self.state.get(\'gpuMode\', self.gpu_mode) != self.gpu_mode and any(name in self.state[\'steps\'] for name in (\'host\', \'node\')):\n            raise InstallError(\'GPU mode cannot change after host preparation; preserve the original journal.\')\n        self.state[\'gpuMode\'] = self.gpu_mode\n        self.gpu_enabled = False\n        save(self.journal, self.state)\n        self.tree, self.cache = STATE / "bundle", STATE / "downloads"\n        secure_directory(self.cache)\n\n    def run_command(self, args, env=None):\n        with (STATE / "install.log").open("ab") as log:\n            result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env, check=False)\n        if result.returncode:\n            raise InstallError("Step failed. Private diagnostic log: " + str(STATE / \'install.log\'))\n\n    def step(self, name, label, action, replay_safe=False):\n        phase = self.state["steps"].get(name)\n        if phase == "complete":\n            say("✅ Already complete: " + label)\n            return\n        if phase == "started" and not replay_safe:\n            raise InstallError("Previous step " + label + " was interrupted. State is preserved; inspect the private log before repeating system changes.")\n        self.state["steps"][name] = "started"\n        save(self.journal, self.state)\n        with Activity(label):\n            action()\n            self.state["steps"][name] = "complete"\n            save(self.journal, self.state)\n\n    def bootstrap(self):\n        body = {"hardware": early_inventory(self.identity, self.node_ip), "nodeIP": self.node_ip,\n                "credential": self.state["credential"]}\n        request = Request(self.server + "/v1/agent/bootstrap", data=json.dumps(body).encode(),\n                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.state["invitation"]})\n        try:\n            with urlopen(request, context=self.tls, timeout=30) as response:\n                metadata = json.loads(response.read(64 * 1024))\n        except HTTPError as error:\n            if error.code == 403:\n                try:\n                    reason = json.loads(error.read(4096)).get("reason")\n                except (ValueError, AttributeError):\n                    reason = None\n                messages = {"InvitationExpired": "Invitation expired. Enter a newly issued invitation.",\n                            "InvitationUsed": "Invitation is bound to another machine. Request a new invitation.",\n                            "ExistingHost": "This machine is already registered. Ask the administrator to check its identity; local state is preserved.",\n                            "InvalidInvitation": "Invalid invitation. Copy the complete invitation code again."}\n                failure = InstallError if reason == "ExistingHost" else InvitationError\n                raise failure(messages.get(reason, "Invitation expired or already used. Enter a new invitation.")) from None\n            if error.code >= 500:\n                raise InstallError("Manager is temporarily unavailable. Inputs are saved; rerun the same command later.") from None\n            raise InstallError("Manager does not support one-command installation yet. Update the Agent controller.") from None\n        if metadata.get("schema") != 1 or metadata.get("bundlePath") != "/v1/agent/installer-bundle":\n            raise InstallError("Incompatible manager installation protocol.")\n        bundle_hash = self.state.get("bundleSHA256")\n        if bundle_hash and bundle_hash != metadata["bundleSHA256"]:\n            if any(name in self.state["steps"] for name in ["host", "node", "agent"]):\n                original = self.cache / "installer.tar.gz"\n                if original.is_file() and sha256(original) == bundle_hash:\n                    say("Manager assets changed. Continuing with the original verified assets for this installation.")\n                    extract(original, self.tree, 4 * 1024**2)\n                    return\n                raise InstallError("Manager assets changed during installation. Preserve state and contact the administrator.")\n            self.state["steps"].pop("downloads", None)\n        file = download(self.server + metadata["bundlePath"], self.cache / "installer.tar.gz",\n                        metadata["bundleSHA256"], metadata["bundleSize"], self.tls, "Installer configuration")\n        self.state["bundleSHA256"] = metadata["bundleSHA256"]\n        save(self.journal, self.state)\n        extract(file, self.tree, 4 * 1024**2)\n\n    def dependencies(self):\n        missing = [p for p in PACKAGES if subprocess.run(["dpkg-query", "-W", "-f=${db:Status-Status}", p],\n                   capture_output=True).stdout.decode().strip() != "installed"]\n        if not missing:\n            return\n        self.run_command(["apt-get", "update", "-qq"])\n        plan = subprocess.check_output(["apt-get", "-s", "--no-remove", "install", *missing], text=True)\n        validate_apt_plan(plan)\n        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")\n        self.run_command(["apt-get", "-y", "--no-remove", "install", *missing], env)\n\n    def runtimes(self):\n        node = json.loads((self.tree / "config/node-artifacts.json").read_text())["assets"]["node-" + self.arch]\n        native = json.loads((self.tree / "config/node-install-runtime.json").read_text())\n        archive = download(node["url"], self.cache / ("node-" + self.arch + ".tar.gz"), node["sha256"], node["size"], label="Node runtime")\n        extract(archive, STATE / "node", node["unpacked_size"] + 1024**2)\n        if self.reuse_prepared:\n            return\n        secure_directory(RUNTIME)\n        containerd = native["containerd"][self.arch]\n        archive = download(containerd["url"], self.cache / ("containerd-" + self.arch + ".tar.gz"), containerd["sha256"], label="Container runtime")\n        extract(archive, RUNTIME, 512 * 1024**2)\n        spec = native["runc"][self.arch]\n        runc = download(spec["url"], self.cache / ("runc-" + self.arch), spec["sha256"], label="Container execution runtime")\n        atomic(RUNTIME / "bin/runc", runc.read_bytes(), 0o755)\n\n    def host_preparation(self):\n        profile = self.tree / \'config/site-network.json\'\n        if profile.exists():\n            manager = socket.gethostbyname(urlsplit(self.server).hostname)\n            self.run_command([\'python3\', str(self.tree / \'scripts/node-network.py\'), \'prepare\',\n                              \'--profile\', str(profile), \'--manager-ip\', manager, \'--node-ip\', self.node_ip])\n        if self.reuse_prepared:\n            return\n        swaps = []\n        for line in Path("/proc/swaps").read_text().splitlines()[1:]:\n            fields = line.split()\n            swaps.append({"path": fields[0], "type": fields[1], "used": int(fields[3])})\n        if swaps:\n            if any(d["type"] != "file" or d["used"] != 0 or Path(d["path"]).is_symlink() for d in swaps):\n                raise InstallError("Active or unsupported swap detected. Resolve it locally before continuing.")\n            fstab = Path("/etc/fstab")\n            original = fstab.read_text()\n            paths = {d["path"] for d in swaps}\n            found, lines = set(), []\n            for line in original.splitlines(keepends=True):\n                parts = line.split()\n                if parts and not line.lstrip().startswith("#") and len(parts) > 2 and parts[2] == "swap":\n                    if parts[0] not in paths or parts[0] in found:\n                        raise InstallError("Swap does not match fstab. Check the local configuration first.")\n                    found.add(parts[0]); line = "# VXNIP: original retained in installer state\\n# " + line\n                lines.append(line)\n            if found != paths:\n                raise InstallError("Swap does not match fstab. Check the local configuration first.")\n            atomic(STATE / "fstab.before", original.encode())\n            for item in swaps:\n                self.run_command(["swapoff", item["path"]])\n            atomic(fstab, "".join(lines).encode(), 0o644)\n        self.run_command(["modprobe", "openvswitch"])\n        self.run_command(["modprobe", "br_netfilter"])\n        atomic(Path("/etc/sysctl.d/90-vxnip-agent.conf"), b"net.ipv4.ip_forward=1\\nnet.bridge.bridge-nf-call-iptables=1\\n", 0o644)\n        self.run_command(["sysctl", "-p", "/etc/sysctl.d/90-vxnip-agent.conf"])\n\n    def node_command(self, mode):\n        env = dict(os.environ, VXNIP_PREPARE_AGENT="1", VXNIP_STANDALONE_AGENT="1",\n                   VXNIP_CONTAINERD_BINARY=str(RUNTIME / "bin/containerd"),\n                   PATH=str(RUNTIME / "bin") + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")\n        if \'runtimeStorage\' not in self.state:\n            storage = None\n            if not self.reuse_prepared and self.state[\'steps\'].get(\'node\') not in (\'started\',\'complete\') and \\\n                    shutil.disk_usage(\'/var/lib\').free < 10*1024**3:\n                if shutil.disk_usage(STATE.parent).free < 10*1024**3:\n                    raise InstallError(\'The isolated runtime needs 10 GiB free on the installation filesystem.\')\n                storage = str(STATE.parent / \'.vxnip-node-runtime\')\n            self.state[\'runtimeStorage\'] = storage\n            save(self.journal,self.state)\n        storage = self.state[\'runtimeStorage\']\n        if storage is not None and storage != str(STATE.parent / \'.vxnip-node-runtime\'):\n            raise InstallError(\'Runtime storage differs from the original installation filesystem; state is preserved.\')\n        args = ["bash", str(self.tree / "scripts/prepare-agent-node.sh"), "baremetal",mode,str(STATE/\'node/artifacts\')]\n        if storage is not None:\n            args.append(storage)\n        return args, env\n\n    def prepare_node(self):\n        args, env = self.node_command(\'--apply\')\n        self.run_command(args, env)\n\n    def reconcile_idle_helper(self, root=Path(\'/\')):\n        """Archive a known unallocated helper before installing the current one."""\n        if self.reuse_prepared or self.state[\'steps\'].get(\'node\')==\'complete\':return\n        target=root/\'usr/local/sbin/vxnip-kubeadm\';source=self.tree/\'scripts/vxnip-kubeadm\'\n        upgrade=self.state.get(\'idleHelperUpgrade\')\n        if not target.exists() and not target.is_symlink() and not upgrade:return\n        if source.is_symlink() or not source.is_file() or sha256(source)!=ADDRESS_HELPER_SHA256:\n            return  # A different verified gateway bundle retains its own policy.\n        if target.is_file() and not target.is_symlink() and sha256(target)==ADDRESS_HELPER_SHA256:return\n        phase=self.state[\'steps\'].get(\'node\')\n        log=STATE/\'install.log\'\n        if phase==\'started\' and (not log.is_file() or not log.read_text(errors=\'replace\').rstrip().endswith(\n                \'Error: Refusing to replace an existing file: /usr/local/sbin/vxnip-kubeadm\')):\n            return\n        preflight(root,check_space=False)\n        if (root/\'etc/vxnip-agent/config.json\').exists() or (root/\'etc/vxnip-agent/config.json\').is_symlink() or \\\n                (root/\'etc/systemd/system/vxnip-nvke-containerd.service\').exists():\n            raise InstallError(\'Helper upgrade requires an unconfigured node; existing runtime and identity are preserved.\')\n        for unit in (\'kubelet\',\'nvke-agent\',\'nke-agent\',\'spire-agent\',\'vxnip-node-agent\',\'vxnip-nvke-containerd\'):\n            active=subprocess.run([\'systemctl\',\'is-active\',unit],capture_output=True,text=True,check=False)\n            if active.stdout.strip() not in (\'inactive\',\'failed\',\'unknown\',\'\') or active.returncode==0:\n                raise InstallError(\'Helper upgrade requires stopped node services; existing state is preserved.\')\n        if target.exists() or target.is_symlink():\n            info=target.lstat()\n            if target.is_symlink() or not target.is_file() or info.st_uid!=(0 if root==Path(\'/\') else os.geteuid()) or info.st_mode&0o022:\n                raise InstallError(\'Unexpected helper ownership or permissions; original file is preserved.\')\n            digest=sha256(target)\n            if digest not in IDLE_HELPER_VERSIONS:\n                raise InstallError(\'Unknown local kubeadm helper; original file is preserved.\')\n            expected={\'fromSHA256\':digest,\'toSHA256\':ADDRESS_HELPER_SHA256,\'backup\':\'retired-helper-\'+digest}\n            if upgrade and upgrade!=expected:raise InstallError(\'Helper upgrade receipt differs; original state is preserved.\')\n            self.state[\'idleHelperUpgrade\']=upgrade=expected;save(self.journal,self.state)\n            archive_private(target,STATE/upgrade[\'backup\'])\n        if not upgrade or upgrade.get(\'fromSHA256\') not in IDLE_HELPER_VERSIONS or \\\n                upgrade.get(\'toSHA256\')!=ADDRESS_HELPER_SHA256 or upgrade.get(\'backup\')!=\'retired-helper-\'+upgrade[\'fromSHA256\']:\n            raise InstallError(\'Missing original helper upgrade proof; installation state is preserved.\')\n        backup=STATE/upgrade[\'backup\']\n        if backup.is_symlink() or not backup.is_file() or sha256(backup)!=upgrade[\'fromSHA256\']:\n            raise InstallError(\'Original helper backup differs; installation state is preserved.\')\n        if phase==\'started\':self.state[\'steps\'].pop(\'node\');save(self.journal,self.state)\n        say(\'Verified unallocated legacy helper archived; continuing with the current address-capable helper.\')\n\n    def verify_prepared(self):\n        # The gateway may still serve an older verified bundle. Use the helper\n        # belonging to this standalone installer, and validate against that\n        # bundle\'s original pinned binaries without replacing its contents.\n        verifier = STATE / \'verify-prepared-node.py\'\n        atomic(verifier, prepared_source().encode())\n        self.run_command([\'python3\', str(verifier), str(STATE / \'node/artifacts\'),\n                          \'--source-root\', str(self.tree), \'--start-runtime\'])\n\n    def prepare_gpu(self):\n        gpu = gpu_module()\n        with Activity(\'Detecting and preparing NVIDIA GPU dependencies\'):\n            try:\n                self.gpu_setup = gpu.GPU(STATE, self.run_command, save, secure_directory, Activity, say, self.gpu_mode,\n                                         atomic_file=atomic, prepared=self.reuse_prepared)\n                self.gpu_enabled = self.gpu_setup.prepare()\n            except gpu.RebootRequired as error:\n                self.state[\'steps\'][\'gpu\'] = \'waiting-reboot\'; save(self.journal, self.state)\n                self.enable_resume()\n                raise RebootPending(str(error)) from None\n            except RuntimeError as error:\n                raise InstallError(str(error)) from None\n            self.state[\'steps\'][\'gpu\'] = \'complete\'; save(self.journal, self.state)\n\n    def enable_resume(self):\n        source = globals().get(\'_VXNIP_INSTALLER_SOURCE\') or Path(__file__).read_text()\n        content = \'_VXNIP_GPU_SOURCE = \' + repr(gpu_source()) + \'\\n_VXNIP_PREPARED_SOURCE = \' + repr(prepared_source()) + \\\n                  \'\\n_VXNIP_INSTALLER_SOURCE = \' + repr(source) + \'\\n\' + source\n        target = STATE / \'resume-installer.py\'\n        atomic(target, content.encode(), 0o600)\n        unit = Path(\'/etc/systemd/system/vxnip-node-install-resume.service\')\n        import shlex\n        command = shlex.join([\'/usr/bin/python3\', str(target), \'--state-dir\', str(STATE)])\n        content = \'\'\'[Unit]\nDescription=Resume VXNIP node installation after GPU driver reboot\nWants=network-online.target\nAfter=network-online.target\n[Service]\nType=oneshot\nUMask=0077\nEnvironment=LC_ALL=C\nExecStart=\'\'\' + command + \'\'\'\nSuccessExitStatus=75\nTimeoutStartSec=infinity\n[Install]\nWantedBy=multi-user.target\n\'\'\'\n        if unit.exists() and (\'Description=Resume VXNIP node installation after GPU driver reboot\' not in unit.read_text() or command not in unit.read_text()):\n            raise InstallError(\'Another installer resume service exists; its configuration was not overwritten.\')\n        atomic(unit, content.encode(), 0o644)\n        self.run_command([\'systemctl\', \'daemon-reload\'])\n        self.run_command([\'systemctl\', \'enable\', unit.name])\n        self.state[\'resumeEnabled\'] = True; save(self.journal, self.state)\n        say(\'⚠️ Progress is saved. After reboot, follow: journalctl -u vxnip-node-install-resume -f\')\n\n    def disable_resume(self):\n        if self.state.get(\'resumeEnabled\'):\n            # Do not stop our own running oneshot service before saving success.\n            self.run_command([\'systemctl\', \'disable\', \'vxnip-node-install-resume.service\'])\n            self.state[\'resumeEnabled\'] = False; save(self.journal, self.state)\n\n    def install_agent(self):\n        secure_directory(STATE / "invitation")\n        save(STATE / "invitation/config.json", {"endpoint": self.server, "nodeIP": self.node_ip,\n             "machineID": self.identity, "credential": self.state["credential"], "invitation": self.state["invitation"]})\n        atomic(STATE / "invitation/ca.crt", self.ca.encode())\n        if CONFIG.exists():\n            existing = json.loads(CONFIG.read_text())\n            if existing.get("credential") != self.state["credential"] or existing.get("endpoint") != self.server:\n                raise InstallError("Another Agent configuration exists. The original identity is preserved.")\n            if existing.get("invitation"):\n                existing["invitation"] = self.state["invitation"]\n                save(CONFIG, existing)\n            self.run_command(["systemctl", "enable", "--now", "vxnip-node-agent.service"])\n        else:\n            self.run_command(["bash", str(self.tree / "scripts/install-node-agent.sh"), str(STATE / "invitation")])\n\n    def run(self):\n        print("Detected " + self.arch.upper() + "; installing the local node service.", flush=True)\n        with Activity(\'Contacting the manager and loading installer configuration\'):\n            self.bootstrap()\n        self.step("dependencies", "Preparing dependencies", self.dependencies, replay_safe=True)\n        self.step("downloads", "Downloading and verifying node components", self.runtimes, replay_safe=True)\n        self.reconcile_idle_helper()\n        if self.reuse_prepared:\n            self.verify_prepared()\n        self.prepare_gpu()\n        profile = self.tree / \'config/site-network.json\'\n        network_profile = json.loads(profile.read_text()) if profile.exists() else {}\n        selected_network = network_profile.get(\'networkMode\') or (\'tailscale\' if network_profile and\n            ipaddress.IPv4Address(network_profile[\'managerIP\']) in ipaddress.IPv4Network(\'100.64.0.0/10\') else \'lan\')\n        if profile.exists() and selected_network == \'tailscale\':\n            say(\'Tailscale: approve the manager-advertised CP /32 route in the admin console if requested. Then rerun this same installer.\')\n            self.step(\'tailscale-route\', \'Accepting and checking the Tailscale CP route\',\n                      lambda: self.run_command([\'python3\', str(self.tree / \'scripts/node-network.py\'), \'connect\',\n                                               \'--profile\', str(profile), \'--manager-ip\', socket.gethostbyname(urlsplit(self.server).hostname),\n                                               \'--node-ip\', self.node_ip]),\n                      replay_safe=True)\n        if \'host\' not in self.state[\'steps\'] and profile.exists():\n            self.run_command([\'python3\', str(self.tree / \'scripts/node-network.py\'), \'check\',\n                              \'--profile\', str(profile), \'--manager-ip\', socket.gethostbyname(urlsplit(self.server).hostname),\n                              \'--node-ip\', self.node_ip])\n        if self.reuse_prepared:\n            self.verify_prepared()\n        elif "node" not in self.state["steps"]:\n            args, env = self.node_command(\'--check\')\n            self.run_command(args, env)\n        self.step("host", "Preparing node networking and system configuration", self.host_preparation)\n        if self.reuse_prepared:\n            self.step(\'node\', \'Verifying the existing isolated runtime\', self.verify_prepared, replay_safe=True)\n        else:\n            self.step("node", "Starting the isolated node runtime", self.prepare_node)\n            if self.gpu_enabled:\n                # This separate idempotent step accepts only our exact CPU or\n                # GPU config and our isolated service. A lost restart reply\n                # can resume without replaying host preparation.\n                try:\n                    storage=self.state.get(\'runtimeStorage\')\n                    if storage is not None and storage!=str(STATE.parent/\'.vxnip-node-runtime\'):\n                        raise InstallError(\'Runtime storage differs from the original installation filesystem; state is preserved.\')\n                    self.gpu_setup.configure_fresh_runtime(str(Path(storage)/\'containerd\') if storage else \'/var/lib/vxnip-nvke-containerd\')\n                except RuntimeError as error:\n                    raise InstallError(str(error)) from None\n        self.step("agent", "Installing and starting the node Agent", self.install_agent, replay_safe=True)\n        print("Waiting for manager enrollment...", flush=True)\n        registered = wait_for_registration(self.server, timeout=120)\n        if registered:\n            print("✅ Installation complete; machine enrolled: host-" + self.identity[:32], flush=True)\n            print("Cluster allocation is automatic for an invited worker slot. The Agent starts on boot.", flush=True)\n            self.state.pop("invitation", None)\n            save(self.journal, self.state)\n            self.disable_resume()\n            return\n        raise InstallError("Components are installed; enrollment is pending. Check journalctl -u vxnip-node-agent. The service retries when connectivity returns.")\n\n\ndef wait_for_registration(server, minimum_seen=0, timeout=30):\n    with Activity(\'Waiting for a verified manager heartbeat\'):\n        return _wait_for_registration(server, minimum_seen, timeout)\n\n\ndef _wait_for_registration(server, minimum_seen=0, timeout=30):\n    deadline = time.monotonic() + timeout\n    while time.monotonic() < deadline:\n        if CONFIG.exists():\n            config = json.loads(CONFIG.read_text())\n            if not config.get("invitation"):\n                context = ssl.create_default_context(cafile=str(CONFIG.parent / "ca.crt"))\n                request = Request(server + "/v1/agent/status?machineID=" + config["machineID"],\n                                  headers={"Authorization": "Bearer " + config["credential"]})\n                try:\n                    with urlopen(request, context=context, timeout=8) as response:\n                        status = json.loads(response.read(65536))\n                    observed = status.get("observedAt")\n                    seen = datetime.datetime.fromisoformat(observed.replace("Z", "+00:00")).timestamp() if observed else 0\n                    if status.get("verified") and status.get("host") == "host-" + config["machineID"][:32] and seen >= minimum_seen:\n                        return True\n                except HTTPError as error:\n                    if error.code == 403:\n                        raise InstallError("Manager rejected this identity. Check whether it was revoked; the existing configuration and allocation are preserved.") from None\n                    if error.code == 404:\n                        raise InstallError("Manager does not support heartbeat checks yet. Update the Agent gateway; local configuration is preserved.") from None\n                except (OSError, URLError) as error:\n                    if isinstance(error, ssl.SSLCertVerificationError) or isinstance(getattr(error, "reason", None), ssl.SSLCertVerificationError):\n                        raise InstallError("Manager TLS verification failed. Check the clock, address and certificate; local identity is preserved.") from None\n                    pass\n        time.sleep(2)\n    return False\n\n\ndef installed_node(server):\n    config = json.loads(CONFIG.read_text())\n    if endpoint(config.get("endpoint", ""))[0] != server or config.get("machineID") != machine_identity():\n        raise InstallError("A different manager or machine identity is configured. Existing state is preserved; check the original allocation first.")\n    active = subprocess.run(["systemctl", "is-active", "--quiet", "vxnip-node-agent.service"], check=False).returncode == 0\n    minimum_seen = 0\n    if not active:\n        say("⚠️ Installed node Agent is stopped; starting it again...")\n        minimum_seen = time.time() - 1\n    subprocess.run(["systemctl", "enable", "--now", "vxnip-node-agent.service"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n    say("Checking the local Agent and manager heartbeat...")\n    if not wait_for_registration(server, minimum_seen):\n        raise InstallError("Node Agent is running, but the manager has not confirmed it online. Check connectivity and rerun the same command; no reinstall is needed.")\n    say("✅ Node is installed and online. Existing identity and allocation are preserved.")\n    journal = STATE / \'journal.json\'\n    if journal.exists():\n        saved = json.loads(journal.read_text())\n        if saved.get(\'resumeEnabled\'):\n            subprocess.run([\'systemctl\', \'disable\', \'vxnip-node-install-resume.service\'], check=True)\n            saved[\'resumeEnabled\'] = False; save(journal, saved)\n\n\ndef terminal_available():\n    try:\n        descriptor = os.open("/dev/tty", os.O_RDWR)\n        os.close(descriptor)\n        return True\n    except OSError:\n        return False\n\n\ndef ask_server():\n    while True:\n        # A TTY is not seekable: Python\'s r+ BufferedRandom mode fails here.\n        with open("/dev/tty", "w") as output:\n            output.write("Manager address (IP/hostname; default port 19443):\\n> ")\n            output.flush()\n        with open("/dev/tty", "r") as source:\n            value = source.readline()\n        if not value:\n            raise InstallError("No manager address received. Run the installer in a local terminal.")\n        try:\n            return endpoint(value)[0]\n        except (InstallError, ValueError) as error:\n            say(str(error))\n\n\ndef ask_invitation():\n    while True:\n        value = getpass.getpass("Invitation code (hidden input): ").strip()\n        try:\n            secret, pin = invitation(value)\n            return "vxnip1." + secret + "." + pin\n        except InstallError as error:\n            say(str(error))\n\n\ndef retirement_services():\n    selected = []\n    targets = set()\n    for name in (\'vxnip-node-agent.service\', \'vxnip-nvke-allocation-recovery.timer\', \'vxnip-nvke-allocation-recovery.service\',\n                 \'nvke-agent.service\', \'nke-agent.service\', \'spire-agent.service\', \'kubelet.service\',\n                 \'vxnip-node-network.service\', \'vxnip-node-install-resume.service\',\n                 \'vxnip-ovn-portmap.service\', \'vxnip-nvke-containerd.service\'):\n        unit = SYSTEM_UNITS / name\n        if unit.exists() or unit.is_symlink():\n            dropins = unit.with_name(unit.name + \'.d\')\n            if dropins.is_symlink():\n                raise InstallError(\'Custom retirement unit drop-ins require inspection; services are preserved.\')\n            for source in [unit, *dropins.glob(\'*.conf\')]:\n                if source.is_symlink() and source.resolve() == Path(\'/dev/null\'):\n                    continue\n                if source.stat().st_size > 65536 or any(re.match(r\'^ExecStop(?:Post)?\\s*=\', line.strip())\n                        for line in source.read_text().splitlines()):\n                    raise InstallError(\'Custom retirement stop hooks require inspection; services are preserved.\')\n            target = unit.resolve()\n            if target not in targets:\n                selected.append(name)\n                targets.add(target)\n        elif name == \'vxnip-node-agent.service\' and CONFIG.exists():\n            selected.append(name)  # Require the known connection\'s service to stop.\n    return selected\n\n\ndef disable_retired_services():\n    for name in retirement_services():\n        kwargs = {} if name == \'vxnip-node-agent.service\' else {\'stdout\': subprocess.DEVNULL}\n        subprocess.run([\'systemctl\', \'disable\', \'--now\', name], check=True, **kwargs)\n\n\ndef retired_connection_exists():\n    if not RETIRED_STATE.exists():\n        return False\n    secure_directory(RETIRED_STATE)\n    for config in RETIRED_STATE.glob(\'*/connection/config.json\'):\n        if config.is_symlink() or not config.is_file():\n            continue\n        secure_directory(config.parent)\n        old = json.loads(config.read_text())\n        if old.get(\'machineID\') == machine_identity() and old.get(\'credential\') and not old.get(\'invitation\'):\n            return True\n    return False\n\n\ndef switch_manager(server=None, code=None):\n    """Retire a released old connection before touching local credentials."""\n    old = json.loads(CONFIG.read_text())\n    if old.get(\'machineID\') != machine_identity() or old.get(\'invitation\'):\n        raise InstallError(\'Original connection identity or enrollment state is invalid. Configuration is preserved.\')\n    preflight(check_space=False)\n    retirement_services()  # Reject unknown stop hooks before remote revocation.\n    saved_journal = STATE / \'journal.json\'\n    if saved_journal.exists():\n        steps = json.loads(saved_journal.read_text()).get(\'steps\', {})\n        if any(steps.get(name) == \'started\' for name in (\'host\', \'node\')):\n            raise InstallError(\'Original installation has unconfirmed system changes. Inspect its log; the manager was not changed.\')\n    # Validate the new manager\'s certificate before retiring a working identity.\n    if server is not None:\n        _, pin = invitation(code)\n        _, host, port = endpoint(server)\n        trust_manager(host, port, pin)\n        save(STATE / \'reconnect.json\', {\'endpoint\': server, \'code\': code})\n    receipt_path = STATE / \'retirement.json\'\n    receipt = {\'schema\': 1, \'connectionSHA256\': hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()}\n    backup = RETIRED_STATE / receipt[\'connectionSHA256\']\n    if receipt_path.exists():\n        if json.loads(receipt_path.read_text()) != receipt:\n            raise InstallError(\'Retirement receipt belongs to another connection; state is preserved.\')\n    else:\n        context = ssl.create_default_context(cafile=str(CONFIG.parent / \'ca.crt\'))\n        request = Request(old[\'endpoint\'].rstrip(\'/\') + \'/v1/agent/retire\',\n                          data=json.dumps({\'machineID\': old[\'machineID\']}).encode(),\n                          headers={\'Content-Type\': \'application/json\', \'Authorization\': \'Bearer \' + old[\'credential\']})\n        try:\n            with urlopen(request, context=context, timeout=20) as response:\n                retired = json.loads(response.read(4096))\n        except HTTPError as error:\n            if error.code == 409:\n                raise InstallError(\'The old manager has not released this allocation or still has pending tasks. Leave the cluster first, then rerun the switch command; configuration is preserved.\') from None\n            if error.code == 404:\n                raise InstallError(\'Update the old manager to support identity retirement first; configuration is preserved.\') from None\n            raise InstallError(\'The old manager did not confirm identity retirement; configuration is preserved.\') from None\n        if retired != {\'retired\': True}:\n            raise InstallError(\'The old manager did not return a valid retirement receipt; configuration is preserved.\')\n        # A failed local stop/archive can resume from a confirmed revocation\n        # without contacting a manager that may subsequently be shut down.\n        save(receipt_path, receipt)\n        sync_directory(STATE)\n    # Reset releases the allocation; retirement also quiesces every old boot\n    # trigger. Runtime binaries/storage and NVIDIA software remain reusable.\n    disable_retired_services()\n    preflight(check_space=False)  # Check again after any old local task has stopped.\n    receipts = AGENT_STATE\n    if receipts.exists() and any(\'success\' not in json.loads(p.read_text()) for p in receipts.glob(\'vxnip-task-*.json\')):\n        raise InstallError(\'Unconfirmed Agent receipts remain after retirement. Preserve local state for diagnosis.\')\n    secure_directory(backup)\n    save(backup / \'retirement.json\', receipt)\n    profile_file = CONFIG.parent / \'network.json\'\n    if profile_file.exists():\n        profile = json.loads(profile_file.read_text())\n        destination = str(ipaddress.IPv4Address(profile[\'controlPlaneIP\'])) + \'/32\'\n        routes = json.loads(subprocess.check_output([\'ip\', \'-j\', \'-4\', \'route\', \'show\', \'exact\', destination]))\n        if len(routes) == 1 and routes[0].get(\'gateway\') == profile[\'managerIP\']:\n            subprocess.run([\'ip\', \'-4\', \'route\', \'del\', destination, \'via\', profile[\'managerIP\'], \'dev\', routes[0][\'dev\']], check=True)\n    if receipts.exists():\n        archive_private(receipts, backup / \'receipts\')\n    names = [\'journal.json\', \'invitation\', \'gpu.json\']\n    if server is None:\n        names.append(\'reconnect.json\')\n    for name in names:\n        path = STATE / name\n        if path.exists():\n            archive_private(path, backup / name)\n    # Move the active connection last: a crash before this point can retry the\n    # old server\'s idempotent retirement; afterwards no old journal remains.\n    archive_private(CONFIG.parent, backup / \'connection\')\n    receipt_path.unlink()\n    sync_directory(STATE)\n    say(\'✅ Original allocation released and identity retired. Private configuration is backed up; machine identity and verified downloads are preserved.\')\n\n\ndef finish_retirement_checkpoint():\n    """Finish a lost reply after the old connection was durably archived."""\n    checkpoint = STATE / \'retirement.json\'\n    if CONFIG.exists() or not checkpoint.exists():\n        return\n    receipt = json.loads(checkpoint.read_text())\n    digest = receipt.get(\'connectionSHA256\', \'\')\n    if receipt.get(\'schema\') != 1 or not re.fullmatch(\'[a-f0-9]{64}\', digest):\n        raise InstallError(\'Invalid retirement checkpoint; original state is preserved.\')\n    backup = RETIRED_STATE / digest\n    archived = backup / \'connection/config.json\'\n    old = json.loads(archived.read_text()) if archived.is_file() and not archived.is_symlink() else {}\n    if old.get(\'machineID\') != machine_identity() or \\\n            hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest() != digest or \\\n            not (backup / \'retirement.json\').is_file() or json.loads((backup / \'retirement.json\').read_text()) != receipt:\n        raise InstallError(\'Retirement backup could not be verified; original state is preserved.\')\n    checkpoint.unlink()\n    sync_directory(STATE)\n\n\ndef select_state(requested=None, retiring=False):\n    if requested:\n        return requested\n    candidates = STATE_CANDIDATES\n    records = [p for p in candidates if any((p / n).exists() for n in (\'journal.json\', \'reconnect.json\', \'retirement.json\'))]\n    if len(records) > 1:\n        raise InstallError(\'Multiple installation records found. Select the original directory with --state-dir; state is preserved.\')\n    if records:\n        return records[0]\n    if retiring or CONFIG.exists():\n        return DEFAULT_STATE\n    for target in candidates:\n        if target.parent.is_dir() and shutil.disk_usage(target.parent).free >= 10 * 1024**3:\n            return target\n    raise InstallError(\'Node installation requires at least 10 GiB free. Use --state-dir for a root-owned directory on another disk.\')\n\n\ndef main():\n    global STATE\n    parser = argparse.ArgumentParser(description=__doc__)\n    parser.add_argument("--server")\n    parser.add_argument("--invite-file", type=Path)\n    parser.add_argument("--node-ip", help=\'Locally assigned runtime IPv4 address; independent of the SSH installation target\')\n    parser.add_argument(\'--switch-manager\', action=\'store_true\', help=\'After normal release, retire the old connection and enroll with a new manager\')\n    parser.add_argument(\'--retire\', action=\'store_true\', help=\'After normal release, retire and back up the current connection locally\')\n    parser.add_argument(\'--state-dir\', type=Path)\n    parser.add_argument(\'--reuse-prepared\', action=\'store_true\', help=\'Verify and preserve existing isolated VXNIP/GPU preparation after normal release\')\n    parser.add_argument(\'--gpu\', choices=[\'auto\', \'off\', \'required\'], help=\'Auto-prepare NVIDIA drivers and Toolkit when a GPU is detected (default: auto)\')\n    args = parser.parse_args()\n    if os.geteuid() != 0:\n        parser.error("Run the installer with sudo.")\n    os.umask(0o077)\n    production_state = STATE == DEFAULT_STATE\n    if production_state:\n        STATE = select_state(args.state_dir, args.retire)\n    secure_directory(STATE)\n    lock_path = Path(\'/run/vxnip-installer.lock\') if production_state else STATE / \'lock\'\n    with lock_path.open("a") as lock:\n        try:\n            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n        except BlockingIOError:\n            raise InstallError("Another installation is running. Wait for it to finish.") from None\n        finish_retirement_checkpoint()\n        if args.retire:\n            if CONFIG.exists():\n                switch_manager()\n            else:\n                if (STATE / \'journal.json\').exists() or (STATE / \'reconnect.json\').exists():\n                    raise InstallError(\'No active Agent connection, but an installation record remains. Preserve it and inspect the unfinished operation before retirement.\')\n                if retired_connection_exists():\n                    preflight(check_space=False)\n                    disable_retired_services()\n                say(\'No active Agent connection; retirement is already complete.\')\n            return\n        saved = json.loads((STATE / "journal.json").read_text()) if (STATE / "journal.json").exists() else {}\n        current = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}\n        reconnect = json.loads((STATE / \'reconnect.json\').read_text()) if (STATE / \'reconnect.json\').exists() else {}\n        if reconnect and current and current.get(\'endpoint\') != reconnect.get(\'endpoint\') and not args.switch_manager:\n            raise InstallError(\'Previous manager switch is incomplete. Rerun with --switch-manager; configuration and downloads are preserved.\')\n        switching = args.switch_manager and bool(current)\n        server = args.server or (reconnect.get(\'endpoint\') if args.switch_manager or not current else None) or (None if switching else current.get("endpoint") or saved.get("endpoint"))\n        if server:\n            canonical, _, _ = endpoint(server)\n            if not args.server:\n                say("Using saved manager: " + canonical)\n        elif terminal_available():\n            canonical = ask_server()\n        else:\n            raise InstallError("Run in a local terminal, or provide --server and --invite-file.")\n        if CONFIG.exists():\n            if endpoint(current.get("endpoint", ""))[0] != canonical:\n                if not args.switch_manager:\n                    raise InstallError("Node is connected to another manager. Release it first, then use --switch-manager; configuration is preserved.")\n                if args.invite_file:\n                    new_code = args.invite_file.read_text().strip()\n                elif reconnect.get(\'endpoint\') == canonical and reconnect.get(\'code\'):\n                    new_code = reconnect[\'code\']\n                elif terminal_available():\n                    new_code = ask_invitation()\n                else:\n                    raise InstallError(\'Provide --server and --invite-file, or enter the new manager and invitation in a local terminal.\')\n                switch_manager(canonical, new_code)\n                current, saved = {}, {}\n                reconnect = {\'endpoint\': canonical, \'code\': new_code}\n            if not current.get("invitation"):\n                if CONFIG.exists():\n                    installed_node(canonical)\n                    (STATE / \'reconnect.json\').unlink(missing_ok=True)\n                    return\n        # Component storage is already allocated after a completed node step.\n        # Retrying GPU/Agent setup must not demand another 10 GiB of free space.\n        preflight(check_space=saved.get(\'steps\',{}).get(\'node\')!=\'complete\')\n        if args.invite_file:\n            code = args.invite_file.read_text().strip()\n        elif reconnect.get(\'endpoint\') == canonical and reconnect.get(\'code\'):\n            code = reconnect[\'code\']\n        elif saved.get("invitation") and saved.get("pin"):\n            code = "vxnip1." + saved["invitation"] + "." + saved["pin"]\n            say("Saved invitation and installation journal loaded; resuming incomplete steps.")\n        elif terminal_available():\n            code = ask_invitation()\n        else:\n            raise InstallError("Enter the invitation in a terminal, or provide --invite-file.")\n        while True:\n            try:\n                Installer(canonical, code, args.node_ip, args.reuse_prepared, args.gpu).run()\n                (STATE / \'reconnect.json\').unlink(missing_ok=True)\n                return\n            except InvitationError as error:\n                if args.invite_file or not terminal_available():\n                    raise\n                say(str(error))\n                code = ask_invitation()\n\n\nif __name__ == "__main__":\n    try:\n        main()\n    except RebootPending as error:\n        print(\'⚠️ \' + str(error), file=sys.stderr)\n        sys.exit(75)\n    except InstallError as error:\n        print(str(error), file=sys.stderr)\n        sys.exit(1)\n    except KeyboardInterrupt:\n        print("⚠️ Installation interrupted. Downloads and installation journal are preserved.", file=sys.stderr)\n        sys.exit(130)\n    except socket.gaierror:\n        print("Cannot resolve manager address. Check the address and DNS, then retry.", file=sys.stderr)\n        sys.exit(1)\n    except (ConnectionRefusedError, ConnectionResetError):\n        print("Manager connection refused or interrupted. Check its address, port and service, then retry.", file=sys.stderr)\n        sys.exit(1)\n    except (TimeoutError, socket.timeout):\n        print("Manager connection timed out. Check connectivity and address; downloads and installation state are preserved.", file=sys.stderr)\n        sys.exit(1)\n    except ssl.SSLCertVerificationError:\n        print("Manager TLS verification failed. Check the system clock, address and certificate.", file=sys.stderr)\n        sys.exit(1)\n    except Exception as error:\n        # No raw network exception: it may contain addresses or credentials.\n        print("Installation incomplete (" + type(error).__name__ + "). Preserve /var/lib/vxnip-installer and inspect its private log.", file=sys.stderr)\n        sys.exit(1)\n'
#!/usr/bin/python3
"""Install an outbound VXNIP node using only a manager address and invite."""
import argparse
import datetime
import errno
import fcntl
import getpass
import hashlib
import hmac
from http.client import IncompleteRead
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
import time
import types
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

STATE = Path("/var/lib/vxnip-installer")
DEFAULT_STATE = STATE
STATE_CANDIDATES = [DEFAULT_STATE, Path('/home/.vxnip-installer')]
CONFIG = Path("/etc/vxnip-agent/config.json")
RUNTIME = Path("/opt/vxnip/runtime")
AGENT_STATE = Path('/var/lib/vxnip-agent')
RETIRED_STATE = Path('/var/lib/vxnip-retired')
SYSTEM_UNITS = Path('/etc/systemd/system')
PACKAGES = ["ca-certificates", "curl", "iproute2", "iptables", "kmod", "openvswitch-switch",
            "conntrack", "socat", "ethtool", "nftables", "procps", "util-linux", "openssl", "tar", "gzip"]
# Exact published helper from Provider 3add6cdd; no arbitrary local programs.
IDLE_HELPER_VERSIONS = {'e27be0a8fc190547e7e9aa3075b2bb65541ce47fbd01fe0b923bd9d5493b2125'}
ADDRESS_HELPER_SHA256 = 'ef5d4d2fe749db1c48d35502a619acc4182ed361f1eb8db6a1ccc76704ada616'


class InstallError(Exception):
    pass


class InvitationError(InstallError):
    pass


class RebootPending(InstallError):
    waiting_for_reboot = True


def gpu_source():
    return globals().get('_VXNIP_GPU_SOURCE') or Path(__file__).with_name('node-gpu.py').read_text()


def prepared_source():
    return globals().get('_VXNIP_PREPARED_SOURCE') or Path(__file__).with_name('verify-prepared-node.py').read_text()


def gpu_module():
    value = types.ModuleType('vxnip_node_gpu')
    exec(compile(gpu_source(), 'vxnip-node-gpu', 'exec'), value.__dict__)
    return value


def say(message):
    print(message, flush=True)


class Activity:
    """Keep quiet operations visibly alive without exposing command output."""
    local = threading.local()

    def __init__(self, label, interval=10):
        self.label, self.interval = label, interval
        self.detail = ''

    def __enter__(self):
        self.parent = getattr(self.local, 'current', None)
        self.local.current = self
        if self.parent:
            self.owner = self.parent.owner
            self.previous = (self.owner.label, self.owner.detail)
            self.owner.label, self.owner.detail = self.label, ''
            say('⏳ ' + self.label)
            return self
        self.owner = self
        self.initial = self.label
        self.started = time.monotonic()
        self.stopped = threading.Event()
        say('⏳ ' + self.label)
        self.thread = threading.Thread(target=self.pulse, daemon=True)
        self.thread.start()
        return self

    def pulse(self):
        while not self.stopped.wait(self.interval):
            elapsed = int(time.monotonic() - self.started)
            detail = (' · ' + self.detail) if self.detail else ''
            say('⏳ ' + self.label + detail + ' · ' + str(elapsed) + 's elapsed')

    @classmethod
    def update(cls, detail):
        current = getattr(cls.local, 'current', None)
        if current:
            current.owner.detail = detail

    def __exit__(self, kind, value, traceback):
        self.local.current = self.parent
        if self.parent:
            self.owner.label, self.owner.detail = self.previous
            return False
        self.stopped.set(); self.thread.join()
        elapsed = int(time.monotonic() - self.started)
        marker = '✅ ' if kind is None else '⚠️ ' if getattr(value, 'waiting_for_reboot', False) else '❌ '
        say(marker + self.initial + ' · ' + str(elapsed) + 's')
        return False


def atomic(path, content, mode=0o600):
    temporary = path.with_suffix(path.suffix + ".next")
    with temporary.open("wb") as output:
        os.fchmod(output.fileno(), mode)
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def save(path, value):
    atomic(path, json.dumps(value, sort_keys=True).encode())


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def archive_private(source, destination):
    """Retain private state durably before removing it across filesystems."""
    if source.is_symlink() or not (source.is_file() or source.is_dir()):
        raise InstallError('Unexpected private backup input; original state is preserved: ' + str(source))
    if destination.exists() or destination.is_symlink():
        raise InstallError('Private backup destination already exists; original state is preserved: ' + str(destination))
    try:
        source.rename(destination)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        temporary = destination.with_name(destination.name + '.copying')

        def copy(path, target):
            if path.is_symlink():
                raise InstallError('Private backup contains a symlink; original state is preserved.')
            if path.is_dir():
                secure_directory(target)
                for child in path.iterdir():
                    copy(child, target / child.name)
                sync_directory(target)
            elif path.is_file():
                atomic(target, path.read_bytes())
            else:
                raise InstallError('Private backup contains an unsupported file; original state is preserved.')

        if temporary.exists() or temporary.is_symlink() or destination.exists() or destination.is_symlink():
            raise InstallError('Private backup destination already exists; original state is preserved.')
        copy(source, temporary)
        os.replace(temporary, destination)
        sync_directory(destination.parent)
        if source.is_dir():
            shutil.rmtree(source)
        else:
            source.unlink()
    sync_directory(destination.parent)
    sync_directory(source.parent)


def secure_directory(path):
    for parent in reversed([path, *path.parents]):
        if parent.exists():
            st = parent.lstat()
            if parent.is_symlink() or not parent.is_dir() or st.st_uid != 0 or st.st_mode & 0o022:
                raise InstallError("Unsafe installation directory permissions: " + str(parent))
        else:
            parent.mkdir(mode=0o700)


def architecture(machine=None):
    machine = machine or platform.machine()
    try:
        return {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[machine]
    except KeyError:
        raise InstallError("Only AMD64 and ARM64 are supported.") from None


def endpoint(value):
    value = value.strip()
    shorthand = "://" not in value
    if shorthand:
        value = "https://" + value
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise InstallError("Enter an HTTPS manager address, for example https://manager.example:19443")
    try:
        port = parsed.port or (19443 if shorthand else 443)
    except ValueError:
        raise InstallError("Invalid manager port.") from None
    if not 1 <= port <= 65535:
        raise InstallError("Invalid manager port.")
    host = parsed.hostname.lower()
    if ":" in host:
        host = "[" + host + "]"
    canonical = "https://" + host + (":" + str(port) if port != 443 else "")
    return canonical, parsed.hostname, port


def invitation(value):
    parts = value.strip().lower().split(".")
    if len(parts) != 3 or parts[0] != "vxnip1" or any(not re.fullmatch(r"[a-f0-9]{64}", p) for p in parts[1:]):
        raise InstallError("Invalid invitation format. Use the complete code issued by the manager.")
    return parts[1], parts[2]


def trust_manager(host, port, pin):
    # This unauthenticated connection obtains only a certificate, never code or
    # credentials. The invitation authenticates its exact DER SHA-256 digest.
    pem = ssl.get_server_certificate((host, port), timeout=20)
    observed = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    if not hmac.compare_digest(observed, pin):
        raise InstallError("Manager certificate does not match the invitation. No credential was sent and no software installed; check the address.")
    context = ssl.create_default_context(cadata=pem)
    return context, pem


def machine_identity():
    value = Path("/etc/machine-id").read_text().strip()
    if not re.fullmatch(r"[a-fA-F0-9]{32}", value) or int(value, 16) == 0:
        raise InstallError("Invalid local machine-id. Complete OS initialization first.")
    return hashlib.sha256(("vxnip:" + value).encode()).hexdigest()


def local_ip(host, port):
    address = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(address)
        result = sock.getsockname()[0]
    ip = ipaddress.IPv4Address(result)
    if not (ip.is_global or ip.is_private or ip in ipaddress.IPv4Network('100.64.0.0/10')) or \
            ip.is_loopback or ip.is_link_local:
        raise InstallError("Cannot automatically select a routable local IPv4 address.")
    return result


def early_inventory(identity, node_ip):
    return {"machine_id_hash": identity, "hostname": socket.gethostname(), "os": "Ubuntu",
            "architecture": platform.machine(), "logical_cpus": os.cpu_count() or 1,
            "interfaces": [{"addresses": [node_ip + "/32"]}]}


def ubuntu_version(root=Path('/')):
    release = dict(line.split("=", 1) for line in (root / "etc/os-release").read_text().splitlines() if "=" in line)
    match = re.fullmatch(r'(\d+)\.(\d+)', release.get('VERSION_ID', '').strip('"'))
    if release.get('ID', '').strip('"') != 'ubuntu' or not match:
        raise InstallError('An Ubuntu installation with a valid VERSION_ID is required.')
    return tuple(map(int, match.groups()))


def preflight(root=Path("/"), check_space=True):
    version = ubuntu_version(root)
    if version != (22, 4) and version < (24, 4):
        raise InstallError('Ubuntu 22.04 or Ubuntu 24.04 and newer is required.')
    for path in ["etc/kubernetes/kubelet.conf", "etc/kubernetes/bootstrap-kubelet.conf",
                 "var/lib/vxnip-kubeadm/current.json", "var/lib/homelab-kubeadm/current.json", "var/lib/etcd/member"]:
        if (root / path).exists() or (root / path).is_symlink():
            raise InstallError("This machine is allocated. Release its current cluster allocation first; existing state is preserved.")
    cni = root / "etc/cni/net.d"
    if cni.exists() and any(p.name != ".kubernetes-cni-keep" for p in cni.iterdir()):
        raise InstallError("Existing CNI configuration found. Check the current cluster ownership first.")
    # The enrollment helper rejects these too. Detect old identities before
    # reporting an installed Agent, while preserving all existing state.
    old = ["etc/default/nke-agent", "etc/default/nvke-agent", "etc/nke/controller-ca.crt",
           "etc/nvke/controller-ca.crt", "etc/spire-agent/agent.conf", "etc/spire-agent/initial-trust-bundle.pem",
           "tmp/kubeadm-init-config.yaml", "tmp/kubeadm-join-config.yaml", "tmp/kubeadm-reset-config.yaml"]
    for name in old:
        p = root / name
        if p.exists() or p.is_symlink():
            raise InstallError('Previous NVKE/SPIRE state remains at ' + str(p) + '. Retire the old installation before enrollment; existing state is preserved.')
    spire = root / 'var/lib/spire-agent'
    if spire.is_symlink() or (spire.exists() and any(p.is_symlink() or not p.is_dir() for p in spire.rglob('*'))):
        raise InstallError('Previous SPIRE identity remains in ' + str(spire) + '. Retire the old installation before enrollment; existing state is preserved.')
    if root == Path("/"):
        if subprocess.run(["systemd-detect-virt", "--container", "--quiet"], check=False).returncode == 0:
            raise InstallError("Install on a physical host or VM. System containers are not supported.")
        if check_space and shutil.disk_usage(STATE if STATE.exists() else STATE.parent).free < 10 * 1024**3:
            raise InstallError("Node installation requires at least 10 GiB of free disk space.")


def validate_apt_plan(plan):
    if re.search(r"(?m)^Remv ", plan):
        raise InstallError("Dependency installation would remove existing packages. Resolve the package conflict first.")
    # Ubuntu publishes matching libevent subpackages together. Installing OVS
    # can require its small shared library to match the newly installed half.
    # Do not turn this into an upgrade of host runtimes, drivers or services.
    compatible = re.compile(r"^libevent-(?:core|extra|pthreads|openssl)-2\.1-7(?:t64)?$")
    upgrades = re.findall(r"(?m)^Inst (\S+) \[", plan)
    if any(not compatible.fullmatch(name.split(":")[0]) for name in upgrades):
        raise InstallError("Dependency installation would upgrade existing system components. Resolve the package conflict first.")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def download(url, target, expected, size=None, context=None, label="Component"):
    with Activity('Downloading ' + label):
        return _download(url, target, expected, size, context, label)


def _download(url, target, expected, size, context, label):
    if urlsplit(url).scheme != "https":
        raise InstallError("Download URLs must use HTTPS.")
    if target.exists() and sha256(target) == expected:
        say(label + ": verified cache reused.")
        return target
    partial = target.with_suffix(target.suffix + ".partial")
    for attempt in range(4):
        offset = partial.stat().st_size if partial.exists() else 0
        if offset and size is not None and offset == size and sha256(partial) == expected:
            partial.replace(target)
            return target
        if size is not None and offset >= size:
            partial.unlink()
            offset = 0
        request = Request(url, headers={"User-Agent": "VXNIP-node-installer/1"})
        if offset:
            say(label + ": resuming at " + str(offset // 1024**2) + " MiB.")
            request.add_header("Range", "bytes=" + str(offset) + "-")
        try:
            with urlopen(request, context=context, timeout=60) as response:
                if urlsplit(response.url).scheme != "https":
                    raise InstallError("Download redirected to a non-HTTPS URL.")
                append = response.status == 206 and offset > 0
                if append and not response.headers.get("Content-Range", "").startswith("bytes " + str(offset) + "-"):
                    raise InstallError("Download resume range does not match.")
                received = offset if append else 0
                last_update = time.monotonic()
                with partial.open("ab" if append else "wb") as output:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        received += len(block)
                        if received > (size if size is not None else 256 * 1024**2):
                            raise InstallError("Download exceeds the expected size.")
                        output.write(block)
                        if time.monotonic() - last_update >= 5:
                            total = size or int(response.headers.get("Content-Length", "0")) + (offset if append else 0)
                            percent = str(min(100, received * 100 // total)) + "% · " if total else ""
                            Activity.update(percent + str(received // 1024**2) + " MiB received")
                            last_update = time.monotonic()
                    output.flush()
                    os.fsync(output.fileno())
            if (size is None or partial.stat().st_size == size) and sha256(partial) == expected:
                partial.replace(target)
                say(label + ": download complete and checksum verified.")
                return target
            # Keep short transfers for resuming, discard a complete bad file.
            if size is None or partial.stat().st_size >= size:
                partial.unlink()
                raise InstallError("Download checksum failed. Nothing was executed; rerun the same installer.")
        except HTTPError as error:
            if error.code in {401, 403, 404, 410}:
                raise InstallError(label + " is unavailable (HTTP " + str(error.code) + "). Progress is saved; ask the administrator to check the installer assets.") from None
            if attempt == 3:
                raise InstallError(label + " download failed. Progress is saved; rerun the same command later.") from None
            say(label + " download failed; retrying (" + str(attempt + 1) + "/3)...")
        except ssl.SSLCertVerificationError:
            raise InstallError(label + " TLS verification failed. Check the system clock and network proxy; downloaded content was not executed.") from None
        except (OSError, URLError, IncompleteRead) as error:
            if isinstance(getattr(error, "reason", None), ssl.SSLCertVerificationError):
                raise InstallError(label + " TLS verification failed. Check the system clock and network proxy; downloaded content was not executed.") from None
            if attempt == 3:
                raise InstallError("Download interrupted. Progress is saved; rerun after connectivity returns.") from None
            say(label + " download interrupted; resuming (" + str(attempt + 1) + "/3)...")
        time.sleep(min(attempt + 1, 3))
    raise InstallError("Download incomplete. Progress is saved; rerun the same installer.")


def extract(archive, destination, limit):
    with tarfile.open(archive, "r:gz") as source:
        members = source.getmembers()
        names = set()
        total = 0
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not path.parts or member.name in names or not (member.isfile() or member.isdir()):
                raise InstallError("Installer archive contains unsafe paths or links.")
            names.add(member.name)
            total += member.size
            if total > limit:
                raise InstallError("Installer archive exceeds the expected extracted size.")
        secure_directory(destination)
        for member in members:
            path = destination / member.name
            secure_directory(path if member.isdir() else path.parent)
            if member.isfile():
                with source.extractfile(member) as stream:
                    atomic(path, stream.read(), member.mode & 0o755)


class Installer:
    def __init__(self, server, code, node_ip=None, reuse_prepared=False, gpu_mode=None):
        self.server, host, port = endpoint(server)
        secret, pin = invitation(code)
        self.tls, self.ca = trust_manager(host, port, pin)
        self.identity, self.arch = machine_identity(), architecture()
        self.node_ip = node_ip or local_ip(host, port)
        self.journal = STATE / "journal.json"
        self.state = json.loads(self.journal.read_text()) if self.journal.exists() else {
            "endpoint": self.server, "machineID": self.identity, "pin": pin,
            "invitation": secret, "credential": secrets.token_hex(32), "steps": {}}
        if any(self.state.get(k) != v for k, v in {"endpoint": self.server, "machineID": self.identity, "pin": pin}.items()):
            raise InstallError("Another installation record exists. Preserve it and check the manager and invitation.")
        self.state["invitation"] = secret  # A replacement invite keeps downloads and the local credential.
        if reuse_prepared and self.state.get('steps', {}).get('node') == 'started' and not self.state.get('reusePrepared'):
            raise InstallError('Previous runtime preparation has unconfirmed changes. Preserve the journal; reuse mode was not enabled.')
        # A clean journal can discover an existing prepared runtime. A journal
        # that already recorded fresh preparation retains its original mode.
        discovered = not self.state.get('steps') and Path('/etc/systemd/system/vxnip-nvke-containerd.service').is_file()
        self.reuse_prepared = bool(reuse_prepared or self.state.get('reusePrepared', discovered))
        self.state['reusePrepared'] = self.reuse_prepared
        self.gpu_mode = gpu_mode or self.state.get('gpuMode', 'auto')
        if self.state.get('gpuMode', self.gpu_mode) != self.gpu_mode and any(name in self.state['steps'] for name in ('host', 'node')):
            raise InstallError('GPU mode cannot change after host preparation; preserve the original journal.')
        self.state['gpuMode'] = self.gpu_mode
        self.gpu_enabled = False
        save(self.journal, self.state)
        self.tree, self.cache = STATE / "bundle", STATE / "downloads"
        secure_directory(self.cache)

    def run_command(self, args, env=None):
        with (STATE / "install.log").open("ab") as log:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=env, check=False)
        if result.returncode:
            raise InstallError("Step failed. Private diagnostic log: " + str(STATE / 'install.log'))

    def step(self, name, label, action, replay_safe=False):
        phase = self.state["steps"].get(name)
        if phase == "complete":
            say("✅ Already complete: " + label)
            return
        if phase == "started" and not replay_safe:
            raise InstallError("Previous step " + label + " was interrupted. State is preserved; inspect the private log before repeating system changes.")
        self.state["steps"][name] = "started"
        save(self.journal, self.state)
        with Activity(label):
            action()
            self.state["steps"][name] = "complete"
            save(self.journal, self.state)

    def bootstrap(self):
        body = {"hardware": early_inventory(self.identity, self.node_ip), "nodeIP": self.node_ip,
                "credential": self.state["credential"]}
        request = Request(self.server + "/v1/agent/bootstrap", data=json.dumps(body).encode(),
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.state["invitation"]})
        try:
            with urlopen(request, context=self.tls, timeout=30) as response:
                metadata = json.loads(response.read(64 * 1024))
        except HTTPError as error:
            if error.code == 403:
                try:
                    reason = json.loads(error.read(4096)).get("reason")
                except (ValueError, AttributeError):
                    reason = None
                messages = {"InvitationExpired": "Invitation expired. Enter a newly issued invitation.",
                            "InvitationUsed": "Invitation is bound to another machine. Request a new invitation.",
                            "ExistingHost": "This machine is already registered. Ask the administrator to check its identity; local state is preserved.",
                            "InvalidInvitation": "Invalid invitation. Copy the complete invitation code again."}
                failure = InstallError if reason == "ExistingHost" else InvitationError
                raise failure(messages.get(reason, "Invitation expired or already used. Enter a new invitation.")) from None
            if error.code >= 500:
                raise InstallError("Manager is temporarily unavailable. Inputs are saved; rerun the same command later.") from None
            raise InstallError("Manager does not support one-command installation yet. Update the Agent controller.") from None
        if metadata.get("schema") != 1 or metadata.get("bundlePath") != "/v1/agent/installer-bundle":
            raise InstallError("Incompatible manager installation protocol.")
        bundle_hash = self.state.get("bundleSHA256")
        if bundle_hash and bundle_hash != metadata["bundleSHA256"]:
            if any(name in self.state["steps"] for name in ["host", "node", "agent"]):
                original = self.cache / "installer.tar.gz"
                if original.is_file() and sha256(original) == bundle_hash:
                    say("Manager assets changed. Continuing with the original verified assets for this installation.")
                    extract(original, self.tree, 4 * 1024**2)
                    return
                raise InstallError("Manager assets changed during installation. Preserve state and contact the administrator.")
            self.state["steps"].pop("downloads", None)
        file = download(self.server + metadata["bundlePath"], self.cache / "installer.tar.gz",
                        metadata["bundleSHA256"], metadata["bundleSize"], self.tls, "Installer configuration")
        self.state["bundleSHA256"] = metadata["bundleSHA256"]
        save(self.journal, self.state)
        extract(file, self.tree, 4 * 1024**2)

    def dependencies(self):
        missing = [p for p in PACKAGES if subprocess.run(["dpkg-query", "-W", "-f=${db:Status-Status}", p],
                   capture_output=True).stdout.decode().strip() != "installed"]
        if not missing:
            return
        self.run_command(["apt-get", "update", "-qq"])
        plan = subprocess.check_output(["apt-get", "-s", "--no-remove", "install", *missing], text=True)
        validate_apt_plan(plan)
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")
        self.run_command(["apt-get", "-y", "--no-remove", "install", *missing], env)

    def runtimes(self):
        node = json.loads((self.tree / "config/node-artifacts.json").read_text())["assets"]["node-" + self.arch]
        native = json.loads((self.tree / "config/node-install-runtime.json").read_text())
        archive = download(node["url"], self.cache / ("node-" + self.arch + ".tar.gz"), node["sha256"], node["size"], label="Node runtime")
        extract(archive, STATE / "node", node["unpacked_size"] + 1024**2)
        if self.reuse_prepared:
            return
        secure_directory(RUNTIME)
        containerd = native["containerd"][self.arch]
        archive = download(containerd["url"], self.cache / ("containerd-" + self.arch + ".tar.gz"), containerd["sha256"], label="Container runtime")
        extract(archive, RUNTIME, 512 * 1024**2)
        spec = native["runc"][self.arch]
        runc = download(spec["url"], self.cache / ("runc-" + self.arch), spec["sha256"], label="Container execution runtime")
        atomic(RUNTIME / "bin/runc", runc.read_bytes(), 0o755)

    def host_preparation(self):
        profile = self.tree / 'config/site-network.json'
        if profile.exists():
            manager = socket.gethostbyname(urlsplit(self.server).hostname)
            self.run_command(['python3', str(self.tree / 'scripts/node-network.py'), 'prepare',
                              '--profile', str(profile), '--manager-ip', manager, '--node-ip', self.node_ip])
        if self.reuse_prepared:
            return
        swaps = []
        for line in Path("/proc/swaps").read_text().splitlines()[1:]:
            fields = line.split()
            swaps.append({"path": fields[0], "type": fields[1], "used": int(fields[3])})
        if swaps:
            if any(d["type"] != "file" or d["used"] != 0 or Path(d["path"]).is_symlink() for d in swaps):
                raise InstallError("Active or unsupported swap detected. Resolve it locally before continuing.")
            fstab = Path("/etc/fstab")
            original = fstab.read_text()
            paths = {d["path"] for d in swaps}
            found, lines = set(), []
            for line in original.splitlines(keepends=True):
                parts = line.split()
                if parts and not line.lstrip().startswith("#") and len(parts) > 2 and parts[2] == "swap":
                    if parts[0] not in paths or parts[0] in found:
                        raise InstallError("Swap does not match fstab. Check the local configuration first.")
                    found.add(parts[0]); line = "# VXNIP: original retained in installer state\n# " + line
                lines.append(line)
            if found != paths:
                raise InstallError("Swap does not match fstab. Check the local configuration first.")
            atomic(STATE / "fstab.before", original.encode())
            for item in swaps:
                self.run_command(["swapoff", item["path"]])
            atomic(fstab, "".join(lines).encode(), 0o644)
        self.run_command(["modprobe", "openvswitch"])
        self.run_command(["modprobe", "br_netfilter"])
        atomic(Path("/etc/sysctl.d/90-vxnip-agent.conf"), b"net.ipv4.ip_forward=1\nnet.bridge.bridge-nf-call-iptables=1\n", 0o644)
        self.run_command(["sysctl", "-p", "/etc/sysctl.d/90-vxnip-agent.conf"])

    def node_command(self, mode):
        env = dict(os.environ, VXNIP_PREPARE_AGENT="1", VXNIP_STANDALONE_AGENT="1",
                   VXNIP_CONTAINERD_BINARY=str(RUNTIME / "bin/containerd"),
                   PATH=str(RUNTIME / "bin") + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
        if 'runtimeStorage' not in self.state:
            storage = None
            if not self.reuse_prepared and self.state['steps'].get('node') not in ('started','complete') and \
                    shutil.disk_usage('/var/lib').free < 10*1024**3:
                if shutil.disk_usage(STATE.parent).free < 10*1024**3:
                    raise InstallError('The isolated runtime needs 10 GiB free on the installation filesystem.')
                storage = str(STATE.parent / '.vxnip-node-runtime')
            self.state['runtimeStorage'] = storage
            save(self.journal,self.state)
        storage = self.state['runtimeStorage']
        if storage is not None and storage != str(STATE.parent / '.vxnip-node-runtime'):
            raise InstallError('Runtime storage differs from the original installation filesystem; state is preserved.')
        args = ["bash", str(self.tree / "scripts/prepare-agent-node.sh"), "baremetal",mode,str(STATE/'node/artifacts')]
        if storage is not None:
            args.append(storage)
        return args, env

    def prepare_node(self):
        args, env = self.node_command('--apply')
        self.run_command(args, env)

    def reconcile_idle_helper(self, root=Path('/')):
        """Archive a known unallocated helper before installing the current one."""
        if self.reuse_prepared or self.state['steps'].get('node')=='complete':return
        target=root/'usr/local/sbin/vxnip-kubeadm';source=self.tree/'scripts/vxnip-kubeadm'
        upgrade=self.state.get('idleHelperUpgrade')
        if not target.exists() and not target.is_symlink() and not upgrade:return
        if source.is_symlink() or not source.is_file() or sha256(source)!=ADDRESS_HELPER_SHA256:
            return  # A different verified gateway bundle retains its own policy.
        if target.is_file() and not target.is_symlink() and sha256(target)==ADDRESS_HELPER_SHA256:return
        phase=self.state['steps'].get('node')
        log=STATE/'install.log'
        if phase=='started' and (not log.is_file() or not log.read_text(errors='replace').rstrip().endswith(
                'Error: Refusing to replace an existing file: /usr/local/sbin/vxnip-kubeadm')):
            return
        preflight(root,check_space=False)
        if (root/'etc/vxnip-agent/config.json').exists() or (root/'etc/vxnip-agent/config.json').is_symlink() or \
                (root/'etc/systemd/system/vxnip-nvke-containerd.service').exists():
            raise InstallError('Helper upgrade requires an unconfigured node; existing runtime and identity are preserved.')
        for unit in ('kubelet','nvke-agent','nke-agent','spire-agent','vxnip-node-agent','vxnip-nvke-containerd'):
            active=subprocess.run(['systemctl','is-active',unit],capture_output=True,text=True,check=False)
            if active.stdout.strip() not in ('inactive','failed','unknown','') or active.returncode==0:
                raise InstallError('Helper upgrade requires stopped node services; existing state is preserved.')
        if target.exists() or target.is_symlink():
            info=target.lstat()
            if target.is_symlink() or not target.is_file() or info.st_uid!=(0 if root==Path('/') else os.geteuid()) or info.st_mode&0o022:
                raise InstallError('Unexpected helper ownership or permissions; original file is preserved.')
            digest=sha256(target)
            if digest not in IDLE_HELPER_VERSIONS:
                raise InstallError('Unknown local kubeadm helper; original file is preserved.')
            expected={'fromSHA256':digest,'toSHA256':ADDRESS_HELPER_SHA256,'backup':'retired-helper-'+digest}
            if upgrade and upgrade!=expected:raise InstallError('Helper upgrade receipt differs; original state is preserved.')
            self.state['idleHelperUpgrade']=upgrade=expected;save(self.journal,self.state)
            archive_private(target,STATE/upgrade['backup'])
        if not upgrade or upgrade.get('fromSHA256') not in IDLE_HELPER_VERSIONS or \
                upgrade.get('toSHA256')!=ADDRESS_HELPER_SHA256 or upgrade.get('backup')!='retired-helper-'+upgrade['fromSHA256']:
            raise InstallError('Missing original helper upgrade proof; installation state is preserved.')
        backup=STATE/upgrade['backup']
        if backup.is_symlink() or not backup.is_file() or sha256(backup)!=upgrade['fromSHA256']:
            raise InstallError('Original helper backup differs; installation state is preserved.')
        if phase=='started':self.state['steps'].pop('node');save(self.journal,self.state)
        say('Verified unallocated legacy helper archived; continuing with the current address-capable helper.')

    def verify_prepared(self):
        # The gateway may still serve an older verified bundle. Use the helper
        # belonging to this standalone installer, and validate against that
        # bundle's original pinned binaries without replacing its contents.
        verifier = STATE / 'verify-prepared-node.py'
        atomic(verifier, prepared_source().encode())
        self.run_command(['python3', str(verifier), str(STATE / 'node/artifacts'),
                          '--source-root', str(self.tree), '--start-runtime'])

    def prepare_gpu(self):
        gpu = gpu_module()
        with Activity('Detecting and preparing NVIDIA GPU dependencies'):
            try:
                self.gpu_setup = gpu.GPU(STATE, self.run_command, save, secure_directory, Activity, say, self.gpu_mode,
                                         atomic_file=atomic, prepared=self.reuse_prepared)
                self.gpu_enabled = self.gpu_setup.prepare()
            except gpu.RebootRequired as error:
                self.state['steps']['gpu'] = 'waiting-reboot'; save(self.journal, self.state)
                self.enable_resume()
                raise RebootPending(str(error)) from None
            except RuntimeError as error:
                raise InstallError(str(error)) from None
            self.state['steps']['gpu'] = 'complete'; save(self.journal, self.state)

    def enable_resume(self):
        source = globals().get('_VXNIP_INSTALLER_SOURCE') or Path(__file__).read_text()
        content = '_VXNIP_GPU_SOURCE = ' + repr(gpu_source()) + '\n_VXNIP_PREPARED_SOURCE = ' + repr(prepared_source()) + \
                  '\n_VXNIP_INSTALLER_SOURCE = ' + repr(source) + '\n' + source
        target = STATE / 'resume-installer.py'
        atomic(target, content.encode(), 0o600)
        unit = Path('/etc/systemd/system/vxnip-node-install-resume.service')
        import shlex
        command = shlex.join(['/usr/bin/python3', str(target), '--state-dir', str(STATE)])
        content = '''[Unit]
Description=Resume VXNIP node installation after GPU driver reboot
Wants=network-online.target
After=network-online.target
[Service]
Type=oneshot
UMask=0077
Environment=LC_ALL=C
ExecStart=''' + command + '''
SuccessExitStatus=75
TimeoutStartSec=infinity
[Install]
WantedBy=multi-user.target
'''
        if unit.exists() and ('Description=Resume VXNIP node installation after GPU driver reboot' not in unit.read_text() or command not in unit.read_text()):
            raise InstallError('Another installer resume service exists; its configuration was not overwritten.')
        atomic(unit, content.encode(), 0o644)
        self.run_command(['systemctl', 'daemon-reload'])
        self.run_command(['systemctl', 'enable', unit.name])
        self.state['resumeEnabled'] = True; save(self.journal, self.state)
        say('⚠️ Progress is saved. After reboot, follow: journalctl -u vxnip-node-install-resume -f')

    def disable_resume(self):
        if self.state.get('resumeEnabled'):
            # Do not stop our own running oneshot service before saving success.
            self.run_command(['systemctl', 'disable', 'vxnip-node-install-resume.service'])
            self.state['resumeEnabled'] = False; save(self.journal, self.state)

    def install_agent(self):
        secure_directory(STATE / "invitation")
        save(STATE / "invitation/config.json", {"endpoint": self.server, "nodeIP": self.node_ip,
             "machineID": self.identity, "credential": self.state["credential"], "invitation": self.state["invitation"]})
        atomic(STATE / "invitation/ca.crt", self.ca.encode())
        if CONFIG.exists():
            existing = json.loads(CONFIG.read_text())
            if existing.get("credential") != self.state["credential"] or existing.get("endpoint") != self.server:
                raise InstallError("Another Agent configuration exists. The original identity is preserved.")
            if existing.get("invitation"):
                existing["invitation"] = self.state["invitation"]
                save(CONFIG, existing)
            self.run_command(["systemctl", "enable", "--now", "vxnip-node-agent.service"])
        else:
            self.run_command(["bash", str(self.tree / "scripts/install-node-agent.sh"), str(STATE / "invitation")])

    def run(self):
        print("Detected " + self.arch.upper() + "; installing the local node service.", flush=True)
        with Activity('Contacting the manager and loading installer configuration'):
            self.bootstrap()
        self.step("dependencies", "Preparing dependencies", self.dependencies, replay_safe=True)
        self.step("downloads", "Downloading and verifying node components", self.runtimes, replay_safe=True)
        self.reconcile_idle_helper()
        if self.reuse_prepared:
            self.verify_prepared()
        self.prepare_gpu()
        profile = self.tree / 'config/site-network.json'
        network_profile = json.loads(profile.read_text()) if profile.exists() else {}
        selected_network = network_profile.get('networkMode') or ('tailscale' if network_profile and
            ipaddress.IPv4Address(network_profile['managerIP']) in ipaddress.IPv4Network('100.64.0.0/10') else 'lan')
        if profile.exists() and selected_network == 'tailscale':
            say('Tailscale: approve the manager-advertised CP /32 route in the admin console if requested. Then rerun this same installer.')
            self.step('tailscale-route', 'Accepting and checking the Tailscale CP route',
                      lambda: self.run_command(['python3', str(self.tree / 'scripts/node-network.py'), 'connect',
                                               '--profile', str(profile), '--manager-ip', socket.gethostbyname(urlsplit(self.server).hostname),
                                               '--node-ip', self.node_ip]),
                      replay_safe=True)
        if 'host' not in self.state['steps'] and profile.exists():
            self.run_command(['python3', str(self.tree / 'scripts/node-network.py'), 'check',
                              '--profile', str(profile), '--manager-ip', socket.gethostbyname(urlsplit(self.server).hostname),
                              '--node-ip', self.node_ip])
        if self.reuse_prepared:
            self.verify_prepared()
        elif "node" not in self.state["steps"]:
            args, env = self.node_command('--check')
            self.run_command(args, env)
        self.step("host", "Preparing node networking and system configuration", self.host_preparation)
        if self.reuse_prepared:
            self.step('node', 'Verifying the existing isolated runtime', self.verify_prepared, replay_safe=True)
        else:
            self.step("node", "Starting the isolated node runtime", self.prepare_node)
            if self.gpu_enabled:
                # This separate idempotent step accepts only our exact CPU or
                # GPU config and our isolated service. A lost restart reply
                # can resume without replaying host preparation.
                try:
                    storage=self.state.get('runtimeStorage')
                    if storage is not None and storage!=str(STATE.parent/'.vxnip-node-runtime'):
                        raise InstallError('Runtime storage differs from the original installation filesystem; state is preserved.')
                    self.gpu_setup.configure_fresh_runtime(str(Path(storage)/'containerd') if storage else '/var/lib/vxnip-nvke-containerd')
                except RuntimeError as error:
                    raise InstallError(str(error)) from None
        self.step("agent", "Installing and starting the node Agent", self.install_agent, replay_safe=True)
        print("Waiting for manager enrollment...", flush=True)
        registered = wait_for_registration(self.server, timeout=120)
        if registered:
            print("✅ Installation complete; machine enrolled: host-" + self.identity[:32], flush=True)
            print("Cluster allocation is automatic for an invited worker slot. The Agent starts on boot.", flush=True)
            self.state.pop("invitation", None)
            save(self.journal, self.state)
            self.disable_resume()
            return
        raise InstallError("Components are installed; enrollment is pending. Check journalctl -u vxnip-node-agent. The service retries when connectivity returns.")


def wait_for_registration(server, minimum_seen=0, timeout=30):
    with Activity('Waiting for a verified manager heartbeat'):
        return _wait_for_registration(server, minimum_seen, timeout)


def _wait_for_registration(server, minimum_seen=0, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if CONFIG.exists():
            config = json.loads(CONFIG.read_text())
            if not config.get("invitation"):
                context = ssl.create_default_context(cafile=str(CONFIG.parent / "ca.crt"))
                request = Request(server + "/v1/agent/status?machineID=" + config["machineID"],
                                  headers={"Authorization": "Bearer " + config["credential"]})
                try:
                    with urlopen(request, context=context, timeout=8) as response:
                        status = json.loads(response.read(65536))
                    observed = status.get("observedAt")
                    seen = datetime.datetime.fromisoformat(observed.replace("Z", "+00:00")).timestamp() if observed else 0
                    if status.get("verified") and status.get("host") == "host-" + config["machineID"][:32] and seen >= minimum_seen:
                        return True
                except HTTPError as error:
                    if error.code == 403:
                        raise InstallError("Manager rejected this identity. Check whether it was revoked; the existing configuration and allocation are preserved.") from None
                    if error.code == 404:
                        raise InstallError("Manager does not support heartbeat checks yet. Update the Agent gateway; local configuration is preserved.") from None
                except (OSError, URLError) as error:
                    if isinstance(error, ssl.SSLCertVerificationError) or isinstance(getattr(error, "reason", None), ssl.SSLCertVerificationError):
                        raise InstallError("Manager TLS verification failed. Check the clock, address and certificate; local identity is preserved.") from None
                    pass
        time.sleep(2)
    return False


def installed_node(server):
    config = json.loads(CONFIG.read_text())
    if endpoint(config.get("endpoint", ""))[0] != server or config.get("machineID") != machine_identity():
        raise InstallError("A different manager or machine identity is configured. Existing state is preserved; check the original allocation first.")
    active = subprocess.run(["systemctl", "is-active", "--quiet", "vxnip-node-agent.service"], check=False).returncode == 0
    minimum_seen = 0
    if not active:
        say("⚠️ Installed node Agent is stopped; starting it again...")
        minimum_seen = time.time() - 1
    subprocess.run(["systemctl", "enable", "--now", "vxnip-node-agent.service"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    say("Checking the local Agent and manager heartbeat...")
    if not wait_for_registration(server, minimum_seen):
        raise InstallError("Node Agent is running, but the manager has not confirmed it online. Check connectivity and rerun the same command; no reinstall is needed.")
    say("✅ Node is installed and online. Existing identity and allocation are preserved.")
    journal = STATE / 'journal.json'
    if journal.exists():
        saved = json.loads(journal.read_text())
        if saved.get('resumeEnabled'):
            subprocess.run(['systemctl', 'disable', 'vxnip-node-install-resume.service'], check=True)
            saved['resumeEnabled'] = False; save(journal, saved)


def terminal_available():
    try:
        descriptor = os.open("/dev/tty", os.O_RDWR)
        os.close(descriptor)
        return True
    except OSError:
        return False


def ask_server():
    while True:
        # A TTY is not seekable: Python's r+ BufferedRandom mode fails here.
        with open("/dev/tty", "w") as output:
            output.write("Manager address (IP/hostname; default port 19443):\n> ")
            output.flush()
        with open("/dev/tty", "r") as source:
            value = source.readline()
        if not value:
            raise InstallError("No manager address received. Run the installer in a local terminal.")
        try:
            return endpoint(value)[0]
        except (InstallError, ValueError) as error:
            say(str(error))


def ask_invitation():
    while True:
        value = getpass.getpass("Invitation code (hidden input): ").strip()
        try:
            secret, pin = invitation(value)
            return "vxnip1." + secret + "." + pin
        except InstallError as error:
            say(str(error))


def retirement_services():
    selected = []
    targets = set()
    for name in ('vxnip-node-agent.service', 'vxnip-nvke-allocation-recovery.timer', 'vxnip-nvke-allocation-recovery.service',
                 'nvke-agent.service', 'nke-agent.service', 'spire-agent.service', 'kubelet.service',
                 'vxnip-node-network.service', 'vxnip-node-install-resume.service',
                 'vxnip-ovn-portmap.service', 'vxnip-nvke-containerd.service'):
        unit = SYSTEM_UNITS / name
        if unit.exists() or unit.is_symlink():
            dropins = unit.with_name(unit.name + '.d')
            if dropins.is_symlink():
                raise InstallError('Custom retirement unit drop-ins require inspection; services are preserved.')
            for source in [unit, *dropins.glob('*.conf')]:
                if source.is_symlink() and source.resolve() == Path('/dev/null'):
                    continue
                if source.stat().st_size > 65536 or any(re.match(r'^ExecStop(?:Post)?\s*=', line.strip())
                        for line in source.read_text().splitlines()):
                    raise InstallError('Custom retirement stop hooks require inspection; services are preserved.')
            target = unit.resolve()
            if target not in targets:
                selected.append(name)
                targets.add(target)
        elif name == 'vxnip-node-agent.service' and CONFIG.exists():
            selected.append(name)  # Require the known connection's service to stop.
    return selected


def disable_retired_services():
    for name in retirement_services():
        kwargs = {} if name == 'vxnip-node-agent.service' else {'stdout': subprocess.DEVNULL}
        subprocess.run(['systemctl', 'disable', '--now', name], check=True, **kwargs)


def retired_connection_exists():
    if not RETIRED_STATE.exists():
        return False
    secure_directory(RETIRED_STATE)
    for config in RETIRED_STATE.glob('*/connection/config.json'):
        if config.is_symlink() or not config.is_file():
            continue
        secure_directory(config.parent)
        old = json.loads(config.read_text())
        if old.get('machineID') == machine_identity() and old.get('credential') and not old.get('invitation'):
            return True
    return False


def switch_manager(server=None, code=None):
    """Retire a released old connection before touching local credentials."""
    old = json.loads(CONFIG.read_text())
    if old.get('machineID') != machine_identity() or old.get('invitation'):
        raise InstallError('Original connection identity or enrollment state is invalid. Configuration is preserved.')
    preflight(check_space=False)
    retirement_services()  # Reject unknown stop hooks before remote revocation.
    saved_journal = STATE / 'journal.json'
    if saved_journal.exists():
        steps = json.loads(saved_journal.read_text()).get('steps', {})
        if any(steps.get(name) == 'started' for name in ('host', 'node')):
            raise InstallError('Original installation has unconfirmed system changes. Inspect its log; the manager was not changed.')
    # Validate the new manager's certificate before retiring a working identity.
    if server is not None:
        _, pin = invitation(code)
        _, host, port = endpoint(server)
        trust_manager(host, port, pin)
        save(STATE / 'reconnect.json', {'endpoint': server, 'code': code})
    receipt_path = STATE / 'retirement.json'
    receipt = {'schema': 1, 'connectionSHA256': hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()}
    backup = RETIRED_STATE / receipt['connectionSHA256']
    if receipt_path.exists():
        if json.loads(receipt_path.read_text()) != receipt:
            raise InstallError('Retirement receipt belongs to another connection; state is preserved.')
    else:
        context = ssl.create_default_context(cafile=str(CONFIG.parent / 'ca.crt'))
        request = Request(old['endpoint'].rstrip('/') + '/v1/agent/retire',
                          data=json.dumps({'machineID': old['machineID']}).encode(),
                          headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + old['credential']})
        try:
            with urlopen(request, context=context, timeout=20) as response:
                retired = json.loads(response.read(4096))
        except HTTPError as error:
            if error.code == 409:
                raise InstallError('The old manager has not released this allocation or still has pending tasks. Leave the cluster first, then rerun the switch command; configuration is preserved.') from None
            if error.code == 404:
                raise InstallError('Update the old manager to support identity retirement first; configuration is preserved.') from None
            raise InstallError('The old manager did not confirm identity retirement; configuration is preserved.') from None
        if retired != {'retired': True}:
            raise InstallError('The old manager did not return a valid retirement receipt; configuration is preserved.')
        # A failed local stop/archive can resume from a confirmed revocation
        # without contacting a manager that may subsequently be shut down.
        save(receipt_path, receipt)
        sync_directory(STATE)
    # Reset releases the allocation; retirement also quiesces every old boot
    # trigger. Runtime binaries/storage and NVIDIA software remain reusable.
    disable_retired_services()
    preflight(check_space=False)  # Check again after any old local task has stopped.
    receipts = AGENT_STATE
    if receipts.exists() and any('success' not in json.loads(p.read_text()) for p in receipts.glob('vxnip-task-*.json')):
        raise InstallError('Unconfirmed Agent receipts remain after retirement. Preserve local state for diagnosis.')
    secure_directory(backup)
    save(backup / 'retirement.json', receipt)
    profile_file = CONFIG.parent / 'network.json'
    if profile_file.exists():
        profile = json.loads(profile_file.read_text())
        destination = str(ipaddress.IPv4Address(profile['controlPlaneIP'])) + '/32'
        routes = json.loads(subprocess.check_output(['ip', '-j', '-4', 'route', 'show', 'exact', destination]))
        if len(routes) == 1 and routes[0].get('gateway') == profile['managerIP']:
            subprocess.run(['ip', '-4', 'route', 'del', destination, 'via', profile['managerIP'], 'dev', routes[0]['dev']], check=True)
    if receipts.exists():
        archive_private(receipts, backup / 'receipts')
    names = ['journal.json', 'invitation', 'gpu.json']
    if server is None:
        names.append('reconnect.json')
    for name in names:
        path = STATE / name
        if path.exists():
            archive_private(path, backup / name)
    # Move the active connection last: a crash before this point can retry the
    # old server's idempotent retirement; afterwards no old journal remains.
    archive_private(CONFIG.parent, backup / 'connection')
    receipt_path.unlink()
    sync_directory(STATE)
    say('✅ Original allocation released and identity retired. Private configuration is backed up; machine identity and verified downloads are preserved.')


def finish_retirement_checkpoint():
    """Finish a lost reply after the old connection was durably archived."""
    checkpoint = STATE / 'retirement.json'
    if CONFIG.exists() or not checkpoint.exists():
        return
    receipt = json.loads(checkpoint.read_text())
    digest = receipt.get('connectionSHA256', '')
    if receipt.get('schema') != 1 or not re.fullmatch('[a-f0-9]{64}', digest):
        raise InstallError('Invalid retirement checkpoint; original state is preserved.')
    backup = RETIRED_STATE / digest
    archived = backup / 'connection/config.json'
    old = json.loads(archived.read_text()) if archived.is_file() and not archived.is_symlink() else {}
    if old.get('machineID') != machine_identity() or \
            hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest() != digest or \
            not (backup / 'retirement.json').is_file() or json.loads((backup / 'retirement.json').read_text()) != receipt:
        raise InstallError('Retirement backup could not be verified; original state is preserved.')
    checkpoint.unlink()
    sync_directory(STATE)


def select_state(requested=None, retiring=False):
    if requested:
        return requested
    candidates = STATE_CANDIDATES
    records = [p for p in candidates if any((p / n).exists() for n in ('journal.json', 'reconnect.json', 'retirement.json'))]
    if len(records) > 1:
        raise InstallError('Multiple installation records found. Select the original directory with --state-dir; state is preserved.')
    if records:
        return records[0]
    if retiring or CONFIG.exists():
        return DEFAULT_STATE
    for target in candidates:
        if target.parent.is_dir() and shutil.disk_usage(target.parent).free >= 10 * 1024**3:
            return target
    raise InstallError('Node installation requires at least 10 GiB free. Use --state-dir for a root-owned directory on another disk.')


def main():
    global STATE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server")
    parser.add_argument("--invite-file", type=Path)
    parser.add_argument("--node-ip", help='Locally assigned runtime IPv4 address; independent of the SSH installation target')
    parser.add_argument('--switch-manager', action='store_true', help='After normal release, retire the old connection and enroll with a new manager')
    parser.add_argument('--retire', action='store_true', help='After normal release, retire and back up the current connection locally')
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--reuse-prepared', action='store_true', help='Verify and preserve existing isolated VXNIP/GPU preparation after normal release')
    parser.add_argument('--gpu', choices=['auto', 'off', 'required'], help='Auto-prepare NVIDIA drivers and Toolkit when a GPU is detected (default: auto)')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run the installer with sudo.")
    os.umask(0o077)
    production_state = STATE == DEFAULT_STATE
    if production_state:
        STATE = select_state(args.state_dir, args.retire)
    secure_directory(STATE)
    lock_path = Path('/run/vxnip-installer.lock') if production_state else STATE / 'lock'
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallError("Another installation is running. Wait for it to finish.") from None
        finish_retirement_checkpoint()
        if args.retire:
            if CONFIG.exists():
                switch_manager()
            else:
                if (STATE / 'journal.json').exists() or (STATE / 'reconnect.json').exists():
                    raise InstallError('No active Agent connection, but an installation record remains. Preserve it and inspect the unfinished operation before retirement.')
                if retired_connection_exists():
                    preflight(check_space=False)
                    disable_retired_services()
                say('No active Agent connection; retirement is already complete.')
            return
        saved = json.loads((STATE / "journal.json").read_text()) if (STATE / "journal.json").exists() else {}
        current = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
        reconnect = json.loads((STATE / 'reconnect.json').read_text()) if (STATE / 'reconnect.json').exists() else {}
        if reconnect and current and current.get('endpoint') != reconnect.get('endpoint') and not args.switch_manager:
            raise InstallError('Previous manager switch is incomplete. Rerun with --switch-manager; configuration and downloads are preserved.')
        switching = args.switch_manager and bool(current)
        server = args.server or (reconnect.get('endpoint') if args.switch_manager or not current else None) or (None if switching else current.get("endpoint") or saved.get("endpoint"))
        if server:
            canonical, _, _ = endpoint(server)
            if not args.server:
                say("Using saved manager: " + canonical)
        elif terminal_available():
            canonical = ask_server()
        else:
            raise InstallError("Run in a local terminal, or provide --server and --invite-file.")
        if CONFIG.exists():
            if endpoint(current.get("endpoint", ""))[0] != canonical:
                if not args.switch_manager:
                    raise InstallError("Node is connected to another manager. Release it first, then use --switch-manager; configuration is preserved.")
                if args.invite_file:
                    new_code = args.invite_file.read_text().strip()
                elif reconnect.get('endpoint') == canonical and reconnect.get('code'):
                    new_code = reconnect['code']
                elif terminal_available():
                    new_code = ask_invitation()
                else:
                    raise InstallError('Provide --server and --invite-file, or enter the new manager and invitation in a local terminal.')
                switch_manager(canonical, new_code)
                current, saved = {}, {}
                reconnect = {'endpoint': canonical, 'code': new_code}
            if not current.get("invitation"):
                if CONFIG.exists():
                    installed_node(canonical)
                    (STATE / 'reconnect.json').unlink(missing_ok=True)
                    return
        # Component storage is already allocated after a completed node step.
        # Retrying GPU/Agent setup must not demand another 10 GiB of free space.
        preflight(check_space=saved.get('steps',{}).get('node')!='complete')
        if args.invite_file:
            code = args.invite_file.read_text().strip()
        elif reconnect.get('endpoint') == canonical and reconnect.get('code'):
            code = reconnect['code']
        elif saved.get("invitation") and saved.get("pin"):
            code = "vxnip1." + saved["invitation"] + "." + saved["pin"]
            say("Saved invitation and installation journal loaded; resuming incomplete steps.")
        elif terminal_available():
            code = ask_invitation()
        else:
            raise InstallError("Enter the invitation in a terminal, or provide --invite-file.")
        while True:
            try:
                Installer(canonical, code, args.node_ip, args.reuse_prepared, args.gpu).run()
                (STATE / 'reconnect.json').unlink(missing_ok=True)
                return
            except InvitationError as error:
                if args.invite_file or not terminal_available():
                    raise
                say(str(error))
                code = ask_invitation()


if __name__ == "__main__":
    try:
        main()
    except RebootPending as error:
        print('⚠️ ' + str(error), file=sys.stderr)
        sys.exit(75)
    except InstallError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("⚠️ Installation interrupted. Downloads and installation journal are preserved.", file=sys.stderr)
        sys.exit(130)
    except socket.gaierror:
        print("Cannot resolve manager address. Check the address and DNS, then retry.", file=sys.stderr)
        sys.exit(1)
    except (ConnectionRefusedError, ConnectionResetError):
        print("Manager connection refused or interrupted. Check its address, port and service, then retry.", file=sys.stderr)
        sys.exit(1)
    except (TimeoutError, socket.timeout):
        print("Manager connection timed out. Check connectivity and address; downloads and installation state are preserved.", file=sys.stderr)
        sys.exit(1)
    except ssl.SSLCertVerificationError:
        print("Manager TLS verification failed. Check the system clock, address and certificate.", file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        # No raw network exception: it may contain addresses or credentials.
        print("Installation incomplete (" + type(error).__name__ + "). Preserve /var/lib/vxnip-installer and inspect its private log.", file=sys.stderr)
        sys.exit(1)

VXNIP_NODE_INSTALLER_PYTHON
