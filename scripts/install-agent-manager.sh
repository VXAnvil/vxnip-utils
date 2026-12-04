#!/bin/bash
set -euo pipefail
umask 077
[[ $# == 3 && $EUID == 0 ]] || { echo "Usage: sudo bash $0 existing-management-state-dir native-controller-binary listen-ip" >&2; exit 2; }
state=$(realpath "$1")
binary=$(realpath "$2")
address=$3
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
mapfile -t site <"$state/site"
[[ ${#site[@]} == 3 && ${site[0]} =~ ^[a-z][a-z0-9-]{0,31}$ ]] || exit 2
[[ $address =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
test -x "$binary"
test -f "$state/management.kubeconfig"
bundle=$(cat "$state/bundle")
export PATH="$bundle/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export KUBECONFIG="$state/management.kubeconfig"
control=$state/agent-control
install -d -m 0700 "$control"
package_args=()
if [[ -n ${VXNIP_AGENT_NETWORK_PROFILE:-} ]]; then package_args+=(--network-profile "$VXNIP_AGENT_NETWORK_PROFILE"); fi
python3 "$repo/scripts/package-node-installer.py" "$control/node-installer.tar.gz" "${package_args[@]}"
# Validate schema changes before stopping the old controller.
kubectl apply --dry-run=server -f "$repo/config/crd" >/dev/null
kubectl apply --dry-run=server -f "$repo/config/crd/nvke" >/dev/null
kubectl apply -f "$repo/config/crd" >/dev/null
kubectl apply -f "$repo/config/crd/nvke" >/dev/null
if [[ ! -e $control/server.key && ! -e $control/ca.crt ]]; then
    openssl req -x509 -newkey rsa:3072 -nodes -days 90 -subj "/CN=${site[0]}-agent" \
        -addext "subjectAltName=IP:$address" -keyout "$control/server.key" -out "$control/ca.crt" 2>/dev/null
fi
test -s "$control/server.key"
test -s "$control/ca.crt"
install -m 0755 "$binary" "$control/vxnip-controller.next"
mv "$control/vxnip-controller.next" "$control/vxnip-controller"
unit=vxnip-nvke-${site[0]}-provider.service
test -f "/etc/systemd/system/$unit"
install -d -m 0755 "/etc/systemd/system/$unit.d"
cat >"/etc/systemd/system/$unit.d/50-agent-control.conf" <<UNIT
[Service]
ExecStart=
ExecStart=$control/vxnip-controller
Environment=VXNIP_ENABLE_LEGACY_SSH=0
Environment=VXNIP_AGENT_NAMESPACE=default
Environment=VXNIP_AGENT_LISTEN_ADDR=$address:19443
Environment=VXNIP_AGENT_TLS_CERT=$control/ca.crt
Environment=VXNIP_AGENT_TLS_KEY=$control/server.key
Environment=VXNIP_AGENT_INSTALLER_BUNDLE=$control/node-installer.tar.gz
UNIT
# These legacy daemons initiate SSH and must not race with Agent enrollment.
for legacy in "vxnip-nvke-${site[0]}-enrollment.service" "vxnip-nvke-${site[0]}-identity-recovery.timer"; do
    if systemctl cat "$legacy" >/dev/null 2>&1; then systemctl disable --now "$legacy"; fi
done
systemctl daemon-reload
systemctl restart "$unit"
echo "Agent control installed at https://$address:19443. Enroll existing allocated hosts with their unchanged node IPs."
