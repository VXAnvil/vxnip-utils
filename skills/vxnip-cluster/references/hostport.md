# HostPort on new clusters

The local gateway protects existing host NICs, default routes, Docker and
Tailscale access. Native OVN HostPort in the pinned fork requires shared gateway;
do not switch gateway mode or simply enable its flag to repair local HostPort.

New node runtimes include the verified CNI portmap 1.9.0 binary, installed as
`/opt/cni/bin/vxnip-portmap`. New control-plane images already contain it.
`vxnip-ovn-portmap.service` follows OVN's original CNI readiness file and publishes
an owned earlier conflist. It preserves the OVN network name, original binary
and host routes. Its nftables backend avoids packet mark allocation. When native
OVN HostPort chains already exist on a fresh shared-gateway node, the watcher
leaves native OVN as the sole owner. A later ownership conflict needs a drained,
node-scoped maintenance plan; do not silently remove an active owner's rules.

Fresh create-mode acceptance tests every verified workload node, including the
Docker control plane, with three distinct Pods sharing one numeric HostPort:
localhost TCP, node-IP TCP and node-IP UDP. A restricted host-network client
reserves an unused TCP/UDP port for the test lifetime so an existing host service
is not overwritten. It verifies the exact Pod hostname for each mapping.
Failures prevent `ready: true`. Results retain Node/Pod/image identities and are
saved in the private verification logs. Namespace cleanup checks its recorded
UID. This targeted IPv4 acceptance is not a full conformance-suite claim.

Inspect the watcher journal, the selected `05-vxnip-ovn-portmap.conflist`, binary
version and `cni_hostport` nftables tables when diagnosing a new-install failure.
Do not flush Docker/OVN/Tailscale rules. Existing Pods use cached CNI configurations;
changing an existing cluster requires separate maintenance and HostPort Pod
recreation, not rerunning `create` or replacing an old run's files.

New skill/runtime hashes require new plans for new installations. Preserve the
exact old skill, plan, state and runtime for interrupted older runs. Updating
the installed skill does not authorize changing their active clusters. Existing
mode does not create HostPort probe Pods, install binaries, or repair networks.
