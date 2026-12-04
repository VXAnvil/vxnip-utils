#!/bin/bash
set -euo pipefail
[[ $EUID == 0 && ( $# == 3 || $# == 4 ) ]] || {
    echo "Usage: sudo bash $0 baremetal --check|--apply verified-artifacts [/absolute/storage-dir]" >&2
    echo "       sudo bash $0 vm --apply verified-artifacts" >&2
    exit 2
}
scripts=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
export VXNIP_PREPARE_AGENT=1
case $1 in
    baremetal) exec bash "$scripts/prepare-nvke-baremetal-worker.sh" "$2" "$3" - "${@:4}" ;;
    vm)
        [[ $# == 3 && $2 == --apply ]] || exit 2
        exec bash "$scripts/prepare-nvke-vm-worker.sh" "$3" - - ;;
    *) exit 2 ;;
esac
