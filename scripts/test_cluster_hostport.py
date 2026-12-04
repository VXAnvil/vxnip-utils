"""New-cluster HostPort acceptance, cleanup and host-port preservation checks."""
import copy
import json
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

RUNTIME = Path(__file__).resolve().parents[1] / 'skills/vxnip-cluster/scripts'
sys.path.insert(0, str(RUNTIME))
import hostport_check
import verify


class FreshHostPortTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = {'root': str(self.root), 'plan': {'mode': 'create'}}
        self.bindings = [{'node': n, 'node_uid': n + '-uid', 'provider_id': 'vxnip://' + n} for n in ('cp', 'worker')]
        self.nodes = [{'metadata': {'name': b['node'], 'uid': b['node_uid']},
                       'spec': {'providerID': b['provider_id']},
                       'status': {'addresses': [{'type': 'InternalIP', 'address': f'192.0.2.{i+10}'}]}}
                      for i, b in enumerate(self.bindings)]
        self.pods = {}
        self.namespace_uid = 'own-uid'
        self.deleted = False
        self.failed = False
        self.replaced = False

    def command(self, args, data=None):
        if 'nodes' in args:
            return json.dumps({'items': self.nodes})
        if 'node' in args:
            node = copy.deepcopy(next(n for n in self.nodes if n['metadata']['name'] == args[args.index('node') + 1]))
            if self.replaced:
                node['metadata']['uid'] = 'replaced'
            return json.dumps(node)
        if 'create' in args and '-f' in args:
            obj = json.loads(data)
            if obj['kind'] == 'Namespace':
                return json.dumps({'metadata': {'name': 'own-namespace', 'uid': 'own-uid'}})
            self.pods[obj['metadata']['name']] = obj
            return 'created'
        if 'configmap' in args or 'wait' in args:
            return ''
        if 'delete' in args:
            self.deleted = True; return ''
        if 'namespace' in args:
            return json.dumps({'metadata': {'uid': self.namespace_uid}})
        if 'logs' in args:
            name = args[args.index('logs') + 1]
            return json.dumps({'state': 'reserved', 'port': 45000 + int(name.split('-')[-1])})
        if 'exec' in args:
            return json.dumps({'passed': not self.failed, 'checks': {c: not self.failed for c in hostport_check.CHECKS}})
        if 'pod' in args:
            name = args[args.index('pod') + 1]
            p = copy.deepcopy(self.pods[name])
            p['metadata']['uid'] = name + '-uid'
            p['status'] = {'containerStatuses': [{'imageID': 'sha256:fixture'}]}
            return json.dumps(p)
        raise AssertionError(args)

    def verify(self):
        with patch.object(hostport_check, 'run', side_effect=self.command):
            return hostport_check.verify(self.settings, self.bindings)

    def test_every_node_including_control_plane_gets_three_mappings_and_cleanup(self):
        result = self.verify()
        self.assertTrue(result['passed']); self.assertTrue(self.deleted)
        self.assertEqual({r['node'] for r in result['results']}, {'cp', 'worker'})
        for i, node in enumerate(self.nodes):
            ports = [self.pods[f'server-{i}-{j}']['spec']['containers'][0]['ports'][0] for j in range(3)]
            self.assertEqual({p['hostPort'] for p in ports}, {45000 + i})
            self.assertEqual([(p['hostIP'], p['protocol']) for p in ports], [
                ('127.0.0.1', 'TCP'), (f'192.0.2.{i+10}', 'TCP'), (f'192.0.2.{i+10}', 'UDP')])
            self.assertTrue(self.pods[f'client-{i}']['spec']['hostNetwork'])
        for pod in self.pods.values():
            self.assertFalse(pod['spec']['automountServiceAccountToken'])
            self.assertFalse(pod['spec']['containers'][0]['securityContext']['allowPrivilegeEscalation'])
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in (self.root / 'verification-logs').iterdir()))

    def test_existing_mode_and_empty_bindings_never_call_the_cluster(self):
        with patch.object(hostport_check, 'run') as command:
            with self.assertRaisesRegex(ValueError, 'create-mode'):
                hostport_check.verify({'root': str(self.root), 'plan': {'mode': 'existing'}}, self.bindings)
            with self.assertRaisesRegex(ValueError, 'requires verified'):
                hostport_check.verify(self.settings, [])
            command.assert_not_called()

    def test_missing_or_replaced_nodes_fail_before_probe_creation(self):
        self.nodes[0]['metadata']['uid'] = 'another-uid'
        with self.assertRaisesRegex(ValueError, 'identity'):
            self.verify()
        self.assertEqual(self.pods, {})
        self.nodes.pop()
        with self.assertRaisesRegex(ValueError, 'every workload node'):
            self.verify()

    def test_connectivity_failure_prevents_acceptance_and_cleans_own_namespace(self):
        self.failed = True
        with patch.object(hostport_check.time, 'monotonic', side_effect=[0, 61]):
            with self.assertRaisesRegex(ValueError, 'HostPort TCP/UDP'):
                self.verify()
        self.assertTrue(self.deleted)
        self.assertFalse(any(json.loads(p.read_text()).get('passed') for p in (self.root / 'verification-logs').iterdir()))

    def test_namespace_replacement_is_not_deleted(self):
        self.namespace_uid = 'foreign-uid'
        with self.assertRaisesRegex(ValueError, 'namespace identity changed'):
            self.verify()
        self.assertFalse(self.deleted)

    def test_node_replacement_during_acceptance_is_rejected(self):
        self.replaced = True
        with self.assertRaisesRegex(ValueError, 'Node identity'):
            self.verify()
        self.assertTrue(self.deleted)

    def test_hostport_failure_cannot_write_a_ready_result(self):
        settings = {'root': str(self.root), 'plan': {
            'mode': 'create', 'site': 'vxnip-test', 'networks': {'docker': '172.30.91.0/24'}}}
        with patch.object(verify, 'wait_bindings', return_value=self.bindings), \
                patch.object(verify, 'run_probe'), \
                patch.object(verify.egress_check, 'verify', return_value={'passed': True}), \
                patch.object(hostport_check, 'verify', side_effect=ValueError('HostPort failed')):
            with self.assertRaisesRegex(ValueError, 'HostPort failed'):
                verify.main(settings)
        self.assertFalse((self.root / 'result.json').exists())


class ReservationTests(unittest.TestCase):
    def test_unused_tcp_udp_pair_stays_reserved_until_client_exits(self):
        process = subprocess.Popen([sys.executable, '-B', str(RUNTIME / 'hostport_probe.py'), 'reserve'],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(select.select([process.stdout], [], [], 5)[0], 'reservation did not start')
            port = json.loads(process.stdout.readline())['port']
            for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
                with socket.socket(type=kind) as attempt:
                    with self.assertRaises(OSError):
                        attempt.bind(('0.0.0.0', port))
        finally:
            process.terminate(); process.communicate(timeout=5)
        for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
            with socket.socket(type=kind) as attempt:
                attempt.bind(('0.0.0.0', port))


if __name__ == '__main__':
    unittest.main(verbosity=2)
