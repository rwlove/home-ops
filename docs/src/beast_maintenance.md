# Beast Host Maintenance

Operating notes for taking `beast` (the Dell R730xd) down, reinstalling or
rebooting it, and for draining a group of nodes. `beast` is a single point of
failure for a lot of this cluster, so a reboot is a planned window, never a
casual `reboot`.

Host provisioning and the window tooling live in the (private) ansible repo.
This page is the cluster side: what depends on `beast`, what to do before and
after, and what stalled the first full window.

## What depends on beast

| Dependency | Effect while beast is down |
| --- | --- |
| VMs `master3`, `worker4`, `worker5`, `worker6`, `worker7` | One etcd member and four Ceph/Longhorn workers vanish; the P40 (worker7) is unavailable |
| Ceph | `beast` is one CRUSH chassis; see [Ceph chassis failure domain](ceph_chassis_failure_domain.md). Set `noout` first |
| NFS (`/mnt/mass_storage`) | Direct-NFS consumers stall; the Longhorn backup target (`nfs://beast:/mnt/mass_storage/longhorn-backups`) is unreachable |
| Pi-hole on the host | One DNS resolver gone; the in-cluster Pi-hole ([Cluster Pi-hole](cluster_pihole.md)) and brain keep answering |
| Registry and RPM cache | The `:5000` registry and the `:8080` RPM cache are gone. Cache clients fall back to the upstream mirror |

## Current state

Updated 2026-12-08.

- **OS:** CentOS Stream 10 (was Stream 9 until 2026-12-08), headless. The
  on-board NICs are named `eno1np0` / `eno2np1` (Stream 9: `eno1` / `eno2`).
  The `virbr0` bridge port is the Stream 10 name.
- **Disks:** the OS lives on the Bay 1 SSD. The Bay 2 SSD still holds the
  Stream 9 install as a degraded mirror, bootable through the EFI entry
  `CS9-rollback-sdf` (Anaconda deletes every entry labelled "CentOS Stream", so
  the rollback entry has a different label). Re-mirroring it is deliberately
  deferred until the new install has soaked; until then, the rollback exists.
  Roll back with `efibootmgr --bootnext <CS9-rollback-sdf entry>` and a reboot.
- **Bulk data:** the RAID6 array (`md0`, LVM `raid6-array/mass_storage`,
  xfs, mounted at `/mnt/mass_storage`) was not written to by the reinstall.
- **Host services:** Pi-hole and the `:5000` registry and the RPM cache run as
  podman quadlets (`/etc/containers/systemd/`). The kickstart also installs
  Vector, `node_exporter`, Glances, etckeeper, EPEL and the RPM Fusion ffmpeg
  build.
- **Exporters:** `smartctl_exporter` (`:9633`, scraped by home-ops's static
  ScrapeConfig) currently runs as the binary unit the kickstart lays down. The
  ansible role to switch it to a podman quadlet is merged but not applied yet.
- **Passthrough:** see [NVIDIA Tesla P40](p40.md). The libvirt hostdev guard is
  merged in ansible but not yet deployed.

## Before a window

1. Ceph is `HEALTH_OK`, and `ceph osd set noout` is planned (see
   [Ceph chassis failure domain](ceph_chassis_failure_domain.md)).
2. A Longhorn backup newer than a day exists, and every CNPG cluster has a
   fresh base backup ([CNPG operations](cnpg_operations.md)).
3. Capacity: the rest of the cluster must absorb the `beast` VMs' workloads
   (about 17 cores and 53 GiB at the time of the 2026-12-08 window), or the
   scale-to-zero tier must be sized to cover the difference.
4. Alertmanager silences for the whole window, and the Longhorn
   replica-replenishment wait raised past the window so Longhorn does not
   rebuild ~45 replicas over the 1 GbE trunk ten minutes in. Both are set and
   reverted by the ansible tooling. Which alerts that silence covers, and the
   ones that suppress themselves instead, are listed in the
   [observability runbook](observability_runbook.md#hardware-and-storage-health-alerts).
5. Anything that mounts `beast` NFS and is not a Deployment/StatefulSet is
   caught too: CronJobs (for example the nightly media-library scan) are
   suspended along with their Flux owner.
6. The control plane: `master3` is an etcd member on `beast`; with the other
   two members healthy, quorum holds, but there is no fault tolerance left
   while it is down. Keep `master1` and `master2` untouched during the window.

## Drain-stall runbook: when X, do Y

Each of these stalled or failed the 2026-12-08 window. Check for them before
draining a group of nodes. Tooling to automate the first Rook, Longhorn and
image-pull items is proposed in an open ansible pull request and is **not
merged yet**; until it lands, do them by hand.

### A Flux suspend did not hold

**Symptom:** a HelmRelease or Kustomization you suspended is back to
`suspend: false`, and the workload you scaled to zero returns.

**Cause:** kustomize-controller's server-side apply cleanup removes fields
owned by any field manager whose name starts with `kubectl`, on every apply.
A suspend made with `kubectl patch` or `flux suspend` is therefore stripped.

**Do:** suspend with a server-side apply under a custom field manager, for
example `kubectl apply --server-side --field-manager=<name> -f -` with a
manifest carrying only `spec.suspend: true`. The window tooling uses the
field manager `beastgate`. Resume by applying `suspend: false` under the same
manager.

### Something scaled to zero comes back

**KEDA:** a `ScaledObject` scales its target back up. Annotate it
`autoscaling.keda.sh/paused-replicas: "0"`. The pause only holds while the
owning HelmRelease is suspended, because Flux would otherwise revert the
annotation.

**Operator-owned Deployments** (the Istio gateway, kagent worker pools) are
rescaled by their operator. Leave them out of the scale-to-zero list.

### Pods stuck in `PodInitializing` or `ImagePullBackOff` after moving

**Cause:** zot did not hold the image. Before 2026-12-16 its retention
policy deleted every image pulled by digest about a day after caching it
(see "ZOT re-downloads images it should already hold" in the failure-mode
runbooks). zot then downloaded the whole image again while cri-o waited,
and cri-o does not fall back to the upstream registry once zot has served
the image index. Its start-up scrub also saturated the 1GbE node it moved
to; scrub is now off. A single-replica workload such as the VPN pod can be
down for 10+ minutes.

**Do:** on the node the pod landed on, `crictl pull <image>` (ssh by FQDN).
The pod starts on its next retry.

### `kubectl drain` blocked by a Rook OSD PodDisruptionBudget

**Cause:** with `managePodBudgets: true` (the live setting), once one OSD host
is draining, Rook sets every other OSD host's PDB to 0 until all PGs are
`active+clean`. That never happens while a whole chassis (`beast`) is going
down, so the next drain waits forever.

**Do:** ask Ceph whether the OSDs on the node being drained are safe to stop,
from the toolbox:

```sh
ceph osd ok-to-stop <osd-id> [<osd-id> ...]
```

If it answers `ok_to_stop: true`, delete those OSD pods
(`kubectl -n rook-ceph delete pod -l app=rook-ceph-osd,ceph-osd-id=<id>`);
they go `Pending` on the cordoned node and the drain proceeds. If it answers
false, stop and read the PG states instead of forcing anything. The pools use
the `chassis` failure domain with `beast` as one chassis ; its OSDs are
the ones worker4-7 carry.

### `kubectl drain` blocked by a Longhorn `instance-manager` PDB

**Cause:** a volume stays attached through `snapshot-controller-<uuid>`
attachment tickets whose snapshots no longer exist, which keeps the
instance-manager PDB at 0.

**Do:** confirm the `VolumeSnapshot` objects named by the tickets are gone,
then remove those tickets from `spec.attachmentTickets` of
`volumeattachments.longhorn.io/<volume>` in `longhorn-system`
(`kubectl -n longhorn-system edit`). The volume detaches. Never remove a
`csi-*` ticket this way; those belong to a live attach.

### rsync exits 23 on an incremental pass

`rsync -aHAXx` of a root filesystem exits 23 on the second pass because it
cannot remove `security.selinux` from mount-point directories (SELinux
refuses). The data is fine. The capture script tolerates exactly that error
and nothing else.

## After a host reinstall

Check these when `beast` comes back on a freshly installed OS. They all
happened on 2026-12-08.

- **Bridge has no port, host unreachable (ARP incomplete on brain).** The
  restored NetworkManager keyfile pins `interface-name=eno1`, which no longer
  exists on Stream 10. From the console:
  `nmcli con mod bridge-slave-eno1 connection.interface-name eno1np0 &&
  nmcli con up bridge-slave-eno1`. Pin NICs by MAC in the kickstart.
- **`vector` failed at first boot.** It hit its start limit while the network
  was late. `systemctl reset-failed vector && systemctl restart vector`. The
  one-shot `beast-post-extras` (needs DNS) can fail the same way; re-run it.
- **`mdadm --examine` is not a membership test.** It exits 0 on a plain FAT
  EFI partition. Count md members by the superblock `UUID`, never by exit
  status.
- **iDRAC reports the one-time boot device as `vCD-DVD`** although it was set
  as `VCD-DVD`. Compare case-insensitively.
- **The installer's NFS beacon is best-effort.** Do not wait on it; ping the
  install IP and watch the console.

## Related

- [Ceph chassis failure domain](ceph_chassis_failure_domain.md): `noout`, what
  survives `beast` being down.
- [NVIDIA Tesla P40](p40.md): GPU passthrough and the hostdev guard.
- [Whole-home power outage](power-outage.md): cold start of the whole rack.
- [Storage Operations](storage_operations.md): Longhorn, Rook and Garage health.
