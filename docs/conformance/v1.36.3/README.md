# Kubernetes v1.36.3 conformance — 2026-12-01

All 446 Conformance tests passed on a VXNIP workload cluster with a Docker control plane and two DGX Spark workers.

```text
Ran 446 of 7579 Specs in 2882.296 seconds
SUCCESS! -- 446 Passed | 0 Failed | 0 Pending | 7133 Skipped
```

- **Run:** 2026-12-01, 02:24–03:12 UTC. Hydrophone v0.8.0, `hydrophone --conformance -p 4`, which ran `registry.k8s.io/conformance:v1.36.3` with `ginkgo --focus=\[Conformance\] --skip= --procs=4`.
- **Logs:** [`e2e.log`](e2e.log) and [`junit_01.xml`](junit_01.xml), as Hydrophone downloaded them.
- **Procedure:** [Run Kubernetes conformance](../../conformance.md).

## Cluster

- **Kubernetes:** v1.36.3 on all nodes.
- **Control plane:** a Docker control plane, image `vxnip-control-plane:public-1.36.3`, on an AMD64 host with kernel 7.0.0-43-generic; Debian 13, containerd 2.3.0, limited to 3 CPUs and 4 GiB.
- **Workers:** two NVIDIA DGX Spark (GB10, ARM64) bare-metal workers; Ubuntu 24.04.5 LTS, kernel 7.0.0-1025-nvidia, containerd 2.2.5.
- **CNI:** OVN-Kubernetes 2.4.2 (`localhost/nvke/ovnkube:8af51273d52d`) in local gateway mode. Native OVN HostPort is off; every node chains CNI portmap 1.9.0 after OVN, as described in [HostPort](../../hostport.md).
- **Management:** Cluster API v1.13.6, cert-manager v1.21.1, NVKE controller image `vxnip-public-nvke-controller:2f31480b`.

## Notes

- `[sig-network] HostPort validates that there is no conflict between pods with same hostPort but different hostIP and protocol` passed. It is the test that failed before the portmap chain; see [HostPort validation](../../validation-hostport.md).
- For the run, the control plane was cordoned and its spare capacity reserved with a pause pod, the `vxnip.nvke.dev/experiment` taint was lifted from both workers, and one application Deployment was scaled to zero. The taint, the pause pod and the Deployment were restored afterwards; the control plane stays cordoned.
- The two `NoExecuteTaintManager` tests tainted one worker each. On both, the DaemonSet pods without a matching toleration were deleted and recreated after the taint was removed. The finished pods on the first worker were deleted too; their logs had been saved before the run.
