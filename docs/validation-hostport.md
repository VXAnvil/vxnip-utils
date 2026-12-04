# Isolated local-gateway HostPort validation — 2026-11-29

The reported Kubernetes HostPort conformance failure was reproduced with native
HostPort disabled, then passed with the standard CNI portmap 1.9.0 nftables
backend. Both nodes retained effective gateway mode `local` throughout.

## Environment

- Provider source base: `0e6384ae07f43e1f88dd404410885a8376fb390e`.
- Independent Ubuntu 24.04 ARM64 Lima VM; no host directory mounts, no Tailscale
  installation/configuration in the VM, and a separate two-node kind cluster.
- Kubernetes server `v1.36.4`, official Kubernetes `v1.36.3` `e2e.test`.
  kind does not publish a `v1.36.3` node tag. This patch-level difference is
  recorded rather than presenting this as an exact production-version replay.
- OVN `2.4.2`, image `localhost/nvke/ovnkube:8af51273d52d`, from the existing
  SHA-256-verified VXNIP ARM64 node runtime, NVKE source
  `2f31480b360cbd7fc9d9db7a6ba274a8d0fd5049`.
- Pod CIDR `10.241.0.0/16`, Service CIDR `10.242.0.0/16`, MTU 1180,
  dummy `br-ex`, `--allow-no-uplink`, native HostPort disabled.

The isolated harness ran OVS in the chart's optional ovs-node DaemonSet. That
subchart omitted the `host-var-run-dbus` volume referenced by its mounts; the
missing volume was supplied only in the disposable test chart. Normal provider
installation uses host OVS and does not enable that subchart. Python was added
to the minimal kind nodes to run the same helper shipped in provider images.

## Official conformance results

The focus selected exactly one test, without changing the test source:

`[sig-network] HostPort ... validates that there is no conflict between pods with same hostPort but different hostIP and protocol [LinuxOnly] [Conformance]`

| Run | Result |
| --- | --- |
| Original local configuration | Failed: `Failed to connect to exposed host ports`; repeated localhost `127.0.0.1:54323` failures |
| portmap enabled, worker | 1 passed, 0 failed |
| portmap enabled, Docker control-plane node | 1 passed, 0 failed |
| Worker OVN Pod deleted/recreated; watcher recovery | 1 passed, 0 failed |
| Final code, including native-owner detection | 1 passed, 0 failed |

The restart journal recorded `ready → waiting-for-ovn → ready`. After test Pod
deletion, both nodes had zero remaining portmap DNAT rules. Unrelated nftables
sentinel tables/chains survived the test and OVN restart unchanged.

## Other checks

- Bidirectional cross-node Pod HTTP, Service HTTP, and Kubernetes Service DNS
  passed from both nodes. The disposable namespace was removed.
- 103 Linux checks passed: 12 HostPort ownership/lifecycle/checksum tests,
  3 management-bundle tests, 4 management-tool tests, 66 cluster-bootstrap tests,
  14 egress tests, and 4 kubeadm-helper tests.
- Modified Bash scripts passed syntax checks; Python files parsed; no whitespace
  errors in the patch. No Go implementation changed.
- Local Tailscale remained Running with the same identity, addresses and online
  status; normalized Tailscale/default routes matched the saved baseline.
- No existing workload-cluster API was mutated and no existing host was
  reconfigured. The original VXNIP working directory remained clean.

## Scope and evidence

This validates the IPv4 CNI path on ARM64 Linux. It is not a complete fresh NVKE
provision, AMD64 execution, IPv6 conformance, or cross-Tailscale underlay test.
Full installation of rebuilt release assets and any existing-cluster migration
remain separate from this isolated change. Existing published runtimes and
installed skills were not replaced.

JUnit XML, full logs, exact image/tool/source hashes, network probes and cleanup
results are retained in the private task evidence outside this repository.
Use [the HostPort operations notes](hostport.md) for ownership, persistence and
rollback, and `hack/lab/run-hostport-conformance.sh` to rerun the focused official
case against an explicitly selected `portmap-*` kind cluster.

## New-install skill acceptance integration

The skill acceptance component was separately executed on a new two-node ARM64 kind cluster using the same pinned OVN image and local topology. It reserved unused TCP/UDP host ports and verified exact hostnames for all six node/mapping combinations. Disabling the mapping caused a bounded failure and UID-checked namespace cleanup; restoring it made both nodes pass again. Eight behavior tests cover all-node placement, wrong/replaced identities, exact cleanup, failure preventing readiness, existing-mode zero API calls, and actual TCP/UDP reservation/release. This is component acceptance, not a complete NVKE provisioning run.
