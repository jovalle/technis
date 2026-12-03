"""Verify private DNS, TLS, and the live Envoy echo route from the LAN."""

import argparse
import json
import shlex
import subprocess
import sys
import time

from dns import NETWORK, vault
from edge import CA, KUBE_CONTEXT


REMOTE = r'''
from http.client import HTTPResponse
from ipaddress import ip_address, ip_network
import json
import socket
import ssl
import subprocess
import sys

data = json.load(sys.stdin)
host, vip, local, cidr = (data[key] for key in
    ('ECHO_HOST', 'BGP_VIP', 'EXTERNAL_DNS_HOST', 'LAN_CIDR'))
lan = ip_network(cidr)
answer = subprocess.check_output(
    ['dig', '@' + local, host, 'A', '+short', '+time=2', '+tries=1'], text=True)
if answer.split() != [vip]:
    raise ValueError('Private DNS has not published the expected record')

def connect(source, port):
    return socket.create_connection((vip, port), timeout=5, source_address=(source, 0))

def request(sock):
    sock.sendall(('GET / HTTP/1.1\r\nHost: ' + host + '\r\nConnection: close\r\n\r\n').encode())
    response = HTTPResponse(sock)
    response.begin()
    return response

with connect(local, 80) as wire:
    redirect = request(wire)
    if redirect.status not in (301, 308) or redirect.headers.get('Location', '').rstrip('/') != 'https://' + host:
        raise ValueError('Unexpected HTTP redirect')

context = ssl.create_default_context(cadata=data['ca'])
with context.wrap_socket(connect(local, 443), server_hostname=host) as wire:
    response = request(wire)
    if response.status != 200 or response.read().decode().strip() != 'response-v1':
        raise ValueError('Unexpected echo response')

routes = json.loads(subprocess.check_output(['ip', '-j', '-4', 'route', 'get', '192.0.2.1']))
source = routes[0].get('prefsrc')
if not source or ip_address(source) in lan:
    raise ValueError('No suitable non-LAN source for a denial test')
try:
    with connect(source, 443):
        pass
except OSError:
    print('LAN DNS, HTTP redirect, trusted TLS and echo response verified; non-LAN connection blocked')
else:
    raise ValueError('The new VIP accepted a connection from outside the LAN')
'''


def get(context, namespace, resource):
    process = subprocess.run(['kubectl', '--context', context, '-n', namespace, 'get',
                              resource, '-o', 'json', '--request-timeout=5s'],
                             capture_output=True, text=True, timeout=12)
    return json.loads(process.stdout) if process.returncode == 0 else {}


def ready(resource, condition):
    return any(item.get('type') == condition and item.get('status') == 'True'
               and item.get('observedGeneration', resource['metadata']['generation']) ==
               resource['metadata']['generation']
               for item in resource.get('status', {}).get('conditions', []))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context', default=KUBE_CONTEXT)
    parser.add_argument('--timeout', type=int, default=360)
    args = parser.parse_args()
    settings = json.loads(vault('get', NETWORK))
    settings['ca'] = json.loads(vault('get', CA))['tls.crt']
    until = time.monotonic() + args.timeout
    while time.monotonic() < until:
        gateway = get(args.context, 'echo', 'gateway/echo-envoy')
        certificate = get(args.context, 'echo', 'certificate/echo-envoy')
        dns = get(args.context, 'flux-system', 'kustomization/external-dns')
        addrs = {item.get('value') for item in gateway.get('status', {}).get('addresses', [])}
        if (ready(gateway, 'Programmed') and settings['BGP_VIP'] in addrs
                and ready(certificate, 'Ready') and ready(dns, 'Ready')):
            result = subprocess.run(
                ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', 'stargate',
                 'python3 -c ' + shlex.quote(REMOTE)], input=json.dumps(settings),
                capture_output=True, text=True, timeout=23,
            )
            if result.returncode == 0:
                print(result.stdout.strip())
                return
            if 'The new VIP accepted a connection from outside the LAN' in result.stderr:
                raise RuntimeError('The new VIP accepted a connection from outside the LAN')
        time.sleep(5)
    raise TimeoutError('The dedicated LAN echo did not pass its end-to-end checks')


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'LAN gateway verification failed ({type(error).__name__})', file=sys.stderr)
        sys.exit(1)
