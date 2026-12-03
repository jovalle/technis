# Talos GitOps Bootstrap

Cilium handles Kubernetes IPAM, kube-proxy replacement through KubePrism, and BGP advertisements to UniFi. Envoy Gateway owns HTTP and HTTPS. Only the Envoy Service VIP is advertised, and its source range is limited to the Lab LAN.

## Bootstrap on the Lab Cluster

Use the existing Infisical-backed Kubernetes context. For a CNI cutover, first apply the reviewed Talos machine configuration and suspend the legacy Flannel DaemonSet. Keep direct Talos API access available. Suspend kube-proxy once Cilium is healthy and recreate CoreDNS pods under Cilium.

1. Run `python3 kubernetes/bootstrap/run.py network --context technis`.
2. Review `python3 kubernetes/bootstrap/edge.py plan`. The approved peering nodes, router, routed VIP, LAN ranges, and exact private DNS authority and hostname come from `vault://technis/kubernetes/gateway/network`.
3. Run `python3 kubernetes/bootstrap/run.py flux --context technis --branch BRANCH` against the branch containing this tree. The command provisions the UniFi route filters, private DNS zone, scoped TSIG, and CA inputs before Git reconciliation starts. To reconcile those inputs again on a running cluster, use `python3 kubernetes/bootstrap/edge.py apply --context technis`.
4. Run `python3 kubernetes/bootstrap/probe.py --context technis`. It checks all expected Cilium peers, UniFi’s learned route, the private A record, HTTP redirect, HTTPS trust and response, and a failed connection from a non-Lab source.

## DNS and Certificate Ownership

ExternalDNS manages the opted-in Envoy echo HTTPRoute with an exact A and ownership TXT scope in a dedicated Technitium zone. cert-manager issues its certificate from the private Lab CA. Export only the public CA certificate with `python3 kubernetes/bootstrap/edge.py ca` for clients that need to trust the route. The signing key and TSIG remain in Infisical and their consuming Kubernetes Secrets.

## Recovery

Keep signed Talos PXE and AMT recovery available independently of Kubernetes. A Git revert restores the previous route manifests if needed. The bootstrap refuses to overwrite a different UniFi BGP configuration or take over a DNS zone with other writers.
