# etcd snapshots

Automated, encrypted, off-host etcd snapshots. This is the safety net under
every control-plane membership change (adding or retiring a control-plane
node, swapping an etcd disk, reinstalling a host that carries an etcd member).

- Manifests: `kubernetes/apps/kube-system/etcd-snapshot/`
- CronJob: `kube-system/etcd-snapshot`, every 6 hours at :15 UTC
  (`15 */6 * * *`; `etcd-defrag` runs at :00 so they never overlap)
- Alert: `EtcdSnapshotStale` / `EtcdSnapshotNeverSucceeded`

## What a run does

The Job lands on any control-plane node (no node name is hardcoded, so it
follows membership changes) and talks to that node's local etcd member over
`127.0.0.1:2379` using the same host-mounted client certificate as
`etcd-defrag`. A snapshot of any one healthy member is a complete copy of the
keyspace.

| Step | Container | What happens | Fails the Job when |
|---|---|---|---|
| 1 | `snapshot` (init) | `etcdctl snapshot save` into a node-local `emptyDir` | etcd unreachable / timeout |
| 2 | `verify-status` (init) | `etcdutl snapshot status` | file truncated or unreadable |
| 3 | `verify-restore` (init) | `etcdutl snapshot restore` into scratch space: checks the sha256 trailer and rebuilds the DB | any in-place corruption |
| 4 | `publish` | gzip, **encrypt**, copy to NFS, re-read and compare sha256, atomic rename, prune | size implausible, cert missing/invalid, NFS not writable, checksum mismatch |

The plaintext snapshot exists only in the pod's `emptyDir` and is deleted
before the copy to NFS. Only the encrypted file ever leaves the node.

Why two verify steps: `snapshot status` alone does not detect flipped bytes
inside the file (checked locally with a deliberately corrupted snapshot; it
exited 0). `snapshot restore` does detect it.

## Cadence and retention

- **Every 6 hours**, 4 snapshots/day.
- **Retention 14 days.** After a successful publish, files older than 14 days
  are deleted, but only while at least 8 files newer than 14 days exist. If the
  job had silently stopped for weeks, one fresh success will not erase the last
  good history.
- Typical size: the etcd DB is ~0.4 GB; compressed + encrypted files are
  expected to be a fraction of that (the first scheduled run will show the real
  number in the Job log). 56 files stays well under 25 GB.
- Tune via `KEEP_DAYS` / `MIN_KEEP` env vars in `cron-job.yaml`.

## Where snapshots live, and why not Garage

Target: `${NFS_HOST_0}` (brain) `/mnt/kubernetes/etcd-snapshots/`, mounted into
the Job through the `etcd-snapshots-pv` / `etcd-snapshots-pvc` static NFS volume.

- **Off beast.** Two of the three control-plane VMs and the Longhorn backup
  target live on beast; a beast loss or the beast host reinstall must not take
  the snapshots with it.
- **Readable with the cluster down.** The files are ordinary files in a
  directory on brain. Garage stores objects as hashed blocks behind an S3 API
  that is itself a pod in the cluster, so a snapshot placed in Garage cannot be
  retrieved when the API server (and therefore Garage) is down. That requirement
  rules Garage out as the primary target.
- **No credentials in the cluster.** NFS is host-based; there is no S3 key to
  mint, store or rotate.

!!! warning "Durability of the target"
    `/mnt/kubernetes` on brain sits on a single SSD logical volume, **not** on
    the RAID6 `/mnt/mass_storage` array (it is the same filesystem that holds
    the Garage substrate). It is off beast and survives a cluster loss, but it
    does not survive that one disk dying. Since 2026-12-20 the `garage-replica`
    CronJob (storage namespace) copies this directory to beast's RAID6 array
    every 6h, under `current/etcd-snapshots/` (see `garage_restore.md`, Replica
    on beast). The primary copy stays on brain, so the off-beast property
    above still holds; the beast copy covers the brain-disk loss.

## Encryption

Snapshots contain every Secret in the cluster, so they are encrypted before
they leave the node. Encryption is `openssl cms` (CMS EnvelopedData, AES-256,
RSA-4096 recipient certificate). `openssl` was chosen over `age` because it is
installed on every host you will be restoring from, so a decryption does not
depend on installing a tool in the middle of an outage; the `age` binary is
also not available in any digest-pinned image already used in this repo.

- The **public certificate** lives in 1Password (item `etcd-snapshot`, field
  `cert`) and reaches the Job through the `etcd-snapshot` ExternalSecret. It is
  not sensitive.
- The **private key** is the 1Password document `etcd-snapshot-private-key`
  in the **Kubernetes** vault (decided 2026-12-08). No ExternalSecret
  references it, so it is never synced into a Secret, but the in-cluster
  Connect token *can* read that vault. Trade-off accepted: the encryption
  protects snapshots from anyone who has only the NFS files (brain disk,
  age-move copies, a stray mount), not from someone who already holds the
  Connect token. For stronger separation, move the document to a vault no
  Connect token can read. **If the key is lost, every snapshot is
  unreadable.**
- Rotating: generate a new pair, replace the `cert` field. New snapshots use
  the new certificate; keep the old private key until the last old snapshot has
  aged out (14 days).

## One-time setup (before the first merge)

1. **Generate the keypair** on your workstation (not in the cluster):

   ```sh
   openssl req -x509 -newkey rsa:4096 -nodes -days 36500 \
     -subj "/CN=etcd-snapshot" -keyout etcd-snapshot.key -out etcd-snapshot.crt
   ```

2. **1Password** (both in the **Kubernetes** vault). Create an item named
   exactly `etcd-snapshot` with a text field named `cert` holding the full
   contents of `etcd-snapshot.crt` (PEM, including the BEGIN/END lines). Store
   the private key as a separate document, never in the `etcd-snapshot` item:

   ```sh
   op document create etcd-snapshot.key --vault Kubernetes \
     --title etcd-snapshot-private-key
   ```

   Confirm a CMS round trip with the stored copy, then `shred -u` the local
   `etcd-snapshot.key`.
3. **Directory on brain** (NFS server `${NFS_HOST_0}`). The export root
   squashes the Job's root to `nobody`, so the directory must be owned by it:

   ```sh
   ssh root@brain 'install -d -m 0700 -o 65534 -g 65534 /mnt/kubernetes/etcd-snapshots'
   ```

   `/mnt/kubernetes` is already exported, so no export change is needed.
4. Merge. Flux creates the PV/PVC, the ExternalSecret and the CronJob.
5. **Prove it with an on-demand run** (next section) and confirm the file
   appears on brain before you rely on it.

## Take a snapshot on demand

Run this immediately before any membership change:

```sh
kubectl -n kube-system create job --from=cronjob/etcd-snapshot etcd-snapshot-pre-change-$(date +%Y%m%d-%H%M)
kubectl -n kube-system wait --for=condition=complete --timeout=20m job/etcd-snapshot-pre-change-<same-name>
kubectl -n kube-system logs job/etcd-snapshot-pre-change-<same-name> -c publish
```

Success looks like `published etcd-snapshot-<UTC stamp>-<node>.db.gz.cms (<bytes>
bytes, sha256 ...)`. Confirm the file exists on brain:

```sh
ssh root@brain 'ls -lt /mnt/kubernetes/etcd-snapshots | head -5'
```

Filenames carry a UTC stamp (`YYYYMMDDTHHMMSSZ`) and the node the snapshot was
taken from. Manual runs are pruned by the same retention as scheduled ones.

## Before a control-plane membership change

Applies to: a new control-plane/etcd voter joining, a master being removed, the
master1 disk swap, and a host reinstall that carries an etcd member.

1. `EtcdSnapshotStale` is not firing and the last scheduled run is recent.
2. Take an on-demand snapshot (above) and confirm the new file on brain.
3. Confirm you can decrypt it (retrieval section, steps 1-3) at least once
   before the first membership change; after that the monthly drill covers it.
4. Proceed. After the change, take another snapshot and confirm the Job still
   schedules onto a control-plane node and publishes.

## Retrieve and decrypt with the cluster down

Nothing here needs the Kubernetes API.

1. **Find the file.** From any machine that can reach brain:

   ```sh
   ssh root@brain 'ls -lt /mnt/kubernetes/etcd-snapshots'
   ```

   Files are mode 0600 and owned by `nobody`; read them as root on brain (a
   remote NFS mount is root-squashed and will refuse). Copy the one you want:

   ```sh
   scp root@brain:/mnt/kubernetes/etcd-snapshots/<file>.db.gz.cms .
   ```

2. **Get the private key** from 1Password onto a trusted machine (tmpfs or
   similar; do not leave it on disk):

   ```sh
   op document get etcd-snapshot-private-key --vault Kubernetes \
     --out-file /dev/shm/etcd-snapshot.key
   ```

3. **Decrypt and decompress:**

   ```sh
   openssl cms -decrypt -binary -inform DER -inkey /dev/shm/etcd-snapshot.key \
     -in <file>.db.gz.cms | gunzip > etcd.db
   ```

4. **Check it** (any host with `etcdutl`, or the pinned image in the CronJob):

   ```sh
   etcdutl snapshot status etcd.db --write-out=table
   ```

   Expect a hash, revision, key count and size, exit 0.
5. **Restore** with an `etcdutl` on the same minor as the control plane's etcd
   (`kubectl -n kube-system get pods -l component=etcd -o
   jsonpath='{.items[0].spec.containers[0].image}'`; the CronJob image is held
   to that minor). It follows the standard etcd disaster recovery procedure: stop the
   kube-apiserver and etcd static pods on each control-plane node, move aside
   `/var/lib/etcd`, then `etcdutl snapshot restore etcd.db --data-dir
   /var/lib/etcd` (with the member name and `--initial-cluster` flags matching
   `/etc/kubernetes/manifests/etcd.yaml`), and restart. A multi-member restore
   must use the same snapshot file on every member. Treat the decrypted
   `etcd.db` as Restricted: it holds all Secrets. Delete it when done.

## Monthly drill

Once a month, pick the newest file, run retrieval steps 1-4 end to end, and
delete the plaintext. A snapshot you have never decrypted is only a hope.

## Alerts

| Alert | Fires when | Severity |
|---|---|---|
| `EtcdSnapshotStale` | no successful run for more than 12h (2 missed runs), for 15m | warning |
| `EtcdSnapshotNeverSucceeded` | `kube_cronjob_status_last_successful_time` absent for 13h (first-run setup incomplete) | warning |

Both are PrometheusRules in the same directory with promtool tests. Failed Jobs
are retained (3); a failed run also raises `CronJobLastRunFailed` (it clears on the next
successful run, no Job deletion needed). Alert routing
uses the cluster defaults; whether a missing safety-net snapshot should page
rather than warn is a routing decision for the observability owner.

## Troubleshooting

Read the latest run first:

```sh
kubectl -n kube-system get jobs -l app.kubernetes.io/name=etcd-snapshot
kubectl -n kube-system logs -l app.kubernetes.io/name=etcd-snapshot --all-containers --tail=50
```

| Symptom | Likely cause |
|---|---|
| Pod stuck `ContainerCreating`, event `mount.nfs ... No such file or directory` | brain directory from setup step 3 does not exist |
| Pod stuck `ContainerCreating`, event `secret "etcd-snapshot" not found` | 1Password item `etcd-snapshot` / field `cert` missing; check `kubectl -n kube-system get externalsecret etcd-snapshot` |
| `FATAL: ... is not writable` | directory not owned by 65534 on brain |
| `snapshot` init fails with TLS or connection errors | local etcd member unhealthy; the job retries on another node |
| `verify-restore` fails with `expected sha256` | corrupt snapshot; do not use it. Re-run; if it repeats, investigate the member's disk |
| `WARN: ... skipping prune` | fewer than 8 recent files; benign right after setup |

## Related

- [master1 etcd disk swap](master1_etcd_disk_swap.md)
- [Promote a worker to control plane](promote_worker_to_control_plane.md)
- [etcd Raft timers](etcd_raft_timers.md)
- [Garage restore](garage_restore.md)
