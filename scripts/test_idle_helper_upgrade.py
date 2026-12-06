"""Only a known idle legacy helper can be archived during reinstall."""
import hashlib,importlib.util,json,os
from pathlib import Path
from types import SimpleNamespace
import tempfile,unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('idle_helper',ROOT/'scripts/node-install.py')
install=importlib.util.module_from_spec(spec);spec.loader.exec_module(install)

class IdleHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.state=self.root/'journal';self.state.mkdir();self.target=self.root/'usr/local/sbin/vxnip-kubeadm'
        self.target.parent.mkdir(parents=True);self.target.write_bytes(b'known published old helper');self.target.chmod(0o755)
        self.old=hashlib.sha256(self.target.read_bytes()).hexdigest()
        self.worker=object.__new__(install.Installer);self.worker.tree=self.state/'bundle'
        (self.worker.tree/'scripts').mkdir(parents=True)
        (self.worker.tree/'scripts/vxnip-kubeadm').write_bytes(b'current helper');self.new=hashlib.sha256(b'current helper').hexdigest()
        self.worker.journal=self.state/'journal.json';self.worker.reuse_prepared=False
        self.worker.state={'credential':'original credential','steps':{'host':'complete','node':'started'}}
        (self.state/'install.log').write_text('Error: Refusing to replace an existing file: /usr/local/sbin/vxnip-kubeadm\n')
        self.model=self.root/'models.safetensors';self.model.write_bytes(b'precious weights')

    def run_reconcile(self,active=False):
        with patch.object(install,'STATE',self.state),patch.object(install,'ADDRESS_HELPER_SHA256',self.new), \
                patch.object(install,'IDLE_HELPER_VERSIONS',{self.old}),patch.object(install,'preflight') as preflight, \
                patch.object(install.subprocess,'run',return_value=SimpleNamespace(stdout='active\n' if active else 'inactive\n',returncode=0 if active else 3)):
            self.worker.reconcile_idle_helper(self.root)
            return preflight

    def test_known_failure_resumes_with_original_backup_credential_and_models(self):
        self.run_reconcile();self.assertFalse(self.target.exists());self.assertNotIn('node',self.worker.state['steps'])
        self.assertEqual((self.state/('retired-helper-'+self.old)).read_bytes(),b'known published old helper')
        self.assertEqual(self.worker.state['credential'],'original credential');self.assertEqual(self.model.read_bytes(),b'precious weights')
        self.run_reconcile()  # A restart after the archive remains safe.

    def test_unknown_modified_symlink_or_writable_helper_is_never_replaced(self):
        self.target.write_bytes(b'unknown local customization')
        with self.assertRaisesRegex(install.InstallError,'Unknown'):self.run_reconcile()
        self.target.write_bytes(b'known published old helper');self.target.chmod(0o777)
        with self.assertRaisesRegex(install.InstallError,'permissions'):self.run_reconcile()
        self.target.unlink();self.target.symlink_to(self.model)
        with self.assertRaisesRegex(install.InstallError,'permissions'):self.run_reconcile()
        self.assertEqual(self.worker.state['steps']['node'],'started')

    def test_unrelated_partial_failure_and_prepared_runtime_are_not_replayed(self):
        (self.state/'install.log').write_text('another preparation failure')
        self.run_reconcile();self.assertTrue(self.target.exists());self.assertEqual(self.worker.state['steps']['node'],'started')
        (self.state/'install.log').write_text('Error: Refusing to replace an existing file: /usr/local/sbin/vxnip-kubeadm\n')
        unit=self.root/'etc/systemd/system/vxnip-nvke-containerd.service';unit.parent.mkdir(parents=True);unit.touch()
        with self.assertRaisesRegex(install.InstallError,'unconfigured'):self.run_reconcile()
        self.assertTrue(self.target.exists())
        unit.unlink()
        with self.assertRaisesRegex(install.InstallError,'stopped node services'):self.run_reconcile(active=True)
        self.assertTrue(self.target.exists())

    def test_real_source_and_legacy_history_hashes_are_anchored(self):
        self.assertEqual(hashlib.sha256((ROOT/'scripts/vxnip-kubeadm').read_bytes()).hexdigest(),install.ADDRESS_HELPER_SHA256)
        self.assertIn('e27be0a8fc190547e7e9aa3075b2bb65541ce47fbd01fe0b923bd9d5493b2125',install.IDLE_HELPER_VERSIONS)

if __name__=='__main__':unittest.main()
