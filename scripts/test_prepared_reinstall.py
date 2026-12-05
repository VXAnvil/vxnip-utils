"""Exercise cold prepared-runtime reuse without running any host commands."""
import importlib.util
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('prepared_reinstall',ROOT/'scripts/verify-prepared-node.py')
prepared=importlib.util.module_from_spec(spec);spec.loader.exec_module(prepared)


class PreparedReinstallTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='vxprep-',dir='/tmp');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.host=self.root/'host';self.artifacts=self.root/'artifacts';self.artifacts.mkdir()
        self.events=[];self.started=False;self.ready_calls=0;self.socket=None
        for expected,target in [('nvke-agent','usr/local/bin/nvke-agent'),('spire-agent','usr/local/bin/spire-agent'),
                                ('vxnip-portmap','opt/cni/bin/vxnip-portmap')]:
            (self.artifacts/expected).write_bytes(expected.encode());self.put(target,expected.encode())
        self.put('usr/local/sbin/vxnip-kubeadm',(ROOT/'scripts/vxnip-kubeadm').read_bytes())
        self.put('usr/local/libexec/vxnip-ovn-portmap',(ROOT/'scripts/ovn-portmap.py').read_bytes())
        self.put('etc/systemd/system/vxnip-ovn-portmap.service',(ROOT/'config/vxnip-ovn-portmap.service').read_bytes())
        for name in ['kubeadm','kubelet','crictl']:self.put('usr/bin/'+name,('verified '+name).encode())
        self.unit=self.put('etc/systemd/system/vxnip-nvke-containerd.service',b'''[Service]
ExecStart=/opt/vxnip/runtime/bin/containerd --config /etc/vxnip-nvke/containerd.toml --address /run/vxnip-nvke-containerd/containerd.sock --root /var/lib/vxnip-nvke-containerd --state /run/vxnip-nvke-containerd/state
''')
        self.put('opt/vxnip/runtime/bin/containerd',b'verified runtime')
        (self.host/'var/lib/vxnip-nvke-containerd').mkdir(parents=True)
        self.put('etc/vxnip-nvke/containerd.toml',b'version = 3\n')
        self.addCleanup(patch.stopall)
        patch.object(prepared,'protected').start()
        patch.object(prepared.subprocess,'run',side_effect=self.fake_run).start()
        patch.object(prepared.subprocess,'check_output',side_effect=self.output).start()
        patch.object(prepared.time,'sleep').start()

    def put(self,name,data):
        p=self.host/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);return p

    def fake_run(self,args,**kwargs):
        self.events.append(args)
        if args[0]=='sha256sum':return SimpleNamespace(returncode=0)
        if args[0]=='dpkg-deb':
            for name in ['kubeadm','kubelet','crictl']:
                p=Path(args[-1])/'usr/bin'/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(('verified '+name).encode())
            return SimpleNamespace(returncode=0)
        if args==['systemctl','start',self.unit.name]:
            self.started=True
            target=self.host/str(prepared.SOCKET).lstrip('/');target.parent.mkdir(parents=True,exist_ok=True)
            self.socket=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);self.addCleanup(self.socket.close)
            self.socket.bind(str(target))
            return SimpleNamespace(returncode=0)
        if args==['systemctl','is-active','--quiet',self.unit.name]:
            if not self.started:raise subprocess.CalledProcessError(3,args)
            return SimpleNamespace(returncode=0)
        if args==['systemctl','enable','--now','vxnip-ovn-portmap.service']:
            return SimpleNamespace(returncode=0)
        raise AssertionError('Unexpected host command: '+repr(args))

    def output(self,args,**kwargs):
        self.events.append(args)
        if args[-1]=='--version':return 'containerd v2.2.1'
        if args==['dpkg','--print-architecture']:return 'amd64'
        if args[0]=='crictl':
            self.ready_calls+=1
            return json.dumps({'status':{'conditions':[{'type':'RuntimeReady','status':self.ready_calls>1}]}})
        raise AssertionError('Unexpected host command: '+repr(args))

    def test_cold_runtime_starts_only_after_all_packaged_binaries_are_validated(self):
        prepared.validate(self.artifacts,start_runtime=True,host_root=self.host)
        start=self.events.index(['systemctl','start',self.unit.name])
        extraction=next(i for i,e in enumerate(self.events) if e[0]=='dpkg-deb')
        self.assertLess(extraction,start)
        self.assertEqual(self.ready_calls,2)
        watcher=self.events.index(['systemctl','enable','--now','vxnip-ovn-portmap.service'])
        ready=next(i for i,e in enumerate(self.events) if e[0]=='crictl')
        self.assertLess(ready,watcher)
        self.assertFalse(any(e[:2]==['systemctl','restart'] or e[-1]=='containerd.service' for e in self.events))

    def test_changed_kubelet_fails_before_runtime_start_and_retains_files(self):
        kubelet=self.put('usr/bin/kubelet',b'unexpected binary')
        with self.assertRaisesRegex(ValueError,'binary differs'):
            prepared.validate(self.artifacts,start_runtime=True,host_root=self.host)
        self.assertFalse(self.started);self.assertEqual(kubelet.read_bytes(),b'unexpected binary')

    def test_only_verified_predecessor_helper_is_upgraded_after_idle_checks(self):
        current=self.put('usr/local/sbin/vxnip-kubeadm',b'known predecessor')
        with patch.object(prepared,'PREDECESSOR_HELPERS',{hashlib.sha256(current.read_bytes()).hexdigest()}):
            prepared.validate(self.artifacts,start_runtime=True,host_root=self.host)
        self.assertEqual(current.read_bytes(),(ROOT/'scripts/vxnip-kubeadm').read_bytes())
        self.assertEqual(current.with_name(current.name+'.before-address-recovery').read_bytes(),b'known predecessor')

    def test_unknown_helper_is_not_upgraded_or_started(self):
        current=self.put('usr/local/sbin/vxnip-kubeadm',b'custom administrator helper')
        with self.assertRaisesRegex(ValueError,'binary differs'):
            prepared.validate(self.artifacts,start_runtime=True,host_root=self.host)
        self.assertEqual(current.read_bytes(),b'custom administrator helper');self.assertFalse(self.started)

    def test_helper_upgrade_waits_for_all_remaining_binary_checks(self):
        current=self.put('usr/local/sbin/vxnip-kubeadm',b'known predecessor')
        self.put('usr/bin/kubelet',b'custom kubelet')
        with patch.object(prepared,'PREDECESSOR_HELPERS',{hashlib.sha256(current.read_bytes()).hexdigest()}):
            with self.assertRaisesRegex(ValueError,'binary differs'):
                prepared.validate(self.artifacts,start_runtime=True,host_root=self.host)
        self.assertEqual(current.read_bytes(),b'known predecessor');self.assertFalse(self.started)

    def test_custom_start_hook_is_not_executed(self):
        self.unit.write_text(self.unit.read_text()+'ExecStartPre=/usr/local/bin/custom\n')
        with self.assertRaisesRegex(ValueError,'custom service'):
            prepared.validate(self.artifacts,start_runtime=True,host_root=self.host)
        self.assertFalse(self.started)

    def test_default_inspection_never_starts_a_stopped_runtime(self):
        with self.assertRaises(subprocess.CalledProcessError):
            prepared.validate(self.artifacts,host_root=self.host)
        self.assertFalse(self.started)

    def test_changed_portmap_service_is_rejected_before_runtime_start(self):
        self.put('etc/systemd/system/vxnip-ovn-portmap.service',b'custom service')
        with self.assertRaisesRegex(ValueError,'binary differs'):
            prepared.validate(self.artifacts,start_runtime=True,host_root=self.host)
        self.assertFalse(self.started)

    def test_active_allocation_is_preserved_before_any_command(self):
        self.put('etc/kubernetes/kubelet.conf',b'existing credentials')
        with self.assertRaisesRegex(ValueError,'Release the active allocation'):
            prepared.validate(self.artifacts,start_runtime=True,host_root=self.host)
        self.assertEqual(self.events,[])

    def test_active_inspection_cannot_opt_into_mutations(self):
        with self.assertRaisesRegex(ValueError,'inspection cannot start'):
            prepared.validate(self.artifacts,allow_active=True,start_runtime=True,host_root=self.host)
        self.assertEqual(self.events,[])


if __name__=='__main__':unittest.main()
