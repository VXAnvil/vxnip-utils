#!/usr/bin/python3
"""Coordinate worker address changes without replacing allocations or model data."""
import base64
import datetime
import hashlib
import json
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
CAPABLE = 'nvke.nvidia.com/address-recovery-capable'
REQUEST = 'vxnip.nvke.dev/address-change'
OBSERVED = 'nvke.nvidia.com/address-observed'
NODE_MARKER = 'vxnip.nvke.dev/address-recovery'
CNI_NAME = 'ovnkube-node-vxnip-baremetal'
CNI_NAMESPACE = 'ovn-kubernetes'
CNI_MARKER = 'vxnip.nvke.dev/address-aware-network'


def decoded(secret, key):
    return base64.b64decode(secret.get('data', {}).get(key, '')).decode()


def patch_object(call, resource, obj, operations, namespace=None, status=False):
    args = ['patch', resource, obj['metadata']['name']]
    if namespace: args += ['-n', namespace]
    if status: args += ['--subresource=status']
    tests = [{'op':'test','path':'/metadata/uid','value':obj['metadata']['uid']},
             {'op':'test','path':'/metadata/resourceVersion','value':obj['metadata']['resourceVersion']}]
    call(*args, '--type=json', '-p', json.dumps(tests + operations))


class Recovery:
    def __init__(self, manager, host, index, node, install):
        self.m, self.host, self.index, self.node, self.install = manager, host, index, node, install
        self.slot = 'worker-' + str(index)
        self.records = self.m.state.setdefault('addressRecoveries', {})
        self.record = self.records.get(self.slot)

    def save(self, phase=None, **fields):
        if phase: self.record['phase'] = phase
        self.record.update(fields); self.m.save()

    def message(self, value):
        messages = self.m.state.setdefault('addressRecoveryMessages', {})
        if messages.get(self.slot) != value:
            messages[self.slot] = value; self.m.save()
            print(self.slot + ': ' + value, flush=True)

    def binding(self):
        claim = self.host['status'].get('claim') or {}
        if not claim or self.host['spec'].get('connectionMode') != 'Agent' or not self.host['spec'].get('managedAddress'):
            raise ValueError('Worker address recovery requires its original Agent claim')
        if self.m.state.get('existing') or self.m.state['slots'][self.slot].get('adopted'):
            raise ValueError('Adopted site addressing requires its original network owner')
        observed = self.host['status'].get('observedAt')
        if not observed or datetime.datetime.fromisoformat(observed.replace('Z','+00:00')).timestamp() < time.time()-120:
            raise ValueError('Waiting for a fresh authenticated address report')
        self.machine = json.loads(self.m.k('get','vxnipmachine.infrastructure.cluster.x-k8s.io',claim['name'],
                                          '-n',claim['namespace'],'-o','json'))
        if self.machine['metadata']['uid'] != claim['uid'] or self.machine['spec'].get('hostRef') != self.host['metadata']['name'] or \
                self.machine['spec'].get('bootstrapMode') != 'NVKE' or self.machine['metadata'].get('deletionTimestamp') or \
                not self.machine.get('status',{}).get('initialization',{}).get('provisioned'):
            raise ValueError('Worker allocation is not the original completed NVKE machine')
        owners = [o for o in self.machine['metadata'].get('ownerReferences',[]) if o['kind']=='Machine' and
                  o['apiVersion'].startswith('cluster.x-k8s.io/')]
        if len(owners) != 1: raise ValueError('Ambiguous CAPI machine owner')
        self.parent = json.loads(self.m.k('get','machines.cluster.x-k8s.io',owners[0]['name'],
                                         '-n',claim['namespace'],'-o','json'))
        ref = self.parent['spec']['infrastructureRef']
        if self.parent['metadata']['uid'] != owners[0]['uid'] or self.parent['metadata'].get('deletionTimestamp') or \
                self.parent['spec']['clusterName'] != self.m.state['cluster'] or ref.get('name') != claim['name'] or \
                ref.get('kind') != 'VXNIPMachine' or ref.get('apiGroup') != 'infrastructure.cluster.x-k8s.io':
            raise ValueError('CAPI machine ownership changed')
        provider = 'vxnip://' + claim['uid']
        nodes = json.loads(self.m.w('get','nodes','-o','json'))['items']
        matches = [n for n in nodes if n.get('spec',{}).get('providerID') == provider]
        if len(matches) != 1 or 'node-role.kubernetes.io/control-plane' in matches[0]['metadata'].get('labels',{}):
            raise ValueError('Address recovery supports the original worker Node only')
        self.worker = matches[0]
        if self.parent.get('status',{}).get('nodeRef',{}).get('name') != self.worker['metadata']['name']:
            raise ValueError('CAPI node reference changed')
        self.peers = [n for n in nodes if n['metadata']['uid'] != self.worker['metadata']['uid'] and
                      any(c['type']=='Ready' and c['status']=='True' for c in n.get('status',{}).get('conditions',[]))]
        if not self.peers: raise ValueError('Waiting for a Ready peer to verify the worker network')
        return claim

    def validate_record(self, claim, target):
        record = self.record
        if record and record['phase'] != 'complete' and any((record['hostUID'] != self.host['metadata']['uid'],
                record['ownerUID'] != claim['uid'], record['nodeUID'] != self.worker['metadata']['uid'], record['toIP'] != target,
                self.host['spec']['nodeIP'] not in (record['fromIP'], record['toIP']))):
            raise ValueError('Address changed again or allocation identity changed; original recovery is preserved')

    def host_phase(self, phase):
        value = {k:self.record[k] for k in ('id','fromIP','toIP','ownerUID')}; value['phase'] = phase
        if self.host['status'].get('addressRecovery') != value:
            patch_object(self.m.k,'vxniphost',self.host,[{'op':'add','path':'/status/addressRecovery','value':value}],status=True)

    def stage_network(self):
        values = {'CLUSTER':self.m.state['name']+'-move-'+self.record['id'], 'CP_IP':self.m.state['networks']['cp'],
                  'MANAGER_IP':self.m.state['address'], 'WORKER_IP':self.record['toIP'],
                  'TRANSPORT':'agent','NETWORK_MODE':'mixed','NETWORK_RULES_VERSION':'2'}
        layout = self.directory/'new-peer.env'
        content = ''.join(k+'='+shlex.quote(v)+'\n' for k,v in values.items())
        if layout.exists() and layout.read_text() != content: raise ValueError('Recovery network layout changed')
        self.node.atomic(layout,content.encode())
        self.m.logged(['bash',str(ROOT/'scripts/configure-vxnip-manager-network.sh'),'--install',str(layout)])

    def prepare_infrastructure(self):
        request = {k:self.record[k] for k in ('id','fromIP','toIP','ownerUID')}
        annotations = dict(self.machine['metadata'].get('annotations',{})); annotations[REQUEST] = json.dumps(request,sort_keys=True)
        if self.machine['metadata'].get('annotations',{}).get(REQUEST) != annotations[REQUEST]:
            patch_object(self.m.k,'vxnipmachine.infrastructure.cluster.x-k8s.io',self.machine,
                         [{'op':'add','path':'/metadata/annotations','value':annotations}], self.machine['metadata']['namespace'])
            return False
        addresses = self.machine.get('status',{}).get('addresses',[])
        expected = [{'type':'InternalIP','address':self.record['toIP']}]
        if addresses != expected:
            if addresses != [{'type':'InternalIP','address':self.record['fromIP']}]:
                raise ValueError('Infrastructure address changed outside this recovery')
            patch_object(self.m.k,'vxnipmachine.infrastructure.cluster.x-k8s.io',self.machine,
                         [{'op':'add','path':'/status/addresses','value':expected}], self.machine['metadata']['namespace'],status=True)
            return False
        return self.machine['metadata'].get('annotations',{}).get(OBSERVED) == self.record['id']+':'+self.record['toIP']

    def task(self):
        address = {k:self.record[k] for k in ('id','fromIP','toIP')}
        address['attempt'] = self.record.get('attempt',1)
        request = {'action':'readdress-nvke','machineID':self.host['spec']['machineID'],
                   'ownerUID':self.record['ownerUID'],'address':address}
        payload = json.dumps(request,separators=(',',':')).encode()
        digest = hashlib.sha256(payload).hexdigest(); name = 'vxnip-task-'+digest[:48]
        secret = json.loads(self.m.k('get','secret',name,'-n','default','--ignore-not-found','-o','json') or 'null')
        if not secret:
            fields = {'request':payload.decode(),'digest':digest,'machineID':request['machineID'],
                      'ownerUID':request['ownerUID'],'phase':'Pending'}
            self.m.k('create','-f','-',data=json.dumps({'apiVersion':'v1','kind':'Secret','metadata':{'name':name,
                'namespace':'default','labels':{'vxnip.nvke.dev/agent-host':self.host['metadata']['name']},
                'ownerReferences':[{'apiVersion':'vxnip.infrastructure.cluster.x-k8s.io/v1alpha1','kind':'VXNIPHost',
                                    'name':self.host['metadata']['name'],'uid':self.host['metadata']['uid']}]},'stringData':fields}))
            self.save(task=name); return False
        if any(decoded(secret,k) != value for k,value in (('digest',digest),('machineID',request['machineID']),('ownerUID',request['ownerUID']))) or \
                secret['metadata'].get('labels',{}).get('vxnip.nvke.dev/agent-host') != self.host['metadata']['name']:
            raise ValueError('Address task identity differs')
        phase = decoded(secret,'phase')
        if phase in ('Failed','Cancelled'):
            if self.record.get('attempt',1) >= 3: raise ValueError('Local address recovery failed; original allocation and checkpoints are retained')
            self.save(attempt=self.record.get('attempt',1)+1); return False
        return phase == 'Complete'

    def network_owner(self):
        ds = json.loads(self.m.w('get','daemonset',CNI_NAME,'-n',CNI_NAMESPACE,'-o','json'))
        template = ds['spec']['template']
        controllers = [c for c in template['spec']['containers'] if c['name']=='ovnkube-controller']
        env = {v['name']:v for v in controllers[0].get('env',[])} if len(controllers)==1 else {}
        field = env.get('OVN_ENCAP_IP',{}).get('valueFrom',{}).get('fieldRef',{})
        if ds['metadata'].get('deletionTimestamp') or template['metadata'].get('annotations',{}).get(CNI_MARKER)!='v1' or \
                field.get('fieldPath')!='status.hostIP' or env.get('VXNIP_CONTROL_PLANE_IP',{}).get('value')!=self.m.state['networks']['cp']:
            raise ValueError('Address-aware OVN configuration is required before worker address recovery')
        if self.record and self.record['phase']!='complete' and self.record.get('networkOwnerUID')!=ds['metadata']['uid']:
            raise ValueError('Original worker network owner changed; recovery checkpoint is preserved')
        return ds['metadata']['uid']

    def refresh_network(self):
        owner = self.network_owner()
        pods = json.loads(self.m.w('get','pods','-n',CNI_NAMESPACE,'-l','app='+CNI_NAME,
            '--field-selector','spec.nodeName='+self.worker['metadata']['name'],'-o','json'))['items']
        for pod in pods:
            refs = [o for o in pod['metadata'].get('ownerReferences',[]) if o.get('controller')]
            if pod['spec'].get('nodeName')!=self.worker['metadata']['name'] or len(refs)!=1 or \
                    refs[0].get('kind')!='DaemonSet' or refs[0].get('uid')!=owner:
                raise ValueError('Worker CNI Pod has a different network owner; no Pod was deleted')
        if 'oldNetworkPods' not in self.record:
            # Persist UIDs before deletion so a resumed pass cannot delete the replacement.
            self.save(oldNetworkPods=[p['metadata']['uid'] for p in pods]); return False
        for pod in pods:
            if pod['metadata']['uid'] not in self.record['oldNetworkPods']: continue
            if not pod['metadata'].get('deletionTimestamp'):
                options = {'apiVersion':'v1','kind':'DeleteOptions','gracePeriodSeconds':1,
                           'preconditions':{'uid':pod['metadata']['uid']}}
                self.m.w('delete','--raw','/api/v1/namespaces/'+CNI_NAMESPACE+'/pods/'+pod['metadata']['name'],
                         '-f','-',data=json.dumps(options))
            return False
        if len(pods)!=1: return False
        pod = pods[0]
        try: encaps = json.loads(self.worker['metadata'].get('annotations',{}).get('k8s.ovn.org/node-encap-ips','[]'))
        except (ValueError,TypeError): return False
        return not pod['metadata'].get('deletionTimestamp') and pod.get('status',{}).get('hostIP')==self.record['toIP'] and \
            any(c['type']=='Ready' and c['status']=='True' for c in pod.get('status',{}).get('conditions',[])) and \
            encaps==[self.record['toIP']]

    def verify_network(self):
        receipt = self.directory/'network-result.json'
        identity = {k:self.record[k] for k in ('id','ownerUID','nodeUID','fromIP','toIP')}
        if receipt.exists():
            result = json.loads(receipt.read_text())
            if result.get('identity') != identity: raise ValueError('Network receipt identity differs')
            if result.get('success'):
                self.install.command(['systemctl','stop','vxnip-address-check-'+self.record['id']+'.service'],check=False)
                return True
            raise ValueError('Post-address network checks failed; node remains cordoned and diagnostics are retained')
        request = self.directory/'network-request.json'
        peer = self.peers[0]
        config = {'identity':identity,'kubectl':str(self.m.bundle/'bin/kubectl'),
                  'kubeconfig':str(self.m.path/'workload.kubeconfig'),'api':'https://'+self.m.state['networks']['cp']+':6443',
                  'nodes':[{'name':n['metadata']['name'],'uid':n['metadata']['uid'],'providerID':n['spec']['providerID']}
                           for n in (self.worker,peer)]}
        if not request.exists(): self.node.save(request,config)
        unit = 'vxnip-address-check-'+self.record['id']
        exists = self.install.command(['systemctl','show',unit+'.service','--property=LoadState','--value'],check=False).stdout.strip()
        if exists == 'masked': raise ValueError('Address verifier service is masked; node remains cordoned')
        if exists == 'loaded':
            active = self.install.command(['systemctl','show',unit+'.service','--property=ActiveState','--value'],check=False).stdout.strip()
            if active in ('failed','inactive') or time.time()-self.record.get('probeStartedAt',time.time()) > 660:
                raise ValueError('Address verifier stopped without a receipt; node remains cordoned and diagnostics are retained')
        else:
            self.save(probeStartedAt=int(time.time()))
            self.install.command(['systemd-run','--unit='+unit,'--property=Type=oneshot','--property=UMask=0077',
                '--property=TimeoutStartSec=600','--property=RemainAfterExit=yes',
                '--setenv=PATH='+str(self.m.bundle/'bin')+':/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                '/usr/bin/python3',str(Path(__file__).resolve()),'--verify',str(request)])
        return False

    def archive_layout(self, layout, destination):
        if not layout.exists(): return
        if layout.is_symlink(): raise ValueError('Peer layout must not be a symlink')
        values = dict(line.split('=',1) for line in layout.read_text().splitlines())
        name = shlex.split(values['CLUSTER'])[0]
        if not re.fullmatch(r'vxnip-[a-z0-9-]+',name): raise ValueError('Invalid recovery unit name')
        config = self.install.NETWORK_CONFIG/(name+'.env'); unit = self.install.SYSTEM_UNITS/(name+'-network.service')
        if config.is_symlink() or (config.exists() and config.read_bytes()!=layout.read_bytes()) or unit.is_symlink():
            raise ValueError('Owned peer configuration changed; original files are preserved')
        if unit.exists() and [x.strip() for x in unit.read_text().splitlines() if x.strip().startswith('Exec')] != [
                'ExecStart=/usr/local/libexec/vxnip-manager-network --recover '+str(config)]:
            raise ValueError('Peer recovery unit has custom commands')
        dropins = unit.with_name(unit.name+'.d')
        if dropins.is_symlink() or dropins.exists() and any(dropins.iterdir()): raise ValueError('Peer has custom service drop-ins')
        self.m.logged(['bash',str(ROOT/'scripts/configure-vxnip-manager-network.sh'),'--remove',str(layout)])
        self.node.secure_directory(destination)
        for source in (config,unit,layout):
            if source.exists(): self.node.archive_private(source,destination/source.name)
        self.install.command(['systemctl','daemon-reload'])

    def step(self):
        target = self.host['status'].get('reportedNodeIP')
        if not target: return False
        if target == self.host['spec'].get('nodeIP') and (not self.record or self.record['phase']=='complete'): return False
        claim = self.binding(); self.validate_record(claim,target)
        if not self.record or self.record['phase']=='complete':
            host_id = self.parent['metadata'].get('annotations',{}).get('nvke.nvidia.com/host-id')
            capability = 'v1:'+str(host_id)+':'+self.parent['metadata']['uid']+':'+claim['uid']
            if self.host['status'].get('addressRecoveryVersion') != 1 or self.machine['metadata'].get('annotations',{}).get(CAPABLE) != capability:
                self.message('Address change detected. Matching node helper and NVKE address observer are required; no allocation or node configuration was changed.')
                return True
            hosts = json.loads(self.m.k('get','vxniphosts','-o','json'))['items']
            if any(h['metadata']['uid'] != self.host['metadata']['uid'] and target in
                   (h['spec'].get('nodeIP'),h.get('status',{}).get('reportedNodeIP')) for h in hosts):
                raise ValueError('Reported address belongs to another host')
            tasks = json.loads(self.m.k('get','secrets','-n','default','-l',
                'vxnip.nvke.dev/agent-host='+self.host['metadata']['name'],'-o','json'))['items']
            if any(decoded(t,'phase') in ('Pending','Running') for t in tasks):
                self.message('Waiting for the original Agent operation before address recovery'); return True
            network_owner = self.network_owner()
            self.record = {'id':secrets.token_hex(16),'hostUID':self.host['metadata']['uid'],'ownerUID':claim['uid'],
                           'nodeUID':self.worker['metadata']['uid'],'fromIP':self.host['spec']['nodeIP'],'toIP':target,
                           'phase':'prepare','wasUnschedulable':self.worker['spec'].get('unschedulable',False),'attempt':1,
                           'networkOwnerUID':network_owner}
            layout = self.m.path/('peer-'+str(self.index)+'.env')
            if layout.is_symlink() or not layout.is_file(): raise ValueError('Original worker peer layout is missing')
            self.record['oldNetworkSHA256'] = hashlib.sha256(layout.read_bytes()).hexdigest()
            self.records[self.slot] = self.record; self.m.save()
        self.directory = self.m.path/'address-recovery'/self.record['id']; self.node.secure_directory(self.directory)
        phase = self.record['phase']
        self.message('Recovering worker address '+self.record['fromIP']+' → '+target+' ('+phase+')')
        if phase == 'prepare':
            annotations = dict(self.worker['metadata'].get('annotations',{})); annotations[NODE_MARKER] = self.record['id']
            patch_object(self.m.w,'node',self.worker,[{'op':'add','path':'/metadata/annotations','value':annotations},
                {'op':'add','path':'/spec/unschedulable','value':True}])
            self.stage_network(); self.host_phase('Prepared'); self.save('nvke')
        elif phase == 'nvke':
            if self.prepare_infrastructure(): self.save('local')
        elif phase == 'local':
            if self.task(): self.host_phase('Applied'); self.save('node')
        elif phase == 'node':
            if any(a['type']=='InternalIP' and a['address']==target for a in self.worker.get('status',{}).get('addresses',[])) and \
                    any(c['type']=='Ready' and c['status']=='True' for c in self.worker.get('status',{}).get('conditions',[])):
                self.save('dataplane')
        elif phase == 'dataplane':
            if self.refresh_network(): self.save('network')
        elif phase == 'network':
            if self.verify_network(): self.host_phase('Verified'); self.save('commit')
        elif phase == 'commit':
            if self.host['spec']['nodeIP'] != target:
                patch_object(self.m.k,'vxniphost',self.host,[{'op':'replace','path':'/spec/nodeIP','value':target}])
            self.save('finish')
        elif phase == 'finish':
            original = self.m.path/('peer-'+str(self.index)+'.env')
            if not self.record.get('oldNetworkArchived'):
                proof = original if original.exists() else self.directory/'old-network'/original.name
                if not proof.is_file() or hashlib.sha256(proof.read_bytes()).hexdigest() != self.record['oldNetworkSHA256']:
                    raise ValueError('Original network layout no longer matches its private checkpoint')
                self.archive_layout(original,self.directory/'old-network'); self.save(oldNetworkArchived=True)
            self.m.state['slots'][self.slot]['networkRulesVersion'] = 2; self.m.save()
            self.m.network_peer(self.index,target,rule_version=2)
            self.archive_layout(self.directory/'new-peer.env',self.directory/'staged-network')
            if self.worker['metadata'].get('annotations',{}).get(NODE_MARKER) == self.record['id']:
                operations = [{'op':'remove','path':'/metadata/annotations/'+NODE_MARKER.replace('/','~1')}]
                if not self.record['wasUnschedulable']:
                    operations.append({'op':'add','path':'/spec/unschedulable','value':False})
                patch_object(self.m.w,'node',self.worker,operations)
            self.m.state.get('addressPendingSlots',{}).pop(self.slot,None)
            self.save('complete',completedAt=int(time.time()))
            self.message('Worker address recovery verified; original allocation, node identity and model data preserved.')
        return True


def run_verification(path):
    config = json.loads(path.read_text()); result = {'identity':config['identity'],'success':False,'checkedAt':int(time.time())}
    kubectl = config['kubectl']; base = [kubectl,'--kubeconfig',config['kubeconfig'],'--request-timeout=15s']
    def identities():
        for expected in config['nodes']:
            current = json.loads(subprocess.check_output([*base,'get','node',expected['name'],'-o','json'],timeout=20))
            if current['metadata']['uid'] != expected['uid'] or current['spec']['providerID'] != expected['providerID']:
                raise ValueError('Verification Node identity changed')
            if not any(c['type']=='Ready' and c['status']=='True' for c in current.get('status',{}).get('conditions',[])):
                raise ValueError('Verification Node is not Ready')
            if expected['uid'] == config['identity']['nodeUID'] and not any(
                    a['type']=='InternalIP' and a['address']==config['identity']['toIP'] for a in current.get('status',{}).get('addresses',[])):
                raise ValueError('Verification worker address changed')
    try:
        with (path.parent/'network-check.log').open('ab') as output:
            identities()
            subprocess.run(['bash',str(ROOT/'scripts/check-nvke-lab-workers.sh'),config['kubeconfig'],config['api'],
                            *[n['name'] for n in config['nodes']]],stdout=output,stderr=subprocess.STDOUT,timeout=300,check=True)
            subprocess.run(['bash',str(ROOT/'skills/vxnip-cluster/scripts/service-check.sh'),config['kubeconfig'],
                            *[n['name'] for n in config['nodes']]],stdout=output,stderr=subprocess.STDOUT,timeout=240,check=True)
            identities(); result['success'] = True
    except (ValueError,OSError,subprocess.SubprocessError):
        pass
    temporary = path.parent/'network-result.next'
    with temporary.open('w') as output:
        import os
        os.fchmod(output.fileno(),0o600); json.dump(result,output); output.flush(); os.fsync(output.fileno())
    temporary.replace(path.parent/'network-result.json')


def cleanup_released(manager,index,node,install):
    """Remove staged recovery services only after proven original departure."""
    slot='worker-'+str(index)
    record=manager.state.get('addressRecoveries',{}).get(slot)
    if not record or record['phase'] in ('complete','cancelled'): return
    departure=manager.state['lifecycle']['workers'][slot].get('host') or {}
    if not manager.state['slots'][slot].get('disabled') or departure.get('uid') != record['hostUID'] or \
            (departure.get('claim') or {}).get('uid') != record['ownerUID'] or not re.fullmatch('[a-f0-9]{32}',record['id']):
        raise ValueError('Recovery cleanup does not match the released allocation')
    service='vxnip-address-check-'+record['id']+'.service'
    install.command(['systemctl','stop',service],check=False)
    install.command(['systemctl','reset-failed',service],check=False)
    coordinator=Recovery(manager,{},index,node,install)
    coordinator.directory=manager.path/'address-recovery'/record['id']
    coordinator.archive_layout(coordinator.directory/'new-peer.env',coordinator.directory/'retired-network')
    coordinator.save('cancelled',cancelledAt=int(time.time()))


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != '--verify': raise SystemExit('Use the manager address recovery coordinator')
    run_verification(Path(sys.argv[2]))
