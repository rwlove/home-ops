#!/bin/sh
# Publish step of the etcd-snapshot CronJob (alpine/openssl image, busybox sh).
#
# By the time this runs, the `snapshot` init container has saved /work/etcd.db
# from the local etcd member and the `verify` init container has run
# `etcdutl snapshot status` plus a full offline `snapshot restore` on it
# (non-zero exit = corrupt = Job fails before we get here). This step compresses, ENCRYPTS, copies the result to the
# off-host NFS target, checks the copy, and prunes old files.
#
# The plaintext snapshot never leaves the pod's emptyDir: it holds every
# Secret in the cluster (Restricted tier). Only the CMS-encrypted file is
# written to NFS. The public recipient certificate comes from the
# etcd-snapshot Secret (ExternalSecret -> 1Password); the matching PRIVATE key
# is never in the cluster.
#
# No dollar-brace shell variables anywhere in this file, comments included:
# Flux postBuild envsubst runs over ConfigMap data too and fails the whole
# Kustomization on an unknown braced variable
# (see tools/lint-envsubst-shell-vars.py). Write $VAR instead.
set -eu
umask 077

SRC=/work/etcd.db
WORK=/work
DEST=/snapshots
RECIPIENT=/recipient/recipient.pem

[ -s "$SRC" ] || { echo "FATAL: no snapshot at $SRC" >&2; exit 1; }
SIZE=$(stat -c %s "$SRC")
[ "$SIZE" -gt 1048576 ] || { echo "FATAL: snapshot is implausibly small ($SIZE bytes)" >&2; exit 1; }
[ -s "$RECIPIENT" ] || { echo "FATAL: encryption recipient certificate missing or empty" >&2; exit 1; }
openssl x509 -in "$RECIPIENT" -noout >/dev/null \
  || { echo "FATAL: recipient is not a valid PEM certificate" >&2; exit 1; }
openssl x509 -in "$RECIPIENT" -noout -checkend 2592000 >/dev/null \
  || echo "WARN: recipient certificate expires within 30 days; rotate it (see docs/src/etcd_snapshots.md)" >&2
[ -w "$DEST" ] || { echo "FATAL: $DEST is not writable (check ownership of the export directory)" >&2; exit 1; }

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
NAME="etcd-snapshot-$STAMP-$NODE_NAME.db.gz.cms"
TMP="$DEST/.$NAME.tmp"

echo "snapshot: $SIZE bytes from node $NODE_NAME; publishing as $NAME"

gzip -c "$SRC" > "$WORK/etcd.db.gz"
openssl cms -encrypt -binary -stream -aes-256-cbc -outform DER \
  -in "$WORK/etcd.db.gz" -out "$WORK/$NAME" "$RECIPIENT"
# Plaintext is no longer needed; drop it (and the verify-restore scratch
# directory) before touching the network target.
rm -rf "$WORK/restore-check"
rm -f "$SRC" "$WORK/etcd.db.gz"

cp "$WORK/$NAME" "$TMP"
sync
SUM_LOCAL=$(sha256sum < "$WORK/$NAME" | cut -d' ' -f1)
SUM_REMOTE=$(sha256sum < "$TMP" | cut -d' ' -f1)
if [ "$SUM_LOCAL" != "$SUM_REMOTE" ]; then
  echo "FATAL: checksum mismatch after copy to $DEST" >&2
  rm -f "$TMP"
  exit 1
fi
mv "$TMP" "$DEST/$NAME"
echo "published $NAME ($(stat -c %s "$DEST/$NAME") bytes, sha256 $SUM_LOCAL)"

# Retention: delete files older than KEEP_DAYS, but only while at least
# MIN_KEEP files are newer than that. If snapshots had silently stopped for
# weeks, one fresh success must not wipe the last good history.
RECENT=$(find "$DEST" -maxdepth 1 -name 'etcd-snapshot-*.cms' -mtime -"$KEEP_DAYS" | wc -l)
if [ "$RECENT" -ge "$MIN_KEEP" ]; then
  find "$DEST" -maxdepth 1 -name 'etcd-snapshot-*.cms' -mtime +"$KEEP_DAYS" -exec rm -f {} + \
    || echo "WARN: retention prune failed (non-fatal)" >&2
else
  echo "WARN: only $RECENT files newer than $KEEP_DAYS days (< $MIN_KEEP); skipping prune" >&2
fi
# Leftovers from a Job killed mid-copy.
find "$DEST" -maxdepth 1 -name '.etcd-snapshot-*.tmp' -mmin +180 -exec rm -f {} + || true
echo "retained: $(find "$DEST" -maxdepth 1 -name 'etcd-snapshot-*.cms' | wc -l) snapshot file(s)"
