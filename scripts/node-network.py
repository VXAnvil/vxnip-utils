#!/usr/bin/python3
"""Local, narrowly scoped routing and OVN egress for Agent-managed nodes."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time

PROFILE = Path('/etc/vxnip-agent/network.json')
PROGRAM = Path('/usr/local/libexec/vxnip-node-network')


def validate(value):
    required = {'schema', 'managerIP', 'controlPlaneIP', 'podCIDR'}
    if not required <= set(value) or set(value) - required - {'networkMode', 'podMTU'} or value['schema'] != 1:
        raise ValueError('Unsupported site network profile')
    if value.get('networkMode') not in (None, 'lan', 'tailscale', 'mixed'):
        raise ValueError('Unsupported network mode')
    if 'podMTU' in value and (type(value['podMTU']) is not int or not 576 <= value['podMTU'] <= 8900):
        raise ValueError('Invalid Pod MTU')
    for key in ('managerIP', 'controlPlaneIP'):
        ip = ipaddress.IPv4Address(value[key])
        tailscale = key == 'managerIP' and ip in ipaddress.IPv4Network('100.64.0.0/10')
        if not (ip.is_private or tailscale) or ip.is_loopback or ip.is_unspecified or ip.is_multicast:
            raise ValueError('Site endpoints must use routable private IPv4 addresses')
    pod = ipaddress.IPv4Network(value['podCIDR'])
    if not pod.is_private or pod.prefixlen < 12 or any(ipaddress.IPv4Address(value[k]) in pod for k in ('managerIP', 'controlPlaneIP')):
        raise ValueError('Pod network conflicts with the site endpoints')
    return value


def network_mode(profile):
    # Preserve old site profiles; new mixed sites never infer a network
    # product from an address range (CGNAT can also belong to a company VPN).
    return profile.get('networkMode') or ('tailscale' if ipaddress.IPv4Address(
        profile['managerIP']) in ipaddress.IPv4Network('100.64.0.0/10') else 'lan')


def routed_path(address, call=None, source=None):
    call = call or run
    args = ['ip', '-j', '-4', 'route', 'get', address]
    if source: args += ['from', str(ipaddress.IPv4Address(source))]
    paths = json.loads(call(args))
    if len(paths) != 1 or not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', paths[0].get('dev', '')) or \
            paths[0]['dev'] == 'lo' or paths[0].get('type', 'unicast') != 'unicast':
        raise ValueError('No usable user-provided route to ' + address)
    return paths[0]


def check_mixed_paths(profile, call=None, connect=None, source=None):
    call, connect = call or run, connect or socket.create_connection
    budgets = []
    for address, port in ((profile['managerIP'], 30441), (profile['controlPlaneIP'], 6443)):
        try:
            path = routed_path(address, call, source)
            link = json.loads(call(['ip', '-j', 'link', 'show', 'dev', path['dev']]))[0]
            budget = min(int(link['mtu']), int(path.get('mtu', link['mtu']))) - 100
            if budget < profile.get('podMTU', 1180):
                raise ValueError('Route MTU cannot carry the selected OVN Pod MTU')
            options = {'source_address': (str(ipaddress.IPv4Address(source)), 0)} if source else {}
            with connect((address, port), timeout=5, **options):
                pass
            budgets.append(budget)
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
            raise ValueError('Mixed-network path unavailable: ' + address + ':' + str(port) +
                '. Provide routing/firewall access to the workload API and SPIRE; no routes or VPN settings were changed. ' +
                'Inspect the route and MTU on this node.') from error
    return min(budgets)


def run(args):
    return subprocess.check_output(args, text=True, stderr=subprocess.PIPE, timeout=15).strip()


def route(profile, call=None, check=False, source=None):
    call = call or run
    manager, cp = profile['managerIP'], profile['controlPlaneIP']
    mode = network_mode(profile)
    if mode == 'mixed':
        routed_path(manager, call, source)
        routed_path(cp, call, source)
        return  # Routing belongs to the user, including VPN/subnet-router paths.
    path = json.loads(call(['ip', '-j', '-4', 'route', 'get', manager]))
    if mode == 'tailscale':
        if len(path) != 1 or path[0].get('dev') != 'tailscale0' or path[0].get('gateway'):
            raise ValueError('The Tailscale manager must be reached through tailscale0')
        cp_path = json.loads(call(['ip', '-j', '-4', 'route', 'get', cp]))
        if len(cp_path) != 1 or cp_path[0].get('dev') != 'tailscale0':
            raise ValueError('Approve the manager-advertised ' + cp + '/32 route in Tailscale, then rerun the same installer')
        return  # Tailscale owns this route; never install a competing static route.
    if len(path) != 1 or path[0].get('gateway') or path[0].get('dev') == 'lo':
        raise ValueError('This installer requires a manager on the directly connected LAN')
    device = path[0]['dev']
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', device):
        raise ValueError('Invalid LAN interface')
    desired = cp + '/32'
    existing = json.loads(call(['ip', '-j', '-4', 'route', 'show', 'exact', desired]))
    if existing:
        if len(existing) != 1 or existing[0].get('gateway') != manager or existing[0].get('dev') != device:
            raise ValueError('Existing control-plane route differs; original route was retained')
    elif not check:
        call(['ip', '-4', 'route', 'add', desired, 'via', manager, 'dev', device])


def egress(profile, call=run):
    # Machines without Docker do not need an exception to its forwarding policy.
    try:
        forward = call(['iptables', '-w', '5', '-S', 'FORWARD'])
    except subprocess.CalledProcessError:
        return
    if '-j DOCKER-USER' not in forward:
        return
    chain = call(['iptables', '-w', '5', '-S', 'DOCKER-USER'])
    if any(line.startswith('-A ') and not re.search(r' -j (ACCEPT|RETURN)$', line) for line in chain.splitlines()):
        raise ValueError('Existing Docker forwarding policy needs administrator review')
    addresses = json.loads(call(['ip', '-j', '-4', 'address', 'show', 'dev', 'ovn-k8s-mp0']))
    pod = ipaddress.IPv4Network(profile['podCIDR'])
    subnets = {str(ipaddress.IPv4Interface(a['local'] + '/' + str(a['prefixlen'])).network)
               for interface in addresses for a in interface.get('addr_info', [])
               if a.get('family') == 'inet' and ipaddress.IPv4Address(a['local']) in pod}
    if len(subnets) != 1:
        raise ValueError('Waiting for the allocated OVN Pod subnet')
    subnet = subnets.pop()
    uplink = json.loads(call(['ip', '-j', '-4', 'route', 'get', '1.1.1.1']))[0]['dev']
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', uplink) or uplink in ('lo', 'br-ex', 'ovn-k8s-mp0'):
        raise ValueError('Invalid Pod egress uplink')
    rules = [
        ['-i', 'ovn-k8s-mp0', '-o', uplink, '-s', subnet, '-m', 'conntrack', '--ctstate', 'NEW,ESTABLISHED,RELATED'],
        ['-i', uplink, '-o', 'ovn-k8s-mp0', '-d', subnet, '-m', 'conntrack', '--ctstate', 'ESTABLISHED,RELATED']]
    for rule in rules:
        rule += ['-m', 'comment', '--comment', 'vxnip-agent-pod-egress', '-j', 'ACCEPT']
        try:
            call(['iptables', '-w', '5', '-C', 'DOCKER-USER', *rule])
        except subprocess.CalledProcessError as error:
            if error.returncode != 1:
                raise
            call(['iptables', '-w', '5', '-I', 'DOCKER-USER', '1', *rule])


def prepare(source, manager_ip, node_ip=None):
    profile = validate(json.loads(source.read_text()))
    if profile['managerIP'] != manager_ip:
        raise ValueError('Site profile differs from the authenticated manager address')
    if PROFILE.exists() and json.loads(PROFILE.read_text()) != profile:
        raise ValueError('Existing local site profile differs; original state was retained')
    route(profile, source=node_ip)
    PROFILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    PROFILE.write_text(json.dumps(profile, sort_keys=True)); PROFILE.chmod(0o600)
    shutil.copyfile(__file__, PROGRAM); PROGRAM.chmod(0o755)
    unit = Path('/etc/systemd/system/vxnip-node-network.service')
    unit.write_text('''[Unit]
Description=VXNIP local control-plane route and scoped Pod forwarding
Wants=network-online.target
After=network-online.target
[Service]
ExecStart=/usr/bin/python3 /usr/local/libexec/vxnip-node-network watch
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
''')
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'enable', '--now', unit.name], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['check', 'prepare', 'watch', 'connect'])
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--manager-ip')
    parser.add_argument('--node-ip', help='Bind mixed-network preflight to the selected runtime address')
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('Run as the locally authorized root service')
    os.umask(0o077)
    if args.action in ('check', 'connect'):
        profile = validate(json.loads(args.profile.read_text()))
        if profile['managerIP'] != args.manager_ip:
            raise ValueError('Site profile differs from the authenticated manager address')
        if args.action == 'connect' and network_mode(profile) == 'tailscale':
            status = json.loads(run(['tailscale', 'status', '--json']))
            if status.get('BackendState') != 'Running':
                raise ValueError('Sign in to Tailscale on this node before installing')
            prefs = json.loads(run(['tailscale', 'debug', 'prefs']))
            if not prefs.get('RouteAll'):
                run(['tailscale', 'set', '--accept-routes=true'])
        route(profile, check=True, source=args.node_ip)
        if network_mode(profile) == 'mixed':
            budget = check_mixed_paths(profile, source=args.node_ip)
            print('User-provided API/SPIRE paths reachable; OVN Pod MTU budget: ' + str(budget) +
                  '. TCP preflight does not prove UDP/Pod connectivity.', flush=True)
        return
    if args.action == 'prepare':
        prepare(args.profile, args.manager_ip, args.node_ip)
        return
    profile = validate(json.loads(PROFILE.read_text()))
    last_error = None
    while True:
        try:
            config = Path('/etc/vxnip-agent/config.json')
            source = json.loads(config.read_text()).get('nodeIP') if network_mode(profile)=='mixed' and config.is_file() else None
            route(profile,source=source); egress(profile); last_error = None
        except (ValueError, subprocess.CalledProcessError) as error:
            message = str(error) if isinstance(error, ValueError) else 'Waiting for local networking'
            if message != last_error:
                print(message, flush=True); last_error = message
        time.sleep(5)


if __name__ == '__main__':
    main()
