# Ceph chassis failure domain

Moves every Rook-Ceph pool from CRUSH failure domain `host` to `chassis`,
so no placement group keeps more than one copy on the machine that hosts
the beast worker VMs (worker5-8 then, worker4-7 after the 2026-12 renames). **Done 2026-12-06**: the data move ran from 16:30 to
02:16 ET (about 9 h 45 min). Afterwards all 265 PGs were `active+clean`
and none had more than one copy on `beast`. The procedure below is the
one that worked, with what was measured along the way.

## Why

worker5, worker6, worker7 and worker8 are KVM guests on one physical
server (2026-12 renames: worker7 became worker4, then worker8 became worker7; the OSDs and their data stayed). With failure domain `host`, CRUSH treats them as four independent
machines. On 2026-12-05 a `pg dump` showed 52 of the 128 `ceph-blockpool`
PGs (9 with all three copies) and 15 of the object-store EC 2+1 PGs had
two or more copies on that server. Every CNPG cluster lives on
`ceph-blockpool`, so losing that server would block I/O for about half
of them.

With `chassis`, that server is one chassis (`beast`) and each bare-metal
OSD node is its own chassis. Six chassis since master2's OSD joined
(chassis `ms01`, 2026-12-15), size 3: every PG has at most
one copy on `beast`, and taking it offline leaves every PG active (two
copies, degraded).

## How the pieces fit

- **Node labels.** `init/nodes.sh` maps each OSD node to a chassis
  (`CEPH_CHASSIS`). `just cluster ceph-chassis-labels` applies
  `topology.rook.io/chassis`; `create-cluster.sh` runs the same function
  before Flux deploys Rook.
- **Zone labels must not reuse chassis names.** Nodes also carry
  `topology.kubernetes.io/zone` (CNPG reads it from pods to pick
  cross-chassis sync standbys, and Kubernetes copies only zone and region
  onto pods, so it cannot be replaced by the chassis label). Rook reads it
  too and rejects a value that appears under both labels. Existing OSDs
  only log `Conflict: value "..." appears under both ...`, but a new OSD on
  a new chassis fails its CRUSH update (`(22) Invalid argument`). Zone
  values are therefore `zone-<chassis>`, set from rwlove/ansible host_vars
  (`playbooks/node-zone-labels.yaml`).
- **Rook reads the label only when it creates an OSD.** Existing OSD
  deployments keep `--crush-location=root=default host=<host>`. Rook
  v1.21 never re-derives that location, and Ceph's start-up
  `create-or-move` only checks that the host bucket holds the OSD, so a
  host moved under a chassis by hand stays there across OSD restarts.
- **Pool rules.** Rook creates `<pool>_chassis` rules when a pool spec's
  `failureDomain` changes (with `enableCrushUpdates: true`). It never
  updates an existing **erasure-coded** pool's rule, so the object-store
  data pool is switched by hand once.
- **No auto-out of a whole chassis.** `mon_osd_down_out_subtree_limit:
  chassis` stops the mons from marking a whole chassis out. Each
  bare-metal chassis is one OSD, and re-protecting its data onto the
  three 932 GiB OSDs would overfill them (see Capacity). A dead
  bare-metal OSD stays degraded until a human acts. A single `beast` VM
  going down still auto-outs and recovers inside its chassis.

## Capacity

Simulated from `pg dump` (straw2, approximate; Phase 0 replaces it with
`osdmaptool`):

| Scenario | 932 GiB OSDs | worker3 (1.8 TiB) | beast OSDs |
|---|---|---|---|
| Host failure domain (before) | 47-49% | 43% | 44-49% |
| Chassis, steady state | ~62% (measured 58-62%) | ~49% (measured 52%) | ~31% (measured 29-36%) |
| worker3 lost, re-protected | ~92% (over backfillfull) | — | ~33% |
| master1 or worker2 lost, re-protected | ~81% | ~57% | ~33% |
| beast lost **without** `noout` | ~95% (full) | ~61% | — |

- `ceph df` MAX AVAIL for `ceph-blockpool` drops from about 1.3 TiB to
  0.5-0.6 TiB. Nothing is lost; the small chassis bound it.
- About 460 GiB of growth before the small OSDs reach nearfull.
- Always `ceph osd set noout` before taking `beast` down.
- A sixth chassis (a new OSD node) fixes the worker3 and growth limits.
  Added 2026-12-15: master2's 2 TB OSD (chassis `ms01`). The table above
  is the five-chassis picture.
  Keep nearfull/backfillfull/full at 0.85/0.90/0.95 and size at 3.

## Procedure

All `ceph` commands run in the toolbox:
`kubectl -n rook-ceph exec -it deploy/rook-ceph-tools -- bash`.
Phases 2-5 are direct Ceph writes and each needs Robert's go.

### Freeze for the whole window

No merges touching `kubernetes/apps/rook-ceph/`, no node drains, reboots
or cordons, from Phase 1 until Phase 6. A rook operator image bump
mid-window restarts the operator and runs a full reconcile. Flux stays
running; Phase 4 needs it.

### Phase 0 — gates (read-only, same day is fine)

1. `beast` hardware: no new fatal PCIe AER, NVMe reset or
   `critical_warning` in 7 days (iDRAC SEL, `journalctl -k`, SMART).
   Otherwise postpone: the backfill loads that controller.
2. Every CNPG cluster has a base backup under 24 h old and
   `ContinuousArchiving=True`.
3. Offline simulation, no bad mappings:

   ```sh
   ceph osd getmap -o /tmp/om
   osdmaptool /tmp/om --export-crush /tmp/cm && crushtool -d /tmp/cm -o /tmp/cm.txt
   # edit /tmp/cm.txt: add chassis buckets + chassis rules, then
   crushtool -c /tmp/cm.txt -o /tmp/cm.new
   crushtool -i /tmp/cm.new --test --show-bad-mappings --num-rep 3 --rule <id>
   osdmaptool /tmp/om --import-crush /tmp/cm.new --test-map-pgs-dump
   ```

   **Peak fill, not just end state.** A source OSD frees space only
   when each PG finishes moving, so during backfill a target OSD holds
   its current data plus everything incoming. From the simulated
   mapping, per OSD: `current used + bytes of PGs gaining a copy there`
   divided by size must stay **under 0.85**. If any OSD fails this,
   no-go.

4. Save the before state: `ceph osd tree`, `ceph osd crush rule dump`,
   `ceph osd pool ls detail`, `ceph osd crush dump`, and the EC pool's
   current rule **and** erasure-code profile names (needed for
   rollback: Rook deletes the old rule once it is unused).
5. List the PGs with two or more copies on osd.3-6 (used in Phase 5).

### Phase 1 — labels (PR)

Merge the toolbox + `CEPH_CHASSIS` PR, wait for `rook-ceph-tools`, then
`just cluster ceph-chassis-labels`. Inert for existing OSDs.

Prove it: restart the operator
(`kubectl -n rook-ceph rollout restart deploy/rook-ceph-operator`), let
it finish a reconcile, and confirm all eight `rook-ceph-osd-*`
deployments keep the same `metadata.generation` and `--crush-location`
argument as recorded in Phase 0. Otherwise the first reconcile with the
labels would happen mid-change, in Phase 4.

### Phase 2 — freeze data movement

```sh
ceph balancer off
ceph osd set norebalance
ceph osd pool set noautoscale
```

Leave `nobackfill` unset so degraded recovery still works if something
fails mid-change.

### Phase 3 — CRUSH buckets

```sh
for c in master1 worker1 worker2 worker3 beast; do
  ceph osd crush add-bucket $c chassis
  ceph osd crush move $c root=default
done
for h in master1 worker1 worker2 worker3; do
  ceph osd crush move $h-<domain-dashed> chassis=$h
done
for h in worker4 worker5 worker6 worker7; do
  ceph osd crush move $h-<domain-dashed> chassis=beast
done
```

Gate: `ceph osd tree` shows five chassis; PGs are `remapped`, none
inactive or degraded.

Canary: `ceph osd add-noout osd.3`, delete the osd.3 pod, wait for it to
run, confirm `ceph osd find 3` still shows `chassis: beast`, then
`ceph osd rm-noout osd.3`. If it moved back to the root, roll back and
set `osd_crush_update_on_start: "false"` in git before retrying.

Rollback: `ceph osd crush move <host> root=default` for each host, then
`ceph osd crush rm <chassis>` for each empty chassis.

### Phase 4 — rules (PR + one manual EC switch)

Merge only after Phase 3 passes. The PR sets `failureDomain: chassis`
and `enableCrushUpdates: true` on the block pool, the CephFS data and
metadata pools, and the object-store metadata pool; adds a `.mgr`
CephBlockPool; and sets
`cephConfig.global.mon_osd_down_out_subtree_limit: chassis`.

The object-store `dataPool.failureDomain` **stays `host` in git**. Rook's
OSD disruption-budget controller takes the smallest failure domain
across all pool specs and requires a `topology-location-<domain>` label
on every OSD deployment. Rook builds that label from the OSD's
`--crush-location` argument, which never changes after creation, so the
existing OSDs only ever carry `host`. With every spec at `chassis`, the
controller errors on each reconcile and stops managing the drain PDBs.
Keeping one spec at `host` keeps it on host-level PDBs, which are
stricter than chassis ones. The live EC pool still runs on the chassis
rule below: Rook only changes a pool's rule when `enableCrushUpdates` is
set, and never for an EC pool. **On a full rebuild, the object-store
data pool comes back on a host rule; repeat the switch below.** Once
every OSD has been recreated with a chassis label, the spec can move to
`chassis`.

Then switch the existing EC pool, back to back:

```sh
ceph osd erasure-code-profile set ec21-chassis k=2 m=1 plugin=jerasure \
  technique=reed_sol_van crush-failure-domain=chassis crush-root=default
ceph osd crush rule create-erasure ceph-objectstore.rgw.buckets.data_chassis ec21-chassis
ceph osd pool set ceph-objectstore.rgw.buckets.data crush_rule \
  ceph-objectstore.rgw.buckets.data_chassis
```

Rook's unused-rule cleanup can delete a new rule before it is in use; if
the `set` fails, re-create the rule.

Gate: `ceph osd pool ls detail` shows a chassis rule on every pool, and
the operator log shows no errors from the OSD disruption-budget
controller (it groups OSDs by `topology-location-<failureDomain>`, and
no OSD carries a chassis label).

Rollback: revert the PR; for the EC pool, re-create the old rule from
the Phase 0 record (`ceph osd crush rule create-erasure <old-rule>
<old-profile>`), then `pool set ... crush_rule <old-rule>`. Nothing has
moved yet.

**After Phase 5 starts there is no cheap rollback**: only freeze
(`ceph osd set norebalance`) and fix forward, or a second full data
move.

### Phase 5 — release, in two waves

A single release peaked at 87.1% on osd.1 in the Phase 0 simulation,
above backfillfull. Releasing in two waves kept the simulated worst case
at 80.6%:

1. **Wave 1:** `ceph pg force-backfill` the PGs that free space on the
   three small bare-metal OSDs (osd.0, osd.1, osd.7) and add nothing to
   them (30 PGs here), then `ceph osd unset norebalance`. Forced PGs take
   the backfill slots first.
2. **Wave 2:** once wave 1 has finished, `ceph pg force-backfill` the
   PGs from Phase 0 step 5 that are still remapped (54 of the original
   106 here), so the copies that leave `beast` exposed move before the
   rest. The remaining PGs follow on their own.

Re-run the peak-fill check against the live map before releasing; the
measured peak was 69% on osd.1, under the 80.6% projection because
source OSDs free space as each PG finishes.

- Add a time-boxed Alertmanager silence (`--duration=14h`) for
  `CephHealthWarning`, `CephPGsUnclean` and `CephPGImbalance` only.
  Never silence `CephPGsInactive`, `CephPGUnavailableBlockingIO`,
  `CephPGsDamaged`, `CephOSDDown`, the `*Full` alerts,
  `CephPG*AtRisk` or `CephSlowOps`; any of them is the abort signal
  (`ceph osd set norebalance`, then assess).
- **The control plane shares the path.** `beast` itself has a 10 GbE
  uplink to the 10 GbE switch (switch-10), but that switch reaches the
  core switch (switch-core) over only 1 GbE links. This run used a
  **single 1 GbE link**; since 2026-12-06 the two switches are joined by
  a 2 x 1 GbE LACP LAG (switch-10 ports 1+2 to switch-core ports 25+26),
  so the figures below were measured on the single link and the ceiling
  is now about twice as high (a single flow still tops out at 1 GbE,
  because LACP hashes per flow). master1 has no 10 GbE port (1 GbE only,
  like worker2-4) and sits on the core switch, so all backfill between
  `beast` and the bare-metal OSDs crosses the inter-switch link. So does
  etcd traffic between master1 and the two etcd voter VMs on `beast`. master1's disk (osd.1, a main backfill
  target) also holds etcd. Abort on any etcd leader change,
  `NodeDiskIOSaturation` on master1, Ceph `OSD_SLOW_PING_TIME_*`,
  `MON_DOWN`, or OSDs flapping. Treat `etcdMemberCommunicationSlow` as a
  signal to throttle (below), and never silence it.
- About 2.2 TiB of writes, most of it over the single 1 GbE link. It took
  9 h 45 min. Start in the afternoon or early evening ET, outside CNPG
  base-backup windows.
- **Concurrency was capped by that link, not by Ceph.** Measured on the
  single 1 GbE link, with
  `osd_mclock_override_recovery_settings true`,
  `osd_recovery_max_active 1` and `osd_mclock_profile high_client_ops`:

  | `osd_max_backfills` | Recovery | etcd peer RTT p99 |
  |---|---|---|
  | 1 | ~64 MiB/s | 25 ms |
  | 2 | 80-135 MiB/s | 25-50 ms, rare spikes to ~200 ms |
  | 3 | 120-180 MiB/s | 100-200 ms (alert near 150 ms) |

  Run at **2**. The master2-master3 path (both on `beast`) stayed at
  25 ms throughout; every slow etcd path involved master1. Limiting only
  osd.1 to 1 backfill did not help etcd and starved the PGs waiting on
  osd.1, so don't pin a single OSD. Faster recovery needed a network
  change, not Ceph tuning. The LAG between the two switches is that
  change; re-measure `osd_max_backfills` and etcd peer RTT before
  raising it above 2. Moving master1 is not an option, because it has
  no 10 GbE port.
- **Throttle on etcd, in steps, and step back up.** When etcd peer
  RTT p99 stays over 100 ms for two one-minute samples, tighten the
  mClock recovery limit one step:

  ```sh
  ceph config set osd osd_mclock_profile custom
  ceph config set osd osd_mclock_scheduler_background_recovery_res 0.05
  ceph config set osd osd_mclock_scheduler_background_recovery_lim 0.10  # then 0.05, then 0.02
  ```

  At 0.02 and still over 150 ms, pause for 10 minutes with
  `ceph osd set norebalance`. After 30 minutes at or under 50 ms, loosen
  one step, back to 0.10 at most. Spikes come in short bursts. Without
  the step back up, one burst at 23:30 ET left recovery at 16 MiB/s for
  over an hour. Never use `high_recovery_ops`.
- **A PG finishing its backfill is briefly not `active`** while it
  re-peers. Treat an inactive PG as an abort signal only when it shows
  on two consecutive samples a minute apart; a single sample stopped
  this run once for no reason.

### Phase 6 — close

Remove the overrides (`ceph config rm osd <key>` for
`osd_mclock_profile`, `osd_mclock_scheduler_background_recovery_lim`,
`osd_mclock_scheduler_background_recovery_res`, `osd_max_backfills`,
`osd_recovery_max_active` and `osd_mclock_override_recovery_settings`).
Leave the per-OSD `osd_mclock_max_capacity_iops_ssd` values; Ceph
measured those itself. Then `ceph osd unset noscrub`,
`ceph osd unset nodeep-scrub`, `ceph osd pool unset noautoscale`,
`ceph balancer on`, and expire the silence. Re-run `smartctl` on the
bare-metal OSD drives.

Done when all PGs are `active+clean`, every pool uses a chassis rule,
zero PGs have more than one copy on osd.3-6, and every CNPG cluster is
healthy with continuous WAL archiving.

A `BLUESTORE_SPURIOUS_READ_ERRORS` warning after the move (one read that
succeeded on retry) clears when that OSD restarts. Check the drive's
SMART media errors first, then `ceph osd add-noout osd.<id>`, restart
its deployment, wait for `active+clean`, and `ceph osd rm-noout
osd.<id>`.

## Adding an OSD node later

1. Add the node to `CEPH_CHASSIS` (its own physical machine name) and run
   `just cluster ceph-chassis-labels` when it joins, even with no Ceph
   disk yet; the label is inert until Rook creates an OSD. Its zone label
   must be `zone-<chassis>` (ansible host_vars), never the bare chassis name,
   and must be in place before the OSD is created.
2. Pre-create its CRUSH buckets, so the new OSD lands at the same depth as
   the others. Otherwise Rook's location (which includes the zone) adds a
   `zone` level above the new chassis:

    ```sh
    ceph osd crush add-bucket <chassis> chassis
    ceph osd crush move <chassis> root=default
    ceph osd crush add-bucket <host>-<domain-with-dashes> host
    ceph osd crush move <host>-<domain-with-dashes> chassis=<chassis>
    ```

    Empty buckets carry no weight, so nothing moves until the OSD exists.
    The host bucket name must match Rook's (`<host>-<domain-with-dashes>`,
    as `ceph osd tree` shows for the others). Check that both sit empty
    under `root default` before going on.
3. If the node is a control-plane node, check etcd's disk headroom first
   (`etcd_disk_wal_fsync_duration_seconds` p99): an OSD on the etcd disk
   competes with it.
4. Add it to `cephClusterSpec.storage.nodes` (by `/dev/disk/by-id` path)
   only once the disk exists, and when no other backfill is in flight:
   the rebalance onto the new chassis starts at once. After the OSD is up,
   `ceph osd tree` must show it under `chassis <chassis>` > `host ...` with
   no `zone` bucket.
5. With six chassis, re-check whether `mon_osd_down_out_subtree_limit`
   should stay at `chassis`.

## Maintenance on a chassis

- `beast` offline: `ceph osd set noout` first. All PGs stay active with
  two copies. Drain order and the PDB deadlock that blocks it:
  [Beast host maintenance](beast_maintenance.md).
- One bare-metal OSD node offline (for example a disk swap):
  `ceph osd add-noout osd.<id>`. All PGs stay active; nothing backfills.
