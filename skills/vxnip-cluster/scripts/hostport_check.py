"""Fresh HostPort acceptance on every newly provisioned workload node."""
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import time

IMAGE = 'docker.io/library/python:3.12-slim-bookworm'
CHECKS = ('tcp_loopback', 'tcp_node_ip', 'udp_node_ip')


def run(args, data=None):
    return subprocess.run(args, input=data, text=True, capture_output=True,
                          timeout=120, check=True).stdout


def pod(name, node, arguments):
    return {'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {'name': name}, 'spec': {
        'nodeName': node, 'restartPolicy': 'Never', 'automountServiceAccountToken': False,
        'terminationGracePeriodSeconds': 1,
        'tolerations': [{'operator': 'Exists', 'effect': 'NoSchedule'}],
        'containers': [{'name': 'probe', 'image': IMAGE,
            'command': ['python', '-B', '/validation/probe.py', *arguments],
            'resources': {'requests': {'cpu': '5m', 'memory': '16Mi'},
                          'limits': {'cpu': '100m', 'memory': '128Mi'}},
            'securityContext': {'runAsNonRoot': True, 'runAsUser': 65534,
                                'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}},
            'volumeMounts': [{'name': 'code', 'mountPath': '/validation', 'readOnly': True}]}],
        'volumes': [{'name': 'code', 'configMap': {'name': 'hostport-check'}}]}}


def verify(settings, bindings):
    root, plan = Path(settings['root']), settings['plan']
    if plan['mode'] != 'create':
        raise ValueError('HostPort probes are restricted to fresh create-mode acceptance')
    if not bindings:
        raise ValueError('HostPort acceptance requires verified workload nodes')
    k = ['kubectl', '--kubeconfig', str(root / 'tenant/workload.kubeconfig'), '--request-timeout=15s']
    nodes = {n['metadata']['name']: n for n in json.loads(run(k + ['get', 'nodes', '-o', 'json']))['items']}
    if {b['node'] for b in bindings} != set(nodes):
        raise ValueError('HostPort acceptance must cover every workload node')
    def identity(binding, node):
        if node['metadata']['uid'] != binding['node_uid'] or node['spec']['providerID'] != binding['provider_id']:
            raise ValueError('HostPort probe Node identity differs')
    for binding in bindings:
        identity(binding, nodes[binding['node']])
    created = json.loads(run(k + ['create', '-f', '-', '-o', 'json'], json.dumps({
        'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {
            'generateName': 'vxnip-hostport-check-',
            'labels': {'pod-security.kubernetes.io/enforce': 'privileged'}}})))
    ns, uid = created['metadata']['name'], created['metadata']['uid']
    directory = root / 'verification-logs'
    directory.mkdir(mode=0o700, exist_ok=True)
    log = directory / ('hostport-' + str(time.time_ns()) + '.json')
    record = {'namespace': ns, 'namespace_uid': uid, 'checked_at': int(time.time()), 'results': []}
    def save():
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(record, stream, indent=2)
    save()
    try:
        run(k + ['-n', ns, 'create', 'configmap', 'hostport-check',
                 '--from-file=probe.py=' + str(root / 'runtime/hostport_probe.py')])
        for i, binding in enumerate(bindings):
            node_name = binding['node']
            host_ip = next(a['address'] for a in nodes[node_name]['status']['addresses']
                           if a['type'] == 'InternalIP' and ipaddress.ip_address(a['address']).version == 4)
            client = 'client-' + str(i)
            client_pod = pod(client, node_name, ['reserve'])
            client_pod['spec'].update(hostNetwork=True, dnsPolicy='Default')
            run(k + ['-n', ns, 'create', '-f', '-'], json.dumps(client_pod))
            run(k + ['-n', ns, 'wait', '--for=condition=Ready', 'pod/' + client, '--timeout=90s'])
            for attempt in range(15):
                try:
                    reservation = json.loads(run(k + ['-n', ns, 'logs', client]))
                    assert reservation['state'] == 'reserved' and 1024 < reservation['port'] < 65536
                    port = reservation['port']
                    break
                except (ValueError, KeyError, AssertionError):
                    if attempt == 14:
                        raise ValueError('HostPort reservation failed; inspect private log ' + str(log)) from None
                    time.sleep(2)
            names = []
            for j, (host, protocol) in enumerate((('127.0.0.1', 'TCP'), (host_ip, 'TCP'), (host_ip, 'UDP'))):
                name = f'server-{i}-{j}'
                names.append(name)
                server = pod(name, node_name, ['serve', protocol.lower()])
                container = server['spec']['containers'][0]
                container['ports'] = [{'hostPort': port, 'hostIP': host, 'protocol': protocol, 'containerPort': 8080}]
                container['readinessProbe'] = {'httpGet': {'path': '/hostname', 'port': 8008 if protocol == 'UDP' else 8080},
                                               'periodSeconds': 1}
                run(k + ['-n', ns, 'create', '-f', '-'], json.dumps(server))
            run(k + ['-n', ns, 'wait', '--for=condition=Ready', *('pod/' + n for n in names), '--timeout=90s'])
            deadline = time.monotonic() + 60
            while True:
                output = json.loads(run(k + ['-n', ns, 'exec', client, '--', 'python', '-B', '/validation/probe.py',
                                              'check', host_ip, str(port), json.dumps(names)]))
                if output.get('passed') is True and all(output.get('checks', {}).get(c) is True for c in CHECKS):
                    break
                if time.monotonic() >= deadline:
                    record['failed_probe'] = output; save()
                    raise ValueError('HostPort TCP/UDP/HostIP checks failed; inspect private log ' + str(log))
                time.sleep(2)
            observed = [json.loads(run(k + ['-n', ns, 'get', 'pod', n, '-o', 'json'])) for n in names + [client]]
            if any(p['spec']['nodeName'] != node_name for p in observed):
                raise ValueError('HostPort probe placement differs')
            identity(binding, json.loads(run(k + ['get', 'node', node_name, '-o', 'json'])))
            record['results'].append({'node': node_name, 'node_uid': binding['node_uid'],
                'port': port, 'probe': output, 'pods': [{'name': p['metadata']['name'], 'uid': p['metadata']['uid'],
                    'image_id': p['status'].get('containerStatuses', [{}])[0].get('imageID')} for p in observed]})
            save()
        record['passed'] = True
    finally:
        current = json.loads(run(k + ['get', 'namespace', ns, '-o', 'json']))
        if current['metadata']['uid'] != uid:
            raise ValueError('HostPort namespace identity changed; refusing cleanup')
        run(k + ['delete', 'namespace', ns, '--wait=true', '--timeout=60s'])
        record['namespace_removed'] = True
        save()
    return record
