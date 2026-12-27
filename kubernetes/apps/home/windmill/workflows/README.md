# Windmill workflow source

These TypeScript scripts are the source-of-truth for the Windmill
flows in the `lovenet` workspace.

Runtime lives in the Windmill DB; this directory is the *checked-in
canonical text*. There is **no automatic git → Windmill sync**: after a
change merges, deploy each edited file as a new version of its script
(Windmill MCP `updateScript`, or `POST /api/w/lovenet/scripts/create`
with `parent_hash` set to the current hash) with **`language: bun`**.
Test first as a preview (`jobs/run/preview`, `language: bun`), and
confirm the deployed version's lock is non-null before relying on it.

## Language: Bun (not Deno)

All scripts are Windmill **`bun`** TypeScript (migrated from `deno`
2026-11, home-ops#14945). Upstream ships the Deno runtime only on the
`windmill-full` images, so a `deno` script fails on the standard image
with "Deno is not installed on this worker". Keep new scripts on Bun:

- Env: `process.env.NAME` — never `Deno.env.get`.
- HTTP: the global `fetch` + `AbortSignal.timeout`.
- Raw TCP (the SMTP helper): `node:net`, not `Deno.connect`.
- npm packages: bare specifier with a pinned version, e.g.
  `import * as wmill from "windmill-client@1.527.0"` (no `npm:`
  prefix — that is Deno syntax). Windmill resolves it and writes the
  script lock at deploy time.

## Convention

- One `.ts` file per workflow.
- Filename matches the Windmill script path basename — e.g.
  `workaround-watcher.ts` → `f/lovenet/workaround-watcher`.
- Each file is self-contained: no shared modules. Windmill's "trigger
  the script via webhook" model expects each script to be standalone.
- Secrets are read from environment variables that the worker pod
  has via `secretKeyRef` → `windmill-workflows-secret` (k8s Secret
  materialized by ExternalSecret from 1P). Do not embed secrets
  inline.

## Secrets the workers consume (via env)

| env | source |
|---|---|
| `SMTP_HOST` / `SMTP_PORT` | literal (`smtp-relay.home.svc.cluster.local` / `2525`) — plain env in the HelmRelease |
| `NOTIFY_EMAIL_FROM` / `NOTIFY_EMAIL_TO` | literal (`windmill@${SECRET_DOMAIN}` / `admin@${SECRET_DOMAIN}`) — plain env in the HelmRelease |
| `PAPERLESS_TOKEN` | `paperless.mcp_token` (shared with paperless-mcp) |
| `LIGHTRAG_API_KEY` | `lightrag.api_key` (shared with the ai-ns lightrag ExternalSecret) |
| `WINDMILL_TOKEN` | `windmill.windmill_api_token` (failure-watcher self-introspection) |
| `DATACLASS_APP_NAMES` | `data-classification.restricted_app_names` (restricted-name-audit; the same list as the pr-mcp filter and the CI scrub) |

`restricted-name-audit` builds its pattern from `DATACLASS_APP_NAMES` with the
same parser as pr-mcp and `tools/lint-data-classification.py`, and returns
the loaded entry count in each run's result. Edit the list in 1Password,
never here (see `.agents/instructions/data-classification.md`). A list change
rolls the workers through Reloader (see "Failure coverage and script
state" below).

## External egress

Windmill pods reach the internet only through an FQDN allowlist in
`../app/cnp-allow.yaml`: `api.github.com`, `registry.npmjs.org`,
`hub.windmill.dev` and `bucket.windmillhub.com`. A workflow that calls any
other external API needs its hostname added there in the same PR.
Otherwise the job fails with a connect timeout, and
`windmill-failure-watcher` emails about it. In-cluster services
(smtp-relay, paperless, lightrag, kagent) have their own rules in that
file.

## Failure coverage and script state

- **`windmill-failure-watcher` only sees busy scripts.** It looks back
  60 minutes and needs at least 3 runs of a script in that window
  (`LOOKBACK_MIN`, `MIN_INVOCATIONS`). A daily or weekly script can never
  qualify. Those are covered by the **schedule watchdog**
  (`../app/schedule-watchdog-cronjob.yaml`), which alerts when a scheduled
  script has had no *successful* run within its window (for example 8 days
  for `restricted-name-audit`).
- **`getState`/`setState` are keyed per trigger.** A scheduled run keeps
  its state under the schedule
  (`<script>/schedule-<schedule path>`), while a manual or webhook run uses
  the script path's own state. A manual run of a cursor-based watcher
  (`restricted-name-audit`) therefore starts from its own, possibly stale,
  cursor rather than the schedule's. To test against a recent window, pass
  `since_override` with `dry_run: true`.
- After a secret the workers read changes, the worker Deployments roll
  automatically (Reloader annotation on `windmill-workflows-secret`); the
  env is otherwise read only at pod start.

## Notifications

The watcher workflows (`windmill-failure-watcher`, `workaround-watcher`,
`restricted-name-audit`)
notify by **email**. Each speaks plaintext
SMTP to the in-cluster `smtp-relay` (home ns, maddy) on port 2525,
which relays out via Mailgun. The small SMTP helper is duplicated inline
in each workflow (self-contained, per the convention above).

The earlier ntfy push + Zulip DM paths — including the langgraph
interactive approve/reject/defer action buttons — were retired when the
langgraph fleet was decommissioned (2026-07-06) and ntfy + Zulip were
removed from the notification stack.
