#!/usr/bin/env python3
"""Behavioral checks for local, invitation-scoped manager provisioning."""
import base64
import importlib.util
import io
import itertools
import json
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'scripts' / (name + '.py'))
    value = importlib.util.module_from_spec(spec); spec.loader.exec_module(value)
    return value


manager = module('manager-install')
network = module('node-network')
builder = module('build-manager-install-script')


class ManagerTests(unittest.TestCase):
    def test_install_restarts_the_coordinator_so_upgrades_run_the_new_recipe(self):
        m=self.fixture(); m.bundle=self.root/'bundle'
        def system_path(value):
            return self.root/'system'/str(value).lstrip('/')
        with patch.object(manager,'Path',side_effect=system_path), patch.object(manager.node,'atomic'), \
                patch.object(manager,'command') as command:
            m.service()
            calls=[c.args[0] for c in command.call_args_list]
            self.assertEqual(calls[-2:],[['systemctl','enable','vxnip-manager-reconcile.service'],
                                        ['systemctl','restart','vxnip-manager-reconcile.service']])
            command.reset_mock();m.service(start=False)
            self.assertEqual([c.args[0] for c in command.call_args_list],[['systemctl','daemon-reload']])

    def test_cp_with_disk_pressure_is_not_reported_as_healthy(self):
        m=object.__new__(manager.Manager)
        node={'metadata':{'labels':{'node-role.kubernetes.io/control-plane':''}},'status':{'conditions':[{'type':'Ready','status':'True'},{'type':'DiskPressure','status':'True'}]}}
        m.w=Mock(side_effect=lambda *args:json.dumps({'items':[node]}))
        self.assertFalse(m.cp_ready());node['status']['conditions'][1]['status']='False';self.assertTrue(m.cp_ready())

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def fixture(self):
        value = object.__new__(manager.Manager)
        value.path = self.root; value.env = {}; value.site = self.root / 'site'
        (value.site / 'agent-control').mkdir(parents=True, exist_ok=True)
        (value.site / 'agent-control/node-installer.tar.gz').write_bytes(b'verified bundle')
        (value.path / 'vxnip-controller').write_bytes(b'verified controller')
        value.state = {'steps': {'cluster': 'complete'}, 'workers': 1, 'name': 'vxnip-test', 'cluster': 'vxnip-w-test',
                       'slots': {}, 'arch':'amd64','address': '192.168.50.10', 'networks': {'cp': '172.30.96.20', 'pod': '10.220.0.0/16'}}
        value.nvke = Mock(side_effect=lambda *args: json.dumps([{'name': 'vxnip-w-test', 'id': 'cluster-id'}] if args[1] == 'clusters' else []))
        value.k = Mock(); value.save = Mock(); value.network_peer = Mock(); value.clear_installer_taint = Mock()
        return value

    def test_standalone_manager_includes_the_vxnip_deploy_target(self):
        with tarfile.open(fileobj=io.BytesIO(builder.payload()), mode='r:gz') as archive:
            names=set(archive.getnames())
        expected={str(p.relative_to(ROOT)) for p in (ROOT/'deploy/vxnip').rglob('*.yaml')}
        self.assertIn('deploy/vxnip/nvke-deploy.yaml', expected)
        self.assertTrue(expected.issubset(names))
        self.assertIn('scripts/prepare-nvke-worker-common.sh', names)

    def test_uninvited_inventory_is_never_enumerated_or_allocated(self):
        value = self.fixture(); value.reconcile()
        value.k.assert_not_called(); value.network_peer.assert_not_called()
        self.assertFalse(any(call.args[:2] == ('create', 'nodepool') for call in value.nvke.call_args_list))

    def test_removed_slot_cannot_be_automatically_reallocated(self):
        value = self.fixture(); value.state['slots']['worker-1'] = {'host': 'host-a', 'disabled': True}
        value.reconcile()
        value.k.assert_not_called(); value.network_peer.assert_not_called()

    def test_paused_or_deleting_site_never_reconciles(self):
        for change in [{'reconcilePaused': True}, {'lifecycle': {'cp': {'phase': 'pending'}}}]:
            value = self.fixture(); value.state.update(change)
            value.reconcile(); value.nvke.assert_not_called()

    def test_install_cannot_recreate_a_deleted_site(self):
        value = self.fixture(); value.state['lifecycle'] = {'cp': {'phase': 'complete'}}
        value.phase = Mock()
        with self.assertRaisesRegex(ValueError, 'teardown'):
            value.install()
        value.phase.assert_not_called()

    def test_only_first_machine_bound_to_this_slot_is_allocated(self):
        value = self.fixture(); machine = 'a' * 64; host = 'host-' + machine[:32]
        value.state['slots']['worker-1'] = {'secret': 'own-invitation', 'code': 'private-code'}
        value.k.return_value = json.dumps({'data': {'machineID': base64.b64encode(machine.encode()).decode()}})
        value.verified_host = Mock(return_value={'metadata': {'name': host}, 'spec': {'nodeIP': '192.168.50.11'}, 'status': {}})
        value.reconcile()
        value.verified_host.assert_called_once_with(host)
        request = json.loads((self.root / 'worker-1.json').read_text())
        self.assertEqual(request['infra']['machineTemplate']['spec']['template']['spec']['hostRef'], host)
        self.assertNotIn('code', value.state['slots']['worker-1'])
        value.network_peer.assert_called_once_with(1, '192.168.50.11')

    def test_existing_foreign_claim_is_retained(self):
        value = self.fixture(); value.state['slots']['worker-1'] = {'host': 'host-a'}
        value.verified_host = Mock(return_value={'spec': {'nodeIP': '192.168.50.11'}, 'status': {'claim': {'name': 'other-cluster-worker'}}})
        with self.assertRaisesRegex(ValueError, 'another cluster'):
            value.reconcile()
        value.network_peer.assert_not_called()

    def test_explicit_upgrade_does_not_recreate_existing_worker_pool(self):
        value = self.fixture(); value.state['slots']['worker-1'] = {'host': 'host-a', 'adopted': True}
        value.verified_host = Mock(return_value={'spec': {'nodeIP': '192.168.50.11'}, 'status': {'claim': {'name': 'vxnip-w-test-worker1'}}})
        value.reconcile()
        value.network_peer.assert_not_called(); value.clear_installer_taint.assert_not_called()
        self.assertFalse((self.root / 'worker-1.json').exists())

    def test_unknown_started_mutation_is_not_replayed(self):
        value = self.fixture(); value.state['steps']['management'] = 'started'; action = Mock()
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            value.phase('management', '启动管理端', action, completed=lambda: False)
        action.assert_not_called()

    def test_wait_timeout_never_prints_success(self):
        value = self.fixture(); output = io.StringIO()
        with patch('sys.stdout', output), patch.object(manager.time, 'monotonic', side_effect=itertools.count()), patch.object(manager.time, 'sleep'):
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                value.wait('Waiting for CP', lambda: False, seconds=1)
        self.assertIn('❌ Waiting for CP', output.getvalue())
        self.assertNotIn('✅', output.getvalue())

    def test_matching_completion_receipt_recovers_lost_reply(self):
        value = self.fixture(); value.state['steps']['management'] = 'started'; action = Mock()
        value.phase('management', '启动管理端', action, completed=lambda: True)
        self.assertEqual(value.state['steps']['management'], 'complete'); action.assert_not_called()

    def test_existing_site_ready_marker_is_not_an_upgrade_receipt(self):
        value = self.fixture(); (value.site / 'ready').touch()
        self.assertFalse(value.management_complete())

    def test_new_recipe_updates_only_provider_after_completed_cluster(self):
        value = self.fixture(); value.state.update(recipeHash='old-recipe')
        value.state['steps'].update(controller='complete', management='complete', **{'cp-runtime': 'complete'})
        value.check_recipe()
        self.assertTrue(value.state['providerUpgrade'])
        self.assertNotIn('controller', value.state['steps']); self.assertNotIn('management', value.state['steps'])
        self.assertEqual(value.state['steps']['cp-runtime'], 'complete')

    def test_new_recipe_does_not_replace_an_interrupted_installation(self):
        value = self.fixture(); value.state.update(recipeHash='old-recipe')
        value.state['steps']['management'] = 'started'
        with self.assertRaisesRegex(ValueError, 'original installer version'):
            value.check_recipe()
        self.assertEqual(value.state['recipeHash'], 'old-recipe')

    def test_network_selection_avoids_lan_and_existing_routes(self):
        value = manager.choose_networks([{'dst': '172.30.96.0/24'}, {'dst': '10.220.0.0/16'}, {'dst': 'default'}])
        self.assertEqual(value['docker'], '172.30.97.0/24'); self.assertEqual(value['pod'], '10.219.0.0/16')

    def test_ready_nodes_do_not_hide_unfinished_address_recovery(self):
        value=self.fixture(); (value.path/'workload.kubeconfig').touch()
        nodes=[{'metadata':{'name':n,'uid':n},'spec':{},'status':{'conditions':[{'type':'Ready','status':'True'}]}} for n in ('cp','worker')]
        value.w=Mock(return_value=json.dumps({'items':nodes}))
        self.assertTrue(value.status()['ready'])
        value.state['addressPendingSlots']={'worker-1':'10.0.0.30'}
        self.assertFalse(value.status()['ready'])
        value.state['addressPendingSlots']={}; value.state['addressRecoveries']={'worker-1':{'phase':'network'}}
        self.assertFalse(value.status()['ready'])
        value.state['addressRecoveries']['worker-1']['phase']='complete'
        self.assertTrue(value.status()['ready'])

    def test_only_a_generated_manager_wrapper_with_proven_local_retirement_is_reusable(self):
        old=self.root/'vxnip-old'
        wrapper='#!/bin/sh\nexec /usr/bin/python3 /opt/vxnip-manager/installers/'+('a'*64)+'/scripts/manager-install.py --state '+str(old)+' "$@"\n'
        with patch.object(manager,'BASE',self.root),patch.object(manager,'completed_archive',return_value=self.root/'archive'):
            self.assertTrue(manager.retired_manager_entrypoint(wrapper))
            old.mkdir();self.assertFalse(manager.retired_manager_entrypoint(wrapper));old.rmdir()
            self.assertFalse(manager.retired_manager_entrypoint(wrapper+'echo custom\n'))
            self.assertFalse(manager.retired_manager_entrypoint(wrapper.replace('/opt/vxnip-manager/installers/','/home/operator/')))
        with patch.object(manager,'BASE',self.root),patch.object(manager,'completed_archive',return_value=None):
            self.assertFalse(manager.retired_manager_entrypoint(wrapper))

    def test_manager_accepts_newer_ubuntu_without_an_upper_version_limit(self):
        for version in [(24, 4), (24, 10), (26, 4), (30, 4)]:
            with self.subTest(version=version), patch.object(manager.os, 'geteuid', return_value=0), \
                 patch.object(manager.node, 'ubuntu_version', return_value=version), patch.object(manager.node, 'preflight'), \
                 patch.object(manager.Path, 'read_text', return_value='MemTotal: 16777216 kB\n'), \
                 patch.object(manager.Path, 'is_file', return_value=True), \
                 patch.object(manager.shutil, 'disk_usage', return_value=SimpleNamespace(free=50*1024**3)), \
                 patch.object(manager, 'command', return_value=SimpleNamespace(stdout=json.dumps([
                     {'ifname':'eth0','addr_info':[{'local':'192.168.50.10'}]}]))):
                manager.fresh_host('192.168.50.10')
        with patch.object(manager.os, 'geteuid', return_value=0), patch.object(manager.node, 'ubuntu_version', return_value=(22, 4)):
            with self.assertRaisesRegex(ValueError, '24.04 or newer'):
                manager.fresh_host('192.168.50.10')

    def test_tailscale_network_layout_tracks_only_new_cp_advertisement(self):
        value = self.fixture(); value.state['address'] = '100.100.0.10'; value.logged = Mock()
        value.network_peer = manager.Manager.network_peer.__get__(value)
        with patch.object(manager, 'command', return_value=SimpleNamespace(stdout='{"AdvertiseRoutes":["192.168.50.99/32"]}')) as call:
            value.network_peer(0, '')
            value.network_peer(0, '')
        call.assert_called_once()
        layout = (value.path/'peer-0.env').read_text()
        self.assertIn('NETWORK_MODE=tailscale\n', layout)
        self.assertIn('TAILSCALE_CP_ROUTE_OWNED=1\n', layout)

    def test_generated_manager_entry_matches_source_and_is_reproducible(self):
        self.assertEqual(builder.payload(), builder.payload())
        self.assertEqual((ROOT / 'install-manager.sh').read_text(), builder.content())
        with tarfile.open(fileobj=io.BytesIO(builder.payload()), mode='r:gz') as archive:
            names = archive.getnames()
            self.assertIn('scripts/node-network.py', names)
            self.assertIn('scripts/manager-upgrade.py', names)
            self.assertIn('scripts/manager-remove.py', names)
            self.assertFalse(any(n.endswith(('.key', '.kubeconfig')) or '/private/' in n or '/__pycache__/' in n for n in names))

    def test_standalone_removal_entry_matches_allowlisted_source(self):
        self.assertEqual((ROOT / 'uninstall.sh').read_text(), builder.content(removal=True))
        self.assertIn("scripts/manager-remove.py", builder.content(removal=True))

    def test_bootstrap_management_explicitly_disables_ssh_backend(self):
        value = self.fixture(); value.bundle = self.root / 'runtime'; value.state['lan'] = '192.168.50.0/24'
        value.logged = Mock(); value.bootstrap_management()
        env = value.logged.call_args.kwargs['env']
        self.assertEqual(env['VXNIP_BOOTSTRAP_TRANSPORT'], 'agent')
        self.assertIn('network.json', env['VXNIP_AGENT_NETWORK_PROFILE'])

    def test_bootstrap_selects_a_native_manifest_instead_of_the_multiplatform_index(self):
        pins=json.loads((ROOT/'config/manager-install-runtime.json').read_text())
        for arch in ('amd64','arm64'):
            value=self.fixture();value.bundle=self.root/'runtime';value.state.update(lan='192.168.50.0/24',arch=arch)
            value.logged=Mock();value.bootstrap_management()
            selected=value.logged.call_args.kwargs['env']['VXNIP_NVKE_CONTROLLER_IMAGE']
            self.assertEqual(selected,pins['nvkeControllerImages'][arch])
            self.assertNotEqual(selected,pins['nvkeControllerImage'])

    def test_upgrade_only_installs_agent_controller_without_initializing_kind(self):
        value = self.fixture(); value.bundle = self.root / 'runtime'; value.state.update(existing=True, lan='192.168.50.0/24')
        value.logged = Mock(); value.bootstrap_management()
        self.assertEqual(Path(value.logged.call_args.args[0][1]).name, 'install-agent-manager.sh')

    def test_compact_profile_caps_management_container_memory(self):
        value = self.fixture(); value.bundle = self.root / 'runtime'; value.state.update(lan='192.168.50.0/24', profile='compact')
        value.logged = Mock(); value.bootstrap_management()
        self.assertEqual(value.logged.call_args.kwargs['env']['VXNIP_MANAGEMENT_MEMORY_LIMIT'], '4g')

    def fresh_arguments(self):
        return SimpleNamespace(existing_state=None, state=self.root / 'fresh', name='vxnip-fresh', cluster=None,
                               address='192.168.50.10', workers=None, profile='compact', preserve_container=[], gpu_workers=False)

    def linux_text(self, path, *args, **kwargs):
        if str(path) == '/proc/meminfo':
            return 'MemTotal: 16777216 kB\n'
        return self.real_read_text(path, *args, **kwargs)

    def test_fresh_manager_without_docker_or_ssh_can_create_installation_record(self):
        args = self.fresh_arguments()
        self.real_read_text = Path.read_text
        def run(argv, **kwargs):
            self.assertNotIn(argv[0], ['docker', 'ssh', 'scp', 'ssh-keygen'])
            if argv[1:6] == ['-j', '-4', 'route', 'get', '1.1.1.1']:
                return SimpleNamespace(stdout=json.dumps([{'prefsrc': '192.168.50.10'}]))
            if 'address' in argv:
                return SimpleNamespace(stdout=json.dumps([{'ifname': 'eth0', 'addr_info': [{'local': '192.168.50.10', 'prefixlen': 24}]}]))
            return SimpleNamespace(stdout=json.dumps([{'dst': '192.168.50.0/24'}]))
        with patch.object(manager, 'BASE', self.root), patch.object(manager.Path, 'read_text', autospec=True, side_effect=self.linux_text), \
             patch.object(manager.shutil, 'which', return_value=None), patch.object(manager, 'command', side_effect=run), \
             patch.object(manager, 'fresh_host') as preflight, \
             patch.object(manager.node, 'secure_directory', side_effect=lambda path: path.mkdir(parents=True, exist_ok=True)), \
             patch.object(manager.node, 'machine_identity', return_value='a' * 64):
            path = manager.initialize(args)
        saved = json.loads((path / 'state.json').read_text())
        self.assertEqual(saved['protectedContainers'], {})
        self.assertEqual(saved['steps'], {})
        preflight.assert_called_once_with('192.168.50.10', compact=True, network_mode='mixed')

    def test_existing_but_unavailable_docker_is_not_treated_as_a_fresh_host(self):
        args = self.fresh_arguments()
        self.real_read_text = Path.read_text
        def run(argv, **kwargs):
            if argv[0] == 'docker':
                self.assertNotIn('check', kwargs)
                raise RuntimeError('Docker daemon unavailable')
            return SimpleNamespace(stdout=json.dumps([{'prefsrc': '192.168.50.10'}]))
        with patch.object(manager, 'BASE', self.root), patch.object(manager.Path, 'read_text', autospec=True, side_effect=self.linux_text), \
             patch.object(manager.shutil, 'which', return_value='/usr/bin/docker'), patch.object(manager, 'command', side_effect=run), \
             patch.object(manager, 'fresh_host'), \
             patch.object(manager.node, 'secure_directory', side_effect=lambda path: path.mkdir(parents=True, exist_ok=True)):
            with self.assertRaisesRegex(RuntimeError, 'Docker daemon unavailable'):
                manager.initialize(args)
        self.assertFalse((args.state / 'state.json').exists())


class NetworkTests(unittest.TestCase):
    def profile(self):
        return {'schema': 1, 'managerIP': '192.168.50.10', 'controlPlaneIP': '172.30.96.20', 'podCIDR': '10.220.0.0/16'}

    def test_site_profile_rejects_public_endpoints_and_overlapping_pods(self):
        for change in [{'managerIP': '8.8.8.8'}, {'controlPlaneIP': '127.0.0.1'}, {'podCIDR': '172.30.0.0/16'}, {'extraRoute': 'default'}]:
            with self.assertRaises(ValueError):
                network.validate(dict(self.profile(), **change))

    def test_route_adds_only_control_plane_host_route(self):
        calls = []
        def execute(args):
            calls.append(args)
            return json.dumps([{'dev': 'eth0'}]) if 'get' in args else '[]'
        network.route(self.profile(), execute)
        self.assertEqual(calls[-1], ['ip', '-4', 'route', 'add', '172.30.96.20/32', 'via', '192.168.50.10', 'dev', 'eth0'])

    def test_route_preflight_is_read_only(self):
        calls = []
        def execute(args):
            calls.append(args)
            return json.dumps([{'dev': 'eth0'}]) if 'get' in args else '[]'
        network.route(self.profile(), execute, check=True)
        self.assertFalse(any('add' in c or 'replace' in c for c in calls))

    def test_tailscale_profile_uses_approved_route_without_static_routes(self):
        profile = network.validate(dict(self.profile(), managerIP='100.100.0.10'))
        calls = []
        def execute(args):
            calls.append(args)
            return '[{"dev":"tailscale0"}]'
        network.route(profile, execute)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c[:5] == ['ip','-j','-4','route','get'] for c in calls))
        def unapproved(args):
            return json.dumps([{'dev':'tailscale0' if args[-1] == profile['managerIP'] else 'eth0'}])
        with self.assertRaisesRegex(ValueError, 'Approve.*172.30.96.20/32'):
            network.route(profile, unapproved)
        with self.assertRaisesRegex(ValueError, 'tailscale0'):
            network.route(profile, lambda _: '[{"dev":"eth0"}]')

    def test_conflicting_route_and_non_lan_manager_are_not_overwritten(self):
        for routes in [[{'gateway': '192.168.50.1', 'dev': 'eth0'}], [{'gateway': '192.168.50.10', 'dev': 'other0'}]]:
            calls = []
            def execute(args):
                calls.append(args)
                return json.dumps([{'dev': 'eth0'}] if 'get' in args else routes)
            with self.assertRaises(ValueError):
                network.route(self.profile(), execute)
            self.assertFalse(any('add' in c or 'replace' in c for c in calls))
        with self.assertRaisesRegex(ValueError, 'LAN'):
            network.route(self.profile(), lambda _: json.dumps([{'dev': 'eth0', 'gateway': '192.168.50.1'}]))

    def test_non_docker_node_does_not_add_firewall_rules(self):
        call = Mock(return_value='-P FORWARD ACCEPT')
        network.egress(self.profile(), call)
        call.assert_called_once()


if __name__ == '__main__':
    unittest.main()
