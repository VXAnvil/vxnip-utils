"""Retirement cache sharing preserves public bytes and all unrelated model files."""
import hashlib,importlib.util,json,os
from pathlib import Path
import tempfile,unittest
from unittest.mock import Mock,patch
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('cache_reuse',ROOT/'scripts/manager-install.py')
manager=importlib.util.module_from_spec(spec);spec.loader.exec_module(manager)

class CacheReuseTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name).resolve()
        self.m=object.__new__(manager.Manager);self.m.path=self.root/'vxnip-new';self.m.bundle=self.m.path/'work/management-runtime'
        self.source=self.m.path/'work/management-bundle';self.source.mkdir(parents=True);self.m.bundle.mkdir()
        self.m.state={'arch':'amd64','machineID':'local'};self.m.save=Mock()
        self.archive=self.root/'.retired'/('vxnip-old-'+'a'*32);self.oldsource=self.archive/'work/management-bundle';self.oldsource.mkdir(parents=True)
        old={'name':'vxnip-old','installationID':'a'*32,'machineID':'local','workers':1,'lifecycle':{'manager':{'phase':'complete'},'cp':{'phase':'complete'},'workers':{'worker-1':{'phase':'complete'}}}}
        (self.archive/'state.json').write_text(json.dumps(old))
        asset=json.loads((ROOT/'skills/vxnip-cluster/references/runtime-artifacts.json').read_text())['assets']['manager-amd64']
        for p in (self.archive/'work/runtime-receipt.json',self.m.path/'work/runtime-receipt.json'):p.write_text(json.dumps(asset))
        payload=b'verified public native runtime archive'*16;sha=hashlib.sha256(payload).hexdigest()
        for p in (self.source/'images.tar',self.oldsource/'images.tar'):p.write_bytes(payload)
        os.link(self.source/'images.tar',self.m.bundle/'images.tar')
        (self.source/'SHA256SUMS').write_text(sha+'  images.tar\n')
        (self.oldsource/'SHA256SUMS').write_text(sha+'  images.tar\n')
        self.model=self.root/'models.safetensors';self.model.write_bytes(b'precious weights');self.model_inode=self.model.stat().st_ino

    def run_reuse(self):self.m.reuse_retired_runtime_cache(minimum_size=1)

    def test_both_source_and_runtime_view_share_the_verified_retired_bytes(self):
        original=(self.oldsource/'images.tar').stat().st_ino
        self.run_reuse();self.assertEqual((self.source/'images.tar').stat().st_ino,original)
        self.assertEqual((self.m.bundle/'images.tar').stat().st_ino,original)
        self.assertEqual(self.m.state['runtimeCacheReuse']['linkedFiles'],2)
        self.run_reuse();self.assertEqual(self.model.stat().st_ino,self.model_inode);self.assertEqual(self.model.read_bytes(),b'precious weights')

    def test_tampered_retired_cache_is_not_reused(self):
        (self.oldsource/'images.tar').write_bytes(b'changed archived public bytes')
        before=(self.source/'images.tar').read_bytes();inode=(self.source/'images.tar').stat().st_ino
        self.run_reuse();self.assertEqual((self.source/'images.tar').stat().st_ino,inode);self.assertEqual((self.source/'images.tar').read_bytes(),before)

    def test_active_or_foreign_retirement_records_are_ignored(self):
        state=json.loads((self.archive/'state.json').read_text());state['machineID']='another-machine'
        (self.archive/'state.json').write_text(json.dumps(state));self.run_reuse();self.assertNotIn('runtimeCacheReuse',self.m.state)
        state['machineID']='local';state['lifecycle']['manager']['phase']='pending';(self.archive/'state.json').write_text(json.dumps(state))
        self.run_reuse();self.assertNotIn('runtimeCacheReuse',self.m.state)

    def test_changed_current_runtime_view_stops_before_replacing_any_file(self):
        (self.m.bundle/'images.tar').unlink();(self.m.bundle/'images.tar').write_bytes(b'unknown current view')
        before=(self.source/'images.tar').stat().st_ino
        with self.assertRaisesRegex(ValueError,'cache changed'):self.run_reuse()
        self.assertEqual((self.source/'images.tar').stat().st_ino,before)

    def test_low_disk_evicts_only_retired_verified_public_images(self):
        oldruntime=self.archive/'work/management-runtime';oldruntime.mkdir()
        os.link(self.oldsource/'images.tar',oldruntime/'images.tar')
        private=self.archive/'identity.json';private.write_text('private retirement receipt')
        self.m.release_retired_public_images(reserve=10**30)
        self.assertFalse((self.oldsource/'images.tar').exists());self.assertFalse((oldruntime/'images.tar').exists())
        self.assertTrue((self.source/'images.tar').exists());self.assertTrue((self.m.bundle/'images.tar').exists())
        self.assertEqual(private.read_text(),'private retirement receipt');self.assertEqual(self.model.stat().st_ino,self.model_inode)
        self.assertTrue((self.archive/'public-image-cache-release.json').exists())

    def test_current_shared_images_and_modified_retired_bytes_are_never_evicted(self):
        self.run_reuse();self.m.release_retired_public_images(reserve=10**30)
        self.assertTrue((self.oldsource/'images.tar').exists())
        (self.oldsource/'images.tar').unlink();(self.oldsource/'images.tar').write_bytes(b'unknown modified archive')
        self.m.release_retired_public_images(reserve=10**30);self.assertTrue((self.oldsource/'images.tar').exists())

    def imported(self):
        self.m.state['steps']={'images':'complete','management':'complete'}
        self.names=['first:v1','second:v1','third:v1'];self.ids=['sha256:'+v*64 for v in 'abc']
        (self.m.bundle/'images').write_text('\n'.join(self.names));(self.m.bundle/'image-ids').write_text('\n'.join(self.ids))
        return patch.object(manager,'command',return_value=type('Result',(),{'stdout':json.dumps([{'Id':v} for v in self.ids])})())

    def test_imported_transport_cache_is_released_only_after_image_and_management_completion(self):
        with self.imported():
            self.m.state['steps']['management']='started';self.m.release_imported_public_images(reserve=10**30)
            self.assertTrue((self.source/'images.tar').exists())
            self.m.state['steps']['management']='complete';self.m.release_imported_public_images(reserve=10**30)
        self.assertFalse((self.source/'images.tar').exists());self.assertFalse((self.m.bundle/'images.tar').exists())
        self.assertTrue((self.m.bundle/'image-ids').exists());self.assertTrue((self.oldsource/'images.tar').exists())
        self.assertEqual(self.model.stat().st_ino,self.model_inode)
        self.m.release_imported_public_images(reserve=10**30)  # Completed release is resumable.

    def test_unknown_imported_image_or_modified_transport_bytes_prevent_release(self):
        with self.imported():
            (self.m.bundle/'image-ids').write_text('\n'.join(['sha256:'+'d'*64]*3))
            self.m.release_imported_public_images(reserve=10**30);self.assertTrue((self.source/'images.tar').exists())
            (self.m.bundle/'image-ids').write_text('\n'.join(self.ids))
            (self.source/'images.tar').write_bytes(b'changed current bytes')
            with self.assertRaisesRegex(ValueError,'published checksum'):self.m.release_imported_public_images(reserve=10**30)
            self.assertTrue((self.source/'images.tar').exists())

    def test_only_unused_retired_images_without_custom_tags_can_be_removed(self):
        self.imported();oldruntime=self.archive/'work/management-runtime';oldruntime.mkdir()
        oldids=[self.ids[0],'sha256:'+'d'*64,'sha256:'+'e'*64]
        files={'images':'\n'.join(self.names),'image-ids':'\n'.join(oldids)}
        for n,data in files.items():(oldruntime/n).write_text(data)
        (oldruntime/'SHA256SUMS').write_text('\n'.join(hashlib.sha256(v.encode()).hexdigest()+'  '+n for n,v in files.items()))
        calls=[]
        def command(args,**kwargs):
            calls.append(args)
            if args[1:3]==['image','inspect']:
                return SimpleNamespace(returncode=0,stdout=json.dumps([{'Id':args[3],'RepoTags':['user/keep:latest'] if args[3]==oldids[2] else []}]))
            if args[1]=='ps':return SimpleNamespace(stdout='protected-container' if self.used else '')
            if args[1:3]==['image','rm']:return SimpleNamespace(returncode=0)
            raise AssertionError(args)
        self.used=True
        with patch.object(manager,'command',side_effect=command),patch.object(manager.shutil,'disk_usage',return_value=SimpleNamespace(total=100*2**30,free=1)):
            self.m.release_retired_docker_images();self.assertFalse(any(a[1:3]==['image','rm'] for a in calls))
            self.used=False;self.m.release_retired_docker_images()
        self.assertEqual([a[3] for a in calls if a[1:3]==['image','rm']],[oldids[1]])
        self.assertEqual(self.model.stat().st_ino,self.model_inode)

if __name__=='__main__':unittest.main()
