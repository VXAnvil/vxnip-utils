# shellcheck shell=bash
# Sourced by prepare-nvke-vm-worker.sh and prepare-nvke-baremetal-worker.sh.

install_checked() {
    local permissions=$1 source=$2 destination=$3
    if [[ -e $destination || -L $destination ]]; then
        [[ ! -L $destination ]] && cmp -s "$source" "$destination" || {
            printf 'Error: Refusing to replace an existing file: %s\n' "$destination" >&2
            exit 1
        }
    else
        install -D -o root -g root -m "$permissions" "$source" "$destination"
    fi
}

write_worker_sudoers() {
    printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/vxnip-kubeadm ""\n' "$1" >"$2"
    visudo -cf "$2"
}
