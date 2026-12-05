"""Offline retirement/reinstall checks; all host commands are doubles."""
import importlib.util
import fcntl
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('retirement_manager', ROOT / 'scripts/manager-install.py')
manager = importlib.util.module_from_spec(spec); spec.loader.exec_module(manager)


class ReinstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'vxnip-test'; self.path.mkdir()
        self.state = {'name': 'vxnip-test', 'cluster': 'vxnip-w-test', 'machineID': 'a'*64,
            'installationID': 'b'*32, 'workers': 1, 'slots': {}, 'siteState': str(self.path/'site'),
            'lifecycle': {'manager': {'phase': 'complete'}, 'cp': {'phase': 'complete'},
                          'workers': {'worker-1': {'phase': 'complete'}}}}
        (self.path/'state.json').write_text(json.dumps(self.state))
        (self.path/'private-receipt').write_text('keep original receipts')
        self.models = self.root/'models'; self.models.mkdir()
        (self.models/'weights').write_bytes(b'precious model data')
        self.model_inode = (self.models/'weights').stat().st_ino
        self.m = manager.Manager(self.path); self.m.logged = Mock()
        self.addCleanup(patch.stopall)
        patch.object(manager.node, 'secure_directory', side_effect=lambda p: p.mkdir(parents=True, exist_ok=True)).start()
        patch.object(manager.node, 'machine_identity', return_value='a'*64).start()
        self.command = patch.object(manager, 'command', return_value=SimpleNamespace(stdout='', returncode=0)).start()
        patch.object(manager, 'SYSTEM_UNITS', self.root/'units').start()
        patch.object(manager, 'NETWORK_CONFIG', self.root/'network').start()
        manager.SYSTEM_UNITS.mkdir(); manager.NETWORK_CONFIG.mkdir()

    def test_completed_site_is_archived_and_original_path_can_be_initialized_again(self):
        archive = manager.archive_completed_site(self.m)
        self.assertFalse(self.path.exists())
        self.assertEqual((archive/'private-receipt').read_text(), 'keep original receipts')
        self.assertEqual(manager.completed_archive(self.path), archive)
        self.path.mkdir()
        self.assertEqual((self.models/'weights').read_bytes(), b'precious model data')
        self.assertEqual((self.models/'weights').stat().st_ino, self.model_inode)
        self.assertFalse(any(c.args[0][0] in ('ssh', 'scp', 'apt-get') or 'prune' in c.args[0] or 'rm' in c.args[0]
                             for c in self.command.call_args_list))

    def test_incomplete_removal_never_moves_state(self):
        self.m.state['lifecycle']['manager']['phase'] = 'services-stopped'
        with self.assertRaisesRegex(ValueError, 'not complete'):
            manager.archive_completed_site(self.m)
        self.command.assert_not_called()
        self.assertTrue((self.path/'state.json').exists())

    def test_live_or_unverifiable_resources_preserve_original_state(self):
        for outcome in [SimpleNamespace(stdout='still-owned-resource', returncode=0), RuntimeError('Docker unavailable')]:
            with self.subTest(outcome=outcome):
                self.command.side_effect = outcome if isinstance(outcome, Exception) else None
                self.command.return_value = outcome
                with self.assertRaises((ValueError, RuntimeError)):
                    manager.archive_completed_site(self.m)
                self.assertTrue((self.path/'state.json').exists())

    def test_active_manager_service_cannot_be_archived(self):
        self.command.side_effect = lambda args, **kw: SimpleNamespace(
            stdout='active' if args[0]=='systemctl' else '', returncode=0)
        with self.assertRaisesRegex(ValueError, 'still active'):
            manager.archive_completed_site(self.m)
        self.assertTrue(self.path.exists())

    def test_wrong_machine_receipt_cannot_be_reused(self):
        self.m.state['machineID'] = 'c'*64
        with self.assertRaisesRegex(ValueError, 'not complete'):
            manager.archive_completed_site(self.m)
        self.command.assert_not_called()

    def peer(self):
        layout = self.path/'peer-0.env'; layout.write_text('CLUSTER=vxnip-test-peer-0\nCP_IP=172.30.96.20\n')
        config = manager.NETWORK_CONFIG/'vxnip-test-peer-0.env'; config.write_bytes(layout.read_bytes())
        unit = manager.SYSTEM_UNITS/'vxnip-test-peer-0-network.service'
        unit.write_text('[Service]\nExecStart=/usr/local/libexec/vxnip-manager-network-control-plane-only --recover '+str(config)+'\n')
        return layout, config, unit

    def test_peer_layout_and_startup_unit_are_archived_for_new_network_settings(self):
        layout, config, unit = self.peer()
        manager.archive_peer_network(self.m, 0)
        self.assertFalse(config.exists()); self.assertFalse(unit.exists())
        self.assertEqual((self.path/'retired-network'/config.name).read_bytes(), layout.read_bytes())
        manager.archive_peer_network(self.m, 0)
        self.m.logged.assert_called_once()
        config.write_text('new site can use a different CP subnet')

    def test_changed_layout_or_custom_unit_is_preserved_before_any_network_command(self):
        layout, config, unit = self.peer()
        unit.write_text(unit.read_text()+'ExecStopPost=/usr/local/bin/user-hook\n')
        with self.assertRaisesRegex(ValueError, 'unit changed'):
            manager.archive_peer_network(self.m, 0)
        self.m.logged.assert_not_called()
        self.assertTrue(config.exists()); self.assertTrue(unit.exists())

    def test_interrupted_peer_file_archive_resumes_without_overwriting_receipts(self):
        layout, config, unit = self.peer()
        archive = manager.node.archive_private
        def fail_unit(source, destination):
            if source == unit:
                raise OSError('simulated interrupted unit archive')
            archive(source, destination)
        with patch.object(manager.node, 'archive_private', side_effect=fail_unit):
            with self.assertRaises(OSError):
                manager.archive_peer_network(self.m, 0)
        manager.archive_peer_network(self.m, 0)
        self.assertFalse(config.exists()); self.assertFalse(unit.exists())
        self.assertEqual((self.path/'retired-network'/config.name).read_bytes(), layout.read_bytes())

    def test_lock_inode_survives_state_archive_and_blocks_concurrent_reinstall(self):
        with manager.manager_lock(self.path) as lock:
            inode = lock.fileno()
            archive = manager.archive_completed_site(self.m)
            self.path.mkdir()
            with self.assertRaisesRegex(ValueError, 'Another manager command'):
                with manager.manager_lock(self.path):
                    self.fail('concurrent installation acquired a new lock')
            self.assertTrue((archive/'state.json').exists())
            self.assertGreaterEqual(inode, 0)
        with manager.manager_lock(self.path):
            pass

    def test_old_lock_is_respected_during_upgrade(self):
        legacy=self.path/'manager.lock';legacy.touch(mode=0o600)
        with legacy.open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError,'older manager command'):
                with manager.legacy_manager_lock(self.path,timeout=0):
                    self.fail('legacy lock was bypassed')

    def test_old_completed_record_is_automatically_archived_by_normal_install(self):
        args=SimpleNamespace(existing_state=None,state=self.path,name='vxnip-test',cluster=None,
            address='192.168.50.20',workers=2,profile='compact',preserve_container=[],gpu_workers=True)
        original=Path.read_text
        def read_text(p,*a,**kw):
            return 'MemTotal: 16777216 kB\n' if str(p)=='/proc/meminfo' else original(p,*a,**kw)
        def command(argv,**kw):
            if argv[0]=='docker':return SimpleNamespace(stdout='',returncode=0)
            if argv[0]=='systemctl':return SimpleNamespace(stdout='inactive',returncode=3)
            if 'address' in argv:return SimpleNamespace(stdout=json.dumps([
                {'ifname':'eth0','addr_info':[{'local':args.address,'prefixlen':24}]}]))
            if 'get' in argv:return SimpleNamespace(stdout=json.dumps([{'prefsrc':args.address}]))
            return SimpleNamespace(stdout=json.dumps([{'dst':'192.168.50.0/24'}]))
        self.command.side_effect=command
        with patch.object(manager,'BASE',self.root), patch.object(manager,'fresh_host'), \
             patch.object(manager.Path,'read_text',autospec=True,side_effect=read_text), \
             patch.object(manager.shutil,'which',return_value='/usr/bin/docker'):
            manager.initialize(args)
        current=json.loads((self.path/'state.json').read_text())
        self.assertNotEqual(current['installationID'],self.state['installationID'])
        self.assertEqual(current['workers'],2);self.assertEqual(current['slots'],{})
        self.assertEqual(current['steps'],{})
        self.assertEqual(json.loads((self.root/'.retired'/('vxnip-test-'+'b'*32)/'state.json').read_text()),self.state)
        self.assertEqual((self.models/'weights').stat().st_ino,self.model_inode)


if __name__ == '__main__':
    unittest.main()
