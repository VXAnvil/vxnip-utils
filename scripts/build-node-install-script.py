#!/usr/bin/env python3
"""Generate the standalone shell installer from its Python source."""
from pathlib import Path
import hashlib
import importlib.util

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('installer_shell', ROOT / 'scripts/installer-shell.py')
shell = importlib.util.module_from_spec(spec); spec.loader.exec_module(shell)
HEADER = shell.header(node=True) + '''
exec /usr/bin/python3 - "$@" <<'VXNIP_NODE_INSTALLER_PYTHON'
'''


def content():
    source = (ROOT / 'scripts/node-install.py').read_text()
    gpu = (ROOT / 'scripts/node-gpu.py').read_text()
    prepared = (ROOT / 'scripts/verify-prepared-node.py').read_text()
    embedded = '_VXNIP_GPU_SOURCE = ' + repr(gpu) + '\n_VXNIP_PREPARED_SOURCE = ' + repr(prepared) + \
               '\n_VXNIP_INSTALLER_SOURCE = ' + repr(source) + '\n'
    return HEADER + embedded + source + "\nVXNIP_NODE_INSTALLER_PYTHON\n"


if __name__ == "__main__":
    target = ROOT / 'install-node.sh'
    target.write_text(content())
    target.with_suffix('.sh.sha256').write_text(hashlib.sha256(target.read_bytes()).hexdigest() + '  install-node.sh\n')
