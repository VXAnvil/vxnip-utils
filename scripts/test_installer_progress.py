"""Check quiet-operation heartbeats and dependency-free shell bootstrap."""
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), ROOT / 'scripts' / (name + '.py'))
    value = importlib.util.module_from_spec(spec); spec.loader.exec_module(value)
    return value


node = module('node-install')
shell = module('installer-shell')


class ProgressTests(unittest.TestCase):
    def test_quiet_operation_emits_heartbeats_and_stops_after_completion(self):
        output = io.StringIO()
        with patch('sys.stdout', output):
            with node.Activity('Preparing dependencies', interval=0.01):
                time.sleep(0.045)
            complete = output.getvalue()
            time.sleep(0.025)
        self.assertGreaterEqual(complete.count('elapsed'), 2)
        self.assertIn('✅ Preparing dependencies', complete)
        self.assertEqual(output.getvalue(), complete)
        self.assertIsNone(getattr(node.Activity.local, 'current', None))

    def test_failed_operation_never_prints_success(self):
        output = io.StringIO()
        with patch('sys.stdout', output):
            with self.assertRaisesRegex(RuntimeError, 'offline'):
                with node.Activity('Waiting for enrollment', interval=0.01):
                    raise RuntimeError('offline')
        self.assertIn('❌ Waiting for enrollment', output.getvalue())
        self.assertNotIn('✅', output.getvalue())

    def test_checkpoint_failure_never_announces_step_success(self):
        value = object.__new__(node.Installer)
        value.state = {'steps': {}}; value.journal = Path('/unused-test-journal')
        output = io.StringIO()
        with patch('sys.stdout', output), patch.object(node, 'save', side_effect=[None, OSError('disk full')]):
            with self.assertRaisesRegex(OSError, 'disk full'):
                value.step('node', 'Preparing node', lambda: None)
        self.assertIn('❌ Preparing node', output.getvalue())
        self.assertNotIn('✅', output.getvalue())

    def test_nested_stage_updates_heartbeat_without_creating_another_thread(self):
        output = io.StringIO()
        with patch('sys.stdout', output):
            with node.Activity('Creating workload CP', interval=0.01) as outer:
                with node.Activity('Waiting for CP enrollment') as inner:
                    self.assertIs(inner.owner, outer)
                    self.assertFalse(hasattr(inner, 'thread'))
                    time.sleep(0.025)
                self.assertEqual(outer.label, 'Creating workload CP')
        self.assertIn('⏳ Waiting for CP enrollment · ', output.getvalue())

    def test_installer_messages_and_prompts_are_english(self):
        for name in ['node-install.py', 'node-gpu.py', 'manager-install.py', 'manager-remove.py', 'manager-upgrade.py', 'installer-shell.py']:
            self.assertNotRegex((ROOT / 'scripts' / name).read_text(), r'[\u3400-\u9fff]', name)

    def test_bash_bootstrap_installs_missing_tools_without_python_or_ssh(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); binary = root / 'bin'; binary.mkdir()
            # A restricted PATH with no python3, curl, Docker or SSH. Only
            # Ubuntu base tools and command doubles are available to Bash.
            for name in ('mktemp', 'chmod', 'sleep', 'env'):
                (binary / name).symlink_to(shutil.which(name))
            fake = '''import json,os,sys,time
from pathlib import Path
root=Path(os.environ['BOOTSTRAP_TEST']);name=Path(sys.argv[0]).name
with (root/'calls.jsonl').open('a') as f:f.write(json.dumps([name,*sys.argv[1:]])+'\\n')
if name=='dpkg-query':sys.exit(1)
time.sleep(0.04)
'''
            for name in ('apt-get', 'dpkg-query'):
                path = binary / name; path.write_text('#!' + sys.executable + '\n' + fake); path.chmod(0o755)
            header = shell.header(node=True).replace('$EUID == 0', '1 == 1')
            # systemd is an OS requirement; the test process does not have it.
            header = header.replace('command -v systemctl >/dev/null', 'true')
            header = header.replace('sleep 1', 'sleep 0.01').replace('elapsed % 10', 'elapsed % 1')
            entry = root / 'bootstrap.sh'; entry.write_text(header + '\nprintf "BOOTSTRAP_DONE\\n"\n')
            env = dict(os.environ, PATH=str(binary), BOOTSTRAP_TEST=str(root))
            result = subprocess.run(['/bin/bash', str(entry)], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('BOOTSTRAP_DONE', result.stdout)
            self.assertIn('elapsed', result.stdout)
            calls = [json.loads(s) for s in (root / 'calls.jsonl').read_text().splitlines()]
            install = next(c for c in calls if c[0] == 'apt-get' and 'install' in c)
            for name in ('python3', 'curl', 'ca-certificates', 'iproute2', 'procps', 'util-linux'):
                self.assertIn(name, install)
            self.assertFalse(any(c[0] in ('ssh', 'scp', 'ssh-keygen', 'docker', 'python3') for c in calls))
            # Header leaves the private bootstrap log available for diagnosis.
            log = next(s.split('private log: ', 1)[1] for s in result.stdout.splitlines() if 'private log:' in s)
            Path(log).unlink()


if __name__ == '__main__':
    unittest.main()
