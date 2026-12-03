# Talos GitOps Bootstrap

The cluster uses Cilium for Kubernetes IPAM, kube-proxy replacement, L2 announcements, load-balancer IP allocation, and Gateway API. The Helm bootstrap and Flux read the same Cilium chart digest and values file. Cilium 1.21 is pinned to a prerelease because its published Kubernetes compatibility matrix includes Kubernetes 1.37.

## Bootstrap on the Lab Cluster

Use the existing Infisical-backed Kubernetes context and confirm the API is reachable. For a CNI cutover, first apply the reviewed Talos machine configuration and suspend the legacy Flannel DaemonSet. Keep direct Talos API access available. Suspend kube-proxy once Cilium is healthy and recreate CoreDNS pods under Cilium.

1. Run `python3 kubernetes/bootstrap/run.py network --context technis`.
2. Store the echo address, permitted source CIDR and interface expression in `vault://technis/kubernetes/echo/network` as `ECHO_IP`, `LAN_CIDR` and `LAN_INTERFACE`. The address must be outside DHCP and verified unused. The bootstrap passes this record directly to Kubernetes.
3. Run `python3 kubernetes/bootstrap/run.py flux --context technis --branch BRANCH` against the branch containing this tree.
4. Verify the `flux-system` Git source and the `gateway`, `cilium` and `echo` Kustomizations. Verify the Gateway reports `Programmed`, its HTTPRoute reports `Accepted`, and the LAN response body matches the deployed revision.

## Verify Reconciliation and Rollback

Change the echo response in `apps/echo/echo/app/app.yaml` on the watched branch. Observe the new source and app revisions, then verify the response from the LAN. Revert the Git commit and observe the new revert revision and the original response.

Keep the existing signed Talos PXE and AMT recovery available independently of Kubernetes. Qualify Metal3 on a disposable target before enrolling a Talos node.
