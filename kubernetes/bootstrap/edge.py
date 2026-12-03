"""Plan and reconcile the LAN BGP gateway, DNS scope, and Kubernetes inputs."""

import argparse
import json
import re
import subprocess
import sys

from dns import KEY_NAME, NETWORK, TSIG, desired_zone, vault
from run import BOOTSTRAP, run


CA = 'kubernetes/gateway/ca'
KUBE_CONTEXT = 'technis'
SUBSTITUTIONS = (
    'BGP_VIP', 'LAN_CIDR', 'BGP_ROUTER', 'BGP_LOCAL_ASN', 'BGP_PEER_ASN',
    'ECHO_HOST', 'ECHO_HOST_PATTERN', 'EXTERNAL_DNS_HOST', 'EXTERNAL_DNS_ZONE',
)

def ca():
    folder, key = CA.rsplit('/', 1)
    if key not in vault('list', folder).splitlines():
        secret = run('openssl', 'genpkey', '-algorithm', 'EC',
                     '-pkeyopt', 'ec_paramgen_curve:P-256', capture=True)
        cert = run('openssl', 'req', '-x509', '-new', '-key', '/dev/stdin', '-days', '3650',
                   '-subj', '/CN=Technis Lab Gateway CA',
                   '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:0',
                   '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
                   input=secret, capture=True)
        vault('set', CA, value=json.dumps({'tls.crt': cert, 'tls.key': secret}))
    credentials = json.loads(vault('get', CA))
    public = run('openssl', 'x509', '-noout', '-pubkey', input=credentials['tls.crt'], capture=True)
    keypair = run('openssl', 'pkey', '-pubout', input=credentials['tls.key'], capture=True)
    if public != keypair:
        raise ValueError('LAN certificate authority key and certificate differ')
    return credentials


def render_secret(namespace, name, values, *, type_='Opaque'):
    return {'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'namespace': namespace, 'name': name},
            'type': type_, 'stringData': values}


def inputs(context, network):
    kube = ('kubectl', '--context', context)
    run(*kube, 'get', '--raw=/readyz', capture=True)
    for namespace, labels in (
        ('external-dns', {}),
        ('echo', {'pod-security.kubernetes.io/enforce': 'restricted'}),
    ):
        run(*kube, 'apply', '--server-side', '-f', '-', input=json.dumps({
            'apiVersion': 'v1', 'kind': 'Namespace',
            'metadata': {'name': namespace, 'labels': labels},
        }))
    records = (
        render_secret('flux-system', 'lan-gateway', {key: str(network[key]) for key in SUBSTITUTIONS}),
        render_secret('external-dns', 'technitium-tsig',
                      {'key-name': KEY_NAME, 'key-secret': vault('get', TSIG)}),
        render_secret('echo', 'lan-gateway-ca', ca(), type_='kubernetes.io/tls'),
    )
    run(*kube, 'apply', '--server-side', '-f', '-', input=json.dumps({
        'apiVersion': 'v1', 'kind': 'List', 'items': records,
    }))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'apply', 'ca'))
    parser.add_argument('--context', default=KUBE_CONTEXT)
    args = parser.parse_args()
    if args.action == 'ca':
        sys.stdout.write(json.loads(vault('get', CA))['tls.crt'])
        return
    raw = vault('get', NETWORK)
    network = json.loads(raw)
    desired_zone(network, KEY_NAME)
    if network['ECHO_HOST_PATTERN'] != network['ECHO_HOST'].replace('.', '[.]'):
        raise ValueError('DNS hostname pattern differs from the approved name')
    run(sys.executable, '-B', str(BOOTSTRAP / 'router.py'), args.action, input=raw)
    run(sys.executable, '-B', str(BOOTSTRAP / 'dns.py'), args.action)
    if args.action == 'apply':
        inputs(args.context, network)


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'LAN gateway bootstrap failed ({type(error).__name__})', file=sys.stderr)
        sys.exit(1)
