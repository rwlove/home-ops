# Cluster DNS

How in-cluster name resolution works, and why it is configured the way it is.
Source of truth: `kubernetes/apps/kube-system/coredns/app/helmrelease.yaml`.

## Where a pod's resolver config comes from

The kubelet writes each pod's `/etc/resolv.conf`:

| Line | Source |
|---|---|
| `nameserver 10.43.0.10` | kubelet `clusterDNS` (the 10th IP of the service subnet in `init/clusterconfiguration.yaml`) |
| `search <ns>.svc.cluster.local svc.cluster.local cluster.local` | kubelet `clusterDomain` (`dnsDomain` in the same file) |
| `search … <lan domain>` | the node's own `/etc/resolv.conf`, written from the LAN gateway's DHCP leases |
| `options ndots:5` | the Kubernetes default |

The LAN domain stays in pod search paths on purpose: some apps resolve
bare LAN hostnames through it.

## CoreDNS server blocks

CoreDNS answers from three server blocks; the most specific zone wins.

1. **`cluster.local.` + reverse zones**: the `kubernetes` plugin. Missing
   names return NXDOMAIN; a Service's AAAA is NOERROR with no records.
2. **`svc.` / `cluster.` / `pod.`**: names under these made-up top-level
   domains exist only in-cluster. They are answered NXDOMAIN locally, so a
   failed or mistyped cluster name is never forwarded off the cluster.
3. **`.` (everything else)**:
   - **AAAA is answered NOERROR with no records, locally.** The cluster is
     IPv4-only (Cilium `enable-ipv6: false`), so no IPv6 lookup ever leaves
     the cluster.
   - **A is forwarded** to the LAN gateway's DNS (authoritative for the LAN
     zone), with the LAN Pi-hole as a fallback (`policy sequential`). The
     upstreams are explicit, not inherited from each control-plane node's
     DHCP-written `/etc/resolv.conf`.
   - **The fallback covers internet names only.** The Pi-hole answers the
     LAN zone by forwarding back to the gateway, so while the gateway's DNS
     is down, external lookups keep working but LAN names and LAN reverse
     lookups fail. CoreDNS fails over on connection errors and failed health
     checks, not on a SERVFAIL from a gateway that is still reachable.
   - **Stale positive answers win over cached failures.** The cache runs
     `serve_stale` (1h default) with `serve_stale_policy prefer_positive`.
     During an upstream blip, a cached SERVFAIL or NXDOMAIN cannot displace
     the last good answer while that answer is inside the stale window. Block 1
     does not do this, so a deleted Service stops resolving at once.
     CoreDNS SERVFAIL responses stayed at 0 across the change on 2026-12-16.

### Removing a LAN DNS record

Because of `prefer_positive`, a record removed upstream can keep resolving
inside the cluster for up to its TTL plus 1h. The stale window starts when the
TTL expires. Don't count a removal as verified from inside the cluster until
that window has passed. To flush it now, restart CoreDNS: the cache plugin
has no per-name purge.

```sh
kubectl -n kube-system rollout restart deploy/coredns
```

## Where CoreDNS runs

CoreDNS runs on **bare-metal nodes only** (`feature.node.kubernetes.io/virtual-machine: "false"`,
set from the CPUID hypervisor flag by an NFD rule), spread one replica per node.
Cluster DNS timeouts were traced to UDP loss that tracks CPU load on the hypervisor
hosting the VM nodes. All three replicas used to run in those VMs, which could lose
20-40% of their CPU to hypervisor steal. Switch port counters were ruled out as the
main cause.

Bulk Ceph writes cause the same loss on the 1 GbE nodes. On 2026-12-25 the download
client wrote to its 3-copy `ceph-block` scratch volume at about 69 MB/s. Every write
fans out to three OSDs, so every OSD host carried 33 to 80 MB/s, and the 1 GbE ones
dropped packets. The CoreDNS replica on whichever 1 GbE node was busiest took about
two thirds of the cluster's DNS-proxy timeouts: up to about 1,400 an hour, against a
normal 150 to 250. The same OSD load on the 10 GbE node caused almost no timeouts.
The timeouts stopped within an hour of the download finishing.

Moving pods does not fix this, because the replication reaches every OSD host
wherever the writer runs. On 2026-12-25 the download pod moved from a control-plane
node to a worker on the hypervisor's 10 GbE link. It then downloaded faster, the
timeouts rose, and the busiest replica became a different 1 GbE node. The fix is to
keep that scratch I/O off Ceph.

Two placement rules (#17642) still apply. They protect etcd and the replica on the
writer's own node, not the other OSD hosts:

- Every `downloads` StatefulSet requires a node without
  `node-role.kubernetes.io/control-plane`. A writer on a control-plane node also
  slowed etcd (`etcdMemberCommunicationSlow`), and that cleared once it moved.
- CoreDNS prefers (weight 100) a node with no pod labelled
  `app.kubernetes.io/part-of: downloads`. It is soft so the hard one-per-node spread
  can always be met.

To find the replica that is losing packets, count the cilium-agent warnings
`Timeout waiting for response to forwarded proxied DNS lookup` by the CoreDNS pod IP
in the message. A healthy cluster spreads them about evenly across the replicas.

## Why `ndots` is not tuned

With `ndots:5`, a name with fewer than 5 dots is tried with every search
suffix before being tried as written. A full name such as
`x.ns.svc.cluster.local` (4 dots) therefore costs several NXDOMAIN lookups
first. Lowering `ndots` would remove those, but **five namespaces (`ai`,
`media`, `network`, `storage`, `tools`) are real internet top-level domains**.
With `ndots:2`, a relative name like `<pod>.<svc>.media` would be asked of
the internet *before* the cluster, and a registered internet name would win.

Instead:

- **In-cluster names in config carry a trailing dot** where the hostname is
  only used to connect (database, Redis, SMTP and MQTT hosts), so they are
  queried exactly once. Not for `http(s)://` URLs: the dot would end up in
  the `Host` header, the TLS server name and S3 request signing.
- **Per-workload `ndots:3` where the misses come from 3-4 dot names.** A name
  with 3 or more dots (`x.ns.svc.cluster.local`, `a.rtmp.youtube.com`) is then
  tried as written first. Names with fewer than 3 dots, including the
  `<pod>.<svc>.media` form above, expand exactly as before, so the real-TLD
  namespaces stay safe. It does nothing for 1-2 dot names such as
  `api.github.com`; those need a trailing dot or a lower `ndots`. Set on
  `memory-mcp`, `home-assistant`, `birdcam-youtube`, `blackbox-exporter`,
  `vector-aggregator` and `immich-pet-tagger` (the top sources of 4-dot
  search-suffix misses, 2026-12-13 and 2026-12-14); `frigate` runs `ndots:2` for its
  own reason. `loki` (chart value `loki.dnsConfig`) and `kagent-controller`
  (a HelmRelease postRenderer: the chart has no `dnsConfig` value) follow, from
  the 2026-12-18 re-measure. They still pay for names with fewer than 3 dots:
  Loki's S3 endpoint (`<svc>.<ns>.svc`, from a Rook-generated ConfigMap), the
  kagent controller's `idp`/`api`/`atenet-router.ate-system.svc` (chart-default
  substrate names, mTLS-verified) and `mcp.<domain>`.
- **Operator-built pods get `ndots:3` at admission.** The mcp-gateway broker
  dials every backend as `<svc>.<ns>.svc.cluster.local`, but its Deployment is
  built by the mcp-gateway controller (no `dnsConfig` field in the CRD or the
  chart, and the controller reconciles the Deployment itself), so Git cannot
  set it. A `MutatingAdmissionPolicy` (`mcp-gateway-broker-ndots`, in
  `kubernetes/apps/mcp-system/mcp-gateway/app/`) adds
  `dnsConfig.options: ndots=3` to the broker pod at creation. It mutates the
  Pod, not the Deployment, so the controller sees an unchanged template. It
  applies only when the broker pod is (re)created, and it is a no-op if
  `dnsConfig` is already set. A trailing dot on the backend host is not an
  option here: the controller builds the URL from the HTTPRoute `backendRef`
  (a bare Service name), so there is nowhere to put one.
- **CNPG instance pods get `ndots:3` at admission too.** The `Cluster` CRD has
  no `dnsConfig` or pod-template field, and the operator builds the pods.
  They dial the Barman object store and (replicas) the primary as 4-dot
  names. A `MutatingAdmissionPolicy` (`cnpg-instance-ndots`, in
  `kubernetes/apps/databases/cloudnative-pg/app/`) adds `ndots=3` to pods
  labelled `cnpg.io/podRole: instance` in `databases`, merging with any
  existing `dnsConfig` and skipping a pod that already sets `ndots`. It
  applies only when an instance pod is (re)created, and `failurePolicy:
  Ignore` means a policy fault admits the pod unmutated. To undo it, delete
  the binding; existing pods keep their setting until recreated. Confirmed
  on 82 of 82 instance pods across the CNPG clusters in `databases` on
  2026-12-16 (after the rollout below).
- **The extra search-suffix lookups for external names** are answered
  inside the cluster or the LAN, never by the internet.
- **If you change a host in an app UI to the dotted form**, also change any
  setting keyed on that exact host string. Example: a media library
  manager's Remote Path Mapping must match its download client's host text,
  or imports stall.

## Rolling `ndots:3` onto CNPG instance pods

The admission policy only mutates pods at creation, so existing instance
pods need recycling once. `kubectl cnpg restart <cluster>` is not reliable
for this: on one cluster it recycled a single pod and then stopped (the
Cluster's restart annotation was gone afterwards, probably removed by Flux
drift correction; tracked separately). Recycle explicitly, one cluster at a
time:

1. Wait until the cluster is `Cluster in healthy state` with every instance
   ready.
2. Delete each replica pod lacking `ndots:3`, one at a time, waiting for
   healthy and all-ready between deletes.
3. `kubectl cnpg promote <cluster> <updated-replica>`, wait for healthy.
4. Delete the old primary pod and wait for healthy.
5. Gate before moving on: every instance pod has `ndots:3`, `Working WAL
   archiving: OK` and `WALs waiting to be archived: 0` in `kubectl cnpg
   status`, and replicas show `streaming`. Stop at the first cluster that
   fails a gate.

Do a low-value multi-instance cluster first, and the clusters behind
user-facing apps last (only if they have two or more instances, so it is a
switchover rather than an outage). A pod delete is safe: the operator
recreates the pod on its existing volumes.

Measure it with the garage-suffix misses, not the raw `ips_returned="0"`
count. Every instance pod also shows about 120 per hour of empty answers
for its own valid `-rw` service name, which `ndots` does not change:

```promql
sum(rate(hubble_dns_queries_total{source_namespace="databases",
  source_pod=~"postgres-.*-[0-9]+",ips_returned="0",
  query=~"garage\\.storage\\.svc\\.cluster\\.local\\..+"}[1h])) * 3600
```

Baseline before the rollout: about 3,358 per hour (28 primaries archiving
to the object store, each retrying the name through the search path). Final
1h number after the rollout (2026-12-16, 15:16-16:16 ET): 0 per hour, from
3,350 per hour on the same query just before. The primaries still resolve
the full name directly (about 815 successful lookups per hour), so backups
are unaffected.

## Finding which workloads cause extra lookups

`hubble_dns_queries_total` (Cilium Hubble metrics) carries the query name,
`source_namespace`, `source_pod` and `ips_returned`. It covers A queries
from pods whose traffic passes through the Cilium DNS proxy. A search-suffix
miss is a query that returned no IPs and ends in a search suffix:

```promql
topk(15, sum by (source_namespace, workload) (
  label_replace(
    rate(hubble_dns_queries_total{ips_returned="0",
      query=~".+\\..+\\.(svc\\.cluster\\.local|cluster\\.local|<lan-domain>)\\."}[1h]),
    "workload", "$1", "source_pod", "(.+?)(-[a-z0-9]{8,10})?(-[a-z0-9]{5}|-[0-9]+)?$")
) * 3600)
```

Cluster-wide context:

- `sum(increase(coredns_dns_responses_total{rcode="NXDOMAIN"}[1h]))`: all
  NXDOMAIN answers.
- `sum(increase(coredns_proxy_request_duration_seconds_count[1h]))`: queries
  CoreDNS forwarded off the cluster.
- `sum(increase(cilium_proxy_upstream_reply_seconds_count{protocol_l7="dns",error="timeout",scope="processingTime"}[1h]))`:
  DNS-proxy timeouts, which cause the 5 s client stalls. Keep the `scope`
  matcher: the metric repeats every query under 10 `scope` values, so a sum
  without it counts each timeout 10 times.

`CiliumDNSProxyTimeoutBurst` (warning, email) fires when that scoped hourly
increase stays above 1000 for 10m (bursts on 12-08/09, 12-13 and 12-16 ran
1.5-2.7k/h; a normal hour is 30-250, the last four days peaked at 505). The
CoreDNS forward-health metrics were replayed against those bursts and did not
separate them: `coredns_proxy_healthcheck_failures_total` moved in 3 of 7 burst
hours and also on ordinary hours, and the forward p99 stayed at 0.21-0.24 s.

To see the actual names, run
`hubble observe --protocol dns --type l7 --since 10m -o json` in each
`cilium-agent` pod and group the NXDOMAIN responses by destination pod.
