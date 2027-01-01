# local-cron — local-model (Ollama) cron tier

The scheduled, unattended cron tier of the local agent stack: **the
summarize / classify / triage / digest work that HOMELAB-SPEC Layer 6
assigns to local models**, so every run costs **zero Anthropic tokens**.
It complements the kagent fleet (`ai/kagent`) — kagent is the on-demand
agent runtime; this app is the time-triggered doer/triage/digest jobs.
(The old Claude-tier `ai/claude-runner` cron app this was once paired
with has been removed; local-cron stands on its own now.)

The load-bearing design points:

- **Local model, never Claude.** Summarization runs on the in-cluster
  Ollama on the P40 (`ollama.ai.svc.cluster.local:11434`, `/api/generate`,
  model `qwen2.5:7b`). There is **no `ANTHROPIC_API_KEY` and no
  `CLAUDE_CODE_OAUTH_TOKEN`** anywhere in this app.
- **No MCP broker, no k8s API.** The job reads log state read-only via the
  Loki HTTP API, summarizes on Ollama, and posts one themed HTML email via
  notify-mcp (`/send`). None of that touches the k8s API, so the SA has zero RBAC
  and `automountServiceAccountToken: false`. Future API needs get scoped
  read-only RBAC on their own SA (`local-cron-storage-verify`,
  `local-cron-network-verify` in `app/rbac.yaml`) — never the MCP broker (the standing fleet rule for unattended loops).
- **Pure curl, no custom image.** The job runs `docker.io/alpine/k8s`
  (carries `curl` + `jq`), so there is no image to build/publish and no
  Gate-0 auth spike.
- **Private sink.** The digest reaches Rob as a themed HTML email via
  notify-mcp (`/send`, `mcp-system:8060`), which holds the relay
  recipient-lock — so it can carry namespace/app names a public GitHub
  artifact must not, and needs no credentials. (Migrated off Pushover
  2026-10-15, fleet-wide.)

## Workflows

23 CronJobs today (`cronjob-*.yaml`; the files are authoritative for exact
schedules). They fall into three groups:

**Operator triage / doer** — per-domain health surfacing and remediation
proposals on the local models (paired with the matching kagent operator
persona):

- `infra-triage` — the physical/host layer (rack UPS runtime vs load, BMC
  hardware health, node kernel drift and pending reboots), paired with the
  `infra-operator` agent. Read-only; every reboot, power or firmware item is a
  human-only proposal. `resources/infra_verify.py` (`INFRA_VERIFY`) tests a
  claim that UPS/BMC metrics are missing, and UPS on-battery / low-runtime /
  low-capacity / replace-flag / high-load claims, against Prometheus (same
  conditions as the alert rules, over the 6h window) and drops a contradicted
  chunk plus its fix chunk; Prometheus unreachable or an unconfirmed claim
  passes through. Unsuspended 2026-12-05 after a validated manual run (true
  UPS finding kept, no contradicted claim mailed). It also fixes sentences inside an otherwise real chunk: a battery
  "past replace date" claim is checked per UPS against the
  `upsAdvBatteryRecommendedReplaceDate` label (true for some UPSes only: rewritten
  to the verified set), `ReplaceIndicator=1` cited as needing replacement is
  dropped (PowerNet MIB: 1 = no replacement needed), and a runtime figure more
  than 2x off `upsAdvBatteryRunTimeRemaining / 6000` minutes is replaced with the
  live values. Self-test claims are checked against the
  `upsAdvTestLastDiagnosticsDate` label (MM/DD/YYYY) and
  `upsAdvTestDiagnosticsResults` (1 = passed): a finding whose headline is a
  contradicted age ("self-test 7+ months ago" for a 4-day-old test), "overdue"
  (every named UPS tested within 21 days) or "failed" (every result 1) is dropped
  with its fix chunk; the same age figure inside another finding is rewritten to
  the verified date. A self-test date called "in the future" or blamed on NMC
  clock skew is dropped when every named UPS's date is on or before today. An
  "N days/months past" or "overdue by N" figure on the battery replace date is
  rewritten to the real day count when it is clearly off (a "N+" figure is a
  lower bound). `security-storage` has no BMC by design (a desktop board; its
  hardware telemetry is node-exporter CPU temperatures plus off-cluster
  smartctl_exporter disk SMART), so a sentence reporting its missing BMC or
  proposing a BMC export is dropped, unless it also carries a real disk signal.
  A SMART (disk) self-test claim is never checked against the UPS self-test
  series. A "pending reboot" claim is checked against `node_reboot_required`
  (the ansible `kubernetes/reboot_signal` timer on the CentOS nodes) over the
  window: when every named node reads 0 it is dropped, or rewritten to the
  verified kernels when the node's kernel differs from the fleet's (drift is
  still a finding; worker7's versionlocked kernel gets a pointer to ansible
  `playbooks/node-gpu-kernel.yaml`), and the reboot proposal after it goes too.
  Kernel/OS drift claims are compared only across the CentOS nodes:
  drift naming only beast, brain, security-storage or spark is dropped, and a
  claim about a node that runs the fleet kernel is contradicted. A node-condition
  claim (`MemoryPressure=true`, `NvmeControllerFault=true`, `Ready=False`, ...)
  naming nodes directly, as a range (`master1-3`) or as "all nodes" is checked
  against `kube_node_status_condition` over the window and dropped, with its fix
  chunk, when that status never held on any named node; an unknown node, an
  unexported condition or a conditional sentence is kept. The prompt reads
  conditions from that series rather than full node objects, whose JSON
  overflowed the model's context on the re-check (2026-12-12). An NVMe
  error-log claim ("elevated error logs ... plan replacements") is dropped with
  its fix chunk when every named host (every host when none is named) has 0
  `smartctl_device_media_errors`, no `smartctl_device_critical_warning` and
  `num_err_log_entries` growth of at most 5 over 1d, summed per host because a
  reboot can renumber the drives. Those entries are rejected admin commands,
  not faults. A finding whose headline is a temperature reading is dropped when
  every reading is below 60°C and no thermal fault is observed (threshold
  figures such as "its 87°C critical mark" are not readings). An iDRAC fault
  claim ("globalSystemStatus 3 (critical)") is dropped with its fix chunk when
  every status and redundancy rollup read 3 over the window: IDRAC-MIB
  ObjectStatusEnum 3 is ok and RedundancyStatusEnum 3 is full. A chunk that
  names the SEL, AER/PCIe events, disk SMART data, a fan stall, lost PSU input
  or firmware is kept. A "N years old" battery age is rewritten when it
  disagrees with the last-replace date the sentence cites. A finding about one
  UPS that is healthy on every signal (replace indicator 1, replace date ahead,
  self-test passed within 21 days, online all window, load ≤ 80%, runtime ≥ 10
  min) is dropped; one naming a real condition, both UPSes or a node is kept.
  A calibration mention counts as healthy only when the calibration result is
  1 (ok) or 2 (never run, the expected state: runtime calibration isn't run
  here by policy); 3 (in progress) keeps it.
  Tests: `cd resources && PYTHONPATH=. python3 -m unittest test_infra_verify`.
- `cypher-posture-digest` — weekly (Mon 07:30 ET) problems-only security
  posture digest from the read-only `cypher` agent: certificates expiring in
  under 21 days or not Ready, ExternalSecrets not synced, and long-open
  dependency PRs that bump a security boundary. Delivered by `triage_run.py`
  (`ALL CLEAR` -> silent). Ships suspended until a manual run is verified.
- `ledger-inbox-triage` — weekly (Sun 18:00 ET) propose-only Paperless inbox
  triage from the read-only `ledger` agent: which documents need a
  correspondent / type / tags fixed, plus possible duplicates, by opaque document
  ID. The agent has no write tool; Robert opens the document (or asks the
  interactive ledger for proposals) and applies. Delivered by its own runner,
  `ledger_triage.py`, NOT `triage_run.py`: the first manual run leaked document
  titles past a prompt rule, so the output is enforced in code, and a later
  review found free-text name fields could still carry a provider or vendor
  name, so every field is keyword-only. The agent must reply one line per
  document (`<id> | correspondent: ok|fix | type: ok|fix | tags: ok|fix |
  duplicate-of: <id|none>`) or `ALL CLEAR`; a strict regex drops every
  non-matching line (only the drop count is logged), caps at 25 lines, and the
  email is rendered from integers and fixed words only. Each document id and each
  duplicate-of id is a link to `PAPERLESS_URL/documents/<id>/details`
  (notify-mcp renders `[text](url)` markdown links). The body is not passed
  through `scrub.py`, since nothing agent-written reaches it and the only host is
  the Paperless one the runner writes. Zero-tool-call replies, `ALL CLEAR`, and
  all-malformed replies are silent. Tests: `cd resources && PYTHONPATH=. python3
  -m unittest test_ledger_triage`. **Still suspended** pending a manual run
  (`kubectl -n ai create job --from=cronjob/local-cron-ledger-inbox-triage
  ledger-triage-test2`) that Robert reads before it is unsuspended.
- `ml-triage` / `ml-doer`
- `network-triage` — a claimed flow-table / conntrack / BPF-map exhaustion is
  checked against Prometheus (CT/NAT map pressure and map-insertion drops;
  Hubble lost events are observability loss, not datapath drops, so they are
  not a signal) by
  `resources/cilium_verify.py` and dropped, together with the "Proposed fix"
  chunk that follows it, when contradicted. The `hubble status`
  "65,535/65,535 flows" figure is the observer ring buffer and always reads
  100%. A chunk naming `bpf-map-dynamic-size-ratio`, `flow-table-size` or a
  "65,535" cap counts as a claim even with no exhaustion word, since the model
  also words the misread as a question. A claimed BGP authentication problem (`MissingAuthSecret`, "no auth
  configured", MD5) is dropped the same way when every
  `cilium_bgp_control_plane_session_state` series stayed established over the
  window: the sessions are unauthenticated by design. A claim that per-node
  BGP advertised-route counts differ ("master2/worker4 advertise 10 routes,
  most nodes at 8") is dropped with its fix when every node's
  `cilium_bgp_control_plane_advertised_routes` equals its expected count:
  Cluster-policy LoadBalancer IPs (announced from every node) plus
  Local-policy LoadBalancer IPs with a ready endpoint on that node. The counts
  differ by design. This verifier reads Services and EndpointSlices through
  its own SA, `local-cron-network-verify` (get/list on those two kinds only,
  `rbac.yaml`), the only reason this CronJob mounts a token. A claimed Omada device
  CPU/memory spike is dropped with its fix when every device the chunk names
  (by name or management IP) averaged under 80% CPU and memory over the last
  30 minutes of `omada_device_{cpu,mem}_percentage`. Switch management CPUs
  burst to ~90% for minutes many times a day, and the agent reads one live
  sample. A claimed "HTTPRoute has no ready endpoints" is dropped with its fix
  (`CILIUM_VERIFY_ZERO_REPLICAS`) when every workload the chunk names has
  desired replicas 0 in `kube_statefulset_replicas` /
  `kube_deployment_spec_replicas` (the on-demand vLLM StatefulSets are
  `replicas: 0` in Git by design). Service and workload are joined by name; a
  named Service with no same-named workload, any workload with replicas > 0,
  an empty result or a failed query keeps the claim. Tests:
  `python3 -m unittest test_cilium_verify` from `resources/`.
- `observability-triage` / `observability-doer` — `resources/observability_verify.py`
  rewrites a "Kustomizations failing/pending" claim to its real root(s) when
  Prometheus shows a `DependencyNotReady` cascade, and corrects any
  "<node>: N GB free" figure that disagrees with `node_filesystem_avail_bytes`.
  It also drops a finding about an alert that has no firing series in `ALERTS`
  (pending only, or called "pending" by the model) — a pending alert hasn't
  met its `for:` yet. The same holds per instance: when the alert fires for one
  device, a "pending" finding about another device whose series isn't firing is
  dropped too. Tests: `python3 -m unittest test_observability_verify` from
  `resources/`.
- `smart-home-triage` / `smart-home-doer` — `resources/ha_verify.py` checks
  each finding that names an entity_id against live HA state (one
  `POST /api/template`): it drops a battery claim when no device behind the
  entities has a working battery sensor, drops a "down" claim when every named
  entity is up, and replaces the model's outage duration with the real outage
  start read from the recorder (`GET /api/history/period`, last 7 days;
  `last_changed` only if history can't be read, since an HA restart resets
  it). It also strips dismissal reasoning ("seasonal",
  "post-holiday", "taken down", "not a fault", "no action needed", "expected
  unavailable", "by design") from any finding that names an entity not on its
  known-noise allowlist (`_KNOWN_NOISE_*` in `ha_verify.py`, mirroring the
  KNOWN/EXPECTED paragraphs of the cronjob prompt) and appends a visible
  `[unverified dismissal removed …]` note on the same item, so a real outage
  still reaches the email; and it marks every entity_id HA does not know with
  `[unverified entity]`. A finding that names only entities that are down by
  design (`_EXPECTED_PREFIXES`: the winterized pool, the switched kitchen-sink
  bulb; plus OpenPlantbook's problem sensor while its upload status reads
  `disabled`) is dropped, and so is a non-outage battery claim when every device
  behind it reads a battery level of at least 50% (a Z-Wave lock's latched
  "Replace battery soon" survived a battery swap, 2026-12-11). The KNOWN FLAKY
  entities (propane, front-door camera) only keep their dismissal: they are
  reportable under conditions the agent checks. A "down" claim whose
  unavailable entities all sit on a device that still reports (live sibling
  entities) and are stale leftovers is dropped. Stale means down for 24h or
  more, or `restored: true`, which means the integration no longer provides the
  entity. Example: Glances disk sensors for kernel device names a host reboot
  renamed away. A glob stem such as `sensor.beast_*` is expanded to its
  unavailable entities (up to 50) for this check. `ha_verify.recheck_verdict`
  answers the transient recheck from live HA state (below). **Adding a
  known-noise entity means updating both the prompt and the allowlist.**
  An "ESPHome `<device>` offline" claim that names no entity is checked too:
  the device name is resolved against HA's ESPHome devices, and the chunk is
  dropped when HA's API connection is up (any entity of the device in a normal
  state; HA marks them all unavailable on disconnect). The ESPHome dashboard's
  status comes from mDNS, which an ESP8266 can stop answering while its API
  works. An unresolved backticked device name, or a device with no live
  entity, keeps the chunk.
  **Acknowledged entities:** `HA_VERIFY_ACKNOWLEDGED_ENTITIES` (comma-separated
  entity_ids or fnmatch globs, set on the CronJob; Robert's standing rules of
  2026-12-27 to 2026-12-31: front-door camera, wled-bush, shed door, two
  lamps, winterized pool light; the CronJob comment has the list) drops any
  finding chunk whose named entities *all* match the list (a chunk that also
  names an unmatched entity is kept; one glob such as `*wled_bush*` covers a
  whole device) and logs `ha-verify: dropped chunk -- acknowledged-known
  entity <id>`. If nothing is left the run goes silent
  exactly as an ALL CLEAR (the empty-finding gate). It runs before any HA
  lookup, so it also applies when HA is unreachable. It only affects this
  email: the blackbox probe alerts for these devices are separate
  (Prometheus/Alertmanager) and untouched. Unset/empty = no-op; remove an
  entry when Robert wants it reported again. HA unreachable → body passes through unchanged. Tests:
  `cd resources && PYTHONPATH=. python3 -m unittest test_ha_verify` (stdlib
  only; not shipped in the ConfigMap).
- `smart-home-triage` context bound — the agent prompt includes the
  `smart-home-bounded-output.md` fragment (one `ha_*` listing/search/history
  read per turn, mandatory `fields` / `limit` / `result_fields`, no diagnostics
  dumps, 30-call cap), after a 2026-12-13 sweep overflowed Spark's window with
  one unscoped parallel `ha_*` burst. A probable-overflow re-ask also gets its
  own per-call budget past the backend window.
- `smart-home-best-practices` — weekly (Sunday 13:45 ET) propose-only audit
  of HA automations against ha-mcp's bundled `home-assistant-best-practices`
  skill. The `smart-home-operator` reads the skill with `ha_get_skill_guide`
  and each automation with `ha_config_get_automation` (both read-only), and
  reports only the anti-patterns the prompt lists, quoting the offending key.
  It audits one quarter of the automations per run, by entity_id first letter
  and ISO week mod 4, so a run fits the local model's budget and the full set
  cycles monthly. House overrides (GitOps YAML, no config-API writes, no
  unverified "removed in" claims) are in the prompt. No `HA_VERIFY`: that
  checks device-health claims, not config findings.
- `storage-triage` / `storage-doer`. The runner hands the agent a Longhorn
  backup-recency table (`resources/longhorn_digest.py`) and drops findings
  about volumes it confirms are protected (`resources/longhorn_verify.py`).
  A volume with no backup yet that is younger than its limit (1.5x its
  backup cadence) is `NOT-YET-DUE`, not a finding: its first scheduled
  backup hasn't run.

**Outgoing scrub.** `triage_run.notify_email` (the one send path for all six
triage watchers) passes subject and body through `resources/scrub.py` after the
finding gate: RFC1918 IPv4 addresses become `<internal-ip>` and internal FQDNs
(`*.cluster.local`, `*.svc`, `*.local`, `*.lan`, `*.internal`, `*.home.arpa`, plus
`SCRUB_DOMAINS` from `${SECRET_DOMAIN}`) are cut to their short host name
(`brain.<domain>:9100` → `brain:9100`), so the domain stays private but the
finding still names the host. Only the count is logged. Other senders
(digests, doers) have their own send paths and are not covered. Tests: `cd resources && PYTHONPATH=. python3 -m unittest test_scrub`.

**Doer dedupe.** A doer's PR branch (`doer/<agent>-<action>-<hash>`) is a hash
of the proposal, so `doer_pipeline` checks for a PR on that branch in **any**
state before pushing. An open PR means the proposal is already in review. A
closed one means it was declined. Either way the run ends silently, so closing
a doer PR is enough to stop it coming back. Before this check, a re-proposal
of a declined change hit the closed PR's leftover branch, failed `git push`,
and sent a `doer: FAILED` email. Tests: `test_no_reply_logging.DoerPriorPR`.

**Pinned values.** Dedupe only stops the exact proposal coming back. A doer
whose guard allows any increase can still propose the same change at a new
number. Add a trailing `# doer: pinned` to a value line (e.g.
`retain: 4  # doer: pinned`) to freeze it. `find_and_apply` raises `Pinned`
when the line it would replace carries the marker, before the action's guard
runs, and the run ends silently with no PR. Put the reason in a comment above
the line. Tests: `test_doer_pin`.

**Single-paragraph findings.** `triage_run.is_empty_finding` keeps an unmarked
(no bullet/bold-lead/heading) PROBLEM body, including text on the tag line, when
it states a proposal and a failure word and does not negate itself
(`is_prose_finding`); healthy-narrative paragraphs, bare tags and roster-only
bodies are still dropped.

Every triage email body starts at the first `PROBLEM:` line: anything the
model wrote before it (alert rosters, "Let me check …" working notes) and any
later first-person narration lines are stripped by `triage_run.strip_preamble`.
A list item whose closing verdict is "All clear" / "No action needed" and that
proposes nothing is dropped by `triage_run.strip_benign_items`.

**Today's date in every prompt.** `a2a_client.call_agent_detail` prefixes
every agent prompt with `date_preamble()`: today's weekday and date in
America/New_York, computed at call time, never baked into a manifest. The local
models have no clock. Told to compute an age "from today", the infra watcher
guessed the date from its training data and called the same 5-day-old UPS
self-test "94d old", "7+ months ago" and "future -- clock skew" (2026-12-05 to
12-07). Every job that calls an agent through this client gets the line,
including the recheck and corrective re-asks. The alert-agent-bridge adds the
same line in its own client.

**Grounding gate.** Before a `PROBLEM:` reply is sent, `triage_run` reads the
replying turn back with the controller's `get_session` tool. A turn with zero
tool calls read nothing this run, so the reply is discarded silently
(`TRIAGE_RESULT=ungrounded`). This matters most on the corrective re-ask, which
runs in a fresh Session with no earlier tool results: on 2026-11-30 it produced
a fully invented network report in 7 s. If the count can't be read (ids
missing, controller error, clipped turn) the reply is sent as before. Tests:
`cd resources && PYTHONPATH=. python3 -m unittest test_triage_run`.

**Transient recheck** (opt-in per cron with `RECHECK_DELAY_SECONDS`; on for
all six domain triage crons, 900 s, each with `PROM_URL` set). kagent has no scheduler, so the runner
waits instead of the agent. The contract lets the agent list a possibly
transient item (rollout in progress, a restarting pod, one failed run, an alert
that just started firing) under `RECHECK:` as `- [key] description and fix`.
`resources/recheck.py` splits that section off, records each item as `flagged`
on the memory-mcp entity `triage-recheck-<agent>`, and sleeps the delay. An
item that names a Prometheus alert is then answered from live `ALERTS` when the
cron sets `PROM_URL`: no firing series in that namespace is cleared, a firing
one is present. The alert is taken from the key (`<namespace>/<AlertName>`,
optionally with an `-<instance>` suffix) or, for a component key such as
`[kube-system/etcd]`, from up to four camelCase words in the description
(scoped to the key's namespace, if any). Prometheus decides which words are
alerts: a word with no `ALERTS` series in 6 h is ignored, and any firing one
makes the item present. Only the remaining items go back to the agent (fresh session):
`[key] STILL PRESENT` or `[key] CLEARED`. On 2026-12-06 an LLM re-check of
three archiver alerts read pod logs until it overflowed the model's context, so
named alerts no longer depend on the model. A `PROBLEM:` bullet naming the same
alert as a `RECHECK:` item is dropped, so the re-check alone decides it. With
`HA_VERIFY=true`, an item naming HA entities is answered first from live HA
state (`ha_verify.recheck_verdict`): still down, or unchanged since the sweep,
is present; a recovered outage is cleared. With `INFRA_VERIFY=true`, a UPS
battery-due item (overdue replace date, replace indicator 2, battery older than
5 years) is answered from Prometheus (`infra_verify.recheck_verdict`): a replace
date changes in the 15-minute wait only through a battery swap, which
Prometheus sees, so the model is not asked.

Every `PROBLEM:` finding is re-checked too, not only `RECHECK:` items
(2026-12-11: every mailed item must have been confirmed). The gated `PROBLEM:`
body is split into one item per finding, and those go through the same wait,
verdicts and recurrence. A bullet or paragraph that opens with a follow-on label
(`Propose:`, `Next step:`, `Precondition:`, `Cause:`, `Note:`, ...) stays with
the finding before it (`longhorn_verify._split_chunks`, shared by every verify
module). Split apart, a finding could clear or go inconclusive while its
proposal mailed alone (2026-12-31). A cleared one is not mailed. **Fail closed
(2026-12-13, Rob: "don't force mails"):** one nothing could answer
(`inconclusive`) is not mailed either, and is recorded as `inconclusive`, never
`mailed`, so its recurrence history stays honest. The tradeoff: a real problem
the re-check could not confirm now waits for the next sweep (6h at most)
instead of mailing unconfirmed; Alertmanager remains the real-time path. The
log says `recheck: N inconclusive item(s) not mailed`. The old
`(not re-confirmed ...)` marker is gone. The same holds for `RECHECK:` items.

The mail is one flat bullet list with no section headers and no protocol tag
(`PROBLEM:` is for the gate, not the reader; it is stripped on every cron,
recheck or not, from every item, so a reply that repeats the tag on each
finding mails none of them). A recurring item carries `(recurring: flagged N+ times in D
days)`. Cleared and inconclusive items (a task that did not complete, or a
reply with zero tool calls) are recorded and stay silent; the next sweep covers
a real problem. Only a `STILL PRESENT` verdict mails. **Recurrence is not a mail
trigger.** An item flagged `RECHECK_RECUR_THRESHOLD` times (default 3) within
`RECHECK_RECUR_DAYS` (default 7) without being mailed takes the same wait and
re-check as any other item. It is mailed only if the verdict is present, with
the recurring marker. If it cleared or was inconclusive it is not mailed, a
`recurrence` event is recorded, and the count keeps growing. Only a mailed
outcome resets the count. A run with nothing attention-worthy (all clear, an
empty PROBLEM body, every item cleared or inconclusive, a model/transport
error, an overflow, a malformed or ungrounded reply) sends nothing: errors
surface through `TRIAGE_RESULT=` and the `CronJobLastRunFailed` /
`KagentTriage*` alerts, never mail. If memory-mcp is unreachable the
recurrence count is skipped and the re-check still runs. An item naming a
Prometheus alert is answered from live `ALERTS`, and, with `ALERTMANAGER_URL`
set (all six triage crons), from Alertmanager's `/api/v2/alerts` too: when
every firing instance in scope is silenced or inhibited, the verdict is
`silenced` and nothing is mailed (`ALERTS` never reflects silences, so a
silenced alert used to mail on every sweep). A failed Alertmanager lookup logs
`alertmanager query failed` and falls back to `ALERTS` alone, so it mails
rather than hides. The log carries
`RECHECK_RESULT cleared= present= silenced= recurring= inconclusive=`, and a run that
found items but mailed none ends `TRIAGE_RESULT=cleared`. A cron that turns this on
needs `activeDeadlineSeconds` raised by the delay plus one re-check call
(all six: 3300). Tests:
`cd resources && PYTHONPATH=. python3 -m unittest test_recheck`.

**Concierge digests** — scheduled per-persona life-admin jobs:

- `arnold-queue-check` — training queue check
- `cooter-recall` — NHTSA recall watch for the fleet · `cooter-reminder-digest`
- `crusher-review` — weekly health-trend review · `crusher-weight-sync` — daily
  PUMP→Medikeep weight reconcile. Exit status is 0 on every designed path
  except `errors>0` in the `WEIGHT_SYNC` sentinel that survives the one
  transient-transport retry: that exits **3**, after the email is sent, so the
  Job reports Failed (`KubeJobFailed`) instead of Complete. A blip the retry
  clears exits 0. The CronJob's `podFailurePolicy` fails the Job on exit code 3
  immediately, so `backoffLimit: 1` (kept for eviction/OOM/node loss) never
  starts a second pod that would re-run the agent and re-send the email. Tests:
  `test_no_reply_logging` (`CrusherWeightSync`). Before this (2026-11-13) a
  failed sync showed only in the email, never in Job status.
- `radar-morning-brief` — daily chief-of-staff brief: the Vikunja Fleet Todos
  backlog (lead content, via vikunja-mcp), this week's concierge calendar, and
  open PRs as a footer. Today's items sit under `### Today`; each later day
  through Sunday that has anything gets its own `### <Weekday, Mon D>` heading
  at the same level (no "This week" wrapper). The runner also appends a deterministic count of
  completed todos still awaiting their Claude-persona follow-up review (reads
  Vikunja on `collab` :3456 with its own token). Each todo and calendar line
  leads with its owner persona's badge from notify-mcp's `GET /themes`, and a
  closing key names only the badges that appear; a persona with no badge, or a
  failed themes fetch, falls back to the trailing `· <persona>` name. Live on
  merge (Robert approved shipping directly, 2026-11-16).
- `vila-warranty-digest` — property warranty/expiry surfacing
- `warren-plan-refresh` — finance plan refresh. The runner, not the agent, owns
  the memory entity name (`Owl Retirement Plan Solve YYYY-MM-01`, first of the
  run month, America/New_York) and passes it in the prompt, so a same-month
  retry updates one entity instead of creating another. A `REFRESHED ok` reply is
  only a claim: the runner reads the entity back from memory-mcp and exits
  non-zero unless at least one new `OWL_SOLVE_OUTPUT` observation landed during
  the run and no new `OWL_SOLVE_FAILED` one did (result tokens `no-outputs`,
  `solve-failed`, `unverified`, `memory-unreadable`). It also requires this run's
  `OWL_SOLVE_INPUTS` (source `ghostfolio`, `as_of` from today back to
  `MAX_INPUT_AGE_DAYS` days, default 3, never future; `split_401k=applied`; a
  non-empty `params_version`; else `stale-inputs`) and `OWL_SOLVE_SETTINGS`
  (`rate_method` equal to `EXPECT_RATE_METHOD`, default `historical_average`, and
  no assumed default for rate method, either allocation, asset allocation, state
  or cost basis; else `wrong-rates`). The runner passes today's date and a
  per-run nonce in RUN PARAMETERS; the agent stamps `run=<nonce>` on every
  observation it adds and the runner matches INPUTS, SETTINGS and OUTPUT by
  nonce, so an earlier attempt's observations never satisfy a retry. The agent
  loads the canonical Owl parameters from the finance memory namespace, takes
  balances and cost basis live from Ghostfolio, and fails loudly if parameters
  are missing or Ghostfolio is not marked to market. Logs carry fixed result tags, counts, dates, the
  agent state and `a2a_client.fingerprint` (length + short hash) only. Tests: `cd resources && PYTHONPATH=. python3
  -m unittest test_warren_plan_refresh`.

**Infra** — cluster-wide housekeeping:

- `homeops-hygiene` — cluster hygiene surfacing
- `renovate-pr-digest` (`30 12 * * *`, daily) — **action-only (narrowed
  2026-10-21):** read the open Renovate PRs (unauthenticated GitHub REST — the
  repo is public) and email ONLY the subset **stuck > 7 days**, flagging likely
  major bumps. Silent (exit 0, no send) when nothing is stuck. The full queue
  lives on the GitHub Renovate dashboard; this surface only pushes what is
  waiting on Rob (see `feedback_digests_problems_only_no_allclear_roster`).

All post to the private notify-mcp email sink; outputs are
problems-and-next-step only, never all-clear rosters.

> `loki-error-skim` was retired 2026-10-17 (home-ops#15048): its substring
> ranking surfaced the chattiest apps rather than the erroring ones, so every
> digest read as noise, and it duplicated the `observability-operator` triage
> watcher. The in-cluster triage fleet now covers log/error surfacing.

## Runner logging: no agent reply text

Runner stdout is shipped to Loki (30-day retention). Agent replies can carry
Restricted-tier content (health, finance, personal planning, security
findings), and nothing stops a future reply from carrying such text, so
every runner (`crusher_review`, `crusher_weight_sync`, `radar_brief`,
`doer_pipeline`, `homeops_hygiene`, and the shared `triage_run`) never logs
the reply, an error body that embeds one, or tool output. They log status tokens plus
`a2a_client.fingerprint(text)`, which is the length and an 8-hex-char SHA-256 prefix, enough to see that two runs
returned the same reply without exposing it. The deliverable is the email (and,
for `crusher_review`, the memory write; for `doer_pipeline`, the PR). The
doer logs the allowlisted action, the validated value, and PR numbers/URLs;
the reply-derived target is fingerprinted. `warren_plan_refresh` uses a fixed
status vocabulary for the same reason. New runners must follow this pattern;
`test_no_reply_logging.py` fails if a reply marker reaches stdout.

## Why Loki first, PR digest second

Loki was the clean first wire: `auth_enabled: false`, monolithic
SingleBinary, one Service (`loki.observability:3100`), and a real LogQL
metric API that does the ranking server-side — a genuine ops-triage
digest with no extra credential.

The PR digest was originally deferred because a PR summary was assumed to
need a `gh` token. It doesn't: **home-ops is a public repo**, so the
Renovate-queue read is unauthenticated GitHub REST (60 req/hr unauth ≫ one
daily call) and rides the existing `world:443` egress — no token, no secret,
no CNP change. That removed the only reason it was held back, so it now ships
alongside the log skim.

## Network policy

The `ai` namespace is default-deny; `observability` is default-deny
ingress. Two holes were punched:

- **`ai/local-cron/app/cnp-allow.yaml`** (egress): `loki.observability:3100`,
  `notify-mcp.mcp-system:8060` (the email sink), plus `world:443`
  (`api.github.com` for the PR digest + `api.nhtsa.gov` for the cooter recall
  watch — external HTTPS). Ollama is **intra-ns** (both in `ai`), so it rides
  the baseline `allow-intra-namespace` — no rule needed.
- **`observability/loki/app/cnp-allow.yaml`** (ingress): added
  `ai/local-cron` as a cross-ns source on `loki:3100`. Loki previously had
  no ingress rules (only intra-ns Grafana/Vector via baseline), so this
  cross-ns caller had to be listed explicitly or it would silent-drop.

## Activation

**Status: ACTIVE as of 2026-08-23** — the ks and both CronJobs are
unsuspended and running on their schedules. To pause, re-add
`spec.suspend: true` to the CronJob (fast, keeps objects) or to the ks
(prunes the app's objects on next reconcile).

The original first-time activation order, for reference:

1. **Confirm the model is pullable/loadable.** `qwen2.5:7b` is already the
   khoj default and Open WebUI-selectable on this Ollama, so it is
   present. (If Ollama has been reset, `ollama pull qwen2.5:7b` on the
   P40.) No 1P work is required — the notify-mcp email sink is
   recipient-locked and needs no credentials.
2. **Unsuspend the ks** — remove `spec.suspend: true` from
   `local-cron/ks.yaml`. Flux then reconciles the ExternalSecrets
   (`kagent-doer` for the doer PR token, `cooter-recall` for the
   LubeLogger key), the CNP, the RBAC, and the CronJob object. The
   CronJob is still `suspend: true`, so nothing fires yet. Verify:
   `kubectl -n ai get externalsecret kagent-doer cooter-recall` shows `SecretSynced`.
3. **Test once, out of band.** With the CronJobs still suspended, test each:
   - `kubectl -n ai create job --from=cronjob/local-cron-renovate-pr-digest renovate-test`

   then `kubectl -n ai logs job/<name> -f`. Expect (for the digest), when
   something is stuck, `Stuck Renovate PRs (N):` + the list, then
   `digest emailed`. Nothing-stuck is success, not failure: the digest
   prints "No Renovate PRs stuck past 7d" — exit 0 and send nothing. (A
   healthy queue is now the common case, so the test often legitimately
   sends no email.)
4. **Unsuspend the CronJob(s)** — remove `spec.suspend: true` from
   `cronjob-renovate-pr-digest.yaml`. It then runs daily at 12:30 UTC.

To pause again: re-add `spec.suspend: true` to the CronJob (fast, keeps
objects) or to the ks (full teardown of the app's objects on next prune).

## Add a local-tier workflow

Copy `cronjob-renovate-pr-digest.yaml`, then:

- Keep the hardening verbatim (non-root 1000, `readOnlyRootFilesystem`,
  drop `ALL`, `RuntimeDefault`, tmpfs `/tmp`, `automountServiceAccountToken:
  false`, `k8tz.io/inject: "false"`, deadlines, `backoffLimit`, `Forbid`).
- Use `restartPolicy: Never`, never `OnFailure`. With `OnFailure` the Job
  fails as soon as container restarts reach `backoffLimit` and deletes the
  pod, so `backoffLimit: 1` gives zero real retries and loses the logs.
  Set `backoffLimit: 1` only if a second attempt cannot repeat a side effect
  (the email is the last step, or the write is idempotent), and size
  `activeDeadlineSeconds` for both attempts. Otherwise set `backoffLimit: 0`.
- A runner that exits non-zero on a *designed* failure (after its email) must
  use a dedicated exit code and a `podFailurePolicy` `FailJob` rule for it, or
  `backoffLimit: 0`; otherwise the retry pod re-runs the whole script and
  re-sends the email. Measure 30 days of the runner's result lines in Loki
  first: a job that would fail routinely turns this into a `KubeJobFailed`
  flood (alert only on sustained failure).
- Log one line before any long blocking call (an agent invoke), so Vector
  ships something even if the pod is killed mid-call.
- Summarize on **Ollama**, never Claude — that is the whole point of this
  tier (HOMELAB-SPEC L6).
- Double every shell `$` as `$$` — Flux postBuild runs envsubst in strict
  mode over the manifest.
- Reach only what `cnp-allow.yaml` permits. New destination? Add a narrow
  egress rule here AND the matching ingress rule on the destination's own
  CNP (default-deny cuts both directions).
- Pick a private sink (notify-mcp email, `/send`) — never per-item spam.
- Put tests in `resources/test_*.py`. The `Lint` workflow's `python-tests`
  job runs every suite in the python image this dir's manifests pin
  (`tools/test-app-python.py`; run it locally the same way). A skipped test
  fails it.

## Kill criteria

Retire a workflow (delete its CronJob) if: useful-output rate < 30% after
2 weeks, OR zero acted-upon outputs in 14 days, OR > 5 noise digests in
any 7-day window. Local inference is free, so the bar is *usefulness of
the digest*, not token cost.
