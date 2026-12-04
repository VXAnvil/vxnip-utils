"""CNI selection, ownership, restart and teardown regressions; no cluster access."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


chain = load('ovn-portmap')
fetch = load('fetch-ovn-portmap')


class PortmapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.directory = self.root / 'net.d'
        self.directory.mkdir()
        self.binary = self.root / 'vxnip-portmap'
        self.binary.write_text('#!/bin/sh\nexit 0\n')
        self.binary.chmod(0o755)
        self.original = {'cniVersion': '1.1.0', 'name': 'ovn-kubernetes',
                         'type': 'ovn-k8s-cni-overlay', 'logLevel': '4'}
        self.source = self.directory / chain.SOURCE
        self.source.write_text(json.dumps(self.original))
        self.output = self.directory / chain.OUTPUT

    def reconcile(self, check=False):
        return chain.reconcile(self.directory, self.binary, check, native_check=lambda: False)

    def test_preserves_ovn_readiness_source_name_and_plugin_configuration(self):
        before = self.source.read_bytes()
        self.reconcile()
        result = json.loads(self.output.read_text())
        self.assertEqual(result['name'], self.original['name'])
        self.assertEqual(result['plugins'][0], self.original)
        self.assertEqual(result['plugins'][1]['capabilities'], {'portMappings': True})
        self.assertEqual(result['plugins'][1]['backend'], 'nftables')
        self.assertTrue(result['plugins'][1]['snat'])
        self.assertEqual(self.source.read_bytes(), before)
        self.assertLess(self.output.name, self.source.name)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o644)

    def test_restart_is_idempotent_and_ovn_log_changes_are_propagated(self):
        self.reconcile()
        inode = self.output.stat().st_ino
        self.reconcile()
        self.assertEqual(self.output.stat().st_ino, inode)
        self.original['logLevel'] = '5'
        self.source.write_text(json.dumps(self.original))
        with self.assertRaisesRegex(ValueError, 'outdated'):
            self.reconcile(check=True)
        self.reconcile()
        self.assertEqual(json.loads(self.output.read_text())['plugins'][0]['logLevel'], '5')
        self.assertEqual(self.reconcile(check=True), 'ready')

    def test_teardown_removes_only_owned_chain_and_rejoin_recreates_it(self):
        self.reconcile()
        self.source.unlink()
        self.assertEqual(self.reconcile(), 'waiting-for-ovn')
        self.assertFalse(self.output.exists())
        self.assertTrue(self.binary.exists())
        self.source.write_text(json.dumps(self.original))
        self.reconcile()
        self.assertTrue(self.output.exists())

    def test_check_never_creates_or_removes_files(self):
        with self.assertRaises(ValueError):
            self.reconcile(check=True)
        self.assertFalse(self.output.exists())
        self.reconcile()
        self.source.unlink()
        with self.assertRaises(ValueError):
            self.reconcile(check=True)
        self.assertTrue(self.output.exists())

    def test_foreign_chain_or_changed_rule_owner_is_never_replaced(self):
        for value in ({'name': 'foreign'}, {**chain.render(self.original), 'plugins': [self.original]}):
            self.output.write_text(json.dumps(value))
            before = self.output.read_bytes()
            with self.assertRaisesRegex(ValueError, 'unowned'):
                self.reconcile()
            self.assertEqual(self.output.read_bytes(), before)

    def test_other_cni_and_missing_binary_block_activation(self):
        other = self.directory / '00-existing.conflist'
        other.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'Another CNI'):
            self.reconcile()
        self.assertFalse(self.output.exists())
        other.unlink()
        self.binary.unlink()
        with self.assertRaisesRegex(ValueError, 'binary'):
            self.reconcile()

    def test_symlinked_source_or_destination_is_not_followed(self):
        target = self.root / 'unrelated'
        target.write_text(json.dumps(self.original))
        self.source.unlink()
        self.source.symlink_to(target)
        with self.assertRaisesRegex(ValueError, 'regular'):
            self.reconcile()
        self.source.unlink()
        self.source.write_text(json.dumps(self.original))
        self.output.symlink_to(target)
        with self.assertRaisesRegex(ValueError, 'regular'):
            self.reconcile()
        self.assertEqual(json.loads(target.read_text()), self.original)

    def test_rollback_preserves_source_and_binary_for_cached_cni_delete(self):
        self.reconcile()
        chain.remove(self.directory)
        self.assertFalse(self.output.exists())
        self.assertTrue(self.source.exists())
        self.assertTrue(self.binary.exists())

    def test_invalid_upstream_archive_is_rejected_before_installation(self):
        archive = self.root / 'bad.tgz'
        archive.write_bytes(b'untrusted')
        for arch in ('arm64', 'amd64'):
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                fetch.install(arch, self.root / ('plugin-' + arch), archive)
            self.assertFalse((self.root / ('plugin-' + arch)).exists())

    def test_existing_binary_is_never_replaced_or_downloaded_over(self):
        before = self.binary.read_bytes()
        with self.assertRaisesRegex(ValueError, 'existing binary'):
            fetch.install('arm64', self.binary)
        self.assertEqual(self.binary.read_bytes(), before)

    def test_invalid_or_secondary_network_source_cannot_activate(self):
        for value in ([], {**self.original, 'name': 'secondary'},
                      {**self.original, 'plugins': []}):
            self.source.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                self.reconcile()
            self.assertFalse(self.output.exists())

    def test_native_ovn_owner_prevents_a_second_hostport_controller(self):
        status = chain.reconcile(self.directory, self.binary, native_check=lambda: True)
        self.assertEqual(status, 'native-ovn-hostport-owner')
        self.assertFalse(self.output.exists())
        self.reconcile()
        before = self.output.read_bytes()
        with self.assertRaisesRegex(ValueError, 'two owners'):
            chain.reconcile(self.directory, self.binary, native_check=lambda: True)
        self.assertEqual(self.output.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
