#!/bin/bash
set -euo pipefail

if [[ $# != 3 || $EUID != 0 ]]; then
    echo "Usage: sudo bash $0 artifact-dir ssh-user provider-public-key" >&2
    exit 2
fi

artifacts=$(realpath "$1")
script_dir=$(dirname "$(realpath "$0")")
# shellcheck source=SCRIPTDIR/prepare-nvke-worker-common.sh
source "$script_dir/prepare-nvke-worker-common.sh"
ssh_user=$2
agent_mode=${VXNIP_PREPARE_AGENT:-0}
if [[ $agent_mode != 1 ]]; then
    public_key=$(realpath "$3")
    worker_home=$(getent passwd "$ssh_user" | cut -d: -f6)
    [[ $ssh_user =~ ^[a-z_][a-z0-9_-]*$ && $worker_home == /home/* ]]
fi
if ! systemd-detect-virt --vm --quiet || systemd-detect-virt --container --quiet; then
    echo "Use this script inside a dedicated VM." >&2
    exit 1
fi
[[ ! -e /var/lib/vxnip-kubeadm/current.json && ! -e /etc/kubernetes/kubelet.conf ]] ||
    { echo "The node is already claimed or joined." >&2; exit 1; }
if [[ -n $(swapon --noheadings --show) ]]; then
    echo "Disable swap on the dedicated VM before preparing it." >&2
    exit 1
fi
cloud_init_status=0
cloud-init status --wait || cloud_init_status=$?
if (( cloud_init_status == 2 )); then
    # Lima can generate deprecated cloud-config keys on an otherwise healthy VM.
    status_json=$(cloud-init status --format json || [[ $? == 2 ]])
    python3 -c '
import json, sys

status = json.load(sys.stdin)
warnings = status.get("recoverable_errors", {})
if (status.get("status") != "done" or status.get("errors") != []
        or set(warnings) != {"DEPRECATED"}):
    sys.exit("cloud-init reported errors beyond deprecation warnings")
' <<<"$status_json"
elif (( cloud_init_status != 0 )); then
    exit "$cloud_init_status"
fi
if [[ $agent_mode != 1 ]]; then
    key=$(cat "$public_key")
    [[ $key != *$'\n'* && $key =~ ^(ssh-|ecdsa-|sk-) ]]
    ssh-keygen -l -f "$public_key" >/dev/null
fi

arch=$(dpkg --print-architecture)
cd "$artifacts"
packages=(nvke-kubeadm-distro-1.36.3_1_"$arch".deb
    nvke-cni-ovn-charts-2.4.2_2.4.2_"$arch".deb nvke-cni-ovn-images-2.4.2_2.4.2_"$arch".deb)
for file in "${packages[@]}" nvke-agent spire-agent nvke-agent.service spire-agent.service vxnip-portmap; do
    awk -v file="$file" '$2 == file { print; found=1 } END { if (!found) exit 1 }' SHA256SUMS |
        sha256sum -c -
done

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
host_packages=(openvswitch-switch python3 nftables)
if [[ $agent_mode != 1 ]]; then host_packages+=(openssh-server); fi
apt-get install -y "${host_packages[@]}" "${packages[@]/#/./}"
install_checked 0755 "$artifacts/vxnip-portmap" /opt/cni/bin/vxnip-portmap
install -D -m 0755 "$script_dir/ovn-portmap.py" /usr/local/libexec/vxnip-ovn-portmap
install -D -m 0644 "$script_dir/../config/vxnip-ovn-portmap.service" /etc/systemd/system/vxnip-ovn-portmap.service

getent group spire >/dev/null || groupadd --system spire
id spire >/dev/null 2>&1 || useradd --system --gid spire --home-dir /var/lib/spire-agent spire
install -d -o spire -g spire -m 0750 /var/lib/spire-agent
install -m 0755 nvke-agent spire-agent /usr/local/bin/
install -m 0644 nvke-agent.service spire-agent.service /etc/systemd/system/
ln -sfn nvke-agent.service /etc/systemd/system/nke-agent.service
install -o root -g root -m 0755 "$script_dir/vxnip-kubeadm" /usr/local/sbin/vxnip-kubeadm

if [[ $agent_mode != 1 ]]; then
python3 "$script_dir/authorize-provider-key.py" --any-key-type "$ssh_user" "$public_key"
sudoers=$(mktemp)
trap 'rm -f "$sudoers"' EXIT
write_worker_sudoers "$ssh_user" "$sudoers"
install -m 0440 "$sudoers" /etc/sudoers.d/vxnip-kubeadm
systemctl enable --now ssh.service
fi
systemctl daemon-reload
systemctl enable --now vxnip-ovn-portmap.service
systemctl enable --now containerd.service openvswitch-switch.service
kubeadm version -o short
[[ -x /opt/cni/bin/loopback ]] || { echo "Missing CNI loopback binary." >&2; exit 1; }
crictl --runtime-endpoint unix:///run/containerd/containerd.sock --timeout 5s info |
    python3 -c '
import json, sys
conditions = json.load(sys.stdin)["status"]["conditions"]
if not any(c["type"] == "RuntimeReady" and c["status"] is True for c in conditions):
    sys.exit("CRI RuntimeReady is false")
print("CRI RuntimeReady: /run/containerd/containerd.sock")
'
