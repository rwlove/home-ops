# NFS zeroscaler (scale to zero while NFS is down)

Apps that mount a direct-NFS volume use `hard` mounts. When the NFS server
disappears (reboot, rebuild, switch outage) their processes block in
uninterruptible I/O and pods wedge instead of failing cleanly. The
**zeroscaler** scales an opted-in app to 0 replicas while its NFS server is
unreachable and back to 1 when the server returns, so nothing is left holding
a dead mount.

It is opt-in per app. Databases and anything Ceph- or Longhorn-backed must
not use it.

## How it works

```text
blackbox TCP :2049 probe  ->  Prometheus  ->  KEDA ScaledObject  ->  StatefulSet/Deployment 0 <-> 1
(Probe `nfs`, per server)    probe_success    (zeroscaler component)
```

- **Signal:** the shared `nfs` blackbox probe in
  `kubernetes/apps/observability/exporters/blackbox-exporter/app/probes.yaml`
  (TCP connect to port 2049 on brain, beast and the security-storage host).
  Nothing new is probed.
- **Scaler:** [KEDA](https://keda.sh) in the `observability` namespace
  (`kubernetes/apps/observability/keda/`). The operator polls Prometheus
  every 30 s and owns the 0 <-> 1 transition.
- **Per-app wiring:** the reusable component `kubernetes/components/zeroscaler/`
  renders one `ScaledObject` named after the app.

Timing: scale down needs the probe to fail for the whole 3-minute lookback
plus a 60 s cooldown (roughly 4 to 5 minutes), so a single missed probe or a
short blip never kills an app. Scale up is immediate on the first successful
probe. The existing `BlackboxProbeFailed` critical alert (5 minutes) is the
paging signal and is unchanged.

### Why KEDA and not an HPA with `minReplicas: 0`

A plain HPA can only reach 0 with the `HPAScaleToZero` feature gate. It is
Alpha (default off) through Kubernetes 1.36 and Beta (default on) from 1.37.
When this was written the cluster ran 1.36 with only the pod-certificate gates
set on the control plane, so an HPA would have meant changing kube-apiserver
and kube-controller-manager flags on all three control-plane nodes (see
[control_plane_flags.md](control_plane_flags.md)). KEDA does the 0 <-> 1 step
itself and needs no gate. The cluster has run 1.37 since 2026-12-27, and the
kube-apiserver reports `kubernetes_feature_enabled{name="HPAScaleToZero"} == 1`
with no flag set, so an HPA-based version is now possible. KEDA stays the
simpler choice: it is already in place and needs no change.

### Safety properties

- **Fail open.** The trigger has `ignoreNullValues: "false"` and a
  `fallback` of 1 replica after 3 failed polls. If Prometheus is down or the
  probe series vanishes, KEDA keeps the app running rather than reading
  "no data" as "NFS is down".
- **Reversible.** `restoreToOriginalReplicaCount: true`: removing the
  component (or the ScaledObject) returns the app to its original replica
  count instead of leaving it at 0.
- **No fight with Flux.** The workload must not declare a replica count in
  Git, or every Helm upgrade would reset it to 1. With app-template, a
  StatefulSet that omits `replicas` renders `replicas:` empty (nothing for
  Flux to own). A Deployment that sets `replicas: 1` must change it to
  `replicas: null`.
- **Alert noise.** A scaled-to-zero workload has desired replicas 0 and
  ready replicas 0, so the kube-state-metrics replica-mismatch alerts do not
  fire. Add no app-specific "pod is down" alert without gating it on the
  workload's desired replicas being above 0.

### Limits

- A pod already stuck in `Terminating` on a hung hard mount is only freed when
  the server comes back (the kernel cannot unmount until then). The scale-down
  stops new pods from being created and removes the workload from service; it
  does not force-unmount.
- KEDA's admission webhooks are disabled to keep the footprint small, so a
  second ScaledObject on the same target is not rejected up front. One
  ScaledObject per workload.

## Opt an app in

1. Confirm the app mounts **only** direct-NFS volumes for its data (a Longhorn
   or Ceph config volume is fine), is not a database, and is not something the
   household relies on daily.
2. In the app's `ks.yaml`, add a hard dependency on KEDA and the substitutions:

   ```yaml
   dependsOn:
     - name: keda
       namespace: observability
   postBuild:
     substitute:
       APP: *app                        # workload name
       ZEROSCALER_NFS_INSTANCES: beast:2049
   ```

   `ZEROSCALER_NFS_INSTANCES` is a regular expression matched against the probe
   `instance` label: `beast:2049`, `brain:2049`, or `beast:2049|brain:2049` for
   an app that mounts both (any listed server down scales it to 0). For a
   Deployment also set `ZEROSCALER_KIND: Deployment`.
3. In the app's `app/kustomization.yaml`, add the component:

   ```yaml
   components:
     - ../../../../components/zeroscaler
   ```

4. Make sure the HelmRelease does not set `replicas` (StatefulSet) or sets
   `replicas: null` (Deployment).
5. Check the render, then merge:

   ```sh
   kubectl kustomize kubernetes/apps/<ns>/<app>/app
   ```

## Verify

```sh
kubectl -n <ns> get scaledobject <app>        # READY=True, ACTIVE=True
kubectl -n <ns> get hpa keda-hpa-<app>         # KEDA-owned HPA, 1..1
kubectl -n <ns> describe scaledobject <app>   # conditions and fallback state
```

To rehearse an outage without touching the NFS server, edit the ScaledObject
query in a scratch copy to match an instance that does not exist, with
`ignoreNullValues` still `"false"`: KEDA must go to fallback (stay at 1), not
to 0. That confirms the fail-open path.

## Pilot

The first app opted in is `romm` (beast-only mounts, not household-critical).
Wire more apps one at a time and watch one NFS blip before adding the next.

## Rollback

Remove the component line and the `postBuild`/`dependsOn` additions from the
app, merge. KEDA restores the original replica count when the ScaledObject is
deleted. KEDA itself can be removed by deleting `observability/keda` from
`kubernetes/apps/observability/kustomization.yaml` once no ScaledObject
remains.
