# Install the outbound node Agent

The installers on this page set up an Agent manager, enroll nodes and remove them again. The Agent protocol itself (enrollment, polling, the task model, revocation and legacy SSH compatibility) is part of the provider; see its [Agent protocol](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/main/docs/agent-enrollment.md) page.

The provider files these commands use (`scripts/issue-agent-invitation.py`, `scripts/install-node-agent.sh`, the CRDs and the helper) are copied in by `make provider`. Run it once in a checkout before the commands below.

New A installations default to `--network-mode mixed`: Tailscale is optional and
the user provides bidirectional host, workload API and Pod transport routing.
`lan` and `tailscale` explicitly opt into their existing scoped route setup.
The matching Agent/Provider/NVKE versions also coordinate worker IP changes with
identity checks, durable local recovery and Pod/Service verification before
restoring scheduling. Existing sites are not automatically migrated. Read
[mixed networks and worker IP recovery](mixed-network-address-recovery.md)
before choosing addresses or starting a DHCP acceptance run.

## Existing-site migration

Build the controller for the manager's native Linux architecture from the pinned provider checkout that `make provider` keeps in `.provider`. For AMD64:

```sh
make provider
(cd .provider && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -o ../vxnip-controller ./cmd/vxnip-controller)
```

Transfer this checkout's install scripts, the fetched CRDs, and the binary to the manager. On the manager, run the one-time installation using its existing management state directory (the directory containing `site`, `bundle`, and `management.kubeconfig`):

```sh
sudo bash scripts/install-agent-manager.sh /path/to/site ./vxnip-controller 192.168.50.10
```

The installer validates the CRDs against the API before applying them, installs a separate controller binary and systemd drop-in, and listens on `https://192.168.50.10:19443`. It disables the old SSH enrollment service and management-side SSH identity recovery timer. Existing cluster/Node/allocation identities are preserved. Enroll all existing hosts, including Docker control-plane hosts, before changing allocations. While a legacy host has not enrolled, its existing workload keeps running but its inventory cannot be refreshed by the new controller.

The server certificate is copied to each node's invitation directory as `ca.crt` and used as its explicit TLS trust anchor. The generated certificate expires after 90 days; renew and redistribute trust through an administrator-controlled channel before expiry. No insecure TLS mode is implemented.

## Enroll a prepared machine

For new nodes, use the one-command installer below. The scoped-directory workflow in this section remains available for prepared nodes and explicit identity-preserving migrations.

Prepare the local container runtime, CNI, kubeadm/NVKE dependencies and root-owned helper first. Existing prepared nodes can install the Agent without resetting their allocation. The initial installer changes neither Kubernetes membership nor the driver/runtime.

For an unallocated machine, the local preparation wrapper uses the pinned worker artifacts and skips Provider SSH keys, SSH users and sudoers rules:

```sh
sudo bash scripts/prepare-agent-node.sh baremetal --check /path/to/verified-artifacts
sudo bash scripts/prepare-agent-node.sh baremetal --apply /path/to/verified-artifacts
# Or, inside a clean dedicated VM:
sudo bash scripts/prepare-agent-node.sh vm --apply /path/to/verified-artifacts
```

The bare-metal path preserves the shared Docker/containerd runtime and existing NVIDIA driver and creates the existing isolated NVKE runtime. Its prerequisites, clean-node checks and optional storage directory still apply. GPU/CDI preparation remains the documented explicit opt-in. Never run clean-node preparation on an allocated machine merely to install the Agent.

Get the VXNIP identity hash and a local routable IPv4 address on the node. The hash uses the fixed `vxnip:` namespace:

```sh
python3 -c 'import hashlib,pathlib; print(hashlib.sha256(("vxnip:"+pathlib.Path("/etc/machine-id").read_text().strip()).encode()).hexdigest())'
```

On the manager, select its management kubeconfig, then issue an invitation bound to that exact identity:

```sh
export KUBECONFIG=/path/to/site/management.kubeconfig
python3 scripts/issue-agent-invitation.py \
  --machine-id FULL_64_CHARACTER_HASH --node-ip 192.168.50.11 \
  --endpoint https://192.168.50.10:19443 \
  --ca-file /path/to/site/agent-control/ca.crt \
  --output /private/node-invitation
```

Transfer the invitation privately to the named machine and install there:

```sh
sudo bash scripts/install-node-agent.sh /private/node-invitation
```

Invitation lifetime, node credentials and heartbeats are described in the provider's [Enrollment and polling](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/main/docs/agent-enrollment.md#enrollment-and-polling). To inspect allocations, failures and revocation, see [Allocation, departure and failures](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/main/docs/agent-enrollment.md#allocation-departure-and-failures).

## One-command node installation

Update the manager's controller binary and rerun `install-agent-manager.sh` once. It packages the allowlisted node scripts and pinned runtime manifests, and sets `VXNIP_AGENT_INSTALLER_BUNDLE` to the resulting archive. Existing Agent identities, allocations and TLS trust remain intact. A separately deployed gateway can use `vxnip-agent-server --listen ... --cert ... --key ... --bundle ... --namespace ...` with its management kubeconfig; keep its credential namespace consistent with its controllers.

The administrator now issues an invitation without knowing a node address or machine ID:

```sh
export KUBECONFIG=/path/to/site/management.kubeconfig
python3 scripts/issue-agent-invitation.py \
  --endpoint https://MANAGER:19443 \
  --ca-file /path/to/site/agent-control/ca.crt
```

Give the displayed manager address and invitation code to the machine owner through a private channel. Each code belongs to the first machine that claims it. An optional `--output /private/invitation` writes the code to a private file instead of standard output. The code contains the manager certificate fingerprint, so its CA does not need to be copied separately. First use binds the invitation to the node's generated identity and random credential using an atomic Kubernetes update. An unclaimed code expires after 15 minutes; its bound installation can finish or resume for two hours. Reuse by another machine or credential is rejected.

On an unallocated Ubuntu 22.04/24.04 AMD64/ARM64 machine, run the standalone entry point locally. An empty or absent `~/.ssh` directory is supported: no SSH client configuration, keys, SSH server, or passwordless sudo setup is required.

For a fresh Ubuntu installation without curl or Python, this single block prepares the download tools, verifies the entry script and starts it. Use a local terminal with administrator privileges and Internet access:

```sh
sudo bash <<'VXNIP'
set -euo pipefail
export LC_ALL=C
printf '⏳ Preparing download tools\n'
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-remove --no-install-recommends curl ca-certificates
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
base=https://raw.githubusercontent.com/VXAnvil/vxnip-utils/main
entry=install-node.sh
curl --proto '=https' --proto-redir '=https' -fL --retry 3 "$base/$entry" -o "$work/$entry"
curl --proto '=https' --proto-redir '=https' -fL --retry 3 "$base/$entry.sha256" -o "$work/$entry.sha256"
(cd "$work" && sha256sum -c "$entry.sha256")
bash "$work/$entry"
VXNIP
```

For a fresh A (manager plus Docker workload CP), use Ubuntu 24.04 and change `entry=install-node.sh` to `entry=install-manager.sh` in the same block. The manager bootstraps Docker automatically; a Worker downloads its isolated containerd/runc automatically. Alternatively, transfer the verified standalone script through a local console/USB and run `sudo bash install-manager.sh` or `sudo bash install-node.sh`; the scripts bootstrap missing base packages without Python. A still requires its documented RAM/disk resources and a standard Ubuntu kernel. OS installation and network setup remain prerequisites. NVIDIA Worker dependencies are prepared automatically as described below.

Installer prompts and progress are in English. Quiet operations print `⏳` heartbeats every 10 seconds with the current stage and elapsed time, including dependency installation, runtime extraction, manager startup, enrollment and removal waits. Downloads include the received MiB and a percentage when the size is known. `✅` means the step returned successfully; `❌` means the step failed. A heartbeat indicates that the installer is alive, not that the operation has succeeded. Detailed command output stays in the displayed private log.

For a pinned deployment, replace the branch name in that URL with the reviewed full commit ID. The script prompts only for the manager address and invitation code; code entry is hidden. A bare IP or domain uses HTTPS on port 19443; an explicit `https://` URL keeps its specified port (or 443). Invalid address syntax and malformed/expired/used codes can be corrected in the same terminal session. This development installer is separate from the older published SSH runtime/skill release. Update the manager controller alongside the installer so it provides the authenticated, read-only online-status API.

The installer selects its local address from the route to the manager. A multihomed operator can override it with `--node-ip`. Unattended runs can supply `--server https://MANAGER:19443 --invite-file /private/code`; the invitation is never passed in command arguments or URLs. The installer obtains the manager certificate, verifies its exact SHA-256 fingerprint before sending credentials or downloading code, then enables normal CA/hostname/date verification for HTTPS. A mismatch stops installation without sending the invite.

Node components come from the fixed published NVKE node runtime for that architecture. Separate containerd 2.2.1 and runc 1.3.3 assets come from their official upstream releases and are pinned by SHA-256. All downloads are verified before use; interrupted downloads retain private partial files and resume with validated HTTP byte ranges. The installer uses `/opt/vxnip/runtime` and the dedicated NVKE socket/root, and does not install/restart shared Docker or containerd. Dependencies are installed through Ubuntu's package manager only if missing. Matching libevent library updates required by newly installed OVS dependencies are allowed; package removals and other existing package upgrades are rejected, and automatic service restarts are suppressed. Working NVIDIA drivers and usable Toolkit versions are preserved. Fresh managers enable the device plugin automatically for detected GPU Workers; `--no-gpu-workers` disables that manager behavior.

Existing Kubernetes allocations or unknown CNI state are rejected before dependency installation. The preparation configures forwarding and bridge filtering, loads OVS, completes the supported NoCloud profile, and disables only known unused swap files while saving the original fstab. In-use/unknown swap and unknown cloud-init seeds stop with an actionable error. A system container is not a supported fresh-node target; real machines and VMs use the same isolated preparation path.

On success the console reports the registered Host name. This means inventory is ready for allocation, not that Kubernetes membership or the network has already been created. Existing NVKE/SPIRE, workload API and Pod network reachability requirements still apply when a node is allocated.

Installation state and logs are root-only under `/var/lib/vxnip-installer`. Re-running the same command after a network failure automatically reads the saved address and invitation, preserves identity and completed steps, and resumes verified partial downloads. Progress shows MiB and, when known, a percentage. A replacement invitation for the same manager keeps the same local credential and downloads. Manager bundle builds are reproducible; if the bundle changes after privileged preparation began, the installer retains its original verified cached bundle. An interrupted privileged preparation is left for inspection instead of blindly replayed; the error identifies the private log.

If the system filesystem has less than 10 GiB free, a fresh preparation places
the isolated containerd data in the root-protected `.vxnip-node-runtime` sibling
of the selected installation directory. That filesystem must have at least
10 GiB free. The choice is saved before preparation and reused on retry; an
already prepared or interrupted runtime keeps its original location. Runtime
data stays outside the installation journal, so retirement does not move an
active runtime path while archiving that journal. Shared Docker/containerd
storage is unchanged.

Manager reinstalls can share large public runtime files with a completed local
retirement when the architecture, published asset receipt and each file's
SHA-256 agree. Both the downloaded bundle and its runtime view retain their
paths and bytes; only identical files on the same filesystem are hard-linked.
Private retirement records, models, credentials and changed files are not
replaced. This avoids retaining two physical copies of the same runtime after
rebuilding a test site.

On an already registered node, the same command checks both the local service and its authenticated, recent manager heartbeat. It enables/starts a stopped Agent and waits for a new heartbeat. An unreachable manager or revoked identity produces an actionable failure while retaining the original identity and allocation. Online-status checks do not update inventory or dispatch pending tasks. Never delete installer or Agent state to bypass an existing allocation. Only one installer can run on a machine at a time.

### Automatic NVIDIA dependencies

On a fresh unallocated Worker, `install-node.sh` defaults to `--gpu auto`. PCI/NVML detection skips GPU packages on CPU-only machines. A detected NVIDIA GPU triggers automatic preparation before the Agent registers its inventory:

1. Preserve a working driver. For a new host with no installed driver, use Ubuntu's `ubuntu-drivers install --gpgpu` hardware selection and install the matching `nvidia-utils` branch. An unhealthy existing driver is retained for diagnosis or reboot rather than silently replaced.
2. Preserve Toolkit >= 1.18 with the required runtime/CDI tools. Otherwise use NVIDIA's stable, signed APT repository and install all four Toolkit packages at `1.20.2-1`. A new repository key must match the installer-pinned SHA-256; an existing trusted stable source is reused. Required supporting library updates are allowed; package removals and unintended upgrades of installed drivers or shared runtimes/services are blocked.
3. Generate a root-only-state, project-private CDI spec, configure only the fresh isolated NVKE containerd, and verify CRI RuntimeReady. The default runtime stays `runc`; the `nvidia` RuntimeClass uses a private NVIDIA runtime configuration with CDI and a narrowly allowed bootstrap annotation. Shared Docker/containerd and `/etc/nvidia-container-runtime/config.toml` are not reconfigured.

If the new driver cannot load until reboot, the installer saves its bound credential, invitation and GPU phase, installs a root-owned `vxnip-node-install-resume.service`, and exits with code 75 and a `⚠️` message. Reboot locally; the enabled service resumes from that journal, checks the loaded driver, then continues Toolkit/runtime setup and enrollment without retyping the invitation. Follow `journalctl -u vxnip-node-install-resume -f`. It disables its boot trigger after successful enrollment. A long delay can outlive the invitation reservation; rerunning interactively can accept a replacement invitation while keeping verified downloads and completed GPU preparation.

The installer does not reboot or disable Secure Boot automatically. Ubuntu prefers signed driver modules; firmware/MOK confirmation can still require the machine owner after reboot. If the driver remains unavailable, the service preserves the state and reports the problem rather than repeatedly installing drivers or claiming success. `--gpu required` rejects missing NVIDIA hardware; `--gpu off` skips automatic GPU preparation for operator-managed runtimes. Retrofitting an existing prepared CPU runtime into a GPU runtime is not automatic; its configuration is retained.

GPU package/driver selection, same-boot retry, reboot persistence, identity checks and isolated runtime configuration have automated command-double coverage. Fresh physical GPU driver installation and firmware/MOK acceptance still require hardware validation; the existing GPU host's driver/Toolkit versions were inspected without reinstalling them.

Implementation references: [Ubuntu driver installation](https://ubuntu.com/server/docs/how-to/graphics/install-nvidia-drivers/), [NVIDIA Toolkit installation](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html), [NVIDIA CDI](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html).

## Removal and teardown

For a site created by `install-manager.sh`, download `uninstall.sh` and its matching `uninstall.sh.sha256` from the same repository revision on the management host. Verify them with `sha256sum -c uninstall.sh.sha256`. This self-contained entry point also works with the previously installed manager; no checkout, node-side SSH or reinstall is needed.

Choose one command on the management host:

| Command | Result |
| --- | --- |
| `sudo bash uninstall.sh worker worker-1` | Drain and remove this worker pool; wait for the local Agent reset receipt, released claim and removed Node. Preserve the workload control plane and management cluster. |
| `sudo bash uninstall.sh cp` | Remove the site's workers first, then the workload cluster, Docker control plane, private volume including etcd data and routed network. Preserve the management cluster. |
| `sudo bash uninstall.sh manager` | Perform workload teardown first; require released Workers to finish local identity retirement, then delete management and archive the completed installation state. |

The command displays its scope and asks for the exact worker/site/cluster name once. Use `--dry-run` to preview scope, `--yes` to accept that scope non-interactively, and `--state /var/lib/vxnip-manager/OTHER-SITE` for a different installation record. `--timeout 900` is the default per cleanup phase. An interrupted command resumes from its saved target IDs and receipts when repeated; it does not recreate removed resources.

Removal persists a disabled worker slot and upgrades the local command wrapper before restarting the reconciler, so an old automatic allocator cannot recreate the removed pool after a reboot. A disabled slot cannot be reactivated by issuing another invitation. Worker/CP removal retains the local Agent connection and runtime so the manager remains usable. Full manager deletion requires every non-CP Agent identity to be retired and revoked first. If a node still needs retirement, the command stops with an actionable message and keeps the management gateway online; finish the node command and rerun the same manager removal.

An offline node, failed reset or identity mismatch retains the management services and claim for diagnosis. There is no force-finalizer removal or SSH fallback. Docker resources require this installation's ownership label and unchanged IDs; unrelated containers and shared Docker/containerd are retained. The management delete command refuses sites adopted with `--existing-state`, other hosted workload clusters, active claims and unfinished tasks. Incomplete teardown state is never discarded or reinterpreted as a fresh installation.

### Retire and install again

Use matching current installers on A and the Workers. To retire a complete site while preserving model weights and allowing the original install commands to work again:

1. On A, run `sudo bash uninstall.sh cp`. This releases all Workers through their local Agents and removes the workload CP, while retaining the management gateway.
2. On **each Worker**, run `sudo bash install-node.sh --retire` and wait for success. This confirms revocation with the original gateway, disables the node Agent, NVKE/nke Agent, SPIRE, kubelet, local network recovery, allocation recovery, portmap watcher, isolated runtime and installer-resume boot triggers, and privately archives the old connection/journal/receipts. Model directories, GPU drivers, CUDA, Toolkit, machine identity, verified downloads and the isolated runtime are preserved. A confirmed retirement checkpoint can resume interrupted local cleanup without contacting the old manager again. Previously retired nodes with a verified local connection archive can rerun this command to finish boot-trigger cleanup.
3. On A, run `sudo bash uninstall.sh manager`. After proving cleanup and Docker resource deletion, it archives the original state under the state directory's parent, `.retired/<directory>-<installationID>/`. Exact matching peer network configurations and recovery units are archived too, so a new CP subnet does not conflict with stale recovery settings. Repeating manager removal reads the private completion receipt and does not recreate resources.
4. Re-run the original A installer with its desired address and Worker count. It creates a new installation identity and new invitations. Run the normal node installer on the Workers with those new invitations; it discovers retained preparation, verifies its pinned binaries/configuration, starts only the verified isolated runtime when necessary, waits for CRI readiness, re-enables the verified portmap watcher, and enrolls a new connection. No manual journal deletion, machine hash, `--reuse-prepared` flag or manager-to-node SSH is required.

Completed manager records left by an older installer are also checked and archived automatically when the current installer starts a new installation. The old machine identity and complete worker/CP/manager receipts must match, Docker must be available to verify that owned resources are absent, and the old services must be stopped. An active, partial, adopted or ambiguous installation is preserved with an error.

This is cluster retirement with reusable host preparation. It does not uninstall shared Docker, remove GPU software, erase disks or prune user volumes. Keep model weights and generated data in independent host directories; deleting a workload CP still intentionally deletes that CP's etcd volume. Starting a verified prepared runtime is an explicit installer step; standalone `verify-prepared-node.py` inspection remains read-only by default.

The teardown paths have automated behavioral and network-command-double coverage. Full destructive teardown of a newly installed physical site still requires operator acceptance.

The source of `install-node.sh` is `scripts/node-install.py`; regenerate with `python3 scripts/build-node-install-script.py`. `make verify-generated` checks that the committed installers match their sources. `scripts/test_node_install.py` verifies that the standalone entry point matches its source, as well as architecture selection, certificate rejection, checksums, resume behavior, unsafe archive rejection, existing allocation protection and ambiguous mutation handling.
