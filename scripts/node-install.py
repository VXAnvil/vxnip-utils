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
