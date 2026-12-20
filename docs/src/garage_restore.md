# Garage Substrate Restore Runbook

Recovery procedure for the Garage S3-compatible object store
deployed in this cluster. Paper runbook — verify commands against
the running deployment before executing destructive steps.

## Cluster baseline

- Deployment: `kubernetes/apps/storage/garage/`
- API endpoint: `s3.${SECRET_DOMAIN}`
- Substrate: NFS-backed PVCs on `brain`
  - `/mnt/kubernetes/garage/data/` — object data
  - `/mnt/kubernetes/garage/meta/` — Garage internal metadata
- Both directories are on `brain`'s `/mnt/kubernetes`, an XFS logical
  volume (`ssd_storage`) on a **single SATA SSD** (Samsung 870 EVO 2TB).
  There is **no RAID and no disk redundancy**: one disk failure loses the
  whole Garage substrate. This is not the `/mnt/mass_storage` RAID6 array.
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
   kubectl -n storage logs sts/garage --previous
   kubectl -n storage describe pod garage-0
   ```

2. Common causes:
   - Metadata DB corruption — Garage writes to `meta/` and a hard
     crash can leave the LMDB-style metadata wedged. Logs show
     `lmdb error: MDB_CORRUPTED`.
   - Disk full — `meta/` or `data/` directory at 100%.
   - Network partition — Garage couldn't reach its peers (in a
     multi-replica setup; this cluster runs single-replica, so
     this is rare).

3. For metadata corruption: Garage has a `garage repair` subcommand:

   ```sh
   kubectl -n storage exec sts/garage -- garage repair --yes scrub
   ```

4. For disk-full: free space on the NFS mount on brain or expand
   the underlying filesystem.
5. Pod auto-recovers once root cause is fixed.

### Scenario B — NFS substrate PVCs lost

The brain NFS mounts are gone (filesystem wipe, SSD failure, etc.).
The substrate is a single SSD with no redundancy, so a disk failure
produces exactly this scenario.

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
4. Garage starts with an empty `meta/` and `data/` — it's a fresh
   cluster from Garage's perspective.
5. Recreate buckets by reconciling Flux (the
   `objectbucketclaim.objectbucket.io/v1alpha1` resources in each
   app's manifests will re-request their buckets).
6. Restore the bucket contents from the replica on beast
   ([Replica on beast](#replica-on-beast), path 1) **before** CNPG writes
   new WAL into the empty buckets. Without the replica, only future
   backups exist and historic data needs the offsite copy.
7. Verify the `s3.${SECRET_DOMAIN}` route returns 200 from outside
   the cluster.

### Scenario C — whole-cluster rebuild (Garage redeployed fresh)

The cluster was destroyed and rebuilt. Garage HelmRelease
reconciled, but the NFS substrate on brain may or may not still
have data.

1. Check brain:

   ```sh
   ssh brain 'ls -la /mnt/kubernetes/garage/data/ /mnt/kubernetes/garage/meta/'
   ```

2. **If substrate is intact:** Garage sees the existing data + meta
   on first start, reconstitutes its bucket list automatically.
   All previous buckets and objects appear. No further action
   needed.

3. **If substrate is empty/missing:** treat as Scenario B.

The substrate is on `brain` and persists across cluster
destruction by design — that's the whole point of NFS-backed
Garage. So Scenario C is almost always "intact" in practice.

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
2. **Serve the replica directly** (fast path, **not yet drilled**). Run
   `rclone serve s3` over `/replica/current` in a temporary pod and point a
   one-off recovery `ObjectStore`'s `endpointURL` at it. Never edit a
   production `ObjectStore` for this. Whether barman-cloud restores
   cleanly against `rclone serve s3` is unverified, so prefer path 1 until
   a drill proves it.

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
