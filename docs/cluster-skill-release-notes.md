# VXNIP cluster skill v0.3.0-rc.5

New clusters retain OVN local gateways and support Pods sharing the same numeric
HostPort across different host IPs and TCP/UDP. This release pins the companion
`runtime-v0.3.0-rc.2` AMD64/ARM64 manager and node artifacts with their published
source identity, sizes and SHA-256 hashes.

- Package the verified standard CNI portmap 1.9.0 nftables binary with node assets
  and rebuilt Docker control-plane images. Preserve the original binaries,
  OVN readiness file, NICs, routes and Tailscale settings. Detect native OVN
  HostPort ownership before activating another owner.
- Persist the owned CNI chain through OVN restarts and node recovery. New node
  preparation consumes the verified packaged binary without a separate download.
- Verify localhost TCP, node-IP TCP and node-IP UDP on every newly provisioned
  node before announcing readiness. An unprivileged host-network client reserves
  a kernel-selected unused TCP/UDP port for the probe lifetime. Record exact
  Node/Pod/image identities and clean the probe namespace by its recorded UID.
- Retain Pod egress recovery, verified DNS/TCP/TLS acceptance, GPU/CDI behavior,
  mixed architectures and LAN/optional Tailscale setup.

Validation includes the unmodified official Kubernetes HostPort test: its failure
was reproduced, then it passed on an isolated ARM64 worker and Docker control
plane, after OVN recreation and with final owner detection. The targeted skill
acceptance also passed on both isolated nodes; disabling HostPort made it fail
and clean its namespace as expected. Details and coverage limits are in
`docs/validation-hostport.md`. This is IPv4 CNI-path validation, not a full fresh
NVKE provision, full conformance suite, physical reboot or Tailscale-underlay
qualification.

This release applies to new installations. Existing clusters, historical
releases and their private plan/state/runtime directories are unchanged. Keep
the exact original skill and runtime for interrupted older runs; create a new
plan for a new installation. Existing-mode inspection remains read-only and does
not create HostPort probes or change networking.
