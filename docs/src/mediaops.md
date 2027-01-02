# mediaops

mediaops is one Go service that takes over the cluster's separate media
jobs (duplicate finding, re-encoding) and the host scripts around the media
shares (ingest, organize, cleanup, permissions). It has one Postgres
schema, one operations log and one web UI. The image, its entrypoints and
its configuration are documented in the `containers` repo under
`mediaops/`. This page covers how the cluster runs it.

Manifests: `kubernetes/apps/media/mediaops/`.

## Current state

The build is in phase 2: catalog scans, problem checks and the legacy-bin
walk. **Nothing changes a file.** Every root is mounted read-only and every
stage ceiling is `off`. The encoder CronJob arrives with the encode stage.

| | |
|---|---|
| Controller | `main`: StatefulSet, 1 replica, entrypoint `serve`; init container `migrate` |
| UI | `mediaops.${SECRET_DOMAIN}` on the internal gateway, Authelia admin tier |
| Ports | `8000` UI; `9090` metrics, `/healthz`, `/readyz` |
| Node | required: zone `zone-beast`, no GPU, node label `home-ops.io/mediaops=true` |
| Database | `postgres-videodupfinder` (databases), schema `mediaops`, three roles |
| Roots | `source`, `low`, `high`: own static NFS PVs, all read-only for now |
| Config | 1Password item `mediaops` (roots, hosts, exports, rules, credentials); ConfigMap `mediaops-config` (ceilings, tunables) |
| Logs | ids and counts only; file names live in the UI's operations log |

The cluster keeps its old name while it is kept. The roles, the schema and
`dataDurability: required` are in
`databases/cloudnative-pg/config/videodupfinder/` (see
[CNPG operations](cnpg_operations.md)).

## Stage modes and ceilings

Each stage runs `off`, `plan-only` or `auto`. The mode in effect is the
lower of the mode set in the UI and the ceiling in
`app/resources/mediaops-config/ceilings.yaml`. A missing or invalid
ceiling counts as `off`.

- Raising a ceiling is a one-line PR. The app re-reads the file before
  each stage run, so no restart is needed. The ConfigMap is mounted as a
  directory, not `subPath`, so the edit reaches the pod.
- A revert lowers it the same way; the UI mode is clamped at the next
  stage start.
- `manual` gates the manual actions (bin, restore, empty bin, promote,
  link, upgrade). It stays `off` until the library mounts are read-write.
- `tunables.yaml` holds the schedule, rate limits and thresholds. A bad
  key there turns every stage off; `MediaopsConfigInvalid` fires.

Merge mediaops changes outside 21:00 to 07:00 ET. A pod-template change
restarts `main`, and a daytime merge never splits a night between two
image versions.

## First deploy

Before the PR that adds the app merges:

1. Every field in item `mediaops` exists. `mediaops-secrets` waits on both
   ExternalSecrets, so a missing field stops the app from applying at all.
2. Label exactly two eligible nodes (`zone-beast`, no GPU, not control
   plane). These must be the nodes that will be on the shares' read-write
   client list:

   The list is `MEDIAOPS_NODES` in `init/nodes.sh` (worker4 and worker5,
   labelled 2026-12-19). `create-cluster.sh` applies it on a rebuild, the
   ansible beast-VM rejoin re-applies it, and by hand:

   ```sh
   just cluster mediaops-labels
   ```

   Without the label, `mediaops-0` stays Pending.
3. Confirm videodupfinder has no upgrade or fix job mid-operation. The
   same PR removes the videodupfinder app (its HelmRelease, scan PVs and
   PVCs, network policy, secret, Authelia rule and silences): the catalog
   import (migration 3) refuses while a videodupfinder session is open.
   Its database, `postgres-videodupfinder`, stays: mediaops lives in it.
   The scan PVs are `Retain`, so pruning them leaves the shares untouched.

On first start, `migrate` creates the tables and imports videodupfinder's
catalog once, keeping its file ids and carrying its bins as read-only
legacy bins. Later starts find the import applied.

## After merge

- `kubectl -n media get ks mediaops-secrets mediaops`: both Ready. The app
  Kustomization has `wait: false`, so also check the pod: `mediaops-0`
  Ready, `migrate` exited 0.
- The UI loads through Authelia. Home shows the catalog, and the Bin page
  lists the legacy bins.
- Prometheus target `mediaops` is up; `mediaops_db_up` is 1 and
  `mediaops_db_schema_version` equals `mediaops_db_expected_schema_version`.
- Hubble: no drops from `mediaops-0` to port 5432.
- Hubble deny check (the UI trusts the gateway's identity headers, so
  this must hold): a pod in `media`, one in `ai` and one in `mcp-system`
  are dropped at port 8000 on `mediaops-0`, while envoy is allowed.

The Authelia ConfigMap change in the same PR restarts Authelia through
Reloader.

## Network policy

- `mediaops-allow`: ingress from the internal envoy gateway on 8000;
  egress to `postgres-videodupfinder` on 5432. The databases side is
  `postgres-videodupfinder-consumers`.
- `mediaops-deny`: the namespace baseline lets every `media` pod reach
  every other one. This denies ingress from, and egress to, any `media` pod
  that is not mediaops, and denies host and remote-node traffic on the UI
  port. Probes use the metrics port.
- Both select `app.kubernetes.io/instance: mediaops`: with more than one
  controller, `app.kubernetes.io/name` names the controller.
- NFS needs no rule; the kubelet mounts in the host network namespace.

## Storage

- `mediaops-{source,low,high}-pv`: static NFS PVs with `Retain`,
  `storageClassName: ""` and the mediaops mount options
  (`nfsvers=4.2,hard,noatime,nodiratime,lookupcache=positive,actimeo=3`,
  `nconnect=4` as a preference). Hosts and exports come from Secret
  `mediaops-vars` through Flux substitution.
- RWO is not enforced for in-tree NFS. No other pod may name these PVCs.
- `low` and `high` are separate mounts. A move between them is always copy,
  verify, remove.

## NFS self-test

`app/nfs-selftest-jobs.yaml` holds three Jobs that run `mediaops
nfs-selftest` on the real shares (what it checks: the image README, "NFS
self-test"). Every Job is created suspended, so merging runs nothing. The
tests write only under a dot-prefixed scratch directory inside each share
and remove their own run directory.

| Job | Runs |
|---|---|
| `mediaops-nfs-selftest` | the one-client suite on `high` and `low`, plus the EXDEV check (the `high` volume mounted twice) |
| `mediaops-nfs-selftest-handoff-writer`, `-reader` | the two-client handoff check; anti-affinity puts them on two different nodes |

To run one, after bumping the image to a release that includes the
subcommand (v0.2.0 predates it):

```sh
kubectl -n media patch job mediaops-nfs-selftest --type=merge -p '{"spec":{"suspend":false}}'
kubectl -n media logs job/mediaops-nfs-selftest
```

For the handoff, unsuspend the writer and the reader within the handoff
timeout (5m) of each other. Both need a node with
`home-ops.io/mediaops=true`, so the reader stays Pending until a second
node is labelled. Flux creates the Jobs once and never updates them
(`ssa: IfNotPresent`), so unsuspending is not reverted; a Job removed by
its TTL comes back suspended. The scratch volumes are
`mediaops-selftest-{high,low}-pv`, read-write, on the same exports as the
roots.

## Alerts

`app/prometheusrule.yaml`, tested by `app/prometheusrule.test.yaml`.
Warnings go to email (the `Mediaops.*` route in Alertmanager), criticals
page.

| Alert | Fires when | Check first |
|---|---|---|
| `MediaopsScrapeDown` | target down 15m | the pod and its events |
| `MediaopsMetricsAbsent` | target up, no `mediaops_stage_mode` 15m | the running image version |
| `MediaopsDatabaseUnavailable` | `mediaops_db_up` 0 or no target: 15m warning, 1h critical | the CNPG cluster, then `migrate` |
| `MediaopsMigrationBlocked` | schema behind the build 15m | the `migrate` log; fix forward or roll the image back |
| `MediaopsConfigInvalid` | a stage's config failed validation 15m | the Info page (line number and reason code) |

## Rollback

Revert the PR. The PVs are `Retain`, the old apps' objects are untouched
and the `mediaops` schema stays in the database (migrations only run
forward). The same revert brings videodupfinder back: its tables are
still in the database.

## Logs

Container logs carry ids, counts and reason codes, never file names
(`MEDIAOPS_LOG_NAMES=off`). File names appear only in the UI's
operations log, which is admin-only. Treat the logs as Restricted anyway:
do not paste them into a remote model.
