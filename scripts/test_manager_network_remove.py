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
    def test_cp_route_removal_preserves_unrelated_tailscale_advertisements(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); binary = root/'bin'; binary.mkdir()
            entry = root/'network.sh'
            entry.write_text((ROOT/'scripts/configure-vxnip-manager-network.sh').read_text().replace('$EUID == 0', '1 == 1'))
            layout = root/'layout.env'
            layout.write_text('CLUSTER=vxnip-test-peer-0\nCP_IP=172.30.96.20\nMANAGER_IP=100.100.0.10\nWORKER_IP=\nTRANSPORT=agent\nNETWORK_MODE=tailscale\nTAILSCALE_CP_ROUTE_OWNED=1\n')
            fake = '''import json,os,sys
from pathlib import Path
name=Path(sys.argv[0]).name;args=sys.argv[1:];root=Path(os.environ['NETWORK_TEST'])
with (root/'calls.jsonl').open('a') as f:f.write(json.dumps([name,*args])+'\\n')
if name=='ip':print('[{"dev":"eth0"}]')
elif name=='iptables':sys.exit(1)
elif name=='tailscale' and args[:2]==['debug','prefs']:
 print('{"AdvertiseRoutes":["172.30.96.20/32","192.168.50.99/32"]}')
'''
            for name in ['ip','iptables','systemctl','tailscale']:
                p=binary/name;p.write_text('#!'+sys.executable+'\n'+fake);p.chmod(0o755)
            result=subprocess.run(['bash',str(entry),'--remove',str(layout)],capture_output=True,text=True,
                                  env=dict(os.environ,NETWORK_TEST=str(root),PATH=str(binary)+':'+os.environ['PATH']))
            self.assertEqual(result.returncode,0,result.stderr)
            calls=[json.loads(x) for x in (root/'calls.jsonl').read_text().splitlines()]
            self.assertIn(['tailscale','set','--advertise-routes=192.168.50.99/32'],calls)

    def test_version_two_peer_rules_have_distinct_ownership(self):
        self.test_removal_is_scoped_idempotent_and_never_adds_rules_or_changes_policy(version=2)

    def test_removal_is_scoped_idempotent_and_never_adds_rules_or_changes_policy(self, version=1):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); binary = root / 'bin'; binary.mkdir()
            script = (ROOT / 'scripts/configure-vxnip-manager-network.sh').read_text()
            # Only the effective-root gate is changed in this isolated copy;
            # every privileged program is a double in the temporary PATH.
            script = script.replace('$EUID == 0', '1 == 1')
            entry = root / 'network.sh'; entry.write_text(script)
            layout = root / 'layout.env'
            layout.write_text('CLUSTER=vxnip-unit-peer-1\nCP_IP=172.30.96.20\nMANAGER_IP=192.168.50.10\nWORKER_IP=192.168.50.11\nTRANSPORT=agent\n')
            if version==2:
                layout.write_text(layout.read_text()+'NETWORK_MODE=mixed\nNETWORK_RULES_VERSION=2\n')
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
            if version==2:
                self.assertTrue(all('vxnip-unit-peer-1-peer' in c for c in rules if 'filter' in c))
                self.assertFalse(any(c[0]=='tailscale' for c in calls))
            self.assertTrue(all('172.30.96.20/32' in c for c in rules))
            self.assertTrue(all('192.168.50.11/32' in c for c in rules))
            self.assertFalse(any(c[0] == 'iptables' and any(a in c for a in ('-A', '-I', '-P', '-F')) for c in calls))
            self.assertFalse(any(c[0] == 'sysctl' for c in calls))
            self.assertIn(['systemctl', 'disable', '--now', 'vxnip-unit-peer-1-network.service'], calls)


if __name__ == '__main__':
    unittest.main()
