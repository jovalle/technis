"""Prepare the Kubernetes tunnel, publish its Access canary, and verify the route."""

import argparse
import base64
import hmac
import json
import runpy
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from infisical import CREDENTIALS
from run import APPS, VAULT, run


NAME = 'technis-kubernetes'
PILOT = 'Technis Kubernetes Ingress Test'
ACCESS = 'kubernetes/tunnel/access'
NETWORK = 'kubernetes/gateway/network'
ORIGIN = 'envoy-tunnel.kube-system.svc.cluster.local'
RESPONSE = 'tunnel-canary-v1'


class APIError(ValueError):
    pass


def secret(vault, project, path, key, *, value=None, exists=False):
    endpoint = '/api/v4/secrets/' + key
    scope = {'projectId': project, 'environment': 'prod', 'secretPath': path}
    if value is None:
        try:
            resource = vault['request']('GET', endpoint + '?' + urlencode(scope))
        except ValueError as error:
            if str(error) == 'Infisical has no such folder or value':
                return None
            raise
        return vault['value'](resource['secret'])
    vault['request']('PATCH' if exists else 'POST', endpoint, scope | {
        'type': 'shared', 'skipMultilineEncoding': True, 'secretValue': value,
    })


def api(token):
    def request(method, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else None
        req = Request('https://api.cloudflare.com/client/v4' + path, data=body,
                      headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
                      method=method)
        try:
            with urlopen(req, timeout=15) as response:
                result = json.load(response)
        except HTTPError as error:
            try:
                codes = [str(item['code']) for item in json.load(error).get('errors', [])]
            except (ValueError, KeyError):
                codes = []
            endpoint = urlsplit(path).path.split('/')
            category = '/'.join(endpoint[3:5])
            raise APIError(f'Cloudflare {method} {category} failed (HTTP {error.code}, codes {", ".join(codes)})') from None
        if result.get('success') is not True:
            raise APIError('Cloudflare returned an unsuccessful response')
        return result['result']
    return request


def exact(rows, field, value):
    matches = [row for row in rows if row.get(field) == value]
    if len(matches) > 1:
        raise ValueError(f'A dedicated Cloudflare object is ambiguous ({field})')
    return next(iter(matches), None)


def destination(vault, request):
    echo = json.loads(vault['get'](NETWORK))['ECHO_HOST']
    zones = request('GET', '/zones?status=active&per_page=50')
    candidates = sorted((z for z in zones if echo.endswith('.' + z['name'])),
                        key=lambda z: len(z['name']), reverse=True)
    if not candidates:
        raise ValueError('The LAN DNS suffix has no active Cloudflare parent zone')
    zone = candidates[0]
    host = 'k8s-ingress-test.' + zone['name']
    return '/accounts/' + zone['account']['id'], '/zones/' + zone['id'] + '/dns_records', host


def tunnel(request, account, *, create=False):
    endpoint = account + '/cfd_tunnel'
    rows = request('GET', endpoint + '?' + urlencode({'name': NAME, 'is_deleted': 'false'}))
    found = exact(rows, 'name', NAME)
    if found is None and create:
        found = request('POST', endpoint, {'name': NAME, 'config_src': 'cloudflare'})
    if not found or found['config_src'] != 'cloudflare':
        raise ValueError('Expected a dedicated remotely managed Cloudflare Tunnel')
    return endpoint + '/' + found['id'], found['id']


def prepare(vault, request, kube, account):
    endpoint, _ = tunnel(request, account, create=True)
    token = request('GET', endpoint + '/token')
    auth = json.loads(vault['get'](CREDENTIALS))
    project = auth['projectId']
    folder = {'projectId': project, 'environment': 'prod', 'path': '/'}
    folders = vault['request']('GET', '/api/v2/folders?' + urlencode(folder))['folders']
    if not any(item['name'] == 'tunnel' for item in folders):
        vault['request']('POST', '/api/v2/folders', folder | {'name': 'tunnel'})
    current = secret(vault, project, '/tunnel', 'CONNECTOR_TOKEN')
    if current != token:
        secret(vault, project, '/tunnel', 'CONNECTOR_TOKEN', value=token, exists=current is not None)
    run(*kube, 'apply', '--server-side', '-f', str(APPS / 'tunnel/tunnel/app/namespace.yaml'))
    run(*kube, 'apply', '--server-side', '-f', '-', capture=True, input=json.dumps({
        'apiVersion': 'v1', 'kind': 'Secret',
        'metadata': {'name': 'infisical-auth', 'namespace': 'tunnel'}, 'type': 'Opaque',
        'data': {key: base64.b64encode(auth[key].encode()).decode() for key in ('clientId', 'clientSecret')},
    }))
    print('Dedicated Cloudflare Tunnel and Infisical connector inputs are ready')


def access_token(vault, request, account):
    api = account + '/access/service_tokens'
    found = exact(request('GET', api + '?per_page=100'), 'name', PILOT)
    vault['ensure_folder']('kubernetes', 'tunnel')
    previous = vault['read_folder']('/kubernetes/tunnel').get('access')
    if previous:
        saved = json.loads(previous)
        if not found or found['id'] != saved['id'] or found['client_id'] != saved['client_id']:
            raise ValueError('Stored Access credentials differ from the dedicated Cloudflare service token')
        return saved
    if found:
        raise ValueError('The Access service token already exists without stored credentials')
    created = request('POST', api, {'name': PILOT, 'duration': '720h'})
    saved = {key: created[key] for key in ('id', 'client_id', 'client_secret')}
    vault['store']('kubernetes', 'tunnel', {'access': json.dumps(saved)})
    return saved


def access_app(vault, request, account, host):
    auth = access_token(vault, request, account)
    policies = account + '/access/policies'
    desired = {'name': PILOT, 'decision': 'non_identity',
               'include': [{'service_token': {'token_id': auth['id']}}], 'exclude': [], 'require': []}
    policy = exact(request('GET', policies + '?per_page=100'), 'name', PILOT)
    policy = policy or request('POST', policies, desired)
    if any(policy.get(key) != value for key, value in desired.items()):
        raise ValueError('The dedicated Access policy has unexpected rules')

    apps = account + '/access/apps'
    existing = exact(request('GET', apps + '?per_page=100'), 'domain', host)
    app = existing or request('POST', apps, {
        'name': PILOT, 'domain': host, 'type': 'self_hosted', 'app_launcher_visible': False,
        'policies': [{'id': policy['id'], 'precedence': 1}],
    })
    app = request('GET', apps + '/' + app['id'])
    if (app.get('name') != PILOT or app.get('domain') != host or app.get('type') != 'self_hosted'
            or [p['id'] for p in app.get('policies', [])] != [policy['id']]):
        raise ValueError('The dedicated Access application has unexpected hostname or policy scope')
    return app['aud']


def publish(vault, request, kube, account, dns, host):
    run(*kube, '-n', 'flux-system', 'wait', '--for=condition=Ready', 'ks/tunnel', '--timeout=180s')
    service, namespace, *_ = ORIGIN.split('.')
    address = json.loads(run(*kube, '-n', namespace, 'get', 'service/' + service,
                             '-o', 'json', capture=True))['spec']
    if address['type'] != 'ClusterIP' or not any(port['port'] == 443 for port in address['ports']):
        raise ValueError('Expected a ClusterIP Envoy origin on port 443')
    endpoint, tunnel_id = tunnel(request, account)
    team = request('GET', account + '/access/organizations')['auth_domain']
    team_host = urlsplit(team if '://' in team else 'https://' + team).hostname
    if not team_host or not team_host.endswith('.cloudflareaccess.com'):
        raise ValueError('The Access team domain is invalid')
    target = tunnel_id + '.cfargotunnel.com'
    records = request('GET', dns + '?' + urlencode({'name': host}))
    if records and (len(records) != 1 or records[0]['type'] != 'CNAME'
                    or records[0]['content'] != target or records[0].get('proxied') is not True):
        raise ValueError('The test hostname already has a different DNS record')

    config = request('GET', endpoint + '/configurations').get('config') or {}
    routes = config.get('ingress', [])
    if any(route.get('hostname') != host for route in routes if route.get('service') != 'http_status:404'):
        raise ValueError('The dedicated Cloudflare Tunnel already has unrelated routes')
    audience = access_app(vault, request, account, host)
    desired = {'ingress': [
        {'hostname': host, 'service': f'https://{ORIGIN}:443', 'originRequest': {
            'access': {'required': True, 'teamName': team_host.removesuffix('.cloudflareaccess.com'),
                       'audTag': [audience]},
            'originServerName': ORIGIN, 'httpHostHeader': ORIGIN, 'caPool': '/var/run/trust/ca.pem',
        }},
        {'service': 'http_status:404'},
    ]}
    if config != desired:
        request('PUT', endpoint + '/configurations', {'config': desired})
    registered = request('GET', endpoint + '/configurations')['config']['ingress']
    if registered != desired['ingress']:
        raise ValueError('Cloudflare did not return the expected protected route configuration')
    if not records:
        request('POST', dns, {'type': 'CNAME', 'name': host, 'content': target, 'proxied': True, 'ttl': 1})
    print('Dedicated Access application, protected origin route, and proxied DNS verified')


def fetch(host, headers):
    # Query public DNS even when the operator is on the private, split-DNS LAN.
    options = ''.join(f'header = {json.dumps(name + ": " + value)}\n' for name, value in headers.items())
    response = subprocess.run([
        'curl', '--disable', '--noproxy', '*', '--silent', '--max-time', '12',
        '--doh-url', 'https://cloudflare-dns.com/dns-query',
        '--resolve', 'cloudflare-dns.com:443:1.1.1.1', '--max-filesize', '262144',
        '--write-out', '\n%{http_code}\n%{redirect_url}', '--config', '-', 'https://' + host + '/',
    ], input=options, capture_output=True, text=True, timeout=15)
    if response.returncode:
        return 0, '', ''
    body, status, redirect = response.stdout.rsplit('\n', 2)
    return int(status), redirect, body


def probe(vault, host):
    auth = json.loads(vault['get'](ACCESS))
    headers = {'CF-Access-Client-Id': auth['client_id'], 'CF-Access-Client-Secret': auth['client_secret']}
    until = time.monotonic() + 180
    while time.monotonic() < until:
        status, redirect, _ = fetch(host, {})
        if status == 200:
            raise ValueError('The test hostname accepted an unauthenticated request')
        location = urlsplit(redirect)
        blocked = status in (401, 403) or (
            status in (301, 302, 303, 307, 308) and (location.hostname or '').endswith('.cloudflareaccess.com'))
        if blocked:
            status, _, body = fetch(host, headers)
            if status == 200 and hmac.compare_digest(body.strip(), RESPONSE):
                print('Cloudflare Access blocked unauthenticated traffic and the service token reached the Envoy canary')
                return
        time.sleep(5)
    raise TimeoutError('The public Access canary did not pass the positive and negative checks')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'publish', 'probe'))
    parser.add_argument('--context', default='technis')
    args = parser.parse_args()
    vault = runpy.run_path(str(VAULT))
    token = secret(vault, vault['PROJECT'], '/', 'CLOUDFLARE_API_TOKEN')
    if not token:
        raise ValueError('Missing the Cloudflare API token in the linked Infisical project')
    request = api(token)
    account, dns, host = destination(vault, request)
    kube = ('kubectl', '--context', args.context)
    if args.action == 'prepare':
        prepare(vault, request, kube, account)
    elif args.action == 'publish':
        publish(vault, request, kube, account, dns, host)
    else:
        probe(vault, host)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f'Tunnel bootstrap failed ({type(error).__name__})', file=sys.stderr)
        if type(error) in (ValueError, APIError):
            print(error, file=sys.stderr)
        sys.exit(1)
