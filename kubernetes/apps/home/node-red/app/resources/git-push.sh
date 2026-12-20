#!/bin/sh
# Push the Node-RED project repo to its GitHub remote.
#
# Node-RED commits on every Deploy (Projects workflow mode "auto") but has no
# auto-push, so this sidecar pushes what it committed. Fast-forward only: it
# never force-pushes, never pulls, never touches the working tree or index,
# and it refuses to push any commit that touches a credential file.
#
# REPO       project checkout on the data PVC
# BRANCH     branch to push (same name locally and on the remote)
# INTERVAL   seconds between attempts
# GITHUB_TOKEN  fine-grained PAT scoped to the flows repo (Contents: rw).
#               Unset = idle (the ExternalSecret hasn't synced yet).
set -u
REPO="${REPO:-/data/projects/node-red-hass-flows}"
BRANCH="${BRANCH:-main}"
INTERVAL="${INTERVAL:-600}"

# The token is handed to git through GIT_ASKPASS at call time, so it is never
# written to disk or into the remote URL.
export HOME=/tmp/git-home
mkdir -p "$HOME"
cat > "$HOME/askpass" <<'ASKPASS'
#!/bin/sh
case "$1" in
  Username*) echo x-access-token ;;
  *) echo "$GITHUB_TOKEN" ;;
esac
ASKPASS
chmod 700 "$HOME/askpass"
export GIT_ASKPASS="$HOME/askpass" GIT_TERMINAL_PROMPT=0

g() { git -C "$REPO" -c safe.directory="$REPO" -c credential.helper= "$@"; }

attempt() {
  if [ -z "${GITHUB_TOKEN:-}" ]; then
    echo "GITHUB_TOKEN unset; idle"
    return 0
  fi
  if [ ! -d "$REPO/.git" ]; then
    echo "ERROR: no git repo at $REPO" >&2
    return 1
  fi
  g fetch --quiet origin "$BRANCH" || { echo "ERROR: fetch failed" >&2; return 1; }
  ahead=$(g rev-list --count "origin/$BRANCH..$BRANCH")
  behind=$(g rev-list --count "$BRANCH..origin/$BRANCH")
  if [ "$behind" -gt 0 ]; then
    echo "ERROR: local $BRANCH is $behind behind and $ahead ahead of origin; fast-forward only, not pushing" >&2
    return 1
  fi
  [ "$ahead" -gt 0 ] || return 0
  bad=$(g log --format= --name-only "origin/$BRANCH..$BRANCH" \
    | grep -E '(^|/)([^/]*_cred\.json|\.config\.[^/]*\.json)$' | sort -u)
  if [ -n "$bad" ]; then
    echo "ERROR: refusing to push; unpushed commits touch credential files:" >&2
    echo "$bad" >&2
    return 1
  fi
  g push --quiet origin "$BRANCH:$BRANCH" || { echo "ERROR: push failed" >&2; return 1; }
  echo "pushed $ahead commit(s)"
}

while :; do
  attempt || true
  sleep "$INTERVAL"
done
