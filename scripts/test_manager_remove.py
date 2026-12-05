#!/usr/bin/env python3
"""Exercise ordered teardown, receipt gates, interrupted replies and ownership."""
import base64
import importlib.util
import io
import itertools
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('manager_remove_test', ROOT / 'scripts/manager-remove.py')
remove = importlib.util.module_from_spec(spec); spec.loader.exec_module(remove)


def encoded(value):
    return base64.b64encode(value.encode()).decode()


class RemovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.events = []; self.tasks = {}; self.cluster_exists = True; self.pool_exists = True; self.kind_exists = True
        self.finish_reset = True
        self.retire_on_release = True
        self.identities = {}
        self.m = SimpleNamespace(path=self.root, site=self.root / 'site', bundle=self.root / 'bundle',
                                 state={'name': 'vxnip-test', 'cluster': 'vxnip-w-test', 'address': '192.168.50.10',
                                        'workers': 1, 'machineID': 'local', 'installationID': 'install-id',
                                        'cpHost': 'host-cp', 'slots': {'worker-1': {'host': 'host-worker'}}})
        self.m.save = Mock(side_effect=lambda: (self.root / 'state.json').write_text(json.dumps(self.m.state)))
        self.m.service = Mock(side_effect=lambda **kw: self.events.append(('service', kw)))
        self.m.logged = Mock()
        self.hosts = {}
        self.infra = {}
        for short in ('worker', 'cp'):
            claim = {'name': 'vxnip-w-test-' + short, 'uid': 'allocation-' + short, 'namespace': 'nvke-system'}
            self.hosts['host-' + short] = {'metadata': {'name': 'host-' + short, 'uid': 'host-uid-' + short},
                'spec': {'connectionMode': 'Agent', 'machineID': ('a' if short == 'worker' else 'b') * 64}, 'status': {'claim': claim}}
            self.infra[short] = {'metadata': {'name': claim['name'], 'uid': claim['uid']},
                                 'spec': {'hostRef': 'host-' + short}, 'status': {'bootstrapStarted': True}}
        self.pool = {'id': 'pool-id', 'name': 'worker-1', 'infra': {'machineTemplate': {'spec': {'template': {'spec': {'hostRef': 'host-worker'}}}}}}
        self.m.k = Mock(side_effect=self.k)
        self.m.w = Mock(side_effect=lambda *args: json.dumps({'items': [
            {'spec': {'providerID': 'vxnip://' + h['status']['claim']['uid']}}
            for h in self.hosts.values() if h['status'].get('claim')]}))
        self.m.nvke = Mock(side_effect=self.nvke)
        self.command = Mock(side_effect=self.command_run)
        self.addCleanup(patch.stopall)
        patch.object(remove.install, 'command', self.command).start()
        patch.object(remove.install.node, 'machine_identity', return_value='local').start()
        patch('sys.stdout', new_callable=io.StringIO).start()
        self.r = remove.Removal(self.m, 1)

    def reset(self, short):
        host = self.hosts['host-' + short]; claim = host['status']['claim']
        data = {'machineID': encoded(host['spec']['machineID']), 'ownerUID': encoded(claim['uid']), 'phase': encoded('Complete')}
        self.tasks[short] = {'metadata': {'labels': {'vxnip.nvke.dev/agent-host': 'host-' + short}}, 'data': data}
        host['status']['claim'] = None; self.infra.pop(short, None)

    def k(self, *args, **kw):
        if args[:2] == ('config', 'current-context'):
            return 'kind-vxnip-test'
        if args[1] == 'vxniphost':
            return json.dumps(self.hosts.get(args[2]))
        if args[1] == 'vxniphosts':
            return json.dumps({'items': list(self.hosts.values())})
        if args[1].startswith('vxnipmachines.'):
            return json.dumps({'items': list(self.infra.values())})
        if args[1] == 'secrets':
            return json.dumps({'items': list(self.tasks.values())})
        if args[1] == 'secret':
            if args[2] in self.identities:
                return json.dumps(self.identities[args[2]])
            for short in ('cp', 'worker'):
                request = {'action': 'reset-nvke', 'machineID': self.hosts['host-' + short]['spec']['machineID'], 'ownerUID': 'allocation-' + short}
                digest = remove.hashlib.sha256(json.dumps(request, separators=(',', ':')).encode()).hexdigest()
                if args[2] == 'vxnip-task-' + digest[:48]:
                    return json.dumps(self.tasks.get(short))
            return 'null'
        raise AssertionError(args)

    def nvke(self, *args):
        if args[:2] == ('get', 'clusters'):
            return json.dumps([{'name': 'vxnip-w-test', 'id': 'cluster-id'}] if self.cluster_exists else [])
        if args[:2] == ('get', 'nodepools'):
            return json.dumps([self.pool] if self.pool_exists else [])
        if args[:2] == ('delete', 'nodepool'):
            self.events.append(('delete-worker',))
            if self.finish_reset:
                self.reset('worker'); self.pool_exists = False
                if self.retire_on_release:
                    self.retire_worker()
            return ''
        if args[:2] == ('delete', 'cluster'):
            self.assertIsNone(self.hosts['host-worker']['status']['claim'])
            self.events.append(('delete-cp',))
            if self.finish_reset:
                self.reset('cp'); self.cluster_exists = False
            return ''
        raise AssertionError(args)

    def retire_worker(self):
        host = self.hosts['host-worker']
        self.assertIsNone(host['status']['claim'])
        host['metadata']['annotations'] = {'vxnip.nvke.dev/agent-retired': 'true'}
        mid = host['spec']['machineID']
        self.identities['vxnip-agent-' + mid[:32]] = {'data': {
            'machineID': encoded(mid), 'retired': encoded('true'), 'revoked': encoded('true')}}

    def command_run(self, args, **kw):
        self.events.append(tuple(args))
        if 'delete' in args and 'cluster' in args and str(args[0]).endswith('/kind'):
            self.assertFalse(self.cluster_exists)
            self.assertEqual(len(self.infra), 0)
            self.kind_exists = False
        return SimpleNamespace(returncode=0, stdout='')

    def cp_resources(self):
        resources = {kind: {'id': kind, 'name': 'owned-' + kind, 'created': None} for kind in ('container', 'volume', 'network')}
        self.r.docker = Mock(side_effect=lambda kind, name: resources[kind])
        return resources

    def test_worker_exit_waits_for_receipt_and_disables_reallocation(self):
        remove.execute(self.m, 'worker', yes=True)
        self.assertTrue(self.m.state['slots']['worker-1']['disabled'])
        self.assertEqual(self.m.state['lifecycle']['workers']['worker-1']['phase'], 'complete')
        self.assertFalse(self.m.state['reconcilePaused'])
        self.assertIsNotNone(self.hosts['host-cp']['status']['claim'])
        self.assertFalse(any(event[:2] == ('docker', 'rm') for event in self.events))

    def test_offline_worker_retains_manager_and_receipts_for_retry(self):
        self.finish_reset = False
        with patch.object(remove.time, 'sleep'), patch.object(remove.time, 'monotonic', side_effect=itertools.count()):
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                remove.execute(self.m, 'worker', yes=True, timeout=1)
        self.assertTrue(self.m.state['reconcilePaused'])
        self.assertTrue(self.kind_exists)
        self.assertNotIn(('delete-cp',), self.events)
        self.assertIsNotNone(self.hosts['host-worker']['status']['claim'])
        self.finish_reset = True
        remove.execute(self.m, 'worker', yes=True)
        self.assertEqual(self.m.state['lifecycle']['workers']['worker-1']['phase'], 'complete')

    def test_no_reset_receipt_cannot_announce_release(self):
        snapshot = self.r.capture('host-worker')
        self.hosts['host-worker']['status']['claim'] = None; self.infra.pop('worker')
        self.assertFalse(self.r.released(snapshot))

    def test_failed_reset_is_actionable_and_keeps_ownership(self):
        snapshot = self.r.capture('host-worker'); self.reset('worker')
        self.tasks['worker']['data']['phase'] = encoded('Failed')
        with self.assertRaisesRegex(RuntimeError, 'Local cleanup failed'):
            self.r.released(snapshot)

    def test_changed_host_or_new_claim_does_not_pass_old_receipt(self):
        snapshot = self.r.capture('host-worker')
        self.hosts['host-worker']['status']['claim']['uid'] = 'new-allocation'
        with self.assertRaisesRegex(ValueError, 'new allocation'):
            self.r.released(snapshot)
        self.hosts['host-worker']['metadata']['uid'] = 'replaced-host'
        with self.assertRaisesRegex(ValueError, 'identity changed'):
            self.r.released(snapshot)

    def test_foreign_pool_target_is_not_deleted(self):
        self.pool['infra']['machineTemplate']['spec']['template']['spec']['hostRef'] = 'foreign'
        with self.assertRaisesRegex(ValueError, 'another machine'):
            self.r.worker('worker-1')
        self.assertNotIn(('delete-worker',), self.events)

    def test_cp_deletion_releases_worker_then_cp_before_docker(self):
        self.cp_resources(); self.r.cp()
        worker = self.events.index(('delete-worker',)); cp = self.events.index(('delete-cp',))
        docker = next(i for i, e in enumerate(self.events) if e[:2] == ('docker', 'rm'))
        self.assertLess(worker, cp); self.assertLess(cp, docker)
        self.assertTrue(self.kind_exists)
        self.assertEqual(self.m.state['lifecycle']['cp']['phase'], 'complete')

    def test_cp_interruption_never_deletes_container_before_worker_release(self):
        self.cp_resources(); self.finish_reset = False
        with patch.object(remove.time, 'sleep'), patch.object(remove.time, 'monotonic', side_effect=itertools.count()):
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                self.r.cp()
        self.assertFalse(any(e[:2] == ('docker', 'rm') for e in self.events))

    def test_changed_docker_identity_blocks_deletion_after_agent_cleanup(self):
        resources = self.cp_resources()
        def docker(kind, name):
            value = dict(resources[kind])
            if not self.cluster_exists:
                value['id'] = 'replacement'
            return value
        self.r.docker.side_effect = docker
        with self.assertRaisesRegex(ValueError, 'resource identity changed'):
            self.r.cp()
        self.assertFalse(any(e[:2] == ('docker', 'rm') for e in self.events))

    def test_manager_keeps_provider_until_all_resets_then_deletes_only_kind(self):
        self.cp_resources()
        self.r.management_container = Mock(side_effect=lambda: 'kind-id' if self.kind_exists else None)
        self.r.manager()
        cp = self.events.index(('delete-cp',))
        provider = next(i for i, e in enumerate(self.events) if e[:3] == ('systemctl', 'disable', '--now') and e[-1].endswith('provider.service'))
        kind = next(i for i, e in enumerate(self.events) if str(e[0]).endswith('/kind'))
        self.assertLess(cp, provider); self.assertLess(provider, kind)
        self.assertEqual(self.m.state['lifecycle']['manager']['phase'], 'complete')

    def test_interrupted_service_shutdown_resumes_without_dead_api(self):
        self.m.state['lifecycle'] = {'manager': {'phase': 'services-stopping', 'containerID': 'kind-id'}}
        self.cluster_exists = False; self.infra.clear()
        self.r.management_container = Mock(side_effect=lambda: 'kind-id' if self.kind_exists else None)
        self.m.nvke.side_effect = AssertionError('API is already stopped')
        self.r.manager()
        self.assertFalse(self.kind_exists)

    def test_lost_kind_reply_recovers_without_recreating_management(self):
        self.m.state['lifecycle'] = {'manager': {'phase': 'services-stopped', 'containerID': 'kind-id'}}
        self.r.management_container = Mock(return_value=None)
        self.m.nvke.side_effect = AssertionError('API is already gone')
        self.r.manager()
        self.assertEqual(self.m.state['lifecycle']['manager']['phase'], 'complete')
        self.assertFalse(any(str(e[0]).endswith('/kind') for e in self.events))

    def test_other_business_cluster_blocks_manager_teardown(self):
        self.r.clusters = Mock(return_value=[{'name': 'other-cluster'}])
        self.r.management_container = Mock(return_value='kind-id')
        with self.assertRaisesRegex(ValueError, 'other workload clusters'):
            self.r.manager()
        self.assertNotIn(('delete-cp',), self.events)

    def test_manager_preserves_gateway_until_workers_finish_local_retirement(self):
        self.retire_on_release = False
        self.cp_resources()
        self.r.management_container = Mock(side_effect=lambda: 'kind-id' if self.kind_exists else None)
        with self.assertRaisesRegex(RuntimeError, 'gateway remains online'):
            self.r.manager()
        self.assertTrue(self.kind_exists)
        self.assertFalse(any(e[:3] == ('systemctl', 'disable', '--now') and e[-1].endswith('provider.service') for e in self.events))
        self.assertEqual(self.m.state['lifecycle']['cp']['phase'], 'complete')
        self.retire_worker()
        self.r.manager()
        self.assertFalse(self.kind_exists)

    def test_retired_annotation_alone_is_not_a_revoked_identity_receipt(self):
        self.reset('worker'); self.retire_worker()
        identity = next(iter(self.identities.values()))
        identity['data']['revoked'] = encoded('false')
        with self.assertRaisesRegex(RuntimeError, 'local Agent connections'):
            self.r.require_retired_workers([self.hosts['host-worker']])

    def test_replaced_worker_identity_cannot_authorize_manager_deletion(self):
        self.r.worker('worker-1')
        self.hosts['host-worker']['metadata']['uid']='replacement'
        with self.assertRaisesRegex(ValueError,'identity changed after departure'):
            self.r.require_retired_workers(list(self.hosts.values()))

    def test_full_manager_command_archives_only_after_every_cleanup_and_revocation(self):
        resources={kind:{'id':kind,'name':'owned-'+kind,'created':None} for kind in ('container','volume','network')}
        def archive(m):
            self.assertEqual(m.state['lifecycle']['manager']['phase'],'complete')
            self.assertFalse(self.kind_exists)
            self.events.append(('archive-state',))
        with patch.object(remove.Removal,'docker',side_effect=lambda kind,name:resources[kind]), \
             patch.object(remove.Removal,'management_container',side_effect=lambda:'kind-id' if self.kind_exists else None), \
             patch.object(remove.install,'archive_completed_site',side_effect=archive) as saved:
            remove.execute(self.m,'manager',yes=True)
            saved.assert_called_once_with(self.m)
        self.assertEqual(self.events[-1],('archive-state',))

    def test_repeated_worker_removal_is_a_noop(self):
        self.r.worker('worker-1'); before = list(self.events)
        self.r.worker('worker-1')
        self.assertEqual(before, self.events)

    def test_unused_invitation_is_expired_using_real_server_field_and_cas(self):
        self.m.state['slots']['worker-1'] = {'secret': 'invite'}
        original = {'metadata': {'name': 'invite', 'resourceVersion': '17'}, 'data': {'expires': encoded('2099-01-01T00:00:00Z')}}
        self.m.k = Mock(side_effect=[json.dumps(original), ''])
        self.r.expire_invite('worker-1')
        updated = json.loads(self.m.k.call_args.kwargs['data'])
        self.assertEqual(remove.decoded(updated, 'expires'), '1970-01-01T00:00:00Z')
        self.assertEqual(updated['metadata']['resourceVersion'], '17')

    def test_docker_daemon_failure_is_not_treated_as_a_missing_resource(self):
        self.command.side_effect = RuntimeError('Docker unavailable')
        with self.assertRaisesRegex(RuntimeError, 'Docker unavailable'):
            self.r.docker('container', 'vxnip-w-test-control-plane')

    def test_foreign_docker_owner_is_never_removed(self):
        self.command.side_effect = [SimpleNamespace(stdout='vxnip-w-test-control-plane\n'),
            SimpleNamespace(stdout=json.dumps([{'Name': 'vxnip-w-test-control-plane', 'Config': {'Labels': {remove.install.OWNER: 'foreign'}}}]))]
        with self.assertRaisesRegex(ValueError, 'does not belong to this installation'):
            self.r.docker('container', 'vxnip-w-test-control-plane')

    def test_dry_run_and_rejected_confirmation_do_not_pause_or_delete(self):
        remove.execute(self.m, 'manager', dry_run=True)
        self.m.save.assert_not_called(); self.m.service.assert_not_called(); self.command.assert_not_called()
        with patch('builtins.open', side_effect=[io.StringIO(), io.StringIO('wrong\n')]):
            remove.execute(self.m, 'worker')
        self.m.save.assert_not_called(); self.command.assert_not_called()

    def test_cross_host_state_and_unknown_slot_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Unknown worker slot'):
            remove.execute(self.m, 'worker', 'worker-2', yes=True)
        self.m.state['machineID'] = 'another-machine'
        with self.assertRaisesRegex(ValueError, 'another machine'):
            remove.execute(self.m, 'worker', yes=True)
        self.command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
