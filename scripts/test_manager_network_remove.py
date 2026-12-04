"""Run network teardown against command doubles; never touch host networking."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class NetworkRemovalTests(unittest.TestCase):
    def test_removal_is_scoped_idempotent_and_never_adds_rules_or_changes_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); binary = root / 'bin'; binary.mkdir()
            script = (ROOT / 'scripts/configure-vxnip-manager-network.sh').read_text()
            # Only the effective-root gate is changed in this isolated copy;
            # every privileged program is a double in the temporary PATH.
            script = script.replace('$EUID == 0', '1 == 1')
            entry = root / 'network.sh'; entry.write_text(script)
            layout = root / 'layout.env'
            layout.write_text('CLUSTER=vxnip-unit-peer-1\nCP_IP=172.30.96.20\nMANAGER_IP=192.168.50.10\nWORKER_IP=192.168.50.11\nTRANSPORT=agent\n')
            fake = '''import json,os,sys
from pathlib import Path
name=Path(sys.argv[0]).name;args=sys.argv[1:];root=Path(os.environ['NETWORK_TEST'])
with (root/'calls.jsonl').open('a') as f:f.write(json.dumps([name,*args])+'\\n')
if name=='ip': print('[{"dev":"eth0"}]')
elif name=='sysctl': print('0')
elif name=='iptables':
 state=root/'deleted.json';deleted=json.loads(state.read_text()) if state.exists() else []
 if '-C' in args:
  key=[x for x in args if x!='-C'];sys.exit(1 if key in deleted else 0)
 elif '-D' in args:
  deleted.append([x for x in args if x!='-D']);state.write_text(json.dumps(deleted))
 else:sys.exit(99)
'''
            for name in ('ip', 'sysctl', 'iptables', 'systemctl'):
                path = binary / name; path.write_text('#!' + sys.executable + '\n' + fake); path.chmod(0o755)
            env = dict(os.environ, NETWORK_TEST=str(root), PATH=str(binary) + ':' + os.environ['PATH'])
            for _ in range(2):
                result = subprocess.run(['bash', str(entry), '--remove', str(layout)], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            calls = [json.loads(line) for line in (root / 'calls.jsonl').read_text().splitlines()]
            rules = [c for c in calls if c[0] == 'iptables' and '-D' in c]
            self.assertEqual(len(rules), 7)
            self.assertTrue(all('172.30.96.20/32' in c for c in rules))
            self.assertTrue(all('192.168.50.11/32' in c for c in rules))
            self.assertFalse(any(c[0] == 'iptables' and any(a in c for a in ('-A', '-I', '-P', '-F')) for c in calls))
            self.assertFalse(any(c[0] == 'sysctl' for c in calls))
            self.assertIn(['systemctl', 'disable', '--now', 'vxnip-unit-peer-1-network.service'], calls)


if __name__ == '__main__':
    unittest.main()
