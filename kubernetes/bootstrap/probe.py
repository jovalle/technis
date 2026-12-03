"""Verify the UniFi BGP route, private DNS, TLS, and the live Envoy echo."""

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from urllib.parse import urlsplit

from dns import NETWORK, vault
from edge import CA, KUBE_CONTEXT


SSH = ['ssh', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=5']
LAN = r'''
set -eu
IFS= read -r vip
IFS= read -r host
IFS= read -r source
route=$(ip -o -4 route show exact "$vip/32")
case "$route" in
  *"proto bgp"*) ;;
  *) exit 10 ;;
esac
redirect=$(curl --noproxy '*' --interface "$source" --resolve "$host:80:$vip" --max-time 5 \
  -sS -o /dev/null -w '%{http_code} %{redirect_url}' "http://$host/")
[ "$redirect" = "301 https://$host/" ] || [ "$redirect" = "308 https://$host/" ]
response=$(curl --noproxy '*' --interface "$source" --resolve "$host:443:$vip" --max-time 5 \
  --cacert /dev/stdin -fsS "https://$host/")
[ "$response" = response-v1 ]
'''
DNS = r'''
from ipaddress import ip_address, ip_network
import json, socket, subprocess, sys
doc=json.load(sys.stdin)
vip, host, dns = (doc[k] for k in ('BGP_VIP','ECHO_HOST','EXTERNAL_DNS_HOST'))
answer=subprocess.check_output(['dig','@'+dns,host,'A','+short','+time=2','+tries=1'],text=True)
if answer.split()!=[vip]:
    raise SystemExit(11)
routes=json.loads(subprocess.check_output(['ip','-j','-4','route','get','192.0.2.1']))
source=routes[0].get('prefsrc')
if not source or ip_address(source) in ip_network(doc['LAN_CIDR']):
    raise SystemExit(12)
try:
    with socket.create_connection((vip,443),timeout=4,source_address=(source,0)):
        raise SystemExit(13)
except OSError:
    pass
'''


def attempt(command, *, timeout, **kwargs):
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        return None


def get(context, namespace, resource):
    process = attempt(['kubectl', '--context', context, '-n', namespace, 'get',
                       resource, '-o', 'json', '--request-timeout=5s'], timeout=12)
    return json.loads(process.stdout) if process and process.returncode == 0 else {}


def ready(resource, condition):
    return any(item.get('type') == condition and item.get('status') == 'True'
               and item.get('observedGeneration', resource['metadata']['generation']) ==
               resource['metadata']['generation']
               for item in resource.get('status', {}).get('conditions', []))


def peer_count(context):
    report = get(context, 'kube-system', 'ciliumbgpnodeconfigs')
    return sum(any(peer.get('peeringState') == 'established'
                   for instance in node.get('status', {}).get('bgpInstances', [])
                   for peer in instance.get('peers', [])) for node in report.get('items', []))


def router():
    folder = 'network/unifi'
    host = urlsplit(vault('get', folder + '/access_url')).hostname
    if not host:
        raise ValueError('Invalid UniFi address')
    if 'ssh_password' in vault('list', folder).splitlines():
        command = ['sshpass', '-e', *SSH, '-o', 'PreferredAuthentications=password,keyboard-interactive',
                   '-o', 'NumberOfPasswordPrompts=1']
        environment = os.environ | {'SSHPASS': vault('get', folder + '/ssh_password')}
    else:
        command, environment = [*SSH, '-o', 'BatchMode=yes'], None
    return [*command, 'root@' + host, 'sh -c ' + shlex.quote(LAN)], environment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context', default=KUBE_CONTEXT)
    parser.add_argument('--timeout', type=int, default=360)
    args = parser.parse_args()
    settings = json.loads(vault('get', NETWORK))
    cert = json.loads(vault('get', CA))['tls.crt']
    uplink, environment = router()
    payload = '\n'.join((settings['BGP_VIP'], settings['ECHO_HOST'], settings['BGP_ROUTER'], cert))
    until = time.monotonic() + args.timeout
    while time.monotonic() < until:
        gateway = get(args.context, 'echo', 'gateway/echo-envoy')
        certificate = get(args.context, 'echo', 'certificate/echo-envoy')
        dns = get(args.context, 'flux-system', 'kustomization/external-dns')
        addresses = {item.get('value') for item in gateway.get('status', {}).get('addresses', [])}
        if (ready(gateway, 'Programmed') and settings['BGP_VIP'] in addresses
                and ready(certificate, 'Ready') and ready(dns, 'Ready')
                and peer_count(args.context) == len(settings['BGP_NODES'])):
            lan_test = attempt(uplink, input=payload, env=environment, timeout=20)
            if lan_test and lan_test.returncode == 0:
                dns_test = attempt(
                    [*SSH, '-o', 'BatchMode=yes', 'stargate', 'python3 -c ' + shlex.quote(DNS)],
                    input=json.dumps(settings), timeout=15)
                if dns_test and dns_test.returncode == 0:
                    print('BGP route, private DNS, HTTP redirect, trusted TLS and echo verified; non-LAN connection blocked')
                    return
                if dns_test and dns_test.returncode == 13:
                    raise RuntimeError('The new VIP accepted a connection from outside the LAN')
        time.sleep(5)
    raise TimeoutError('The dedicated LAN echo did not pass its end-to-end checks')


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'LAN gateway verification failed ({type(error).__name__})', file=sys.stderr)
        sys.exit(1)
