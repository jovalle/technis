"""Provision the off-cluster Kopiur repository and verify a Rook restore."""

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
from pathlib import Path
import re
import runpy
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

from infisical import CREDENTIALS
from run import APPS, BOOTSTRAP, VAULT, run
from storage import DRIVER, IMAGE, create
from tunnel import NETWORK, secret


SCOPE = 'kubernetes/backup/s3'
NAMESPACE = 'kopiur-system'
API = 'kopiur.home-operations.com/v1alpha1'
LABEL = 'kopiur.home-operations.com/repository'
REPOSITORY = 'nexus'
SSH = ('ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8', 'nexus')


def endpoint(nodes):
    nodes = sorted({str(ipaddress.IPv4Address(address)) for address in nodes})
    addresses = {
        json.loads(run(*SSH, 'ip -j -4 route get ' + address, capture=True))[0]['prefsrc']
        for address in nodes
    }
    if len(addresses) != 1:
        raise ValueError('Nexus must use one private source address for the Kubernetes nodes')
    address, = addresses
    if not ipaddress.IPv4Address(address).is_private:
        raise ValueError('The S3 endpoint must be private')
    return address, nodes


def certificates(address):
    ca_key = run('openssl', 'genpkey', '-algorithm', 'EC', '-pkeyopt', 'ec_paramgen_curve:P-256', capture=True)
    key = run('openssl', 'genpkey', '-algorithm', 'EC', '-pkeyopt', 'ec_paramgen_curve:P-256', capture=True)
    ca = run('openssl', 'req', '-x509', '-new', '-key', '/dev/stdin', '-days', '3650',
             '-subj', '/CN=Kopiur S3 CA', '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:0',
             '-addext', 'keyUsage=critical,keyCertSign,cRLSign', input=ca_key, capture=True)
    request = run('openssl', 'req', '-new', '-key', '/dev/stdin', '-subj', '/CN=Kopiur S3',
                  '-addext', 'subjectAltName=IP:' + address,
                  '-addext', 'extendedKeyUsage=serverAuth', input=key, capture=True)
    with tempfile.TemporaryDirectory() as directory:
        public = Path(directory)
        ca_file, csr = public / 'ca.pem', public / 'request.pem'
        ca_file.write_text(ca)
        csr.write_text(request)
        cert = run('openssl', 'x509', '-req', '-in', str(csr), '-CA', str(ca_file),
                   '-CAkey', '/dev/stdin', '-copy_extensions', 'copy', '-days', '825',
                   '-set_serial', '0x' + secrets.token_hex(16), input=ca_key, capture=True)
    return {'ca': ca, 'cert': cert, 'key': key}


def remote(action, payload):
    source = (BOOTSTRAP / 'nexus.py').read_text()
    script = run(*SSH, 'umask 077; p=$(mktemp /tmp/kopiur-s3.XXXXXXXX); cat > "$p" && printf "%s\\n" "$p"',
                 input=source, capture=True).strip()
    if not re.fullmatch(r'/tmp/kopiur-s3\.[A-Za-z0-9]+', script):
        raise ValueError('Nexus did not return a dedicated temporary script path')
    try:
        process = subprocess.run((*SSH, 'sudo -n python3 ' + shlex.quote(script)),
                                 input=json.dumps(payload | {'action': action}),
                                 capture_output=True, text=True, timeout=220)
    finally:
        run(*SSH, 'rm -- ' + shlex.quote(script), capture=True)
    if process.returncode:
        for line in process.stderr.splitlines():
            if line.startswith('S3 setup failed'):
                print(line, file=sys.stderr)
        raise ValueError('The dedicated S3 service on nexus did not complete ' + action)
    return process.stdout


def kube_resource(kube, kind, namespace, name, values):
    data = {key: base64.b64encode(value.encode()).decode() for key, value in values.items()} if kind == 'Secret' else values
    run(*kube, 'apply', '--server-side', '-f', '-', input=json.dumps({
        'apiVersion': 'v1', 'kind': kind, 'metadata': {'name': name, 'namespace': namespace},
        'data': data,
    }), capture=True)


def prepare(vault, kube):
    scope = json.loads(vault['get'](NETWORK))
    address, sources = endpoint(scope['BGP_NODES'])
    vault['ensure_folder']('kubernetes', 'backup')
    saved = vault['read_folder']('/kubernetes/backup').get('s3')
    if saved:
        data = json.loads(saved)
        if data['address'] != address:
            raise ValueError('The existing S3 certificate is for a different nexus address')
    else:
        data = certificates(address) | {
            'address': address, 'rpc': secrets.token_hex(32),
            'access': 'GK' + secrets.token_hex(16), 'secret': secrets.token_hex(32),
            'password': secrets.token_urlsafe(48),
        }
        vault['store']('kubernetes', 'backup', {'s3': json.dumps(data)})
    remote('configure', {key: data[key] for key in ('address', 'rpc', 'access', 'secret', 'ca', 'cert', 'key')}
           | {'sources': sources})
    remote('audit', {key: data[key] for key in ('address', 'access', 'secret')})
    print('Private S3 listener and ZFS-backed Garage bucket are ready on nexus', flush=True)

    auth = json.loads(vault['get'](CREDENTIALS))
    project = auth['projectId']
    folder = {'projectId': project, 'environment': 'prod', 'path': '/'}
    folders = vault['request']('GET', '/api/v2/folders?' + urlencode(folder))['folders']
    if not any(item['name'] == 'backup' for item in folders):
        vault['request']('POST', '/api/v2/folders', folder | {'name': 'backup'})
    for name, key in (('AWS_ACCESS_KEY_ID', 'access'), ('AWS_SECRET_ACCESS_KEY', 'secret'),
                      ('KOPIA_PASSWORD', 'password')):
        current = secret(vault, project, '/backup', name)
        if current != data[key]:
            secret(vault, project, '/backup', name, value=data[key], exists=current is not None)

    run(*kube, 'apply', '--server-side', '-f', str(APPS / 'kopiur-system/operator/app/namespace.yaml'))
    kube_resource(kube, 'Secret', NAMESPACE, 'infisical-auth',
                  {key: auth[key] for key in ('clientId', 'clientSecret')})
    kube_resource(kube, 'ConfigMap', NAMESPACE, 'nexus-ca', {'ca.crt': data['ca']})
    kube_resource(kube, 'Secret', 'flux-system', 'kopiur-inputs', {'KOPIUR_ENDPOINT': f'{address}:19443'})
    print('Kopiur Infisical inputs and pinned S3 trust applied', flush=True)


def new_namespace(kube, prefix):
    return create(kube, {
        'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {
            'generateName': prefix,
            'labels': {LABEL: REPOSITORY, 'pod-security.kubernetes.io/enforce': 'restricted'},
        },
    })['metadata']['name']


def checksum(kube, init=False):
    script = 'cd /data\n'
    if init:
        script += 'mkdir -p fixture/nested\nprintf "%s\\n" "Kopiur restore probe" > fixture/marker\n'
        script += 'dd if=/dev/urandom of=fixture/nested/random bs=65536 count=16 status=none\nsync\n'
    script += 'sha256sum fixture/marker fixture/nested/random'
    create(kube, {
        'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {'name': 'checksum'},
        'spec': {
            'automountServiceAccountToken': False, 'restartPolicy': 'Never',
            'securityContext': {'runAsNonRoot': True, 'runAsUser': 65532, 'runAsGroup': 65532,
                                'fsGroup': 65532, 'seccompProfile': {'type': 'RuntimeDefault'}},
            'tolerations': [{'key': 'node-role.kubernetes.io/control-plane',
                             'operator': 'Exists', 'effect': 'NoSchedule'}],
            'containers': [{'name': 'checksum', 'image': IMAGE, 'command': ['/bin/sh', '-ec', script],
                            'securityContext': {'allowPrivilegeEscalation': False,
                                                'capabilities': {'drop': ['ALL']}},
                            'volumeMounts': [{'name': 'data', 'mountPath': '/data'}]}],
            'volumes': [{'name': 'data', 'persistentVolumeClaim': {'claimName': 'canary'}}],
        },
    })
    run(*kube, 'wait', '--for=jsonpath={.status.phase}=Succeeded', 'pod/checksum', '--timeout=120s')
    result = run(*kube, 'logs', 'pod/checksum', capture=True)
    run(*kube, 'delete', 'pod/checksum', '--wait=true', '--timeout=90s')
    return hashlib.sha256(result.encode()).hexdigest()


def reconcile(kube, resource, success):
    until = time.monotonic() + 480
    while time.monotonic() < until:
        status = json.loads(run(*kube, 'get', resource, '-o', 'json', capture=True)).get('status', {})
        if status.get('phase') == success:
            return
        if status.get('phase') == 'Failed':
            reasons = ', '.join(c.get('reason', '') for c in status.get('conditions', []) if c.get('reason'))
            raise ValueError(f'{resource} failed ({reasons})')
        time.sleep(5)
    raise TimeoutError(f'{resource} did not succeed')


def probe(vault, kube):
    run(*kube, '-n', 'flux-system', 'wait', '--for=condition=Ready', 'ks/kopiur-repository', '--timeout=240s')
    data = json.loads(vault['get'](SCOPE))
    endpoint = {name: data[name] for name in ('address', 'access', 'secret')}
    before = json.loads(remote('audit', endpoint))
    source = new_namespace(kube, 'kopiur-source-')
    src = (*kube, '-n', source)
    create(src, {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': 'canary'},
                 'spec': {'storageClassName': 'ceph-block', 'accessModes': ['ReadWriteOnce'],
                          'resources': {'requests': {'storage': '1Gi'}}}})
    run(*src, 'wait', '--for=jsonpath={.status.phase}=Bound', 'pvc/canary', '--timeout=120s')
    original = checksum(src, init=True)

    repository = {'kind': 'ClusterRepository', 'name': REPOSITORY}
    create(src, {'apiVersion': API, 'kind': 'SnapshotPolicy', 'metadata': {'name': 'canary'},
                 'spec': {'repository': repository, 'copyMethod': 'Direct', 'credentialProjection': {'enabled': True},
                          'sources': [{'pvc': {'name': 'canary'}}]}})
    snapshot = create(src, {'apiVersion': API, 'kind': 'Snapshot', 'metadata': {'name': 'canary'},
                            'spec': {'policyRef': {'name': 'canary'}}})
    reconcile(src, 'snapshot/canary', 'Succeeded')
    after = json.loads(remote('audit', endpoint))
    if after['objects'] <= before['objects']:
        raise ValueError('The off-cluster S3 audit did not see new objects')
    jobs = json.loads(run(*src, 'get', 'jobs', '-o', 'json', capture=True))['items']
    for job in jobs:
        if job.get('status', {}).get('succeeded') and any(
                ref['uid'] == snapshot['metadata']['uid'] for ref in job['metadata'].get('ownerReferences', [])):
            # The completed mover Pod can still keep the source PVC protected.
            run(*src, 'delete', 'job/' + job['metadata']['name'],
                '--cascade=foreground', '--wait=true', '--timeout=120s')
    run(*src, 'delete', 'pvc/canary', '--wait=true', '--timeout=120s')
    print('Kopiur wrote new objects to nexus S3; the source test PVC is gone', flush=True)

    destination = new_namespace(kube, 'kopiur-restore-')
    dst = (*kube, '-n', destination)
    create(dst, {'apiVersion': API, 'kind': 'Restore', 'metadata': {'name': 'canary'},
                 'spec': {'repository': repository, 'source': {'snapshotRef': {'name': 'canary', 'namespace': source}},
                          'target': {'pvc': {'name': 'canary', 'storageClassName': 'ceph-block',
                                             'capacity': '1Gi', 'accessModes': ['ReadWriteOnce']}},
                          'credentialProjection': {'enabled': True},
                          'policy': {'onMissingSnapshot': 'Fail', 'waitTimeout': '5m'}}})
    reconcile(dst, 'restore/canary', 'Completed')
    claim = json.loads(run(*dst, 'get', 'pvc/canary', '-o', 'json', capture=True))
    volume = json.loads(run(*kube, 'get', 'pv', claim['spec']['volumeName'], '-o', 'json', capture=True))
    if volume['spec'].get('csi', {}).get('driver') != DRIVER or not hmac.compare_digest(checksum(dst), original):
        raise ValueError('The restored Ceph RBD volume did not match the source data')
    print(f'Checksums match on the fresh Rook PVC {destination}/canary. Snapshot retained in {source}.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'probe'))
    parser.add_argument('--context', default='technis')
    args = parser.parse_args()
    vault = runpy.run_path(str(VAULT))
    kube = ('kubectl', '--context', args.context)
    if args.action == 'prepare':
        prepare(vault, kube)
    else:
        probe(vault, kube)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f'Kopiur operation failed ({type(error).__name__})', file=sys.stderr)
        if type(error) is ValueError:
            print(error, file=sys.stderr)
        sys.exit(1)
