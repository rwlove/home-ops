# Whole-home power outage / cold-start recovery

This page covers the rack's graceful shutdown on a power outage, the recovery
after it, and how to test the whole chain. The kube-vip cold-start fix is one
recovery step ([VIP step](#recovery)).

## Shutdown design

The router host (brain) is the NUT primary for both rack UPSes (APC SMT units
with network management cards). Every other physical host runs `upsmon` as a
secondary. The NUT side, with its config, is in the `lovenet-network-configuration`
repo (`nut/README.md`).

| Step | Trigger | What happens |
|---|---|---|
| 1 | Either UPS goes on battery | `UPSOnBattery` fires after 1 min. The GPU node's `upsmon` starts a 5 min timer and sheds that node if mains is still out |
| 2 | Runtime remaining under 660 s (11 min) on either UPS | The NUT primary raises FSD. The threshold is set in NUT (`override.battery.runtime.low`), not on the UPS |
| 3 | FSD | Every secondary shuts down at once. On each k8s node the kubelet stops pods in priority tiers (below); beast shuts its VMs down first |
| 4 | Hosts going dark | The router waits (cap 360 s) until every physical host stops answering ping, then tells each UPS to power-cycle its outlets, then powers itself off |
| 5 | Mains returns | The UPS restores its outlets after its off delay; BIOS "power on after AC loss" boots every host |

Kubelet shutdown tiers (details and rollout in [Kubelet tuning](kubelet_tuning.md#graceful-node-shutdown)):

| Tier (priority from) | Grace | Stops |
|---|---|---|
| 0 | 60 s | Default apps |
| 100000 | 45 s | Databases and the home, media and GPU tiers |
| 1000000000 | 20 s | Longhorn |
| 2000000000 | 20 s | Ceph and the system pods |

Total 145 s per node, in parallel across nodes. The kubelet sets logind
`InhibitDelayMaxSec` to that total itself.

Expected timeline from FSD (T0), against the 11 min budget:

| T0 + | Event |
|---|---|
| 0 | FSD seen on every host; kubelets start tier 0 |
| about 2.5 min | Kubelets finish all tiers; k8s nodes power off |
| about 5 min | beast finishes its VMs and powers off |
| up to 6 min | The router stops waiting, sends the outlet power-cycle, powers off |
| 11 min | Budget ends; the UPS would be empty |

These are design numbers until the [end-to-end test](#end-to-end-test) has
measured them. If a step overruns, raise the low-runtime threshold rather than
shaving a tier.

### Alerts

| Alert | Meaning |
|---|---|
| `UPSOnBattery` / `UPSLowRuntime` | An outage is in progress |
| `UPSRuntimeBelowShutdownBudget` | A UPS is online and charged but reports under 21 min of runtime (the 11 min budget plus 10) for 1 h. An aging battery or a load increase will turn the next outage into an immediate shutdown. Check the battery replace indicator, the last self-test and the load |
| `NutDaemonDown` | `nut-server` or `nut-monitor` is not active on the router host for 10 min. The rack will not shut down gracefully until it is back |
| `NutClientNotLoggedIn` | A NUT secondary has not been logged in to the router host's upsd for a UPS for 15 min. That host will lose power with the UPS instead of shutting down. Its upsmon died or it can't reach upsd. On the host: `pgrep -a upsmon`, `journalctl -u nut-monitor`, and `/var/lib/node_exporter/textfile/nut_client.prom` (beast: `/var/lib/prometheus/node-exporter/`) |
| `NutClientMissing` | A NUT secondary's node-exporter is up but it exports no `nut_client_*` metrics for 30 min (the role never ran, or the textfile directory is wrong), so the two alerts around this one can't see it |
| `NutClientMetricsStale` | A secondary's `nut-client-metrics` timer (ansible `server/nut_client`) has not written for over 10 min, so the alert above is blind for that host |

`ups:runtime_minutes:min` (recording rule) is the lowest runtime across both
UPSes, for dashboards.

## Recovery after a graceful shutdown

Work in this order. Do not start workloads before the storage checks.

1. **Control plane reachable.** If the API server does not answer, attach the
   VIP by hand: the [VIP step](#recovery) below.
2. **Ceph.** From the toolbox
   (`kubectl -n rook-ceph exec -it deploy/rook-ceph-tools -- bash`), wait
   for all OSDs up and `ceph -s` to show quorum and PGs recovering. If the
   `noout` flag is set (`ceph osd dump | grep flags`), clear it once all OSDs
   are up: `ceph osd unset noout`. Do not leave it set; a real OSD loss would
   then never rebalance.
3. **Longhorn volumes.** After a clean shutdown the XFS volumes mount
   normally. A pod stuck in `ContainerCreating` with a mount `exit status 32`
   means a dirty XFS log (the shutdown was not clean for that volume). Do not
   reach for `xfs_repair -L` first: it zeroes the log and discards unflushed
   writes, which silently rewound a busy SQLite config volume before. Order of
   preference: try a normal mount, then `xfs_repair` without `-L`, then revert
   the volume to its last good snapshot ([Longhorn restore](longhorn_restore.md)
   and "Stateful data integrity across reboots" in
   [Cluster upgrade](cluster_upgrade.md)); `-L` is the last resort.
4. **Nodes.** `kubectl get nodes`; uncordon any node left cordoned
   (`kubectl uncordon <node>`). Pods that the kubelet stopped show as `Failed`
   `Terminated`; their controllers replace them and the pod GC removes the
   leftovers.
5. **Databases.** Every CNPG cluster at its full instance count and healthy
   before you judge the apps ([CNPG operations](cnpg_operations.md)).
6. **Alerts.** Expect `UPSOnBattery` to resolve and the NUT alerts to clear.
   Anything still firing after 15 min is real.

## End-to-end test

Run this before trusting the design, and again after any change to the
threshold, the kubelet tiers or the UPS outlet settings. Do it with Rob
present, off-hours, because it takes the whole rack down.

Never run a UPS runtime calibration instead: it deep-discharges the battery
and says nothing about the shutdown chain.

1. Check the starting point: both UPSes online and 100% charged, no active
   alerts, Ceph `HEALTH_OK`, all PGs `active+clean`, CNPG clusters healthy.
2. On the NUT primary, temporarily raise `override.battery.runtime.low` in
   `ups.conf` (and reload the drivers) high enough that FSD fires soon after
   the cords come out, for example to a value just under the current runtime.
   Write down the original value (660). This shortens the test; it does not
   change which steps run.
3. Pull both UPS input cords. Note the clock time.
4. Time each tier on a representative k8s node, from the kubelet log
   (`journalctl -u kubelet`): FSD seen, tier 0 done, tier 1e5 done, Longhorn
   done, Ceph done, power off. Time beast's VM shutdown and the router's wait.
5. Confirm the router sent the outlet power-cycle (its log and the UPS event
   log) and that each UPS cut its outlets after its off delay.
6. Plug the cords back in. Confirm every host boots by itself (BIOS power on
   after AC loss) and the UPS restores its outlets.
7. Run the [recovery](#recovery-after-a-graceful-shutdown) and record how long
   until the cluster is healthy.
8. Reset `override.battery.runtime.low` to 660 and reload the drivers. Verify
   with `upsc <ups>@localhost battery.runtime.low`.
9. Compare the measured times to the design timeline above. If the k8s nodes or
   beast finish later than planned, adjust the threshold or the tiers and test
   again.

After a full power outage where every node power-cycled at once, `kube-vip` may fail to come up cleanly — its static-pod manifest depends on the control-plane VIP (`192.168.6.1`) being reachable, but the VIP itself is owned by `kube-vip`. Chicken-and-egg.

The fix: manually attach the VIP to `master1`'s physical interface so the apiserver becomes reachable. Once apiserver is up, `kube-vip` reconciles and re-takes ownership of the VIP automatically.

## Recovery

SSH into `master1` and add the VIP to the primary interface:

```sh
ssh root@master1.${SECRET_DOMAIN}
ip addr add 192.168.6.1/32 dev $(ip -br -4 route show default | awk '{print $5}')
```

The interface auto-detection picks whatever holds the default route — currently `enp1s0` on every control-plane node, but the detection makes this resilient to NIC swaps and OS rebuilds.

Confirm it stuck:

```sh
ip -br -4 addr show | grep 192.168.6.1
curl -k https://192.168.6.1:6443/healthz   # apiserver responds
```

Within ~60 seconds, `kube-vip` pods should come up and you can delete the temporary VIP — or just leave it; `ip addr add` is non-persistent and disappears on the next reboot.

## Why it happens

- `kube-vip` runs as a static pod on each control-plane node, managed by kubelet, not by the apiserver.
- It advertises the control-plane VIP in **ARP mode** (`--arp`, see [`init/kube-vip.sh`](https://github.com/rwlove/home-ops/blob/main/init/kube-vip.sh)), not BGP. (Cilium BGP in this cluster advertises LoadBalancer *service* IPs — a separate plane.) During cold boot the VIP attach can race against kubelet bringing up the static pod.
- Once the VIP is up *anywhere*, every node's kubelet can talk to the apiserver and the rest cascades.

## Related

- [Cluster Rebuild](cluster_rebuild.md) — for the case where the cluster genuinely needs to be reinitialized rather than just nudged.
