"""Configure private Kubernetes metrics transport to Nexus."""

import argparse
import base64
import ipaddress
import json
import re
import runpy
import secrets
import shlex
from string import Template
import subprocess
import sys
from urllib.parse import urlencode

from infisical import CREDENTIALS
from run import APPS, VAULT
from tunnel import secret


APP = APPS / 'metrics/collector/app'
USERNAME = 'metrics'


def execute(*argv, input=None):
    result = subprocess.run(argv, text=True, input=input, capture_output=True)
    if result.returncode:
        raise ValueError(f'{argv[0]} exited with status {result.returncode}')
    return result.stdout


def connection(kube, docker, vault):
    domain = vault['get']('nexus/DOMAIN').strip()
    if not re.fullmatch(r'[a-z0-9-]+(\.[a-z0-9-]+)+', domain):
        raise ValueError('The Nexus domain is invalid')
    route = execute(*docker, 'exec', 'tailscale', 'ip', '-4', 'route', 'get', '1.1.1.1').split()
    address = ipaddress.IPv4Address(route[route.index('src') + 1])
    nodes = json.loads(execute(*kube, 'get', 'nodes', '-o', 'json'))['items']
    sources = sorted({
        ipaddress.IPv4Address(row['address'])
        for node in nodes
        for row in node['status']['addresses']
        if row['type'] == 'InternalIP' and ':' not in row['address']
    })
    if not address.is_private or not sources or any(not source.is_private for source in sources):
        raise ValueError('The metrics transport requires private IPv4 addresses')
    return str(address), f'metrics-write.{domain}', [f'{source}/32' for source in sources]


def prepare_vault(vault, auth, address, host, sources):
    project = auth['projectId']
    scope = {'projectId': project, 'environment': 'prod', 'path': '/'}
    folders = vault['request']('GET', '/api/v2/folders?' + urlencode(scope))['folders']
    if not any(folder['name'] == 'metrics' for folder in folders):
        vault['request']('POST', '/api/v2/folders', scope | {'name': 'metrics'})
    current = secret(vault, project, '/metrics', 'PASSWORD')
    password = current or secrets.token_urlsafe(36)
    for key, value in {
        'ADDRESS': address, 'HOST': host, 'SOURCES': json.dumps(sources), 'PASSWORD': password,
    }.items():
        previous = current if key == 'PASSWORD' else secret(vault, project, '/metrics', key)
        if previous != value:
            secret(vault, project, '/metrics', key, value=value, exists=previous is not None)
    return password


def ingress(docker, ssh_host, host, sources, password):
    user = execute('htpasswd', '-niB', USERNAME, input=password + '\n').strip()
    if not re.fullmatch(r'metrics:\$2[aby]\$[./0-9A-Za-z$]+', user):
        raise ValueError('Expected a bcrypt password verifier')
    route = {'http': {
        'routers': {'kubernetes-metrics': {
            'rule': f'Host(`{host}`) && Method(`POST`) && Path(`/api/v1/write`)',
            'entryPoints': ['websecure'], 'tls': {}, 'service': 'kubernetes-metrics',
            'middlewares': ['kubernetes-metrics-lan', 'kubernetes-metrics-auth'],
        }},
        'middlewares': {
            'kubernetes-metrics-lan': {'ipAllowList': {'sourceRange': sources}},
            'kubernetes-metrics-auth': {'basicAuth': {'users': [user], 'removeHeader': True}},
        },
        'services': {'kubernetes-metrics': {'loadBalancer': {
            'servers': [{'url': 'http://vmauth:8427'}],
        }}},
    }}
    mounts = json.loads(execute(*docker, 'inspect', '--format', '{{json .Mounts}}', 'traefik'))
    directory = next(mount['Source'] for mount in mounts
                     if mount['Destination'] == '/etc/traefik/dynamic')
    script = 'set -eu; tmp=$(mktemp "$1.XXXXXX"); trap \'rm -f "$tmp"\' EXIT; ' \
             'cat > "$tmp"; chmod 0644 "$tmp"; mv -f "$tmp" "$1"'
    execute('ssh', '-o', 'BatchMode=yes', ssh_host,
            shlex.join(['sh', '-c', script, 'sh', directory + '/metrics.yaml']),
            input=json.dumps(route))


def apply_secret(kube, namespace, name, data):
    execute(*kube, 'apply', '--server-side', '-f', '-', input=json.dumps({
        'apiVersion': 'v1',
        'kind': 'Secret',
        'metadata': {'name': name, 'namespace': namespace},
        'type': 'Opaque',
        'data': {key: base64.b64encode(value.encode()).decode() for key, value in data.items()},
    }))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context', default='technis')
    parser.add_argument('--docker-context', default='nexus')
    parser.add_argument('--ssh-host', default='nexus')
    parser.add_argument('--apply', action='store_true', help='also apply the collector directly')
    args = parser.parse_args()
    vault = runpy.run_path(str(VAULT))
    kube = ('kubectl', '--context', args.context)
    docker = ('docker', '--context', args.docker_context)
    auth = json.loads(vault['get'](CREDENTIALS))
    address, host, sources = connection(kube, docker, vault)
    password = prepare_vault(vault, auth, address, host, sources)
    ingress(docker, args.ssh_host, host, sources, password)

    variables = {'METRICS_ADDRESS': address, 'METRICS_HOST': host}
    execute(*kube, 'apply', '--server-side', '-f', str(APP / 'namespace.yaml'))
    apply_secret(kube, 'flux-system', 'metrics-inputs', variables)
    apply_secret(kube, 'metrics', 'infisical-auth', {
        key: auth[key] for key in ('clientId', 'clientSecret')
    })
    if args.apply:
        scope = json.loads(execute(*kube, '-n', 'flux-system', 'get', 'secret',
                                   'infisical-inputs', '-o', 'json'))['data']
        variables.update({key: base64.b64decode(scope[key]).decode()
                          for key in ('INFISICAL_HOST', 'INFISICAL_PROJECT')})
        app = Template(execute(*kube, 'kustomize', str(APP))).substitute(variables)
        execute(*kube, 'apply', '--server-side', '--dry-run=server', '-f', '-', input=app)
        execute(*kube, 'apply', '--server-side', '-f', '-', input=app)
    print('Private remote-write ingress and Infisical bootstrap inputs configured')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, StopIteration) as error:
        print(f'Metrics bootstrap failed ({type(error).__name__})', file=sys.stderr)
        if type(error) is ValueError:
            print(error, file=sys.stderr)
        sys.exit(1)
