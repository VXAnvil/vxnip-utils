#!/usr/bin/python3
"""Ordered, resumable removal for locally installed Agent management sites."""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('manager_install_remove', ROOT / 'scripts/manager-install.py')
install = importlib.util.module_from_spec(spec); spec.loader.exec_module(install)


def decoded(secret, field):
    return base64.b64decode(secret.get('data', {}).get(field, '')).decode()


class Removal:
    def __init__(self, manager, timeout=900):
        self.m = manager
        self.timeout = timeout

    def mark(self, record, **values):
        record.update(values); self.m.save()

    def wait(self, label, check):
        with install.node.Activity(label):
            deadline = time.monotonic() + self.timeout
            while True:
                if check():
                    return
                if time.monotonic() >= deadline:
                    raise RuntimeError(label + ' timed out. Allocation is paused; manager and logs are preserved. Restore connectivity and rerun the same command.')
                time.sleep(3)

    def plan(self, action, slot):
        state = self.m.state
        if not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,30}', state['name']) or not re.fullmatch(r'vxnip-[a-z0-9][a-z0-9-]{0,30}', state['cluster']):
            raise ValueError('Invalid site name in installation record.')
        if action == 'worker' and slot not in ['worker-' + str(i) for i in range(1, state['workers'] + 1)]:
            raise ValueError('Unknown worker slot: ' + slot)
        if action != 'worker' and state.get('existing'):
            raise ValueError('This adopted site does not own its original CP or management cluster. This removal entry cannot delete them.')
        if action != 'worker' and not state.get('cpHost'):
            raise ValueError('CP identity registration is incomplete. This entry requires a completed manager installation; preserve its log.')
        return {'action': action, 'manager': state['address'], 'site': state['name'], 'cluster': state['cluster'],
                'workers': [slot] if action == 'worker' else ['worker-' + str(i) for i in range(1, state['workers'] + 1)],
                'deleteBusinessClusterAndEtcd': action in ('cp', 'manager'), 'deleteManagementCluster': action == 'manager',
                'preserve': ['GPU drivers', 'shared Docker/containerd', 'node Agent and isolated runtime', 'unrelated containers', 'download cache and private removal receipts']}

    def pause(self):
        # Persist first, while holding manager.lock; even an explicit service
        # restart must see the tombstones. Replace old installed wrappers so
        # pre-lifecycle reconcilers cannot silently recreate a removed pool.
        self.m.state['reconcilePaused'] = True; self.m.save()
        install.command(['systemctl', 'disable', '--now', 'vxnip-manager-reconcile.service'])
        self.m.service(start=False)

    def clusters(self):
        return install.collection(self.m.nvke('get', 'clusters', '-o', 'json'), 'clusters')

    def cluster(self):
        values = [c for c in self.clusters() if c['name'] == self.m.state['cluster']]
        if len(values) > 1:
            raise ValueError('Workload cluster name is ambiguous; state is preserved.')
        return values[0] if values else None

    def pools(self):
        return install.collection(self.m.nvke('get', 'nodepools', '--cluster', self.m.state['cluster'], '-o', 'json'), 'nodePools')

    def host(self, name):
        return json.loads(self.m.k('get', 'vxniphost', name, '--ignore-not-found', '-o', 'json') or 'null')

    def machines(self):
        return json.loads(self.m.k('get', 'vxnipmachines.infrastructure.cluster.x-k8s.io', '-A', '-o', 'json'))['items']

    def snapshot_host(self, name):
        host = self.host(name)
        if not host or host['spec'].get('connectionMode') != 'Agent' or host['spec'].get('sshTarget'):
            raise ValueError('Worker slot has no verifiable Agent identity: ' + name)
        claim = host.get('status', {}).get('claim')
        if claim and not claim['name'].startswith(self.m.state['cluster'] + '-'):
            raise ValueError('Node is allocated to another cluster; it was not removed: ' + name)
        return {'host': name, 'uid': host['metadata']['uid'], 'machineID': host['spec']['machineID'], 'claim': claim}

    def released(self, snapshot):
        host = self.host(snapshot['host'])
        if not host or host['metadata']['uid'] != snapshot['uid'] or host['spec']['machineID'] != snapshot['machineID']:
            raise ValueError('Node identity changed while waiting for departure; state is preserved.')
        current = host.get('status', {}).get('claim')
        if current and current != snapshot['claim']:
            raise ValueError('Node has an unexpected new allocation; cleanup was not bypassed.')
        machines = [m for m in self.machines() if m['spec'].get('hostRef') == snapshot['host']]
        claim = snapshot['claim']
        receipt = True
        if claim:
            request = {'action': 'reset-nvke', 'machineID': snapshot['machineID'], 'ownerUID': claim['uid']}
            digest = hashlib.sha256(json.dumps(request, separators=(',', ':')).encode()).hexdigest()
            task = json.loads(self.m.k('get', 'secret', 'vxnip-task-' + digest[:48], '--ignore-not-found', '-o', 'json') or 'null')
            if task:
                if task.get('metadata', {}).get('labels', {}).get('vxnip.nvke.dev/agent-host') != snapshot['host'] or decoded(task, 'ownerUID') != claim['uid'] or decoded(task, 'machineID') != snapshot['machineID']:
                    raise ValueError('Node departure receipt identity mismatch.')
                phase = decoded(task, 'phase')
                if phase in ('Failed', 'Cancelled'):
                    raise RuntimeError('Local cleanup failed; ownership is retained. Inspect the node private log under /var/lib/vxnip-agent, then resume the original command.')
                receipt = phase == 'Complete'
            else:
                # A reservation that never started bootstrap needs no reset.
                # Require the recorded machine to have explicitly proven this
                # before deletion, rather than assuming a missing task means OK.
                receipt = snapshot.get('bootstrapNeverStarted', False)
        return not current and not machines and receipt

    def capture(self, name):
        value = self.snapshot_host(name)
        if value['claim']:
            machines = [m for m in self.machines() if m['metadata']['uid'] == value['claim']['uid']]
            if len(machines) != 1:
                raise ValueError('Node allocation has no matching Machine; removal has not started.')
            machine = machines[0]
            value['bootstrapNeverStarted'] = not machine.get('status', {}).get('bootstrapStarted', False)
        return value

    def bound_host(self, slot):
        record = self.m.state['slots'].get(slot, {})
        if record.get('host'):
            return record['host']
        if record.get('secret'):
            secret = json.loads(self.m.k('get', 'secret', record['secret'], '--ignore-not-found', '-o', 'json') or 'null')
            mid = decoded(secret or {}, 'machineID')
            if mid:
                if not re.fullmatch(r'[0-9a-f]{64}', mid):
                    raise ValueError('Invalid worker invitation identity.')
                return 'host-' + mid[:32]
        return None

    def expire_invite(self, slot):
        record = self.m.state['slots'].get(slot, {})
        if not record.get('secret'):
            return
        secret = json.loads(self.m.k('get', 'secret', record['secret'], '--ignore-not-found', '-o', 'json') or 'null')
        if secret and not decoded(secret, 'machineID'):
            secret.setdefault('data', {})['expires'] = base64.b64encode(b'1970-01-01T00:00:00Z').decode()
            # CAS prevents a first enrollment from racing an invitation expiry.
            self.m.k('replace', '-f', '-', data=json.dumps(secret))

    def peer_cleanup(self, slot):
        install.archive_peer_network(self.m, int(slot.split('-')[1]))
        recovery = install.module('retired_address_recovery',ROOT/'scripts/manager-address-recovery.py')
        runtime = SimpleNamespace(command=install.command,NETWORK_CONFIG=install.NETWORK_CONFIG,SYSTEM_UNITS=install.SYSTEM_UNITS)
        recovery.cleanup_released(self.m,int(slot.split('-')[1]),install.node,runtime)

    def worker(self, slot):
        lifecycle = self.m.state.setdefault('lifecycle', {}).setdefault('workers', {})
        record = lifecycle.setdefault(slot, {})
        if record.get('phase') == 'complete':
            print(slot + ' is already removed.', flush=True); return
        if not record:
            cluster = self.cluster()
            pools = [p for p in self.pools() if p['name'] == slot] if cluster else []
            name = self.bound_host(slot)
            if pools:
                if len(pools) != 1 or not name or pools[0].get('controlPlane'):
                    raise ValueError('Worker pool identity cannot be verified; it was not deleted.')
                ref = pools[0].get('infra', {}).get('machineTemplate', {}).get('spec', {}).get('template', {}).get('spec', {}).get('hostRef')
                if ref != name:
                    raise ValueError('Worker pool points to another machine; it was not deleted.')
            snapshot = self.capture(name) if name else None
            if not cluster and snapshot and snapshot['claim']:
                raise ValueError('Workload cluster record is missing but the node is still allocated; departure was not bypassed.')
            record.update(phase='pending', host=snapshot, poolID=pools[0]['id'] if pools else None,
                          clusterID=cluster['id'] if cluster else None)
            self.m.state['slots'].setdefault(slot, {})['disabled'] = True
            self.m.save()
        self.expire_invite(slot)
        cluster = self.cluster()
        if cluster and cluster['id'] != record['clusterID']:
            raise ValueError('Workload cluster identity changed; the new cluster was not deleted.')
        pools = [p for p in self.pools() if p['name'] == slot] if cluster else []
        if pools:
            if len(pools) != 1 or pools[0]['id'] != record['poolID']:
                raise ValueError('Worker pool identity changed; the new pool was not deleted.')
            # The upstream operation drains nodes and then deletes their CAPI
            # Machines. The VXNIP finalizer waits for the local Agent receipt.
            self.m.nvke('delete', 'nodepool', slot, '--cluster', self.m.state['cluster'])
        def done():
            released = not record['host'] or self.released(record['host'])
            pool_gone = not self.cluster() or not any(p['id'] == record['poolID'] for p in self.pools())
            if released and pool_gone and record['host']:
                claim = record['host']['claim']
                if claim:
                    nodes = json.loads(self.m.w('get', 'nodes', '-o', 'json'))['items']
                    return not any(n['spec'].get('providerID') == 'vxnip://' + claim['uid'] for n in nodes)
            return released and pool_gone
        self.wait('Waiting for ' + slot + ' local cleanup, departure receipt and worker pool deletion', done)
        self.peer_cleanup(slot)
        self.mark(record, phase='complete')
        print(slot + ' has left; Agent and runtime are preserved, and automatic replacement is disabled.', flush=True)

    def docker(self, kind, name):
        args = ['docker', 'ps', '-a', '--format', '{{.Names}}'] if kind == 'container' else ['docker', kind, 'ls', '--format', '{{.Name}}']
        if name not in install.command(args).stdout.splitlines():
            return None
        value = json.loads(install.command(['docker', kind, 'inspect', name]).stdout)[0]
        labels = value.get('Config', {}).get('Labels', {}) if kind == 'container' else value.get('Labels', {})
        if labels.get(install.OWNER) != self.m.state['installationID']:
            raise ValueError('Docker resource does not belong to this installation; it was not deleted: ' + name)
        return {'id': value.get('Id', value['Name']), 'created': value.get('CreatedAt'), 'name': name}

    def cp(self):
        lifecycle = self.m.state.setdefault('lifecycle', {})
        record = lifecycle.setdefault('cp', {})
        if record.get('phase') == 'complete':
            print('Workload CP is already removed.', flush=True); return
        if not record:
            cluster = self.cluster()
            # Refuse to silently tear down pools added outside this installer.
            known = {'worker-' + str(i) for i in range(1, self.m.state['workers'] + 1)}
            if cluster and any(not p.get('controlPlane') and p['name'] not in known for p in self.pools()):
                raise ValueError('Workload cluster has pools outside this installer. Handle their nodes explicitly first.')
            container = self.m.state['cluster'] + '-control-plane'
            resources = {k: self.docker(k, n) for k, n in [('container', container), ('volume', container + '-var'), ('network', self.m.state['cluster'] + '-routed')]}
            record.update(phase='pending', clusterID=cluster['id'] if cluster else None,
                          host=self.capture(self.m.state['cpHost']), resources=resources)
            self.m.save()
        for index in range(1, self.m.state['workers'] + 1):
            self.worker('worker-' + str(index))
        cluster = self.cluster()
        if cluster:
            if cluster['id'] != record['clusterID']:
                raise ValueError('Workload cluster identity changed; the new cluster was not deleted.')
            self.m.nvke('delete', 'cluster', self.m.state['cluster'])
        self.wait('Waiting for CP cleanup receipt and workload cluster deletion', lambda: self.released(record['host']) and not self.cluster())
        self.mark(record, phase='agents-released')
        # Preflight all identities before removing any Docker resource. Never
        # use prune or delete a container just because its name looks familiar.
        for kind, saved in record['resources'].items():
            name = saved['name'] if saved else self.m.state['cluster'] + ('-control-plane' if kind == 'container' else '-control-plane-var' if kind == 'volume' else '-routed')
            current = self.docker(kind, name)
            if current and current != saved:
                raise ValueError('CP resource identity changed; it was not deleted: ' + name)
        for kind in ('container', 'volume', 'network'):
            saved = record['resources'][kind]
            if saved and self.docker(kind, saved['name']):
                args = ['docker', 'rm', '-f', saved['name']] if kind == 'container' else ['docker', kind, 'rm', saved['name']]
                install.command(args)
        install.archive_peer_network(self.m, 0)
        self.mark(record, phase='complete')
        print('✅ Workload cluster and CP removed; NVKE management cluster is preserved.', flush=True)

    def management_container(self):
        state = self.m.state
        names = install.command(['docker', 'ps', '-a', '--filter', 'label=io.x-k8s.kind.cluster=' + state['name'], '--format', '{{.Names}}']).stdout.splitlines()
        if not names:
            return None
        if names != [state['name'] + '-control-plane'] or not (self.m.site / 'creates-kind').is_file():
            raise ValueError('Management cluster is not the single-node Kind created by this installer; it was not deleted.')
        value = json.loads(install.command(['docker', 'inspect', names[0]]).stdout)[0]
        if value['Config']['Labels'].get('io.x-k8s.kind.role') != 'control-plane':
            raise ValueError('Management container identity mismatch.')
        return value['Id']

    def require_retired_workers(self, hosts):
        # Keep the gateway alive until node owners have finished the local
        # --retire command. Deleting it first would strand their credentials.
        pending = []
        current = {h['metadata']['name']: h for h in hosts}
        for record in self.m.state.get('lifecycle', {}).get('workers', {}).values():
            snapshot = record.get('host')
            if not snapshot:
                continue
            found = current.get(snapshot['host'])
            if not found or found['metadata']['uid'] != snapshot['uid'] or found['spec']['machineID'] != snapshot['machineID']:
                raise ValueError('Worker identity changed after departure; manager is preserved.')
        for host in hosts:
            if host['metadata']['name'] == self.m.state['cpHost'] or host['spec'].get('connectionMode') != 'Agent':
                continue
            machine = host['spec']['machineID']
            if not re.fullmatch('[a-f0-9]{64}', machine):
                raise ValueError('Invalid worker identity; manager is preserved.')
            identity = json.loads(self.m.k('get', 'secret', 'vxnip-agent-' + machine[:32], '--ignore-not-found', '-o', 'json') or 'null')
            if host['metadata'].get('annotations', {}).get('vxnip.nvke.dev/agent-retired') != 'true' or not identity or \
                    decoded(identity, 'machineID') != machine or any(decoded(identity, k) != 'true' for k in ('retired', 'revoked')):
                pending.append(host['metadata']['name'])
        if pending:
            raise RuntimeError('Workers have left, but their local Agent connections still need retirement: ' + ', '.join(pending) +
                               '. On each node run sudo bash install-node.sh --retire and wait for success, then rerun this manager removal. The gateway remains online.')

    def manager(self):
        lifecycle = self.m.state.setdefault('lifecycle', {})
        record = lifecycle.setdefault('manager', {})
        if record.get('phase') == 'complete':
            print('NVKE management cluster is already removed.', flush=True); return
        if not record:
            if self.m.k('config', 'current-context').strip() != 'kind-' + self.m.state['name']:
                raise ValueError('Management kubeconfig does not match the local Kind cluster.')
            container = self.management_container()
            if not container:
                raise ValueError('No verifiable management container found; removal has not started.')
            record.update(phase='pending', containerID=container)
            self.m.save()
        if record['phase'] not in ('services-stopping', 'services-stopped'):
            if any(c['name'] != self.m.state['cluster'] for c in self.clusters()):
                raise ValueError('Manager still hosts other workload clusters; management was not deleted.')
            self.cp()
            if self.clusters() or self.machines():
                raise ValueError('Clusters or uncleared Machines remain; manager is preserved.')
            hosts = json.loads(self.m.k('get', 'vxniphosts', '-o', 'json'))['items']
            if any(h.get('status', {}).get('claim') for h in hosts):
                raise ValueError('Active node allocations remain; manager was not deleted.')
            self.require_retired_workers(hosts)
            tasks = json.loads(self.m.k('get', 'secrets', '-l', 'vxnip.nvke.dev/agent-host', '-o', 'json'))['items']
            if any(decoded(t, 'phase') in ('Pending', 'Running') for t in tasks):
                raise ValueError('Unfinished Agent tasks remain; manager is preserved.')
            self.mark(record, phase='ready-to-stop')
        current = self.management_container()
        if current and current != record['containerID']:
            raise ValueError('Management container was replaced; the new container was not deleted.')
        # The local API and Provider must remain running until every receipt is
        # verified. A lost kind reply resumes from this durable checkpoint.
        if record['phase'] != 'services-stopped':
            self.mark(record, phase='services-stopping')
            for suffix in ('identity-recovery.timer', 'identity-recovery.service', 'enrollment.service', 'api.service', 'provider.service'):
                unit = 'vxnip-nvke-' + self.m.state['name'] + '-' + suffix
                if install.command(['systemctl', 'cat', unit], check=False).returncode == 0:
                    install.command(['systemctl', 'disable', '--now', unit])
            self.mark(record, phase='services-stopped')
        if current:
            install.command([str(self.m.bundle / 'bin/kind'), 'delete', 'cluster', '--name', self.m.state['name'],
                             '--kubeconfig', str(self.m.site / 'management.kubeconfig')], timeout=300)
        if self.management_container():
            raise RuntimeError('Management container still exists. Rerun the original command to continue.')
        self.mark(record, phase='complete')
        print('✅ NVKE management cluster removed; unrelated containers, shared runtimes and installation cache are preserved.', flush=True)


def execute(manager, action, slot='worker-1', timeout=900, yes=False, dry_run=False):
    if not 1 <= timeout <= 86400:
        raise ValueError('--timeout must be between 1 and 86400 seconds.')
    removal = Removal(manager, timeout)
    plan = removal.plan(action, slot)
    print('Manager: ' + plan['manager'] + '; site: ' + plan['site'], flush=True)
    if action == 'worker':
        print('Remove Worker: ' + slot + '; workload CP and management cluster are preserved.', flush=True)
    else:
        print('Release all workers, then delete workload cluster ' + plan['cluster'] + ', its CP container and etcd data.', flush=True)
        if action == 'manager':
            print('Then delete NVKE management cluster ' + plan['site'] + '.', flush=True)
            print('Each released Worker must first finish sudo bash install-node.sh --retire locally; the gateway stays online until then.', flush=True)
        else:
            print('NVKE management cluster is preserved.', flush=True)
    print('Preserve GPU drivers, shared Docker/containerd, node Agent and isolated runtime, unrelated containers and installation cache.', flush=True)
    if manager.state['machineID'] != install.node.machine_identity():
        raise ValueError('Manager state belongs to another machine; removal was not performed.')
    if dry_run:
        print('Scope preview only; cluster is unchanged.', flush=True)
        return
    if not yes:
        target = slot if action == 'worker' else manager.state['cluster'] if action == 'cp' else manager.state['name']
        try:
            with open('/dev/tty', 'w') as output:
                output.write('To confirm this removal scope, type ' + target + ': '); output.flush()
            with open('/dev/tty', 'r') as source:
                answer = source.readline().strip()
        except OSError:
            raise ValueError('Run in a local terminal, or review --dry-run and use --yes.') from None
        if answer != target:
            print('Cancelled; cluster is unchanged.', flush=True); return
    label = 'Removing Worker ' + slot if action == 'worker' else 'Deleting the workload CP' if action == 'cp' else 'Deleting the NVKE management cluster'
    with install.node.Activity(label):
        removal.pause()
        if action == 'worker':
            removal.worker(slot)
            # Preserve a previous CP/manager teardown pause, including after reboot.
            if not manager.state.get('lifecycle', {}).get('cp') and not manager.state.get('lifecycle', {}).get('manager'):
                manager.state['reconcilePaused'] = False; manager.save()
                manager.service()
        elif action == 'cp':
            removal.cp()
        else:
            removal.manager()
            install.archive_completed_site(manager)


def main():
    parser = argparse.ArgumentParser(description='Ordered local node departure and VXNIP/NVKE teardown on A. No SSH required.')
    parser.add_argument('action', choices=['worker', 'cp', 'manager'])
    parser.add_argument('slot', nargs='?')
    parser.add_argument('--state', type=Path, default=install.BASE / 'vxnip-site')
    parser.add_argument('--yes', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--timeout', type=int, default=900)
    args = parser.parse_args()
    if args.action != 'worker' and args.slot is not None:
        parser.error('cp/manager do not accept a worker slot; use --state to select the management site.')
    if os.geteuid() != 0:
        parser.error('Run sudo bash uninstall.sh.')
    os.umask(0o077)
    with install.manager_lock(args.state, timeout=30):
        if not (args.state / 'state.json').is_file():
            archive = install.completed_archive(args.state) if args.action == 'manager' else None
            if archive:
                print('NVKE management cluster is already removed. Private receipt: ' + str(archive), flush=True)
                return
            raise ValueError('No active manager installation at this path. Completed removals are archived in its parent .retired directory.')
        install.node.secure_directory(args.state)
        with install.legacy_manager_lock(args.state, create=True) as legacy:
            manager = install.Manager(args.state)
            manager._legacy_lock_held = legacy is not None
            execute(manager, args.action, args.slot or 'worker-1', args.timeout, args.yes, args.dry_run)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('⚠️ Operation interrupted; progress is preserved. Rerun the same command to continue.', file=sys.stderr); sys.exit(130)
    except (ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr); sys.exit(1)
    except Exception as error:
        print('Removal incomplete (' + type(error).__name__ + '). Preserve state and private logs, then rerun the same command to continue checking.', file=sys.stderr); sys.exit(1)
