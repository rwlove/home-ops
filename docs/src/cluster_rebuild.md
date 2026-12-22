# Cluster Rebuild Runbook

End-to-end recovery procedure for losing the cluster and rebuilding it
from Git + 1Password + Garage. Read this before you need it.

## What survives a rebuild

| Survives | Lives on | Notes |
|---|---|---|
| Git repo | GitHub | Source of truth for everything below `kubernetes/` |
| 1Password vault | Cloud | Holds every `op://` reference in `bootstrap/resources.yaml.j2` and every `ExternalSecret` |
| Garage S3 buckets (`postgres-*-backup/`) | NFS via `${NFS_HOST_0}:/mnt/kubernetes/garage/data` | This is what CNPG recovery depends on. Verify NFS host is healthy *before* destroying anything. |
| NFS-backed app data | `${NFS_HOST_0}` / `${NFS_HOST_2}` | Media libraries, garage data + meta, anything mounted via NFS PVs |

## What does NOT survive

- **Ceph OSDs** — `init/destroy-cluster.sh` wipes `/dev/ceph-*` on every
  node. Anything on `ceph-block` (every CNPG `PGData`, app config
  PVCs) is gone.
- **Longhorn replicas** — `/var/lib/longhorn/*` is wiped on every
  worker. Re-replicated data is lost; non-replicated data on a single
  node may survive but treat it as gone.
- **etcd** — `/var/lib/etcd/` wiped on every control-plane node.
- **kube-vip lease, certificates, kubeconfigs** — regenerated.

The only PG durability layer that survives is the Barman base
backups + WAL stored in Garage. Verify `${NFS_HOST_0}` is up and the
`/mnt/kubernetes/garage/{data,meta}` exports are intact before you
run `destroy-cluster.sh`.

## Preflight (do before destroying anything)

1. **Confirm NFS host health** for both `${NFS_HOST_0}` (Garage +
   media) and `${NFS_HOST_2}`. `showmount -e <host>` should list the
   exports.
2. **Confirm a recent CNPG backup exists** for every cluster you care
   about. Either inspect `s3://postgres-*-backup/<serverName>/base/`
   in the Garage WebUI, or run an immediate backup first:

   ```bash
   just k8s pg-backup-now <app>          # e.g. immich, paperless
   ```

   For per-app, edit `kubernetes/apps/databases/cloudnative-pg/config/onetimebackup.yaml`
   to target the cluster (e.g. `postgres-immich`) and apply.
3. **Confirm 1Password Connect creds are current** — the `kubernetes`
   vault must contain `1password/OP_CREDENTIALS_JSON`,
   `1password/OP_CONNECT_TOKEN`, and the `homelab` item with
   `SECRET_DOMAIN`, `EMAIL`, `NFS_HOST_*`.
4. **Note any suspended Flux resources** — `flux get all -A | grep -i
   suspend`. Suspended state is *not* in Git; you'll lose the
   suspension on rebuild and Flux will reconcile those apps. Decide
   per app whether that's OK.
5. **Check for in-flight `disable-<app>` commits** on `main` (see
   `CLAUDE.md` → "Flux suspend / disable workflow"). Don't rebuild
   while one of those is pending.

## Tear down

Only needed if reusing the same hardware. Skip on a fresh fleet.

```bash
./init/destroy-cluster.sh    # from your laptop, NOT a control plane
```

This drains every node, runs `kubeadm reset`, wipes Ceph devices via
`/root/ceph-cleanup.sh` on each node, and clears
`/var/lib/{etcd,kubelet,longhorn,rook}`.

## Bootstrap

1. **Bring up the cluster** (run on your laptop):

   ```bash
   export SECRET_DOMAIN=...
   just cluster create
   ```

   End-to-end, orchestrated over ssh: renders kube-vip on `master1`,
   runs `kubeadm init`, pulls the kubeconfig, joins masters 2/3 and all
   workers, labels Longhorn nodes, makes `master1` schedulable, then
   bootstraps the in-cluster apps (1Password-backed secrets → CRDs from
   `00-crds.yaml` → `helmfile sync` of `01-apps.yaml`: Cilium, CoreDNS,
   cert-manager, external-secrets, 1Password Connect, Flux operator +
   instance).

2. **Remove the static kube-vip manifest** once Flux reconciles the
   in-cluster kube-vip DaemonSet (a few minutes; the script prints this
   reminder):

   ```bash
   ssh root@master1 rm /etc/kubernetes/manifests/kube-vip.yaml
   ```

   The static pod is redundant once the DaemonSet owns the VIP and will
   otherwise fight for it.

## Verify GitOps

Flux should now be reconciling everything under `kubernetes/`. Watch
for the bootstrap chain:

```bash
flux get sources git -A
flux get ks -A          # kustomizations should turn Ready=True
flux get hr -A
kubectl get events -A --sort-by=.lastTimestamp | tail -50
```

Order to expect things to come up:

1. `flux-system` → cilium, coredns, cert-manager, external-secrets, 1Password Connect
2. `rook-ceph` → operator, then `rook-ceph-cluster` (slow; wait for OSDs to form)
3. `databases/cloudnative-pg` (operator + barman-cloud plugin)
4. `storage/garage` (NFS-backed; should come up quickly once
   external-secrets is alive)
5. The per-cluster CNPG `Cluster` resources, which trigger recovery
   (next section)
6. App workloads

## CNPG recovery from Garage

This is the load-bearing part of the rebuild. **Do not skip the
verification steps.**

### How it works

Each CNPG cluster under
`kubernetes/apps/databases/cloudnative-pg/config/<app>/` has three
files that together drive recovery:

- `objectstore.yaml` — `barmancloud.cnpg.io/v1 ObjectStore` pointing
  at `http://garage.storage.svc.cluster.local:3900` with bucket
  `s3://postgres-<app>-backup/`. Credentials come from the per-app
  `*-secret` (synced from 1Password by the app's
  `externalsecret.yaml`).
- `cluster.yaml` — the `postgresql.cnpg.io/v1 Cluster`. Two relevant
  blocks:
  - `spec.bootstrap.recovery.source: source` — tells CNPG to
    initialize a brand-new cluster by restoring from `externalClusters[0]`.
  - `spec.externalClusters[].plugin.parameters` — references the
    `ObjectStore` by `barmanObjectName` and `serverName`.
- `scheduledbackup.yaml` — the recurring backup that produced what
  you're now restoring.

`bootstrap.recovery` **only fires on first cluster creation**. If a
PVC already exists for the cluster, CNPG will resume from local data,
not from Garage. That's why teardown wipes Ceph — it forces a true
first-creation on the way back up.

### State of the bootstrap blocks

CNPG clusters fall into three groups today. Verify with:

```sh
for f in kubernetes/apps/databases/cloudnative-pg/config/*/cluster.yaml; do
  name=$(basename "$(dirname "$f")")
  if   grep -qE '^[^#]*recovery:' "$f"; then echo "PRE-ARMED:  $name"
  elif grep -qE '^\s*#\s*recovery:' "$f"; then echo "COMMENTED:  $name"
  else                                       echo "NO_RECOVERY:$name"
  fi
done
```

**Pre-armed** — `bootstrap.recovery` is un-commented. No-op while the cluster exists; ready to recover on next bootstrap:

- `adventurelog`, `atuin`, `home-assistant`, `immich`, `kagent-substrate`, `khoj`, `langgraph-memory`, `lldap`, `monica`, `nametag`, `paperless`, `pump`, `reactive-resume`, `romm`, `vikunja`, `wardrowbe`, `windmill`

**Commented** — block exists in the file but is commented out. Uncomment before the relevant Flux Kustomization runs on rebuild:

- `ghostfolio`, `lubelogger`, `medikeep`, `netbox`, `nocodb`, the media-pull-stack apps

**No recovery block at all** — these clusters have never been wired for Barman recovery. **Add a `bootstrap.recovery` block (and confirm an `ObjectStore` + `ScheduledBackup` exist) before any rebuild that needs them to survive:**

- `authelia`, `videodupfinder`

Every cluster is being moved to pre-armed; the rest are mid-swap. The
recovery block is permanent, not something to add for a rebuild and remove
afterwards. For a cluster still in the commented or no-recovery set, add:

```yaml
bootstrap:
  recovery:
    source: source        # the externalClusters entry name
    database: <db>        # copy from the old initdb block, if it set one
    owner: <owner>        # copy from the old initdb block, if it set one
```

Keep `database` and `owner` equal to what `initdb` used. CNPG re-applies
the owner's password from the app Secret on every primary reconcile, so
changing the owner on a live cluster breaks that reconcile (see
[`cnpg_operations.md`](cnpg_operations.md)). If the app logs in as the
owner with its own password instead of reading the generated
`postgres-<app>-app` Secret, also set `secret:` to a Secret holding those
credentials (`postgres-immich-owner`, `postgres-khoj-owner`). Otherwise a
restore regenerates `-app` with a random password, pushes it onto the role,
and locks the app out.

The swap goes through the CNPG webhook, which allows only one bootstrap
method, so Flux has to remove `initdb` in the same apply. It can only
remove fields it owns. When `cluster.yaml` has no `bootstrap` block, or
only a commented one, CNPG's defaulting webhook filled in `initdb` and no
field manager owns it: a direct swap fails with `Only one bootstrap method
can be specified at a time`. Do those clusters in two PRs:

1. Spell out `initdb` with the live values (`kubectl get cluster
   postgres-<app> -o jsonpath='{.spec.bootstrap}'`) and add a temporary
   `home-ops.io/bootstrap-claim` annotation. The annotation is the only
   real change: Flux skips an apply when nothing but `managedFields`
   would differ. After it reconciles, `kustomize-controller` owns
   `spec.bootstrap.initdb`.
2. Replace `initdb` with `recovery` and drop the annotation.

Check either step first with `kubectl apply --dry-run=server
--server-side --field-manager=kustomize-controller` on the rendered
Cluster. A dry-run under any other field manager reports the same error
even when Flux's apply would succeed.

Commit and push so Flux sees it. (For a planned rebuild you can do
this in advance on a branch and merge right before destroy.)

### Per-cluster recovery (gated: one manual step)

1. Wait for `cnpg` operator + `plugin-barman-cloud` HelmReleases to
   be ready, and the `garage` Kustomization to be Ready.
2. The per-app Flux Kustomization (e.g. `cnpg-immich`) creates the
   `ObjectStore` + `Cluster` + `ScheduledBackup`.
3. CNPG sees no PGData PVC, runs the bootstrap recovery job, which
   pulls the most recent base backup from `s3://postgres-<app>-backup/`
   and replays WAL up to the latest archived segment.
4. **The gate.** The restored instance would archive into the same
   `serverName` it restored from, and the archive check refuses that.
   The bootstrap pod fails with `WAL archive check failed for server
   postgres-<app>-backup-v18: Expected empty archive`, and the Cluster
   phase reads "unrecoverable and needs manual intervention". Nothing
   is lost and nothing needs deleting. This stop is deliberate: a
   person confirms the restore point before the new timeline starts
   writing to the archive.
5. Open the gate: in `cluster.yaml`, bump
   `spec.plugins[0].parameters.serverName` to a fresh name (for example
   `postgres-<app>-backup-v18-r1`). Leave `externalClusters` pointing
   at the old name. Merge (or, mid-incident, `kubectl patch` the same
   field and commit it right after). The 2026-12-21 drill healed in
   about a minute with no delete. Expect about 20 seconds of
   `00000002.history` archive retries just after start; they clear on
   their own.
6. Cluster transitions through `Setting up primary` → `Cluster in
   healthy state`. Replicas are then created normally on `ceph-block`.
7. Once the first base backup lands under the new `serverName`, repoint
   `externalClusters[].plugin.parameters.serverName` at it, so the next
   restore starts from the new archive.
8. Restart any app that reads the generated `postgres-<app>-app` Secret
   (directly or through reflector). A restore regenerates that Secret.

If the ObjectStore's credential Secret syncs late, the phase also reads
"unrecoverable" and the bootstrap pod crash-loops on the missing Secret.
It heals by itself about three minutes after the Secret appears (drill,
2026-12-21). Don't delete anything in response.

Watch one cluster at a time:

```bash
kubectl -n databases get cluster -w
kubectl -n databases describe cluster postgres-immich | tail -50
kubectl cnpg -n databases status postgres-immich
kubectl -n databases logs -l cnpg.io/jobRole=full-recovery -f
```

### Point-in-time recovery (PITR)

To recover to a specific moment instead of "latest WAL", add a
`recoveryTarget` block to a pre-armed cluster's
`bootstrap.recovery` (e.g. `config/immich/cluster.yaml`):

```yaml
  bootstrap:
    recovery:
      source: source
      recoveryTarget:
        targetTime: "2025-12-01 00:00:00.00000+00"
```

Apply, wait for recovery to complete, then **remove the
`recoveryTarget`** in a follow-up commit so future bootstrap attempts
default to "restore latest".

### Verifying a recovery

```bash
kubectl cnpg -n databases status <cluster-name>
kubectl cnpg -n databases psql <cluster-name> -- -c '\l'
kubectl cnpg -n databases psql <cluster-name> -- -c 'SELECT pg_is_in_recovery(), now();'
```

Confirm row counts on a critical table per app (e.g. `assets` for
immich, `documents_document` for paperless). Compare against your
last known production count if you have one.

### Recovery failure modes

- **`ObjectStore` not Ready** → check the per-app secret synced
  (`kubectl -n databases get externalsecret`), and the Garage
  endpoint resolves (`kubectl -n databases run -it --rm curl
  --image=curlimages/curl -- curl -v http://garage.storage.svc.cluster.local:3900`).
- **Recovery job pulls nothing** → bucket is empty or `serverName`
  doesn't match. Check the Garage WebUI for
  `s3://postgres-<app>-backup/<serverName>/base/`.
- **Recovery job hangs on WAL replay** → likely a single corrupt WAL
  or a base backup older than the oldest WAL retained. Switch to
  PITR with `targetTime` set just past the base backup timestamp.
- **Cluster goes healthy but app reports missing rows** → you
  recovered to the latest WAL archive, which may lag behind the last
  in-flight transactions. Expected. WAL is archived on
  `archive_command`, not synchronously.
- **Cluster keeps recreating with no bootstrap** → the PVC from a
  previous attempt is still around. Delete the `Cluster`, then the
  PVCs (`kubectl -n databases delete pvc -l cnpg.io/cluster=<name>`),
  then let Flux re-create.

## Restoring app-level data that bypasses CNPG

The Immich photo library, Jellyfin media, etc. live on Longhorn or
NFS, *not* in CNPG. Recovery for those:

- **NFS-backed** (most media, Garage data) → no action; data was
  never on the cluster.
- **Longhorn `numberOfReplicas: 1`** → gone. Restore from whatever
  external backup you have for that PV (none, for media that's
  re-acquirable).
- **Longhorn `numberOfReplicas: 2+`** → also gone after a full
  destroy; the wipe runs on every node. Restore from external backup.

**Offsite-backed apps** (Immich photo library and Paperless documents) ship encrypted to AWS S3 Glacier Deep Archive via per-app rclone CronJobs — files **and** Garage-stored Postgres backups. Recovery procedure is in [`offsite_recovery.md`](offsite_recovery.md). For everything else (media, Jellyfin libraries, etc.) there is no offsite layer today — that data is rebuildable from upstream or lost in a full-site loss.

## Post-rebuild tasks

1. **Update `KUBECONFIG` GitHub Actions secret**:
   GitHub → repo Settings → Secrets and Variables → Actions → edit
   `KUBECONFIG`:

   ```bash
   cat ~/.kube/config | base64 -w0
   ```

2. **Leave the `bootstrap.recovery` blocks in place.** They're
   no-ops once the cluster exists and arm the next restore. Do finish
   step 7 of the per-cluster recovery (repoint `externalClusters` at
   the new `serverName`) once each cluster's first base backup lands.
3. **Re-suspend any Flux resources** that were suspended pre-rebuild
   (suspension state is not in Git).
4. **Verify the Ceph dashboard password**:

   ```bash
   just k8s ceph-password
   ```

5. **Watch one full backup cycle complete** for each CNPG cluster
   before considering the rebuild done. `kubectl -n databases get
   backup` should show a new entry per cluster.

## Related runbooks

- [Power Outage Recovery](power-outage.md) — kube-vip won't start;
  set the VIP manually on master1.
- [Initialization and Teardown](init_teardown.md) — prereqs and the
  bare command list.
- [Immich restore to new CNPG database](immich_cnpg.md) — only
  needed if recovering from a `pg_dump` instead of Barman.
