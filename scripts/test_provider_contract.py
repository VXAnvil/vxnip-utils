"""Offline checks that this repo still matches the pinned provider commit.

Reads Go sources from the provider checkout that scripts/fetch-provider.sh
uses ($VXNIP_PROVIDER_ROOT or .provider) at the pinned commit.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
PIN = json.loads((ROOT / "config/provider-pin.json").read_text())["commit"]
FIX = "run scripts/fetch-provider.sh"


def provider_root():
    root = Path(os.environ.get("VXNIP_PROVIDER_ROOT") or ROOT / ".provider")
    if not (root / ".git").exists():
        raise AssertionError(f"No provider checkout at {root}; {FIX}")
    return root


def provider_files(*paths):
    """Return {path: text} for files at the pinned commit, in one git call."""
    request = "".join(f"{PIN}:{path}\n" for path in paths).encode()
    output = subprocess.run(["git", "-C", str(provider_root()), "cat-file", "--batch"],
                            input=request, capture_output=True, check=True).stdout
    result = {}
    for path in paths:
        header, _, output = output.partition(b"\n")
        if header.endswith(b" missing"):
            raise AssertionError(f"{path} is missing at provider commit {PIN}; {FIX}")
        size = int(header.split()[2])
        result[path], output = output[:size], output[size + 1:]
    return result


def json_tags(go, struct):
    body = re.search(r"type " + struct + r" struct \{(.*?)\n\}", go, re.S)
    if not body:
        raise AssertionError(f"struct {struct} not found")
    return set(re.findall(r'`json:"([^",]+)', body.group(1)))


def map_keys(go, func):
    """Keys of the respond(w, map[...]{...}) literal in a Go handler."""
    body = re.search(r"func \(s \*Server\) " + func + r"\(.*?\n\}\n", go, re.S).group(0)
    literal = re.search(r"respond\(w, map\[string\]\w+\{(.*?)\}\)", body, re.S).group(1)
    return set(re.findall(r'"(\w+)":', literal))


def function(tree, name):
    return next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)


def assigned(node, name):
    return next(item.value for item in ast.walk(node)
                if isinstance(item, ast.Assign) and getattr(item.targets[0], "id", "") == name)


def dict_keys(node):
    return {key.value for d in ast.walk(node) if isinstance(d, ast.Dict) for key in d.keys
            if isinstance(key, ast.Constant)}


def reads(node, name):
    """String keys read from `name` via name[...] or name.get(...)."""
    keys = set()
    for item in ast.walk(node):
        if isinstance(item, ast.Subscript) and isinstance(item.value, ast.Name) and item.value.id == name \
                and isinstance(item.slice, ast.Constant):
            keys.add(item.slice.value)
        if isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute) and item.func.attr == "get" \
                and isinstance(item.func.value, ast.Name) and item.func.value.id == name \
                and isinstance(item.args[0], ast.Constant):
            keys.add(item.args[0].value)
    return keys


class ProviderContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.go = {path: data.decode() for path, data in provider_files(
            "internal/bootstrap/ssh.go", "internal/discovery/ssh.go",
            "internal/agent/server.go", "internal/agent/installer.go",
            "scripts/vxnip-kubeadm", "internal/discovery/probe.py").items()}

    def test_fetched_directory_lists_match_the_provider(self):
        # Consumers use config/crd, config/rbac and deploy/vxnip as whole directories.
        dirs = ("config/crd", "config/rbac", "deploy/vxnip")
        listed = {line.strip() for line in (ROOT / "config/provider-files.txt").read_text().splitlines()
                  if line.strip().startswith(tuple(d + "/" for d in dirs))}
        tree = subprocess.run(["git", "-C", str(provider_root()), "ls-tree", "-r", "--name-only", PIN, *dirs],
                              capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(listed, {path for path in tree if path.endswith((".yaml", ".yml", ".json"))},
                         "config/provider-files.txt must list every provider file in " + ", ".join(dirs))

    def test_sudoers_allows_the_exact_bootstrap_command(self):
        command = re.search(r'SSHCommand\(ctx, target, "sudo -n ([^"]+)"\)',
                            self.go["internal/bootstrap/ssh.go"]).group(1)
        # The provider passes no arguments, so sudoers pins an empty argument list.
        self.assertRegex(command, r"^/\S+$")
        rule = f'ALL=(root) NOPASSWD: {command} ""'
        for path in ("scripts/prepare-nvke-worker-common.sh", "scripts/manager-install.py",
                     "examples/nvke-docker-control-plane.Dockerfile"):
            with self.subTest(path=path):
                self.assertIn(rule, (ROOT / path).read_text())
        self.assertIn(f'"sudo -n {command}"', (ROOT / "scripts/recover-nvke-identity.py").read_text())

    def test_node_installer_bootstrap_matches_agent_server(self):
        installer = ast.parse((ROOT / "scripts/node-install.py").read_text())
        server, handlers = self.go["internal/agent/server.go"], self.go["internal/agent/installer.go"]
        # The server decodes with DisallowUnknownFields, so extra keys are rejected.
        self.assertLessEqual(dict_keys(assigned(function(installer, "bootstrap"), "body")), json_tags(server, "report"))
        self.assertLessEqual(dict_keys(function(installer, "early_inventory")) - {"addresses"},
                             json_tags(self.go["internal/discovery/ssh.go"], "Hardware"))
        self.assertIn('Addresses []string `json:"addresses"`', server)
        self.assertLessEqual(reads(function(installer, "bootstrap"), "metadata"), map_keys(handlers, "bootstrap"))
        self.assertIn('"bundlePath": "/v1/agent/installer-bundle"', handlers)
        self.assertIn('mux.HandleFunc("POST /v1/agent/bootstrap"', server)
        self.assertIn('mux.HandleFunc("GET /v1/agent/installer-bundle"', server)
        reasons = set(re.findall(r'reason :?= (?:[\w.]+, )?"(\w+)"', handlers))
        self.assertLessEqual(dict_keys(assigned(function(installer, "bootstrap"), "messages")), reasons)

    def test_registration_check_reads_node_status_fields(self):
        installer = ast.parse((ROOT / "scripts/node-install.py").read_text())
        self.assertIn('mux.HandleFunc("GET /v1/agent/status"', self.go["internal/agent/server.go"])
        self.assertLessEqual(reads(function(installer, "_wait_for_registration"), "status"),
                             map_keys(self.go["internal/agent/server.go"], "nodeStatus"))

    def test_helper_hash_label_uses_the_fetched_helper(self):
        fetched = (ROOT / "scripts/vxnip-kubeadm").read_bytes()
        self.assertEqual(fetched, self.go["scripts/vxnip-kubeadm"].encode(), f"scripts/vxnip-kubeadm differs; {FIX}")
        stamp = (ROOT / ".provider-files.stamp").read_text()
        self.assertIn(f"{hashlib.sha256(fetched).hexdigest()} 755 scripts/vxnip-kubeadm", stamp)
        label = "vxnip.nvke.dev/helper-sha256"
        build = (ROOT / "scripts/build-nvke-control-plane.sh").read_text()
        self.assertIn('helper=$(sha256sum "$repo/scripts/vxnip-kubeadm" | cut -d\' \' -f1)', build)
        self.assertIn(f'--label "{label}=$helper"', build)
        self.assertIn('install -m 0755 "$repo/scripts/vxnip-kubeadm" "$context/scripts/"', build)
        package = (ROOT / "scripts/package-nvke-management.sh").read_text()
        self.assertIn('expected=$(sha256sum "$repo/scripts/vxnip-kubeadm" | cut -d\' \' -f1)', package)
        self.assertIn(f'{{{{index .Config.Labels "{label}"}}}}\') == "$expected"', package)
        self.assertIn('COPY --chmod=0755 scripts/vxnip-kubeadm /usr/local/sbin/vxnip-kubeadm',
                      (ROOT / "examples/nvke-docker-control-plane.Dockerfile").read_text())

    def test_machine_id_hash_matches_provider_discovery(self):
        probe = self.go["internal/discovery/probe.py"]
        self.assertEqual((ROOT / "internal/discovery/probe.py").read_text(), probe, f"probe.py differs; {FIX}")
        prefix = re.search(r'"machine_id_hash": hashlib\.sha256\(\("([^"]+)" \+ identity\)\.encode\(\)\)\.hexdigest\(\)',
                           probe).group(1)
        self.assertIn('`json:"machine_id_hash"`', self.go["internal/discovery/ssh.go"])
        docker_gpu = (ROOT / "scripts/install-nvke-docker-gpu.sh").read_text()
        self.assertEqual(docker_gpu.count("""<"$repo/internal/discovery/probe.py" | jq -er '.machine_id_hash')"""), 1)
        self.assertEqual(docker_gpu.count("""python3 "$repo/internal/discovery/probe.py" | jq -er '.machine_id_hash')"""), 1)
        # Utilities that compute the hash themselves must use the same formula.
        formula = re.compile(r"""sha256\(\(\s*['"]""" + re.escape(prefix) + r"""['"]\s*\+""")
        for path in ("scripts/node-install.py", "scripts/manager-install.py", "scripts/enroll-nvke-vm-worker.sh",
                     "skills/vxnip-cluster/scripts/egress.py"):
            with self.subTest(path=path):
                self.assertRegex((ROOT / path).read_text(), formula)
        self.assertIn(f'digest("{prefix}" + observed[0].strip())', (ROOT / "scripts/nvke-enrollment-server.py").read_text())


if __name__ == "__main__":
    unittest.main()
