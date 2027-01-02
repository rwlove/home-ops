# Rook-Ceph DR Runbook

Procedural recovery for Rook-Ceph failures in this cluster. Paper
runbook — commands are documented but **not** rehearsed; verify
against `kubectl rook-ceph -- ...` before running any destructive
step.

## Cluster baseline

- Deployment: `kubernetes/apps/rook-ceph/rook-ceph/`
- 9 OSDs, one per OSD node (master1, master2, worker1-3 and the beast
  VMs worker4-7), 3-way replication on the
  `ceph-block` pool (per `storage-class.instructions.md`)
- 5 mons (quorum 3), laid out 2/2/1 over the power domains so quorum
  survives the loss of either rack UPS, or any two nodes at once:
  worker1 + worker3 (UPS-3000 only), master2 + worker2 (UPS-1500 only)
  and one on any beast VM (beast's two PSUs are fed by both UPSes). At
  most one mon per `topology.rook.io/chassis`. The rules live in
  `placement.mon` of the CephCluster HelmRelease
- **Toolbox.** `ceph` commands below run in the toolbox
  (`kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph …`).
  If it is down, use a mon pod — see `storage_operations.md` →
  *Ceph CLI — the toolbox* for the mon-pod recipe.
- **Failure domain.** CRUSH `chassis` (since 2026-12-06), because
  worker4-7 are VMs on one physical machine. Check `ceph osd tree` for
  the current state, and `ceph_chassis_failure_domain.md` for the history.

## Tier 1 — Single OSD loss

**Symptom:** `ceph -s` shows `HEALTH_WARN`, one OSD `down/out`,
recovery in progress.

**Diagnose:**

```sh
kubectl rook-ceph -n rook-ceph -- ceph osd tree
kubectl rook-ceph -n rook-ceph -- ceph -s
kubectl -n rook-ceph get pods -l app=rook-ceph-osd | grep -v Running
```

**Recover:**

1. If the OSD pod is `CrashLoopBackOff` and the underlying disk is
   intact, deleting the pod usually self-heals after Rook re-creates
   it. Wait 5 minutes before escalating.
2. If the disk is dead, mark the OSD `out`:

   ```sh
   kubectl rook-ceph -n rook-ceph -- ceph osd out <id>
   ```

   Wait for `ceph -s` to show `recovery_io` complete (can run hours
   at ~683 KB/s — see `docs/src/cluster_upgrade.md` note about
   global recovery events). Then purge:

   ```sh
   kubectl rook-ceph -n rook-ceph -- ceph osd purge <id> --yes-i-really-mean-it
   ```

3. Edit the CephCluster CR to remove the dead device, or replace
   the disk and let Rook re-provision via auto-discovery.
4. Verify replication health: `ceph -s` reports `HEALTH_OK` and
   zero `misplaced` or `degraded` PGs.

With 3-way replication and 9 OSDs, losing one OSD is fully
tolerated. The recovery window is the only at-risk period; don't
lose a second OSD during it.

## Tier 2 — Mon quorum loss

**Symptom:** `ceph -s` hangs or reports `mon election`; pods using
ceph-block PVCs get IO errors.

**Diagnose:**

```sh
kubectl -n rook-ceph get pods -l app=rook-ceph-mon
kubectl -n rook-ceph logs deploy/rook-ceph-operator | tail -100
```

**Recover:**

This cluster runs an odd-numbered mon set (5 mons). Quorum requires
3 of 5 alive.

1. **If 3 or 4 of 5 mons alive:** quorum holds. Identify the dead mon's
   node, fix the node (reboot, replace disk), and let Rook
   re-provision. A beast mon fails over to another beast VM on its own.
   The single-UPS domains use both of their eligible hosts, so a mon on
   worker1-3 or master2 has nowhere to fail over to. If that node is
   gone for good, add a host from the **same** power domain (check
   NetBox; give it a `topology.rook.io/chassis` label) to
   `placement.mon` and let Rook fail the mon over there. See
   [promote_worker_to_control_plane.md Phase 0](promote_worker_to_control_plane.md#phase-0--move-the-ceph-mon-off-the-worker)
   for the roll caveat.
2. **If 2 or fewer of 5 mons alive:** quorum lost. Rook's `monMaxOSDChange`
   safeguard kicks in. Recovery path:
   - Identify the surviving mon (`ceph mon stat`).
   - Edit the `cephclusters.ceph.rook.io` CR to reduce mon count to
     1 temporarily.
   - Rook re-elects with the surviving mon as quorum-of-1.
   - Add mons back one at a time, verifying quorum at each step.
3. **If 0/5 mons alive:** disaster — see Tier 3.

The `kubectl rook-ceph` krew plugin has an explicit mon-quorum
recovery command (`kubectl rook-ceph mons restore-quorum <good-mon>`)
— use it before any manual quorum edit. Ceph commands below run in the
`rook-ceph-tools` pod (`kubectl -n rook-ceph exec deploy/rook-ceph-tools
-- ceph ...`). Reference:
<https://rook.io/docs/rook/v1.18/Storage-Configuration/Advanced/ceph-mon-health/>

## Tier 2b — Surplus mons stuck Pending after a count decrease

**Symptom:** after lowering `mon.count` *and* changing `placement.mon` so
the surplus mons' nodes are no longer eligible, those mons sit `Pending`.
`ceph health` reports `N/M mons down`, the CephCluster stays
`Progressing` (`Configuring Ceph Mons`), and every Flux Kustomization that
depends on `rook-ceph-cluster` reports `DependencyNotReady`.

**Why it doesn't clear by itself:** the operator's mon reconcile waits
5 min for each Pending mon, gives up, and starts again, holding the
orchestration lock throughout. The mon health checker, which would remove
the extra mons, never gets the lock. Quorum meanwhile is a bare majority
of a larger monmap, so one more mon failure stops Ceph I/O. (Seen
2026-11-21 and 2026-12-15.)

**Recover** (once the surviving mons are all in quorum, `ceph quorum_status`):

```sh
kubectl -n rook-ceph get cm rook-ceph-mon-endpoints -o yaml > mon-endpoints-backup.yaml
kubectl -n rook-ceph scale deploy rook-ceph-operator --replicas=0
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph mon remove <id>   # each surplus mon
kubectl -n rook-ceph delete deploy rook-ceph-mon-<id>
kubectl -n rook-ceph delete svc rook-ceph-mon-<id>
# edit rook-ceph-mon-endpoints: drop <id> from `data` and from `mapping.node`
kubectl -n rook-ceph scale deploy rook-ceph-operator --replicas=1
```

Leave `maxMonId` alone, so removed IDs are never reused. The CephCluster
returns to `Ready` within about a minute and the Flux cascade clears.
Avoid the situation instead: fail the surplus mons over (or remove them as
above) straight after the merge rather than waiting for Rook.

## Tier 3 — Full Ceph cluster loss

**Symptom:** all mons dead, OSDs dead, or the rook-ceph namespace
itself trashed.

**Recover:**

ceph-block is the in-cluster durable tier, **not** the
cluster-loss-survivable tier. Per `storage-class.instructions.md`,
data on ceph-block does NOT survive a Ceph cluster wipe unless it
was also being shipped offsite.

What survives:

- **CNPG cluster data** — yes, via Barman ObjectStore backups to
  Garage. Every CNPG `Cluster` in this repo has a paired
  `barmancloud.cnpg.io/ObjectStore`. Restore path: see
  `cnpg_restore.md`.
- **Longhorn-backed apps** — yes, via the backup target on
  beast NFS. Restore path: see `longhorn_restore.md`.
- **Garage substrate** — yes, via the NFS substrate (Garage's
  storage isn't ceph-block-backed). Garage stays intact.
- **Anything else on ceph-block** — no. Application configuration
  on ceph-block is regenerable (per the storage-class doc), so the
  app will reconstruct on next pod start.

**Steps:**

1. Confirm no path to recover — Tier 1 / Tier 2 procedures
   exhausted.
2. Suspend the `rook-ceph-cluster` Flux Kustomization to prevent
   automatic re-reconciliation while you assess.
3. Drain workloads using `ceph-block` PVCs:
   `kubectl get pvc -A -o yaml | yq '.items[] | select(
   .spec.storageClassName == "ceph-block") | .metadata.namespace +
   "/" + .metadata.name'` — scale them to zero.
4. Tear down the existing rook-ceph deployment per
   <https://rook.io/docs/rook/latest-release/Getting-Started/ceph-teardown/>
   — `Cluster`, `OperatorConfig`, then delete the namespace.
5. Wipe the OSD disks on each worker (Rook-Ceph teardown does NOT
   wipe disks; you must `dd if=/dev/zero of=/dev/<osd-disk>
   bs=1M count=100` on each before re-deploying).
6. Re-deploy rook-ceph: unsuspend the Kustomization, let Flux
   reconcile a fresh CephCluster.
7. Wait for `HEALTH_OK` + zero PGs in unknown state.
8. Restore data per the per-tier runbooks (CNPG → cnpg_restore.md;
   Longhorn → longhorn_restore.md).
9. Scale the drained workloads back. Apps regenerate config on
   first start.

Expect Tier 3 recovery to take 4–8 hours total: ~30 min teardown,
~30 min fresh deploy, the rest is data restore + service smoke.

## Common gotchas

- **`Drain hangs ~indefinitely on rook-ceph-osd-host-*` PDB.** A
  previous node's OSD is still degraded; Rook's per-host PDB
  blocks all OSD evictions cluster-wide. See
  `docs/src/cluster_upgrade.md`. Two options: wait for `ceph -s`
  HEALTH_OK + zero remapped/misplaced PGs, OR `kubectl delete pod
  -n rook-ceph rook-ceph-osd-N-...` directly (bypasses eviction
  API; safe with 9 OSDs + 3-way replication for the ~10-min
  recovery window).
- **OSD pods stuck on `Init:0/N`.** Usually a `lvm tag`
  mismatch on the disk after a hard power loss. Clear it with
  `ceph-volume lvm zap --osd-id <id>` — run it on the OSD's node
  (or via `kubectl rook-ceph`), not a toolbox pod (we run none) —
  then let Rook re-provision.
- **`HEALTH_WARN: mons are allowing insecure global_id reclaim`** —
  cosmetic; clear with `ceph config set mon auth_allow_insecure_global_id_reclaim false`.

## Verification checklist

After any Tier 1/2/3 recovery:

- [ ] `ceph -s` → `HEALTH_OK`
- [ ] `ceph osd tree` → all expected OSDs `up/in`
- [ ] `ceph -s` shows zero `degraded`, `misplaced`, `inactive` PGs
- [ ] A representative ceph-block PVC mounts cleanly
  (`kubectl run dr-verify --image=alpine -- sh -c "sleep 60"`
  with a PVC attached)
- [ ] No `CephClusterErrorState` PrometheusAlert firing

## See also

- `docs/src/cluster_upgrade.md` — node-drain interactions with OSD PDB
- `cnpg_restore.md` — restore CNPG data after ceph-block loss
- `longhorn_restore.md` — restore Longhorn-backed apps
- `garage_restore.md` — restore Garage (NFS-substrate, doesn't
  depend on ceph)
- Memory: `[[reference_predict_linear_sparse_data_false_positives]]` —
  PR #11755 disk-fill alerting context
