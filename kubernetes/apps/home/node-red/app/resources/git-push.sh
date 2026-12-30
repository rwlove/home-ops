#!/bin/sh
# Commit the Node-RED project's flow file and push it to its GitHub remote.
#
# Projects runs in workflow mode "manual": "auto" stages flows_cred.json on
# every Deploy, and that file is gitignored (credentials stay off GitHub), so
# the Deploy fails. Deploy therefore only saves files, and this sidecar commits
# the flow file (that one path, never anything else in the index) and pushes.
# Fast-forward only: it never force-pushes or pulls, and it refuses to push any
# commit that touches a credential file.
#
# REPO       project checkout on the data PVC
# FLOWS      flow file to commit, relative to REPO
# BRANCH     branch to push (same name locally and on the remote)
# INTERVAL   seconds between attempts
# GITHUB_TOKEN  fine-grained PAT scoped to the flows repo (Contents: rw).
#               Unset = idle (the ExternalSecret hasn't synced yet).
set -u
REPO="${REPO:-/data/projects/node-red-hass-flows}"
FLOWS="${FLOWS:-flows.json}"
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

# `commit -- <path>` commits only that path, whatever else is staged.
commit_flows() {
  [ -d "$REPO/.git" ] || return 0
  g diff --quiet HEAD -- "$FLOWS" && return 0
  g -c user.name=Node-RED -c user.email=node-red@localhost \
    commit --quiet -m "Update flow files" -- "$FLOWS" \
    || { echo "ERROR: commit of $FLOWS failed" >&2; return 1; }
  echo "committed $FLOWS"
}

attempt() {
  commit_flows || true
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
