# Observability Runbook

Day-2 operator reference for the observability stack: Prometheus +
Alertmanager (`kube-prometheus-stack`), Grafana, Loki, Tempo, Vector,
the OpenTelemetry Collector, and `kube-state-metrics`. Covers scrape
authoring, alert routing/silencing, log and trace lookup, and the
common failure shapes for each. Manifests live under
`kubernetes/apps/observability/`.

For general pod/Flux/Ceph/Longhorn triage see [`debugging.md`](debugging.md).
For the MCP fleet's own metrics see [`mcp_observability.md`](mcp_observability.md).
For named recurring failure modes with a documented root cause see
[`failure_mode_runbooks.md`](failure_mode_runbooks.md).

## Stack map

| Component | Role | Manifests |
|---|---|---|
| `kube-prometheus-stack` | Prometheus, Alertmanager, the Prometheus Operator CRDs | `kubernetes/apps/observability/kube-prometheus-stack/` |
| Grafana | Dashboards, datasource-backed queries | `kubernetes/apps/observability/grafana/` |
| Loki | Log storage (Monolithic mode, Garage S3 backend) | `kubernetes/apps/observability/loki/` |
| Tempo | Trace storage (single-binary, `ceph-block` local backend) | `kubernetes/apps/observability/tempo/` |
| Vector (agent + aggregator) | Log shipping: node → aggregator → Loki | `kubernetes/apps/observability/vector/` |
| OpenTelemetry Collector | OTLP trace ingestion → Tempo; Claude Code client metrics → Prometheus (see below) | `kubernetes/apps/observability/opentelemetry-collector/` |
| `kube-state-metrics` | Cluster object-state metrics (pods, deployments, PVCs, …) | `kubernetes/apps/observability/kube-state-metrics/` |
| `silence-operator` | GitOps-managed Alertmanager silences | `kubernetes/apps/observability/silence-operator/` |
| `blackbox-exporter` | ICMP / TCP / HTTP / custom-module probes | `kubernetes/apps/observability/exporters/blackbox-exporter/` |
| `gatus` | Headless domain registration expiry prober (RDAP, WHOIS fallback); no UI | `kubernetes/apps/observability/exporters/gatus/` |
| KEDA | Scales opted-in apps to 0 while their NFS server is down (see [zeroscaler.md](zeroscaler.md)) | `kubernetes/apps/observability/keda/` |

Retention and durability, for reference when triaging "why is this data
gone":

| Store | Retention | Backend |
|---|---|---|
| Prometheus | 14d or 100GB, whichever hits first | local `ceph-block` PVC |
| Loki | 30d (`retention_period: 30d`) | Garage S3 (`loki-chunks-v1` bucket) |
| Tempo | 14d (`336h`) | local `ceph-block` PVC |

Prometheus retention shrinking or Loki retention shrinking are both
**propose-only** changes per the observability prime directive — they
remove the historical baseline an in-flight investigation needs. Don't
drop either without a documented reason and a rollback path.

## Scrape config authoring

Four CRDs cover scrape target discovery; pick based on what's being
scraped, not habit:

| CRD | Use for |
|---|---|
| `ServiceMonitor` | A Service backed by pods exposing `/metrics` |
| `PodMonitor` | Pods with no fronting Service (or you need pod-level labels) |
| `Probe` | Blackbox-style checks — ICMP reachability, HTTP 2xx, TCP connect, or a custom blackbox module hitting an app endpoint |
| `ScrapeConfig` | Static or file-based targets outside the pod/service model (e.g. bare-metal exporters) |

The HelmRelease sets `podMonitorSelectorNilUsesHelmValues: false`,
`probeSelectorNilUsesHelmValues: false`, `scrapeConfigSelectorNilUsesHelmValues: false`,
and `serviceMonitorSelectorNilUsesHelmValues: false` — Prometheus picks
up **every** CR of these kinds cluster-wide, no label-matching dance
required. A new CR anywhere in the tree is scraped automatically once
Flux reconciles it; you don't need to touch the `kube-prometheus-stack`
HelmRelease itself to add a target.

### ServiceMonitor example

```yaml
---
# yaml-language-server: $schema=https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/monitoring.coreos.com/servicemonitor_v1.json
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: <app>
  labels:
    app.kubernetes.io/name: <app>
spec:
  selector:
    matchLabels:
      app.kubernetes.io/name: <app>
  endpoints:
    - port: http
      path: /metrics
      interval: 30s
      scrapeTimeout: 10s
```

`selector` matches the **Service's** labels, not the pod's — a
ServiceMonitor with a selector that matches nothing produces zero
targets with no error anywhere. That's the single most common cause of
"I added a ServiceMonitor and Grafana still shows no data."

### Probe example (blackbox)

```yaml
---
# yaml-language-server: $schema=https://k8s-schemas.home-operations.com/monitoring.coreos.com/probe_v1.json
apiVersion: monitoring.coreos.com/v1
kind: Probe
metadata:
  name: <target-group>
spec:
  interval: 2m
  module: icmp   # or http_2xx, tcp_connect, or a custom module (see blackbox-exporter helmrelease.yaml)
  prober:
    url: blackbox-exporter.observability.svc.cluster.local:9115
  targets:
    staticConfig:
      static:
        - <hostname-or-url>
```

Pair `interval` with any downstream `for:` clause deliberately — a
15m-`for:` alert gains nothing from a 30s probe interval, and a too-slow
interval delays detection past what the alert's `for:` assumes. See
`kubernetes/apps/observability/exporters/blackbox-exporter/app/probes.yaml`
for the live pairing conventions (interval vs `scrapeTimeout` vs the
alert's `for:`), including the "devices" / "devices-sleepy" split for
targets with legitimate radio/power-save downtime, and the
"devices-esphome" probe, which checks ESPHome devices on the native API
port (6053) because ESP32s drop ICMP while healthy. It uses the
`esphome_api` module, not a bare TCP connect: an ESP32's network stack
completes the TCP handshake even when the ESPHome loop is wedged, so
`tcp_connect` stayed green for two days while a Bluetooth proxy had stopped
feeding Home Assistant. The module sends a deliberately bad frame header
and requires the device's encrypted-API reject frame back (22 bytes,
`\x01\x00\x13\x01Bad indicator byte`), so the API task itself has to
answer. A plaintext-API device does not send that frame and needs its own
module. If an ESPHome release changes the reject text, every target fails
at once: re-capture the bytes. Also covered here is
the "devices-http" probe, which checks low-traffic devices (the weather
gateway) over their local HTTP API with a 75s budget, because a cold
neighbor entry (missed ARP broadcasts in WiFi power-save) makes
blackbox's single-packet ICMP probe time out on nearly every scrape.

### ScrapeConfig example (static, non-k8s target)

```yaml
---
# yaml-language-server: $schema=https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/monitoring.coreos.com/scrapeconfig_v1alpha1.json
apiVersion: monitoring.coreos.com/v1alpha1
kind: ScrapeConfig
metadata:
  name: <target>
spec:
  staticConfigs:
    - targets: ["<host>:<port>"]
      labels:
        job: <target>
  metricsPath: /metrics
```

See `kubernetes/apps/observability/kube-prometheus-stack/addons/scrapeconfigs/`
for live examples (bare-metal node-exporter and smartctl-exporter on hosts
outside the kubelet's reach, an SMTP relay, Home Assistant). The
bare-metal exporters are installed by the `hw-exporters` role in the
ansible repo. Each static job is relabeled to its in-cluster job name, so
the existing rules (`NodeExporterTargetDown`, `SmartDevice*`,
`SmartctlExporterTargetDown`) cover those hosts too. A new off-cluster
port also needs an egress entry in
`kube-prometheus-stack/app/cnp-allow.yaml`.

### Why isn't my target being scraped?

```sh
# List every discovered target and its health
kubectl -n observability port-forward svc/kube-prometheus-stack-prometheus 9090:9090
# then browse http://localhost:9090/targets, or:
prom_execute_query 'up{job="<job>"}'
```

Triage order:

1. **Does the ServiceMonitor/PodMonitor selector actually match the
   Service/pod labels?**

   ```sh
   kubectl -n <ns> get servicemonitor <name> -o jsonpath='{.spec.selector.matchLabels}'
   kubectl -n <ns> get svc <svc> --show-labels
   ```

   A mismatch here means the target never appears in Prometheus at
   all — not "down," just absent. `prom_execute_query 'up{job=~".*<app>.*"}'`
   returning nothing (not `0`, nothing) is the signature.

2. **Is the CR's namespace covered by `namespaceSelector`?** Most
   ServiceMonitors in this repo omit `namespaceSelector` (defaults to
   same-namespace), which is correct for co-located metrics.

3. **Does the target respond on the declared port/path?**

   ```sh
   kubectl -n <ns> exec <pod> -- wget -qO- http://localhost:<port>/metrics | head
   ```

   If this 404s or connects but returns HTML, the `path` in the
   ServiceMonitor is wrong or the app doesn't expose metrics on that
   port.

4. **CNP egress from Prometheus, or ingress on the target?** Prometheus
   scrapes cross a `CiliumNetworkPolicy` boundary for every namespace it
   reaches into. If the target namespace has a default-deny ingress
   policy, it needs an explicit allow for the Prometheus pod — see
   `kubernetes/apps/observability/kube-prometheus-stack/app/cnp-allow.yaml`
   for the egress side and any target app's own `cnp-allow.yaml` for the
   matching ingress. A missing ingress-side allow is a **silent** drop —
   `up == 0`, not a Cilium-visible policy-deny in the target's own
   metrics (the packet never reaches the app).

5. **`up{job="..."} == 0` with a real connection failure** (target
   discovered, scrape fails). Check the target pod is `Running`+`Ready`
   and its own logs for a crash or panic under load.

## Alert routing

The root receiver is `pushover`, and routing is primarily by
**alertname** — see
`kubernetes/apps/observability/kube-prometheus-stack/app/alertmanagerconfig.yaml`.
Three alertnames route to a `null` receiver (`Watchdog`, `InfoInhibitor`,
and `KubePodPendingBrief` — deliberately Grafana-only, see the comment
in that file for why an `inhibitRule` can't do this instead). Four
other routes sit above the `pushover` fallthrough:

- **`agent-bridge`** (`continue: true`) — any `severity: critical` alert
  is *also* fanned to the in-cluster kagent observability-operator via
  the `alert-agent-bridge` webhook for root-cause enrichment. `continue`
  keeps evaluation going so the raw page still reaches `pushover` exactly
  as before — enrichment is additive, not a replacement. **Once per alert
  per day**: the bridge enriches each alert (by AlertManager fingerprint)
  at most once per 24 hours (`ENRICH_COOLDOWN_SECONDS`, `0` turns it off).
  The 6-hour repeat of a still-firing alert and each re-fire of a flapping
  one still page, but they don't each send a new email. The alert is
  claimed when its run starts, so a `NOISE` verdict also holds for the day.
  The cooldown lives in memory, so a bridge restart forgets it. The enrichment
  email is suppressed (log-only) unless some alert in the group is
  still firing at send time. The bridge waits 60s, then requires both
  that the rule's own expression still matches and that `ALERTS` still
  shows it `firing`, so an alert that resolved, or resolved and went
  back to pending, never gets a stale note. The agent's reply also
  opens with `VERDICT: ACTIONABLE`, `VERDICT: TRANSIENT` or
  `VERDICT: NOISE` (up to two lines of preamble before it are tolerated
  and dropped). A `NOISE` reply is not emailed, and a reply with no
  verdict line is sent unchanged (fail-open). A `TRANSIENT` reply (a
  rollout, restart or brief blip the agent expects to clear) is held for
  15 minutes (`TRANSIENT_WAIT_SECONDS`) and re-checked the same way. It
  is emailed, prefixed `Still firing after 15 min`, only if the alert is
  still firing; if more than 16 notes are already held, or the wait is
  0, it is sent at once. A held note is lost if the bridge pod restarts. This keeps all-clear and "no action needed"
  notes out of the inbox. **Node maintenance**: when the alerted pod (or,
  for a probe alert, the pods behind its `<svc>.<ns>.svc` target) ran on a
  node that was cordoned or rebooted in the last 2 hours, the bridge puts
  that in the agent's prompt and prefixes the email `NODE MAINTENANCE`. A
  cordoned node means a planned drain, so the note is held like `TRANSIENT`
  whatever the verdict. A reboot with no cordon may be unplanned, so it is
  sent at once. A third send-gate covers **device-plugin
  resources**: a Pending pod whose scheduler message says
  `Insufficient <domain/resource>` (or a pod failing admission with
  `no healthy devices`) is blocked on that resource's node *allocatable*,
  not on labels or taints. The bridge pre-gathers Pending pods whose extended
  resource has lost allocatable (per-node values, 7-day peak, device-plugin
  pod state) into the agent's prompt, and any reply that cites such a failure
  without stating the allocatable is prefixed `INCOMPLETE DIAGNOSIS` with the
  live per-node numbers attached (fail-open: a Prometheus or gate error sends
  the agent's text unchanged). The same rule is in the observability-operator
  system prompt. Runbook:
  [Pending pod blocked on an extended resource](failure_mode_runbooks.md#pending-pod-blocked-on-an-extended-resource-device-plugin-not-advertising).
  A fourth send-gate covers **OOM limit bumps**: for an OOM or memory alert
  the bridge pre-gathers the numbers that show a bigger limit would not help
  (process RSS far below the limit while page cache fills the cgroup, a
  steady working-set climb that each kill resets, an image change in the last
  7 days). Any reply that still advises raising the memory limit is prefixed
  `LIMIT BUMP UNLIKELY TO FIX` with those findings (fail-open).
- **`email`** — a small, explicit set of `alertname`s (a `=~` regex:
  the Windmill watchdog warnings, `NodeXfsShutdown`,
  `CPUThrottlingHigh`, `LokiRequestLatency`, and `ContainerMemoryNearLimit`)
  routes to the `email` receiver *instead of* `pushover`, to de-noise the pager.

Everything not caught above falls through to `pushover` and pages. If
you want an alert to page, no label change is needed; to silence one, add
an explicit `null`-receiver route by alertname.

The one severity-aware behavior is an `inhibitRule`: a firing
`critical` suppresses a `warning` sharing the same `alertname` +
`namespace`. This is the flood/mute tradeoff already made in this
config — it exists to stop a critical+warning pair on the same
condition from double-paging, not to hide unrelated warnings.

Two more `inhibitRule`s key off `InternetUnavailable` (both public-resolver
probes in `blackbox-exporter` failing for 2m). While it fires they suppress
only the WAN-outage fan-out: `FluxReconciliationFailure` for the source kinds
(`GitRepository`, `OCIRepository`, `HelmRepository`), and the image-pull alerts
`KubeContainerWaiting` and `KubePodStuckPending`. Nothing else is muted, and
`InternetUnavailable` itself still notifies. If those alerts are missing during
an outage, check `InternetUnavailable` first; if it is firing and the link is
actually up, the `internet` Probe is failing (look for Hubble drops from
`blackbox-exporter` to `1.1.1.1` and `9.9.9.9` on 53/TCP). Inhibited alerts
return when it clears, if their condition still holds.

The Flux notification `Alert` (`kubernetes/components/alerts/alertmanager`)
drops events matching its `exclusionList`: transient source-fetch network
errors (DNS lookup, dial timeout, 5xx, TLS handshake timeout, i/o timeout,
network unreachable). A persistent failure still alerts from the Flux metrics
(`FluxReconciliationFailure`, `FluxHelmReleaseStalled`), so a pattern there
never hides a stuck object, only the first-retry event.

```sh
# Current Alertmanager routing state
kubectl -n observability port-forward svc/kube-prometheus-stack-alertmanager 9093:9093
# then browse http://localhost:9093, or query via Prometheus:
prom_execute_query 'ALERTS{alertstate="firing"}'

# Which receiver would a given alert route to (dry-run, no state change)
# — use the Alertmanager UI's routing tree view, not a live send.
```

### Adding a new alerting rule

Minimum shape for a new alert:

```yaml
---
# yaml-language-server: $schema=https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/monitoring.coreos.com/prometheusrule_v1.json
apiVersion: monitoring.coreos.com/v1
kind: PrometheusRule
metadata:
  name: <app>-rules
spec:
  groups:
    - name: <app>.rules
      rules:
        - alert: <AppSomethingWrong>
          expr: <promql> > <threshold>
          for: 5m
          labels:
            severity: warning   # or critical
          annotations:
            summary: <one-line, includes {{ $labels.* }} for context>
            description: <what it means, what to check first>
```

Rules for the `for:` clause:

- **Never ship `for: 0m` (or omit `for:`) on a metric that can
  transient** — pod restart, brief network blip, a scrape miss. That's
  the textbook flap generator: it fires and clears within the scrape
  interval and trains the recipient to swipe the Pushover notification
  away without reading it.
- **5m is the floor** for anything keyed on pod/target state
  (`up == 0`, `kube_pod_status_phase`). This repo's own rules land
  between 2m (things that resolve fast on their own, kept as
  `warning`) and 30m (steal, CPU load — things that need to be
  sustained to matter). See `kubernetes/apps/observability/kube-prometheus-stack/addons/alerts/node-exporter.yaml`
  for the reference set.
- **Target-down alerts use `absent(up{job=~"..."} == 1)` or
  `up{job="..."} == 0`**, `for: 5m`–`15m` depending on how tolerant the
  target is of restarts. See
  `kubernetes/apps/observability/exporters/omada-exporter/app/prometheusrule.yaml`
  and `kubernetes/apps/observability/exporters/snmp-exporter/app/apc-ups/prometheusrule.yaml`
  for two live examples, including the comment threads on *why* a
  target-specific rule was added on top of the generic upstream
  `TargetDown` alert (faster, named detection vs. a 22-hour-unnoticed
  generic page).
- **Route new critical alerts to `pushover` by doing nothing** — that's
  the default receiver. Only touch `alertmanagerconfig.yaml` if you
  need to *suppress* an alertname, and that's a propose-only change
  (see below).

### Silences vs. suppression routes — pick the narrower tool

Two ways to make an alert stop paging, with very different blast radius:

| Need | Tool | Scope | Reversal |
|---|---|---|---|
| "This alert is expected noise for a specific target, permanently" (e.g. one known-bursty NVMe device, one specific OSD) | A `Silence` CR via `silence-operator` | One alertname + specific label matchers | Delete the `Silence` CR |
| "I'm doing maintenance for the next N hours" | A `Silence` CR with a defined end, OR (if the operator isn't present) `amtool silence add` directly against Alertmanager | Time-bounded, scoped to the maintenance | Silence expires on its own |
| "This whole class of alert should never page" | Route change in `alertmanagerconfig.yaml` | Every instance of that alertname, forever, cluster-wide | Requires restoring the AlertmanagerConfig — **propose-only** |

`silence-operator` reconciles `Silence` CRs (`observability.giantswarm.io/v1alpha2`)
into Alertmanager every hour (`interval: 1h` on its HelmRelease) — a
CR you commit doesn't take effect instantly; force it if you need it
live now:

```sh
kubectl -n observability rollout restart deployment silence-operator
```

Example — narrow, permanent silence for one specific noisy label
combination (see `kubernetes/apps/observability/silence-operator/silences/ceph-pool-growth.yaml`
for the live version):

```yaml
---
# yaml-language-server: $schema=https://k8s-schemas.home-operations.com/observability.giantswarm.io/silence_v1alpha2.json
apiVersion: observability.giantswarm.io/v1alpha2
kind: Silence
metadata:
  name: <descriptive-name>
spec:
  matchers:
    - name: alertname
      value: <AlertName>
    - name: <label>
      value: "<specific-value>"
```

**A `Silence` CR with no time bound is a standing exception, not a
maintenance window.** The `silence-operator` silences in this repo
(`kubernetes/apps/observability/silence-operator/silences/`) are all
of the first kind above — permanent, narrow, one label-set — not
maintenance windows. For an actual maintenance window, set a real
start/end and remove the CR (or let it lapse) when the window closes;
don't leave a "while we figure it out" silence in the tree with no
expiry — that's exactly the kind of change this repo's observability
persona treats as propose-only if it's broader or longer than the
actual work.

Permanent silences outlive the things they were written for. The
`silence-targets` check (`tools/lint-silence-targets.py`, pre-commit and
CI) fails when a `Silence` CR's `persistentvolumeclaim` matcher names a
PVC that no manifest in `kubernetes/` defines, so a PVC that is renamed
or removed takes its silence entry with it in the same PR.

### "Is this alert flapping, or did I bury a real one?"

Symptoms and how to tell them apart:

- **Flapping**: the same alertname fires and resolves repeatedly within
  a short window, each cycle shorter than a human reasonably reacts to.
  Confirm with:

  ```promql
  changes(ALERTS_FOR_STATE{alertname="<Name>"}[1h])
  ```

  A high change-count with a short mean time-firing is flap. The fix is
  almost always a longer `for:` clause or a threshold that better
  separates signal from noise — not suppression. Suppressing a flapping
  alert without fixing the underlying `for:`/threshold just delays the
  same problem to the next person who forgets it's silenced.
- **Buried**: an alert is *not* flapping — it fired once, stayed firing,
  and nobody saw it, because a `null` route, an overly broad
  `inhibitRule`, or a stale silence swallowed it. Confirm with:

  ```promql
  ALERTS{alertstate="firing"}
  ```

  cross-referenced against what actually reached Pushover. If
  `ALERTS` shows firing but Pushover has nothing, walk the routing tree
  (`alertmanagerconfig.yaml` routes, then any active `Silence` CRs) —
  don't assume it's a delivery failure until routing is ruled out.

  ```sh
  # Silence CRs (also via the kubectl MCP: kubectl_kubectl_get,
  # resource_type silences.observability.giantswarm.io)
  kubectl get silences.observability.giantswarm.io -A
  # or what Alertmanager actually holds, including hand-made silences:
  kubectl -n observability exec alertmanager-kube-prometheus-stack-0 -c alertmanager -- \
    amtool --alertmanager.url=http://localhost:9093 silence query
  ```

The prime directive for this stack cuts one way on this dichotomy:
never trade a buried-alert risk for a flap-reduction win without
naming the tradeoff first. A `for:` clause bump that's too aggressive
(say, 30m on something that matters within 5m) trades flap-reduction
for muting a real incident — check what the alert is actually
protecting against before lengthening its `for:`.

## Loki (logs)

Log path: node-level `vector` agents (DaemonSet) tail container logs
→ ship to the `vector` aggregator (`vector-aggregator-app` Service,
`:6000`) → aggregator writes to Loki over the `loki` HTTP sink
(`:3100`). See `kubernetes/apps/observability/vector/agent/resources/vector.yaml`
and `.../vector/aggregator/resources/vector.yaml` for the full
source/transform/sink pipeline, including the one active
transform (a filter that drops a known-benign readiness-probe log line
at the aggregator rather than weakening the probe itself — a good
template for handling other single-line log noise).

Loki indexed labels (from the aggregator's `loki_kubernetes` sink):
`app`, `namespace`, `node`. Everything else lives in the log line body
— query it with LogQL's line filters or `| json` / `| logfmt` parsing,
not as a label (Loki's cardinality model punishes high-cardinality
labels hard).

```logql
# Recent logs for an app, tailed
{app="<app>"} |= ""

# Errors only, last hour
{namespace="<ns>", app="<app>"} |~ "(?i)error|panic|fatal"

# Rate of log lines per app, for spotting a noisy or silent app
sum by (app) (rate({namespace="<ns>"}[5m]))
```

Query via the Grafana Explore view (Loki datasource) or `logcli`
against `http://loki.observability.svc.cluster.local:3100` from inside
the cluster.

### Kubernetes Events (persisted history)

The API server keeps Events for about an hour, so `kubectl get events`
cannot answer "what happened to that pod last night". The OpenTelemetry
Collector (`kubernetes/apps/observability/opentelemetry-collector/`) runs
the `k8s_events` receiver on its single replica and writes **Warning**
events to Loki over OTLP (`http://loki.observability.svc.cluster.local:3100/otlp`),
so they share Loki's 30d retention. Normal events (Pulled / Created /
Started / Scheduled churn, about 12x the Warning volume) are dropped on
purpose.

Index labels are only `service_name="kubernetes-events"` and
`k8s_namespace_name` (cluster-scoped events such as Node have no namespace
label). Reason, kind, object name, node, event UID and count are structured
metadata: filter them with a pipeline stage, not a selector. The log line is
`<Kind>/<object>: <message>`.

```logql
# Everything in a namespace, last 24h (set the Grafana range)
{service_name="kubernetes-events", k8s_namespace_name="<ns>"}

# One failure class cluster-wide
{service_name="kubernetes-events"} | k8s_event_reason="FailedMount"
{service_name="kubernetes-events"} | k8s_event_reason=~"OOMKilling|Evicted|BackOff"

# One object (pod name is in the line and in metadata)
{service_name="kubernetes-events"} |= "<pod-name>"

# Warning volume per reason, for spotting a new failure class
sum by (k8s_event_reason) (count_over_time({service_name="kubernetes-events"} | k8s_event_reason != "" [1h]))
```

Notes: `k8s.event.count` is the running total for a recurring event; to avoid
volume, repeat updates for one event are throttled to one per 5 minutes
(`dedup_interval`), so the count on the line can lag the live Event. The
record timestamp is the event's own time, so a collector restart replays
recent events as identical lines that Loki de-duplicates. Live, unfiltered
watching (including Normal events) is still `tools/events.sh`.

### Credentials in metric labels

`MetricLabelCarriesCredentialPattern` (`warning`, `for: 15m`, evaluated
every 5m; `kube-prometheus-stack/app/prometheusrule-metric-label-credentials.yaml`,
unit-tested by the sibling `.test.yaml`) is the regression guard for #17658,
where Frigate's per-process series put RTSP credentials in the `name` /
`process` labels. It counts, per job, series whose `name`, `process`,
`cmdline` or `groupname` label contains `rtsp(s)://` or a `user:pass@`
userinfo. Each selector is a label-index lookup (~1 ms on ~700k series);
never replace it with a `{__name__=~".+"}` scan (~1 s).

The alert carries only the job and the label name. **Count only: never
query or display the matching label values** (Grafana Explore, the
Prometheus UI, `by (name)`); they may hold live credentials. To investigate,
use `count by (job, __name__) ({<label>=~"<pattern>"})`, then fix the scrape
with `metricRelabelings` (`drop` the series, or `labeldrop` the label, as in
the Frigate ServiceMonitor) and rotate the credential if it was real. The
alert clears about 5m after the series go stale.

### Loki ingestion stalled

```sh
kubectl -n observability get pods -l app.kubernetes.io/name=loki
kubectl -n observability logs -l app.kubernetes.io/name=loki --tail=200
```

Loki ships its own alerting rules (`kubernetes/apps/observability/loki/app/prometheus-rule.yaml`):
`LokiRequestErrors` (>10% 5xx over 5m, `for: 15m`), `LokiRequestPanics`
(any panic, no `for:` — a panic is never transient-noise), and
`LokiRequestLatency` (p99 >1s, `for: 15m`, excludes tail routes;
`warning`, routed to email rather than Pushover, because slow pushes are
retried and recover on their own).

Those only see Loki's own request path. A broken shipping hop upstream
of Loki is silent to them: a scheme-less Vector sink address dropped
every pod log for 15+ days with no alert (#16134). Four rules in
`kube-prometheus-stack/app/prometheusrule-vector-log-ingestion.yaml`
(unit-tested by the sibling `.test.yaml`) cover the pipeline:

| Alert | Fires when | Severity |
|---|---|---|
| `VectorSinkErrors` | a vector-agent sink reports component errors for 10m | warning |
| `VectorAgentSinkStalled` | one agent's `kubernetes` sink delivers <0.1 events/s for 15m (every agent normally ships >1.6/s; this catches both dropped sends and a blocked sink back-pressuring its source) | warning |
| `LokiIngestStalled` | Loki receives <10 lines/s for 15m (normal floor ~266/s), or the metric is absent; the only view of the aggregator → Loki hop, which is not scraped | critical |
| `VectorPodRestarted` | a vector-agent or vector-aggregator container restarted (`increase(kube_pod_container_status_restarts_total[30m]) > 0` for 10m); keys on the counter, not the terminated reason, so reboot-lost kills (`ContainerStatusUnknown`) are caught. Routed to email | warning |
| `MediacorrectorLogFilterNotDropping` | the mediacorrector Job is active and the aggregator's `drop_mediacorrector` filter has discarded nothing for 90m (`vector_component_discarded_events_total`, scraped from the aggregator's `:9598` by the `vector-aggregator` PodMonitor); its log lines may be reaching Loki. Inspect by count only. Routed to email | warning |

If none of those are firing but Grafana shows no log data:

1. Check the aggregator is actually receiving from agents — the agent
   sink is a `vector`-native TCP sink to `vector-aggregator-app:6000`,
   not HTTP; a `CiliumNetworkPolicy` gap here fails silently the same
   way a Prometheus scrape gap does.
2. Check `configmap.reloader.stakater.com/reload` annotations reloaded
   after any bucket-credential rotation — Loki's `podAnnotations`
   depend on the `loki-chunks-bucket-v1` ConfigMap/Secret hash to
   trigger a restart on credential change.
3. Confirm the Garage bucket is reachable — Loki's storage backend is
   S3 (Garage), not local disk; a Garage outage stalls both ingestion
   and any query touching non-cached chunks. See the storage operator's
   Garage runbook coverage for that side.

## Hardware and storage health alerts

Added 2026-12-08 ahead of commissioning the fourth socket of beast's slot-4
quad-NVMe carrier (the slot whose earlier PCIe fatal errors took the host
down). Before this, a failing drive, a dropped PCIe link or a degraded
Longhorn volume raised nothing. What watches what:

| Failure | Alert | Source | Route |
|---|---|---|---|
| Uncorrectable PCIe error (AER, DPC) on any host | `HostPcieUncorrectableError` | Loki ruler, kernel journal | critical, Pushover |
| Burst of correctable PCIe errors | `HostPcieCorrectableErrorBurst` | Loki ruler | warning, Pushover |
| CPU machine check / fatal hardware error record | `HostMachineCheckException` | Loki ruler (kernel, mcelog) | critical, Pushover |
| Host NVMe controller reset, timeout, removal | `HostNvmeControllerError` | Loki ruler | warning, Pushover |
| A host's journal stopped reaching Loki (the rules above go blind for it) | `HostJournalNotShipped` | Loki ruler, per-host static list, 1h window | warning, Pushover |
| NVMe controller fault inside a worker VM (worker4-7 passthrough drives) | `NodeNvmeControllerFault` | node-problem-detector condition | warning, email (latched) |
| Uncorrectable ECC memory error | `HostEdacUncorrectableErrors` | node-exporter EDAC | critical, Pushover |
| iDRAC component critical or nonCritical, redundancy lost | `DellIdracComponentCritical`, `DellIdracComponentNonCritical`, `DellIdracRedundancyLost` | snmp-exporter | critical or warning |
| iDRAC temperature probe critical, past its non-critical threshold, or within 3 C of it; a PSU with no input voltage | `DellIdracTemperatureProbeCritical`, `DellIdracTemperatureProbeWarning`, `DellIdracTemperatureNearThreshold`, `DellIdracPsuInputLost` | snmp-exporter | critical or warning |
| iDRAC fan critical or past its RPM threshold, by fan name | `DellIdracFanCritical`, `DellIdracFanWarning` | snmp-exporter (coolingDeviceTable) | critical or warning |
| iDRAC physical-disk predictive failure (SMART), by disk name | `DellIdracPhysicalDiskPredictiveFailure` | snmp-exporter (physicalDiskSmartAlertIndication) | warning |
| iDRAC virtual disk failed or degraded (inert while beast's disks are non-RAID) | `DellIdracVirtualDiskFailed`, `DellIdracVirtualDiskDegraded` | snmp-exporter (virtualDiskTable) | critical, warning |
| NVMe SMART disappears (drive off the bus) | `SmartDeviceDisappeared` | smartctl-exporter, serial-aware | warning |
| Drive with over 50 reallocated sectors or any uncorrectable error whose counters changed, or which first appeared, in the last 13d (a drive whose counts have sat flat longer goes quiet), even while SMART overall status and iDRAC predictive failure still read healthy | `SmartDeviceBadSectorsPresent` | smartctl-exporter, serial-aware, 1h | warning |
| Drive still gaining bad blocks (2+ in 24h); the guard for a known-worn drive that `SmartDeviceBadSectorsPresent` has gone quiet on, if it starts degrading again | `SmartDeviceBadSectorsGrowing` | smartctl-exporter, serial-aware | warning |
| Longhorn volume faulted, degraded, or degraded for 24h | `LonghornVolumeFaulted`, `LonghornVolumeDegraded`, `LonghornVolumeDegradedPersistent` | Longhorn manager metrics | critical, warning |
| Longhorn node or manager down, disk not ready, unschedulable, unhealthy | `LonghornNodeNotReady`, `LonghornNodeDown`, `LonghornDiskNotReady`, `LonghornDiskUnschedulable`, `LonghornDiskUnhealthy` | Longhorn manager metrics | critical, warning |
| Static Longhorn PV capacity differs from its Longhorn volume size for 1h (a grow that skipped the GitOps Volume CR, #17680); grow the smaller side, never shrink | `LonghornVolumeSizeMismatch` | kube-state-metrics + Longhorn manager metrics | warning |

Rule files: `kubernetes/apps/observability/loki/app/configmap.yaml` (group
`host-hardware-errors`), `kubernetes/apps/kube-system/node-problem-detector/app/`,
`kubernetes/apps/observability/kube-prometheus-stack/addons/alerts/prometheusrule-edac.yaml`,
`kubernetes/apps/observability/exporters/snmp-exporter/app/dell-idrac/prometheusrule.yaml`,
`kubernetes/apps/observability/exporters/smartctl-exporter/app/prometheusrule.yaml`,
`kubernetes/apps/longhorn-system/longhorn/app/prometheusrule-health.yaml`.

Things that are easy to get wrong:

- **The iDRAC enum is not 0/1.** Dell's `ObjectStatusEnum` is 3 ok, 4
  nonCritical, 5 critical, 6 nonRecoverable (1 other, 2 unknown).
  Redundancy is 3 full, 4 degraded, 5 lost. `== 0` never fires.
- **iDRAC temperature probes have their own enum.** `temperatureProbeStatus`
  is 3 ok, 4 nonCriticalUpper, 5 criticalUpper, 6 nonRecoverableUpper,
  7 nonCriticalLower, 8 criticalLower, 9 nonRecoverableLower, 10 failed.
  Readings and thresholds are tenths of a degree C.
- **Fan, disk and SEL enums.** `coolingDeviceStatus` uses the same 10-value
  enum as `temperatureProbeStatus`; 7 (nonCriticalLower) sits numerically
  between criticalUpper and criticalLower, so a plain `>= 5` is wrong: critical
  is 5, 6, 8, 9, 10. `virtualDiskState` is 1 unknown, 2 online, 3 failed,
  4 degraded; `virtualDiskComponentStatus` is the ObjectStatusEnum.
  `physicalDiskSmartAlertIndication` is 0 no, 1 yes.
- **Virtual-disk alerts are inert on beast today.** Its eight disks are
  non-RAID (`physicalDiskState` 8, nonraid), the iDRAC's virtualDiskTable
  returns No Such Object, and the exporter emits no `virtualDisk*` series. The
  rules exist for the day a RAID virtual disk is created; do not read their
  silence as "RAID is healthy".
- **The SEL is covered indirectly, not scraped.** The Dell MIB has no
  system-level event-log health object: `systemStateTable` has no log-status
  column, and the only log scalar, `numEventLogEntries`, is a count. The
  per-record `eventLogTable` carries free-text strings, which the exporter does
  not walk. A critical SEL event normally moves a component or global rollup
  (`DellIdracComponentCritical` / `NonCritical`), the per-sensor rules above, or
  `DellIdracRedundancyLost`; read the SEL itself from the iDRAC (its web UI
  logs page, or racadm run against the iDRAC), not from the host: beast has no
  Dell OpenManage tooling or racadm installed.
  The exporter's `dell` module is an extended copy of the generator output
  (the generator config is not in the repo); to add objects, regenerate the new
  stock definitions with `snmp-generator` against the Dell `IDRAC-MIB-SMIv2` and
  splice them into both `dell` and `dell_walk` in `resources/snmp.yaml`, then
  bump the `home-ops/snmp-config-rev` stamp in the HelmRelease.
- **A lost RAID0 member is not visible in node-exporter.** For raid0 and
  linear arrays the md collector derives `node_md_disks{state="active"}` and
  `node_md_disks_required` by counting the members listed in `/proc/mdstat`,
  so they are always equal and `node_md_degraded` is always 0; there is no
  `[n/m]` status line to read. `NodeRAIDDegraded` therefore cannot fire on
  RAID0, and a `state!="active"` rule would false-fire on every scrub
  (`check`, `resync`, `recovering` are reported as the state label). A member
  that drops off the bus is caught by `SmartDeviceDisappeared` (1h), and
  `SmartDeviceBadSectorsPresent` warns while it is still readable. Treat a
  RAID0 array as having no md-level alert of its own.
- **`SmartDeviceBadSectorsPresent` goes quiet on a flat drive; the drive is
  still failing.** The bad-block counters never decrease, so a worn drive
  would otherwise page and mail forever. The alert fires only while a counter
  changed, or the drive first appeared, in the last 13d (Prometheus keeps 14d,
  so 13d is the longest look-back possible; a 30d window needs a retention
  raise). A drive whose counts sit flat longer is silent by design, not
  healthy: schedule the replacement from the drive's own tracking item.
  `SmartDeviceBadSectorsGrowing` (2+ in 24h) is unchanged and is the guard
  if a quiet drive starts degrading again; a 13d-old step stops alerting 13d
  after the last change. A drive installed already damaged still alerts for
  its first 13d. The history is read from the raw series (subqueries), not a
  recording rule, so the rule is correct from the first evaluation after a
  deploy; a recording rule would read every existing drive as new for 13d.
- **iDRAC is a backstop for the slot-4 card, not the detector.** The card is
  passive, has no iDRAC inventory entry, and the exporter walks no SEL or
  PCIe-device table. Whether a fatal PCIe error moves any health rollup is
  unproven (the 2023-2024 events predate the exporter). The kernel log alerts
  are the primary signal.
- **Loki sees every host's journal.** The k8s nodes ship through the
  vector-agent DaemonSet, the three non-k8s hosts through their own host
  Vector ([Journal shipping](#journal-shipping-to-loki)). `NodeNvmeControllerFault`
  (a node-problem-detector condition for the worker4-7 passthrough drives) is
  still useful: it latches until the NPD pod restarts or the node reboots, so it
  routes to email like `NodeXfsShutdown`. Clear it with
  `kubectl -n kube-system rollout restart ds/node-problem-detector` after
  triage. `CperHardwareErrorFatal` is a latched condition too and still has no alert.
- **Longhorn v1.13 volume metrics are one-hot.** `longhorn_volume_robustness`
  carries a `state` label and is 1 for the current state. Longhorn's own
  [example rules](https://longhorn.io/docs/archives/1.10.0/monitoring/alert-rules-example/)
  compare it to 2 or 3 and would never fire here. Their `NodeDown` also fires
  permanently, because spark is a Longhorn node that runs no manager. The rules
  here count against the manager DaemonSet's desired number instead.
- **Beast windows.** The ansible tooling silences `node=~"(...|beast)(\..*)?"`
  and `instance=~"(...|beast)(\..*)?(:port)?"` for four hours
  ([beast maintenance](beast_maintenance.md)). A new alert for something beast
  shuts down must carry a matching `node` or `instance` label, or a planned
  window pages. The Loki rules derive `node` from `hostname` (`HostJournalNotShipped` sets it per host), the iDRAC rules
  set `node: beast`, and the disk rules carry Longhorn's `node`. Longhorn
  **volume** rules cannot match a silence (the `node` label is where the volume
  is attached, `instance` is a pod IP), so `LonghornVolumeDegraded`
  and `LonghornNodeDown` suppress themselves while any Kubernetes node is, or in
  the last 8 hours was, NotReady. `LonghornVolumeDegradedPersistent` has no
  suppression and fires after 24 hours, so a stuck rebuild cannot hide behind a
  maintenance window.

Verifying a new rule of this kind: run the expression against live data
before merging (`kubectl get --raw` through the Prometheus or Loki service
proxy), replay it over the retained range and compare the longest true run to
its `for:`, and add a promtool test. `tools/test-prometheusrules.sh kubernetes`
runs them all.

## Aged-file move job (age-move) alerts

`age-move.timer` on brain runs nightly (about 03:30 ET plus up to 15 minutes
of jitter) and moves aged files from brain to beast's bulk storage volume. It
reports through brain's node-exporter textfile collector as `age_move_*`
gauges. Rules:
`kubernetes/apps/observability/kube-prometheus-stack/addons/alerts/prometheusrule-age-move.yaml`.

| Condition | Alert | Notes |
|---|---|---|
| No run for 3+ days, or the series is absent while brain's node-exporter is up | `AgeMoveStale` | `for: 1h`, warning. `age_move_last_run_timestamp_seconds` is written on every run, success or timeout, so this means the timer or service stopped. |
| A successful run left name conflicts for two nights running | `AgeMoveConflicts` | `age_move_conflicts > 0 and age_move_last_run_success == 1`, `for: 30h`, warning. A file was left on brain because the same name exists on beast; a human resolves it. |
| brain's or beast's bulk storage volume (`/mnt/mass_storage`) over 85% used | `BulkStorageFilling` | `for: 1h`, warning. Earlier than the generic `HostOutOfDiskSpace` (90%). Needs the relaxed exporter exclude below. |
| brain's or beast's bulk volume is predicted to fill within 30 days (7d linear fit) | `BulkStorageFillForecast` | `predict_linear(...[7d], 30*86400) < 0`, `for: 6h`, warning. Series only exist since 2026-12-09; brain's slope is skewed by age-move shifting files to beast, so read both hosts together. |
| beast's bulk volume over 80% used | `BulkStorageBeastFilling` | `for: 1h`, warning. beast also holds the Longhorn backup target, so it warns before the 85% `BulkStorageFilling`. |
| brain's or beast's node-exporter is up but no longer exports `/mnt/mass_storage` | `BulkStorageNotExported` | `for: 1h`, warning. Guards the exporter prerequisite below; per host. |

Things that are easy to get wrong:

- **A single `age_move_last_run_success == 0` is not alerted.** While the
  initial backlog drains the job times out nightly; that is accepted.
  `age_move_conflicts` is only meaningful when the run succeeded, since a
  failed or timed-out run writes 0.
- **brain's and beast's node-exporters need a relaxed mount exclude.** The
  packaged default `--collector.filesystem.mount-points-exclude` excludes
  everything under `/mnt`, which hides the bulk volumes from
  `BulkStorageFilling` and from the generic `HostOutOfDiskSpace` /
  `HostDiskWillFillIn24Hours`. On 2026-12-09 `ARGS` in
  `/etc/default/prometheus-node-exporter` on both hosts was set to the same
  exclude minus `mnt`, and NFS is dropped by `--collector.filesystem.fs-types-exclude`
  instead (backup alongside as `.bak-20261209`). This is host-side and not in
  Git. The file is `%config(noreplace)` in the `node-exporter` RPM, so an
  upgrade keeps the edit (the new default lands as `.rpmnew`); a reinstall or
  hand edit loses it. `BulkStorageNotExported` fires if either host stops
  exporting the volume.

## Tempo (traces)

Single-binary Tempo, local `ceph-block` storage (deliberately not
Garage — avoids Garage's own traces depending on Garage, a circular
observability dependency). Two ingestion paths, both OTLP:

- Apps → OpenTelemetry Collector (`otlp/tempo` exporter,
  `tempo.observability.svc.cluster.local:4317`) — the standard path,
  gets `k8s_attributes` enrichment (namespace, pod name, etc.) via the
  collector's `kubernetesAttributes` preset.
- Apps → Tempo directly (`tempo` Service `:4317`/`:4318`) — a
  skip-collector shortcut for early debugging of a single
  OTel-instrumented app; loses the k8s-attribute enrichment.

```sh
# Collector health (traces-only pipeline: otlp -> memory_limiter -> k8s_attributes -> batch -> otlp/tempo)
kubectl -n observability logs -l app.kubernetes.io/name=opentelemetry-collector --tail=100

# Tempo health
kubectl -n observability get pods -l app.kubernetes.io/name=tempo
kubectl -n observability logs -l app.kubernetes.io/name=tempo --tail=200
```

Query traces via Grafana Explore (Tempo datasource) — search by
`k8s.namespace.name` / `k8s.pod.name` attribute, or by trace ID if
propagated from a log line. `metricsGenerator` is off (no
trace-derived Prometheus metrics yet) — if a dashboard needs
span-derived RED metrics, that's a deliberate follow-up, not something
already available.

### Trace ingestion stalled

1. Confirm the app is actually emitting OTLP — most silent-trace issues
   are the app never calling `otlp/tempo` (wrong endpoint, missing SDK
   config) rather than a broken pipeline.
2. Check the collector's `memory_limiter` isn't dropping — `check_interval: 1s`,
   `limit_percentage: 75`, `spike_limit_percentage: 25` against 256Mi
   request / 1Gi limit; a `memorylimiterprocessor` refusal shows up in
   collector logs as `data refused due to high memory usage`.
3. Confirm the CNP allows the app's egress to the collector's OTLP
   ports (`4317` gRPC / `4318` HTTP) — same silent-drop failure mode as
   Prometheus scrapes and Loki shipping.

### Claude Code client metrics (laptop → Prometheus)

Claude Code's native OTLP **metrics** (token usage, cost) are pushed from
the laptop to `https://otlp.<domain>/v1/metrics` — an HTTPRoute on the
**internal** Gateway that allows only `POST /v1/metrics` to the collector
(`:4318`). In the collector a dedicated metrics pipeline allowlists
`claude_code.*`, strips identity/session attributes, converts delta →
cumulative, and exposes a `prometheus` exporter on `:8889`, scraped via the
collector ServiceMonitor (`prom-claude` endpoint). Series:
`claude_code_token_usage_tokens_total{type,model,query_source,effort}` and
`claude_code_cost_usage_USD_total{model,query_source,effort}`. Dashboard:
"Claude Code usage" (`opentelemetry-collector/app/dashboard/`).

- The endpoint is **unauthenticated and LAN-only** (an OTLP exporter cannot
  do the Authelia flow). Path allowlist + `filter/claude_only` bound what
  it can do: traces and logs are not reachable from the LAN, and nothing
  but `claude_code.*` metrics is kept.
- Metrics only, by design: Claude Code OTLP logs/events can carry prompt
  content, so the client sets `OTEL_LOGS_EXPORTER=none` and the collector
  has no logs pipeline.
- No series for the laptop? Check the client env, then
  `kubectl -n observability logs -l app.kubernetes.io/name=opentelemetry-collector`,
  then the `prom-claude` target in Prometheus.

## Container memory near limit

`ContainerMemoryNearLimit` (`prometheusrule-container-memory.yaml`, `warning`,
emailed) is the early warning that sits in front of the `OOMKilled` critical:
a container whose working set has been at or above 85% of its memory limit
**and** whose RSS has been at or above 75% of it for 30 minutes. The RSS gate
is what separates a leak or an undersized limit from page cache (file-serving
apps, Prometheus' mmap'd TSDB, batch jobs), which sits near the limit by
design. Containers with no memory limit never match.

When it fires: check the Goldilocks VPA recommendation and the 14-day
working-set peak for the workload, then raise the limit (OOM-bound memory
limits are the one case where raising beats trimming) or chase the leak.

## kube-state-metrics

Feeds `kube_pod_status_phase`, `kube_pod_container_status_*`,
`kube_persistentvolumeclaim_*`, and similar object-state metrics that
back most of the custom PrometheusRules in this repo (pod-pending,
PV/PVC, OOMKilled — see
`kubernetes/apps/observability/kube-prometheus-stack/app/prometheusrule-pod-pending.yaml`
and sibling `prometheusrule-*.yaml` files). If a rule referencing
`kube_*` metrics goes permanently inactive (not firing, not resolving
— just gone), check `kube-state-metrics` is `Running`+`Ready` before
suspecting the rule itself:

```sh
kubectl -n observability get pods -l app.kubernetes.io/name=kube-state-metrics
prom_execute_query 'up{job=~".*kube-state-metrics.*"}'
```

## Unused PVCs

`PersistentVolumeClaimUnusedLong` (`prometheusrule-pvc-unused.yaml`, `info`,
emailed) fires for a PVC that no Pod has mounted for more than 14 days
(`for: 1h` on top, so a boundary wobble can't flap it). It reads the Kubernetes
1.37 `Unused` PVC condition (feature gate `PersistentVolumeClaimUnusedSinceTime`)
through kube-state-metrics: `kube_persistentvolumeclaim_status_condition{condition="Unused"}`
says whether the PVC is unused now, and
`..._status_condition_last_transition_timestamp_seconds` is the "unused since"
clock. Measuring that timestamp, not a 14d `for:`, means a Prometheus restart
doesn't reset the clock. The condition only exists since the gate was enabled,
so a PVC idle before then shows that date at the earliest.

Routing is by alertname: a dedicated email route (repeat every 7 days, one
grouped mail for all PVCs) so it can never reach Pushover. Per-PVC opt-out for
deliberate idle targets (backup, restore, standby): label the PVC
`excluded_from_alerts: "true"`. The same label is honoured by the
`KubePersistentVolume*` rules; kube-state-metrics allowlists it for
`kube_persistentvolumeclaim_labels`. CronJob-mounted PVCs go Unused between
runs but flip back, resetting the clock, so they only alert if the job stops
running for 14 days.

The **PVC Unused** Grafana dashboard (folder Storage, uid `pvc-unused`, from
`kube-state-metrics/app/dashboard/`) lists each unused PVC with storage class,
size and how long it has been unused, plus a count panel.

## Certificate expiry

Two independent views, added 2026-12-05 after a review found that nothing
alerted on any certificate's expiry:

- **cert-manager state:** `kubernetes/apps/cert-manager/cert-manager/app/prometheusrule.yaml`,
  from the controller's `certmanager_certificate_*` metrics. Covers every
  Certificate (the gateway wildcard, webhook and CNPG plugin certs, the
  internal CA).
- **What is actually served:** blackbox TLS-handshake probes
  (`tls-kube-apiserver`, `tls-kube-apiserver-vip`, `tls-gateways` in
  `exporters/blackbox-exporter/app/probes.yaml`), alerting from
  `exporters/blackbox-exporter/app/prometheusrule.yaml`. Covers the kubeadm
  apiserver certs, which nothing renews automatically, and the gateway cert
  as Envoy serves it.

| Alert | Fires when | Severity |
|---|---|---|
| `CertManagerCertRenewalOverdue` | a Certificate is more than 6h past its renewal time (at least three issuance attempts failed) and more than 7 days from expiry | warning |
| `CertManagerCertExpiringSoon` | a Certificate expires in under 7 days | critical |
| `CertManagerCertNotReady` | a Certificate has been Ready≠True for 30m | warning |
| `CertManagerAbsent` | no healthy controller scrape for 30m, so none of the above can fire | warning |
| `TLSCertExpiringSoon` | a kubeadm apiserver cert is under 30 days, down to 7 days | warning |
| `TLSGatewayCertStale` | a gateway serves a cert older than the one cert-manager has held for 6h (renewed, but not loaded) | warning |
| `TLSCertExpiryImminent` | a served cert (apiserver or gateway) is under 7 days | critical |
| `TLSCertProbeFailing` | a TLS probe has had no successful handshake for an hour, or reports nothing | warning |
| `OmadaCertSyncStale` | the cert the Omada controller on brain serves (admin UI or guest portal) is older than the wildcard cert-manager held 3 days ago, so `omada-cert-sync` on brain has stopped copying renewals | warning |
| `OmadaCertExpiringSoon` | the cert Omada serves is under 7 days (last-resort floor) | warning |
| `OmadaCertProbeFailing` | the Omada TLS probe has had no successful handshake for an hour, or reports nothing | warning |

The gateway and Omada have no days-left warning. cert-manager renews at 2/3
of a cert's lifetime, and Let's Encrypt is shortening lifetimes: 90 days now,
64 from 2027-02-10, 45 later, which renew at about 30, 21 and 15 days left. Any
fixed line between 7 days and the renewal point either false-fires on a normal
cycle or sits a day from it. So the alerts key on state instead:
`CertManagerCertRenewalOverdue` (the cert's own renewal time has passed by 6h:
renewal failed), `TLSGatewayCertStale` and `OmadaCertSyncStale` (what is served
trails what cert-manager held 6h / 3 days ago: renewed but not loaded or
synced). Each compares two expiries, so none depends on the lifetime. The one
fixed floor is 7 days: critical for `CertManagerCertExpiringSoon` and
`TLSCertExpiryImminent`, warning for `OmadaCertExpiringSoon` (Omada has no
critical tier); at a 45-day lifetime it
leaves 8 days after the renewal point. The `kubeadm` 30-day warning is
unchanged: those certs aren't cert-manager's.

What to do:

- **Gateway / any cert-manager cert:** `kubectl -n <ns> describe certificate
  <name>`, then its CertificateRequest, Order and Challenge. A Let's Encrypt
  429 is a rate limit. A Hubble `POLICY_DENIED` drop from cert-manager means
  its egress (`cert-manager/app/cnp-allow.yaml`) is missing the ACME,
  Cloudflare or DoH endpoint. If cert-manager has the new cert but a gateway
  still serves the old one, the Envoy pod didn't reload the Secret.
- **kube-apiserver (kubeadm):** the next `kubeadm upgrade` renews every
  kubeadm cert. Between upgrades, run `kubeadm certs renew all` on each
  control plane and restart its static pods. etcd's certs share the
  apiserver cert's date and are watched only through it (etcd needs a client
  cert, so it isn't probed directly). `kubeadm certs check-expiration` on the
  node lists them all.
- **`TLSCertProbeFailing`:** either the endpoint fails verification
  (expired, wrong name, untrusted, or no cert at all) or blackbox can't reach
  it (check Hubble drops from `blackbox-exporter`). The apiserver targets are
  a static list kept equal to kube-prometheus-stack's
  `kubeApiServer.endpoints`; update both when a control plane changes.
- **`OmadaCertSyncStale` / `OmadaCertExpiringSoon`:** Omada runs on brain, off-cluster, and gets its
  cert from the `omada-cert-sync` systemd timer, which is not Flux-managed.
  On brain, `systemctl status omada-cert-sync.timer omada-cert-sync.service`
  and `journalctl -u omada-cert-sync.service`; then confirm cert-manager
  renewed the wildcard. The probe (`tls-omada`) runs every 30m on purpose:
  Omada's `:8043` connector leaks a socket per connection. It verifies the
  chain and the name (module `tls_omada_verify`, SNI set to the admin-UI name
  so the guest-portal IP target verifies against the wildcard too), so a
  served-but-untrusted cert fails the probe. `OmadaCertProbeFailing` covers
  a down listener, a failed verification, and the probe not reporting at all
  (after 1h30m to 2h); the admin-UI wedge also pages
  `OmadaControllerUnreachable`.

### Domain registration expiry

Cert expiry is not the only thing that takes every public route down: the
domain registration that external-dns, cloudflared, the Cloudflare zone and
the gateway cert's DNS-01 challenges depend on can lapse too.
[Gatus](https://github.com/TwiN/gatus) (`exporters/gatus/`) runs here as a
headless prober only: one endpoint with the `[DOMAIN_EXPIRATION]` condition
(RDAP, falling back to WHOIS; egress TCP 43 and 443 to `world`), checked
hourly, in-memory storage, no UI route and no alerting providers. Prometheus
reads `gatus_results_domain_expiration_seconds` and
`gatus_results_endpoint_success` from `/metrics`. The endpoint is
`app/resources/config.yaml`, which uses `${SECRET_DOMAIN}` so the name stays
out of Git. It must be the registrable domain: Gatus sends the URL's hostname
to RDAP/WHOIS unchanged, so a subdomain finds no registration.

The endpoint's condition is `[DOMAIN_EXPIRATION] > 0s`, so
`endpoint_success` is 1 only for a good lookup of a live registration. A failed
lookup does not clear the expiry gauge: Gatus leaves it at its last value (and
some failure paths publish a huge negative number), while `endpoint_success`
drops to 0. The two expiry alerts therefore also require `endpoint_success == 1`,
so a lookup failure is never paged as "expires in N days"; it surfaces as
`DomainExpiryLookupFailing` instead.

| Alert | Fires when | Severity |
|---|---|---|
| `DomainRegistrationExpiringSoon` | 14 to 45 days left, for 1h | warning |
| `DomainRegistrationExpiryImminent` | under 14 days left, for 1h | critical |
| `DomainExpiryLookupFailing` | the lookup has failed (or the domain lapsed) for 12h | warning |
| `DomainExpiryMetricAbsent` | no `gatus_results_domain_expiration_seconds` series for 6h | warning |

What to do: for the expiry alerts, check auto-renew and the payment method at
the registrar and renew by hand if needed (Gatus caches a good lookup for 3 to
10 days, so the value can lag a renewal). For `DomainExpiryLookupFailing`, read
the Gatus logs and check egress drops, then confirm the real expiry date at the
registrar. Unit tests: `exporters/gatus/app/prometheusrule.test.yaml`.

## Failed Jobs and CronJobs

The upstream `KubeJobFailed` (`kube_job_failed > 0`) has no recency bound: it
fires for as long as a failed Job object exists, and CronJobs keep
`failedJobsHistoryLimit: 3`, so one transient failure kept paging after later
runs succeeded. It is disabled in the HelmRelease and replaced by two rules in
`kubernetes/apps/observability/kube-prometheus-stack/app/prometheusrule-kube-job-failed.yaml`
(promtool tests alongside):

| Alert | Covers | Clears when |
|---|---|---|
| `KubeJobFailed` | Standalone Jobs only (no `CronJob` owner in `kube_job_owner`). Same name, `for: 15m` and severity as upstream, so routes and silences are unchanged | The failed Job is removed |
| `CronJobLastRunFailed` | A CronJob whose most recent run is terminal and failed: `last_schedule_time > last_successful_time` with no active Job, or a cron that has never succeeded but has a failed Job. Suspended CronJobs and crons that have never run are excluded. `warning`, `for: 15m` | The next run succeeds (up to 10m later, see below). No need to delete the failed Job |

A Job keeps `active > 0` through its backoff retries, so a retrying run does not
alert until it is terminal. The expression is wrapped in a 10m subquery so the
short `active > 0` window of each new run does not reset the 15m `for` on a cron
that fails every run (e.g. `*/15`); the cost is that the alert resolves up to
10m after the next good run.

A silence or route that mutes CronJob failures must match both `KubeJobFailed`
(standalone Jobs) and `CronJobLastRunFailed`. Neither has a route or `Silence`
CR today.

## Common failure triage — quick index

| Symptom | First check |
|---|---|
| Target not scraped | ServiceMonitor/PodMonitor selector vs. Service/pod labels — see "Why isn't my target being scraped?" above |
| No data in a Grafana panel, target IS scraped | Datasource UID matches the panel's `datasource` field; check the panel's PromQL/LogQL directly in Explore before suspecting the panel |
| Alert not firing when it should | `for:` clause elapsed? Check `ALERTS_FOR_STATE`; then check the `expr` actually matches current label values (`prom_execute_query` the raw expr) |
| Alert firing too much (flapping) | See "Is this alert flapping, or did I bury a real one?" above |
| A real alert seems to have been missed | Check `ALERTS{alertstate="firing"}` against Pushover history, then walk the routing tree + active `Silence` CRs — don't assume delivery failure |
| No logs for an app in Loki | Agent → aggregator → Loki pipeline, in that order (see Loki section) |
| No traces for an app in Tempo | App emitting OTLP at all? Then collector `memory_limiter`, then CNP egress (see Tempo section) |
| `PrMcpRestrictedFilterEmpty` / `PrMcpRestrictedFilterSkipped` | The pr-mcp restricted-name filter (`prmcp_restricted_filter_*` gauges). Empty: required but no list loaded, check the `pr-mcp-restricted-names` ExternalSecret. Skipped: a malformed `re:` entry was dropped and is not enforced, fix the regex in the `data-classification` 1Password item and run `just k8s dataclass-sync`; `just k8s dataclass-sync --check` shows the live count (counts only). See [`pr_mcp_restricted_name_filter.md`](pr_mcp_restricted_name_filter.md) |
| A `CertManager*`, `TLSCert*`, `TLSGatewayCertStale` or `OmadaCert*` alert | See "Certificate expiry" above: Certificate → Order → Challenge for cert-manager certs, `kubeadm certs` for the apiserver |
| Grafana dashboard renders blank/broken after a ConfigMap edit | Confirm the dashboard JSON is valid and the `grafana_folder` annotation matches an existing provider path — a downloaded dashboard with no matching `dashboardProviders` entry crashes the init container, not just the panel |

## What this is NOT

- Not a substitute for `debugging.md`'s general pod/Flux/Ceph/Longhorn/etcd
  triage commands — this page only covers the observability stack
  itself.
- Not a substitute for `mcp_observability.md`, which owns the MCP
  fleet's own per-tool metrics and alerts.
- Not a design doc — see `.agents/instructions/schema.correction.md`
  for the full CRD-to-schema mapping used across this repo, and the
  observability persona's decision framework (flood vs. mute,
  routing correctness, successor/predecessor, maintenance vs.
  permanent silence) for how alerting *changes* should be evaluated
  before they're made.

## Journal shipping to Loki

Every host's systemd journal (kernel included) is in Loki under the label
`hostname`, which is what the `host-hardware-errors` rules and
`HostJournalNotShipped` read. Query it with `{hostname="worker5"} | json`.

| Hosts | Path |
|---|---|
| master1-3, worker1-7, spark | vector-agent `journald_source`, then `journald_noise`, `journald_throttle`, the `journald` sink to the aggregator `:6002` (in-cluster Service) |
| beast, brain, security-storage | host Vector (not in this repo's Flux) to the aggregator's external LoadBalancer `:6002` |

Both paths meet at the aggregator's `journald_source`, then
`journald_classify`, then the `loki_journal` sink.

**Where the agent reads the journal.** The CentOS nodes keep a volatile
journal in `/run/log/journal` (no `/var/log/journal`), so the DaemonSet mounts
that path read-only. spark keeps a persistent journal, which `/var/log` covers.
The agent reads with `journalctl` from the image (systemd 257, newer than the
nodes', which is the safe direction). Without `--merge`, journalctl reads only
the journal directory named for the local machine-id, so the DaemonSet also
mounts the host's `/etc/machine-id` read-only. Without it, spark's persistent
journal under `/var/log/journal/<machine-id>` matched nothing and shipped no
lines. No node edit and no ordering against ansible is needed.

**Restarts and gaps.** The agent checkpoints the journal cursor under
`/var/lib/vector-agent` (the same hostPath as the pod-log checkpoints), so a pod
restart resumes where it stopped and does not replay. `since_now: true` applies
only to a node with no checkpoint yet. A node reboot starts a new boot ID and,
with a volatile journal, the previous boot is gone; the agent reads the new boot
from its start. Lines written while the agent is down are read when it returns
(the volatile journal is the buffer, bounded by `RuntimeMaxUse`). Rolling the
DaemonSet restarts one node's pod at a time (`maxUnavailable: 1`); the
aggregator change restarts its two replicas one at a time (PDB `minAvailable: 1`),
and the host Vectors buffer on disk meanwhile.

**Noise and volume.** Dropped at the agent, before the wire: container scope
start/stop churn from PID 1, CRI-O and kubelet info lines, and three known
repeaters (NetworkManager IPv6-disabled retries, lldpd veth send errors,
iscsid and nfsrahead status lines). Each unit is capped at 6000 events/min
(`journald_throttle`, visible as
`vector_component_discarded_events_total{component_id="journald_throttle"}`),
and the `journald` sink is limited to 5 requests/s so a catch-up cannot saturate
the 1G trunk (the 2026-11-29 stall). Measured by replaying worker3's retained journal (9.4h, 119k lines) through the
agent and aggregator configs locally: 3.3k events survived (about 350/h, 0.1/s),
1.2 MB of JSON, 0.1 MB gzipped, so roughly 3 MB/day per node raw and 35 MB/day
for the 11 nodes. That is under 0.1% of the ~57 GB/day Loki already receives,
inside the 30d retention and S3 backend with no sizing change.

**Data classification.** Only these journal fields reach Loki: `message`,
`host`, `timestamp`, `_SYSTEMD_UNIT`, `SYSLOG_IDENTIFIER`, `PRIORITY`,
`_TRANSPORT`, `_COMM`, `_PID`. Command lines, executable paths and cgroups are
dropped at the agent and again at the aggregator (so the host Vectors are
covered too). The aggregator also redacts, structurally, the places a kubelet,
CRI-O or iSCSI line names a workload: `pod="ns/<name>"`, `podName`, `volumes=[...]`,
`<name>_<ns>(<uid>)`, image repository paths, Longhorn IQNs, NFS volume names and
CRI-O container names. The namespace is kept, the workload name is not. Alert
annotations only ever quote `hostname`, the match count and the kernel PCIe/NVMe
line patterns. Residual risk: a process name inside a kernel OOM or segfault
line is not redacted.

**Container logs kept out of Loki.** The aggregator drops every line from the
`mediacorrector` job (`drop_mediacorrector`). Its log names library files,
which is Restricted. Read that log with `kubectl logs` while the Job still
exists.

**Known noise left to fix at the source.** NetworkManager's "IPv6 is disabled
on this device" retries are dropped in the agent, not fixed: the real fix is in
the node NetworkManager config. Drop the agent rule once that lands.

**Testing a config change.** `tools/test-vector-config.sh` runs `vector
validate` and the unit tests (`agent/vector.test.yaml`,
`aggregator/vector.test.yaml`) in the pinned image. Add a test for any new
drop or redaction.

**Adding or renaming a node.** Add its short hostname to the list in
`HostJournalNotShipped` (`loki/app/configmap.yaml`), and drop the old one on a
rename. A host missing from the list is silently unchecked; a retired name left
in it fires forever (worker8 after the 2026-12-09 rename). If the node has IoT
and security VLAN legs, add `<node>-iot` and `<node>-security` to the `devices`
Probe (`exporters/blackbox-exporter/app/probes.yaml`) too. The agent needs no change: it tolerates the control-plane
and arm64 taints.
