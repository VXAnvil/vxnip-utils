#!/usr/bin/env python3
"""Build the small node installer bundle; no site credentials are packaged."""
import argparse
import gzip
import io
import json
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
FILES = [
    "scripts/prepare-agent-node.sh", "scripts/prepare-nvke-baremetal-worker.sh",
    "scripts/prepare-nvke-worker-common.sh", "scripts/vxnip-kubeadm",
    "scripts/ovn-portmap.py", "scripts/install-node-agent.sh", "scripts/vxnip-node-agent.py",
    "internal/discovery/probe.py", "config/vxnip-ovn-portmap.service", "config/node-install-runtime.json",
    "scripts/node-network.py",
    "scripts/node-gpu.py",
    "scripts/verify-prepared-node.py",
]


def require_provider_files():
    # Only a git checkout carries the fetch stamp; bundles and copied trees do not.
    script = ROOT / "scripts/fetch-provider.sh"
    if script.is_file() and (ROOT / ".git").exists() and subprocess.run(["bash", str(script), "--check"]).returncode:
        raise SystemExit(1)


def pack(output, network_profile=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".next")
    with temporary.open("wb") as output_file, gzip.GzipFile(filename="", mode="wb", fileobj=output_file, mtime=0) as compressed, tarfile.open(fileobj=compressed, mode="w") as archive:
        for name in FILES + ["skills/vxnip-cluster/references/runtime-artifacts.json"]:
            path = ROOT / name
            if not path.is_file() or path.is_symlink():
                raise ValueError("installer input is missing or a symlink: " + name)
            content = path.read_bytes()
            target = "config/node-artifacts.json" if name.endswith("runtime-artifacts.json") else name
            info = tarfile.TarInfo(target)
            info.size, info.mode = len(content), 0o644
            archive.addfile(info, io.BytesIO(content))
        if network_profile is not None:
            content = json.dumps(network_profile, sort_keys=True).encode()
            info = tarfile.TarInfo('config/site-network.json')
            info.size, info.mode = len(content), 0o644
            archive.addfile(info, io.BytesIO(content))
    temporary.replace(output)
    output.chmod(0o644)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument('--network-profile', type=Path)
    args = parser.parse_args()
    require_provider_files()
    profile = None
    if args.network_profile:
        import importlib.util
        spec = importlib.util.spec_from_file_location('node_network', ROOT / 'scripts/node-network.py')
        network = importlib.util.module_from_spec(spec); spec.loader.exec_module(network)
        profile = network.validate(json.loads(args.network_profile.read_text()))
    pack(args.output, profile)
