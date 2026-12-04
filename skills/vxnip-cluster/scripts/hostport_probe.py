"""Small unprivileged servers/client for fresh IPv4 HostPort acceptance."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import sys
import threading
import time


def reserve():
    # Reserve a kernel-selected free TCP+UDP port on this node for the complete
    # probe lifetime. Do not hijack an existing host application or tailnet port.
    for _ in range(50):
        tcp, udp = socket.socket(), socket.socket(type=socket.SOCK_DGRAM)
        try:
            tcp.bind(('0.0.0.0', 0))
            port = tcp.getsockname()[1]
            udp.bind(('0.0.0.0', port))
        except OSError:
            tcp.close(); udp.close()
            continue
        print(json.dumps({'state': 'reserved', 'port': port}), flush=True)
        while True:
            time.sleep(60)
    raise RuntimeError('No free TCP/UDP HostPort pair on the selected node')


def serve(protocol):
    hostname = socket.gethostname()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            content = hostname.encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        def log_message(self, *_args):
            pass
    if protocol == 'udp':
        def reply():
            with socket.socket(type=socket.SOCK_DGRAM) as server:
                server.bind(('0.0.0.0', 8080))
                while True:
                    _message, address = server.recvfrom(2048)
                    server.sendto(hostname.encode(), address)
        threading.Thread(target=reply, daemon=True).start()
    ThreadingHTTPServer(('0.0.0.0', 8008 if protocol == 'udp' else 8080), Handler).serve_forever()


def check(host_ip, port, expected):
    observed = []
    for address in ('127.0.0.1', host_ip):
        connection = http.client.HTTPConnection(address, port, timeout=3, source_address=(host_ip, 0))
        try:
            connection.request('GET', '/hostname')
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError('HostPort HTTP status differs')
            observed.append(response.read(1024).decode().strip())
        finally:
            connection.close()
    with socket.socket(type=socket.SOCK_DGRAM) as client:
        client.settimeout(3)
        client.bind((host_ip, 0))
        client.sendto(b'hostname', (host_ip, port))
        observed.append(client.recvfrom(1024)[0].decode().strip())
    return {'passed': observed == expected, 'observed': observed,
            'checks': dict(zip(('tcp_loopback', 'tcp_node_ip', 'udp_node_ip'),
                               (a == b for a, b in zip(observed, expected))))}


if __name__ == '__main__':
    action = sys.argv[1]
    if action == 'reserve':
        reserve()
    elif action == 'serve':
        serve(sys.argv[2])
    elif action == 'check':
        try:
            result = check(sys.argv[2], int(sys.argv[3]), json.loads(sys.argv[4]))
        except (OSError, ValueError, http.client.HTTPException) as error:
            result = {'passed': False, 'error': type(error).__name__}
        print(json.dumps(result))
    else:
        raise ValueError('Unknown HostPort probe action')
