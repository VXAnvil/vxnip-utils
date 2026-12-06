#!/usr/bin/python3
"""Local manager + Docker CP installer and invitation-bound worker reconciler."""
import argparse
from contextlib import contextmanager
import datetime
import fcntl
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
BASE = Path('/var/lib/vxnip-manager')
OWNER = 'vxnip.nvke.dev/manager-installation'
# A vxnip-utils commit whose install-node.sh matches install-node.sh.sha256.
NODE_INSTALLER = 'https://raw.githubusercontent.com/VXAnvil/vxnip-utils/40b6ea78b3cf7043fb679cabc64542c0b46dbd76/install-node.sh'
SYSTEM_UNITS = Path('/etc/systemd/system')
NETWORK_CONFIG = Path('/etc/vxnip/network')


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec); spec.loader.exec_module(result)
    return result


node = module('node_install', ROOT / 'scripts/node-install.py')
assets = module('runtime_assets', ROOT / 'skills/vxnip-cluster/scripts/artifacts.py')
images = module('runtime_images', ROOT / 'skills/vxnip-cluster/scripts/images.py')


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def command(args, data=None, env=None, timeout=180, check=True, cwd=None):
    result = subprocess.run(args, input=data, text=True, capture_output=True, env=env,
                            timeout=timeout, check=False, cwd=cwd)
    if check and result.returncode:
        # Callers save private diagnostics, never print kubeconfigs or payloads.
        raise RuntimeError('Command failed: ' + Path(args[0]).name + ' (exit ' + str(result.returncode) + ')')
    return result


def collection(raw, key):
    value = json.loads(raw)
    return value if isinstance(value, list) else value[key]


@contextmanager
def manager_lock(path, timeout=0):
    # This inode must survive archiving the installation directory. Otherwise
    # a concurrent reinstall could create a second, independently locked file.
    node.secure_directory(path.parent)
    target = path.with_name(path.name + '.manager.lock')
    descriptor = os.open(target, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'a') as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe manager lock; installation state is preserved.')
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError('Another manager command is running. Retry shortly.') from None
                time.sleep(0.2)
        yield lock


@contextmanager
def legacy_manager_lock(path, timeout=30, create=False):
    target = path / 'manager.lock'
    if not create and not target.exists() and not target.is_symlink():
        yield None
        return
    descriptor = os.open(target, os.O_RDWR | (os.O_CREAT if create else 0) | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'a') as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe legacy manager lock; original state is preserved.')
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError('An older manager command is running; original state is preserved.') from None
                time.sleep(0.2)
        yield lock


def archive_peer_network(manager, index):
    """Archive only the persistent peer files matching this site's layout."""
    layout = manager.path / ('peer-' + str(index) + '.env')
    name = manager.state['name'] + '-peer-' + str(index)
    config = NETWORK_CONFIG / (name + '.env')
    unit = SYSTEM_UNITS / (name + '-network.service')
    if not layout.exists():
        if config.exists() or config.is_symlink() or unit.exists() or unit.is_symlink():
            raise ValueError('Original peer layout is missing; recovery files are preserved.')
        return
    program = '/usr/local/libexec/vxnip-manager-network' + ('-control-plane-only' if index == 0 else '')
    # Validate both before moving either. A locally replaced unit or network
    # layout must never be removed just because its name resembles ours.
    if config.is_symlink() or (config.exists() and config.read_bytes() != layout.read_bytes()):
        raise ValueError('Peer network configuration changed; original files are preserved.')
    if unit.is_symlink() or (unit.exists() and
            [line.strip() for line in unit.read_text().splitlines() if line.strip().startswith('Exec')] !=
            ['ExecStart=' + program + ' --recover ' + str(config)]):
        raise ValueError('Peer recovery unit changed; original files are preserved.')
    dropins = unit.with_name(unit.name + '.d')
    if dropins.is_symlink() or (dropins.exists() and any(dropins.iterdir())):
        raise ValueError('Peer recovery has custom drop-ins; original files are preserved.')
    if not config.exists() and not unit.exists():
        return  # A previous cleanup already archived both persistent files.
    manager.logged(['bash', str(ROOT / 'scripts/configure-vxnip-manager-network.sh'), '--remove', str(layout)])
    destination = manager.path / 'retired-network'
    node.secure_directory(destination)
    for source in (config, unit):
        if source.exists():
            target = destination / source.name
            if target.exists() or target.is_symlink():
                raise ValueError('Peer archive already exists; preserve both files for diagnosis.')
            node.archive_private(source, target)
    command(['systemctl', 'daemon-reload'])


def archive_completed_site(manager):
    # Older installed CLIs locked an inode inside the state directory. Respect
    # that lock too before moving a completed installation out of their path.
    if getattr(manager, '_legacy_lock_held', False):
        return _archive_completed_site(manager)
    with legacy_manager_lock(manager.path):
        return _archive_completed_site(manager)


def _archive_completed_site(manager):
    """Make the original state path reusable only after proven full teardown."""
    state = manager.state
    lifecycle = state.get('lifecycle', {})
    if state.get('existing') or state.get('machineID') != node.machine_identity() or \
            not all(re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,30}', state.get(k, '')) for k in ('name', 'cluster')) or \
            not re.fullmatch('[a-f0-9]{32}', state.get('installationID', '')) or \
            lifecycle.get('manager', {}).get('phase') != 'complete' or lifecycle.get('cp', {}).get('phase') != 'complete' or \
            any(lifecycle.get('workers', {}).get('worker-' + str(i), {}).get('phase') != 'complete'
                for i in range(1, state['workers'] + 1)):
        raise ValueError('Site teardown is not complete on this machine; original state is preserved.')
    if state.get('siteState') != str(manager.path / 'site'):
        raise ValueError('Adopted or external site storage is not automatically archived.')
    # A stopped/unavailable Docker daemon is an error, not proof of deletion.
    for kind in ('container', 'volume', 'network'):
        args = ['docker', 'ps', '-aq'] if kind == 'container' else ['docker', kind, 'ls', '-q']
        if command([*args, '--filter', 'label=' + OWNER + '=' + state['installationID']]).stdout.strip():
            raise ValueError('Owned Docker resources remain; original state is preserved.')
    if command(['docker', 'ps', '-aq', '--filter', 'label=io.x-k8s.kind.cluster=' + state['name']]).stdout.strip():
        raise ValueError('Management container remains; original state is preserved.')
    units = ['vxnip-manager-reconcile.service'] + [
        'vxnip-nvke-' + state['name'] + '-' + suffix
        for suffix in ('api.service', 'provider.service', 'enrollment.service', 'identity-recovery.service', 'identity-recovery.timer')]
    for unit in units:
        if command(['systemctl', 'is-active', unit], check=False).stdout.strip() in ('active', 'activating', 'reloading', 'deactivating'):
            raise ValueError('Manager services are still active; original state is preserved.')
    for index in range(state['workers'] + 1):
        archive_peer_network(manager, index)
    destination = manager.path.parent / '.retired' / (manager.path.name + '-' + state['installationID'])
    node.secure_directory(destination.parent)
    if destination.exists() or destination.is_symlink():
        raise ValueError('Retirement archive already exists; original state is preserved.')
    node.archive_private(manager.path, destination)
    print('✅ Manager installation state archived: ' + str(destination), flush=True)
    print('Run the same manager installer to create a new site and new invitations.', flush=True)
    return destination


def completed_archive(path):
    """Read only: find a local completion receipt when no active state exists."""
    root = path.parent / '.retired'
    if not root.is_dir() or root.is_symlink():
        return None
    node.secure_directory(root)
    candidates = [p for p in root.glob(path.name + '-*') if not p.is_symlink() and p.is_dir()]
    for candidate in sorted(candidates, key=lambda p: p.stat().st_mtime_ns, reverse=True):
        record = candidate / 'state.json'
        if record.is_symlink() or not record.is_file():
            continue
        state = json.loads(record.read_text())
        if state.get('machineID') == node.machine_identity() and \
                state.get('siteState') == str(path / 'site') and \
                state.get('lifecycle', {}).get('manager', {}).get('phase') == 'complete' and \
                candidate.name == path.name + '-' + state.get('installationID', ''):
            return candidate
    return None


def retired_manager_entrypoint(previous):
    """A generated entry point may be replaced after its exact local teardown."""
    lines=previous.splitlines()
    if len(lines)!=2 or lines[0]!='#!/bin/sh' or not lines[1].startswith('exec '): return False
    try:args=shlex.split(lines[1][5:])
    except ValueError:return False
    if len(args)!=5 or args[0]!='/usr/bin/python3' or args[2]!='--state' or args[4]!='$@' or \
            not re.fullmatch(r'/opt/vxnip-manager/installers/[a-f0-9]{64}/scripts/manager-install.py',args[1]):
        return False
    original=Path(args[3])
    if original.parent!=BASE or original.is_symlink() or original.exists(): return False
    return completed_archive(original) is not None


def choose_networks(routes):
    existing = [ipaddress.IPv4Network(r['dst']) for r in routes if r.get('dst') not in (None, 'default') and ':' not in r['dst']]
    chosen = []
    for candidates in ([f'172.30.{n}.0/24' for n in range(96, 200)],
                       [f'10.{n}.0.0/16' for n in range(220, 200, -1)],
                       [f'10.{n}.0.0/16' for n in range(222, 239)]):
        selected = next((ipaddress.IPv4Network(c) for c in candidates
                         if not any(ipaddress.IPv4Network(c).overlaps(n) for n in [*existing, *chosen])), None)
        if selected is None:
            raise ValueError('No unused private network; supply a dedicated LAN environment')
        chosen.append(selected)
    return {'docker': str(chosen[0]), 'pod': str(chosen[1]), 'service': str(chosen[2]),
            'cp': str(chosen[0].network_address + 20)}


def container_snapshot(names):
    if not names:
        return {}
    values = json.loads(command(['docker', 'inspect', *names]).stdout)
    return {v['Name'].lstrip('/'): {'id': v['Id'], 'image': v['Image'],
            'config': hashlib.sha256(json.dumps(v['Config'], sort_keys=True).encode()).hexdigest(),
            'started': v['State']['StartedAt'], 'running': v['State']['Running']} for v in values}


def fresh_host(address, compact=False, network_mode=None):
    if os.geteuid() != 0:
        raise ValueError('Run the manager installer with sudo bash.')
    if node.ubuntu_version() < (24, 4):
        raise ValueError('New managers require Ubuntu 24.04 or newer.')
    node.preflight()
    memory = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemTotal:'))) * 1024
    required_memory = (7.4 if compact else 15) * 1024**3
    required_disk = (14 if compact else 40) * 1024**3
    if memory < required_memory or shutil.disk_usage(BASE).free < required_disk:
        raise ValueError('Compact profile requires 8 GiB RAM and 14 GiB free disk.' if compact else 'Standard profile requires 16 GiB RAM and 40 GiB free disk.')
    if not Path('/boot/config-' + os.uname().release).is_file():
        raise ValueError('Install the config file for the running Ubuntu kernel first.')
    assigned = json.loads(command(['ip', '-j', '-4', 'address', 'show']).stdout)
    if not any(a.get('local') == address for i in assigned for a in i.get('addr_info', [])):
        raise ValueError('Manager address is not assigned to a local interface.')
    ip = ipaddress.IPv4Address(address)
    if network_mode == 'tailscale' or network_mode is None and ip in ipaddress.IPv4Network('100.64.0.0/10'):
        if not any(i['ifname'] == 'tailscale0' and any(a.get('local') == address for a in i.get('addr_info', [])) for i in assigned):
            raise ValueError('Use this machine authenticated tailscale0 address.')
        status = json.loads(command(['tailscale', 'status', '--json']).stdout)
        if status.get('BackendState') != 'Running' or address not in status.get('TailscaleIPs', []):
            raise ValueError('Sign in to Tailscale on this machine before installing.')
    elif not (ip.is_private or ip in ipaddress.IPv4Network('100.64.0.0/10')) or \
            ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        raise ValueError('Use a locally assigned routable private IPv4 address.')


class Manager:
    def __init__(self, state):
        self.path = state
        self.file = state / 'state.json'
        self.state = json.loads(self.file.read_text())
        self.site = Path(self.state['siteState'])
        self.bundle = state / 'work/management-runtime'
        if self.state.get('existing'):
            self.bundle = Path((self.site / 'bundle').read_text().strip())
        self.env = dict(os.environ, PATH=str(self.bundle / 'bin') + ':/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                        KUBECONFIG=str(self.site / 'management.kubeconfig'),
                        XDG_CONFIG_HOME=str(self.site / 'nvkectl-config'), XDG_CACHE_HOME=str(self.site / 'nvkectl-cache'))

    def save(self):
        node.save(self.file, self.state)

    def check_recipe(self):
        source = ROOT.name if re.fullmatch(r'[a-f0-9]{64}', ROOT.name) else hashlib.sha256(
            (ROOT / 'scripts/manager-install.py').read_bytes() + (ROOT / 'config/manager-install-runtime.json').read_bytes()).hexdigest()
        previous = self.state.get('recipeHash')
        if previous and previous != source:
            if any(value == 'started' for value in self.state['steps'].values()) and not self.resume_initial_management_failure():
                raise ValueError('Previous installation is incomplete. Continue with the original installer version; state is preserved.')
            if self.state['steps'].get('cluster') == 'complete':
                # A subsequent installer updates its provider and bundle only.
                # It never recreates the management cluster, CP or allocations.
                self.state['providerUpgrade'] = True
                self.state['steps'].pop('controller', None)
                self.state['steps'].pop('management', None)
        self.state['recipeHash'] = source; self.save()

    def resume_initial_management_failure(self):
        """Resume recognized bootstrap failures before NVKE or allocations exist."""
        steps=self.state['steps'];previous=self.state.get('recipeHash','')
        if not re.fullmatch('[a-f0-9]{64}',previous) or steps.get('management')!='started' or \
                any(v=='started' and k!='management' for k,v in steps.items()) or \
                any(k in steps for k in ('cp-runtime','cp-agent','cluster')) or self.state.get('slots') or \
                self.state.get('existing') or self.state.get('providerUpgrade'):
            return False
        prior=ROOT.parent/previous/'config/manager-install-runtime.json'
        log=self.path/'install.log'
        if prior.is_symlink() or not prior.is_file() or not log.is_file() or \
                not (self.site/'creates-kind').is_file() or (self.site/'nvke-ready').exists() or \
                (self.path/'management-receipt.json').exists():return False
        try:
            old=json.loads(prior.read_text());new=json.loads((ROOT/'config/manager-install-runtime.json').read_text())
            if any(old.get(k)!=new.get(k) for k in ('controllerRevision','nvkeControllerRevision','nvkeControllerImage')) or \
                    not new.get('nvkeControllerImages',{}).get(self.state['arch']):return False
            text=log.read_text(errors='replace')
            missing_home=text.rstrip().endswith('/nvke/deploy/nvke-deploy.sh: line 44: HOME: unbound variable')
            image_failure=all(x in text for x in ('ERROR: failed to load image:', 'ctr: content digest sha256:',
                    'Image: "vxnip-nvke-address:'+new['nvkeControllerRevision']+'"'))
            if not missing_home and not image_failure:return False
            name=self.state['name']+'-control-plane'
            ids=command(['docker','ps','-aq','--no-trunc','--filter','label=io.x-k8s.kind.cluster='+self.state['name']]).stdout.split()
            current=json.loads(command(['docker','inspect',name]).stdout)
            if len(ids)!=1 or len(current)!=1 or ids[0]!=current[0]['Id'] or \
                    current[0]['Config']['Labels'].get('io.x-k8s.kind.cluster')!=self.state['name'] or \
                    current[0]['Config']['Labels'].get('io.x-k8s.kind.role')!='control-plane' or \
                    self.k('config','current-context').strip()!='kind-'+self.state['name']:return False
            pods=json.loads(self.k('get','pods','-A','-o','json'))['items']
            allowed={'kube-system','local-path-storage'}
            if missing_home:allowed.update(('cert-manager','capi-system','capi-kubeadm-bootstrap-system','capi-kubeadm-control-plane-system'))
            if any(p['metadata']['namespace'] not in allowed for p in pods) or \
                    json.loads(self.k('get','pvc','-A','-o','json'))['items']:return False
            capi=self.k('get','crd','clusters.cluster.x-k8s.io','--ignore-not-found','-o','name').strip()
            if capi:
                if not missing_home:return False
                for resource in ('clusters.cluster.x-k8s.io','machines.cluster.x-k8s.io'):
                    if json.loads(self.k('get',resource,'-A','-o','json'))['items']:return False
        except (KeyError,ValueError,OSError,RuntimeError,subprocess.SubprocessError):return False
        receipt={'previousRecipe':previous,'kindContainerID':ids[0],'nativeImage':new['nvkeControllerImages'][self.state['arch']],
                 'sourceRevision':new['nvkeControllerRevision'],'checkedAt':int(time.time()),
                 'failure':'missing-deploy-state-directory' if missing_home else 'native-image-import'}
        node.save(self.path/'management-image-import-recovery.json',receipt)
        self.state['managementImageImportRecovery']=receipt
        steps.pop('management');self.save()
        print('Verified known bootstrap failure before NVKE/allocation; resuming the original management initialization.',flush=True)
        return True

    def k(self, *args, data=None):
        return command([str(self.bundle / 'bin/kubectl'), '--kubeconfig', str(self.site / 'management.kubeconfig'),
                        '--request-timeout=20s', *args], data=data).stdout

    def w(self, *args, data=None):
        return command([str(self.bundle / 'bin/kubectl'), '--kubeconfig', str(self.path / 'workload.kubeconfig'),
                        '--request-timeout=20s', *args], data=data).stdout

    def nvke(self, *args):
        result = command([str(self.bundle / 'bin/nvkectl'), '--site', self.state['name'], *args], env=self.env, check=False)
        if result.returncode:
            with (self.path / 'install.log').open('a') as output:
                output.write(result.stdout + result.stderr)
            raise RuntimeError('NVKE operation failed. Private diagnostic log: ' + str(self.path / 'install.log'))
        return result.stdout

    def wait(self, label, check, seconds=600):
        with node.Activity(label):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                try:
                    value = check()
                    if value:
                        return value
                except (RuntimeError, ValueError, KeyError):
                    pass
                time.sleep(4)
            raise RuntimeError(label + ' timed out. State and logs are preserved; check sudo vxnip-manager status.')

    def logged(self, args, env=None, timeout=1200):
        with (self.path / 'install.log').open('a') as output:
            result = subprocess.run(args, env=env or self.env, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT, timeout=timeout)
        if result.returncode:
            raise RuntimeError('Step failed. Private diagnostic log: ' + str(self.path / 'install.log'))

    def phase(self, name, label, action, completed=None, replay_safe=False):
        phase = self.state['steps'].get(name)
        if phase == 'complete':
            print('✅ Already complete: ' + label, flush=True); return
        if phase == 'started' and not replay_safe:
            if completed and completed():
                self.state['steps'][name] = 'complete'; self.save(); return
            raise RuntimeError('Previous step ' + label + ' was interrupted. Preserve state and inspect the private log; system changes were not replayed.')
        self.state['steps'][name] = 'started'; self.save()
        with node.Activity(label):
            action()
            self.state['steps'][name] = 'complete'; self.save()

    def runtime(self):
        manifest = json.loads((ROOT / 'skills/vxnip-cluster/references/runtime-artifacts.json').read_text())
        asset = manifest['assets']['manager-' + self.state['arch']]
        assets.validate_asset(asset, 'manager', self.state['arch'])
        work = self.path / 'work'; work.mkdir(mode=0o700, exist_ok=True)
        destination = work / 'management-bundle'
        receipt = work / 'runtime-receipt.json'
        if destination.exists():
            if not receipt.exists() or json.loads(receipt.read_text()) != asset:
                raise ValueError('Management runtime has no matching receipt. Preserve installation state.')
            archive = work / 'manager.tar.gz'
            if archive.is_file() and node.sha256(archive) == asset['sha256']:
                archive.unlink()
            return
        archive = node.download(asset['url'], work / 'manager.tar.gz', asset['sha256'], asset['size'], label='Management runtime')
        with tempfile.TemporaryDirectory(dir=work, prefix='.unpack-') as temp:
            source = assets.unpack(archive, Path(temp), asset, manifest['sources'])
            source.rename(destination)
            node.save(receipt, asset)
        archive.unlink()  # The verified extracted runtime is the durable receipt/cache.

    def reuse_retired_runtime_cache(self, minimum_size=32*1024**2):
        """Share exact public runtime bytes with a completed local retirement."""
        work=self.path/'work';receipt=work/'runtime-receipt.json';source=work/'management-bundle'
        retired=self.path.parent/'.retired'
        if not receipt.is_file() or not source.is_dir() or not retired.is_dir() or retired.is_symlink():return
        catalog=json.loads((ROOT/'skills/vxnip-cluster/references/runtime-artifacts.json').read_text())
        asset=catalog['assets']['manager-'+self.state['arch']]
        if json.loads(receipt.read_text())!=asset:raise ValueError('Runtime cache receipt differs from its published input')
        entries=[]
        for line in (source/'SHA256SUMS').read_text().splitlines():
            sha,name=line.split(maxsplit=1);name=name.lstrip('*');relative=Path(name)
            if not re.fullmatch('[a-f0-9]{64}',sha) or relative.is_absolute() or '..' in relative.parts:
                raise ValueError('Unsafe public runtime cache manifest')
            entries.append((sha,relative))
        hashes={}
        def checksum(path):
            st=path.stat();key=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)
            if key not in hashes:hashes[key]=node.sha256(path)
            return hashes[key]
        for archive in sorted(retired.iterdir(),reverse=True):
            statefile=archive/'state.json';oldreceipt=archive/'work/runtime-receipt.json'
            if archive.is_symlink() or not statefile.is_file() or not oldreceipt.is_file():continue
            old=json.loads(statefile.read_text());lifecycle=old.get('lifecycle',{})
            if old.get('existing') or old.get('machineID')!=self.state['machineID'] or \
                    archive.name!=old.get('name','')+'-'+old.get('installationID','') or \
                    lifecycle.get('manager',{}).get('phase')!='complete' or lifecycle.get('cp',{}).get('phase')!='complete' or \
                    any(lifecycle.get('workers',{}).get('worker-'+str(i),{}).get('phase')!='complete' for i in range(1,old.get('workers',0)+1)) or \
                    json.loads(oldreceipt.read_text())!=asset:continue
            oldsource=archive/'work/management-bundle';planned=[]
            for sha,relative in entries:
                original=oldsource/relative
                if original.is_symlink() or not original.is_file():continue
                st=original.stat()
                if st.st_size<minimum_size or checksum(original)!=sha:continue
                for directory in (source,self.bundle):
                    target=directory/relative
                    if target.is_symlink() or not target.is_file():continue
                    current=target.stat()
                    if (current.st_dev,current.st_ino)==(st.st_dev,st.st_ino):continue
                    if current.st_dev!=st.st_dev or (current.st_mode,current.st_uid,current.st_gid)!=(st.st_mode,st.st_uid,st.st_gid):continue
                    if checksum(target)!=sha:raise ValueError('Current public runtime cache changed; original bytes are preserved')
                    planned.append((original,target,current))
            if not planned:continue
            shared={}
            for original,target,current in planned:
                fd,name=tempfile.mkstemp(prefix='.verified-cache-',dir=target.parent);os.close(fd);temporary=Path(name)
                try:
                    temporary.unlink();os.link(original,temporary);temporary.replace(target)
                finally:temporary.unlink(missing_ok=True)
                shared[(current.st_dev,current.st_ino)]=current.st_size
            self.state['runtimeCacheReuse']={'archive':archive.name,'linkedFiles':len(planned),'sharedBytes':sum(shared.values())};self.save()
            print('Reused checksum-verified public runtime bytes from completed retirement; original cache and private records retained.',flush=True)
            return

    def release_retired_public_images(self, reserve=20*1024**3):
        """Evict only verified, obsolete public image caches under disk pressure."""
        if shutil.disk_usage(self.path).free>=reserve:return
        retired=self.path.parent/'.retired'
        if not retired.is_dir() or retired.is_symlink():return
        current=self.path/'work/management-bundle/images.tar'
        if not current.is_file():return
        for archive in sorted(retired.iterdir()):
            record=archive/'state.json';manifest=archive/'work/management-bundle/SHA256SUMS'
            if archive.is_symlink() or not record.is_file() or not manifest.is_file():continue
            old=json.loads(record.read_text());lifecycle=old.get('lifecycle',{})
            if old.get('existing') or old.get('machineID')!=self.state['machineID'] or \
                    archive.name!=old.get('name','')+'-'+old.get('installationID','') or \
                    lifecycle.get('manager',{}).get('phase')!='complete' or lifecycle.get('cp',{}).get('phase')!='complete' or \
                    any(lifecycle.get('workers',{}).get('worker-'+str(i),{}).get('phase')!='complete' for i in range(1,old.get('workers',0)+1)):continue
            digests=[line.split()[0] for line in manifest.read_text().splitlines()
                     if len(line.split())==2 and line.split()[1].lstrip('*')=='images.tar']
            if len(digests)!=1 or not re.fullmatch('[a-f0-9]{64}',digests[0]):continue
            planned=[]
            for directory in ('management-bundle','management-runtime'):
                target=archive/'work'/directory/'images.tar'
                if not target.exists():continue
                if target.resolve()!=target or not target.is_file() or os.path.samefile(target,current) or \
                        node.sha256(target)!=digests[0]:planned=[];break
                planned.append(target)
            if not planned:continue
            # Receipts, credentials, model files and all current runtime files stay.
            node.save(archive/'public-image-cache-release.json',{'sha256':digests[0],
                      'files':[str(p.relative_to(archive)) for p in planned],'releasedAt':int(time.time())})
            for target in planned:target.unlink()
            self.state.setdefault('releasedRetiredPublicImages',[]).append(archive.name);self.save()
            print('Released verified downloadable image cache from a fully retired local site; private records retained.',flush=True)
            if shutil.disk_usage(self.path).free>=reserve:return

    def release_imported_public_images(self, reserve=20*1024**3):
        """Release verified image transport archives after durable Kind import."""
        if shutil.disk_usage(self.path).free>=reserve or any(self.state['steps'].get(k)!='complete' for k in ('images','management')):return
        source=self.path/'work/management-bundle'
        paths=[p/'images.tar' for p in (source,self.bundle)]
        if not any(p.exists() or p.is_symlink() for p in paths):return
        catalog=json.loads((ROOT/'skills/vxnip-cluster/references/runtime-artifacts.json').read_text())
        if json.loads((source.parent/'runtime-receipt.json').read_text())!=catalog['assets']['manager-'+self.state['arch']]:return
        names=(self.bundle/'images').read_text().splitlines();ids=(self.bundle/'image-ids').read_text().splitlines()
        if not 3<=len(names)<=4 or len(names)!=len(ids) or any(not re.fullmatch('sha256:[a-f0-9]{64}',v) for v in ids):return
        actual=json.loads(command(['docker','image','inspect',*names]).stdout)
        if [v['Id'] for v in actual]!=ids:return
        digests=[line.split()[0] for line in (source/'SHA256SUMS').read_text().splitlines()
                 if len(line.split())==2 and line.split()[1].lstrip('*')=='images.tar']
        if len(digests)!=1 or not re.fullmatch('[a-f0-9]{64}',digests[0]):return
        checked={}
        for path in paths:
            if not path.exists() and not path.is_symlink():continue
            if path.resolve()!=path or not path.is_file():raise ValueError('Image transport cache path changed; original bytes retained')
            st=path.stat();key=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)
            if key not in checked:checked[key]=node.sha256(path)
            if checked[key]!=digests[0]:raise ValueError('Image transport cache differs from its published checksum; original bytes retained')
        receipt={'sha256':digests[0],'imageIDs':dict(zip(names,ids)),'releasedAt':int(time.time())}
        node.save(self.path/'imported-public-image-cache-release.json',receipt)
        for path in paths:path.unlink(missing_ok=True)
        self.state['importedPublicImageCacheReleased']=receipt;self.save()
        print('Released verified image transport cache after successful import; installed images and private state retained.',flush=True)

    def release_retired_docker_images(self):
        """Remove only unused, checksum-recorded images of completed old sites."""
        usage=shutil.disk_usage(self.path);reserve=max(20*1024**3,usage.total*.18)
        if usage.free>=reserve or any(self.state['steps'].get(k)!='complete' for k in ('images','management')):return
        retired=self.path.parent/'.retired'
        if not retired.is_dir() or retired.is_symlink():return
        current=set((self.bundle/'image-ids').read_text().splitlines())
        removed=[]
        for archive in sorted(retired.iterdir()):
            record=archive/'state.json';bundle=archive/'work/management-runtime'
            if archive.is_symlink() or not record.is_file() or not (bundle/'SHA256SUMS').is_file():continue
            old=json.loads(record.read_text());lifecycle=old.get('lifecycle',{})
            if old.get('existing') or old.get('machineID')!=self.state['machineID'] or \
                    archive.name!=old.get('name','')+'-'+old.get('installationID','') or \
                    lifecycle.get('manager',{}).get('phase')!='complete' or lifecycle.get('cp',{}).get('phase')!='complete' or \
                    any(lifecycle.get('workers',{}).get('worker-'+str(i),{}).get('phase')!='complete' for i in range(1,old.get('workers',0)+1)):continue
            manifest={line.split()[1].lstrip('*'):line.split()[0] for line in (bundle/'SHA256SUMS').read_text().splitlines() if len(line.split())==2}
            if any((bundle/n).is_symlink() or not (bundle/n).is_file() or node.sha256(bundle/n)!=manifest.get(n) for n in ('images','image-ids')):continue
            names=(bundle/'images').read_text().splitlines();ids=(bundle/'image-ids').read_text().splitlines()
            if not 3<=len(names)<=4 or len(names)!=len(ids):continue
            for uid in ids:
                if uid in current or not re.fullmatch('sha256:[a-f0-9]{64}',uid):continue
                found=command(['docker','image','inspect',uid],check=False)
                if found.returncode:continue
                values=json.loads(found.stdout)
                if len(values)!=1 or values[0]['Id']!=uid or any(t not in names for t in values[0].get('RepoTags') or []):continue
                if command(['docker','ps','-aq','--filter','ancestor='+uid]).stdout.strip():continue
                # No force or global prune: Docker also rejects concurrent users.
                if command(['docker','image','rm',uid],check=False).returncode==0:
                    removed.append({'archive':archive.name,'imageID':uid})
        if removed:
            self.state.setdefault('retiredPublicDockerImagesReleased',[]).extend(removed);self.save()
            print('Released unused public images recorded by fully retired sites; all container-referenced and custom-tagged images retained.',flush=True)

    def controller(self):
        spec = json.loads((ROOT / 'config/manager-install-runtime.json').read_text())
        image = spec['controllerImage']
        if not re.fullmatch(r'ghcr.io/vxanvil/cluster-api-provider-vxnip@sha256:[0-9a-f]{64}', image):
            raise ValueError('Manager controller image must be pinned to a SHA-256 digest.')
        self.logged(['docker', 'pull', image])
        container = command(['docker', 'create', '--label', OWNER + '=' + self.state['installationID'], image]).stdout.strip()
        try:
            self.logged(['docker', 'cp', container + ':/usr/local/bin/vxnip-controller', str(self.path / 'vxnip-controller.next')])
            target = self.path / 'vxnip-controller.next'; target.chmod(0o755); target.replace(self.path / 'vxnip-controller')
        finally:
            command(['docker', 'rm', container])

    def bootstrap_management(self):
        profile = {'schema': 1, 'managerIP': self.state['address'],
                   'controlPlaneIP': self.state['networks']['cp'], 'podCIDR': self.state['networks']['pod']}
        if self.state.get('networkMode'):
            profile['networkMode'] = self.state['networkMode']
        if self.state.get('networkMode') == 'mixed':
            profile['podMTU'] = self.state['podMTU']
        node.save(self.path / 'network.json', profile)
        env = dict(self.env, VXNIP_BOOTSTRAP_TRANSPORT='agent', VXNIP_BOOTSTRAP_PROVIDER_DIR=str(ROOT),
                   VXNIP_AGENT_CONTROLLER_BINARY=str(self.path / 'vxnip-controller'),
                   VXNIP_AGENT_NETWORK_PROFILE=str(self.path / 'network.json'))
        if self.state.get('profile') == 'compact':
            env['VXNIP_MANAGEMENT_MEMORY_LIMIT'] = '4g'
        if self.state.get('existing') or self.state.get('providerUpgrade'):
            self.logged(['bash', str(ROOT / 'scripts/install-agent-manager.sh'), str(self.site),
                         str(self.path / 'vxnip-controller'), self.state['address']], env=env)
        else:
            runtime = json.loads((ROOT / 'config/manager-install-runtime.json').read_text())
            native=runtime.get('nvkeControllerImages')
            if native is not None and (not isinstance(native,dict) or set(native)!={'amd64','arm64'}):
                raise ValueError('NVKE address runtime must pin both native architectures')
            image = native[self.state['arch']] if native is not None else runtime.get('nvkeControllerImage')
            if image:
                if not re.fullmatch(r'ghcr.io/vxanvil/vxnip-utils-nvke-controller@sha256:[0-9a-f]{64}',image) or \
                        not re.fullmatch(r'[0-9a-f]{40}',runtime.get('nvkeControllerRevision','')):
                    raise ValueError('NVKE address runtime must have an immutable image and source revision')
                env['VXNIP_NVKE_CONTROLLER_IMAGE'] = image
                env['VXNIP_NVKE_CONTROLLER_REVISION'] = runtime['nvkeControllerRevision']
            self.logged(['bash', str(ROOT / 'scripts/init-nvke-management.sh'), str(self.bundle), str(self.site),
                         self.state['address'], self.state['lan'], self.state['name']], env=env, timeout=2400)
        node.save(self.path / 'management-receipt.json', {
            'controller': node.sha256(self.path / 'vxnip-controller'),
            'bundle': node.sha256(self.site / 'agent-control/node-installer.tar.gz'), 'network': profile})

    def management_complete(self):
        receipt = self.path / 'management-receipt.json'
        if not receipt.is_file():
            return False
        saved = json.loads(receipt.read_text())
        return saved.get('controller') == node.sha256(self.path / 'vxnip-controller') == node.sha256(self.site / 'agent-control/vxnip-controller') and \
            saved.get('bundle') == node.sha256(self.site / 'agent-control/node-installer.tar.gz') and \
            command(['systemctl', 'is-active', '--quiet', 'vxnip-nvke-' + self.state['name'] + '-provider.service'], check=False).returncode == 0

    def owned_docker(self, kind, name):
        result = command(['docker', kind, 'inspect', name], check=False)
        if result.returncode:
            return False
        value = json.loads(result.stdout)[0]
        labels = value.get('Config', {}).get('Labels', {}) if kind == 'container' else value.get('Labels', {})
        if labels.get(OWNER) != self.state['installationID']:
            raise ValueError('Docker resource belongs to another installation: ' + name)
        return value

    def docker_cp(self):
        cluster = self.state['cluster']; net = cluster + '-routed'; container = cluster + '-control-plane'
        volume = container + '-var'; owner = OWNER + '=' + self.state['installationID']
        if not self.owned_docker('network', net):
            command(['docker', 'network', 'create', '--label', owner, '--subnet', self.state['networks']['docker'],
                     '-o', 'com.docker.network.bridge.gateway_mode_ipv4=routed', net])
        if not self.owned_docker('volume', volume):
            command(['docker', 'volume', 'create', '--label', owner, volume])
        image = (self.bundle / 'control-plane-image').read_text().strip()
        if not self.owned_docker('container', container):
            args = ['docker', 'run', '-d', '--name', container, '--hostname', container, '--label', owner,
                    '--restart', 'unless-stopped', '--privileged', '--cgroupns', 'private', '--network', net,
                    '--ip', self.state['networks']['cp'], '--cpus', '3', '--memory',
                    '3g' if self.state.get('profile') == 'compact' else '4g', '--memory-swap',
                    '3g' if self.state.get('profile') == 'compact' else '4g',
                    '--mount', 'type=volume,source=' + volume + ',target=/var',
                    '--mount', 'type=bind,source=/lib/modules,target=/lib/modules,readonly',
                    '--mount', 'type=bind,source=/boot/config-' + os.uname().release + ',target=/boot/config-' + os.uname().release + ',readonly',
                    '--mount', 'type=bind,source=/dev/null,target=/etc/systemd/system/ssh.service,readonly',
                    '--mount', 'type=bind,source=/dev/null,target=/etc/systemd/system/ssh.socket,readonly',
                    '--tmpfs', '/run', '--tmpfs', '/tmp',
                    '-p', '0.0.0.0::6443/tcp', '-p', '0.0.0.0::15005/tcp', '-p', '0.0.0.0::6081/udp', image]
            command(args)
        self.state['cpContainer'] = container; self.save()
        self.wait('Waiting for the CP local runtime', lambda: command(['docker', 'exec', container, 'ctr', '--namespace', 'k8s.io', 'version'], check=False).returncode == 0)
        self.logged(['docker', 'exec', container, 'bash', '-ec', '''set -o pipefail
if [[ ! -f /var/lib/vxnip-images-imported ]]; then
 for archive in /usr/lib/nvke/k8s-matrix/v1.36.3/*/*.tgz /usr/lib/nvke/cni-ovn/2.4.2/*.tgz; do
  test -f "$archive"; gzip -dc "$archive" | ctr --namespace k8s.io images import --all-platforms -
 done
 touch /var/lib/vxnip-images-imported
fi
if [[ -f /etc/sudoers.d/vxnip ]]; then
 grep -Fx 'vxnip ALL=(root) NOPASSWD: /usr/local/sbin/vxnip-kubeadm ""' /etc/sudoers.d/vxnip
 rm /etc/sudoers.d/vxnip
fi
test -z "$(ss -H -ltn 'sport = :22')"
'''], timeout=900)
        self.wait('Waiting for CP system initialization', lambda: 'status: done' in command(['docker', 'exec', container, 'cloud-init', 'status'], check=False).stdout)

    def issue(self, slot, machine_id=None, node_ip=None):
        previous = self.state['slots'].get(slot)
        if previous and previous.get('disabled'):
            raise ValueError('Worker slot was removed; its departure record is retained. Issuing an invitation cannot reactivate it.')
        if previous and previous.get('host'):
            raise ValueError('This worker slot is already bound. Preserve its identity and manage the existing node.')
        if previous:
            record = json.loads(self.k('get', 'secret', previous['secret'], '--ignore-not-found', '-o', 'json') or 'null')
            if record and record.get('data', {}).get('machineID'):
                raise ValueError('Invitation has been claimed. Wait for installation or inspect that machine; its identity is preserved.')
            if record:
                # Expire using the version we observed. A concurrent first
                # claim wins the CAS and prevents invitation replacement.
                import base64
                record.setdefault('data', {})['expires'] = base64.b64encode(
                    (now() - datetime.timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ').encode()).decode()
                self.k('replace', '-f', '-', data=json.dumps(record))
        token = secrets.token_hex(32)
        name = 'vxnip-invite-' + hashlib.sha256(token.encode()).hexdigest()[:40]
        expires = (now() + datetime.timedelta(minutes=15)).strftime('%Y-%m-%dT%H:%M:%SZ')
        data = {'expires': expires}
        if machine_id:
            data['machineID'] = machine_id
        self.k('create', '-f', '-', data=json.dumps({'apiVersion': 'v1', 'kind': 'Secret',
               'metadata': {'name': name, 'namespace': 'default', 'labels': {OWNER: self.state['installationID']}}, 'stringData': data}))
        ca = self.site / 'agent-control/ca.crt'
        pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca.read_text())).hexdigest()
        self.state['slots'][slot] = {'secret': name, 'code': 'vxnip1.' + token + '.' + pin, 'expires': expires}
        self.save()
        return {'endpoint': 'https://' + self.state['address'] + ':19443', 'machineID': machine_id,
                'nodeIP': node_ip, 'invitation': token}

    def enroll_cp(self):
        container = self.state['cpContainer']
        machine = command(['docker', 'exec', container, 'python3', '-c',
                           'import hashlib,pathlib;print(hashlib.sha256(("vxnip:"+pathlib.Path("/etc/machine-id").read_text().strip()).encode()).hexdigest())']).stdout.strip()
        host = 'host-' + machine[:32]
        existing = command(['docker', 'exec', container, 'test', '-f', '/etc/vxnip-agent/config.json'], check=False).returncode == 0
        if not existing:
            config = self.issue('control-plane', machine, self.state['networks']['cp'])
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w') as archive:
                for path in ['scripts/install-node-agent.sh', 'scripts/vxnip-node-agent.py', 'scripts/vxnip-kubeadm', 'internal/discovery/probe.py']:
                    archive.add(ROOT / path, arcname=path)
                for path, content in {'invitation/config.json': json.dumps(config).encode(),
                                      'invitation/ca.crt': (self.site / 'agent-control/ca.crt').read_bytes()}.items():
                    info = tarfile.TarInfo(path); info.mode = 0o600; info.size = len(content); archive.addfile(info, io.BytesIO(content))
            command(['docker', 'exec', container, 'mkdir', '-p', '/opt/vxnip-agent-source'])
            result = subprocess.run(['docker', 'exec', '-i', container, 'tar', '-xf', '-', '-C', '/opt/vxnip-agent-source'], input=data.getvalue(), capture_output=True)
            if result.returncode:
                raise RuntimeError('Failed to stage CP Agent files locally.')
            self.logged(['docker', 'exec', container, 'bash', '-ec',
                         'install -m 0755 /opt/vxnip-agent-source/scripts/vxnip-kubeadm /usr/local/sbin/vxnip-kubeadm; bash /opt/vxnip-agent-source/scripts/install-node-agent.sh /opt/vxnip-agent-source/invitation; rm -rf /opt/vxnip-agent-source/invitation'])
        else:
            check = command(['docker', 'exec', container, 'python3', '-c',
                             'import json,pathlib;v=json.loads(pathlib.Path("/etc/vxnip-agent/config.json").read_text());print(json.dumps({k:v[k] for k in ["endpoint","machineID"]}))']).stdout
            if json.loads(check) != {'endpoint': 'https://' + self.state['address'] + ':19443', 'machineID': machine}:
                raise ValueError('CP is connected to another manager; its configuration is preserved.')
            self.logged(['docker', 'exec', container, 'systemctl', 'enable', '--now', 'vxnip-node-agent.service'])
        self.wait('Waiting for CP enrollment', lambda: self.verified_host(host))
        self.state['cpHost'] = host
        self.state['slots']['control-plane'] = {'host': host}; self.save()

    def verified_host(self, name):
        self._observed_host = None
        host = json.loads(self.k('get', 'vxniphost', name, '--ignore-not-found', '-o', 'json') or 'null')
        if not host or host['spec'].get('connectionMode') != 'Agent' or host['spec'].get('sshTarget'):
            return None
        observed = host.get('status', {}).get('observedAt')
        if not observed or datetime.datetime.fromisoformat(observed.replace('Z', '+00:00')) < now() - datetime.timedelta(minutes=2):
            return None
        self._observed_host = host
        return host if host.get('status', {}).get('discoveryReady') else None

    def create_cluster(self):
        cluster = self.state['cluster']
        request = {'name': cluster, 'controlPlaneKubernetesVersion': '1.36.3', 'cniPlugin': 'ovn-kubernetes',
                   'etcdEncrypted': False, 'network': {'podCIDR': self.state['networks']['pod'], 'serviceCIDR': self.state['networks']['service']},
                   'controlPlaneConfig': {'desiredCount': 1, 'systemReservedMemory': '1Gi', 'provisioningMonitorDisabled': True,
                       'infra': {'machineTemplate': {'apiVersion': 'infrastructure.cluster.x-k8s.io/v1alpha1',
                       'kind': 'VXNIPMachineTemplate', 'spec': {'template': {'spec': {'hostRef': self.state['cpHost'], 'bootstrapMode': 'NVKE'}}}}}},
                   'infra': {'cluster': {'apiVersion': 'infrastructure.cluster.x-k8s.io/v1alpha1', 'kind': 'VXNIPCluster',
                       'metadata': {'name': cluster}, 'spec': {'controlPlaneEndpoint': {'host': self.state['networks']['cp'], 'port': 6443}}}}}
        path = self.path / 'cluster-request.json'
        matches = [c for c in collection(self.nvke('get', 'clusters', '-o', 'json'), 'clusters') if c['name'] == cluster]
        if matches:
            if not path.exists() or json.loads(path.read_text()) != request:
                raise ValueError('Cluster name is used by another request; the existing cluster is preserved.')
        else:
            node.save(path, request)
            self.nvke('create', 'cluster', '-f', str(path))
        self.wait('Waiting for the workload API', lambda: self.workload_api(), seconds=900)
        self.configure_ovn()
        self.wait('Waiting for workload CP readiness', lambda: self.cp_ready(), seconds=600)

    def workload_api(self):
        self.nvke('get', 'kubeconfig', self.state['cluster'], '--output-file', str(self.path / 'workload.kubeconfig'))
        path = self.path / 'workload.kubeconfig'; path.chmod(0o600)
        expected = 'https://' + self.state['networks']['cp'] + ':6443'
        if self.w('config', 'view', '--minify', '-o', 'jsonpath={.clusters[0].cluster.server}') != expected:
            raise ValueError('Workload API address does not match this installation.')
        return self.w('get', '--raw=/readyz') == 'ok'

    def configure_ovn(self):
        mtu = int(json.loads(command(['ip', '-j', 'link', 'show', 'dev', self.state['interface']]).stdout)[0]['mtu']) - 100
        if self.state.get('networkMode') == 'mixed':
            if mtu < self.state['podMTU']:
                raise ValueError('Manager route MTU cannot carry the selected Pod MTU; preserve state and inspect the network.')
            mtu = self.state['podMTU']
        self.logged(['bash', str(ROOT / 'scripts/configure-nvke-baremetal-ovn.sh'), '--apply',
                     str(self.path / 'workload.kubeconfig'), 'https://' + self.state['networks']['cp'] + ':6443'],
                    env=dict(self.env, OVN_MTU=str(mtu)))

    def cp_ready(self):
        nodes = json.loads(self.w('get', 'nodes', '-o', 'json'))['items']
        return any('node-role.kubernetes.io/control-plane' in n['metadata'].get('labels', {}) and
                   any(c['type'] == 'Ready' and c['status'] == 'True' for c in n['status'].get('conditions', [])) and
                   all(c['status']=='False' for c in n['status'].get('conditions',[]) if c['type'] in ('DiskPressure','MemoryPressure','PIDPressure')) for n in nodes)

    def network_peer(self, index, address, rule_version=None):
        path = self.path / ('peer-' + str(index) + '.env')
        values = {'CLUSTER': self.state['name'] + '-peer-' + str(index), 'CP_IP': self.state['networks']['cp'],
                  'MANAGER_IP': self.state['address'], 'WORKER_IP': address, 'TRANSPORT': 'agent'}
        slot = 'worker-' + str(index) if index else 'control-plane'
        version = rule_version or self.state['slots'].get(slot, {}).get('networkRulesVersion') or self.state.get('networkRulesVersion')
        if version:
            values['NETWORK_RULES_VERSION'] = str(version)
        mode = self.state.get('networkMode') or ('tailscale' if ipaddress.IPv4Address(
            self.state['address']) in ipaddress.IPv4Network('100.64.0.0/10') else 'lan')
        if self.state.get('networkMode'):
            values['NETWORK_MODE'] = mode
        if mode == 'tailscale':
            values['NETWORK_MODE'] = 'tailscale'
            if index == 0:
                if 'tailscaleCPRouteOwned' not in self.state:
                    prefs = json.loads(command(['tailscale', 'debug', 'prefs']).stdout)
                    self.state['tailscaleCPRouteOwned'] = self.state['networks']['cp'] + '/32' not in (prefs.get('AdvertiseRoutes') or [])
                    self.save()
                values['TAILSCALE_CP_ROUTE_OWNED'] = '1' if self.state['tailscaleCPRouteOwned'] else '0'
        content = ''.join(key + '=' + shlex.quote(value) + '\n' for key, value in values.items())
        if path.exists() and path.read_text() != content:
            raise ValueError('Worker slot network address changed. Check the original allocation first.')
        node.atomic(path, content.encode())
        self.logged(['bash', str(ROOT / 'scripts/configure-vxnip-manager-network.sh'), '--install', str(path)])

    def reconcile(self):
        if self.state.get('reconcilePaused') or self.state.get('lifecycle', {}).get('cp'):
            return
        if 'cluster' not in self.state['steps'] or self.state['steps']['cluster'] != 'complete':
            return
        clusters = collection(self.nvke('get', 'clusters', '-o', 'json'), 'clusters')
        cluster_id = next(c['id'] for c in clusters if c['name'] == self.state['cluster'])
        pools = collection(self.nvke('get', 'nodepools', '--cluster', self.state['cluster'], '-o', 'json'), 'nodePools')
        for index in range(1, self.state['workers'] + 1):
            slot = 'worker-' + str(index); record = self.state['slots'].get(slot)
            if not record or record.get('disabled'):
                continue
            if not record.get('host'):
                invitation = json.loads(self.k('get', 'secret', record['secret'], '--ignore-not-found', '-o', 'json') or 'null')
                encoded = invitation.get('data', {}).get('machineID') if invitation else None
                if not encoded:
                    continue
                import base64
                machine = base64.b64decode(encoded).decode()
                if not re.fullmatch(r'[0-9a-f]{64}', machine):
                    raise ValueError('Invitation is bound to an invalid machine identity.')
                host_name = 'host-' + machine[:32]
            else:
                host_name = record['host']
            host = self.verified_host(host_name)
            if record.get('host'):
                raw_host = host or getattr(self,'_observed_host',None)
                active_recovery = self.state.get('addressRecoveries',{}).get(slot,{}).get('phase') not in (None,'complete')
                if raw_host and (active_recovery or raw_host.get('status',{}).get('reportedNodeIP') not in (None,raw_host['spec'].get('nodeIP'))):
                    pending = self.state.setdefault('addressPendingSlots',{})
                    if pending.get(slot) != raw_host['status'].get('reportedNodeIP'):
                        pending[slot] = raw_host['status'].get('reportedNodeIP'); self.save()
                    recovery = module('manager_address_recovery', ROOT/'scripts/manager-address-recovery.py')
                    runtime = SimpleNamespace(command=command, NETWORK_CONFIG=NETWORK_CONFIG, SYSTEM_UNITS=SYSTEM_UNITS)
                    coordinator = recovery.Recovery(self,raw_host,index,node,runtime)
                    try:
                        handled = coordinator.step()
                    except (RuntimeError,ValueError) as error:
                        coordinator.message(str(error))
                        continue
                    if handled: continue
                if self.state.get('addressPendingSlots',{}).pop(slot,None) is not None: self.save()
            if host is None:
                continue
            if any(r.get('host') == host_name for name, r in self.state['slots'].items() if name != slot):
                raise ValueError('A machine cannot be bound to two worker slots.')
            if host.get('status', {}).get('claim') and not record.get('host'):
                raise ValueError('Newly enrolled machine has another allocation; the original allocation is preserved.')
            claim = host.get('status', {}).get('claim')
            if claim and not claim.get('name', '').startswith(self.state['cluster'] + '-'):
                raise ValueError('Worker slot is allocated to another cluster; the original allocation is preserved.')
            if record.get('adopted'):
                continue
            self.network_peer(index, host['spec']['nodeIP'])
            record['host'] = host_name; record.pop('code', None); self.save()
            path = self.path / (slot + '.json')
            request = {'clusterID': cluster_id, 'name': slot, 'nodeNamePrefix': 'worker' + str(index),
                       'desiredNodeCount': 1, 'systemReservedMemory': '512Mi', 'kubeReservedMemory': '256Mi',
                       'nodeLabels': {'vxnip.nvke.dev/gateway': 'local'}, 'autoModeDisabled': True, 'provisioningMonitorDisabled': True,
                       'infra': {'machineTemplate': {'apiVersion': 'infrastructure.cluster.x-k8s.io/v1alpha1',
                           'kind': 'VXNIPMachineTemplate', 'spec': {'template': {'spec': {'hostRef': host_name, 'bootstrapMode': 'NVKE'}}}}}}
            matches = [p for p in pools if p['name'] == slot]
            if not matches:
                node.save(path, request)
                self.nvke('create', 'nodepool', '-f', str(path))
            elif not path.exists() or json.loads(path.read_text()) != request:
                raise ValueError('Worker pool exists with a different request; it is preserved.')
            self.clear_installer_taint(host)
            if self.state.get('gpuWorkers') and host.get('status', {}).get('hardware', {}).get('nvidia', {}).get('gpus'):
                self.ensure_gpu(host)

    def ensure_gpu(self, host):
        claim = host.get('status', {}).get('claim')
        if not claim:
            return
        gpu = module('manager_gpu', ROOT / 'skills/vxnip-cluster/scripts/gpu.py')
        nodes = json.loads(self.w('get', 'nodes', '-o', 'json'))['items']
        selected = next((n for n in nodes if n['spec'].get('providerID') == 'vxnip://' + claim['uid']), None)
        if not selected:
            return
        if selected['metadata'].get('labels', {}).get(gpu.SITE_LABEL) not in (None, self.state['name']):
            raise ValueError('GPU node belongs to another site; the original label is preserved.')
        if selected['metadata'].get('labels', {}).get(gpu.SITE_LABEL) != self.state['name']:
            self.w('label', 'node', selected['metadata']['name'], gpu.SITE_LABEL + '=' + self.state['name'], 'nvidia.com/gpu.present=true')
        plan = {'site': self.state['name']}
        objects = [{'apiVersion': 'node.k8s.io/v1', 'kind': 'RuntimeClass', 'metadata': gpu.metadata(plan, 'nvidia'), 'handler': 'nvidia'},
                   gpu.plugin_manifest(plan, Path('/var/run'))]
        for volume in objects[1]['spec']['template']['spec']['volumes']:
            if volume['name'] == 'cdi-root':
                volume['hostPath']['type'] = 'DirectoryOrCreate'
        for obj in objects:
            namespace = ['-n', obj['metadata']['namespace']] if obj['metadata'].get('namespace') else []
            current = json.loads(self.w(*namespace, 'get', obj['kind'], obj['metadata']['name'], '--ignore-not-found', '-o', 'json') or 'null')
            if current:
                if current['metadata'].get('annotations', {}).get('vxnip.nvke.dev/plan') != gpu.identity(plan):
                    raise ValueError('GPU resources belong to another installation; they were not overwritten.')
            else:
                self.w('create', '-f', '-', data=json.dumps(obj))

    def clear_installer_taint(self, host):
        claim = host.get('status', {}).get('claim')
        if not claim:
            return
        for n in json.loads(self.w('get', 'nodes', '-o', 'json'))['items']:
            if n['spec'].get('providerID') != 'vxnip://' + claim['uid']:
                continue
            taints = n['spec'].get('taints', [])
            remaining = [t for t in taints if not (t.get('key') == 'vxnip.nvke.dev/experiment' and t.get('value') == 'true')]
            if remaining != taints:
                patch = [{'op': 'test', 'path': '/metadata/uid', 'value': n['metadata']['uid']},
                         {'op': 'test', 'path': '/spec/taints', 'value': taints}, {'op': 'replace', 'path': '/spec/taints', 'value': remaining}]
                self.w('patch', 'node', n['metadata']['name'], '--type=json', '-p', json.dumps(patch))

    def status(self):
        expected = sum(not self.state['slots'].get('worker-' + str(i), {}).get('disabled', False)
                       for i in range(1, self.state['workers'] + 1))
        result = {'manager': self.state['address'], 'cluster': self.state['cluster'], 'steps': self.state['steps'],
                  'expectedWorkers': expected, 'slots': {k: {'host': v.get('host'), 'expires': v.get('expires'), 'disabled': v.get('disabled', False)} for k, v in self.state['slots'].items()},
                  'lifecycle': self.state.get('lifecycle', {}), 'reconcilePaused': self.state.get('reconcilePaused', False),
                  'addressRecoveries': {slot:{k:v for k,v in record.items() if k in ('id','fromIP','toIP','phase','completedAt')}
                                        for slot,record in self.state.get('addressRecoveries',{}).items()},
                  'addressRecoveryMessages': self.state.get('addressRecoveryMessages',{}),
                  'addressPendingSlots': self.state.get('addressPendingSlots',{}),
                  'workloadKubeconfig': str(self.path / 'workload.kubeconfig')}
        if (self.path / 'workload.kubeconfig').exists() and not self.state.get('lifecycle', {}).get('cp'):
            nodes = json.loads(self.w('get', 'nodes', '-o', 'json'))['items']
            result['nodes'] = [{'name': n['metadata']['name'], 'uid': n['metadata']['uid'], 'providerID': n['spec'].get('providerID'),
                               'ready': any(c['type'] == 'Ready' and c['status'] == 'True' for c in n['status'].get('conditions', []))} for n in nodes]
            pending = any(not self.state['slots'].get(slot,{}).get('disabled') for slot in result['addressPendingSlots']) or any(
                r['phase'] not in ('complete','cancelled') and not self.state['slots'].get(slot,{}).get('disabled')
                for slot,r in self.state.get('addressRecoveries',{}).items())
            result['ready'] = not pending and len(nodes) == expected + 1 and all(n['ready'] for n in result['nodes'])
        else:
            result['ready'] = False
        return result

    def service(self, start=True):
        program = '/usr/local/sbin/vxnip-manager'
        wrapper = '#!/bin/sh\nexec /usr/bin/python3 ' + shlex.quote(str(ROOT / 'scripts/manager-install.py')) + ' --state ' + shlex.quote(str(self.path)) + ' "$@"\n'
        if Path(program).exists():
            previous = Path(program).read_text()
            if '/scripts/manager-install.py' not in previous or ('--state ' + shlex.quote(str(self.path))) not in previous:
                if not retired_manager_entrypoint(previous):
                    raise ValueError('Another manager command exists; its configuration was not overwritten.')
                directory=self.path/'retired-entrypoints';node.secure_directory(directory)
                node.archive_private(Path(program),directory/'vxnip-manager')
        node.atomic(Path(program), wrapper.encode(), 0o755)
        for name, kubeconfig in [('vxnip-kubectl', self.path / 'workload.kubeconfig'),
                                 ('vxnip-mgmt-kubectl', self.site / 'management.kubeconfig')]:
            target = Path('/usr/local/sbin') / name
            if target.exists() and '# Generated by VXNIP manager installer' not in target.read_text():
                raise ValueError('An existing command was not overwritten: ' + name)
            content = '#!/bin/sh\n# Generated by VXNIP manager installer\nexec ' + shlex.join(
                [str(self.bundle / 'bin/kubectl'), '--kubeconfig', str(kubeconfig)]) + ' "$@"\n'
            node.atomic(target, content.encode(), 0o755)
        unit = Path('/etc/systemd/system/vxnip-manager-reconcile.service')
        node.atomic(unit, ('''[Unit]
Description=Allocate only invitation-bound VXNIP worker slots
Wants=network-online.target
After=network-online.target docker.service
[Service]
ExecStart=/usr/local/sbin/vxnip-manager reconcile
Restart=on-failure
RestartSec=5
UMask=0077
[Install]
WantedBy=multi-user.target
''').encode(), 0o644)
        command(['systemctl', 'daemon-reload'])
        if start:
            # enable --now leaves an already-running old Python recipe in memory.
            # Explicit installation holds the site lock, so replace that process
            # before it can reconcile again using an obsolete coordinator.
            command(['systemctl', 'enable', unit.name])
            command(['systemctl', 'restart', unit.name])

    def install(self):
        if self.state.get('lifecycle', {}).get('cp') or self.state.get('lifecycle', {}).get('manager'):
            raise ValueError('Site teardown has started. Continue the original removal command; the installer will not recreate deleted clusters.')
        self.phase('dependencies', 'Preparing manager dependencies', lambda: self.logged(['bash', str(ROOT / 'skills/vxnip-cluster/scripts/prerequisites.sh'), 'manager']), replay_safe=True)
        self.phase('runtime', 'Downloading and verifying the management runtime', self.runtime, replay_safe=True)
        with node.Activity('Reusing verified public runtime cache'):
            self.reuse_retired_runtime_cache()
            self.release_retired_public_images()
        self.phase('images', 'Loading verified images', lambda: images.prepare(self.path / 'work/management-bundle', self.bundle, self.state['arch']),
                   completed=lambda: self.bundle.exists() and command(['sha256sum', '--quiet', '-c', 'SHA256SUMS'], env=self.env, check=False, cwd=self.bundle).returncode == 0)
        self.phase('controller', 'Installing the pinned Agent controller', self.controller, replay_safe=True)
        self.phase('management', 'Starting the manager without SSH', self.bootstrap_management, completed=self.management_complete)
        with node.Activity('Checking verified image cache storage'):
            self.release_imported_public_images()
            self.release_retired_docker_images()
        self.phase('cp-runtime', 'Creating the local workload CP', self.docker_cp, replay_safe=True)
        mode = self.state.get('networkMode') or ('tailscale' if ipaddress.IPv4Address(
            self.state['address']) in ipaddress.IPv4Network('100.64.0.0/10') else 'lan')
        if mode == 'tailscale':
            self.phase('cp-network', 'Advertising the workload CP route through Tailscale', lambda: self.network_peer(0, ''), replay_safe=True)
            print('Tailscale: approve ' + self.state['networks']['cp'] + '/32 for this manager in the admin console before installing workers.', flush=True)
        self.phase('cp-agent', 'Enrolling the CP Agent', self.enroll_cp, replay_safe=True)
        self.phase('cluster', 'Creating the workload control plane', self.create_cluster, replay_safe=True)
        # Completed cluster creation also needs the current address-aware CNI template on upgrade.
        with node.Activity('Checking the worker network configuration'):
            self.configure_ovn()
        self.wait('Checking workload CP health', self.cp_ready)
        self.service()
        if container_snapshot(list(self.state.get('protectedContainers', {}))) != self.state.get('protectedContainers', {}):
            raise ValueError('Preserved container identity or state changed. Preserve the installation for diagnosis.')
        for i in range(1, self.state['workers'] + 1):
            slot = 'worker-' + str(i)
            if slot not in self.state['slots']:
                self.issue(slot)
        print('✅ A is ready: manager and workload CP are healthy. Install workers to enroll them.', flush=True)
        expected = (ROOT / 'install-node.sh.sha256').read_text().split()[0]
        print("Worker installation command: curl --proto '=https' --proto-redir '=https' -fsSL " + NODE_INSTALLER +
              " -o install-node.sh && echo '" + expected + "  install-node.sh' | sha256sum -c - && sudo bash install-node.sh", flush=True)
        print('Manager address: https://' + self.state['address'] + ':19443', flush=True)
        if self.state.get('networkMode') == 'mixed':
            print('Mixed network: users provide routes/firewall access between all selected node addresses and to ' +
                  self.state['networks']['cp'] + ':6443 (workload API) and ' + self.state['address'] +
                  ':30441 (SPIRE). No VPN preferences or user routes are changed.', flush=True)
        for slot, record in self.state['slots'].items():
            if slot != 'control-plane' and record.get('code'):
                print(slot + ' invitation: ' + record['code'], flush=True)
        print('Status: sudo vxnip-manager status; replace an unused invitation: sudo vxnip-manager invite worker-1', flush=True)


def initialize(args):
    node.secure_directory(BASE)
    if args.existing_state:
        upgrade = module('manager_upgrade', ROOT / 'scripts/manager-upgrade.py')
        return upgrade.discover(args, BASE, node, command)
    path = args.state or BASE / args.name
    node.secure_directory(path)
    if (path / 'state.json').exists():
        old = json.loads((path / 'state.json').read_text())
        if old.get('lifecycle', {}).get('manager', {}).get('phase') == 'complete':
            # Compatibility with completed removals made by older installers.
            archive_completed_site(Manager(path))
            node.secure_directory(path)
        elif (args.address and args.address != old['address']) or (args.cluster and args.cluster != old['cluster']) or \
                (args.workers is not None and args.workers != old['workers']) or (args.profile and args.profile != old.get('profile', 'standard')) or \
                (getattr(args, 'network_mode', None) and args.network_mode != old.get('networkMode',
                    'tailscale' if ipaddress.IPv4Address(old['address']) in ipaddress.IPv4Network('100.64.0.0/10') else 'lan')) or \
                (getattr(args, 'pod_mtu', None) is not None and args.pod_mtu != old.get('podMTU')):
            raise ValueError('Arguments do not match the existing installation; the cluster is unchanged.')
        else:
            return path
    route = json.loads(command(['ip', '-j', '-4', 'route', 'get', '1.1.1.1']).stdout)[0]
    address = args.address or route['prefsrc']
    memory = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemTotal:'))) * 1024
    profile = args.profile or ('standard' if memory >= 15*1024**3 and shutil.disk_usage(BASE).free >= 40*1024**3 else 'compact')
    network_mode = getattr(args, 'network_mode', None) or 'mixed'
    if getattr(args, 'pod_mtu', None) is not None and (network_mode != 'mixed' or not 576 <= args.pod_mtu <= 8900):
        raise ValueError('--pod-mtu requires mixed mode and an IPv4 Pod MTU between 576 and 8900.')
    fresh_host(address, compact=profile == 'compact', network_mode=network_mode)
    # A fresh Ubuntu host has no Docker executable yet. Inspect existing
    # containers only when Docker is installed; dependencies installs it later.
    # An installed but unavailable daemon is an error, not an empty host.
    existing = command(['docker', 'ps', '-a', '--format', '{{.Names}}']).stdout.splitlines() if shutil.which('docker') else []
    if set(existing) != set(args.preserve_container):
        raise ValueError('Manager has containers outside the explicit preserve list. Check --preserve-container; existing resources are unchanged.')
    protected = container_snapshot(existing)
    routes = json.loads(command(['ip', '-j', '-4', 'route', 'show', 'table', 'main']).stdout)
    interface = next(i for i in json.loads(command(['ip', '-j', '-4', 'address', 'show']).stdout)
                     if any(a.get('local') == address for a in i.get('addr_info', [])))
    entry = next(a for a in interface['addr_info'] if a.get('local') == address)
    lan = str(ipaddress.IPv4Interface(address + '/' + str(entry['prefixlen'])).network)
    if ipaddress.IPv4Address(address) in ipaddress.IPv4Network('100.64.0.0/10'):
        lan = '100.64.0.0/10'
    data = {'schema': 1, 'name': args.name, 'cluster': args.cluster or args.name.replace('vxnip-', 'vxnip-w-', 1),
            'address': address, 'interface': interface['ifname'], 'lan': lan, 'arch': node.architecture(),
            'installationID': secrets.token_hex(16), 'workers': args.workers or 1, 'slots': {}, 'steps': {},
            'profile': profile, 'networkMode': network_mode, 'networkRulesVersion': 2,
            'protectedContainers': protected, 'gpuWorkers': args.gpu_workers is not False,
            'siteState': str(path / 'site'), 'networks': choose_networks(routes), 'machineID': node.machine_identity()}
    if network_mode == 'mixed':
        data['podMTU'] = getattr(args, 'pod_mtu', None) or 1180
    node.save(path / 'state.json', data)
    return path


def manager_action(manager, args):
    if args.action == 'install':
        if args.gpu_workers is not None and manager.state.get('gpuWorkers') != args.gpu_workers:
            manager.state['gpuWorkers'] = args.gpu_workers; manager.save()
        manager.check_recipe()
        manager.install()
    elif args.action == 'status':
        print(json.dumps(manager.status(), ensure_ascii=False, indent=2))
    elif args.action == 'invite':
        if manager.state.get('reconcilePaused') or manager.state.get('lifecycle', {}).get('cp'):
            raise ValueError('Site teardown is pending or complete. Resolve the original removal operation first.')
        if args.slot not in ['worker-' + str(i) for i in range(1, manager.state['workers'] + 1)]:
            raise ValueError('Unknown worker slot.')
        manager.issue(args.slot)
        print('Manager: https://' + manager.state['address'] + ':19443\nInvitation: ' + manager.state['slots'][args.slot]['code'])
    else:
        removal = module('manager_remove', ROOT / 'scripts/manager-remove.py')
        removal.execute(manager, {'remove-worker': 'worker', 'delete-cp': 'cp', 'delete-manager': 'manager'}[args.action],
                        args.slot, args.timeout, args.yes, args.dry_run)


def reconcile_manager(path, lock):
    generation = None
    fcntl.flock(lock, fcntl.LOCK_UN)
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not (path / 'state.json').exists():
                return
            with legacy_manager_lock(path, timeout=0):
                manager = Manager(path)
                if manager.state['machineID'] != node.machine_identity():
                    raise ValueError('Manager state belongs to another machine.')
                current = manager.state['installationID']
                if generation is not None and current != generation:
                    return  # A stale process must not adopt a reinstalled site.
                generation = current
                manager.reconcile()
        except (RuntimeError, ValueError, BlockingIOError) as error:
            print(str(error), flush=True)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path)
    parser.add_argument('--name', default='vxnip-site')
    parser.add_argument('--cluster')
    parser.add_argument('--address')
    parser.add_argument('--workers', type=int)
    parser.add_argument('--profile', choices=['standard', 'compact'])
    parser.add_argument('--preserve-container', action='append', default=[])
    parser.add_argument('--network-mode', choices=['lan', 'tailscale', 'mixed'],
                        help='New sites default to mixed (user-provided routes/VPN); lan/tailscale opt in to scoped route setup')
    parser.add_argument('--pod-mtu', type=int, help='New mixed sites: OVN Pod MTU (default 1180); every path needs 100 bytes more')
    parser.add_argument('--gpu-workers', dest='gpu_workers', action='store_true', default=None, help='Automatically expose detected GPU Workers (default for new sites)')
    parser.add_argument('--no-gpu-workers', dest='gpu_workers', action='store_false', help='Disable automatic GPU device-plugin installation')
    parser.add_argument('--existing-state', type=Path)
    parser.add_argument('action', nargs='?', default='install', choices=['install', 'status', 'invite', 'reconcile', 'remove-worker', 'delete-cp', 'delete-manager'])
    parser.add_argument('slot', nargs='?', default='worker-1')
    parser.add_argument('--yes', action='store_true', help='Confirm the displayed removal scope without an interactive prompt')
    parser.add_argument('--dry-run', action='store_true', help='Display removal scope without changing the cluster')
    parser.add_argument('--timeout', type=int, default=900, help='Seconds to wait for each Agent cleanup/deletion phase')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('Run local manager commands with sudo.')
    if not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,20}[a-z0-9]', args.name) or \
            (args.workers is not None and not 1 <= args.workers <= 32) or \
            (args.cluster and not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,20}[a-z0-9]', args.cluster)):
        parser.error('Invalid site name or worker count.')
    os.umask(0o077)
    path = args.state or BASE / args.name
    with manager_lock(path, timeout=0 if args.action == 'reconcile' else 30) as lock:
        if args.action == 'reconcile':
            reconcile_manager(path, lock)
            return
        if args.action == 'install':
            path = initialize(args)
        elif not (path / 'state.json').exists():
            archive = completed_archive(path)
            if archive and args.action in ('status', 'delete-manager'):
                print(json.dumps({'retired': True, 'ready': False, 'archive': str(archive)}, indent=2))
                return
            raise ValueError('No active manager installation at this path.')
        node.secure_directory(path)
        with legacy_manager_lock(path, create=True) as legacy:
            manager = Manager(path)
            manager._legacy_lock_held = legacy is not None
            if manager.state['machineID'] != node.machine_identity():
                raise ValueError('Manager state belongs to another machine; state is preserved.')
            manager_action(manager, args)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr); sys.exit(1)
    except KeyboardInterrupt:
        print('⚠️ Installation interrupted. Progress and private logs are preserved.', file=sys.stderr); sys.exit(130)
    except Exception as error:
        print('Operation incomplete (' + type(error).__name__ + '). Preserve manager installation state and inspect its private log.', file=sys.stderr); sys.exit(1)
