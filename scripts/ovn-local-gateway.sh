#!/bin/bash
# Embedded in the owned bare-metal OVN container's start/stop commands.
set -euo pipefail

vxnip_ipv4() {
    local value=$1 part
    local -a parts
    [[ $value =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || return 1
    IFS=. read -r -a parts <<<"$value"
    for part in "${parts[@]}"; do
        [[ ${#part} -le 3 && ( $part == 0 || $part != 0* ) ]] && (( 10#$part <= 255 )) || return 1
    done
    [[ $value != 0.* && $value != 127.* && $value != 169.254.* ]]
}

vxnip_api_rule() {
    local operation=$1 cp=$2 vip=$3
    iptables -w 5 -t nat "$operation" OUTPUT \
        -d "$vip/32" -p tcp -m tcp --dport 443 \
        -m comment --comment vxnip-local-service-api -j DNAT --to-destination "$cp:6443"
}

vxnip_source_rule() {
    local operation=$1 cp=$2 node=$3
    iptables -w 5 -t nat "$operation" POSTROUTING \
        -s 169.254.0.2/32 -d "$cp/32" -p tcp -m tcp --dport 6443 \
        -m comment --comment vxnip-local-service-api-source -j SNAT --to-source "$node"
}

vxnip_rule_remove() {
    local function=$1 cp=$2 address=$3 status
    while true; do
        if "$function" -C "$cp" "$address"; then "$function" -D "$cp" "$address"; else
            status=$?; [[ $status == 1 ]] && return 0; return "$status"
        fi
    done
}

vxnip_rule_install() {
    local function=$1 cp=$2 address=$3 status
    if "$function" -C "$cp" "$address"; then return 0; else
        status=$?; [[ $status == 1 ]] || return "$status"
    fi
    "$function" -I "$cp" "$address"
}

vxnip_gateway_network() {
    local mode=$1 cp=${VXNIP_CONTROL_PLANE_IP:?} vip=${VXNIP_API_SERVICE_IP:?} node=${K8S_NODE_IP:?}
    local line old_cp address rules
    local api_pattern='^-A OUTPUT -d ([0-9.]+)/32 -p tcp -m tcp --dport 443 -m comment --comment "?vxnip-local-service-api"? -j DNAT --to-destination ([0-9.]+):6443$'
    local source_pattern='^-A POSTROUTING -s 169[.]254[.]0[.]2/32 -d ([0-9.]+)/32 -p tcp -m tcp --dport 6443 -m comment --comment "?vxnip-local-service-api-source"? -j SNAT --to-source ([0-9.]+)$'
    local -a old_api=() old_source=()
    [[ $mode == install || $mode == remove ]] && vxnip_ipv4 "$cp" && vxnip_ipv4 "$vip" && vxnip_ipv4 "$node" || {
        echo 'Invalid VXNIP local gateway endpoint; firewall was not changed.' >&2; return 1;
    }
    # Validate our entire scope before mutation. No global flush or policy change.
    rules=$(iptables -w 5 -t nat -S) || return "$?"
    while IFS= read -r line; do
        [[ $line == *vxnip-local-service-api* ]] || continue
        if [[ $line =~ $api_pattern ]]; then
            address=${BASH_REMATCH[1]}; old_cp=${BASH_REMATCH[2]}
            old_api+=("$old_cp $address")
        elif [[ $line =~ $source_pattern ]]; then
            old_cp=${BASH_REMATCH[1]}; address=${BASH_REMATCH[2]}
            old_source+=("$old_cp $address")
        else
            echo 'Custom VXNIP gateway rule retained; inspect the owned rule.' >&2; return 1
        fi
        vxnip_ipv4 "$old_cp" && vxnip_ipv4 "$address" || return 1
    done <<<"$rules"
    if [[ $mode == install ]]; then
        vxnip_rule_install vxnip_source_rule "$cp" "$node"
        vxnip_rule_install vxnip_api_rule "$cp" "$vip"
        for line in "${old_api[@]}"; do
            read -r old_cp address <<<"$line"
            [[ $old_cp != "$cp" || $address != "$vip" ]] || continue
            vxnip_rule_remove vxnip_api_rule "$old_cp" "$address"
        done
        for line in "${old_source[@]}"; do
            read -r old_cp address <<<"$line"
            [[ $old_cp != "$cp" || $address != "$node" ]] || continue
            vxnip_rule_remove vxnip_source_rule "$old_cp" "$address"
        done
    else
        vxnip_rule_remove vxnip_api_rule "$cp" "$vip"
        vxnip_rule_remove vxnip_source_rule "$cp" "$node"
    fi
}

vxnip_gateway_network "${1:-install}"
