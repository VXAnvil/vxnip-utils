"""Shared Bash-only dependency bootstrap for generated installer entry points."""


def header(node=False):
    allocation_guard = '''
    if ! command -v python3 >/dev/null; then
        for file in /etc/kubernetes/kubelet.conf /etc/kubernetes/bootstrap-kubelet.conf /var/lib/vxnip-kubeadm/current.json /var/lib/homelab-kubeadm/current.json /var/lib/etcd/member; do
            [[ ! -e $file ]] || { echo 'Existing cluster configuration found; original state is preserved.' >&2; exit 1; }
        done
    fi
''' if node else ''
    return '''#!/bin/bash
# Generated installer. Bootstrap requires only standard Ubuntu Bash/apt/systemd.
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run the installer with sudo bash.' >&2; exit 1; }
export LC_ALL=C
command -v apt-get >/dev/null && command -v systemctl >/dev/null || {
    echo 'Ubuntu with apt and systemd is required.' >&2; exit 1;
}
missing=()
for package in python3 ca-certificates curl iproute2 procps util-linux; do
    [[ $(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true) == installed ]] || missing+=("$package")
done
if (( ${#missing[@]} )); then
''' + allocation_guard + '''
    bootstrap_log=$(mktemp /tmp/vxnip-bootstrap.XXXXXXXX.log)
    chmod 600 "$bootstrap_log"
    bootstrap_run() {
        local label=$1 elapsed=0 pid status
        shift
        printf '⏳ %s; private log: %s\\n' "$label" "$bootstrap_log"
        "$@" >>"$bootstrap_log" 2>&1 &
        pid=$!
        while kill -0 "$pid" 2>/dev/null; do
            sleep 1
            elapsed=$((elapsed + 1))
            if (( elapsed % 10 == 0 )); then printf '⏳ %s · %ss elapsed\\n' "$label" "$elapsed"; fi
        done
        if wait "$pid"; then status=0; else status=$?; fi
        if (( status != 0 )); then
            printf '❌ %s failed; private log: %s\\n' "$label" "$bootstrap_log" >&2
            return "$status"
        fi
        printf '✅ %s\\n' "$label"
    }
    bootstrap_run 'Refreshing Ubuntu package metadata' apt-get update -qq
    bootstrap_run 'Installing base dependencies' env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y --no-remove --no-install-recommends "${missing[@]}"
fi
'''
