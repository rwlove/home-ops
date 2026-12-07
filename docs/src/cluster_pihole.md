# In-cluster Pi-hole

The in-cluster Pi-hole (`kubernetes/apps/network/pihole/`) is a LAN resolver
alongside the one on beast. It serves the LoadBalancer IP `SVC_PIHOLE_ADDR`
(`kubernetes/flux/meta/cluster-config.yaml`), advertised to brain over BGP.

## Topology

- **StatefulSet, 2 replicas**, `podManagementPolicy: Parallel`. Pods are
  independent (no quorum), so the policy only speeds up first creation. A
  rolling update still replaces one pod at a time and waits for Ready.
- **Bare-metal workers only** (worker2/3/4) via `nodeAffinity`, so a VM-host
  outage cannot take it down.
- **Required pod anti-affinity** on `kubernetes.io/hostname`: one replica per
  node. With 3 candidate nodes and 2 replicas, a drained pod always has a free
  node to land on.
- **PodDisruptionBudget `minAvailable: 1`**: a drain cannot evict the second
  replica until the first replacement is Ready.

### Reinstalling or draining the nodes one at a time

1. Check both pods are `Running` and `Ready` (`kubectl -n network get pods -l app.kubernetes.io/name=pihole -o wide`).
2. Drain one node. The pod on it (if any) is evicted and rescheduled onto the
   free third node; the other replica keeps serving throughout.
3. Wait for the rescheduled pod to be Ready before draining the next node. The
   PDB enforces this: the drain blocks (retries) until it is.
4. A rescheduled pod gets a fresh PVC only if its old one was lost. Ceph RBD
   volumes are not node-bound, so a normal reschedule re-attaches the same
   per-pod volume and keeps its gravity.

## Per-pod state

Each pod owns its state, via `volumeClaimTemplates` (`ceph-block`, RWO):

| Mount | Content |
|---|---|
| `/etc/pihole` (1Gi) | gravity DB, FTL query DB, runtime config |
| `/etc/dnsmasq.d` (256Mi) | dnsmasq drop-ins |

Every pod has its own RWO PVC (`config-pihole-0`, `config-pihole-1`, ...), so
there is no shared-volume conflict. Per-instance DNS config is env-driven
(`FTLCONF_*` in the HelmRelease), identical on both pods. Nothing in a PVC is
irreplaceable: gravity is re-synced from beast, and query history is
per-instance statistics only.

## Gravity sync

[nebula-sync](https://github.com/lovelaze/nebula-sync) pushes beast's gravity
(adlists, domain lists, groups, clients) to every replica over the Pi-hole v6
API, and recompiles gravity on each. Because each pod has its own gravity DB,
nebula-sync must reach **each pod**, not a load-balanced Service. A headless
Service (`pihole-headless`) gives each pod a stable name, and the nebula-sync
`REPLICAS` list carries one entry per pod:

```text
http://pihole-0.pihole-headless.network.svc.cluster.local|<pw>,http://pihole-1.pihole-headless.network.svc.cluster.local|<pw>
```

`REPLICAS` lives in the 1Password item `nebula-sync`, field `replicas`. Adding
a third replica means adding a third entry. A new or replaced pod serves with
image-default blocklists until the next sync (daily, 05:30); trigger one by
hand to close that window:

```sh
kubectl -n network create job --from=cronjob/nebula-sync nebula-sync-manual
```

## Load balancing and failover

The `pihole-dns` Service is `externalTrafficPolicy: Local`, which keeps the
client source IP (per-client stats, CNP matching). With Cilium BGP, the LB IP
is advertised **only from nodes that have a Ready local endpoint**. With 2
pods on 2 nodes, 2 nodes advertise it. A node with no Ready pod withdraws the
route, so no traffic is sent to a node that would drop it.

Observed on brain (FRR): `maximum-paths` is not set, so brain installs **one**
best path per prefix. The second replica is therefore a hot standby, not a
load share. Failover behaviour:

| Event | Behaviour |
|---|---|
| Pod deleted, drained or failing readiness | Its node withdraws the route; brain switches to the other node's path. Seconds. |
| Node hard-crashes | No BGP withdraw is sent; brain keeps the dead path until the hold timer expires (FRR default 180 s, no BFD). Clients meanwhile fail over to their second DHCP resolver. |

Clients are handed more than one resolver by DHCP (this one plus beast), so
a client-side retry covers the BGP convergence gap. Enabling ECMP (`maximum-paths`)
or BFD on brain is a brain FRR change and is not part of this app.

## Web UI

The UI (`pihole.<domain>`) goes through a ClusterIP Service, so a browser may
land on either pod. Both share the admin password, but sessions are per pod:
expect an occasional re-login prompt. Use the pod's headless name for a
specific instance.
