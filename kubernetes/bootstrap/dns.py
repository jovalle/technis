"""Reconcile the dedicated ExternalDNS zone and TSIG through Technitium."""

import argparse
import base64
from ipaddress import IPv4Address, ip_network
import json
import re
import secrets
import shlex
import subprocess
import sys

from run import VAULT, run


NETWORK = 'kubernetes/gateway/network'
TSIG = 'kubernetes/gateway/tsig'
KEY_NAME = 'technis-lab'


def vault(*args, value=None):
    return run(sys.executable, '-B', str(VAULT), *args, input=value, capture=True).strip()


def desired_zone(scope, key):
    zone, host = (scope[k] for k in ('EXTERNAL_DNS_ZONE', 'ECHO_HOST'))
    if not re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z0-9-]+', zone) or host != 'echo.' + zone:
        raise ValueError('Expected the dedicated echo hostname')
    nodes = sorted({IPv4Address(node) for node in scope['BGP_NODES']})
    if not nodes:
        raise ValueError('Expected at least one reviewed DNS update source')
    acl = ','.join(f'{node}/32' for node in nodes)
    return {'zone': zone, 'zoneTransfer': 'UseSpecifiedNetworkACL',
            'zoneTransferNetworkACL': acl, 'zoneTransferTsigKeyNames': key,
            'update': 'UseSpecifiedNetworkACL', 'updateNetworkACL': acl,
            'updateSecurityPolicies': f'{key}|{host}|A|{key}|{key}-a.{host}|TXT'}


def reconcile(again):
    # This entry point runs on the existing DNS primary so credentials travel over SSH.
    import time
    from urllib import parse, request
    doc = json.load(sys.stdin)
    actual = doc['zone']
    zone = actual['zone']
    url = 'http://127.0.0.1:5380/api/'
    token = None

    def call(endpoint, form=None):
        headers = {'Authorization': 'Bearer ' + token} if token else {}
        body = parse.urlencode(form).encode() if form is not None else None
        req = request.Request(url + endpoint, data=body, headers=headers)
        with request.urlopen(req, timeout=8) as response:
            result = json.load(response)
        if result.get('status') != 'ok':
            raise ValueError('Technitium rejected ' + endpoint.split('?', 1)[0])
        return result.get('response', result)

    token = call('user/login', {'user': 'admin', 'pass': doc['password']})['token']
    cluster = call('admin/cluster/state')
    if cluster.get('clusterInitialized') and not any(
            member.get('type') == 'Primary' and member.get('name') == cluster.get('dnsServerDomain')
            for member in cluster.get('clusterNodes', [])):
        raise ValueError('Technitium endpoint is not the cluster primary')

    zones = call('zones/list')['zones']
    existing = next((item for item in zones if item['name'] == zone), None)
    if existing and (existing['type'] != 'Primary' or existing.get('disabled')):
        raise ValueError('Existing dedicated zone does not match')
    settings = call('settings/get')
    keys = settings.get('tsigKeys') or []
    wanted = {'keyName': doc['key'], 'sharedSecret': doc['secret'], 'algorithmName': 'hmac-sha256'}
    previous = next((key for key in keys if key['keyName'] == wanted['keyName']), None)
    if previous and any(previous.get(field) != value for field, value in wanted.items()):
        raise ValueError('The dedicated DNS key already has a different value')

    def read_options():
        return call('zones/options/get?' + parse.urlencode({'zone': zone}))

    def matches(options):
        fields = ('zoneTransfer', 'update')
        if any(options.get(field) != actual[field] for field in fields):
            return False
        for field in ('zoneTransferNetworkACL', 'updateNetworkACL'):
            target = {ip_network(value) for value in actual[field].split(',')}
            if {ip_network(value) for value in (options.get(field) or [])} != target:
                return False
        if set(options.get('zoneTransferTsigKeyNames') or []) != {doc['key']}:
            return False
        keys = actual['updateSecurityPolicies'].split('|')
        expected = {(keys[index], keys[index + 1], keys[index + 2]) for index in range(0, len(keys), 3)}
        observed = {(item['tsigKeyName'], item['domain'], kind)
                    for item in (options.get('updateSecurityPolicies') or []) for kind in item['allowedTypes']}
        return observed == expected

    options = read_options() if existing else None
    if options and not matches(options) and (
            options.get('update') != 'Deny' or options.get('updateSecurityPolicies')
            or options.get('zoneTransferTsigKeyNames')):
        raise ValueError('Existing DNS zone has different writers')
    changed = not previous or not options or not matches(options)
    if not again:
        print('DNS plan:', 'create or update the dedicated zone' if changed else 'already current')
        return
    if not previous:
        # Technitium replaces the complete table. Merge against a fresh read under the rollout lock.
        latest = call('settings/get').get('tsigKeys') or []
        if latest != keys:
            raise ValueError('The DNS key table changed during preflight')
        table = '|'.join(row[field] for row in [*latest, wanted]
                         for field in ('keyName', 'sharedSecret', 'algorithmName'))
        call('settings/set', {'tsigKeys': table})
    if not existing:
        call('zones/create', {'zone': zone, 'type': 'Primary'})
    if not options or not matches(options):
        call('zones/options/set', actual)
    for _ in range(5):
        if matches(read_options()):
            break
        time.sleep(1)
    else:
        raise ValueError('Technitium readback did not match the dedicated scope')
    print('DNS zone and scoped TSIG verified')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'apply'))
    args = parser.parse_args()
    scope = json.loads(vault('get', NETWORK))
    folder, name = TSIG.rsplit('/', 1)
    if name in vault('list', folder).splitlines():
        secret = vault('get', TSIG)
    elif args.action == 'apply':
        secret = base64.b64encode(secrets.token_bytes(32)).decode()
        vault('set', TSIG, value=secret)
        secret = vault('get', TSIG)
    else:
        secret = base64.b64encode(bytes(32)).decode()
    if len(base64.b64decode(secret, validate=True)) != 32:
        raise ValueError('Unexpected TSIG key format')
    from inspect import getsource
    command = 'import json,sys\nfrom ipaddress import ip_network\n' + getsource(reconcile)
    command += f'\ntry:\n    reconcile({args.action == "apply"})\nexcept ValueError as error:\n    print(error, file=sys.stderr)\n    sys.exit(1)\n'
    payload = {'zone': desired_zone(scope, KEY_NAME), 'key': KEY_NAME, 'secret': secret,
               'password': vault('get', 'technitium/stargate/TECHNITIUM_ADMIN_PASSWORD')}
    result = subprocess.run(
        ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', 'stargate',
         'flock -x /tmp/technis-gateway-dns.lock python3 -c ' + shlex.quote(command)],
        text=True, input=json.dumps(payload), capture_output=True, timeout=50,
    )
    if result.returncode:
        raise RuntimeError('Technitium zone operation failed')
    print(result.stdout.strip())


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f'DNS bootstrap failed ({type(error).__name__})', file=sys.stderr)
        sys.exit(1)
