# Prepare or inspect VXNIP clusters from SSH connections

The portable [`vxnip-cluster` skill](../skills/vxnip-cluster/SKILL.md) includes a standard-library Python SSH executor and a pinned prebuilt-runtime downloader (plus explicit developer source builders). It supports AMD64/ARM64 mixtures, VM and bare-metal workers, and direct LAN or Tailscale networking.

Choose the mode explicitly. `existing` inspects and preserves the named cluster: no remote uploads, sudo, builds, installations, route updates or new probe Pods. `create` prepares a new dedicated management site and unallocated workers. It cannot adopt existing allocations, add nodes to an existing site or upgrade an active cluster. This prevents an existing machine connection from implicitly authorizing reinstallation.

A fresh manager needs Ubuntu 24.04, 6 CPUs, 16 GiB total/12 GiB available RAM and 40 GiB free disk in release mode (100 GiB for source builds). Workers need Ubuntu 24.04, 2 CPUs, 4 GiB RAM and 20 GiB free disk. Creation requires trusted SSH and non-interactive sudo. Existing mode can inspect mixed allocated hosts without those build resources or sudo.

Bare-metal creation retains the shared Docker/containerd 2.x runtime, driver, existing containers and default route while preparing an isolated NVKE runtime and OVN local gateway. Unknown allocation/CNI state blocks creation. Architecture-specific runtime assets are built on native publisher machines and downloaded with pinned SHA-256 checksums. User machines do not need Go, a compiler or source/image builds. Developer-only `artifact_mode: source` retains the source builders and their additional resource requirements. Requested NVIDIA workers opt in with `gpu: true`; the executor configures isolated CDI and verifies scheduled CUDA kernels. Drivers and global NVIDIA policy are preserved. Model deployment remains separate.

LAN is the default: machines on the same directly connected subnet do not need Tailscale installed, an account or route approval. One manager can prepare multiple AMD64/ARM64 workers. Cross-VLAN routing is not yet supported by the LAN preflight.

The current source also supports `network_mode: mixed` for routed LAN/company
VPN/Tailscale combinations. Users provide connectivity; the executor observes
each route, binds preflight to the selected runtime IP and checks actual MTU.
It does not authenticate or reconfigure Tailscale in this mode. Existing final
Pod/Service/egress/HostPort checks remain required. See [mixed networking](mixed-network-address-recovery.md).
Older published skill ZIPs remain unchanged. Worker IP recovery belongs to the
new Agent manager workflow, rather than the legacy SSH executor.

Only when explicitly selecting `network_mode: tailscale` must Tailscale already be authenticated. Creation merges explicit route advertisements, retains other preferences, enables worker route acceptance, preserves source addresses and derives OVN MTU from peer paths. Missing tailnet route/grant approval becomes a resumable gate before worker preparation. Existing mode only observes routes, preferences, endpoints and MTU; it never attempts a repair.

## Install and use

Install the [VXNIP skill release](https://github.com/VXAnvil/cluster-api-provider-vxnip/releases/tag/skill-v0.3.0-rc.5):

```bash
release=skill-v0.3.0-rc.5
base="https://github.com/VXAnvil/cluster-api-provider-vxnip/releases/download/$release"
curl --proto '=https' --proto-redir '=https' -fL "$base/vxnip-cluster.zip" -o vxnip-cluster.zip
curl --proto '=https' --proto-redir '=https' -fL "$base/vxnip-cluster.zip.sha256" -o vxnip-cluster.zip.sha256
python3 - <<'PY_VERIFY'
from pathlib import Path
import hashlib
expected = Path('vxnip-cluster.zip.sha256').read_text().split()[0]
assert hashlib.sha256(Path('vxnip-cluster.zip').read_bytes()).hexdigest() == expected, 'Checksum mismatch'
print('ZIP checksum verified')
PY_VERIFY
python3 -m zipfile -e vxnip-cluster.zip "$HOME/.agents/skills"
```

Skill and runtime releases up to `skill-v0.3.0-rc.5` and `runtime-v0.3.0-rc.3` were published from the provider repository and stay there. Later releases are published from [vxnip-utils](https://github.com/VXAnvil/vxnip-utils/releases).

This installs `vxnip-cluster/`; invoke `$vxnip-cluster` in Codex. For Claude Code, extract into `$HOME/.claude/skills` and invoke `/vxnip-cluster`. Back up an existing folder before replacing it, and complete interrupted runs with their exact original runtime and plan.

Then ask, for example:

> Use vxnip-cluster to prepare a new NVKE cluster with SSH aliases `lab-manager` and `lab-worker`. Preserve other clusters and workloads.

For a home LAN, ask:

> Prepare NVKE using `home-manager` and workers `home-pc-1`, `home-spark`, `home-pc-2` over the LAN. Do not use Tailscale. Preserve other clusters and workloads. Stop when the cluster is provisioned; I will deploy my own acir Helm chart later.

The corresponding private connection file is:

```json
{
  "manager": {"ssh": "home-manager"},
  "workers": [{"ssh": "home-pc-1"}, {"ssh": "home-spark"}, {"ssh": "home-pc-2"}]
}
```

Set `worker_count` to the number of worker SSH targets, or omit it to infer the count from the list. In create mode, explicitly use `"worker_count": 0` with an empty or omitted `workers` list to start just the management site and Docker workload control plane. Worker networking and enrollment are deferred.

Worker architecture and addresses are discovered; omitted `network_mode` means `lan`. Final acceptance still checks node identities, readiness, Pod connectivity and Service DNS/HTTP.

The caller needs macOS/Linux, Python 3.10+, OpenSSH and network access to those machines. A skill upload alone does not supply terminal/SSH access. Trusted SSH configuration supplies authentication; do not paste private keys/passwords into chat. For optional Tailscale mode, device authentication and tailnet route/grant approval use the user's account. The default release path downloads prebuilt runtimes and installs runtime prerequisites. If a download fails, resume the same plan after fixing connectivity; no silent source-build fallback runs. Only explicit developer source builds can take hours.

To build the same portable package from a checkout:

```bash
mkdir -p dist
python3 scripts/package-cluster-skill.py dist/vxnip-cluster.zip
```

The ZIP includes instructions, references and runtime scripts. Published ZIPs retain their original contents; a repository rename does not rewrite an installed skill or its private plans. Finish interrupted runs with their original skill and state before upgrading. Site configuration, logs, credentials and private test evidence are excluded. This is a skill/executor package; a manifest pins the separately published AMD64/ARM64 manager and node runtimes downloaded during setup. Packaging a distributable skill fails unless that manifest is included. An offline installer is not yet available.

For connection JSON examples, exact source pins, safety boundaries, creation and read-only result semantics, state and recovery, see the [executor reference](../skills/vxnip-cluster/references/executor.md).

The release installer stops once the NVKE cluster is provisioned and network verification passes. Model bundles and acir-produced Helm charts are obtained and deployed separately by the user.

## Validation boundary

```bash
python3 scripts/test_cluster_bootstrap.py
```

Offline tests cover mixed-architecture artifact selection, Tailscale addresses and approval gates, VM/bare-metal selection, existing-mode dispatch without installers, protected resource drift, unknown inventory, shared-runtime compatibility, SSH trust, interrupted actions, allocation identity, packaging and probe cleanup. ShellCheck and Python/Bash parsing cover runtime files.

Fresh release acceptance records the exact artifacts and checks described in [validation](cluster-skill-validation.md).

CAPI v1beta2 may publish a name-only `status.nodeRef`. The verifier checks a supplied Node UID strictly; if omitted it reports `node_ref_uid_verified: false`, retains the observed Node UID for preservation comparisons, and still requires the exact allocation-derived providerID, physical Host identity, expected address and Node Ready. It does not invent a UID or accept a mismatched providerID.

See the [validation contract](cluster-skill-validation.md) for required checks and coverage limits. Detailed site evidence remains local.

## NVIDIA workers and usable clients

See the [GPU/CDI reference](../skills/vxnip-cluster/references/gpu.md) for two-Spark inputs and explicit host-preparation flags. The executor uses neutral pool names `worker-1`, `worker-2`, etc. Existing pool names do not change; naming alone never triggers recycling.

The exported `bin/nvkectl` binds its own site and configuration, so invoking its absolute path works without `source`. `bin/workload-kubectl` selects the workload API explicitly. [Operator commands](../skills/vxnip-cluster/references/commands.md) distinguish NVKE provisioning status, actual Node/GPU readiness and VXNIP management inventory.

New local-gateway bare-metal installs persist scoped Docker forwarding recovery. Fresh acceptance requires external DNS, numeric-IP TCP and verified HTTPS from every workload node. See [Pod egress](../skills/vxnip-cluster/references/egress.md) for the Docker/OVN boundary and configurable probe endpoints.

## Local-gateway HostPort

The current skill pins the portmap-enabled `runtime-v0.3.0-rc.3` manager/node assets for new clusters. Node artifacts contain portmap 1.9.0 under the architecture-specific SHA-256 manifest; Docker control-plane images contain the same verified plugin and enabled CNI watcher. Fresh acceptance verifies localhost TCP, node-IP TCP and node-IP UDP on every node. No active cluster is upgraded by downloading this release. Keep older skill/plan/state/runtime directories intact. See [HostPort operations](hostport.md) and [validation scope](validation-hostport.md).
