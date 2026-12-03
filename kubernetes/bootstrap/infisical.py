"""Provision External Secrets inputs and verify periodic Infisical synchronization."""

import argparse
import base64
import hmac
import json
import runpy
import secrets
import subprocess
import sys
import time
from urllib.parse import urlencode

from run import APPS, VAULT, run


NAMESPACE = 'external-secrets'
PROJECT_NAME = 'Technis Kubernetes'
PROJECT_DESCRIPTION = 'Dedicated Kubernetes secrets synchronized by External Secrets Operator'
IDENTITY = 'external-secrets'
CREDENTIALS = 'kubernetes/eso/bootstrap'
ENVIRONMENT = 'prod'
CANARY = 'ESO_CANARY'
TARGET = 'infisical-canary'


def project(vault):
    request = vault['request']
    linked = request('GET', '/api/v1/workspace/' + vault['PROJECT'])['workspace']
    projects = request('GET', '/api/v1/projects')['projects']
    if not any(row['id'] == linked['id'] for row in projects):
        raise ValueError('Select the organization of the linked Infisical project')
    matches = [row for row in projects if row['name'] == PROJECT_NAME]
    if not matches:
        matches = [request('POST', '/api/v1/projects', {
            'projectName': PROJECT_NAME, 'projectDescription': PROJECT_DESCRIPTION,
        })['project']]
    if len(matches) != 1:
        raise ValueError('Multiple Infisical projects match the Kubernetes project name')
    result = matches[0]
    if (result['id'] == linked['id'] or result['orgId'] != linked['orgId']
            or result.get('description') != PROJECT_DESCRIPTION):
        raise ValueError('The Infisical project does not match the dedicated Kubernetes project')
    return result


def credentials(vault, scope):
    request = vault['request']
    identities = f"/api/v1/projects/{scope['id']}/identities"
    candidates = request('GET', identities + '?' + urlencode({'search': IDENTITY}))['identities']
    matches = [item for item in candidates if item['name'] == IDENTITY]
    if len(matches) > 1:
        raise ValueError('Multiple Infisical identities match the operator')
    identity = matches[0] if matches else request('POST', identities, {
        'name': IDENTITY, 'roles': [{'role': 'viewer'}],
    })['identity']
    identity_id = identity['id']
    if identity.get('projectId') != scope['id']:
        raise ValueError('Expected a project-managed Infisical identity')

    vault['ensure_folder']('kubernetes', 'eso')
    saved = vault['read_folder']('/kubernetes/eso').get('bootstrap')
    if saved:
        result = json.loads(saved)
        if result['projectId'] != scope['id'] or result['identityId'] != identity_id:
            raise ValueError('Saved bootstrap inputs belong to another project or identity')
        return result

    endpoint = f'/api/v1/auth/universal-auth/identities/{identity_id}'
    if not identity.get('authMethods'):
        request('POST', endpoint, {'accessTokenTTL': 900, 'accessTokenMaxTTL': 900})
    elif identity['authMethods'] != ['universal-auth']:
        raise ValueError('The identity has an unexpected authentication method')
    auth = request('GET', endpoint)['identityUniversalAuth']
    if auth['accessTokenTTL'] != 900 or auth['accessTokenMaxTTL'] != 900:
        raise ValueError('The machine identity must issue 15-minute access tokens')
    created = request('POST', endpoint + '/client-secrets', {'description': 'Talos External Secrets bootstrap'})
    result = {'projectId': scope['id'], 'identityId': identity_id, 'clientId': auth['clientId'],
              'clientSecret': created['clientSecret']}
    try:
        vault['store']('kubernetes', 'eso', {'bootstrap': json.dumps(result)})
    except Exception:
        request('POST', endpoint + '/client-secrets/' + created['clientSecretData']['id'] + '/revoke')
        raise
    return result


def canary(vault, project_id, new=None, *, create=False, bearer=None):
    payload = {'projectId': project_id, 'environment': ENVIRONMENT, 'secretPath': '/', 'type': 'shared'}
    endpoint = '/api/v4/secrets/' + CANARY
    if new is None:
        endpoint += '?' + urlencode({'projectId': project_id, 'environment': ENVIRONMENT, 'secretPath': '/'})
        method, payload = 'GET', None
    else:
        method = 'POST' if create else 'PATCH'
        payload.update(secretValue=new, skipMultilineEncoding=True)
    result = (vault['send'](method, endpoint, payload, bearer=bearer) if bearer
              else vault['request'](method, endpoint, payload))
    return vault['value'](result['secret'])


def assert_scope(vault, scope, auth, expected):
    send = vault['send']
    token = send('POST', '/api/v1/auth/universal-auth/login', {
        'clientId': auth['clientId'], 'clientSecret': auth['clientSecret'],
    })['accessToken']
    if not hmac.compare_digest(canary(vault, scope['id'], bearer=token), expected):
        raise ValueError('The read-only identity returned a different canary')
    for operation in (
        lambda: send('GET', '/api/v1/projects/' + vault['PROJECT'], bearer=token),
        lambda: canary(vault, scope['id'], expected, bearer=token),
    ):
        try:
            operation()
        except ValueError as error:
            if str(error) in ('Infisical API returned HTTP 403', 'Infisical has no such folder or value'):
                continue
            raise
        raise ValueError('The machine identity has permissions beyond the intended read-only project')
    print('Infisical machine identity read verified; project crossover and writes denied')


def apply(vault, kube):
    scope = project(vault)
    auth = credentials(vault, scope)
    try:
        expected = canary(vault, scope['id'])
    except ValueError as error:
        if str(error) != 'Infisical has no such folder or value':
            raise
        expected = canary(vault, scope['id'], secrets.token_hex(32), create=True)
    assert_scope(vault, scope, auth, expected)
    namespace = APPS / NAMESPACE / 'operator' / 'app' / 'namespace.yaml'
    run(*kube, 'apply', '--server-side', '-f', str(namespace))
    for ns, name, data in (
        ('flux-system', 'infisical-inputs', {
            'INFISICAL_HOST': vault['DOMAIN'], 'INFISICAL_PROJECT': scope['slug'],
        }),
        (NAMESPACE, 'infisical-auth', {key: auth[key] for key in ('clientId', 'clientSecret')}),
    ):
        run(*kube, 'apply', '--server-side', '-f', '-', input=json.dumps({
            'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': name, 'namespace': ns},
            'type': 'Opaque', 'data': {
                key: base64.b64encode(value.encode()).decode() for key, value in data.items()
            },
        }), capture=True)
    print('External Secrets bootstrap inputs applied')


def synced(kube, expected, *, previous=None, timeout=180):
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        try:
            output = run(*kube, '-n', NAMESPACE, 'get', 'secret', TARGET,
                         '--ignore-not-found', '--request-timeout=8s', '-o', 'json', capture=True)
        except subprocess.CalledProcessError:
            output = ''
        if output:
            secret = json.loads(output)
            metadata = secret['metadata']
            value = base64.b64decode(secret.get('data', {}).get('value', '')).decode()
            if hmac.compare_digest(value, expected) and any(
                    ref['kind'] == 'ExternalSecret' and ref['name'] == 'canary' and ref.get('controller')
                    for ref in metadata.get('ownerReferences', [])):
                if previous is None or (
                        metadata['uid'] == previous['uid']
                        and metadata['resourceVersion'] != previous['resourceVersion']):
                    return metadata, round(time.monotonic() - started)
        time.sleep(5)
    raise TimeoutError('The ESO-managed canary did not synchronize before the deadline')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('apply', 'probe', 'rotate'))
    parser.add_argument('--context', default='technis')
    args = parser.parse_args()
    vault = runpy.run_path(str(VAULT))
    kube = ('kubectl', '--context', args.context)
    if args.action == 'apply':
        apply(vault, kube)
        return
    scope = json.loads(vault['get'](CREDENTIALS))
    run(*kube, '-n', 'flux-system', 'wait', '--for=condition=Ready', 'ks/infisical', '--timeout=180s')
    value = canary(vault, scope['projectId'])
    before, _ = synced(kube, value)
    print('Infisical and the ESO-managed Kubernetes canary match', flush=True)
    if args.action == 'rotate':
        rotated = secrets.token_hex(32)
        canary(vault, scope['projectId'], rotated)
        _, elapsed = synced(kube, rotated, previous=before)
        print(f'Periodic rotation reached the same Kubernetes Secret in {elapsed}s')


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f'Infisical integration failed ({type(error).__name__})', file=sys.stderr)
        if type(error) is ValueError:
            # Application errors and bin/vault HTTP statuses contain no credentials.
            print(error, file=sys.stderr)
        sys.exit(1)
