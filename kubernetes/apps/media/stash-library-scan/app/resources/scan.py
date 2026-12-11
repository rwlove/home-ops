#!/usr/bin/env python3
"""
Nightly targeted Stash scan: hand Stash only the files added recently.

Stash has no built-in way to pick up new library files (upstream declined
in-app filesystem watching: stashapp/stash#191, stashapp/stash#6299), and
watching from a pod can't work here anyway: the library is an NFS mount,
and inotify on an NFS client never sees files written by the server or by
other clients.

Instead this walks the read-only library mount, collects files whose
ctime falls inside the lookback window, and passes exactly those paths to
the GraphQL `metadataScan` mutation with the asset-generation flags set.
Stash hashes and generates for those files only; the rest of the library
is never rescanned.

- ctime, not mtime: `cp -p` / `rsync -a` / most file managers keep the
  source mtime, which would hide a freshly copied file from an mtime
  filter. ctime is set by the NFS server when the file lands.
- Lookback is wider than the 24h schedule so a missed or failed run is
  caught by the next one. Re-scanning an already-indexed file is cheap:
  Stash skips unchanged files and never overwrites generated assets.
- Files changed in the last SETTLE_MINUTES are left for the next run so
  a copy still in progress isn't hashed and previewed half-written.

Logs carry counts only, never file names.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

STASH_URL = os.environ.get("STASH_URL", "http://stash.media.svc.cluster.local:9999")
STASH_API_KEY = os.environ["STASH_API_KEY"]
LIBRARY_ROOT = os.environ.get("LIBRARY_ROOT", "/media")
LOOKBACK_HOURS = float(os.environ.get("LOOKBACK_HOURS", "72"))
SETTLE_MINUTES = float(os.environ.get("SETTLE_MINUTES", "10"))
POLL_INTERVAL_S = 30

# Same set as the Scan task's "generate" checkboxes in the Stash UI.
SCAN_FLAGS = {
    "scanGenerateCovers": True,
    "scanGeneratePreviews": True,
    "scanGenerateSprites": True,
    "scanGeneratePhashes": True,
    "scanGenerateThumbnails": True,
    "scanGenerateImagePhashes": True,
}

# Brief CoreDNS hiccups surface as EAI_AGAIN; this bit hardest on the old
# python:*-alpine (musl) base, which doesn't retry internally the way glibc
# (the -slim base now) does. Kept as a cheap belt-and-braces. Every call
# targets an in-cluster Service,
# and both the scan mutation and the job lookup are safe to repeat.
MAX_ATTEMPTS = 4
RETRY_BACKOFF_S = 2

TERMINAL_OK = {"FINISHED"}
TERMINAL_BAD = {"CANCELLED", "FAILED"}


def log(msg):
    print(f"[stash-library-scan] {msg}", flush=True)


def graphql(query, variables=None):
    body = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    req = urllib.request.Request(
        f"{STASH_URL}/graphql",
        data=body,
        headers={"Content-Type": "application/json", "ApiKey": STASH_API_KEY},
        method="POST",
    )
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read())
            break
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == MAX_ATTEMPTS:
                raise
        except urllib.error.URLError:
            if attempt == MAX_ATTEMPTS:
                raise
        time.sleep(RETRY_BACKOFF_S * attempt)
    if payload.get("errors"):
        raise RuntimeError(f"GraphQL error: {payload['errors']}")
    return payload["data"]


def recent_files(now):
    newest = now - SETTLE_MINUTES * 60
    oldest = now - LOOKBACK_HOURS * 3600
    found, settling = [], 0
    for dirpath, dirnames, filenames in os.walk(LIBRARY_ROOT):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            path = os.path.join(dirpath, name)
            try:
                ctime = os.stat(path).st_ctime
            except FileNotFoundError:
                continue
            if ctime > newest:
                settling += 1
            elif ctime >= oldest:
                found.append(path)
    return found, settling


def main():
    if not os.path.isdir(LIBRARY_ROOT) or not os.listdir(LIBRARY_ROOT):
        # An empty root means the NFS mount is missing, not an empty
        # library; fail loudly rather than report "nothing new".
        log(f"library root {LIBRARY_ROOT} missing or empty")
        return 1

    paths, settling = recent_files(time.time())
    log(f"{len(paths)} file(s) in the {LOOKBACK_HOURS:g}h window, {settling} still settling")
    if not paths:
        return 0

    job_id = graphql(
        "mutation($input: ScanMetadataInput!) { metadataScan(input: $input) }",
        {"input": {"paths": paths, **SCAN_FLAGS}},
    )["metadataScan"]
    log(f"queued Stash scan job {job_id}")

    while True:
        time.sleep(POLL_INTERVAL_S)
        job = graphql(
            "query($id: ID!) { findJob(input: {id: $id}) { status error } }",
            {"id": job_id},
        )["findJob"]
        if job is None:
            # Stash drops finished jobs from its queue after a while; the
            # job existed (we got an id), so treat disappearance as done.
            log(f"job {job_id} no longer listed; assuming finished")
            return 0
        if job["status"] in TERMINAL_OK:
            log(f"job {job_id} finished")
            return 0
        if job["status"] in TERMINAL_BAD:
            log(f"job {job_id} {job['status']}: {job.get('error') or 'no error message'}")
            return 1


if __name__ == "__main__":
    sys.exit(main())
