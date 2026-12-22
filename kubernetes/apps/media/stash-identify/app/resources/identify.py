#!/usr/bin/env python3
"""
Nightly Stash Identify: fill in metadata for scenes that have none.

The nightly library scan only registers, fingerprints and generates assets
for new files; it never looks them up. This runs Stash's Identify task
(`metadataIdentify`) on scenes that have no stash-box ID yet, matching
their fingerprints against every stash-box endpoint configured in Stash
(Settings -> Metadata Providers), in the configured order. Adding or
reordering an endpoint in the UI changes what this matches against with
no code change.

Candidates, picked fresh from Stash each run (no state kept here):

- every unmatched scene created in the last NEW_DAYS days. New releases
  often reach stash-box a few days late, so a new scene is retried
  nightly for that long;
- one slice of the older unmatched backlog: scenes whose ID modulo
  BACKLOG_BUCKETS equals today's day number modulo BACKLOG_BUCKETS. The
  whole backlog is retried once every BACKLOG_BUCKETS days at a steady,
  small nightly load on the endpoints.

Identify options: fields MERGE (a value already set, e.g. a hand-entered
title, is never overwritten; performers/tags are added to), missing
performers/studios/tags are created, scenes are never marked organized,
and a fingerprint that matches several remote scenes is skipped and
tagged MULTI_MATCH_TAG for manual review.

Optional SCRAPER_IDS (comma-separated scraper IDs) appends scrapers as
fallback sources after the stash-boxes; empty by default because a
fragment scraper matches on names, not fingerprints, and can mis-match.

Logs carry counts only, never titles or file names.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

STASH_URL = os.environ.get("STASH_URL", "http://stash.media.svc.cluster.local:9999")
STASH_API_KEY = os.environ["STASH_API_KEY"]
NEW_DAYS = float(os.environ.get("NEW_DAYS", "7"))
BACKLOG_BUCKETS = int(os.environ.get("BACKLOG_BUCKETS", "28"))
MULTI_MATCH_TAG = os.environ.get("MULTI_MATCH_TAG", "Identify: multiple matches")
SCRAPER_IDS = [s.strip() for s in os.environ.get("SCRAPER_IDS", "").split(",") if s.strip()]
DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
POLL_INTERVAL_S = 30

# Every call targets an in-cluster Service and is safe to repeat; retry
# brief DNS/connection blips the same way the library scan does.
MAX_ATTEMPTS = 4
RETRY_BACKOFF_S = 2

TERMINAL_OK = {"FINISHED"}
TERMINAL_BAD = {"CANCELLED", "FAILED"}

UNMATCHED_QUERY = """
query {
  findScenes(
    filter: {per_page: -1}
    scene_filter: {stash_id_endpoint: {modifier: IS_NULL}}
  ) { count scenes { id created_at } }
}"""


def log(msg):
    print(f"[stash-identify] {msg}", flush=True)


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
            with urllib.request.urlopen(req, timeout=120) as resp:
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


def parse_time(value):
    # Stash returns RFC 3339, e.g. 2026-12-22T08:12:00-05:00 or ...Z.
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def pick_candidates(scenes, now):
    new_cutoff = now - NEW_DAYS * 86400
    bucket = int(now // 86400) % BACKLOG_BUCKETS
    new, backlog = [], []
    for s in scenes:
        if parse_time(s["created_at"]) >= new_cutoff:
            new.append(s["id"])
        elif int(s["id"]) % BACKLOG_BUCKETS == bucket:
            backlog.append(s["id"])
    return new, backlog


def sources():
    boxes = graphql("query { configuration { general { stashBoxes { endpoint } } } }")
    out = [{"source": {"stash_box_endpoint": b["endpoint"]}}
           for b in boxes["configuration"]["general"]["stashBoxes"]]
    out += [{"source": {"scraper_id": sid}} for sid in SCRAPER_IDS]
    return out


def multi_match_tag_id():
    found = graphql(
        "query($n: String!) { findTags(tag_filter: {name: {value: $n, modifier: EQUALS}}) { tags { id } } }",
        {"n": MULTI_MATCH_TAG},
    )["findTags"]["tags"]
    if found:
        return found[0]["id"]
    if DRY_RUN:
        return None
    return graphql("mutation($n: String!) { tagCreate(input: {name: $n}) { id } }", {"n": MULTI_MATCH_TAG})["tagCreate"]["id"]


def tagged_count(tag_id):
    if tag_id is None:
        return 0
    return graphql(
        "query($t: [ID!]) { findScenes(scene_filter: {tags: {value: $t, modifier: INCLUDES}}) { count } }",
        {"t": [tag_id]},
    )["findScenes"]["count"]


def wait_for(job_id):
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
            return True
        if job["status"] in TERMINAL_OK:
            log(f"job {job_id} finished")
            return True
        if job["status"] in TERMINAL_BAD:
            log(f"job {job_id} {job['status']}: {job.get('error') or 'no error message'}")
            return False


def main():
    srcs = sources()
    if not srcs:
        log("no stash-box endpoints configured in Stash and no SCRAPER_IDS; nothing to identify against")
        return 1

    unmatched = graphql(UNMATCHED_QUERY)["findScenes"]
    new, backlog = pick_candidates(unmatched["scenes"], time.time())
    ids = new + backlog
    log(f"{unmatched['count']} unmatched scene(s); {len(new)} new (<{NEW_DAYS:g}d) + "
        f"{len(backlog)} backlog (slice of 1/{BACKLOG_BUCKETS}) to identify against {len(srcs)} source(s)")
    if not ids:
        return 0

    tag_id = multi_match_tag_id()
    if DRY_RUN:
        log("DRY_RUN set; not starting Identify")
        return 0

    tagged_before = tagged_count(tag_id)
    job_id = graphql(
        "mutation($input: IdentifyMetadataInput!) { metadataIdentify(input: $input) }",
        {"input": {
            "sources": srcs,
            "options": {
                "fieldOptions": [
                    {"field": f, "strategy": "MERGE", "createMissing": True}
                    for f in ("performers", "studio", "tags")
                ],
                "setOrganized": False,
                "skipMultipleMatches": True,
                "skipMultipleMatchTag": tag_id,
                "skipSingleNamePerformers": True,
            },
            "sceneIDs": ids,
        }},
    )["metadataIdentify"]
    log(f"queued Stash identify job {job_id}")
    ok = wait_for(job_id)

    after = graphql("query { findScenes(scene_filter: {stash_id_endpoint: {modifier: IS_NULL}}) { count } }")
    log(f"matched {unmatched['count'] - after['findScenes']['count']} of {len(ids)}; "
        f"{tagged_count(tag_id) - tagged_before} newly tagged for multiple matches; "
        f"{after['findScenes']['count']} still unmatched")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
