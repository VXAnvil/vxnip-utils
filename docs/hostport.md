# HostPort with the OVN local gateway

Local gateway remains in use on shared bare-metal hosts and Docker control
planes. Do not migrate the host uplink, change Tailscale preferences, or enable
OVN's native shared-gateway-only HostPort controller to fix HostPort.

New bare-metal/VM preparation and control-plane image builds install the upstream CNI
portmap **1.9.0** binary under the independent name `vxnip-portmap`. Its AMD64 and
ARM64 archives are pinned by official SHA-256 checksums in
`scripts/fetch-ovn-portmap.py`. The original node-package `portmap` is preserved.
Native publishers include the binary in each node runtime's `SHA256SUMS`.
Released node preparation installs that verified file without another download;
the control-plane image contains it before deployment.
The node also requires the `nftables` package. The nftables backend owns separate
CNI tables and does not use packet mark bits.
OVN native HostPort must remain disabled; never enable two HostPort owners.
Before publishing the chain, the watcher checks OVN's native HostPort chains.
On a fresh shared-gateway node where the native owner is already active, it
leaves OVN as the sole owner. If native HostPort appears after portmap is active,
the watcher reports an ownership conflict and preserves the chain for existing
sandboxes; the operator must resolve it through a drained, planned migration.

`vxnip-ovn-portmap.service` waits for OVN's `10-ovn-kubernetes.conf` and publishes
`05-vxnip-ovn-portmap.conflist`, retaining the network name and all OVN plugin
settings, followed by portmap with `portMappings` capability and SNAT enabled.
OVN's original config is retained for its readiness and cleanup lifecycle.
The watcher removes its chain when OVN removes the source, recreates it after
OVN returns, and refuses foreign configs, symlinks or a modified portmap owner.
Containerd selects the earlier conflist. Confirm its actual selected config
and both ADD and DEL behavior in the deployed runtime.

This code does not roll out to an existing cluster. Previously published runtime
assets and installed skills remain unchanged. A new release must include these
provider scripts and rebuilt control-plane images. Existing clusters require a
separate node-scoped maintenance plan, explicit native-HostPort checks, binary
installation and CNI selection verification. Existing Pod sandboxes retain their
cached CNI configurations; recreate HostPort pods to use the new chain.

## Validation

Run `python3 scripts/test_ovn_portmap.py` for ownership and lifecycle regressions.
`hack/lab/run-hostport-conformance.sh` checks the explicit kubeconfig context and
kind provider IDs before running the one official test on a `portmap-*` cluster.
Use an isolated Linux VM and a separate Kubernetes cluster for the official
`[sig-network] HostPort` conformance case. First reproduce the failure with local
gateway and HostPort disabled, then install the chain and require success.
Also check each local node, TCP/UDP and explicit host IPs, Pod deletion/replacement,
watcher and OVN restarts, Service/DNS/Pod connectivity, and unrelated host routes
and firewall rules. IPv6 localhost is not supported by standard portmap; this
IPv4 validation does not establish IPv6 conformance.

## Rollback

Drain/delete HostPort pods while the chain and binary are still installed so
CNI DEL removes their rules. Stop and disable `vxnip-ovn-portmap.service`, then run:

```bash
sudo /usr/local/libexec/vxnip-ovn-portmap remove --hostport-pods-drained
```

Keep `/opt/cni/bin/vxnip-portmap` until all sandboxes using it have been removed;
their cached CNI DEL still requires it. Do not flush nftables, change global
FORWARD policy or remove unrelated Docker/OVN/Tailscale rules. OVN's original
single-plugin config remains available for subsequent sandboxes.
