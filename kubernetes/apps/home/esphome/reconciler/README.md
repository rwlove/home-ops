# esphome-reconciler

A standing reconciler that keeps the 12 git-tracked ESPHome devices' firmware
**deployed-from-git**: it detects out-of-date devices, **compiles** each (a hard
precondition), **OTA-flashes** the out-of-date ones one at a time, verifies each
is back online, and emails a per-run result. It is the missing "deploy" half of
the GitOps loop — Renovate/hand PRs bump the pinned config refs, Flux bakes them
into the `esphome-devices` ConfigMap, but nothing flashes the devices. This
closes that gap.

## Execution path — scoped `kubectl exec`, not the dashboard API, never the broker

The devices sit on the IoT VLAN and are reachable **only** from `esphome-0`
(its Multus secondary NIC `esphome-iot-static`; that traffic bypasses Cilium).
So both compile and flash must run **from** `esphome-0`. The reconciler is a
tiny CronJob pod that opens a scoped `pods/exec` stream into `esphome-0` and
runs the **esphome CLI** there:

- `esphome compile /config/<file>.yaml` — the **hard gate** (non-zero exit
  aborts before any OTA). Reuses the warm `/cache` (`ESPHOME_BUILD_PATH`,
  `PLATFORMIO_CORE_DIR`) natively.
- `esphome upload /config/<file>.yaml --device <addr>` — the OTA, which leaves
  over `esphome-0`'s IoT NIC — the one path that reaches the device.

Chosen over driving the dashboard HTTP/WS command API because the CLI gives a
clean compile/flash **exit-code** gate (no WebSocket event-stream parsing), and
over the mcp-gateway because an unattended **mutating** loop must never sit
behind the broker (no per-tool authz —
`reference_mcp_broker_unsafe_for_unattended_loops`). The reconciler's only
cluster power is `exec` into the **single** `esphome-0` pod (`rbac.yaml`,
`resourceNames: [esphome-0]`).

## Out-of-date detection — content-hash + core-version-drift

The dashboard's `GET /devices` reports per-device `deployed_version` /
`current_version`, but these only track the ESPHome **core** version baked at
last compile. That catches a core/image bump (e.g. `pool-controller` at
`2026.9.0` vs dashboard `2026.9.1`) but **misses external-component `@tag`
bumps** — the common Renovate change (konnected/ratgdo show matching versions
despite stale pins). So detection is the union of:

1. **content-hash** — `sha256sum` of the rendered `/config/<file>.yaml`
   (post-envsubst, exactly what compiles) vs a baseline stored in
   `/config/.esphome-reconciler-state.json` (on the RWX config PVC). Catches
   any config change: tag bumps, hand edits.
2. **core-version-drift** — `deployed_version != current_version` from
   `/devices`. Catches an esphome core/image bump (no git file changed).

An **untracked** device (no baseline) that is *not* version-drifted is
baseline-seeded, **not** flashed — so adopting the reconciler does not reflash
healthy devices. The genuinely-stale backlog (konnected, ratgdo ×2) is
converged once via `FORCE_DEVICES`. `pool-controller` version-drifts too, but it
is **excluded** (`EXCLUDE_DEVICES`, below) while the pool is winterized/offline,
so it is never a candidate — un-exclude it in spring.

## Sequencing & rate limit

One device at a time: compile → OTA → **verify** the device's native-API port
(`:6053`) accepts a connection again (clean reboot, no boot-loop) before the
next. An **OTA or verify failure stops the run** — it never cascades into the
next device while one is in an unknown state.

A **compile failure does not stop the run.** Nothing was uploaded, so that
device is untouched: it is skipped, reported in the email, and its
`compile_failures` count in the state file goes up. Candidates are sorted by
that count (then by name), so a device that keeps failing moves to the back of
later batches instead of blocking the rest of the fleet. A successful flash
resets the count. The email quotes the compile output from the first error
marker (`Failed config`, `ERROR`, `error:`), up to 30 lines, because ESPHome
prints the message above the YAML it quotes; with no marker it falls back to
the last 8 lines. Before 2026-11-23 a compile failure stopped the run, and
because candidates were sorted by name, one voice satellite timing out every
night held up every device behind it. `MAX_PER_RUN` (default 5; 3 until
2026-12-25) caps each run; the rest defer to subsequent runs. A core image bump marks the
whole fleet out-of-date, so the cap + daily cadence drains it over several days
— never a concurrent mass reflash of garage doors / alarm panel / voice / pool.

**Offline devices are skipped, never failed.** Each candidate is TCP-probed on
`:6053` *before* any compile/OTA; an unreachable device is skipped (not
compiled, not flashed, no state write) and deferred to a future run — it does
**not** count as a failure and does **not** stop the run. This is what keeps a
transiently-offline device from paging, and is the reason a device like the
winterized `pool-controller` (which also version-drifts) must be excluded
rather than left to fail. Offline-detection proper is the monitoring stack's
job, so a run that *only* skips offline devices stays silent.

## Compile memory

`esphome-0` has a 6Gi memory limit and no CPU limit. ESP-IDF builds fan out to
nproc+2 ninja jobs by default, which let a cold voice-satellite build reach the
limit and OOM-kill the container (runs of 2026-12-24 and 2026-12-25; turning off
the precompiled header on 12-25 did not help). The HelmRelease sets
`ESPHOME_DEFAULT_COMPILE_PROCESS_LIMIT=4`, which ESPHome applies as
`compile_process_limit` (ninja `-j`) to the dashboard's compiles and to this
reconciler's pod-exec compiles alike. Measured on a cold voice-satellite build:
6.0Gi uncapped (530 s) vs 3.5Gi at 4 jobs (783 s), inside `COMPILE_TIMEOUT`.

If the container is killed anyway, the next exec fails to connect. `exec_pod`
turns that into a failed command (rc=1), so the device in flight is reported as
a compile failure and the run still sends its email instead of crashing.

## Notifications

One email per run via `notify-mcp` `/send` (recipient-locked to Rob),
problems/results-only: a run that flashed something, failed, or (in dry-run)
found candidates is reported; a no-op run sends nothing
(`feedback_digests_problems_only_no_allclear_roster`).

## Status: LIVE (2026-10-18)

Both OFF gates are now off: `suspend: false` and `DRY_RUN=false` (real OTA
permitted). Green compiles were unblocked first by the ninja compile workaround
(#15086) plus a one-time `esphome clean` of the esp-idf build dirs left stale by
the `/config`→`/cache` toolchain move.

The **first run after go-live flashes nothing**: with no state file yet and no
config-hash/version drift on the online fleet, every device is baseline-seeded
and skipped. Real OTA happens only on a later config-hash change (Renovate
`@tag` bump / hand edit) or core-version drift — one device at a time,
compile-gated, verified back online before the next.

**To pause** reconciliation: set `suspend: true`. **To keep running but
compile-only** (no OTA, no state writes): set `DRY_RUN=true`. Prefer a Git edit
over `kubectl edit` — Flux reverts hand edits to the managed CronJob.

**One-time backlog convergence** — the pending external-component `@tag` bumps
on `konnected` / `ratgdo ×2` are invisible to version-drift detection (the
dashboard only tracks the esphome CORE version, not the component tag), so to
push them set `FORCE_DEVICES` to
`konnected-9d7cc0.yaml,ratgdo_primary-1bb40c.yaml,ratgdo_secondary-1bc561.yaml`
for a single run (still capped at `MAX_PER_RUN`), then clear it. Steady-state
detection takes over. `pool-controller.yaml` stays **excluded** (winterized) —
un-exclude in spring.

**Dry-run / smoke test** (compiles candidates, proves the gate, no OTA — useful
after changes): set `DRY_RUN=true` on a throwaway Job manifest rather than
editing the managed CronJob, then:

```sh
kubectl -n home create job --from=cronjob/esphome-reconciler esphome-reconcile-test
kubectl -n home logs job/esphome-reconcile-test -f
```

## Tunables (CronJob env)

`MAX_PER_RUN` · `FORCE_DEVICES` · `EXCLUDE_DEVICES` (comma-sep config filenames
never touched — wins over `FORCE_DEVICES`; currently `pool-controller.yaml`
while winterized) · `DRY_RUN` · `COMPILE_TIMEOUT` · `UPLOAD_TIMEOUT` ·
`VERIFY_TIMEOUT` · `VERIFY_POLL`. Schedule is daily 03:30 ET (overnight quiet
window — an OTA briefly reboots the device).
