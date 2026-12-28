---
name: reference-repo-review
description: Weekly review of the reference home-ops repos — keep the list healthy, mine their recent changes for improvements we can adopt, and suggest new self-hosted apps and infrastructure
---

# Reference repo review

Compare this cluster against the public home-ops repos listed in
`.agents/reference-repos.yaml`, and report what is worth adopting. Three jobs:

1. **Keep the list healthy.** Replace a repo that has gone stale or no longer
   fits with a better-fitting active one found on the internet.
2. **Review each repo's tip.** Read what changed since the last review and pick
   out optimizations and improvements this cluster could adopt.
3. **Suggest new apps and infrastructure** worth running in home-ops.

## When to use

- **Weekly, unattended:** the workstation timer `reference-repo-review`
  (ansible role `desktop/reference_repo_review` in the private ansible repo)
  runs this skill on Saturdays at 03:30 ET and emails the report at 05:00 ET.
  Its prompt supplies the inputs below under "This run".
- **Interactively:** "run the reference-repo-review skill". Gather the inputs
  yourself (see "Interactive inputs") and give the report in chat.

## Inputs

- `.agents/reference-repos.yaml`: the list, `our_stack` (what we run, used to
  judge closeness), the health bar, and `rejected` (repos never to re-add
  unless the reason no longer holds).
- **Facts per repo:** default branch, archived flag, rename/redirect, open-PR
  count, human vs bot commits on the default branch in the last 60 days, the
  tip SHA, and the SHA reviewed last time.
- **A local clone of each repo** (checked out at the tip, with history).
- **The home-ops checkout** to verify every recommendation against.
- **The seen list:** keys of items already reported in earlier runs.
- **Decisions that rule things out**, in the home-ops memory directory
  (`~/.claude-personal/projects/-home-rwlove-workspace-claude-workspace-home-ops/memory/`):
  `project_reference_repo_verified_gaps_2026_08.md` (verified gaps, plus the
  "do not re-pitch" and "dropped on verification" lists),
  `feedback_no_talos_migration.md`, `feedback_kopiur_declined.md`,
  `feedback_verify_recs_against_actual_repo.md`, and every `DECISION`,
  `WON'T-DO` or `declined` line in `MEMORY.md`.

## Rules for every recommendation

- **Verify against our repo before reporting.** `git grep` the home-ops
  checkout (and `git log --grep`) for the app, chart, CRD, flag or pattern.
  State the evidence: "absent: no match for `X` under `kubernetes/`" or
  "present since #NNNN". This cluster is usually tuned past the reference
  baseline; most candidates die here, and that's the point.
- **Filter what can't apply here:**
  - Talos-native tooling and anything coupled to containerd (tuppr, spegel,
    netkit, Talos machine-config tuning). We run CentOS + CRI-O + kubeadm.
  - Argo CD patterns. We run Flux.
  - kopiur and any ceph-block backup (declined).
  - Anything a memory decision rules out.
  - Paid SaaS or non-FOSS software (FOSS only, per HOMELAB-SPEC Layer 3).
- **Prefer** projects with a broad, active community, single-purpose tools,
  the upstream project's own feature over bespoke glue, and fewer moving parts.
- **Never repeat** an item in the seen list unless its status changed (for
  example a second peer adopted it, it shipped a stable release, or something
  it depended on landed here). Say what changed.
- **Cite each item:** the peer commit or file URL
  (`https://github.com/<repo>/commit/<sha>` or `.../blob/<sha>/<path>`), or the
  project page for a new app.
- **Data classification:** the report is emailed. Don't name the
  restricted-tier apps (see `.agents/instructions/data-classification.md`;
  call them "the media stack"), and no internal hostnames, IPs or secrets.

## Workflow

### 1. List health

For each listed repo, apply the health bar from the YAML header to its facts:

- **Archived, deleted, or retired from Kubernetes:** remove it (core repos
  included).
- **Renamed or redirected:** update the `repo:` field to the new name (not a
  removal).
- **No human commit on the default branch in 60 days, or 60+ open PRs:** stale.
  Remove an `extended` repo. Report a stale `core` repo instead of removing it;
  Rob designated those.
- **No longer fits** (switched to Argo CD, dropped Flux, gutted the cluster):
  same treatment as stale. Check the README and the top-level tree.

For each removal, find a replacement:

- **Where to look:** kubesearch.dev (search the apps we run), GitHub search
  (`gh search repos` by topic `k8s-at-home`, `flux`, `home-ops`, `kubesearch`),
  and the repos the listed ones link to.
- **Requirements:** it meets the health bar; it isn't in `repos` or `rejected`;
  and it matches `our_stack` at least as closely as the repo it replaces.
  Non-Talos, kubeadm, CRI-O, Cilium, Rook, Envoy Gateway, CNPG and Home
  Assistant/Frigate each count toward closeness.
- **Before picking it:** fingerprint it from its tree (flux dir, OS/bootstrap
  files, storage and ingress charts) and its commit history.

Apply list changes to `.agents/reference-repos.yaml` in a PR worktree:

- Move a removed repo to `rejected` with the reason and today's date.
- Add a replacement under the right tier group, with `stack`, `added` and `why`.
- Unattended: open a draft PR the way the run's prompt says. Interactive: show
  the diff.

### 2. Tip review

For each listed repo, read the commits from the last-reviewed SHA to the tip
(the last 30 days on a first review) with `git log --stat` and `git show` in
its clone. Skip pure version bumps unless the repo is *ahead* of us on
something we pin: a Kubernetes minor, Cilium, Flux, Rook/Ceph, Longhorn,
Envoy Gateway, CNPG or app-template. That is useful upgrade evidence; report
it with the peer's stack, since a kubeadm peer counts for more than a Talos
one.

Look for:

- **New apps and new infrastructure components** (new `kubernetes/apps/*`
  dirs).
- **Patterns:** alerts and recording rules, network-policy layout, Flux
  structure, backup and DR, security hardening, resource tuning.
- **Workarounds** for bugs we also carry, or have hit (match against our
  `# workaround:` annotations and open `workaround` issues).
- **Upstream fixes** that let us retire one of our workarounds.

Verify each candidate against our checkout. Keep only what's absent here (or
clearly better than ours) and passes the filters. Note when several peers
converge on the same thing; that's the strongest signal.

### 3. New apps and infrastructure

Beyond what the peers added:

- **Scan:** the current selfh.st weekly issue and its recent issues,
  awesome-selfhosted's recent additions, and kubesearch.dev for apps that
  several home-ops repos run that we don't.
- **Pick** only items that fit a real need here: they replace something
  bespoke, close a gap in the verified-gaps memory, or match the household's
  use (smart home, media, documents, AI on local GPUs, observability,
  security).
- **For each pick:** what it does, why it fits, the community signal (stars,
  contributors, release cadence), any home-ops repo already running it, and
  verified-absent evidence.
- **Limit:** five suggestions a week. Fewer good ones beat a padded list.

### 4. Report

Write the report as markdown with these sections, leaving out any that are
empty:

1. **List changes:** removed (reason), added (why it fits better), renamed,
   plus the draft-PR link.
2. **Adopt:** improvements from the peers. Each one gets:
   - a one-line title
   - the peer evidence links
   - our current state (verified)
   - the suggested change and its effort (S/M/L)
   - the owning persona (storage-operator, network-operator,
     observability-operator, ml-operator, smart-home-operator, infra-operator,
     cypher or gitops-operator)
3. **Upgrade evidence:** peers ahead of our pins, with their stack.
4. **New apps and infrastructure:** up to five.
5. **Watch:** a stale core repo, a repo near the health bar, or a pattern
   only one peer has tried so far.

No all-clear roster: don't list repos that had nothing worth reporting. Order
each section by value to this cluster. If nothing new survived verification,
the whole report is one line saying so.

Also produce `findings.json`, the keys of everything reported, so later runs
can skip them:

```json
[{"key": "app:karakeep", "title": "Karakeep bookmark manager", "section": "new"},
 {"key": "pattern:hubble-policy-denied-export", "title": "...", "section": "adopt"}]
```

Use stable keys: `app:<name>`, `infra:<name>`, `pattern:<slug>`,
`upgrade:<component>-<version>`, `list:<owner/repo>`.

## Interactive inputs

- **Facts:** `gh api repos/<repo>` (archived, pushed_at, full_name for
  renames); `gh api "repos/<repo>/commits?sha=<branch>&since=<60 days ago>&per_page=100"`
  to count human vs bot authors; open-PR count from
  `gh api "search/issues?q=repo:<repo>+is:pr+is:open"`.
- **Clones:** `git clone --filter=blob:none https://github.com/<repo>` into a
  scratch directory.
- **Seen list:** read the timer's state file if it exists
  (`~/.local/state/reference-repo-review/seen.json`); otherwise none.

## What this is NOT

- Not an adoption mandate: every item is a proposal for Rob and the owning
  persona.
- Not a dependency-update review. Renovate owns version bumps, and
  `feature-adoption.md` owns reviewing upstream releases of what we already
  run.
