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
| Window | `--max-runtime 8h` (done by 07:00); the Job deadline is 9h (it also counts Pending time) so the script's own clean stop always wins |
| Node | the Spark (arm64, GB10): one time-sliced `nvidia.com/gpu` slot for NVENC |
| CPU | request 1, limit 12: each file's decode-verify runs while the next file encodes, and needs ~9 cores with it |
| Priority | default (0): evicted before the inference path under memory pressure |
| Library | direct NFS PV, `${NFS_HOST}` / `${NFS_PATH}` from the 1Password item `mediacorrector` |
| Cache | 2Gi `ceph-block` PVC at `/cache` (probe, verify and encode-speed caches) |

The job **deletes each source** once its HEVC copy has passed a full verify
(stream layout, dimensions, frame rate, durations, and a complete decode). A
source whose copy can't be fully checked, or that changed since the scan, is
kept. An interrupted run (deadline, eviction, node loss) keeps the original
and leaves no partial output; the next night resumes. The log is not redacted:
it names every file the job encodes, keeps or deletes, so the operator can see
exactly what a night did. That makes it Restricted. The Vector aggregator
drops every line from this app (`drop_mediacorrector`), so the log never
reaches Loki. Read it with `kubectl logs` while the Job still exists (24 hours
after it finishes). Agents and remote models must not read it.

## Failures and paging

The script exits 0 for a normal night, including its own `--max-runtime`
stop, so `KubeJobFailed` fires only when a night needs a look:

- **exit 1**: the run aborted (e.g. the library is out of space) or another
  run holds the tree lock;
- **exit 2**: every encode failed, i.e. NVENC or the GPU slot is broken;
- **eviction or the 9h deadline**: Kubernetes fails the Job regardless of
  exit code. Nothing is lost (the in-flight encode is discarded and its
  source kept), but it means the Spark was under pressure or the pod sat
  Pending.

One bad file is reported in the log summary and does not fail the night.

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
