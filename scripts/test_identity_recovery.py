import copy
import importlib.util
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
HOST_ID = "spiffe://test.example/host/11111111-2222-3333-4444-555555555555"


def coordinator():
    spec = importlib.util.spec_from_file_location("identity_recovery", HERE / "recover-nvke-identity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def agent_config():
    return ('agent { data_dir = "/var/lib/spire-agent" log_level = "DEBUG" '
            'server_address = "192.0.2.10" server_port = "30441" trust_domain = "test.example" '
            'trust_bundle_path = "/etc/spire-agent/initial-trust-bundle.pem" join_token = "old-spent-token" } '
            'plugins { KeyManager "disk" { plugin_data { directory = "/var/lib/spire-agent" } } '
            'NodeAttestor "join_token" { plugin_data {} } WorkloadAttestor "unix" { plugin_data {} } }')


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.helper = runpy.run_path(str(HERE / "vxnip-kubeadm"))

    def test_boot_wait_timeout_is_bounded_and_preserves_other_overrides(self):
        function = self.helper["install_boot_wait_timeout"]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            unit, override = root / "plymouth.service", root / "unit.d/90-vxnip-timeout.conf"
            with patch.dict(function.__globals__, PLYMOUTH_UNIT=unit, PLYMOUTH_DROPIN=override):
                function()
                self.assertFalse(override.exists())
                unit.touch()
                function()
                self.assertIn("TimeoutStartSec=40s", override.read_text())
                self.assertIn("--kill-after=2s 30s", override.read_text())
                override.write_text(override.read_text().replace("# A headless worker", "# Existing comment: a worker"))
                function()
                override.write_text("[Service]\nTimeoutStartSec=60s\n")
                with self.assertRaisesRegex(self.helper["HelperError"], "differs"):
                    function()
                self.assertIn("60s", override.read_text())

    def test_boot_wait_does_not_follow_a_symlink(self):
        function = self.helper["install_boot_wait_timeout"]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            unit = root / "unit"
            unit.touch()
            override = root / "override"
            override.symlink_to(root / "another-file")
            with patch.dict(function.__globals__, PLYMOUTH_UNIT=unit, PLYMOUTH_DROPIN=override):
                with self.assertRaisesRegex(self.helper["HelperError"], "symlink"):
                    function()

    def test_only_healthy_workload_api_can_seed_a_host_binding(self):
        status = self.helper["identity_status"]
        state = {"phase": "complete", "spire": True}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config, binding = root / "agent.conf", root / "identity.json"
            config.write_text(agent_config())
            boot = root / "boot-id"
            boot.write_text("boot")
            def responses(args, timeout=10):
                if args[0] == "systemctl":
                    return SimpleNamespace(returncode=0, stdout="a" * 32)
                if args[0] == "journalctl":
                    self.assertIn("_SYSTEMD_INVOCATION_ID=" + "a" * 32, args)
                    return SimpleNamespace(returncode=0, stdout="SVID is expired\njoin token does not exist or has already been used")
                return SimpleNamespace(returncode=1, stdout="")
            with patch.dict(status.__globals__, SPIRE_CONFIG=config, IDENTITY_STATE=binding, BOOT_ID=boot,
                            identity_command=responses):
                observed = status("owner", state)
                self.assertFalse(observed["recoverable"])
                self.assertFalse(binding.exists())
                with patch.dict(status.__globals__, identity_command=lambda *args: SimpleNamespace(returncode=0, stdout="SPIFFE ID: " + HOST_ID)):
                    observed = status("owner", state)
                self.assertTrue(observed["ready"])
                self.assertEqual(json.loads(binding.read_text()), {"uid": "owner", "spiffeID": HOST_ID})
                observed = status("owner", state)
                self.assertTrue(observed["recoverable"])
                with self.assertRaisesRegex(self.helper["HelperError"], "another allocation"):
                    status("different-owner", state)

    def test_binding_cannot_change_to_another_host(self):
        status = self.helper["identity_status"]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config, binding = root / "agent", root / "binding"
            config.write_text(agent_config())
            binding.write_text(json.dumps({"uid": "owner", "spiffeID": HOST_ID}))
            with patch.dict(status.__globals__, SPIRE_CONFIG=config, IDENTITY_STATE=binding,
                            identity_command=lambda *args: SimpleNamespace(returncode=0, stdout=HOST_ID.replace("11111111", "99999999"))):
                with self.assertRaisesRegex(self.helper["HelperError"], "identity changed"):
                    status("owner", {"phase": "complete", "spire": True})

    def test_recovery_refuses_a_changed_boot_before_writing_or_restarting(self):
        recover = self.helper["recover_identity"]
        with patch.dict(recover.__globals__, identity_status=lambda *args: {"bootID": "new", "spiffeID": HOST_ID}), patch("subprocess.run") as command:
            with self.assertRaisesRegex(self.helper["HelperError"], "boot or host"):
                recover("owner", {}, {"bootID": "old", "spiffeID": HOST_ID, "token": "new-token"})
            command.assert_not_called()

    def test_healthy_identity_is_never_rotated(self):
        recover = self.helper["recover_identity"]
        before = {"bootID": "boot", "spiffeID": HOST_ID, "ready": True}
        with patch.dict(recover.__globals__, identity_status=lambda *args: before), patch("subprocess.run") as command:
            result = recover("owner", {}, {"bootID": "boot", "spiffeID": HOST_ID})
            self.assertFalse(result["changed"])
            command.assert_not_called()

    def test_successful_recovery_changes_only_token_and_restarts_after_svid_is_ready(self):
        recover = self.helper["recover_identity"]
        before = {"bootID": "boot", "spiffeID": HOST_ID, "ready": False, "recoverable": True}
        after = dict(before, ready=True)
        operations = []
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config = root / "agent.conf"
            original = agent_config()
            config.write_text(original)
            with patch.dict(recover.__globals__, ROOT=root, SPIRE_CONFIG=config,
                            identity_status=lambda *args: before if not operations else after,
                            systemctl=lambda *args: operations.append(args),
                            pwd=SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_gid=123))), patch("os.chown"):
                result = recover("owner", {"unit": "nvke-agent.service"},
                                 {"bootID": "boot", "spiffeID": HOST_ID, "token": "replacement-token-0123456789"})
            self.assertTrue(result["changed"])
            self.assertEqual(config.read_text(), original.replace("old-spent-token", "replacement-token-0123456789"))
            self.assertEqual(config.stat().st_mode & 0o777, 0o640)
            backup = next(root.glob("identity-before-*.conf"))
            self.assertEqual(backup.read_text(), original)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual(operations[:2], [("restart", "spire-agent.service"), ("restart", "nvke-agent.service")])


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tool = coordinator()
        self.host = {"metadata": {"name": "host-a", "generation": 2},
                     "spec": {"allowBootstrap": True, "machineID": "a" * 64, "sshTarget": "ubuntu@worker"},
                     "status": {"discoveryReady": True, "observedGeneration": 2,
                                "claim": {"name": "machine", "namespace": "ns", "uid": "owner"}}}
        self.machine = {"metadata": {"uid": "owner"}, "spec": {"hostRef": "host-a", "bootstrapMode": "NVKE"},
                        "status": {"initialization": {"provisioned": True}}}

    def test_discovery_generation_claim_and_opt_in_are_required(self):
        self.assertEqual(len(list(self.tool.targets([self.host], lambda _: self.machine))), 1)
        for changed in ("generation", "claim", "opt-in", "deleting"):
            h, m = copy.deepcopy(self.host), copy.deepcopy(self.machine)
            if changed == "generation":
                h["status"]["observedGeneration"] = 1
            if changed == "claim":
                m["metadata"]["uid"] = "another"
            if changed == "opt-in":
                h["spec"]["allowBootstrap"] = False
            if changed == "deleting":
                m["metadata"]["deletionTimestamp"] = "now"
            self.assertEqual(list(self.tool.targets([h], lambda _: m)), [])

    def test_ssh_options_cannot_be_supplied_as_an_inventory_target(self):
        self.host["spec"]["sshTarget"] = "-oProxyCommand=evil"
        with self.assertRaisesRegex(self.tool.RecoveryError, "SSH target"):
            list(self.tool.targets([self.host], lambda _: self.machine))

    def test_network_failure_does_not_issue_a_join_token(self):
        status = {"ownerUID": "owner", "ready": False, "recoverable": False}
        with tempfile.TemporaryDirectory() as d, patch.object(self.tool, "remote", return_value=status), patch.object(self.tool, "run") as command:
            result = self.tool.recover(Path(d), {"name": "host", "ownerUID": "owner"}, [], Path(d))
            self.assertFalse(result["changed"])
            command.assert_not_called()

    def test_recovery_reuses_a_pending_token_after_a_lost_reply(self):
        host = {"name": "host", "ownerUID": "owner"}
        status = {"ownerUID": "owner", "bootID": "boot", "spiffeID": HOST_ID, "ready": False, "recoverable": True}
        parent = {"trust_domain": "test.example", "path": "/join-token-spire-agent/host-id/11111111-2222-3333-4444-555555555555"}
        entries = {"entries": [{"parent_id": parent, "admin": False, "selectors": [{"type": "unix", "value": "uid:0"}]}]}
        after = dict(status, ready=True)
        with tempfile.TemporaryDirectory() as d:
            directory = Path(d)
            self.tool.save(directory / "owner.json", {"bootID": "boot", "token": "pending-test-token", "expires": 9999999999})
            with patch.object(self.tool, "remote", side_effect=[status, {"changed": True, "status": after}]) as remote, patch.object(self.tool, "run", return_value=json.dumps(entries)) as command:
                self.assertTrue(self.tool.recover(directory, host, ["spire"], directory)["ready"])
                self.assertEqual(command.call_count, 1)
                self.assertEqual(remote.call_args.args[2]["token"], "pending-test-token")
                self.assertFalse((directory / "owner.json").exists())

    def test_wrong_stable_registration_cannot_receive_a_recovery_token(self):
        status = {"ownerUID": "owner", "bootID": "boot", "spiffeID": HOST_ID, "ready": False, "recoverable": True}
        with tempfile.TemporaryDirectory() as d, patch.object(self.tool, "remote", return_value=status), patch.object(self.tool, "run", return_value='{"entries":[]}') as command:
            with self.assertRaisesRegex(self.tool.RecoveryError, "registration"):
                self.tool.recover(Path(d), {"name": "host", "ownerUID": "owner"}, [], Path(d))
            self.assertEqual(command.call_count, 1)

    def test_child_failure_does_not_echo_tokens(self):
        failed = SimpleNamespace(returncode=1, stdout="secret-token", stderr="secret-token")
        with patch.object(self.tool.subprocess, "run", return_value=failed):
            with self.assertRaises(self.tool.RecoveryError) as caught:
                self.tool.run(["command"], "secret-token")
            self.assertNotIn("secret-token", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
