"""Exercise the owned host API rule with a stateful fake iptables, without root."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name('ovn-local-gateway.sh')
FAKE = '''#!/usr/bin/env python3
import json,os,pathlib,sys
p=pathlib.Path(os.environ['RULES']); rules=json.loads(p.read_text()); args=sys.argv[1:]
if os.environ.get('IPTABLES_FAIL'):sys.exit(4)
op=args[4]; chain=args[5] if len(args)>5 else None
if op=='-S':
 for r in rules:
  if chain is None or r.startswith('-A '+chain+' '):print(r)
 sys.exit()
tail=args[6:]
rule=' '.join(['-A',chain,*tail])
if op=='-C':sys.exit(0 if rule in rules else 1)
if op=='-I':rules.insert(0,rule)
elif op=='-D':rules.remove(rule)
else:raise AssertionError(args)
p.write_text(json.dumps(rules))
'''


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name); self.rules=self.root/'rules.json'
        self.foreign='-A OUTPUT -d 192.0.2.1/32 -j ACCEPT'
        self.rules.write_text(json.dumps([self.foreign]))
        tool=self.root/'iptables'; tool.write_text(FAKE); tool.chmod(0o700)
        self.env=dict(os.environ,PATH=str(self.root)+':'+os.environ['PATH'],RULES=str(self.rules),
                      VXNIP_CONTROL_PLANE_IP='172.30.96.20',VXNIP_API_SERVICE_IP='10.222.0.1',K8S_NODE_IP='10.0.0.20')

    def run_script(self,mode='install',**env):
        return subprocess.run(['bash',str(SCRIPT),mode],env=dict(self.env,**env),capture_output=True,text=True)

    def current(self): return json.loads(self.rules.read_text())

    def test_idempotent_install_and_stop_preserve_unrelated_rules(self):
        self.assertEqual(self.run_script().returncode,0)
        first=self.current(); self.assertEqual(len(first),3)
        self.assertIn('--to-destination 172.30.96.20:6443',first[0])
        self.assertEqual(self.run_script().returncode,0); self.assertEqual(self.current(),first)
        self.assertEqual(self.run_script('remove').returncode,0)
        self.assertEqual(self.current(),[self.foreign])

    def test_upgrade_replaces_only_owned_endpoint_and_old_stop_keeps_new_rule(self):
        self.assertEqual(self.run_script().returncode,0)
        self.assertEqual(self.run_script(VXNIP_CONTROL_PLANE_IP='172.30.96.21').returncode,0)
        self.assertEqual(len(self.current()),3)
        self.assertIn('--to-destination 172.30.96.21:6443',self.current()[0])
        self.assertEqual(self.run_script('remove').returncode,0)
        self.assertEqual(len(self.current()),3)

    def test_custom_rule_is_retained_and_blocks_before_mutation(self):
        original=[self.foreign,'-A OUTPUT -m comment --comment vxnip-local-service-api -j ACCEPT']
        self.rules.write_text(json.dumps(original))
        self.assertNotEqual(self.run_script().returncode,0)
        self.assertEqual(self.current(),original)

    def test_node_renumbering_replaces_only_the_owned_source_rule(self):
        self.assertEqual(self.run_script().returncode,0)
        self.assertEqual(self.run_script(K8S_NODE_IP='10.0.0.30').returncode,0)
        self.assertEqual(len(self.current()),3)
        source=[r for r in self.current() if '--to-source' in r]
        self.assertEqual(len(source),1)
        self.assertTrue(source[0].endswith('--to-source 10.0.0.30'))
        self.assertIn(self.foreign,self.current())

    def test_invalid_endpoint_or_iptables_error_cannot_claim_success(self):
        for value in ['127.0.0.1','10.01.0.1','300.2.3.4','10.2.3.4; echo nope']:
            self.assertNotEqual(self.run_script(VXNIP_CONTROL_PLANE_IP=value).returncode,0)
        self.assertEqual(self.run_script(IPTABLES_FAIL='yes').returncode,4)
        self.assertEqual(self.current(),[self.foreign])


if __name__=='__main__': unittest.main()
