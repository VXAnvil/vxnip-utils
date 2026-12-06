"""Only resume a proven partial Kind image import before CAPI or allocations."""
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock,patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('image_resume',ROOT/'scripts/manager-install.py')
manager=importlib.util.module_from_spec(spec);spec.loader.exec_module(manager)


class NativeImportResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.recipe='a'*64;self.next='b'*64
        self.spec=json.loads((ROOT/'config/manager-install-runtime.json').read_text())
        old=dict(self.spec);old.pop('nvkeControllerImages')
        for name,value in [(self.recipe,old),(self.next,self.spec)]:
            p=self.root/name/'config';p.mkdir(parents=True);(p/'manager-install-runtime.json').write_text(json.dumps(value))
        self.m=object.__new__(manager.Manager);self.m.path=self.root/'state';self.m.path.mkdir()
        self.m.site=self.m.path/'site';self.m.site.mkdir();(self.m.site/'creates-kind').touch()
        self.m.state={'name':'vxnip-test','arch':'amd64','slots':{},'recipeHash':self.recipe,'steps':{'runtime':'complete','management':'started'}}
        self.m.save=Mock();self.m.k=Mock(side_effect=self.k)
        self.pods=[{'metadata':{'namespace':'kube-system'}}];self.pvcs=[];self.crd='';self.allocations=[]
        (self.m.path/'install.log').write_text('Image: "vxnip-nvke-address:'+self.spec['nvkeControllerRevision']+'"\nERROR: failed to load image:\nctr: content digest sha256:123 not found\n')
        self.container={'Id':'c'*64,'Config':{'Labels':{'io.x-k8s.kind.cluster':'vxnip-test','io.x-k8s.kind.role':'control-plane'}}}
        self.commands=[]

    def k(self,*args):
        if args[:2]==('config','current-context'):return 'kind-vxnip-test'
        if args[1]=='pods':return json.dumps({'items':self.pods})
        if args[1]=='pvc':return json.dumps({'items':self.pvcs})
        if args[1]=='crd':return self.crd
        if args[1] in ('clusters.cluster.x-k8s.io','machines.cluster.x-k8s.io'):return json.dumps({'items':self.allocations})
        raise AssertionError(args)

    def command(self,args):
        self.commands.append(args)
        if args[:2]==['docker','ps']:return SimpleNamespace(stdout='c'*64+'\n')
        if args[:2]==['docker','inspect']:return SimpleNamespace(stdout=json.dumps([self.container]))
        raise AssertionError(args)

    def check(self):
        with patch.object(manager,'ROOT',self.root/self.next),patch.object(manager,'command',side_effect=self.command):
            self.m.check_recipe()

    def test_partial_native_image_failure_resumes_same_owned_kind_without_deletion(self):
        self.check()
        self.assertNotIn('management',self.m.state['steps']);self.assertEqual(self.m.state['recipeHash'],self.next)
        receipt=json.loads((self.m.path/'management-image-import-recovery.json').read_text())
        self.assertEqual(receipt['kindContainerID'],'c'*64)
        self.assertEqual(receipt['nativeImage'],self.spec['nvkeControllerImages']['amd64'])
        self.assertTrue(all(a[1] in ('ps','inspect') for a in self.commands))

    def test_business_pods_pvcs_installed_capi_or_replaced_container_block_resume(self):
        for change in ('pod','pvc','capi','container','allocation','marker'):
            with self.subTest(change=change):
                self.pods=[{'metadata':{'namespace':'business' if change=='pod' else 'kube-system'}}]
                self.pvcs=[{}] if change=='pvc' else [];self.crd='clusters.cluster.x-k8s.io' if change=='capi' else ''
                self.container['Id']='d'*64 if change=='container' else 'c'*64
                self.m.state['slots']={'worker-1':{'host':'allocated'}} if change=='allocation' else {}
                if change=='marker':(self.m.site/'nvke-ready').touch()
                with self.assertRaisesRegex(ValueError,'original installer version'):self.check()
                self.assertEqual(self.m.state['steps']['management'],'started')
                self.assertEqual(self.m.state['recipeHash'],self.recipe)
                self.assertFalse((self.m.path/'management-image-import-recovery.json').exists())

    def test_unknown_failure_or_runtime_revision_change_is_never_replayed(self):
        (self.m.path/'install.log').write_text('Unknown bootstrap failure')
        with self.assertRaises(ValueError):self.check()
        self.assertFalse(self.commands)
        (self.m.path/'install.log').write_text('Image: "vxnip-nvke-address:'+self.spec['nvkeControllerRevision']+'"\nERROR: failed to load image:\nctr: content digest sha256:123 not found\n')
        updated=dict(self.spec,nvkeControllerRevision='f'*40)
        (self.root/self.next/'config/manager-install-runtime.json').write_text(json.dumps(updated))
        with self.assertRaises(ValueError):self.check()
        self.assertFalse(self.commands)

    def test_missing_deploy_state_resumes_only_without_any_capi_allocation(self):
        (self.m.path/'install.log').write_text('/bundle/nvke/deploy/nvke-deploy.sh: line 44: HOME: unbound variable\n')
        self.pods.append({'metadata':{'namespace':'capi-system'}});self.crd='clusters.cluster.x-k8s.io'
        self.allocations=[{'metadata':{'name':'unrecognized'}}]
        with self.assertRaises(ValueError):self.check()
        self.assertEqual(self.m.state['steps']['management'],'started')
        self.allocations=[];self.check()
        self.assertNotIn('management',self.m.state['steps'])
        self.assertEqual(self.m.state['managementImageImportRecovery']['failure'],'missing-deploy-state-directory')


if __name__=='__main__':unittest.main()
