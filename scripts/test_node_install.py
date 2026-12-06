#!/usr/bin/env python3
import hashlib
import errno
import importlib.util
import io
import os
import pty
import json
from pathlib import Path
import tarfile
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError


def module(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), Path(__file__).with_name(name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


install = module('node-install')


class Response(io.BytesIO):
    def __init__(self, content, status=200, headers=None):
        super().__init__(content)
        self.status, self.headers, self.url = status, headers or {}, 'https://download.test/runtime'


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_runtime_uses_roomy_installation_filesystem_when_system_disk_is_small(self):
        from types import SimpleNamespace
        state=self.root/'state';state.mkdir()
        worker=object.__new__(install.Installer)
        worker.tree=state/'bundle';worker.journal=state/'journal.json';worker.state={'steps':{}};worker.reuse_prepared=False
        def usage(path):return SimpleNamespace(free=(2 if str(path)=='/var/lib' else 20)*1024**3)
        with patch.object(install,'STATE',state),patch.object(install.shutil,'disk_usage',side_effect=usage):
            check,_=worker.node_command('--check');apply,_=worker.node_command('--apply')
        expected=str(state.parent/'.vxnip-node-runtime')
        self.assertEqual(check[-1],expected);self.assertEqual(apply[-1],expected)
        self.assertEqual(json.loads(worker.journal.read_text())['runtimeStorage'],expected)
        with patch.object(install,'STATE',state),patch.object(install.shutil,'disk_usage',return_value=SimpleNamespace(free=40*1024**3)):
            self.assertEqual(worker.node_command('--apply')[0][-1],expected)

    def test_interrupted_preparation_does_not_change_its_original_runtime_root(self):
        from types import SimpleNamespace
        worker=object.__new__(install.Installer);worker.tree=self.root;worker.journal=self.root/'journal.json'
        worker.state={'steps':{'node':'started'}};worker.reuse_prepared=False
        with patch.object(install,'STATE',self.root),patch.object(install.shutil,'disk_usage',return_value=SimpleNamespace(free=2*1024**3)):
            args,_=worker.node_command('--apply')
        self.assertIsNone(worker.state['runtimeStorage']);self.assertEqual(args[-1],str(self.root/'node/artifacts'))

    def test_resume_after_runtime_completion_does_not_require_duplicate_free_space(self):
        state=self.root/'state';state.mkdir();invite=self.root/'invite';invite.write_text('test invitation')
        for phase,required in [('started',True),('complete',False)]:
            (state/'journal.json').write_text(json.dumps({'steps':{'node':phase}}))
            with patch.object(install,'STATE',state),patch.object(install,'CONFIG',self.root/'absent-config'), \
                    patch.object(install.os,'geteuid',return_value=0),patch.object(install.os,'umask'), \
                    patch.object(install,'secure_directory'),patch.object(install,'preflight') as preflight,patch.object(install,'Installer') as worker, \
                    patch.object(sys,'argv',['install-node','--server','https://manager:19443','--invite-file',str(invite)]):
                install.main()
                preflight.assert_called_once_with(check_space=required);worker.return_value.run.assert_called_once()

    def test_architecture_and_asset_selection(self):
        pins = json.loads((Path(__file__).parents[1] / 'config/node-install-runtime.json').read_text())
        for machine, arch in [('x86_64', 'amd64'), ('aarch64', 'arm64')]:
            self.assertEqual(install.architecture(machine), arch)
            for kind in ['runc', 'containerd']:
                self.assertIn(arch, pins[kind][arch]['url'])
                self.assertEqual(len(pins[kind][arch]['sha256']), 64)
        with self.assertRaises(install.InstallError):
            install.architecture('i386')

    def test_address_shorthand_and_invitation_paste_normalization(self):
        self.assertEqual(install.endpoint(' 10.0.0.52 ')[0], 'https://10.0.0.52:19443')
        self.assertEqual(install.endpoint('Manager.Example:19444/')[0], 'https://manager.example:19444')
        self.assertEqual(install.endpoint('https://Manager.Example:443/')[0], 'https://manager.example')
        for value in ['http://manager', 'https://user:pass@manager', 'https://manager/path', 'manager:99999']:
            with self.assertRaises(install.InstallError):
                install.endpoint(value)
        self.assertEqual(install.invitation(' VXNIP1.'+'A'*64+'.'+'B'*64+' '), ('a'*64,'b'*64))

    def switch_fixture(self):
        state = self.root / 'state'; state.mkdir()
        config = self.root / 'connection/config.json'; config.parent.mkdir()
        data = {'endpoint': 'https://old-manager:19443', 'machineID': 'a'*64, 'credential': 'old-private-credential'}
        config.write_text(json.dumps(data))
        (config.parent / 'ca.crt').write_text('old trusted CA')
        return state, config, data

    def test_switch_never_retires_before_new_certificate_is_verified(self):
        state, config, data = self.switch_fixture()
        with patch.object(install, 'STATE', state), patch.object(install, 'CONFIG', config), \
             patch.object(install, 'machine_identity', return_value='a'*64), patch.object(install, 'preflight'), \
             patch.object(install, 'trust_manager', side_effect=install.InstallError('certificate mismatch')), \
             patch.object(install, 'urlopen') as remote, patch.object(install.subprocess, 'run') as local:
            with self.assertRaisesRegex(install.InstallError, 'certificate mismatch'):
                install.switch_manager('https://new-manager:19443', 'vxnip1.'+'b'*64+'.'+'c'*64)
        remote.assert_not_called(); local.assert_not_called()
        self.assertEqual(json.loads(config.read_text()), data)

    def test_switch_retains_connection_while_old_allocation_or_task_exists(self):
        state, config, data = self.switch_fixture()
        with patch.object(install, 'STATE', state), patch.object(install, 'CONFIG', config), \
             patch.object(install, 'machine_identity', return_value='a'*64), patch.object(install, 'preflight'), \
             patch.object(install, 'trust_manager'), patch.object(install.ssl, 'create_default_context'), \
             patch.object(install, 'urlopen', side_effect=HTTPError('https://old-manager', 409, '', {}, io.BytesIO())), \
             patch.object(install.subprocess, 'run') as local:
            with self.assertRaisesRegex(install.InstallError, 'has not released'):
                install.switch_manager('https://new-manager:19443', 'vxnip1.'+'b'*64+'.'+'c'*64)
        local.assert_not_called(); self.assertEqual(json.loads(config.read_text()), data)

    def test_switch_backs_up_retired_identity_and_preserves_downloads(self):
        state, config, data = self.switch_fixture()
        (state / 'journal.json').write_text(json.dumps({'steps': {'host': 'complete', 'node': 'complete'}}))
        (state / 'downloads').mkdir(); (state / 'downloads/runtime').write_bytes(b'verified runtime')
        receipts = self.root / 'receipts'; receipts.mkdir()
        (receipts / 'vxnip-task-completed.json').write_text('{"success":true}')
        retired = self.root / 'retired'
        with patch.object(install, 'STATE', state), patch.object(install, 'CONFIG', config), \
             patch.object(install, 'AGENT_STATE', receipts), patch.object(install, 'RETIRED_STATE', retired), \
             patch.object(install, 'machine_identity', return_value='a'*64), patch.object(install, 'preflight') as preflight, \
             patch.object(install, 'secure_directory', side_effect=lambda p: p.mkdir(parents=True, exist_ok=True)), \
             patch.object(install, 'trust_manager'), patch.object(install.ssl, 'create_default_context'), \
             patch.object(install, 'urlopen', return_value=Response(b'{"retired":true}')), \
             patch.object(install.subprocess, 'run') as local:
            install.switch_manager('https://new-manager:19443', 'vxnip1.'+'b'*64+'.'+'c'*64)
        self.assertEqual(preflight.call_count, 2)
        local.assert_called_once_with(['systemctl', 'disable', '--now', 'vxnip-node-agent.service'], check=True)
        backup = next(retired.iterdir())
        self.assertEqual(json.loads((backup / 'connection/config.json').read_text()), data)
        self.assertTrue((backup / 'journal.json').exists()); self.assertFalse(config.exists())
        self.assertEqual((state / 'downloads/runtime').read_bytes(), b'verified runtime')

    def retirement_patches(self, state, config):
        from contextlib import ExitStack
        context = ExitStack()
        units = self.root/'units'; units.mkdir(exist_ok=True)
        for name in ('nvke-agent.service','nke-agent.service','spire-agent.service','kubelet.service',
                     'vxnip-node-network.service','vxnip-node-install-resume.service','vxnip-ovn-portmap.service',
                     'vxnip-nvke-containerd.service','vxnip-nvke-allocation-recovery.timer','vxnip-nvke-allocation-recovery.service'):
            (units/name).write_text('old installation service')
        for name,value in {'STATE':state,'CONFIG':config,'AGENT_STATE':self.root/'receipts',
                           'RETIRED_STATE':self.root/'retired','SYSTEM_UNITS':units}.items():
            context.enter_context(patch.object(install,name,value))
        context.enter_context(patch.object(install,'machine_identity',return_value='a'*64))
        context.enter_context(patch.object(install,'preflight'))
        context.enter_context(patch.object(install,'secure_directory',side_effect=lambda p:p.mkdir(parents=True,exist_ok=True)))
        context.enter_context(patch.object(install.ssl,'create_default_context'))
        return context

    def test_retirement_disables_all_previous_boot_triggers_without_touching_models(self):
        state,config,_=self.switch_fixture()
        models=self.root/'models';models.mkdir();weights=models/'weights';weights.write_bytes(b'keep me')
        inode=weights.stat().st_ino
        with self.retirement_patches(state,config), \
             patch.object(install,'urlopen',return_value=Response(b'{"retired":true}')), \
             patch.object(install.subprocess,'run') as command:
            install.switch_manager()
        disabled={c.args[0][-1] for c in command.call_args_list if c.args[0][:3]==['systemctl','disable','--now']}
        self.assertEqual(disabled,{'vxnip-node-agent.service','nvke-agent.service','nke-agent.service',
            'spire-agent.service','kubelet.service','vxnip-node-network.service','vxnip-node-install-resume.service',
            'vxnip-ovn-portmap.service','vxnip-nvke-containerd.service',
            'vxnip-nvke-allocation-recovery.timer','vxnip-nvke-allocation-recovery.service'})
        self.assertEqual(weights.read_bytes(),b'keep me');self.assertEqual(weights.stat().st_ino,inode)
        self.assertFalse(config.exists());self.assertFalse((state/'retirement.json').exists())
        self.assertFalse(any(c.args[0][0] in ('docker','apt-get','rm','ssh') for c in command.call_args_list))

    def test_confirmed_retirement_resumes_local_failure_without_contacting_old_manager(self):
        state,config,_=self.switch_fixture()
        with self.retirement_patches(state,config), \
             patch.object(install,'urlopen',return_value=Response(b'{"retired":true}')) as remote, \
             patch.object(install.subprocess,'run',side_effect=OSError('interrupted local stop')):
            with self.assertRaises(OSError):install.switch_manager()
            self.assertTrue(config.exists());self.assertTrue((state/'retirement.json').exists())
            remote.assert_called_once()
        with self.retirement_patches(state,config), \
             patch.object(install,'urlopen',side_effect=AssertionError('manager is now unavailable')) as remote, \
             patch.object(install.subprocess,'run'):
            install.switch_manager()
            remote.assert_not_called()
        self.assertFalse(config.exists())
        self.assertTrue(any((self.root/'retired').glob('*/connection/config.json')))

    def test_lost_connection_archive_reply_finishes_from_private_completion_receipt(self):
        state,config,_=self.switch_fixture()
        archive=install.archive_private
        def lost_reply(source,destination):
            archive(source,destination)
            if source==config.parent:raise OSError('lost reply after durable archive')
        with self.retirement_patches(state,config), \
             patch.object(install,'urlopen',return_value=Response(b'{"retired":true}')), \
             patch.object(install.subprocess,'run'), patch.object(install,'archive_private',side_effect=lost_reply):
            with self.assertRaises(OSError):install.switch_manager()
        self.assertFalse(config.exists());self.assertTrue((state/'retirement.json').exists())
        with self.retirement_patches(state,config), patch.object(install,'urlopen') as remote:
            install.finish_retirement_checkpoint()
            remote.assert_not_called()
        self.assertFalse((state/'retirement.json').exists())

    def test_retirement_checkpoint_selects_original_fallback_disk_after_journal_was_archived(self):
        primary=self.root/'primary';primary.mkdir()
        fallback=self.root/'fallback';fallback.mkdir()
        (fallback/'retirement.json').write_text('{"schema":1}')
        with patch.object(install,'STATE_CANDIDATES',[primary,fallback]):
            self.assertEqual(install.select_state(retiring=True),fallback)

    def test_private_archive_never_overwrites_an_existing_receipt(self):
        source=self.root/'original';source.write_text('new')
        destination=self.root/'saved';destination.write_text('old receipt')
        with self.assertRaisesRegex(install.InstallError,'already exists'):
            install.archive_private(source,destination)
        self.assertEqual(source.read_text(),'new');self.assertEqual(destination.read_text(),'old receipt')

    def test_reinstall_uses_current_embedded_verifier_with_original_gateway_bundle(self):
        state=self.root/'state';state.mkdir()
        tree=self.root/'old-bundle';(tree/'scripts').mkdir(parents=True)
        old=tree/'scripts/verify-prepared-node.py';old.write_text('old verifier without restart support')
        instance=object.__new__(install.Installer);instance.tree=tree
        instance.run_command=Mock()
        with patch.object(install,'STATE',state), patch.object(install,'_VXNIP_PREPARED_SOURCE','current verifier',create=True):
            instance.verify_prepared()
        self.assertEqual((state/'verify-prepared-node.py').read_text(),'current verifier')
        self.assertEqual(old.read_text(),'old verifier without restart support')
        self.assertEqual(instance.run_command.call_args.args[0],['python3',str(state/'verify-prepared-node.py'),
            str(state/'node/artifacts'),'--source-root',str(tree),'--start-runtime'])

    def test_old_successful_retirement_can_finish_boot_cleanup_without_old_manager(self):
        state,config,data=self.switch_fixture()
        with self.retirement_patches(state,config), \
             patch.object(install,'urlopen',return_value=Response(b'{"retired":true}')), \
             patch.object(install.subprocess,'run'):
            install.switch_manager()
        with self.retirement_patches(state,config), patch.object(install.os,'geteuid',return_value=0), \
             patch.object(install,'urlopen',side_effect=AssertionError('old manager is offline')) as remote, \
             patch.object(install.subprocess,'run') as command, patch.object(sys,'argv',['node-install.py','--retire']):
            install.main()
            remote.assert_not_called()
            self.assertTrue(any(c.args[0]==['systemctl','disable','--now','nvke-agent.service'] for c in command.call_args_list))

    def test_unfinished_install_without_agent_configuration_is_not_blindly_retired(self):
        state,config,_=self.switch_fixture();config.unlink()
        (state/'journal.json').write_text('{"steps":{"gpu":"waiting-reboot"}}')
        with self.retirement_patches(state,config), patch.object(install.os,'geteuid',return_value=0), \
             patch.object(install.subprocess,'run') as command, patch.object(sys,'argv',['node-install.py','--retire']):
            with self.assertRaisesRegex(install.InstallError,'installation record remains'):
                install.main()
            command.assert_not_called()

    def test_custom_stop_hook_is_rejected_before_revocation_or_service_changes(self):
        state,config,data=self.switch_fixture()
        with self.retirement_patches(state,config), patch.object(install,'urlopen') as remote, \
             patch.object(install.subprocess,'run') as command:
            dropins=install.SYSTEM_UNITS/'nvke-agent.service.d';dropins.mkdir()
            (dropins/'custom.conf').write_text('ExecStopPost=/usr/local/bin/user-data-hook\n')
            with self.assertRaisesRegex(install.InstallError,'Custom retirement stop hooks'):
                install.switch_manager()
            remote.assert_not_called();command.assert_not_called()
        self.assertEqual(json.loads(config.read_text()),data)

    def test_service_alias_is_disabled_through_its_canonical_unit_once(self):
        state,config,_=self.switch_fixture()
        with self.retirement_patches(state,config), \
             patch.object(install,'urlopen',return_value=Response(b'{"retired":true}')), \
             patch.object(install.subprocess,'run') as command:
            alias=install.SYSTEM_UNITS/'nke-agent.service';alias.unlink()
            alias.symlink_to(install.SYSTEM_UNITS/'nvke-agent.service')
            install.switch_manager()
        disabled=[c.args[0][-1] for c in command.call_args_list]
        self.assertEqual(disabled.count('nvke-agent.service'),1)
        self.assertNotIn('nke-agent.service',disabled)

    def test_real_nonseekable_tty_is_detected(self):
        pid, descriptor = pty.fork()
        if pid == 0:
            os._exit(0 if install.terminal_available() else 1)
        try:
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        finally:
            os.close(descriptor)

    def test_private_archive_crosses_filesystems_without_losing_credentials(self):
        source=self.root/'journal.json'; source.write_text('{"credential":"private"}')
        destination=self.root/'archived.json'
        with patch.object(Path,'rename',side_effect=OSError(errno.EXDEV,'cross-device link')):
            install.archive_private(source,destination)
        self.assertFalse(source.exists())
        self.assertEqual(json.loads(destination.read_text()),{'credential':'private'})
        self.assertEqual(destination.stat().st_mode & 0o777,0o600)

    def test_failed_cross_filesystem_copy_keeps_original_credentials(self):
        source=self.root/'journal.json'; source.write_text('original credentials')
        destination=self.root/'archived.json'
        with patch.object(Path,'rename',side_effect=OSError(errno.EXDEV,'cross-device link')), \
             patch.object(install,'atomic',side_effect=OSError(errno.ENOSPC,'disk full')):
            with self.assertRaises(OSError):
                install.archive_private(source,destination)
        self.assertEqual(source.read_text(),'original credentials')
        self.assertFalse(destination.exists())

    def test_cross_filesystem_connection_directory_is_preserved_completely(self):
        source=self.root/'connection'; source.mkdir()
        (source/'config.json').write_text('private config')
        (source/'ca.crt').write_text('trusted CA')
        destination=self.root/'archived'
        with patch.object(Path,'rename',side_effect=OSError(errno.EXDEV,'cross-device link')), \
             patch.object(install,'secure_directory',side_effect=lambda p:p.mkdir(mode=0o700)):
            install.archive_private(source,destination)
        self.assertFalse(source.exists())
        self.assertEqual((destination/'config.json').read_text(),'private config')
        self.assertEqual((destination/'ca.crt').read_text(),'trusted CA')

    def test_resume_uses_saved_inputs_without_a_terminal(self):
        saved={'endpoint':'https://manager:19443','invitation':'a'*64,'pin':'b'*64,'steps':{}}
        (self.root/'journal.json').write_text(json.dumps(saved))
        with patch.object(install,'STATE',self.root), patch.object(install,'CONFIG',self.root/'config.json'), \
             patch.object(install.os,'geteuid',return_value=0), patch.object(install,'secure_directory'), \
             patch.object(install,'preflight'), patch.object(install,'terminal_available',return_value=False), \
             patch.object(install,'Installer') as constructor, patch.object(sys,'argv',['node-install.py']):
            install.main()
        self.assertEqual(constructor.call_args.args[:2],('https://manager:19443','vxnip1.'+'a'*64+'.'+'b'*64))
        constructor.return_value.run.assert_called_once()

    def test_missing_agent_service_is_restarted_without_reenrollment(self):
        config={'endpoint':'https://manager:19443','machineID':'a'*64,'credential':'secret'}
        path=self.root/'config.json';path.write_text(json.dumps(config))
        with patch.object(install,'CONFIG',path), patch.object(install,'machine_identity',return_value='a'*64), \
             patch.object(install.subprocess,'run') as command, patch.object(install,'wait_for_registration',return_value=True) as online:
            command.return_value.returncode=3
            install.installed_node(config['endpoint'])
        self.assertEqual(path.read_text(),json.dumps(config))
        self.assertIn('enable',command.call_args.args[0])
        self.assertGreater(online.call_args.args[1],0)

    def test_full_corrupt_partial_is_redownloaded_instead_of_range_loop(self):
        data=b'good';target=self.root/'runtime';target.with_suffix('.partial').write_bytes(b'bad!')
        def fetch(request,**_):
            self.assertIsNone(request.get_header('Range'))
            return Response(data)
        with patch.object(install,'urlopen',side_effect=fetch):
            install.download('https://download.test/runtime',target,hashlib.sha256(data).hexdigest(),4)

    def test_manager_update_keeps_verified_original_bundle_after_preparation(self):
        instance=object.__new__(install.Installer)
        instance.server='https://manager:19443';instance.identity='a'*64;instance.node_ip='10.0.0.2';instance.tls=None
        instance.cache=self.root;instance.tree=self.root/'tree'
        original=self.root/'installer.tar.gz';original.write_bytes(b'old verified bundle')
        instance.state={'credential':'c'*64,'invitation':'d'*64,'bundleSHA256':hashlib.sha256(original.read_bytes()).hexdigest(),'steps':{'host':'complete'}}
        metadata={'schema':1,'bundlePath':'/v1/agent/installer-bundle','bundleSHA256':'e'*64,'bundleSize':42}
        with patch.object(install,'urlopen',return_value=Response(json.dumps(metadata).encode())), \
             patch.object(install,'download') as download, patch.object(install,'extract') as extract:
            instance.bootstrap()
        download.assert_not_called();extract.assert_called_once_with(original,instance.tree,4*1024**2)
        self.assertEqual(original.read_bytes(),b'old verified bundle')

    def test_certificate_mismatch_rejected_before_credentials_or_install(self):
        with patch.object(install.ssl, 'get_server_certificate', return_value='untrusted'), \
             patch.object(install.ssl, 'PEM_cert_to_DER_cert', return_value=b'untrusted'), \
             patch.object(install.ssl, 'create_default_context') as context:
            with self.assertRaises(install.InstallError):
                install.trust_manager('manager', 19443, 'a' * 64)
            context.assert_not_called()

    def test_download_reuses_verified_file_and_rejects_corruption(self):
        data = b'verified artifact'
        target = self.root / 'runtime'
        with patch.object(install, 'urlopen', return_value=Response(data)):
            install.download('https://download.test/runtime', target, hashlib.sha256(data).hexdigest(), len(data))
        with patch.object(install, 'urlopen', side_effect=AssertionError('downloaded verified cache')):
            install.download('https://download.test/runtime', target, hashlib.sha256(data).hexdigest(), len(data))
        with patch.object(install, 'urlopen', return_value=Response(b'corrupt')):
            with self.assertRaises(install.InstallError):
                install.download('https://download.test/runtime', self.root/'bad', 'a'*64, 7)
        self.assertFalse((self.root/'bad').exists())

    def test_download_resumes_and_validates_content_range(self):
        data = b'abcdefghij'
        target = self.root/'runtime'
        target.with_suffix('.partial').write_bytes(data[:4])
        def fetch(request, **_):
            self.assertEqual(request.get_header('Range'), 'bytes=4-')
            return Response(data[4:],206,{'Content-Range':'bytes 4-9/10'})
        with patch.object(install,'urlopen',side_effect=fetch):
            install.download('https://download.test/runtime',target,hashlib.sha256(data).hexdigest(),len(data))
        self.assertEqual(target.read_bytes(),data)

    def test_unsafe_archives_rejected(self):
        for name, kind in [('../escape',tarfile.REGTYPE),('/absolute',tarfile.REGTYPE),('link',tarfile.SYMTYPE)]:
            archive=self.root/'bad.tar.gz'
            with tarfile.open(archive,'w:gz') as output:
                item=tarfile.TarInfo(name);item.type=kind
                output.addfile(item)
            with self.assertRaises(install.InstallError):
                install.extract(archive,self.root/'out',1024)
        self.assertFalse((self.root/'out').exists())

    def test_existing_allocation_rejected_without_changes(self):
        (self.root/'etc/kubernetes').mkdir(parents=True)
        (self.root/'etc/os-release').write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
        (self.root/'etc/kubernetes/kubelet.conf').write_text('preserve')
        with self.assertRaises(install.InstallError):
            install.preflight(self.root)
        self.assertEqual((self.root/'etc/kubernetes/kubelet.conf').read_text(),'preserve')

    def test_ubuntu_release_has_no_upper_limit_and_compares_versions_numerically(self):
        (self.root/'etc').mkdir()
        release = self.root/'etc/os-release'
        for version in ['22.04', '24.04', '24.10', '26.04', '30.04']:
            with self.subTest(version=version):
                release.write_text('ID=ubuntu\nVERSION_ID="'+version+'"\n')
                install.preflight(self.root)
        for version in ['20.04', '23.10', 'unknown']:
            release.write_text('ID=ubuntu\nVERSION_ID="'+version+'"\n')
            with self.assertRaises(install.InstallError):
                install.preflight(self.root)
        release.write_text('ID=debian\nVERSION_ID="26.04"\n')
        with self.assertRaises(install.InstallError):
            install.preflight(self.root)

    def test_ambiguous_mutation_not_replayed(self):
        instance=object.__new__(install.Installer)
        instance.state={'steps':{'node':'started'}}
        with self.assertRaises(install.InstallError):
            instance.step('node','prepare',lambda:self.fail('replayed mutation'))

    def test_dependencies_do_not_upgrade_runtimes_drivers_or_remove_packages(self):
        install.validate_apt_plan('Inst libevent-core-2.1-7t64 [old] (new Ubuntu)\nInst openvswitch-switch (new Ubuntu)')
        for change in ['Remv docker.io [old]', 'Inst docker.io [old] (new)', 'Inst nvidia-driver-470 [old] (new)', 'Inst systemd [old] (new)']:
            with self.assertRaises(install.InstallError):
                install.validate_apt_plan(change)

    def test_standalone_script_matches_source_and_bundle_has_no_credentials(self):
        builder=module('build-node-install-script')
        self.assertEqual((Path(__file__).parents[1]/'install-node.sh').read_text(),builder.content())
        packer=module('package-node-installer')
        packer.pack(self.root/'installer.tar.gz')
        packer.pack(self.root/'same-input-different-output-name.tar.gz')
        self.assertEqual((self.root/'installer.tar.gz').read_bytes(),(self.root/'same-input-different-output-name.tar.gz').read_bytes())
        with tarfile.open(self.root/'installer.tar.gz') as archive:
            names=archive.getnames()
        self.assertIn('config/node-artifacts.json',names)
        self.assertIn('scripts/vxnip-node-agent.py',names)
        self.assertIn('scripts/prepare-nvke-worker-common.sh',names)
        self.assertNotIn('scripts/prepare-nvke-baremetal-cloud-init.sh',names)
        self.assertFalse(any(name.endswith(('.key','config.json')) for name in names))


if __name__=='__main__':
    unittest.main()
