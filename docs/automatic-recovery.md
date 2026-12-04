# Automatic worker recovery

A headless Spark can restore Tailscale while remaining unusable as an NVKE
worker. Two independent boot failures were observed on the dual-Spark lab:

- `plymouth-quit-wait.service` waited forever. The packaged NVKE agent is
  ordered after `multi-user.target`, so allocation recovery never reached the
  kubelet start.
- A cached SPIRE agent SVID expired while the host was unavailable. Join
  tokens are single use; restarting the agent with its consumed token could
  not re-attest it. Kubernetes Ready did not establish that the NVKE agent's
  authenticated endpoint was available.

## What new management and worker runtimes install

The NVKE allocation helper adds a Plymouth drop-in only on hosts with that
service. It first permits a 30-second normal wait, then a bounded splash quit,
with a 40-second systemd deadline. An equivalent existing drop-in is retained;
conflicting administrator configuration is an explicit error. The recovery
timer remains separate from `multi-user.target`.

The helper records the stable host SPIFFE ID from a successful, root-attested
local Workload API response. The binding is allocation-specific and cannot be
learned from an expired identity or a caller-supplied replacement ID.

Management initialization installs a site-specific systemd timer which runs
`recover-nvke-identity.py` every 20 seconds. It selects only opted-in,
current-generation discovered Hosts whose current claim matches a provisioned
NVKE Machine. It uses the site's existing private Provider key and pinned
known-hosts file; no new SSH identity or global sudo grant is needed.

For each target, the existing allocation helper rechecks physical machine ID,
allocation UID and NVKE mode. Recovery happens only if the Workload API is
unavailable and the current SPIRE process's boot journal confirms both an expired SVID and rejection
of a consumed join token. The manager verifies the existing stable host
registration and its non-admin `unix:uid:0` selector before issuing a
five-minute, single-use token for that host's existing join-token alias.
The worker checks the stable identity and boot ID again, backs up its config
in root-only state, replaces only the join token, and restarts SPIRE. Only
after the original host SVID is available does it restart the NVKE agent and
start an already configured kubelet.

Network failures do not issue tokens. Healthy identities are left alone.
Pending tokens are privately journaled and reused after a lost response.
Neither the journal nor child-process error messages include token values.
The workload Node UID, Provider allocation and stable host SPIFFE ID are kept.
There is no kubeadm reset, certificate-validation bypass or broad firewall
change.

## Existing installations

These changes ship in newly built management/control-plane runtimes. Existing
published archives remain immutable; a Git push does not upgrade an installed
runtime or change the skill's published runtime pins. Do not rerun `create` on
allocated hosts to obtain this fix.

An operator upgrading an existing installation must retain the current
allocation and trust configuration, install the new allocation helper and
manager timer through its maintenance workflow, and seed each identity binding
while its existing host SVID is healthy. If the old SVID has already expired
before the binding was recorded, restore the exact previously verified host
identity first. Automatic recovery deliberately refuses to invent that binding.

## Verification

Run `python3 scripts/test_identity_recovery.py` and the existing helper,
management packaging and bootstrap tests. The new tests exercise startup
timeouts, changed identities/boots, current claims, stale discovery, token
reuse, secret redaction and refusal to rotate for an ordinary network failure.

For a real recovery check:

1. Record physical machine hashes, Node UIDs, Provider IDs, host SPIFFE IDs,
   current boot IDs and GPU UUIDs.
2. Confirm the manager timer is enabled and both authenticated agent
   endpoints have current certificates.
3. Reboot both workers and observe new boot IDs, fresh kubelet leases, Ready
   Nodes, the same identities and healthy SPIRE/NVKE agent endpoints. A
   deliberately restored, previously expired cache tests the re-attestation
   branch without waiting several hours.
4. Run fresh bidirectional Pod HTTP, Service DNS/HTTP, Pod external DNS/TCP/TLS,
   HostPort and scheduled CUDA kernel checks. Cached GPU capacity and Pod
   Running fields on a NotReady Node are insufficient.
5. Separately test an actual loss and restoration of electrical power when a
   remote power controller or an onsite operator is available. A software
   reboot does not establish abrupt-power-loss recovery or firmware power-on
   behavior.

SPIRE's [join-token documentation](https://spiffe.io/docs/latest/deploying/configuring/#join-token)
explains the single-use bootstrap token and the requirement for an unexpired
SVID on subsequent starts.
