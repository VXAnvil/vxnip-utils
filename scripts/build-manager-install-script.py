#!/usr/bin/env python3
"""Generate a self-contained manager entry point from allowlisted public inputs."""
import base64
import gzip
import hashlib
import importlib.util
import io
from pathlib import Path
import tarfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('node_pack', ROOT / 'scripts/package-node-installer.py')
node_pack = importlib.util.module_from_spec(spec); spec.loader.exec_module(node_pack)
spec = importlib.util.spec_from_file_location('installer_shell', ROOT / 'scripts/installer-shell.py')
shell = importlib.util.module_from_spec(spec); spec.loader.exec_module(shell)
FILES = [*node_pack.FILES, 'scripts/manager-install.py', 'scripts/manager-upgrade.py', 'scripts/manager-remove.py',
         'scripts/manager-address-recovery.py', 'scripts/check-nvke-lab-workers.sh',
         'skills/vxnip-cluster/scripts/service-check.sh',
         'scripts/node-install.py', 'scripts/package-node-installer.py', 'scripts/init-nvke-management.sh',
         'scripts/install-agent-manager.sh', 'scripts/configure-vxnip-manager-network.sh',
         'scripts/configure-nvke-baremetal-ovn.sh', 'scripts/ovn-local-gateway.sh', 'config/manager-install-runtime.json', 'config/nvke-address-source.json',
         'config/rbac/capi.yaml', 'config/rbac/nvke.yaml', 'config/rbac/address-observer.yaml',
         'skills/vxnip-cluster/references/runtime-artifacts.json',
         'skills/vxnip-cluster/scripts/artifacts.py', 'skills/vxnip-cluster/scripts/images.py',
         'skills/vxnip-cluster/scripts/gpu.py',
         'skills/vxnip-cluster/scripts/prerequisites.sh', 'install-node.sh.sha256']


def payload():
    names = sorted(set(FILES + [str(p.relative_to(ROOT))
                               for directory in ('config/crd', 'deploy/vxnip')
                               for p in (ROOT / directory).rglob('*.yaml')]))
    data = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=data, mtime=0) as compressed, tarfile.open(fileobj=compressed, mode='w') as archive:
        for name in names:
            path = ROOT / name
            if path.is_symlink() or not path.is_file():
                raise ValueError('Missing or unsafe public installer source: ' + name)
            content = path.read_bytes()
            info = tarfile.TarInfo(name); info.size = len(content); info.mode = 0o644
            archive.addfile(info, io.BytesIO(content))
    return data.getvalue()


def content(removal=False):
    data = payload(); digest = hashlib.sha256(data).hexdigest()
    encoded = base64.b64encode(data).decode()
    entry = 'manager-remove.py' if removal else 'manager-install.py'
    return shell.header() + '''
exec /usr/bin/python3 - "$@" <<'VXNIP_MANAGER_INSTALLER_PYTHON'
import base64,hashlib,io,os,pathlib,sys,tarfile
os.umask(0o077)
digest=''' + repr(digest) + '''
data=base64.b64decode(''' + repr(encoded) + ''',validate=True)
assert hashlib.sha256(data).hexdigest()==digest
root=pathlib.Path('/opt/vxnip-manager/installers')/digest
for parent in reversed([root,*root.parents]):
 if parent.exists():
  st=parent.lstat()
  if parent.is_symlink() or not parent.is_dir() or st.st_uid!=0 or st.st_mode&0o022:
   sys.exit('Unsafe manager installation directory permissions. Preserve state for diagnosis.')
 else:parent.mkdir(mode=0o700)
with tarfile.open(fileobj=io.BytesIO(data),mode='r:gz') as archive:
 seen=set();total=0
 for member in archive:
  path=pathlib.PurePosixPath(member.name);total+=member.size
  if path.is_absolute() or '..' in path.parts or not member.isfile() or member.name in seen or total>4*1024**2:
   sys.exit('Invalid manager installer archive.')
  seen.add(member.name)
  target=root/member.name;target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
  content=archive.extractfile(member).read()
  if target.exists():
   if target.is_symlink() or target.read_bytes()!=content:sys.exit('Existing installer source differs from its checksum; original state is preserved.')
  else:
   with target.open('xb') as output:output.write(content)
   target.chmod(0o644)
os.execv('/usr/bin/python3',['python3',str(root/''' + repr('scripts/' + entry) + '''),*sys.argv[1:]])
VXNIP_MANAGER_INSTALLER_PYTHON
'''


if __name__ == '__main__':
    node_pack.require_provider_files()
    for name, removal in [('install-manager.sh', False), ('uninstall.sh', True)]:
        target = ROOT / name
        target.write_text(content(removal))
        target.with_suffix('.sh.sha256').write_text(hashlib.sha256(target.read_bytes()).hexdigest() + '  ' + name + '\n')
