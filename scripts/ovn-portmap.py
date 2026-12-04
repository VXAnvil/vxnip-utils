#!/usr/bin/env python3
"""Keep an OVN default-network CNI chain with one standard portmap owner.

Only the generated 05-vxnip-ovn-portmap.conflist is owned here. OVN retains its
10-ovn-kubernetes.conf, readiness lifecycle and network name. No host routes,
gateway mode, firewall policy or Tailscale preferences are changed.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

SOURCE = '10-ovn-kubernetes.conf'
OUTPUT = '05-vxnip-ovn-portmap.conflist'
OWNER = 'vxnip.nvke.dev/portmap'
PORTMAP = {'type': 'vxnip-portmap', 'backend': 'nftables', 'snat': True,
           'capabilities': {'portMappings': True}}


def native_owner_active():
    result = subprocess.run(['nft', '-j', 'list', 'table', 'inet', 'ovn-kubernetes'],
                            text=True, capture_output=True, timeout=10)
    if result.returncode:
        if 'No such file or directory' in result.stderr:
            return False
        raise ValueError('Cannot determine native OVN HostPort ownership')
    return any(entry.get('chain', {}).get('name') in
               ('hostports', 'hostports-prerouting', 'hostports-output')
               for entry in json.loads(result.stdout).get('nftables', []))


def read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected a regular CNI file: ' + str(path))
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError('Expected a CNI configuration object: ' + str(path))
    return value


def owned(config):
    return (config.get(OWNER) == 1 and len(config.get('plugins', [])) == 2
            and config['plugins'][0].get('type') == 'ovn-k8s-cni-overlay'
            and config['plugins'][1] == PORTMAP)


def render(source):
    if (source.get('type') != 'ovn-k8s-cni-overlay'
            or source.get('name') != 'ovn-kubernetes'
            or not source.get('cniVersion') or 'plugins' in source):
        raise ValueError('Expected the single OVN default-network config')
    return {'cniVersion': source['cniVersion'], 'name': source['name'],
            OWNER: 1, 'plugins': [source, dict(PORTMAP)]}


def reconcile(directory, binary, check=False, native_check=native_owner_active):
    directory, binary = Path(directory), Path(binary)
    if directory.is_symlink():
        raise ValueError('CNI directory must not be a symlink')
    source, output = directory / SOURCE, directory / OUTPUT
    current = read(output) if output.exists() or output.is_symlink() else None
    if current is not None and not owned(current):
        raise ValueError('Refusing to replace an unowned or modified CNI chain')
    # Do not leave a selectable chain behind when OVN removes its readiness
    # config (including during teardown). Cached CNI DEL still runs portmap.
    if not source.exists():
        if check:
            raise ValueError('OVN CNI config is not ready')
        if current is not None:
            output.unlink()
        return 'waiting-for-ovn'
    if native_check():
        if current is not None:
            raise ValueError('Native OVN HostPort became active; drain and resolve the two owners')
        return 'native-ovn-hostport-owner'
    if binary.is_symlink() or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError('Install the verified executable portmap binary first')
    for path in directory.iterdir():
        if path.name not in (SOURCE, OUTPUT) and path.suffix in ('.conf', '.conflist', '.json'):
            raise ValueError('Another CNI configuration exists: ' + path.name)
    desired = render(read(source))
    if current == desired:
        return 'ready'
    if check:
        raise ValueError('OVN portmap CNI chain is missing or outdated')
    descriptor, name = tempfile.mkstemp(prefix='.vxnip-portmap-', dir=directory)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(desired, stream, sort_keys=True, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o644)
        os.replace(name, output)
    finally:
        Path(name).unlink(missing_ok=True)
    return 'ready'


def remove(directory):
    """After draining HostPort pods, remove only our selectable CNI config.

    Keep portmap installed for cached CNI DEL; the plugin owns its NAT rules.
    """
    output = Path(directory) / OUTPUT
    if output.exists() or output.is_symlink():
        if not owned(read(output)):
            raise ValueError('Refusing to remove an unowned or modified CNI chain')
        output.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('once', 'watch', 'check', 'remove'))
    parser.add_argument('--cni-dir', default='/etc/cni/net.d')
    parser.add_argument('--binary', default='/opt/cni/bin/vxnip-portmap')
    parser.add_argument('--hostport-pods-drained', action='store_true')
    args = parser.parse_args()
    if args.action == 'remove':
        if not args.hostport_pods_drained:
            parser.error('Drain HostPort pods and stop the watcher before removal')
        remove(args.cni_dir)
        return
    previous = None
    while True:
        try:
            status = reconcile(args.cni_dir, args.binary, args.action == 'check')
        except (OSError, ValueError, json.JSONDecodeError) as error:
            if args.action != 'watch':
                raise
            status = 'Waiting: ' + str(error)
        if status != previous:
            print(status, flush=True)
            previous = status
        if args.action != 'watch':
            return
        time.sleep(2)


if __name__ == '__main__':
    main()
