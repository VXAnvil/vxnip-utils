# Mixed networks and worker address recovery

New Agent installations default to `--network-mode mixed`. A may use a LAN or
company VPN address, B a Tailscale address, and C another routed private address.
Tailscale is optional. The user supplies working bidirectional routing, DNS
where used, and firewall permissions. Sharing a tailnet between B and C alone
does not make a non-Tailscale A reachable; use a routed LAN/VPN/subnet router
that actually connects all three.

## Install a new site

Download and verify `install-manager.sh` and its checksum from the same reviewed
vxnip-utils commit, following [the installation guide](agent-enrollment.md).
Run locally on A:

```sh
sudo bash install-manager.sh --address A_REACHABLE_IPV4 --workers 2 --network-mode mixed
```

The address must be assigned to A. A hosts both the NVKE management cluster and
the Docker workload control plane. A prints its manager HTTPS URL, CP address
and separate invitations. On B and C run the matching `install-node.sh`, enter
that URL and each machine's invitation. On multihomed workers select the runtime
address with `sudo bash install-node.sh --node-ip WORKER_RUNTIME_IPV4`.

No management-side SSH access, SSH configuration or passwordless sudo is needed
for this Agent workflow. Initial local sudo authorizes machine preparation.
Using SSH from your laptop to open a machine's terminal is optional provisioning
access; it is not the Agent protocol or Kubernetes transport.

## What the network must carry

| Path | Purpose |
| --- | --- |
| Worker → A TCP 19443 | Pinned HTTPS enrollment, inventory, task polling/results |
| Worker → A TCP 30441 | SPIRE node identity |
| Worker → workload CP TCP 6443 | Kubernetes API, not the manager HTTPS endpoint |
| A/CP → worker TCP 15005 | NVKE agent over authenticated TLS |
| CP → worker TCP 10250 | Kubelet API |
| CP ↔ workers and worker ↔ worker UDP 6081 | OVN Geneve Pod transport |

These are the tooling's endpoint requirements, not a complete site firewall
policy. Preserve reply traffic, required DNS and access to package/image
registries. Permit ICMP needed for path MTU discovery. The CP has a separate
Docker address printed by A (for example `172.30.96.20`); users must provide a
route to it through A and the reverse route to each selected worker address.
For a direct LAN this may be a single CP `/32` route via A on each worker. For
VPNs it may be a company route or a subnet-router advertisement/approval. Do not
route only TCP 19443 and assume the Kubernetes data plane is connected.

Mixed mode observes these routes and leaves gateway routes, VPN preferences,
Tailscale authentication, advertisements, SNAT policy and route acceptance to
the user. It still creates the installation's scoped forwarding/NAT rules for
its Docker CP and Pod egress. This is not a reverse tunnel and cannot cross an
unconfigured NAT or join two disconnected networks by itself.

Workers check routes, source-bound API/SPIRE TCP paths and interface/route MTU
before preparation. The default Pod MTU is 1180; all relevant paths need at
least 100 additional bytes for the IPv4 overlay. `--pod-mtu` on a new A can
select another value; choose a value that fits the smallest path, including
worker-to-worker links. TCP checks do not prove UDP or full-sized Pod traffic.
The SSH executor also runs the existing final Pod/Service/egress/HostPort probes.

`--network-mode lan` retains automatic, scoped CP routes for a common directly
connected subnet. `--network-mode tailscale` explicitly selects existing logged-in
Tailscale peers and its managed CP advertisements/route acceptance. Old sites
without a stored mode retain their previous interpretation on resume. Existing
site routes/modes are never silently migrated.

The SSH skill accepts `network_mode: mixed` and independent `ssh` targets and
runtime `address` fields. A rental hostname or SSH alias can be used for access;
runtime addresses must be assigned IPv4s with the connectivity above. Use the
current checkout/packaged skill: older published skill ZIPs are unchanged. The
legacy SSH skill does not install the Agent address coordinator; use the Agent
manager workflow for automatic worker renumbering.

## An enrolled worker changes its IP

The Agent detects an address replacement on the selected interface and reports
it over its original authenticated HTTPS identity. It retains the same machine
identity and allocation. Ambiguous multihomed addresses, a missing selected
interface or a second change during recovery cause a diagnostic pause.

With the matching Provider, node helper, manager coordinator and NVKE observer:

1. Bind the request to the original Host/claim/CAPI Machine/workload Node UIDs;
   reject stale reports, duplicate addresses, active Agent work and foreign claims.
2. Cordon the worker without draining or deleting running workloads. Prepare
   scoped rules for the new peer address while retaining the old layout.
3. Update the infrastructure address and wait for NVKE to commit its stored node
   IP. Its observer acknowledges only after a successful database transaction.
4. Send a claim-bound Agent task. Its local helper changes only the owned kubelet
   address files and restarts kubelet using durable checkpoints. It never runs
   kubeadm reset, removes an identity, touches models or reinstalls GPU software.
5. Wait for the **same** Node UID to report the new InternalIP and Ready. Refresh
   only that worker's OVN DaemonSet Pod, with its original owner and Pod UID as
   deletion preconditions. Wait for a replacement Ready Pod, the new host IP and
   matching OVN encapsulation annotation before running temporary, small Pod
   checks for bidirectional HTTP and Service DNS/HTTP.
6. Mark the generation Verified, then update Host spec. Admission still rejects
   an allocated address change lacking that exact original-claim proof. Archive
   old peer rules, install the new scoped peer and restore scheduling only if
   recovery applied the cordon. Keep an existing administrator cordon.

The coordinator resumes saved phases after restart. Local helper replay is
idempotent and automatic task retries are bounded to three attempts. A failed
network verifier, identity conflict, changed allocation or repeated renumbering
retains the checkpoint and cordon for inspection; it does not recreate the node
or loop through destructive retries. `sudo vxnip-manager status` shows sanitized
`addressRecoveries` and `addressRecoveryMessages`; detailed checkpoints/probe
logs are private under the manager's `address-recovery/<generation>/` directory.

This supports workers of new Agent sites. It does not migrate A's address, the
workload CP endpoint, DNS, DHCP reservations or external routes. Recovery cannot
repair an underlay that no longer reaches A or the CP. A reachable, stable
manager endpoint is still required. A brief disruption can affect workloads
while kubelet and OVN converge; Ready alone is not the recovery completion gate.

The manager pins both matching controller images by immutable digest and records
their source commits. The NVKE companion source is in the configured public
fork; it is not an upstream NVKE release. The base native bundle is reused for
unchanged charts, profiles and tools. Existing installed clusters/Agents are not
automatically upgraded, and older runtimes without the observer fail the
capability gate before cordon or address mutation. Do not mix installer versions
or delete local state to bypass that gate.

The owned bare-metal OVN template explicitly selects `status.hostIP` for its
Geneve endpoint, overriding an old cached OVS address. Its host API Service path
uses two narrowly scoped NAT rules: the Kubernetes API Service VIP on TCP 443
to this site's CP on TCP 6443, and that path's local gateway source to the
selected node address. Pod Service forwarding, other destinations and firewall
policies are unchanged. The CNI stop hook removes its exact rules. Reinstalling
the manager updates the template; existing `OnDelete` Pods remain in place
until an explicitly authorized refresh or address recovery. Missing matching
network configuration or a replaced DaemonSet blocks recovery before cordon.

Kind prefetches the architecture-specific NVKE manifest directly into its
containerd, avoiding Docker export metadata and absent layers from the other
architecture. A prior failure at this exact image-import gate
can resume with the original Kind container only after checking its ownership,
unchanged controller source revisions, the recorded import error, no CAPI CRD,
no business Pods/PVCs and no tenant/Agent allocation. Other interrupted management
steps retain the original fail-closed behavior; do not clear their journals.
The initializer also sets a site-private `NVKE_STATE_DIR`, so it works from a
system service without `HOME`. A recorded missing-`HOME` failure before NVKE
deployment can resume with the same Kind container and initialized CAPI only
when no CAPI Cluster/Machine, tenant allocation, business Pod or PVC exists.

On low-disk reinstallations, completed local retirement caches can share exact
checksum-verified public runtime files. If free space is below 20 GiB, obsolete
`images.tar` copies from fully retired local sites may be released after
checksum verification. Current runtime files, retirement receipts, credentials,
GPU software and model files are retained; released public images are downloadable.
After management initialization, low-space installations can release verified
image transport archives once the imported image IDs match. They can also remove
public Docker images recorded by completed local retirements, excluding current
images, all container-referenced images and images with custom tags. This uses
individual image removal without force; it never runs a global Docker prune.
CP readiness additionally rejects disk, memory or PID pressure. Kubernetes'
default disk eviction thresholds are retained; a Ready Node with DiskPressure
does not constitute successful workload acceptance.

A clean reinstall can archive the exact published legacy kubeadm helper from
Provider `3add6cdd` before installing the address-capable helper. This requires
no allocation, Agent configuration, prepared runtime unit or active node services.
An interrupted preparation resumes only for that exact recorded file collision;
unknown/custom helpers and other partial mutations remain blocked. The original
helper, local credential, installation journal and model files are preserved.
GPU setup validates the exact isolated runtime root saved in the installation
journal, including a separate `/home` filesystem on small system disks. Custom
service commands/drop-ins still block restart. Once runtime preparation is
complete, resuming GPU/Agent setup does not demand another 10 GiB of free space.

## Verification scope

Offline checks cover mixed routing/MTU and source selection, authenticated
reports, real local API admission rules, NVKE commit/acknowledgment ordering,
coordinator phase resume and conflict handling, helper restart interruption and
model-file preservation. No existing hosts or clusters are contacted by these
checks. Real DHCP renumbering, OVN convergence and GPU workloads still need
separate acceptance on an explicitly selected test site.
