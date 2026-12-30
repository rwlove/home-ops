#!/bin/sh
# Install the Git-managed Node-RED palette into the userDir (/data) before
# Node-RED starts.
#
# package.json + package-lock.json come from this app's resources/ dir (Renovate
# bumps them). The install runs only when the lockfile's sha256 differs from the
# one recorded after the last good install, so a routine restart never touches
# the npm registry.
#
# npm ci runs in a staging dir and is swapped into place only on success. If it
# fails and a previous palette exists, Node-RED starts on that one; the marker
# is not updated, so the next restart retries. With no previous palette (fresh
# volume) the failure is fatal and the kubelet retries the init container.
# TIMEOUT caps the whole install, so an unreachable registry delays Node-RED's
# start by at most that long (npm's own retries would otherwise take minutes).
set -eu
SRC="${SRC:-/opt/palette}"
DATA="${DATA:-/data}"
STAGE="$DATA/.palette-stage"
MARKER="$DATA/.palette-lock.sha256"
TIMEOUT="${TIMEOUT:-180}"

want=$(sha256sum "$SRC/package-lock.json" | cut -d' ' -f1)
have=$(cat "$MARKER" 2>/dev/null || true)
if [ "$want" = "$have" ] && [ -d "$DATA/node_modules" ]; then
  echo "palette up to date (lock $want)"
  exit 0
fi

echo "installing palette (lock $want, previous ${have:-none})"
rm -rf "$STAGE"
mkdir -p "$STAGE"
cp "$SRC/package.json" "$SRC/package-lock.json" "$STAGE/"
if ! (cd "$STAGE" && timeout -s KILL "$TIMEOUT" \
  npm ci --omit=dev --no-audit --no-fund --fetch-timeout=30000 --fetch-retries=1); then
  rm -rf "$STAGE"
  if [ -d "$DATA/node_modules" ]; then
    echo "ERROR: npm ci failed; starting Node-RED on the previous palette" >&2
    exit 0
  fi
  echo "ERROR: npm ci failed and there is no previous palette" >&2
  exit 1
fi

rm -rf "$DATA/node_modules.old"
if [ -d "$DATA/node_modules" ]; then
  mv "$DATA/node_modules" "$DATA/node_modules.old"
fi
mv "$STAGE/node_modules" "$DATA/node_modules"
cp "$STAGE/package.json" "$STAGE/package-lock.json" "$DATA/"
rm -rf "$STAGE" "$DATA/node_modules.old"
echo "$want" > "$MARKER"
echo "palette installed"
