# Storage class selection

This cluster has several persistent-storage backends, layered by
durability. Pick deliberately — "just use Longhorn" or "default to
ceph-block" is rarely the right answer for new apps. The framing
below is **durability-driven**: pick the tier that matches the
worst-case the data has to survive.

## Durability hierarchy

| Tier | Survives app restart | Survives node loss | Survives Ceph cluster loss | Survives k8s cluster loss | Survives total site loss |
|---|---|---|---|---|---|
| `ceph-block` (non-CNPG) | ✓ | ✓ | ✗ | ✗ | ✗ |
| `ceph-block` + Garage (CNPG) | ✓ | ✓ | ✗ (data) ✓ (backups) | ✓ (Barman restore) | ✓ (Garage→AWS offsite) |
| `longhorn` + recurring backup | ✓ | ✓ | ✓ | ✓ (NFS restore) | ✗ |
| Garage (S3) | ✓ | ✓ | ✓ | ✓ (NFS) | ✓ (offsite rclone) |
| direct NFS | ✓ | ✓ | ✓ | ✓ | ✗ (depends on app-level shipping) |

## Decision tree

1. **Database (CNPG `Cluster`)** → **`ceph-block`** for PGData,
   paired with a `barmancloud.cnpg.io/ObjectStore` writing to Garage
   for DR. No exceptions in this cluster — every CNPG cluster follows
   this pattern; deviations require measured justification.
   Every database CR (CNPG `Cluster`, `Dragonfly`) also sets
   `priorityClassName: databases-cluster-critical` so it outranks the
   apps that depend on it (enforced by `tools/lint-db-priority.py`).

2. **Application configuration and other regenerable data** — cache,
   downloaded models, derived state, anything reconstructable from
   git/upstream/an external source/another DB — including app config
   that *could* theoretically be re-fetched on restart → **`ceph-block`**.
   Pod restarts shouldn't trigger re-fetch; `ceph-block` is the
   in-cluster-durable default.

3. **Irreplaceable data** — accumulated state, keys, history,
   anything that **cannot** be rebuilt from elsewhere → **`longhorn`**
   with the weekly + monthly recurring-backup labels applied. The
   NFS-backed backup target (`nfs://beast:/mnt/mass_storage/longhorn-backups`)
   is what makes this the durable-through-cluster-destruction tier.

4. **S3-shaped workload** (object storage API, app-level offsite
   backup targets) → **Garage** (`s3.${SECRET_DOMAIN}`).

5. **Large media on a single node, or workload needing filesystem
   semantics not exposed by `ceph-block` / Longhorn** (xfs prjquota,
   specific mount options) → **direct NFS** via per-app PV + PVC
   pattern (see `media/jellyfin/app/nfs-pvc.yaml` for a canonical
   example).

6. **Genuine scratch** — tmp dirs, build artifacts, in-memory caches
   that legitimately rebuild on every pod lifecycle — **`emptyDir`**
   or **`tmpfs`** (`type: emptyDir` in bjw-s persistence). **Not** for
   application configuration even when it looks cache-like — see
   rule 2.

7. **`hostPath`** — escape hatch only. Performance-critical workloads
   where the local-disk binding is the point. **Never** for data that
   needs to survive a pod reschedule. Document the reason next to
   the volume.

## Per-backend notes

### Rook/Ceph (`ceph-block`)

The default durable-in-cluster tier. RWO, replicated across Ceph
OSDs. Survives node loss and app restarts. **Does not survive
Ceph-cluster loss or full-cluster rebuild** — for cluster-loss
durability use Longhorn, for offsite use Garage. Provisioned
automatically by the StorageClass; just request a PVC.

Bucket access (`ObjectBucketClaim` / `ceph-bucket`) is also available
but Garage is preferred for new S3 workloads.

### Longhorn

The cluster-destruction-survivable tier. Used for **irreplaceable**
state. The chart's `backupTarget` points at
`nfs://beast:/mnt/mass_storage/longhorn-backups`, and
`recurring-jobs.yaml` defines `weekly-backups` + `monthly-backups`
(plus `daily-snapshots`, `weekly-filesystem-trim`).

> **RULE — Longhorn is static-named ONLY. Dynamic Longhorn is prohibited.**
> Every Longhorn PVC MUST pin a readable-named volume: a Longhorn `Volume`
> CR under `longhorn/volumes/`, a static PV binding it via
> `csi.volumeHandle`, and a PVC with an explicit `volumeName`. A PVC on a
> Longhorn-provisioner StorageClass **without** `volumeName` (dynamic
> provisioning → opaque `pvc-<uuid>` volume) is NOT allowed — it is neither
> greppable nor restorable by name, and it is the anti-pattern homebox +
> grocy shipped with (#15538) and had to be migrated out of (#16045). CI
> enforces this via `tools/lint-longhorn-static.py`. If the data is
> regenerable / in-cluster-durable, it belongs on **ceph-block** (the
> dynamic durable default), not Longhorn. See
> `media/jellyfin/app/longhorn-pvc.yaml` / `selfhosted/lubelogger/app/` for
> the static pattern, and
> [[reference_longhorn_dynamic_to_static_rename_via_copy]] for the migration.
>
> **ROUTE storage config to the storage-operator.** Any change to a PVC,
> PV, StorageClass, or Longhorn `Volume` CR — in a feature PR or otherwise —
> is a storage-operator decision, not a side-effect of an app add. The
> storage-operator owns the durability tier + static-volume call.

New Longhorn volumes need:

- Labeled for the recurring backup jobs to pick them up. **Important
  mechanics:** Longhorn's recurring jobs select on the *Volume CR's*
  `recurring-job-group.longhorn.io/<group>` labels, **not** the PV's.
  PV labels do not propagate to the Volume CR — Longhorn instead
  **auto-applies the `default` group** to any volume whose CR has no
  recurring-job labels, and `default` is what actually protects nearly
  every volume in this cluster (daily snapshot + weekly + monthly
  backup). `weekly-filesystem-trim` is the one job **not** aliased onto
  `default` — see the detached-volume caveat below for why. The named
  groups (`daily-snapshot`,
  `weekly-backup`, `weekly-snapshot`, `monthly-backup`) are wired into
  `longhorn/config/recurring-jobs.yaml` as functional aliases, so a
  volume whose CR *does* carry them is still covered. **Trap to avoid:**
  if a manual op (e.g. restoring a volume by re-creating the Volume CR)
  copies the PV's named labels onto the Volume CR, the volume drops out
  of auto-`default`; ensure a functional group label is present or it
  is silently un-backed-up. `tools/lint-longhorn-static.py` now fails any
  Volume CR under `longhorn/volumes/` lacking `default`, `weekly-backup` or
  `monthly-backup` set to `enabled`. This bit `paperless-data-xfs` after its
  2026-06-19 restore — see
  [[reference_longhorn_snapshot_not_crash_consistent_use_backup]].
- A **detached** volume cannot be backed up by itself (no engine to
  read from), so CronJob-only or scaled-to-zero workloads used to miss
  their window silently. **Fixed cluster-wide 2026-08-12** by setting
  `allowRecurringJobWhileVolumeDetached: true` in the Longhorn
  HelmRelease `defaultSettings`: Longhorn now auto-attaches a detached
  volume, runs the recurring job, and detaches again. Do **not** design
  around the old limitation, and do not build per-app backup glue for
  it. Upstream caveat: while auto-attached the volume is unavailable to
  workloads, so a workload starting mid-job waits for it to finish —
  only ever an issue for a volume that was already detached.
  `beets` was the volume that exposed this. Its CronJob carries
  `timeZone: America/New_York`, so `0 */12 * * *` is 04:00/16:00 **UTC**
  (~3h20m per run) and never overlapped the 00:00 UTC recurring window —
  0 of ~88 daily snapshots, not an intermittent race. **When reasoning
  about whether a volume is attached at job time, resolve the CronJob's
  `timeZone` first — the schedule string alone will mislead you.**
- **`filesystem-trim` is the exception to the auto-attach fix above.**
  Unlike backup/snapshot, the `filesystem-trim` task does **not** honor
  `allowRecurringJobWhileVolumeDetached` — Longhorn never auto-attaches
  for it, and hitting a detached volume hard-fails (exit 1) the whole
  job run, non-resumably; all 3 backoff retries re-fail the same way,
  so one detached volume breaks trim for every volume in the sweep
  (`BackoffLimitExceeded`). This is why `weekly-filesystem-trim` is the
  one job **not** aliased onto `default` (see
  `longhorn/config/recurring-jobs.yaml`) — it's opt-in only, via
  `recurring-job-group.longhorn.io/weekly-filesystem-trim` on the
  Volume CR, scoped to volumes that are reliably attached (long-running
  Deployment/StatefulSet, never CronJob-only). Confirmed cluster-wide
  2026-10-11 after `beets-config-xfs` (CronJob-backed, normally
  detached) repeatedly broke the sweep.
- **Second failure mode — retired migration rollback volumes.** A
  dynamic→static migration keeps the old dynamic volume `Retain`'d as a
  rollback copy (see any `longhorn-pvc*.yaml`). That now-permanently-
  detached orphan Volume CR still carries the `weekly-filesystem-trim`
  (and `default`) group labels it had while it was the live volume —
  nothing strips them on retirement. `default` tasks tolerate the orphan
  (they auto-attach, run, detach), but `filesystem-trim` hard-fails on it
  and poisons the whole sweep exactly as above. This recurred 2026-10-17
  once six such orphans had accumulated (forgejo + three media-pull-stack
  config vols + lubelogger + medikeep, all migrated dynamic→static in the
  2026-10 batch). **Longhorn has no volume selector that can auto-exclude
  a volume by PV phase (`Released`/absent) — group-label membership is the
  only selection mechanism — so this cannot be fixed on the RecurringJob
  side.** It is a required manual retirement step: **when you retire a
  dynamic volume during a dynamic→static migration (or leave an old
  volume behind after a restore-to-new-volume), strip its trim label from
  the Volume CR:**

  ```sh
  kubectl label volumes.longhorn.io <name> -n longhorn-system \
    recurring-job-group.longhorn.io/weekly-filesystem-trim-
  ```

- `unmapMarkSnapChainRemoved=enabled` set per-Volume to prevent
  snapshot-pinned slack.
- `dataLocality: disabled` on any volume whose workload can attach to a
  Longhorn node with no disk (today only `spark`): `best-effort` can never
  place a local replica there (phantom stopped replica +
  `LocalReplicaSchedulingFailure`). master2 had no Longhorn disk until
  2026-12-15; the volumes set to `disabled` for it can stay that way.
- `chmod 755` on `lost+found` if the app runs non-root — fresh ext4
  PVCs ship with `lost+found` at `root:root` mode-700, and non-root
  containers enumerating the root directory crash with `EACCES`.

Set `numberOfReplicas` based on the data's importance; media that
can be re-acquired runs at `1`, anything irreplaceable at `2+`.

Don't use Longhorn for generic config volumes — that's
`ceph-block`'s job (rule 2). Longhorn is specifically for data that
cannot be rebuilt from elsewhere.

### Garage (S3-compatible)

Lives at `kubernetes/apps/storage/garage/`, exposed at
`s3.${SECRET_DOMAIN}`. Use for:

- CNPG `barmancloud.cnpg.io/ObjectStore` (DB backups).
- App-level S3 workloads (anything natively speaking S3).
- Offsite-backup targets (immich/paperless rclone CronJobs).

Garage's substrate is the `garage-data` / `garage-meta` PVCs
(NFS-backed). **Do not put new workloads directly on those
StorageClasses** — if you're tempted to, you almost certainly want
Garage's S3 API instead.

### Direct NFS

Per-app PV + PVC pattern; pin `volumeName` and `nfs.server` /
`nfs.path` explicitly. Use for large media or workloads needing
specific filesystem semantics. NFS servers in use:

- **`beast`** (`NFS_HOST_2`) — primary bulk storage: media libraries
  (MP3s, pictures, Movies — the Movies export also holds the download
  client's hidden completed-download staging dir, see "Atomic-import
  staging" below), app data, **Longhorn backup target**
  (`nfs://beast:/mnt/mass_storage/longhorn-backups` — see Longhorn
  HelmRelease's `backupTarget`). `/mnt/mass_storage` is **RAID6**
  (tolerates 2-disk failure).
- **`brain`** (`NFS_HOST_0`) — secondary storage: downloads
  (`/mnt/downloads`, `/mnt/downloads-nvme`), Television media,
  **Garage substrate** (`/mnt/kubernetes/garage/{data,meta}` — see
  `kubernetes/apps/storage/garage/app/nfs-pvc.yaml`).
  `/mnt/mass_storage` is **RAID6** (md1, 6 disks, tolerates 2-disk
  failure). Brain is also the home router/gateway.
- **`security-storage`** — Frigate camera data only (clips +
  recordings, with XFS project quotas).

Both beast and brain `/mnt/mass_storage` are RAID6 — durable enough
for any tier. Server choice is workload-driven: route media (movies,
pictures, MP3s, app data) to beast; downloads and TV episodes to
brain.

Server choice is workload-driven — match the existing path layout
rather than introducing a new mount on a new server unprompted.
Backup is app-specific (immich/paperless rclone CronJobs, snapshot
retention), not provided by the tier itself.

### NFS mountOptions by workload class

When declaring a direct-NFS PV, set `mountOptions` to its workload tier's full
set up front where practical. `PersistentVolume.spec.mountOptions` is **not**
an immutable field, though — Flux server-side-apply patches it on the bound PV
in place (verified live 2026-09-24: same PV UID, PV stayed `Bound` throughout,
no delete/recreate). What changing it does **not** do automatically is remount
the volume inside any pod that already has it mounted — the running kernel NFS
mount keeps the old options until the pod recycles. So a `mountOptions` change
still needs a **rolling pod restart** to take effect, but that's ordinary
pod-recycle disruption, not a PV/PVC delete/recreate and not a Longhorn-style
maintenance window. For household-facing PVs, time the restart for low-traffic
hours (Tuesday 02:00–04:00) as a courtesy, not because the change is
destructive. For the reference pattern (`["nfsvers=4.2","nconnect=8","hard","noatime"]`)
see the already-tuned PVs at `kubernetes/apps/media/immich/app/nfs-pvc.yaml` and
`kubernetes/apps/storage/garage/app/nfs-pvc.yaml`.

| Tier | Workloads | mountOptions |
|---|---|---|
| **A — static read libraries** | media-library read mounts (movies / music / pictures) | `nfsvers=4.2`, `nconnect=8`, `hard`, `noatime`, `actimeo=600` (aggressive attr cache — files rarely change) |
| **B — active scratch / pull** | media-pull-stack scratch + completed-download mounts | `nfsvers=4.2`, `nconnect=8`, `hard`, `noatime` — **no** aggressive attr cache (apps must see file changes promptly) |
| **C — already tuned (reference)** | the photo-management app + Garage S3 substrate | `nfsvers=4.2`, `nconnect=8`, `hard`, `noatime` |

- `nconnect=8` (parallel TCP) is the biggest single-client throughput lever; the
  cluster nodes support it (kernel ≥5.3). The **Kodi boxes cannot** (kernel 4.9)
  — their levers are server-side nfsd threads + client `buffermode`.
- **Sequencing:** beast-served mounts (the media libraries + image-gen output)
  gate behind beast's nfsd `8→16` bump (don't pile parallel connections on an
  8-thread pool); brain-served mounts (download/scratch + Garage + TV) can take
  `nconnect` anytime (brain is idle, already 16 threads, 26 GB cache).
- Keep server exports `sync` (durability) — `nconnect` + threads get the speed
  without the crash-consistency risk of `async`.

## NFS export & mount reference

Internal-tier reference for the direct-NFS substrate: mount roots,
export options, UID/GID alignment, and the PV `mountOptions` end-state.
This records the **corrected** classification after the actimeo fix
(see the correction note at the bottom).

### Brain exports (`${NFS_HOST_0}` / 192.168.1.1)

All exports share the same option set:
`192.168.0.0/16(sync,wdelay,nohide,no_subtree_check,sec=sys,rw,insecure,root_squash,no_all_squash)`

| Export path | Consumers |
|---|---|
| `/mnt/mass_storage/storage/video/Television` | jellyfin (read-intent) + the TV media-manager (rw) + download client (`.staging` subdir, rw) |
| `/mnt/kubernetes` | Garage substrate |
| `/mnt/downloads/media` | download client + TV media-manager |
| `/mnt/downloads-nvme` | download client + TV media-manager |
| `/mnt/mass_storage/storage/Downloads` | download staging |

### Cluster PV mountOptions (target end-state)

| PV | Server | Path | Tier | mountOptions |
|---|---|---|---|---|
| `jellyfin-television-pv` | brain | `/mnt/mass_storage/storage/video/Television/` | **B** | `nfsvers=4.2,nconnect=8,hard,noatime` |
| `jellyfin-movies-pv` | beast | `/mnt/mass_storage/storage/video/Movies/` | **B** | `nfsvers=4.2,nconnect=8,hard,noatime` |
| `jellyfin-music-pv` | beast | `/mnt/mass_storage/storage/MP3s/` | **B** | `nfsvers=4.2,nconnect=8,hard,noatime` |
| TV media-manager television-pv | brain | (Television) | **B** | already correct |
| download-client mounts | brain | (downloads) | **B** | already correct |
| download-client staging (movies) | beast | `/mnt/mass_storage/storage/video/Movies/.staging` | **B** | `nfsvers=4.2,nconnect=8,hard,noatime` |
| download-client staging (TV) | brain | `/mnt/mass_storage/storage/video/Television/.staging` | **B** | `nfsvers=4.2,nconnect=8,hard,noatime` |

### UID/GID alignment

Group `media` (GID 1001) members: the TV media-manager (UID 1101),
the download client (UID 1106), jellyfin (UID 1111), plus the
movie/music media-managers. Files land `1101:1001` mode `0664`;
directories are `2775` with setgid, so new files inherit the `media`
group. Alignment is clean — **no** squash / anon-uid / anon-gid change
is needed on the exports (`root_squash,no_all_squash` stays as-is).

### Atomic-import staging

The download client unpacks completed movie and TV jobs into a hidden
`.staging` dir **inside** each library export (beast `Movies/.staging`,
brain `Television/.staging`), mounted into the client at
`/staging-movies` and `/staging-tv`. The media-managers already mount
each library export once at `/media`, so they see staging at
`/media/.staging` through the **same** mount and import with an atomic
`rename(2)` instead of a cross-filesystem copy. Partial copies landing
in the library are what the media server's post-import refresh tripped
on (transient NFS `EPERM` → title removed).

Rules:

- **Staging must be reachable through the same mount as the library**
  in the importer pods. Never give an importer a separate staging
  mount: two NFS mounts of dirs on the same server filesystem still
  return `EXDEV` on rename, and the import silently degrades to a copy.
- **`.ignore` lives only inside `.staging`**, never at a library root.
  The media server treats a `.ignore` as "skip this tree"; one at a
  root would drop the whole library and the removal would sync to
  every client.
- The client's category dirs and the managers' remote path mappings
  (`/staging-movies/`, `/staging-tv/` → `/media/.staging/`) are UI/API
  config, not GitOps.
- Both managers show a permanent "downloads in root folder" health
  warning (the staging dir is under the root folder). It is expected
  and does not block imports.
- Imported library files are owned by the download client's UID
  (1106, group `media`). The managers can still rename, upgrade and
  delete them because that needs only group write on the parent dir.
- The client pod now needs **both** beast and brain NFS to start.

### Correction note — actimeo dropped on media library mounts

The Tier A/B table above originally routed the movies / music / TV
read libraries to **Tier A** (`actimeo=600`, 10-min attribute cache).
That was wrong for any mount a media-manager **actively writes**:
TV, Movies, and Music are all written by the arr stack, not
static-read. The 10-min attr cache was the accelerant behind a
jellyfin bug where its realtime `LibraryMonitor` reacted to an
in-flight import write, hit a stale-attribute NFS `EPERM`, treated the
file as gone, and deleted the whole Season object. The three jellyfin
media PVs are now **Tier B** (no `actimeo`); realtime monitoring is
disabled on the jellyfin side as the primary fix. Treat any
media-manager-written NFS mount as Tier B going forward — reserve
Tier A's `actimeo=600` for genuinely static read-only libraries.

Rollout mechanics: the `mountOptions` edit merged and Flux patched all
three PVs in place — no PV/PVC deletion, no new UID, `Bound` the whole
time. The jellyfin StatefulSet was scaled to 0 and back to 1 (a brief,
authorized outage) purely to force the pod's kernel NFS mount to pick
up the new options; the PV edit alone does not touch an already-live
mount. See the mutability note in "NFS mountOptions by workload
class" above.

## What this is NOT

- A cost-optimization guide. We don't bin-pack across backends; pick
  the right tier for the data's durability needs.
- A guarantee that every existing PVC follows these rules — some
  predate the convention. Don't migrate them on a hunch; do an
  audit and capture a migration TODO before touching anything that's
  serving traffic.
