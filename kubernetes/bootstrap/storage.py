"""Apply Rook's reviewed disk selection or verify a scratch RBD volume."""

import argparse
import json
import re
import runpy
import subprocess
import sys

from run import VAULT, run


SCOPE = 'kubernetes/rook/disk'
DEVICES = 'kubernetes/rook/devices'
DRIVER = 'rook-ceph.rbd.csi.ceph.com'
IMAGE = 'docker.io/library/busybox:1.37.0@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec'


def apply(kube, scope, layout):
    node, disk = (scope[key] for key in ('ROOK_NODE', 'ROOK_DISK'))
    names = [entry['name'] for entry in layout]
    paths = [device['name'] for entry in layout for device in entry['devices']]
    if (not names or len(set(names)) != len(names) or len(set(paths)) != len(paths)
            or any(not entry['devices'] for entry in layout)
            or any(not re.fullmatch(r'/dev/disk/by-id/nvme-[A-Za-z0-9_.:+-]+', path)
                   or re.search(r'-part[0-9]+$', path) for path in paths)):
        raise ValueError('Expected one entry per reviewed host and distinct whole NVMe devices')
    if not any(entry['name'] == node and {'name': disk} in entry['devices'] for entry in layout):
        raise ValueError('The expanded layout must include the existing Ceph OSD')
    resources = json.loads(run(*kube, 'get', 'nodes', '-o', 'json', capture=True))['items']
    reviewed = {resource['metadata']['name'] for resource in resources
                if resource['metadata']['labels'].get('kubernetes.io/hostname') == resource['metadata']['name']}
    if not set(names) <= reviewed:
        raise ValueError('The approved hosts do not match the Kubernetes hostname labels')
    run(*kube, 'apply', '--server-side', '-f', '-', capture=True, input=json.dumps({
        'apiVersion': 'v1', 'kind': 'Secret',
        'metadata': {'name': 'rook-inputs', 'namespace': 'flux-system'},
        'stringData': {'ROOK_NODE': node, 'ROOK_DISK': disk, 'ROOK_DEVICES': json.dumps(layout)},
    }))
    print(f'Rook disk selection applied for {len(paths)} devices on {len(names)} hosts')


def create(kube, resource):
    output = run(*kube, 'create', '-f', '-', '-o', 'json', input=json.dumps(resource), capture=True)
    return json.loads(output)


def exercise(kube, node, name, command):
    create(kube, {
        'apiVersion': 'v1', 'kind': 'Pod', 'metadata': {'name': name},
        'spec': {
            'nodeSelector': {'kubernetes.io/hostname': node},
            'automountServiceAccountToken': False, 'restartPolicy': 'Never',
            'tolerations': [{'key': 'node-role.kubernetes.io/control-plane',
                             'operator': 'Exists', 'effect': 'NoSchedule'}],
            'securityContext': {'runAsNonRoot': True, 'runAsUser': 65532, 'runAsGroup': 65532,
                                'fsGroup': 65532, 'seccompProfile': {'type': 'RuntimeDefault'}},
            'containers': [{
                'name': 'canary', 'image': IMAGE, 'command': ['/bin/sh', '-ec', command],
                'securityContext': {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True,
                                    'capabilities': {'drop': ['ALL']}},
                'volumeMounts': [{'name': 'data', 'mountPath': '/data'}],
            }],
            'volumes': [{'name': 'data', 'persistentVolumeClaim': {'claimName': 'canary'}}],
        },
    })
    run(*kube, 'wait', '--for=jsonpath={.status.phase}=Succeeded', 'pod/' + name, '--timeout=180s')
    run(*kube, 'delete', 'pod/' + name, '--wait=true', '--timeout=60s')


def probe(kube, scope):
    run(*kube, '-n', 'flux-system', 'wait', '--for=condition=Ready', 'ks/storage', '--timeout=270s')
    nodes = json.loads(run(*kube, 'get', 'nodes', '-o', 'json', capture=True))['items']
    writer = scope['ROOK_NODE']
    reader = next((node['metadata']['labels']['kubernetes.io/hostname'] for node in nodes
                   if node['metadata']['name'] != writer and not node['spec'].get('unschedulable')
                   and any(c['type'] == 'Ready' and c['status'] == 'True'
                           for c in node['status']['conditions'])), None)
    if not reader:
        raise ValueError('The PVC remount probe needs another ready node')
    namespace = create(kube, {
        'apiVersion': 'v1', 'kind': 'Namespace',
        'metadata': {'generateName': 'rook-probe-', 'labels': {'pod-security.kubernetes.io/enforce': 'restricted'}},
    })['metadata']['name']
    scratch = (*kube, '-n', namespace)
    try:
        create(scratch, {
            'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': 'canary'},
            'spec': {'storageClassName': 'ceph-block', 'accessModes': ['ReadWriteOnce'],
                     'resources': {'requests': {'storage': '1Gi'}}},
        })
        run(*scratch, 'wait', '--for=jsonpath={.status.phase}=Bound', 'pvc/canary', '--timeout=150s')
        claim = json.loads(run(*scratch, 'get', 'pvc/canary', '-o', 'json', capture=True))
        volume = json.loads(run(*kube, 'get', 'pv', claim['spec']['volumeName'], '-o', 'json', capture=True))
        if volume['spec'].get('csi', {}).get('driver') != DRIVER:
            raise ValueError('The test claim was bound by an unexpected CSI driver')
        exercise(scratch, writer, 'write', "printf '%s\\n' rook-volume-canary > /data/canary; sync /data/canary")
        exercise(scratch, reader, 'read', 'test "$(cat /data/canary)" = rook-volume-canary')
        print('Ceph RBD PVC provisioned, remounted on another node, and read back successfully')
    finally:
        run(*kube, 'delete', 'namespace', namespace, '--wait=true', '--timeout=150s')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('apply', 'probe'))
    parser.add_argument('--context', default='technis')
    args = parser.parse_args()
    vault = runpy.run_path(str(VAULT))
    scope = json.loads(vault['get'](SCOPE))
    kube = ('kubectl', '--context', args.context)
    if args.action == 'apply':
        apply(kube, scope, json.loads(vault['get'](DEVICES)))
    else:
        probe(kube, scope)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f'Rook operation failed ({type(error).__name__})', file=sys.stderr)
        if type(error) is ValueError:
            print(error, file=sys.stderr)
        sys.exit(1)
