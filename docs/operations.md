# Install and operate VXNIP

## Build a reproducible control-plane image

For a fresh Ubuntu host, [Prepare public inputs](public-inputs.md) supplies the public-source dependency image, verified artifacts and tools used by this workflow.

Build on a Linux host with Docker BuildKit/Buildx whose native architecture matches the verified NVKE artifacts. Supply a Kind-derived dependency image with systemd and the pinned NVKE node dependencies. The builder installs Kubernetes 1.36.3, the OVN 2.4.2 charts, NVKE agent, SPIRE agent, portmap and their services from the checksum-verified artifacts. It checks that the dependency image carries the same OVN 2.4.2 images deb, which NVKE imports on first boot; build that image with it as `CAPD_CNI_IMAGES_DEB_PATH`. SSH, Python, sudo and cloud-init are installed at build time if missing. The published bundle carries the resulting image.

```bash
bash scripts/build-nvke-control-plane.sh \
  cwe-capd-kindest-node:local /path/to/verified-amd64-artifacts \
  vxnip-control-plane:1.36.3 /boot/config-$(uname -r)

VXNIP_CONTROL_PLANE_IMAGE=vxnip-control-plane:1.36.3 \
  bash scripts/package-nvke-management.sh \
    "$NVKE_CHECKOUT" "$LINUX_TOOL_DIR" \
    "$KIND_NODE_IMAGE" "$NVKE_CONTROLLER_IMAGE" "$NVKE_PROFILE_IMAGE" \
    /path/to/new-management-bundle
```

The builder checks the OVN charts installation and cloud-init settings, and preserves each container's machine ID across restarts. Rebuild the control-plane image and regenerate the bundle to apply image fixes; existing images are not updated in place.

Build and package from a checkout of this repository after `make provider`, which copies in the pinned provider files the bundle needs; install, enroll and recover through the bundle. [`config/management-bundle-files.txt`](../config/management-bundle-files.txt) selects the runtime files, preserving paths and executable modes. The bundle includes tools, NVKE assets, images and SHA-256 checksums. Packaging checks the control-plane helper and Kubernetes version; initialization verifies checksums and loaded image IDs. Three-image management bundles remain supported.

Initialization persists minimum inotify limits of 2048 instances and 1048576 watches for Kind and OVN, preserving higher administrator settings.

On the target host, run the bundled installer. It uses the provider files covered by the bundle's manifest.

```bash
sudo bash /path/to/new-management-bundle/provider/scripts/init-nvke-management.sh \
  /path/to/new-management-bundle /var/lib/vxnip-site \
  192.168.50.10 192.168.50.0/24 vxnip-site
```

For a Docker tenant, set `CP_IMAGE=vxnip-control-plane:1.36.3` when running `install-nvke-docker-gpu.sh`. The installer verifies its labels and helper hash, imports its bundled Kubernetes image archives, waits for the OVN image import, and starts the tenant. The `CP_BASE_IMAGE` build path remains available for development.

The kernel config included in the image must match the target Docker host. Build a new image for a different kernel. Node dependency packages and images must match the pinned NVKE revision and host architecture.

## Load a management site in a terminal

The client export includes the management kubeconfig and grants its privileges to the directory's owner. Export it only for an intended management operator.

```bash
sudo bash scripts/configure-vxnip-client.sh /var/lib/vxnip-site \
  /home/ubuntu/.config/vxnip/sites/lab /path/to/workload.kubeconfig

source /home/ubuntu/.config/vxnip/sites/lab/env.sh
nvkectl --site "$NVKE_SITE" get clusters
kubectl --kubeconfig /home/ubuntu/.config/vxnip/sites/lab/management.kubeconfig get vxniphosts
kubectl --kubeconfig /home/ubuntu/.config/vxnip/sites/lab/workload.kubeconfig get nodes
```

The script copies the matching `nvkectl` and `kubectl`, creates a private CLI configuration, and exports only environment variables. Commands use the full `nvkectl` and `kubectl` names, with explicit kubeconfig paths for management and workload operations. Source that file in each terminal, or source it from the intended user's shell startup file.

## Inspect networking and recovery

Run the doctor from the host whose connectivity you are diagnosing. Choose the real peer and endpoint CA.

```bash
python3 scripts/vxnip-network.py \
  --peer 100.100.0.20 --spire 192.168.50.10 \
  --api-url https://172.30.91.10:6443 --ca /path/to/public-ca.crt --agent

sudo python3 scripts/vxnip-network.py --peer 172.30.91.10 \
  --spire 192.168.50.10 --api-url https://172.30.91.10:6443 \
  --ca /path/to/public-ca.crt \
  --cri unix:///run/vxnip-nvke-containerd/containerd.sock
```

The JSON report distinguishes route/MTU, TCP SPIRE, CA and hostname-verified API readiness, CRI, and the presented agent certificate's expiry. An expiry check reads the public certificate. UDP reachability is reported as requiring a workload check. Run `check-nvke-lab-workers.sh` on two Ready nodes for bidirectional Pod traffic over OVN.

The Docker tenant installer invokes `configure-vxnip-manager-network.sh`. Its systemd unit restores scoped API, agent, kubelet, UDP 6081 and return-traffic rules. HTTPS egress follows the actual default-route interface. The generated configuration is immutable for that installation. Use a new tenant/layout for changed endpoints.

For Tailscale, add `NETWORK_MODE=tailscale` to the trusted layout. The manager advertises the API and SPIRE `/32` routes while preserving other advertisements and disables subnet SNAT to retain the worker's source address. Approve the routes and relevant grants in the tailnet. On the remote worker, enable route acceptance. Route approval remains an administrator action.

`OVN_MTU` can be set explicitly in the layout. By default, the installer derives it from the manager-to-worker route's interface MTU with 100 bytes reserved for the IPv4 overlay. A Tailscale MTU of 1280 gives a Pod MTU of 1180. The OVN updater lowers an existing larger MTU and restarts the affected control-plane components. The worker recovery script accepts private IPv4 and the Tailscale shared address range.

After installation, validate both directions using the workload kubeconfig and exact node names.

```bash
bash scripts/check-nvke-lab-workers.sh /path/to/workload.kubeconfig \
  https://172.30.91.10:6443 control-plane-node worker-node
```

## Read failures in Kubernetes

Host and machine status are written by the provider. See [Read failures in Kubernetes](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/main/docs/development.md#read-failures-in-kubernetes) in the provider documentation.

## Migrate released legacy hosts

For an existing inventory, follow [released legacy hosts](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/main/docs/compatibility.md#released-legacy-hosts). Active allocations must first be released through their original controllers and helpers. Older client export options are also covered in that guide.

## Verification

Maintainer test commands and prerequisites are in [Run the checks](../README.md#run-the-checks). Use the Pod HTTP check above to validate an installed cluster.
