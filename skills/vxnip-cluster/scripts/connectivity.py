"""Read-only path checks for user-managed mixed networks before preparation."""
import ipaddress
import json
from pathlib import Path
import re
import socket
import subprocess
import sys


def inspect(settings, run=None, socket_factory=None):
    run = run or subprocess.check_output
    socket_factory = socket_factory or socket.socket
    plan, node = settings['plan'], settings['node']
    if plan.get('network_mode') != 'mixed':
        raise ValueError('This check requires a mixed-network plan')
    expected_mtu = int((Path(settings['root'])/'input/ovn-mtu').read_text()) if settings.get('root') else 1180
    if not 576 <= expected_mtu <= 8900:
        raise ValueError('Invalid workload Pod MTU in the manager handoff')
    source = str(ipaddress.IPv4Address(node['address']))
    cp = str(ipaddress.IPv4Network(plan['networks']['docker']).network_address + 20)
    endpoints = [(cp, 6443), (plan['manager']['address'], 30441)]
    paths = []
    for address, port in endpoints:
        try:
            route = json.loads(run(['ip', '-j', '-4', 'route', 'get', address, 'from', source], text=True))
            if len(route) != 1 or route[0].get('type', 'unicast') != 'unicast' or \
                    not re.fullmatch(r'[A-Za-z0-9_.-]{1,15}', route[0].get('dev', '')) or route[0]['dev'] == 'lo':
                raise ValueError('No usable route')
            link = json.loads(run(['ip', '-j', 'link', 'show', 'dev', route[0]['dev']], text=True))[0]
            mtu = min(int(link['mtu']), int(route[0].get('mtu', link['mtu']))) - 100
            if mtu < expected_mtu:
                raise ValueError('MTU cannot carry the selected OVN Pod MTU')
            with socket_factory(socket.AF_INET, socket.SOCK_STREAM) as connection:
                connection.settimeout(5)
                connection.bind((source, 0))
                connection.connect((address, port))
            paths.append({'endpoint': address + ':' + str(port), 'interface': route[0]['dev'], 'podMTUBudget': mtu})
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
            raise RuntimeError('Mixed-network preflight failed for ' + address + ':' + str(port) +
                ' from ' + source + '. Provide routing/firewall access to the workload API and SPIRE, then retry. '
                'No user routes or VPN settings were changed.') from error
    return {'source': source, 'paths': paths, 'tcpReachable': True,
            'udpAndPodTraffic': 'requires final workload verification'}


if __name__ == '__main__':
    print(json.dumps(inspect(json.loads(Path(sys.argv[1]).read_text())), indent=2))
