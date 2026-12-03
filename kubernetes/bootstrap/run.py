"""Bootstrap the Kubernetes network and GitOps controllers."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


BOOTSTRAP = Path(__file__).resolve().parent
APPS = BOOTSTRAP.parent / 'apps'
VAULT = BOOTSTRAP.parents[1] / 'bin' / 'vault'
OPERATOR_CHART = 'oci://ghcr.io/controlplaneio-fluxcd/charts/flux-operator'
OPERATOR_VERSION = '0.64.0'


def run(*argv, input=None, capture=False):
    return subprocess.run(argv, input=input, text=True, check=True,
                          capture_output=capture).stdout


def flannel_stopped(daemon, pods):
    identity = daemon['metadata']
    status = daemon.get('status', {})
    if status.get('observedGeneration', 0) < identity['generation']:
        return False
    if status.get('desiredNumberScheduled', 0) or status.get('currentNumberScheduled', 0):
        return False
    return not any(owner['uid'] == identity['uid']
                   for pod in pods for owner in pod['metadata'].get('ownerReferences', []))


def network(kube, helm):
    flannel = run(*kube, 'get', 'daemonset', 'kube-flannel', '-n', 'kube-system',
                  '--ignore-not-found', '-o', 'json', capture=True)
    if flannel:
        pods = run(*kube, 'get', 'pods', '-n', 'kube-system', '-o', 'json', capture=True)
        if not flannel_stopped(json.loads(flannel), json.loads(pods)['items']):
            raise ValueError('Flannel is still scheduled or terminating')
    release = APPS / 'kube-system' / 'cilium' / 'app' / 'release.yaml'
    chart = run('yq', '-r', 'select(.kind == "OCIRepository") | .spec.url', str(release), capture=True).strip()
    digest = run('yq', '-r', 'select(.kind == "OCIRepository") | .spec.ref.digest', str(release), capture=True).strip()
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', digest):
        raise ValueError('Cilium chart needs an immutable digest')
    gateway = run('kubectl', 'kustomize', str(APPS / 'kube-system' / 'gateway' / 'app'), capture=True)
    run(*kube, 'apply', '--server-side', '-f', '-', input=gateway)
    run(*kube, 'wait', '--for=condition=Established', 'crd/gateways.gateway.networking.k8s.io',
        'crd/httproutes.gateway.networking.k8s.io', '--timeout=90s')
    run(*helm, 'upgrade', '--install', 'cilium', f'{chart}@{digest}', '--namespace', 'kube-system',
        '-f', str(APPS / 'kube-system' / 'cilium' / 'app' / 'values.yaml'), '--wait', '--timeout', '6m')
    run(*kube, '-n', 'kube-system', 'rollout', 'status', 'daemonset/cilium', '--timeout=180s')


def flux(kube, helm, branch, context):
    if not branch:
        raise ValueError('Supply the Git branch Flux should reconcile')
    run('git', 'check-ref-format', '--branch', branch, capture=True)
    run(*kube, '-n', 'kube-system', 'rollout', 'status', 'daemonset/cilium', '--timeout=30s')
    tolerations = [{'key': 'node-role.kubernetes.io/control-plane',
                    'operator': 'Exists', 'effect': 'NoSchedule'}]
    run(*helm, 'upgrade', '--install', 'flux-operator', OPERATOR_CHART, '--version', OPERATOR_VERSION,
        '--namespace', 'flux-system', '--create-namespace', '--wait', '--timeout', '4m',
        '--set-json', 'tolerations=' + json.dumps(tolerations, separators=(',', ':')))
    run(sys.executable, '-B', str(BOOTSTRAP / 'edge.py'), 'apply', '--context', context)
    run(sys.executable, '-B', str(BOOTSTRAP / 'infisical.py'), 'apply', '--context', context)
    run(sys.executable, '-B', str(BOOTSTRAP / 'tunnel.py'), 'prepare', '--context', context)
    run(*kube, 'wait', '--for=condition=Established', 'crd/fluxinstances.fluxcd.controlplane.io', '--timeout=90s')
    ref = json.dumps("refs/heads/" + branch)
    instance = run('yq', '.spec.sync.ref = ' + ref,
                   str(BOOTSTRAP / 'instance.yaml'), capture=True)
    run(*kube, 'apply', '--server-side', '-f', '-', input=instance)
    run(*kube, '-n', 'flux-system', 'wait', '--for=condition=Ready', 'fluxinstance/flux', '--timeout=4m')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('network', 'flux'))
    parser.add_argument('--context', required=True)
    parser.add_argument('--branch')
    args = parser.parse_args()
    kube = ('kubectl', '--context', args.context)
    helm = ('helm', '--kube-context', args.context)
    if args.phase == 'network':
        network(kube, helm)
    else:
        flux(kube, helm, args.branch, args.context)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        print(f'Kubernetes bootstrap failed ({type(error).__name__})', file=sys.stderr)
        sys.exit(1)
