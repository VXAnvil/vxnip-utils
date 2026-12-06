"""GPU dependency and reboot behavior without changing a physical host."""
from contextlib import nullcontext
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'scripts' / (name + '.py'))
    value = importlib.util.module_from_spec(spec); spec.loader.exec_module(value)
    return value


gpu = module('node-gpu')
node = module('node-install')
HEALTHY = {'uuids': ['GPU-11111111-2222-3333-4444-555555555555'], 'versions': ['470.256.02']}


class GPUTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = Mock()
        self.value = gpu.GPU(self.root, self.run, lambda path, value: path.write_text(json.dumps(value)),
                             lambda path: path.mkdir(parents=True, exist_ok=True), lambda _: nullcontext(), Mock())
        self.value.boot = Mock(return_value='boot-1')

    def test_cpu_host_skips_all_gpu_packages(self):
        self.value.pci = Mock(return_value=[]); self.value.driver = Mock(return_value=None)
        self.assertFalse(self.value.prepare())
        self.run.assert_not_called()

    def test_off_does_not_even_probe_or_mutate_gpu(self):
        self.value.mode = 'off'; self.value.pci = Mock()
        self.assertFalse(self.value.prepare()); self.value.pci.assert_not_called(); self.run.assert_not_called()

    def test_required_mode_rejects_missing_hardware(self):
        self.value.mode = 'required'; self.value.pci = Mock(return_value=[]); self.value.driver = Mock(return_value=None)
        with self.assertRaisesRegex(RuntimeError, 'no NVIDIA'):
            self.value.prepare()

    def test_existing_gtx_driver_is_preserved_without_install_commands(self):
        self.value.driver = Mock(return_value=HEALTHY)
        self.value.prepare_driver()
        self.run.assert_not_called()
        self.assertEqual(self.value.state['driver'], HEALTHY)

    def fresh_driver(self):
        self.value.driver_packages = Mock(side_effect=[[], ['nvidia-driver-580-server']])
        self.value.apt = Mock()
        self.value.query = Mock(return_value=SimpleNamespace(stdout='nvidia-driver-580-server\n', returncode=0))

    def test_fresh_gpu_uses_ubuntu_hardware_driver_selection(self):
        self.fresh_driver(); self.value.driver = Mock(side_effect=[None, HEALTHY, HEALTHY])
        self.value.prepare_driver()
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0], ['ubuntu-drivers', 'install', '--gpgpu'])
        self.assertEqual(self.value.state['driverPhase'], 'ready')

    def test_driver_install_waits_for_reboot_and_does_not_reinstall_on_same_boot(self):
        self.fresh_driver(); self.value.driver = Mock(return_value=None)
        self.value.reboot_message = Mock(return_value='Reboot; installation resumes automatically.')
        with self.assertRaises(gpu.RebootRequired):
            self.value.prepare_driver()
        self.assertEqual(self.value.state['driverPhase'], 'waiting-reboot')
        self.assertEqual(self.run.call_count, 1)
        with self.assertRaises(gpu.RebootRequired):
            self.value.prepare_driver()
        self.assertEqual(self.run.call_count, 1)

    def test_resume_after_reboot_keeps_driver_and_does_not_run_apt_again(self):
        self.value.state.update(driverPhase='waiting-reboot', driverBoot='boot-0')
        self.value.driver = Mock(return_value=HEALTHY)
        self.value.prepare_driver()
        self.run.assert_not_called(); self.assertEqual(self.value.state['driverPhase'], 'ready')

    def test_unknown_existing_driver_packages_are_not_replaced(self):
        self.value.driver = Mock(return_value=None); self.value.driver_packages = Mock(return_value=['nvidia-driver-470'])
        self.value.query = Mock(return_value=SimpleNamespace(stdout='', returncode=1))
        self.value.reboot_message = Mock(return_value='Reboot required')
        with self.assertRaises(gpu.RebootRequired):
            self.value.prepare_driver()
        self.run.assert_not_called()

    def test_driver_recommendation_missing_never_forces_latest_branch(self):
        self.fresh_driver(); self.value.driver = Mock(return_value=None)
        self.value.query.return_value.stdout = ''
        with self.assertRaisesRegex(RuntimeError, 'no supported'):
            self.value.prepare_driver()
        self.run.assert_not_called()

    def test_utilities_match_open_headless_server_branch(self):
        self.value.state['installedDriverPackages'] = ['nvidia-headless-no-dkms-580-server-open:amd64']
        self.value.apt = Mock(); self.value.driver_utilities()
        self.value.apt.assert_called_once_with(['nvidia-utils-580-server'], allowed=['nvidia-utils-580-server'])

    def test_toolkit_installs_exact_official_package_versions(self):
        self.value.toolkit_ready = Mock(side_effect=[False, True]); self.value.repository = Mock(); self.value.apt = Mock()
        cdi = self.root / 'cdi'
        def run(args, *unused):
            if args[:3] == ['nvidia-ctk', 'cdi', 'generate']:
                (cdi / 'vxnip-nvidia.json').write_text(json.dumps({'kind': 'nvidia.com/gpu', 'devices': [{'name': 'all'}]}))
        self.run.side_effect = run
        with patch.object(gpu, 'CDI_ROOT', cdi):
            self.value.prepare_toolkit()
        packages = self.value.apt.call_args.args[0]
        self.assertEqual(packages, [name + '=1.20.2-1' for name in gpu.TOOLKIT_PACKAGES])
        self.assertEqual(self.value.state['toolkitPhase'], 'ready')
        self.assertFalse(any(call.args[0][:3] == ['nvidia-ctk', 'runtime', 'configure'] for call in self.run.call_args_list))

    def test_working_toolkit_does_not_add_repo_or_upgrade_packages(self):
        self.value.toolkit_ready = Mock(return_value=True); self.value.repository = Mock(); self.value.apt = Mock()
        cdi = self.root / 'cdi'; cdi.mkdir()
        (cdi / 'vxnip-nvidia.json').write_text(json.dumps({'kind': 'nvidia.com/gpu', 'devices': [{'name': 'all'}]}))
        with patch.object(gpu, 'CDI_ROOT', cdi):
            self.value.prepare_toolkit()
        self.value.repository.assert_not_called(); self.value.apt.assert_not_called()

    def test_unsigned_or_rotated_repo_key_is_rejected(self):
        self.value.apt = Mock()
        response = io.BytesIO(b'wrong key'); response.url = gpu.KEY_URL
        with patch.object(gpu.Path, 'glob', return_value=[]), patch.object(gpu, 'urlopen', return_value=response):
            with self.assertRaisesRegex(RuntimeError, 'signing key changed'):
                self.value.repository()
        self.run.assert_not_called()

    def test_toolkit_apt_cannot_replace_driver_or_remove_packages(self):
        for plan in ['Remv nvidia-driver-470 [old]', 'Inst nvidia-driver-580 [old] (new Ubuntu)', 'Inst containerd.io [old] (new Ubuntu)']:
            self.value.query = Mock(return_value=SimpleNamespace(stdout=plan))
            self.run.reset_mock()
            with self.assertRaises(RuntimeError):
                self.value.apt(['nvidia-container-toolkit=1.20.2-1'], allowed=gpu.TOOLKIT_PACKAGES)
            self.assertEqual(self.run.call_count, 1)  # apt metadata only

    def test_matching_gpg_dependency_updates_do_not_require_manual_preparation(self):
        self.value.query = Mock(return_value=SimpleNamespace(stdout='Inst gpgconf [old] (new Ubuntu)\nInst libgcrypt20 [old] (new Ubuntu)'))
        self.value.apt(['gpg'])
        self.assertEqual(self.run.call_count, 2)

    def test_changed_gpu_uuid_is_not_silently_adopted(self):
        self.value.state['driver'] = HEALTHY
        self.value.driver = Mock(return_value={'uuids': ['GPU-00000000-0000-0000-0000-000000000000'], 'versions': ['580.1']})
        with self.assertRaisesRegex(RuntimeError, 'identities changed'):
            self.value.prepare_driver()

    def test_prepared_runtime_checks_binaries_after_restoring_toolkit(self):
        self.value.prepared = True
        self.value.pci = Mock(return_value=['0000:01:00.0'])
        self.value.driver = Mock(return_value=HEALTHY)
        calls = []
        self.value.validate_prepared_runtime = Mock(side_effect=lambda **kw: calls.append(('validate', kw)))
        self.value.prepare_driver = Mock(side_effect=lambda: self.value.save(driver=HEALTHY))
        self.value.prepare_toolkit = Mock(side_effect=lambda: calls.append(('toolkit', {})))
        self.assertTrue(self.value.prepare())
        self.assertEqual(calls, [('validate', {'check_binaries': False}), ('toolkit', {}), ('validate', {})])

    def test_standalone_contains_gpu_code_and_durable_resume_source(self):
        builder = module('build-node-install-script')
        self.assertIn('_VXNIP_GPU_SOURCE = ', builder.content())
        self.assertIn('_VXNIP_INSTALLER_SOURCE = ', builder.content())
        self.assertIn(gpu.KEY_SHA256, builder.content())

    def test_fresh_config_keeps_cpu_default_and_scopes_the_nvidia_wrapper(self):
        import tomllib
        config = tomllib.loads(gpu.GPU_CONFIG)['plugins']['io.containerd.cri.v1.runtime']
        self.assertTrue(config['enable_cdi'])
        self.assertEqual(config['containerd']['default_runtime_name'], 'runc')
        self.assertEqual(config['containerd']['runtimes']['nvidia']['options']['BinaryName'], '/usr/local/libexec/vxnip-nvidia-runtime')

    def runtime_fixture(self, ready=True):
        config, unit = self.root / 'containerd.toml', self.root / 'containerd.service'
        config.write_text(gpu.BASE_CONFIG)
        unit.write_text('ExecStart=/opt/vxnip/runtime/bin/containerd --config /etc/vxnip-nvke/containerd.toml --address /run/vxnip-nvke-containerd/containerd.sock --root /var/lib/vxnip-nvke-containerd --state /run/vxnip-nvke-containerd/state\n')
        self.value.own_file = Mock()
        self.value.atomic_file = Mock(side_effect=lambda path, data, mode: path.write_bytes(data))
        self.value.query = Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps({'status': {'conditions': [{'type': 'RuntimeReady', 'status': ready}]}})))
        return config, unit

    def test_only_fresh_isolated_runtime_is_reconfigured_and_restarted(self):
        config, unit = self.runtime_fixture()
        with patch.object(gpu, 'RUNTIME_CONFIG', config), patch.object(gpu, 'RUNTIME_UNIT', unit), \
             patch.object(gpu.Path, 'lstat', return_value=SimpleNamespace(st_uid=0, st_mode=0o100644)):
            self.value.configure_fresh_runtime()
        self.assertEqual(config.read_text(), gpu.GPU_CONFIG)
        self.run.assert_called_once_with(['systemctl', 'restart', 'vxnip-nvke-containerd.service'])
        wrapper = next(call.args[1] for call in self.value.own_file.call_args_list if call.args[0] == gpu.PRIVATE_WRAPPER)
        self.assertIn(b'NVIDIA_CTK_CONFIG_FILE_PATH=', wrapper)
        self.assertEqual(self.value.state['runtimePhase'], 'ready')

    def test_cri_retries_until_socket_and_runtime_are_ready(self):
        config, unit = self.runtime_fixture()
        ready = self.value.query.return_value
        self.value.query.side_effect = [
            SimpleNamespace(returncode=1, stdout=''),
            SimpleNamespace(returncode=0, stdout=json.dumps({'status': {'conditions': [{'type': 'RuntimeReady', 'status': False}]}})),
            ready,
        ]
        with patch.object(gpu, 'RUNTIME_CONFIG', config), patch.object(gpu, 'RUNTIME_UNIT', unit), \
             patch.object(gpu.Path, 'lstat', return_value=SimpleNamespace(st_uid=0, st_mode=0o100644)), \
             patch.object(gpu.time, 'monotonic', return_value=0), patch.object(gpu.time, 'sleep') as sleep:
            self.value.configure_fresh_runtime()
        self.assertEqual(self.value.query.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.run.assert_called_once_with(['systemctl', 'restart', 'vxnip-nvke-containerd.service'])
        self.assertEqual(self.value.state['runtimePhase'], 'ready')

    def test_selected_external_storage_is_matched_exactly_and_custom_commands_block_restart(self):
        config,unit=self.runtime_fixture()
        selected='/home/.vxnip-node-runtime/containerd'
        unit.write_text(unit.read_text().replace('/var/lib/vxnip-nvke-containerd',selected))
        with patch.object(gpu,'RUNTIME_CONFIG',config),patch.object(gpu,'RUNTIME_UNIT',unit), \
                patch.object(gpu.Path,'lstat',return_value=SimpleNamespace(st_uid=0,st_mode=0o100644)):
            with self.assertRaisesRegex(RuntimeError,'identity differs'):self.value.configure_fresh_runtime()
            self.run.assert_not_called();self.value.configure_fresh_runtime(selected)
            self.assertEqual(self.value.state['runtimePhase'],'ready');self.run.reset_mock()
            unit.write_text(unit.read_text()+'ExecStartPost=/usr/bin/false\n')
            with self.assertRaisesRegex(RuntimeError,'identity differs'):self.value.configure_fresh_runtime(selected)
            self.run.assert_not_called()

    def test_foreign_config_is_not_overwritten_or_restarted(self):
        config, unit = self.runtime_fixture(); config.write_text('foreign config')
        with patch.object(gpu, 'RUNTIME_CONFIG', config), patch.object(gpu, 'RUNTIME_UNIT', unit), \
             patch.object(gpu.Path, 'lstat', return_value=SimpleNamespace(st_uid=0, st_mode=0o100644)):
            with self.assertRaisesRegex(RuntimeError, 'differs'):
                self.value.configure_fresh_runtime()
        self.run.assert_not_called(); self.value.atomic_file.assert_not_called()

    def test_cri_not_ready_does_not_complete_gpu_runtime(self):
        config, unit = self.runtime_fixture(ready=False)
        with patch.object(gpu, 'RUNTIME_CONFIG', config), patch.object(gpu, 'RUNTIME_UNIT', unit), \
             patch.object(gpu.Path, 'lstat', return_value=SimpleNamespace(st_uid=0, st_mode=0o100644)), \
             patch.object(gpu.time, 'monotonic', side_effect=[0, 59, 60]), patch.object(gpu.time, 'sleep') as sleep:
            with self.assertRaisesRegex(RuntimeError, 'not Ready'):
                self.value.configure_fresh_runtime()
        self.assertEqual(self.value.query.call_count, 2)
        sleep.assert_called_once_with(1)
        self.assertEqual(self.value.state['runtimePhase'], 'configuring')

    def test_resume_service_contains_no_invitation_and_only_starts_after_reboot(self):
        value = object.__new__(node.Installer)
        value.journal = self.root / 'journal.json'; value.state = {'steps': {'gpu': 'waiting-reboot'}}
        value.run_command = Mock(); written = {}
        with patch.object(node, 'STATE', self.root), patch.object(node, 'atomic', side_effect=lambda p, data, *args: written.update({p: data})), \
             patch.object(node, 'say'):
            value.enable_resume()
        unit = written[Path('/etc/systemd/system/vxnip-node-install-resume.service')].decode()
        self.assertIn('SuccessExitStatus=75', unit)
        self.assertNotIn('--invite', unit)
        self.assertNotIn('--now', str(value.run_command.call_args_list))
        source = written[self.root / 'resume-installer.py'].decode()
        compile(source, 'resume-installer.py', 'exec')
        self.assertIn('_VXNIP_GPU_SOURCE', source)

    def test_lost_enrollment_reply_disables_boot_resume_after_heartbeat(self):
        config = self.root / 'config.json'
        config.write_text(json.dumps({'endpoint': 'https://manager:19443', 'machineID': 'a' * 64, 'credential': 'private'}))
        journal = self.root / 'journal.json'; journal.write_text(json.dumps({'resumeEnabled': True}))
        with patch.object(node, 'STATE', self.root), patch.object(node, 'CONFIG', config), \
             patch.object(node, 'machine_identity', return_value='a' * 64), \
             patch.object(node, 'wait_for_registration', return_value=True), \
             patch.object(node.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as run, patch.object(node, 'say'):
            node.installed_node('https://manager:19443')
        self.assertFalse(json.loads(journal.read_text())['resumeEnabled'])
        self.assertEqual(run.call_args.args[0], ['systemctl', 'disable', 'vxnip-node-install-resume.service'])

    def test_reboot_exit_preserves_gpu_journal_and_never_marks_success(self):
        value = object.__new__(node.Installer)
        value.journal = self.root / 'journal.json'; value.state = {'steps': {}}; value.gpu_mode = 'auto'
        value.reuse_prepared = False
        value.run_command = Mock(); value.enable_resume = Mock()
        value_gpu = Mock(); value_gpu.prepare.side_effect = gpu.RebootRequired('Reboot required')
        source = SimpleNamespace(GPU=Mock(return_value=value_gpu), RebootRequired=gpu.RebootRequired)
        output = io.StringIO()
        with patch.object(node, 'STATE', self.root), patch.object(node, 'gpu_module', return_value=source), patch('sys.stdout', output):
            with self.assertRaises(node.RebootPending):
                value.prepare_gpu()
        self.assertEqual(json.loads(value.journal.read_text())['steps']['gpu'], 'waiting-reboot')
        self.assertNotIn('✅', output.getvalue())
        value.enable_resume.assert_called_once()


if __name__ == '__main__':
    unittest.main()
