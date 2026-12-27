# Garage Substrate Restore Runbook

Recovery procedure for the Garage S3-compatible object store
deployed in this cluster. Paper runbook — verify commands against
the running deployment before executing destructive steps.

## Cluster baseline

- Deployment: `kubernetes/apps/storage/garage/`
- API endpoint: `s3.${SECRET_DOMAIN}`
- Substrate:
  - `/mnt/kubernetes/garage/data/` on `brain` (NFS) — object data
  - ceph-block PVC `garage-meta-ceph` — Garage metadata (LMDB), since
    2026-12-21. LMDB must not run on NFS.
  - `/mnt/kubernetes/garage/meta/snapshots/` on `brain` (NFS) — metadata
    snapshots every 6h (last two kept). The root of
    `/mnt/kubernetes/garage/meta/` still holds the pre-migration
    metadata, including `node_key`.
- The brain paths are on `brain`'s `/mnt/kubernetes`, an XFS logical
  volume (`ssd_storage`) on a **single SATA SSD** (Samsung 870 EVO 2TB).
  There is **no RAID and no disk redundancy**: one disk failure loses all
  object data and the snapshots. This is not the `/mnt/mass_storage`
  RAID6 array.
- **Second copy:** the `garage-replica` CronJob copies every bucket (and
  the etcd snapshots, which share this disk) to beast's RAID6 array every
  6h. See [Replica on beast](#replica-on-beast).
- Storage tier (per `storage-class.instructions.md`):
  S3-compatible, used for CNPG Barman backups + app-level S3
  workloads + offsite-backup destinations.

## Buckets in use

- `postgres-<app>-backup` (one per CNPG cluster) — Barman base + WAL
- App-level workloads using S3 API (e.g. Loki object store if
  configured, Velero if deployed, etc.)
- Offsite-backup CronJobs (`immich-offsite-backup`,
  `paperless-offsite-backup`) — staging or direct write

## When to use this

- Garage pod won't start (metadata corruption)
- One or both substrate PVCs lost/corrupted
- Whole-cluster rebuild — Garage redeployed fresh, needs the NFS
  substrate re-mounted

## Recovery scenarios

### Scenario A — Garage pod crash, substrate intact

Pod is in CrashLoopBackOff but the NFS-backed PVCs are healthy.

1. Diagnose:

   ```sh
   kubectl -n storage logs deploy/garage -c app --previous
   kubectl -n storage describe pod -l app.kubernetes.io/name=garage
   ```

2. Common causes:
   - Metadata DB corruption — Garage writes to `meta/` and a hard
     crash can leave the LMDB-style metadata wedged. Logs show
     `lmdb error: MDB_CORRUPTED`.
   - Disk full — `garage-meta-ceph` or the NFS data directory at 100%.
   - Network partition — Garage couldn't reach its peers (in a
     multi-replica setup; this cluster runs single-replica, so
     this is rare).

3. For metadata corruption: Garage has a `garage repair` subcommand:

   ```sh
   kubectl -n storage exec deploy/garage -c app -- /garage repair --yes scrub
   ```

4. For disk-full: expand `garage-meta-ceph` (ceph-block allows volume
   expansion; raise the request in `meta-pvc.yaml`), or free space on
   the NFS mount on brain.
5. If the LMDB is corrupt beyond `repair`, restore it from a snapshot
   (see [Scenario D](#scenario-d--metadata-volume-lost-ceph-loss)): a
   snapshot is at most 6h old.
6. Pod auto-recovers once root cause is fixed.

### Scenario B — NFS substrate PVCs lost

The brain NFS mounts are gone (filesystem wipe, SSD failure, etc.).
The substrate is a single SSD with no redundancy, so a disk failure
produces exactly this scenario. The metadata on `garage-meta-ceph`
survives, but it indexes blocks that no longer exist.

**What this means in practice:**

- All buckets are gone from Garage. The replica on beast still holds
  every bucket as of its last successful run (at most ~6h old): restore
  from it with [Replica on beast](#replica-on-beast) before falling back to
  "only PGData survives" recovery.
- Offsite-backup staging is gone — but the offsite target (AWS
  Glacier for Immich + Paperless) is independent.
- Apps that rely on Garage for S3 storage have lost their data.

**Recovery:**

1. Rebuild the NFS substrate on brain — see brain's host-side
   recovery (not in this repo; see
   `lovenet-network-configuration/` for brain's role).
2. Recreate the NFS exports:

   ```sh
   ssh brain 'exportfs -ra && exportfs'
   # Verify /mnt/kubernetes/garage/{data,meta} are exported
   ```

3. The `nfs-pvc.yaml` resources in
   `kubernetes/apps/storage/garage/app/` reference these by NFS
   server + path. Once the exports return, the PVCs bind on next
   pod restart.
4. Start Garage fresh: with Garage scaled to 0, empty `garage-meta-ceph`
   too (destructive, so get approval). Don't keep the old metadata:
   it lists every object as present, so the copy-back in step 6 would
   skip them all. It's a fresh cluster from Garage's perspective.
5. Recreate buckets by reconciling Flux (the
   `objectbucketclaim.objectbucket.io/v1alpha1` resources in each
   app's manifests will re-request their buckets).
6. Restore the bucket contents from the replica on beast
   ([Replica on beast](#replica-on-beast), path 1) **before** CNPG writes
   new WAL into the empty buckets. A database that can't wait for the
   copy-back can be restored straight from the replica with path 2. Without the replica, only future
   backups exist and historic data needs the offsite copy.
7. Verify the `s3.${SECRET_DOMAIN}` route returns 200 from outside
   the cluster.

### Scenario C — whole-cluster rebuild (Garage redeployed fresh)

The cluster was destroyed and rebuilt. Garage HelmRelease
reconciled, but the NFS substrate on brain may or may not still
have data.

1. Check brain:

   ```sh
   ssh brain 'ls -la /mnt/kubernetes/garage/data/ /mnt/kubernetes/garage/meta/snapshots/'
   ```

2. **If the data is intact:** the metadata on `garage-meta-ceph` went
   with Ceph, so restore it from the newest snapshot with
   [Scenario D](#scenario-d--metadata-volume-lost-ceph-loss).
3. **If the data is empty/missing:** treat as Scenario B.

### Scenario D — metadata volume lost (Ceph loss)

`garage-meta-ceph` is gone or its LMDB is corrupt beyond
`garage repair`, but the object data on brain is intact. Restore the
metadata from the newest 6-hourly snapshot on brain. Steps 3 and 4 were
tested against a throwaway Garage v2.6.0 on 2026-12-21. Objects written
after the snapshot are lost from Garage's index; step 6 refills them
from the replica.

1. `flux -n storage suspend hr garage`, then
   `kubectl -n storage scale deploy garage --replicas 0`.
2. Make sure `garage-meta-ceph` exists and is empty. Flux recreates it
   from `meta-pvc.yaml` if it's missing.
3. From a pod that runs as `3000:3002` and mounts `garage-meta-pvc` at
   `/nfs` and `garage-meta-ceph` at `/meta`:

   ```sh
   S=$(ls /nfs/snapshots | tail -1)
   mkdir /meta/db.lmdb
   cp /nfs/snapshots/$S/db.lmdb /meta/db.lmdb/data.mdb   # a file, renamed
   cp -p /nfs/node_key /nfs/node_key.pub /nfs/cluster_layout \
     /nfs/data_layout /nfs/peer_list /meta/
   ```

   The snapshot is a single file named `db.lmdb`. LMDB needs it as
   `db.lmdb/data.mdb`. `node_key` is the node's identity and never
   changes. The layout files at the NFS root date from the 2026-12-21
   migration, so redo any `garage layout` change made since.
4. Delete that pod, run `flux -n storage resume hr garage`, then check
   `garage status` (node healthy) and `garage bucket list`.
5. Run `garage repair -a --yes tables`, per Garage's recovery doc.
6. Fill the gap since the snapshot from the replica on beast
   ([path 1](#restore-paths)): `rclone copy` adds only the objects
   Garage is missing.

## Replica on beast

`kubernetes/apps/storage/garage/replica/` runs the `garage-replica`
CronJob every 6h (01:30, 07:30, 13:30, 19:30 ET). With a read-only Garage
key it copies every bucket, and the etcd snapshot directory, to
`/mnt/mass_storage/kubernetes/garage-replica` on beast (RAID6):

```text
current/<bucket>/            object-for-object copy of each bucket
current/etcd-snapshots/      copy of the etcd snapshots
deleted/<YYYY-MM-DD>/<src>/  what a sync deleted or overwrote that day (14 days)
```

It is a backup, not a mirror:

- Deletes and overwrites land in `deleted/<date>/` and are kept 14 days,
  so a Barman retention mistake or a bucket purge cannot empty both copies.
- A run that would delete more than `MAX_DELETE` (5000) objects from one
  source fails instead.
- A source that lists empty while its replica does not is **refused**,
  so a Garage metadata loss is not copied over the replica.

Both of the last two fail the run, and `GarageReplicaStale` fires after
13h without a success. `GarageReplicaNeverSucceeded` covers a CronJob that
never worked.

Runs skip beast's weekly RAID check. The check starts every Sunday at 01:00 ET
and takes about 28-31h. While it runs, NFS COMMITs are slow: with async writes,
unstable pages fill the job's memory cgroup until rclone is OOMKilled, and a
`sync` mount drops to under 1 MiB/s (both seen 2026-12-27). Runs from Sunday
04:30 UTC through Monday 11:00 UTC exit with `SKIPPED`, so the Monday 07:30 ET
run is the first after the check. Set `SKIP_RAID_CHECK_WINDOW=false` on the
CronJob to force a run inside the window. If the job OOMs outside it, check
`/proc/mdstat` on beast before raising its memory limit.

### One-time setup (done 2026-12-20)

1. On beast: `mkdir -p /mnt/mass_storage/kubernetes/garage-replica`, owned
   `65534:65534`, mode 750. The existing `/mnt/mass_storage` export
   already covers it.
2. Garage key `garage-replica-ro`, granted `--read` on every bucket:

   ```sh
   kubectl -n storage exec deploy/garage -c app -- /garage key create garage-replica-ro
   kubectl -n storage exec deploy/garage -c app -- /garage bucket allow --read <bucket> --key garage-replica-ro
   ```

3. 1Password item `garage-replica` (Kubernetes vault) with
   `GARAGE_AWS_ACCESS_KEY_ID` and `GARAGE_AWS_SECRET_ACCESS_KEY`.

### New buckets

The key only sees buckets it has been granted, so **a new bucket is not
replicated until you grant it**. When provisioning a CNPG backup bucket
(or any other), also run:

```sh
kubectl -n storage exec deploy/garage -c app -- /garage bucket allow --read <bucket> --key garage-replica-ro
```

To find ungranted buckets, compare `garage bucket list` with
`garage key info garage-replica-ro`. A bucket deleted from Garage stays in
`current/` until removed by hand on beast.

### Restore paths

1. **Rebuild Garage, then copy back** (known-good tooling). Bring Garage
   back on a new substrate, recreate the keys and buckets, then for each
   bucket run, from a pod that mounts the replica PVC and has a
   write-capable key:

   ```sh
   rclone copy /replica/current/<bucket> garage:<bucket>
   ```

   Then restore CNPG clusters as usual (`cnpg_restore.md`). Copy-back time
   for ~150G over NFS has not been measured; expect hours.
2. **Serve the replica directly** (fast path, **drilled 2026-12-21**).
   Serve `current/` read-only over S3 with `rclone serve s3` and point a
   one-off recovery `ObjectStore` at it. Each `current/<bucket>/`
   directory appears as a bucket. Use this to restore a database while
   Garage is down, or to check the replica. Never edit a production
   `ObjectStore` for this.

   Drill result: `postgres-authelia` restored in about 2 minutes, and 24
   of 25 tables matched production exactly. The 25th table was short by
   exactly the rows written after that bucket's last sync. Expect the
   recovery to end at the bucket's last sync, up to ~6h before the
   outage.

   Run everything in the `databases` namespace. Its baseline
   `allow-intra-namespace` policy lets the recovery pods reach the
   server, so no CNP change is needed. Recipe (`<app>` is the cluster's
   app name):

   1. Create drill-only credentials. The server needs some; they are not
      a Garage key:

      ```sh
      kubectl -n databases create secret generic garage-replica-drill-s3 \
        --from-literal=AWS_ACCESS_KEY_ID="drill$(openssl rand -hex 8)" \
        --from-literal=AWS_SECRET_ACCESS_KEY="$(openssl rand -hex 24)"
      ```

   2. Apply a read-only PV + PVC of `current/`, the server Pod and its
      Service. Copy `nfs.server` and `mountOptions` from
      `garage-replica-pv`, set `nfs.path` to
      `/mnt/mass_storage/kubernetes/garage-replica/current`, and set
      `readOnly: true` on the PV, the PVC volume and the mount. Use the
      rclone image the CronJob pins, run as 65534 with
      `HOME=/tmp` and a `/tmp` emptyDir, and these args:

      ```yaml
      args:
        - serve
        - s3
        - --read-only
        - --addr=:8080
        - --auth-key=$(AWS_ACCESS_KEY_ID),$(AWS_SECRET_ACCESS_KEY)
        - /replica
      ```

      `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` come from the Secret
      by `secretKeyRef`. Writes return HTTP 500, as they should.

   3. Create a recovery `ObjectStore` and `Cluster`:

      ```yaml
      apiVersion: barmancloud.cnpg.io/v1
      kind: ObjectStore
      metadata:
        name: drill-replica-<app>
      spec:
        configuration:
          data: {compression: bzip2}
          wal: {compression: bzip2, maxParallel: 4}
          destinationPath: s3://postgres-<app>-backup/
          endpointURL: http://garage-replica-drill-s3.databases.svc.cluster.local:8080
          s3Credentials:
            accessKeyId: {name: garage-replica-drill-s3, key: AWS_ACCESS_KEY_ID}
            secretAccessKey: {name: garage-replica-drill-s3, key: AWS_SECRET_ACCESS_KEY}
      ---
      apiVersion: postgresql.cnpg.io/v1
      kind: Cluster
      metadata:
        name: drill-<app>
      spec:
        instances: 1
        imageCatalogRef: {apiGroup: postgresql.cnpg.io, kind: ClusterImageCatalog, name: postgresql, major: 18}
        bootstrap:
          recovery: {source: source, database: app, owner: app}
        externalClusters:
          - name: source
            plugin:
              name: barman-cloud.cloudnative-pg.io
              enabled: true
              isWALArchiver: false
              parameters:
                barmanObjectName: drill-replica-<app>
                serverName: postgres-<app>-backup-v18  # the production cluster's serverName
        storage: {size: 5Gi, storageClass: ceph-block}
        walStorage: {size: 8Gi, storageClass: ceph-block}
      ```

      Copy `imageCatalogRef`, `serverName` and the storage sizes from the
      production `Cluster`. Leave out `plugins:`, so the restored copy
      never archives WAL anywhere.

   4. Verify. Recovery restores every database in the instance, and an
      app's tables may live in a database other than `app` (authelia's
      are in `authelia`). Compare exact per-table row counts against
      production, or against what you expect.

   5. Clean up: delete the `Cluster` (its PVCs go with it), the
      `ObjectStore`, the Pod, Service, PVC and Secret, then the PV. The
      PV is read-only and `Retain`, so deleting it doesn't touch the
      replica.

   For a real outage, give the recovery `Cluster` the production name and
   spec, with `bootstrap.recovery` from this `ObjectStore`, instead of a
   drill name. Point its WAL archiving at the rebuilt Garage later, with
   a new `serverName`.

The etcd snapshots in `current/etcd-snapshots/` are the same encrypted
files as on brain; restore them per `etcd_snapshots.md`.

### Run it now

```sh
kubectl -n storage create job --from=cronjob/garage-replica garage-replica-manual-$(date +%s)
kubectl -n storage logs -f -l app.kubernetes.io/name=garage-replica
```

Progress prints every 10 minutes. Each source prints `ok`, `FAILED` or
`REFUSED`.

The copy is bound by per-file latency, not bandwidth: Garage holds ~187k
objects, mostly KB-sized WAL files. While beast's RAID6 runs its monthly
`check` scrub (`cat /proc/mdstat` on beast), each small synced write takes
seconds, and a run can crawl to well under one file per second. That's
expected; don't throttle the scrub. The next run after it finishes catches
up, since rclone resumes where the last run stopped. A `REFUSED` bucket was
emptied in Garage: if that was intended (an app was decommissioned),
remove `current/<bucket>` on beast by hand.

## Gotchas

- **Garage repair scrub takes hours** on a populated cluster.
  Schedule during low-IO window.
- **The Garage admin secret** is in 1Password
  (`Kubernetes/garage`); without it, you can't `garage` CLI into
  the running pod for repair. Verify access before you need it.
- **`s3.${SECRET_DOMAIN}` DNS** must resolve from the cluster
  internally — per memory
  `[[feedback_cilium_world_egress_split_horizon]]`, internal
  resolves go to the LB IP via bind9 split-horizon. CNPs that use
  `toEntities: world` for Garage egress silently drop. Use
  cluster-internal Service URLs (`garage.storage.svc.cluster.local`)
  in pod configs.
- **OBC (ObjectBucketClaim) hangs after a Garage rebuild** — the
  `objectbucket.io` controller cached the old bucket UUID. Delete
  the OBC + its backing secret, let Flux re-create.

## Verification checklist

After any restore:

- [ ] `kubectl -n storage get pods` shows `garage-0` Running
- [ ] `garage status` from inside the pod reports the expected
  node count + capacity
- [ ] `s3.${SECRET_DOMAIN}` route returns HTTP 200 (or expected
  S3 XML error for unauthed)
- [ ] A test `aws s3 ls --endpoint-url
  https://s3.${SECRET_DOMAIN}` succeeds with valid credentials
- [ ] CNPG clusters can write to their ObjectStores — `kubectl
  -n databases get backups` shows recent `Completed` entries

## See also

- `rook_ceph_dr.md` — independent storage tier
- `cnpg_restore.md` — Garage's primary consumer
- `offsite_recovery.md` — offsite is independent of Garage
- `storage-class.instructions.md` — when to use Garage vs other
  tiers
- Memory: `[[feedback_cilium_world_egress_split_horizon]]` — Cilium
  - split-horizon DNS gotcha when egressing to Garage
- Memory: `[[reference_glacier_verify_script_pitfalls]]` —
  adjacent gotcha for offsite verification
