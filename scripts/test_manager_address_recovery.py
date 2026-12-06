"""Exercise address coordination against fake APIs; never contact a cluster."""
import base64
import copy
import datetime
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace('-','_'),ROOT/'scripts'/(name+'.py'))
    value = importlib.util.module_from_spec(spec); spec.loader.exec_module(value)
    return value


recovery = load('manager-address-recovery')
installer = load('manager-install')
node = load('node-install')


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.net = self.root/'network'; self.net.mkdir()
        self.units = self.root/'units'; self.units.mkdir()
        self.host = {'metadata':{'name':'host-a','uid':'host-uid','resourceVersion':'1'},
            'spec':{'connectionMode':'Agent','managedAddress':True,'machineID':'a'*64,'nodeIP':'10.0.0.20'},
            'status':{'reportedNodeIP':'10.0.0.30','addressRecoveryVersion':1,
                'observedAt':datetime.datetime.now(datetime.timezone.utc).isoformat(),
                'claim':{'name':'infra-a','namespace':'default','uid':'allocation-uid'}}}
        self.infra = {'metadata':{'name':'infra-a','uid':'allocation-uid','namespace':'default','resourceVersion':'1',
            'annotations':{recovery.CAPABLE:'v1:db-id:parent-uid:allocation-uid'},
            'ownerReferences':[{'name':'worker-a','uid':'parent-uid','kind':'Machine','apiVersion':'cluster.x-k8s.io/v1beta2'}]},
            'spec':{'hostRef':'host-a','bootstrapMode':'NVKE'},
            'status':{'initialization':{'provisioned':True},'addresses':[{'type':'InternalIP','address':'10.0.0.20'}]}}
        self.parent = {'metadata':{'name':'worker-a','uid':'parent-uid','annotations':{'nvke.nvidia.com/host-id':'db-id'}},
            'spec':{'clusterName':'tenant','infrastructureRef':{'apiGroup':'infrastructure.cluster.x-k8s.io','kind':'VXNIPMachine','name':'infra-a'}},
            'status':{'nodeRef':{'name':'worker-a'}}}
        self.worker = {'metadata':{'name':'worker-a','uid':'node-uid','resourceVersion':'1'},
            'spec':{'providerID':'vxnip://allocation-uid'},'status':{'addresses':[{'type':'InternalIP','address':'10.0.0.20'}],
                'conditions':[{'type':'Ready','status':'True'}]}}
        self.peer = {'metadata':{'name':'worker-b','uid':'peer-uid'},'spec':{'providerID':'vxnip://peer-allocation'},
            'status':{'conditions':[{'type':'Ready','status':'True'}]}}
        self.secrets = {}; self.events = []
        self.ds = {'metadata':{'uid':'network-uid'},'spec':{'template':{'metadata':{'annotations':{recovery.CNI_MARKER:'v1'}},
            'spec':{'containers':[{'name':'ovnkube-controller','env':[
                {'name':'OVN_ENCAP_IP','valueFrom':{'fieldRef':{'fieldPath':'status.hostIP'}}},
                {'name':'VXNIP_CONTROL_PLANE_IP','value':'172.30.96.20'}]}]}}}}
        self.cni = [{'metadata':{'name':'ovn-old','uid':'old-pod','ownerReferences':[
            {'kind':'DaemonSet','uid':'network-uid','controller':True}]},'spec':{'nodeName':'worker-a'},
            'status':{'hostIP':'10.0.0.20','conditions':[{'type':'Ready','status':'True'}]}}]
        self.m = object.__new__(installer.Manager)
        self.m.path = self.root; self.m.bundle = self.root/'bundle'
        self.m.state = {'name':'vxnip-test','cluster':'tenant','address':'10.0.0.10','networkMode':'mixed',
            'networks':{'cp':'172.30.96.20'},'slots':{'worker-1':{'host':'host-a'}}}
        self.m.k = lambda *args,**kwargs:self.api(False,*args,**kwargs)
        self.m.w = lambda *args,**kwargs:self.api(True,*args,**kwargs)
        self.m.logged = self.logged; self.m.save = Mock()
        self.runtime = SimpleNamespace(command=Mock(return_value=SimpleNamespace(stdout='not-found')),
                                       NETWORK_CONFIG=self.net,SYSTEM_UNITS=self.units)
        self.node = SimpleNamespace(atomic=node.atomic,save=node.save,archive_private=node.archive_private,
            secure_directory=lambda p:p.mkdir(mode=0o700,parents=True,exist_ok=True))
        self.m.network_peer(1,self.host['spec']['nodeIP']); self.events.clear()
        model = self.root/'models/model.safetensors'; model.parent.mkdir(); model.write_bytes(b'precious weights')
        self.model = model; self.inode = model.stat().st_ino

    def logged(self,args,**kwargs):
        self.events.append(('network',args))
        if args[2] == '--install':
            layout = Path(args[3]); name = next(x.split('=',1)[1] for x in layout.read_text().splitlines() if x.startswith('CLUSTER='))
            config = self.net/(name+'.env'); config.write_bytes(layout.read_bytes())
            (self.units/(name+'-network.service')).write_text('[Service]\nExecStart=/usr/local/libexec/vxnip-manager-network --recover '+str(config)+'\n')

    def api(self,workload,*args,**kwargs):
        self.events.append(('workload' if workload else 'management',args))
        if args[:2] == ('delete','--raw'):
            options = json.loads(kwargs['data'])
            uid = options['preconditions']['uid']
            self.assertEqual(options['gracePeriodSeconds'],1)
            self.assertTrue(args[2].endswith('/'+next(p for p in self.cni if p['metadata']['uid']==uid)['metadata']['name']))
            self.cni = [p for p in self.cni if p['metadata']['uid']!=uid]
            return '{}'
        if args[:2] == ('create','-f'):
            value = json.loads(kwargs['data']); value['data'] = {k:base64.b64encode(v.encode()).decode() for k,v in value.pop('stringData').items()}
            self.secrets[value['metadata']['name']] = value; return json.dumps(value)
        resource = args[1]
        if args[0] == 'get':
            if resource.startswith('vxnipmachine.'): value = self.infra
            elif resource.startswith('machines.'): value = self.parent
            elif resource == 'nodes': value = {'items':[self.worker,self.peer]}
            elif resource == 'daemonset': value = self.ds
            elif resource == 'pods': value = {'items':self.cni}
            elif resource == 'vxniphosts': value = {'items':[self.host,*getattr(self,'other_hosts',[])]}
            elif resource == 'secrets': value = {'items':list(self.secrets.values())}
            elif resource == 'secret': value = self.secrets.get(args[2])
            else: raise AssertionError(args)
            return json.dumps(value)
        if args[0] != 'patch': raise AssertionError(args)
        obj = self.worker if workload else self.host if resource == 'vxniphost' else self.infra
        for operation in json.loads(args[args.index('-p')+1]):
            keys = [k.replace('~1','/').replace('~0','~') for k in operation['path'].split('/')[1:]]
            target = obj
            for key in keys[:-1]: target = target[key]
            if operation['op']=='test': self.assertEqual(target.get(keys[-1]),operation['value'])
            elif operation['op']=='remove': del target[keys[-1]]
            else: target[keys[-1]] = copy.deepcopy(operation['value'])
        obj['metadata']['resourceVersion'] = str(int(obj['metadata']['resourceVersion'])+1)
        return json.dumps(obj)

    def step(self):
        return recovery.Recovery(self.m,copy.deepcopy(self.host),1,self.node,self.runtime).step()

    def to_local(self):
        self.step(); self.step(); self.step()
        self.assertEqual(self.m.state['addressRecoveries']['worker-1']['phase'],'nvke')
        record = self.m.state['addressRecoveries']['worker-1']
        self.infra['metadata']['annotations'][recovery.OBSERVED] = record['id']+':10.0.0.30'
        self.step(); self.assertEqual(record['phase'],'local')
        return record

    def test_complete_recovery_resumes_each_phase_and_preserves_allocation_and_models(self):
        record = self.to_local()
        self.assertTrue(self.worker['spec']['unschedulable'])
        self.assertEqual(self.host['spec']['nodeIP'],'10.0.0.20')
        self.step(); task = self.secrets[record['task']]
        request = json.loads(recovery.decoded(task,'request'))
        self.assertEqual(request['action'],'readdress-nvke'); self.assertEqual(request['ownerUID'],'allocation-uid')
        self.assertFalse(any('reset' in str(e) for e in self.events))
        task['data']['phase'] = base64.b64encode(b'Complete').decode()
        self.step(); self.assertEqual(record['phase'],'node')
        self.step(); self.assertEqual(record['phase'],'node')
        self.worker['status']['addresses'][0]['address']='10.0.0.30'
        self.step(); self.assertEqual(record['phase'],'dataplane')
        self.step(); self.assertEqual(record['oldNetworkPods'],['old-pod'])
        self.step(); self.assertFalse(self.cni)
        self.step(); self.assertEqual(record['phase'],'dataplane')
        self.cni = [{'metadata':{'name':'ovn-new','uid':'new-pod','ownerReferences':[
            {'kind':'DaemonSet','uid':'network-uid','controller':True}]},'spec':{'nodeName':'worker-a'},
            'status':{'hostIP':'10.0.0.30','conditions':[{'type':'Ready','status':'True'}]}}]
        self.worker['metadata']['annotations']['k8s.ovn.org/node-encap-ips']='["10.0.0.30"]'
        self.step(); self.assertEqual(record['phase'],'network')
        self.step(); self.assertEqual(record['phase'],'network')
        self.assertEqual(self.host['spec']['nodeIP'],'10.0.0.20')
        directory = self.root/'address-recovery'/record['id']
        proof = {k:record[k] for k in ('id','ownerUID','nodeUID','fromIP','toIP')}
        (directory/'network-result.json').write_text(json.dumps({'identity':proof,'success':True}))
        self.step(); self.assertEqual(self.host['status']['addressRecovery']['phase'],'Verified')
        self.step(); self.assertEqual(record['phase'],'finish')
        with patch.object(installer,'node',self.node): self.step()
        self.assertEqual(record['phase'],'complete')
        self.assertEqual(self.host['spec']['nodeIP'],'10.0.0.30')
        self.assertEqual(self.worker['metadata']['uid'],'node-uid')
        self.assertEqual(self.host['status']['claim']['uid'],'allocation-uid')
        self.assertFalse(self.worker['spec']['unschedulable'])
        self.assertNotIn(recovery.NODE_MARKER,self.worker['metadata']['annotations'])
        self.assertEqual(self.model.read_bytes(),b'precious weights'); self.assertEqual(self.model.stat().st_ino,self.inode)
        self.assertTrue((directory/'old-network/peer-1.env').exists())
        self.assertIn('10.0.0.30',(self.root/'peer-1.env').read_text())
        self.assertFalse(self.step())

    def test_missing_network_contract_blocks_before_cordon(self):
        self.ds['spec']['template']['metadata']['annotations']={}
        with self.assertRaisesRegex(ValueError,'Address-aware OVN'): self.step()
        self.assertFalse(self.worker['spec'].get('unschedulable',False))
        self.assertFalse(any(e[0]=='network' for e in self.events))

    def test_changed_network_owner_or_foreign_cni_pod_is_never_deleted(self):
        self.step(); record=self.m.state['addressRecoveries']['worker-1']; record['phase']='dataplane'
        self.ds['metadata']['uid']='replacement'
        with self.assertRaisesRegex(ValueError,'network owner changed'): self.step()
        self.ds['metadata']['uid']='network-uid'; self.cni[0]['metadata']['ownerReferences'][0]['uid']='foreign'
        with self.assertRaisesRegex(ValueError,'different network owner'): self.step()
        self.assertFalse(any(e[1][:2]==('delete','--raw') for e in self.events))

    def test_replacement_cni_must_have_new_ip_and_encapsulation_before_probes(self):
        self.step(); record=self.m.state['addressRecoveries']['worker-1']; record['phase']='dataplane'
        self.step(); self.step()
        self.cni=[{'metadata':{'name':'new','uid':'new','ownerReferences':[
            {'kind':'DaemonSet','uid':'network-uid','controller':True}]},'spec':{'nodeName':'worker-a'},
            'status':{'hostIP':'10.0.0.20','conditions':[{'type':'Ready','status':'True'}]}}]
        self.step(); self.assertEqual(record['phase'],'dataplane')
        self.cni[0]['status']['hostIP']='10.0.0.30'
        self.step(); self.assertEqual(record['phase'],'dataplane')
        self.worker['metadata']['annotations']['k8s.ovn.org/node-encap-ips']='["10.0.0.30"]'
        self.step(); self.assertEqual(record['phase'],'network')
        deletes=[e for e in self.events if e[1][:2]==('delete','--raw')]
        self.assertEqual(len(deletes),1)

    def test_missing_nvke_capability_leaves_node_and_network_untouched(self):
        self.infra['metadata']['annotations'] = {}
        self.step()
        self.assertNotIn('worker-1',self.m.state['addressRecoveries'])
        self.assertFalse(self.worker['spec'].get('unschedulable',False))
        self.assertFalse(any(e[0]=='network' for e in self.events))

    def test_conflicting_addresses_or_ownership_stop_before_cordon(self):
        self.other_hosts = [{'metadata':{'uid':'foreign'},'spec':{'nodeIP':'10.0.0.30'}}]
        with self.assertRaisesRegex(ValueError,'another host'): self.step()
        self.other_hosts = []; self.infra['metadata']['uid']='foreign'
        with self.assertRaisesRegex(ValueError,'original completed'): self.step()
        self.assertFalse(self.worker['spec'].get('unschedulable',False))

    def test_second_renumbering_and_node_replacement_preserve_checkpoint(self):
        self.step(); original = copy.deepcopy(self.m.state['addressRecoveries']['worker-1'])
        self.host['status']['reportedNodeIP']='10.0.0.40'
        with self.assertRaisesRegex(ValueError,'changed again'): self.step()
        self.assertEqual(self.m.state['addressRecoveries']['worker-1'],original)
        self.host['status']['reportedNodeIP']='10.0.0.30'; self.worker['metadata']['uid']='replacement'
        with self.assertRaisesRegex(ValueError,'identity changed'): self.step()

    def test_local_retry_is_bounded_and_nvke_ack_is_required(self):
        self.step(); self.step(); self.step()
        record = self.m.state['addressRecoveries']['worker-1']
        for _ in range(2): self.step()
        self.assertFalse(self.secrets)
        self.infra['metadata']['annotations'][recovery.OBSERVED]=record['id']+':10.0.0.30'; self.step()
        for attempt in range(1,4):
            self.step(); task=self.secrets[record['task']]
            task['data']['phase']=base64.b64encode(b'Failed').decode()
            if attempt<3: self.step()
            else:
                with self.assertRaisesRegex(ValueError,'failed'): self.step()
        self.assertEqual(len(self.secrets),3); self.assertEqual(self.host['spec']['nodeIP'],'10.0.0.20')

    def test_network_failure_or_wrong_receipt_keeps_original_address_and_cordon(self):
        record=self.to_local(); directory=self.root/'address-recovery'/record['id']
        record['phase']='network'; proof={k:record[k] for k in ('id','ownerUID','nodeUID','fromIP','toIP')}
        receipt=directory/'network-result.json'
        receipt.write_text(json.dumps({'identity':proof,'success':False}))
        with self.assertRaisesRegex(ValueError,'checks failed'): self.step()
        receipt.write_text(json.dumps({'identity':dict(proof,nodeUID='foreign'),'success':True}))
        with self.assertRaisesRegex(ValueError,'identity differs'): self.step()
        self.assertTrue(self.worker['spec']['unschedulable']); self.assertEqual(self.host['spec']['nodeIP'],'10.0.0.20')

    def test_existing_administrator_cordon_is_recorded(self):
        self.worker['spec']['unschedulable']=True; self.step()
        self.assertTrue(self.m.state['addressRecoveries']['worker-1']['wasUnschedulable'])

    def test_lost_verifier_process_is_reported_instead_of_waiting_forever(self):
        record=self.to_local(); record['phase']='network'; record['probeStartedAt']=1
        self.runtime.command.return_value=SimpleNamespace(stdout='loaded')
        with self.assertRaisesRegex(ValueError,'without a receipt'): self.step()

    def test_retirement_archives_only_the_released_generations_staged_network(self):
        self.step(); record=self.m.state['addressRecoveries']['worker-1']
        self.m.state['slots']['worker-1']['disabled']=True
        self.m.state['lifecycle']={'workers':{'worker-1':{'host':{'uid':'host-uid','claim':{'uid':'foreign'}}}}}
        with self.assertRaisesRegex(ValueError,'released allocation'):
            recovery.cleanup_released(self.m,1,self.node,self.runtime)
        self.m.state['lifecycle']['workers']['worker-1']['host']['claim']['uid']='allocation-uid'
        recovery.cleanup_released(self.m,1,self.node,self.runtime)
        self.assertEqual(record['phase'],'cancelled')
        self.assertTrue((self.root/'address-recovery'/record['id']/'retired-network/new-peer.env').exists())
        self.assertEqual(self.model.read_bytes(),b'precious weights')


if __name__=='__main__': unittest.main()
