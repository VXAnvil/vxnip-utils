#!/usr/bin/env python3
"""Recover expired join-token identities using current allocations and pinned SSH."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


class RecoveryError(Exception):
    pass


def run(args, data=None, timeout=30):
    p = subprocess.run(args, input=data, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        # In particular, never echo token output or SSH stdin into the journal.
        raise RecoveryError("recovery operation failed; inspect the target's journal")
    return p.stdout


def save(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".recovery-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def targets(hosts, machine):
    """Select only current-generation, opted-in, claimed NVKE allocations."""
    for h in hosts:
        spec, status, meta = h["spec"], h.get("status", {}), h["metadata"]
        claim = status.get("claim") or {}
        if (meta.get("deletionTimestamp") or not spec.get("allowBootstrap") or
                status.get("discoveryReady") is not True or
                status.get("observedGeneration") != meta["generation"] or
                not all(claim.get(k) for k in ("namespace", "name", "uid"))):
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", spec["sshTarget"]):
            raise RecoveryError("invalid SSH target")
        m = machine(claim)
        if (m["metadata"]["uid"] != claim["uid"] or m["metadata"].get("deletionTimestamp") or
                m["spec"].get("hostRef") != meta["name"] or m["spec"].get("bootstrapMode") != "NVKE" or
                m.get("status", {}).get("initialization", {}).get("provisioned") is not True):
            continue
        yield {"name": meta["name"], "ssh": spec["sshTarget"],
               "machineID": spec["machineID"], "ownerUID": claim["uid"]}


def remote(site, host, request):
    return json.loads(run([
        str(site / "bin/ssh"), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ForwardAgent=no", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2", host["ssh"], "sudo -n /usr/local/sbin/vxnip-kubeadm",
    ], json.dumps(dict(request, machineID=host["machineID"], ownerUID=host["ownerUID"])), 150))


def recover(site, host, spire, directory):
    status = remote(site, host, {"action": "identity-status"})
    if status.get("ownerUID") != host["ownerUID"]:
        raise RecoveryError("worker allocation identity changed")
    pending = directory / (host["ownerUID"] + ".json")
    if status["ready"]:
        pending.unlink(missing_ok=True)
        return {"host": host["name"], "ready": True, "changed": False, "bootID": status["bootID"]}
    if not status["recoverable"]:
        return {"host": host["name"], "ready": False, "changed": False,
                "reason": "no proven expired identity with a consumed token"}
    match = re.fullmatch(r"spiffe://([a-zA-Z0-9.-]+)/host/([0-9a-f-]{36})", status["spiffeID"])
    if not match:
        raise RecoveryError("unsupported host SPIFFE identity")
    alias = "spiffe://" + match[1] + "/join-token-spire-agent/host-id/" + match[2]
    entries = json.loads(run(spire + ["entry", "show", "-spiffeID", status["spiffeID"], "-output", "json"]))["entries"]
    expected_parent = {"trust_domain": match[1], "path": alias.split(match[1], 1)[1]}
    if not any(e.get("parent_id") == expected_parent and e.get("admin") is False and
               e.get("selectors") == [{"type": "unix", "value": "uid:0"}] for e in entries):
        raise RecoveryError("stable host registration does not match its join-token alias")
    token = None
    if pending.exists():
        previous = json.loads(pending.read_text())
        if previous["bootID"] == status["bootID"] and time.time() < previous["expires"]:
            token = previous["token"]
    if token is None:
        generated = json.loads(run(spire + ["token", "generate", "-ttl", "300", "-spiffeID", alias, "-output", "json"]))
        token = generated["value"]
        save(pending, {"bootID": status["bootID"], "token": token, "expires": time.time() + 280})
    result = remote(site, host, {"action": "identity-recover", "token": token,
                                "spiffeID": status["spiffeID"], "bootID": status["bootID"]})
    after = result["status"]
    if (after["ownerUID"] != host["ownerUID"] or after["spiffeID"] != status["spiffeID"] or
            after["bootID"] != status["bootID"] or not after["ready"]):
        raise RecoveryError("recovered identity or boot differs")
    pending.unlink(missing_ok=True)
    return {"host": host["name"], "ready": True, "changed": result["changed"], "bootID": after["bootID"]}


def main(site):
    directory = site / "identity-recovery"
    directory.mkdir(mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    with (directory / "lock").open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        kube = [str(site / "bin/kubectl"), "--kubeconfig", str(site / "management.kubeconfig"), "--request-timeout=15s"]
        spire = kube + ["-n", "spire-server", "exec", "spire-server-0", "-c", "spire-server", "--", "/opt/spire/bin/spire-server"]
        hosts = json.loads(run(kube + ["get", "vxniphosts", "-o", "json"]))["items"]

        def machine(claim):
            return json.loads(run(kube + ["-n", claim["namespace"], "get", "vxnipmachine", claim["name"], "-o", "json"]))

        result = {"checkedAt": time.time(), "hosts": []}
        for host in targets(hosts, machine):
            try:
                result["hosts"].append(recover(site, host, spire, directory))
            except (RecoveryError, ValueError, KeyError, OSError, subprocess.SubprocessError):
                result["hosts"].append({"host": host["name"], "ready": False,
                                        "error": "identity recovery pending; inspect the host and server journals"})
        save(directory / "last-result.json", result)
        print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    main(parser.parse_args().state.resolve())
