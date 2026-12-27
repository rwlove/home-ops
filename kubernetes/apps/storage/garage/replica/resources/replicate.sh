#!/bin/sh
# Copy every Garage bucket, plus the etcd snapshots, to the replica on beast.
#
# Garage keeps its data on one non-RAID SSD on brain (replication_factor 1), and
# the etcd snapshots share that disk. This job keeps a second copy on beast's
# RAID6 array, so losing that disk no longer loses every CNPG Barman archive.
# Runbook: docs/src/garage_restore.md (Replica on beast).
#
# Layout under $DEST:
#   current/<bucket>/           object-for-object copy of each bucket
#   current/etcd-snapshots/     copy of the etcd snapshot directory
#   deleted/<YYYY-MM-DD>/<src>/ anything a sync deleted or overwrote that day,
#                               kept $RETAIN_DAYS days, so a bad delete or a
#                               Barman retention mistake can't empty both copies
#
# The generated ConfigMap opts out of Flux substitution (see kustomization.yaml),
# so shell syntax here is not rewritten. Defaults come from the CronJob's env.
set -eu

: "$DEST" "$ETCD_SRC" "$RETAIN_DAYS" "$MAX_DELETE" "$BWLIMIT" "$TRANSFERS" "$SKIP_RAID_CHECK_WINDOW"

STAMP=$(date -u +%Y-%m-%d)
fail=0

# in_check_window DOW MIN: true inside beast's weekly RAID check (raid-check.timer,
# Sunday 01:00 ET, about 28-31h for the 9-disk RAID6). During the check, NFS COMMITs
# on beast slow down, so async writes pile up unstable pages until the cgroup OOMs,
# and sync writes crawl (0.2-0.9 MiB/s) past the deadline (2026-12-27). Runs inside it
# are skipped. The window is in UTC (the image has no tzdata) and covers both EST and
# EDT: Sunday 04:30 UTC to Monday 11:00 UTC, so the Monday 01:30 ET run is skipped
# and the 07:30 ET run is not. DOW is ISO (1=Mon .. 7=Sun); MIN is minutes after
# 00:00 UTC.
in_check_window() {
  [ "$1" -eq 7 ] && [ "$2" -ge 270 ] && return 0
  [ "$1" -eq 1 ] && [ "$2" -lt 660 ] && return 0
  return 1
}

if [ "$SKIP_RAID_CHECK_WINDOW" = true ]; then
  h=$(date -u +%H)
  m=$(date -u +%M)
  if in_check_window "$(date -u +%u)" $((${h#0} * 60 + ${m#0})); then
    echo "SKIPPED: inside beast's weekly RAID check window (Sun 04:30 - Mon 11:00 UTC)"
    exit 0
  fi
fi

[ -w "$DEST" ] || { echo "FATAL: $DEST is not writable (check ownership of the export directory on beast)" >&2; exit 1; }

# sync_one SRC DST NAME: mirror SRC to DST, moving deletions into the dated
# backup dir. Refuses when the source is empty but the replica is not: an empty
# source after a Garage metadata loss must not be "replicated" as a mass delete.
sync_one() {
  src=$1
  dst=$2
  name=$3
  if [ -z "$(rclone lsf --max-depth 1 "$src" 2>/dev/null)" ] && [ -d "$dst" ] && [ -n "$(ls -A "$dst")" ]; then
    echo "REFUSED $name: source lists empty but the replica is not; not syncing" >&2
    fail=1
    return 0
  fi
  if rclone sync "$src" "$dst" \
    --backup-dir "$DEST/deleted/$STAMP/$name" \
    --max-delete "$MAX_DELETE" \
    --bwlimit "$BWLIMIT" \
    --checkers 16 \
    --transfers "$TRANSFERS" \
    --stats 10m \
    --stats-one-line \
    --stats-log-level NOTICE \
    --log-level NOTICE; then
    echo "ok $name"
  else
    echo "FAILED $name" >&2
    fail=1
  fi
}

buckets=$(rclone lsf garage: --dirs-only | sed 's:/$::')
if [ -z "$buckets" ]; then
  echo "FATAL: the replica key can list no buckets" >&2
  exit 1
fi
echo "===== replica run $STAMP: $(echo "$buckets" | wc -l) buckets ====="

for b in $buckets; do
  sync_one "garage:$b" "$DEST/current/$b" "$b"
done

sync_one "$ETCD_SRC" "$DEST/current/etcd-snapshots" etcd-snapshots

# Prune dated deletion dirs older than RETAIN_DAYS. Names are compared as
# YYYY-MM-DD strings, so only directories in that exact shape are touched.
cutoff=$(date -u -d "@$(($(date +%s) - RETAIN_DAYS * 86400))" +%Y-%m-%d)
if [ -d "$DEST/deleted" ]; then
  for d in "$DEST"/deleted/*; do
    [ -d "$d" ] || continue
    day=$(basename "$d")
    case "$day" in
      [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) ;;
      *) continue ;;
    esac
    if [ "$day" \< "$cutoff" ]; then
      echo "prune deleted/$day (older than $RETAIN_DAYS days)"
      rm -rf "$d"
    fi
  done
fi

if [ "$fail" -ne 0 ]; then
  echo "===== replica run $STAMP finished WITH FAILURES =====" >&2
  exit 1
fi
echo "===== replica run $STAMP complete ====="
