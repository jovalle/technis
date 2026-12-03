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

## External Secrets and Infisical

The Flux bootstrap provisions an Infisical project dedicated to Kubernetes and a project-managed machine identity with the Viewer role. The operator uses Universal Auth with 15-minute access tokens. The initial client credentials come from `vault://technis/kubernetes/eso/bootstrap` and are seeded directly into the operator namespace. Flux installs the pinned operator, the namespaced `SecretStore`, and the periodic canary.

To reapply the bootstrap inputs on a running cluster, run `python3 kubernetes/bootstrap/infisical.py apply`. Run `python3 kubernetes/bootstrap/infisical.py probe` to compare the Infisical and Kubernetes canaries in memory. Run `python3 kubernetes/bootstrap/infisical.py rotate` to replace the dedicated Infisical canary and verify the periodic controller updates the same Kubernetes Secret. Both checks report status without printing values.

## Cloudflare Access Tunnel

Flux runs two cloudflared connectors on separate nodes and a dedicated Envoy Gateway on a ClusterIP Service. cert-manager supplies the origin certificate, cloudflared verifies it, and Cilium limits access to the origin proxy and its canary. The existing BGP gateway handles the LAN echo.

1. Run `python3 kubernetes/bootstrap/tunnel.py prepare` to seed the connector token in the Kubernetes Infisical project and apply the namespaced External Secrets credentials. The Flux bootstrap also runs this step.
2. After Flux reconciles, run `python3 kubernetes/bootstrap/tunnel.py publish` to apply the dedicated service-token Access policy, require a matching Access JWT at cloudflared, and publish the exact canary hostname. The hostname uses `k8s-ingress-test` in the active Cloudflare zone that contains the LAN DNS suffix.
3. Run `python3 kubernetes/bootstrap/tunnel.py probe` to verify the unauthenticated request is blocked and the scoped Access service token reaches the Envoy canary. The probe reads its credential from `vault://technis/kubernetes/tunnel/access`.

## Rook Block Storage

Flux installs Rook and the Ceph RBD CSI driver. The Ceph cluster uses explicitly selected NVMe drives on three reviewed hosts. The opt-in `ceph-block` StorageClass uses three replicas across hosts, with a minimum of two copies for I/O.

- Run `python3 kubernetes/bootstrap/storage.py apply` to seed the Flux disk selection from `vault://technis/kubernetes/rook/devices`. Rook provisions the listed whole devices when it reconciles this selection.
- Run `python3 kubernetes/bootstrap/storage.py probe` after reconciliation. It provisions a scratch claim, writes a marker, and remounts the claim on another node to read the marker back. The probe removes its scratch namespace afterward.

## Kopiur Backups on nexus

Flux installs Kopiur and the `nexus` ClusterRepository. Garage stores the encrypted Kopia repository on `data/kopiur` on nexus. A dedicated HTTPS listener allows the Talos node addresses, and Kopiur verifies the private CA. Repository credentials come from Infisical. Namespaces must opt in with the `kopiur.home-operations.com/repository: nexus` label.

1. Run `python3 kubernetes/bootstrap/backup.py prepare`. It configures the dedicated native services on nexus, uses the credential bundle at `vault://technis/kubernetes/backup/s3`, and applies the cluster bootstrap inputs.
2. Run `python3 kubernetes/bootstrap/backup.py probe` after Flux reconciles. The test writes two files to a Rook PVC and stops the writer before its direct backup. It checks for new S3 objects, deletes the source PVC, restores the snapshot to a new namespace, and compares both files by checksum. It retains the snapshot and restored claim for inspection.

## Spegel Image Mirror

Flux installs Spegel on every Talos node. It shares public `registry.k8s.io` content and keeps the upstream registry as a fallback. The pinned chart writes the mirror configuration to `/etc/cri/conf.d/hosts`.

The Talos site configuration in Infisical includes [the CRI customization](bootstrap/spegel.yaml) so Containerd retains the layers that peers need to pull. Apply this Talos configuration before deploying the Flux release on a fresh cluster. On a running cluster, apply it one node at a time because Talos restarts its CRI service when the customization changes.

## Recovery

Keep signed Talos PXE and AMT recovery available independently of Kubernetes. A Git revert restores the previous route manifests if needed. The bootstrap refuses to overwrite a different UniFi BGP configuration or take over a DNS zone with other writers.
