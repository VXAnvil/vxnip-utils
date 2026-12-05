# One-command node installer validation — 2026-12-03

Validated on a new Ubuntu 24.04 AMD64 VM hosted on the authorized ThinkPad. The test used a separate HTTPS Agent gateway on port 19444 and an isolated Secret namespace. The existing ThinkPad/GTX workload cluster and its controller stayed running throughout node installation.

Before installation, the VM had no Docker, no shared containerd, and no VXNIP helper. The test harness supplied the single standalone bootstrap file and the same two inputs a node owner supplies: manager URL and invitation code. No source checkout, machine hash, node IP selection, CA copy or runtime artifact was supplied to the node.

The installer verified the manager certificate from the invitation, selected AMD64 automatically and downloaded:

| Component | Verified download bytes |
| --- | ---: |
| Published NVKE node runtime | 683,145,212 |
| Upstream containerd 2.2.1 | 35,057,737 |
| Upstream runc 1.3.3 | 11,981,704 |

All archives/binaries were checked against their pinned SHA-256 values before use. A first attempt stopped at the dependency simulation because the base image's libevent subpackages needed matching versions. The final dependency policy permits those required matching libraries while continuing to reject package removals, host runtime/driver/service upgrades and automatic service restarts. The same installation then reused its downloads and identity, completed dependency/NoCloud/network/runtime preparation, and enrolled successfully.

Verified the registered Host was `connectionMode: Agent`, had no SSH destination, reported fresh verified inventory and remained unallocated. The isolated containerd and node Agent were active; the Agent was enabled for boot. Docker and shared `/usr/bin/containerd` remained absent, and no Provider sudoers profile was created. Running the installer again preserved the same credential, Host, component downloads and state and returned “already installed.” Restarted only the test VM, verified its changed boot ID and confirmed its original Agent identity resumed authenticated heartbeats automatically.

Updated the authorized ThinkPad management controller and verified its production installer-bundle endpoint over the original trusted CA. Both existing workload Nodes kept their UIDs/provider IDs and Ready status, the GTX retained one allocatable GPU, and management SSH remained disabled. The one-command installation test VM was never allocated to that workload cluster.

Automated checks cover AMD64/ARM64 selection, official runtime manifest pins, certificate mismatch rejection, cached/corrupt downloads, validated Range resume, unsafe archive rejection, existing allocation protection, dependency upgrade boundaries, ambiguous mutation handling, generated standalone-source equality, bundle credential exclusion, first-use invitation binding, expiry/resume and rejection of unscoped adoption of an existing host. Existing Go lifecycle/controller tests and the 67-case bootstrap regression suite passed.

The real-machine installation test used AMD64. ARM64 selection and source asset/checksum metadata are covered, but a fresh ARM64 hardware installation is not claimed. Registration is separate from allocation: this test does not claim a new Kubernetes join, Pod networking or GPU readiness for the clean VM. Those lifecycle checks were separately recorded in `validation-agent-enrollment.md` for ThinkPad/GTX.
