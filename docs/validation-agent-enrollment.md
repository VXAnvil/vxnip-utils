# Outbound Agent validation — 2026-12-03

Validated the new Agent transport on the ThinkPad-hosted `vxnip-w-gtx` NVKE workload cluster and its physical NVIDIA GeForce GTX 1080 Ti worker. The control plane is a Docker container on ThinkPad, not a bare-metal ThinkPad worker. Kubernetes was v1.36.3; the GTX host used Ubuntu 22.04, NVIDIA driver 470.256.02 and compute capability 6.1.

## Migration and transport

Installed the new controller using a systemd drop-in with `VXNIP_ENABLE_LEGACY_SSH=0`. Installed a local root Agent on the workload control-plane container and GTX host. Both original Host identities and allocations remained intact during migration, reported `connectionMode: Agent`, had no `sshTarget`, and accepted authenticated outbound inventory updates. The old management SSH enrollment service and identity-recovery timer were inactive. The GTX Provider helper's `NOPASSWD` sudoers profile was removed; `sudo -n -l /usr/local/sbin/vxnip-kubeadm` subsequently required a password.

Operator SSH sessions were used for one-time installation and observation. VXNIP's bootstrap/reset tasks used its HTTPS queue and the node's local root service; the controller did not invoke SSH or sudo for either operation.

## Departure and rejoin

Used the NVKE API's audience-scoped short-lived client identity, patched only the GTX worker pool's desired count to zero, and requested deletion of its specific NVKE Node. Kept the workload control plane running. After the Agent completed `reset-nvke`, verified the old Kubernetes Node and infrastructure Machine were deleted and the Host claim was released. Restored the same pool's desired count to one.

| Observation | Before | After |
| --- | --- | --- |
| Worker Node | `vxnip-w-gtx-worker1-0944` | `vxnip-w-gtx-worker1-2673` |
| Node UID | `bcf51a7b-ee15-4788-8a53-fa2897b4b533` | `b70b3e9e-e789-4944-a016-9e04480e3aa9` |
| Allocation / provider ID suffix | `4e42d1a9-ed4d-4f11-a265-73074d4a5bfa` | `42b44f4c-2b22-4bee-b667-7a16307ca6ad` |
| Physical Host identity | Same full machine ID | Unchanged |
| Control-plane Node UID | `8b1176a9-5c23-459d-b09f-eec9bd224f5a` | Unchanged |

Both the reset task and new apply task had durable `Complete` receipts. Their bootstrap request payloads had been removed from the management Secrets. The new worker became Ready and exposed `nvidia.com/gpu: 1`. Restored its pre-existing GPU device-plugin selector labels after reallocation; those labels are independent of the VXNIP transport.

## Fresh workload checks

Created ordinary HTTP Pods on the control plane and the rejoined GTX node. Bidirectional Pod HTTP succeeded. Each Pod also resolved and accessed the same ClusterIP Service through cluster DNS. Scheduled a separate Pod requesting one GPU through the existing NVIDIA runtime/CDI setup. Its CUDA driver API test launched a kernel and read back `42` from device memory on the expected physical GTX 1080 Ti (compute capability 6.1). The temporary namespace and all test Pods/ConfigMaps/Service were removed.

Compared the earlier trusted host snapshots with fresh read-only probes. On ThinkPad and GTX, shared Docker/containerd PIDs/restart counts, existing containers, NVIDIA driver fingerprints, physical machine identities and default routes were unchanged. No host reboot, NVIDIA driver update, shared runtime restart or model deployment was performed.

This acceptance covers live Agent migration, one complete departure/rejoin, Pod/Service traffic and scheduled CUDA. It does not claim a physical power-cycle test, a new full conformance run, bearer credential rotation, reverse tunneling of NVKE RPC/Pod traffic, or fresh provisioning of an unprepared machine.

## Automated checks

All Go package tests passed. Agent tests cover durable task handling across a controller restart, duplicate/lost acknowledgments, machine-bound invitation rejection, credential revocation, invalid node addresses, migration preserving claims, no default SSH fallback, offline Agent ownership retention, and waiting for reset receipts before removing finalizers. Five local executor tests cover replay prevention, crash recovery, task identity/action checks and credential file permissions. Existing bootstrap (67 cases), kubeadm helper, identity recovery and management tool tests also passed. Tests requiring separately provisioned envtest or management-bundle fixtures were not claimed as executed; the changed CRD was additionally checked by the real management API using server dry-run before installation.
