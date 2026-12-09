# mediacorrector

Nightly CronJob that re-encodes library video the bedroom Kodi box can't
hardware-decode into HEVC Main10, at the source's own resolution and frame
rate. It replaces av1corrector (a Go web service and Postgres database with
per-file review), which was disabled in 2026-08.

The script, image, encoder choice (VMAF) and interruption-safety design are
documented in the `containers` repo under `mediacorrector/`. This file covers
only how the cluster runs it.

## What runs

| | |
|---|---|
| Schedule | 23:00 America/New_York, `concurrencyPolicy: Forbid` |
| Window | `--max-runtime 6h`; the Job deadline is 6h15m so the script's own clean stop always wins |
| Node | the Spark (arm64, GB10): one time-sliced `nvidia.com/gpu` slot for NVENC |
| Priority | default (0): evicted before the inference path under memory pressure |
| Library | direct NFS PV, `${NFS_HOST}` / `${NFS_PATH}` from the 1Password item `av1corrector` |
| Cache | 2Gi `ceph-block` PVC at `/cache` (probe, verify and encode-speed caches) |

The job **deletes each source** once its HEVC copy has passed a full decode
verify. An interrupted run (deadline, eviction, node loss) keeps the original
and leaves no partial output; the next night resumes. The log is redacted to
formats only (`--redact`): no file names, paths or sizes.

The first night after a fresh cache probes the whole library over NFS before
encoding anything, so expect it to encode little. The probe cache is
checkpointed during the scan, so even a killed first run keeps its progress.

## Operating it

```sh
# run now, outside the schedule
kubectl -n media create job --from=cronjob/mediacorrector mediacorrector-manual

# follow it
kubectl -n media logs -f job/mediacorrector-manual
```

To pause it, set `cronjob.suspend: true` in `app/helmrelease.yaml` through
Git. A running Job is not affected; deleting that Job stops it cleanly
(its pod gets SIGTERM, which the script handles).
