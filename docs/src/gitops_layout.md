# GitOps layout: Flux tier parents

Flux delivers the cluster through four **tier parent** Kustomizations. A render
failure in one tier stalls only that tier: before the split, one bad child or
one admission-webhook 429 stopped GitOps delivery cluster-wide.

## The parents

| Parent | Root | Namespace dirs (`kubernetes/apps/…`) |
|---|---|---|
| `cluster-infra` | `kubernetes/tiers/infra` | kube-system, network, cert-manager, cilium-secrets, external-secrets, rook-ceph, longhorn-system, storage, databases, istio-system, flux-system, auth, observability |
| `cluster-platform` | `kubernetes/tiers/platform` | mcp-system, kuadrant (disabled), ai, ate-system, actions-runner-system, actions-runner-privileged, renovate, tools |
| `cluster-apps` | `kubernetes/apps` | home, selfhosted, collab |
| `cluster-media` | `kubernetes/tiers/media` | media, downloads |

`cluster-config` (`kubernetes/flux/meta`) is not a tier parent. It provides the
substitution sources every parent reads, and each parent depends on it.

```text
kubernetes/flux/cluster/ks.yaml              # cluster-config + the 4 parents (built by the sync
                                             # Kustomization home-ops-kubernetes)
kubernetes/tiers/<tier>/kustomization.yaml   # resources: ../../apps/<dir>, …
kubernetes/apps/kustomization.yaml           # the cluster-apps root
```

`kubernetes/tiers/` is a sibling of `kubernetes/apps/` because every directory
under `kubernetes/apps/` is a namespace.

## Rules

- **The parents are identical copies.** Every tier parent carries the full
  spec inline: interval, `retryInterval: 2m`, `timeout: 10m`, `wait: false`,
  `sourceRef`, `dependsOn: cluster-config`, `postBuild.substituteFrom`,
  `deletionPolicy: Orphan`, and `spec.patches` (the child defaults: prune and
  `retryInterval` for every child, the GitRepository `sourceRef` for every child
  not labelled `home-ops.io/source: external-artifact`, the
  `home-ops.io/child-prune=disabled` opt-out, and the deletion/HelmRelease
  defaults). Only
  `path` and `prune` differ. `tools/lint-flux-parents.py` (pre-commit + CI)
  keeps the copies identical, so to change a shared setting, change it on all
  four in the same PR.
  - Why copies and not a kustomize Component: flate (CI) never applies
    Component patches, and its diff can't resolve the parents' dependencies
    through one, so CI would stop modelling the child defaults.
  - `postBuild` is not optional: manifests that use `$${…}` escapes (the
    node-tuning DaemonSet's script, for one) only render correctly through
    parent substitution.
- **Exactly once.** Every `kubernetes/apps/<dir>` is listed by exactly one root,
  or commented out in exactly one (disabled). `tools/lint-tier-membership.py`
  enforces it. An unlisted dir is silently unmanaged; a dir listed twice makes
  two parents fight over its owner labels.
- **No `kustomization.yaml` with root-level patches** in
  `kubernetes/flux/cluster/`. With them, flate discovers 0 Kustomizations and
  exits 0. The flate workflow guards this and fails below 300 tested
  Kustomizations.
- **`deletionPolicy: Orphan` on every parent, permanently.** If a parent object
  is removed from `ks.yaml`, the sync Kustomization deletes it. With Orphan its
  children survive; with WaitForTermination they would all be deleted.
- **Never delete or rename a parent by hand.** A rename is a delete plus a
  create, so it's a prune.

## Adding a namespace

1. Create `kubernetes/apps/<ns>/` (namespace.yaml, kustomization.yaml, apps).
2. Add it to exactly one tier root. Platform providers (CRDs, operators,
   storage, networking, secrets, auth, observability) go to infra. Agent, AI and
   CI tooling goes to platform. Household apps go to apps. Media goes to media.
3. `kubectl kustomize` that root, and run `tools/lint-tier-membership.py`.

Disabling an app or a namespace (commenting it out) is a **removal**. Under a
parent with `prune: true` it garbage-collects the objects. Under `prune: false`
it only drops them from the inventory; nothing is deleted, and nothing is
managed any more either.

## Protected objects

A literal `kustomize.toolkit.fluxcd.io/prune: disabled` label (in the source
manifest, never through `commonMetadata`, which is applied after the build)
stops garbage collection of an object under any parent setting. It is set on
every parent-rendered object whose deletion cascades cluster-wide or destroys
data:

- the Flux Kustomizations (`flux-instance`, `flux-operator`);
- the API VIP (the kube-vip DaemonSet, ServiceAccount, ClusterRole and
  ClusterRoleBinding);
- `cilium`, `coredns`, `external-secrets`, `onepassword-connect`,
  `rook-ceph-cluster`, `longhorn`, `longhorn-volumes`;
- the Kustomizations that own the CNPG Postgres clusters;
- the PriorityClasses;
- every Namespace.

Retiring a protected object takes a manual delete after its Git removal.

## Per-app artifacts (source-watcher pilot)

Every child reads the one `home-ops-kubernetes` GitRepository, so every commit
to `main` gives all ~320 children a new source revision and each of them
re-reconciles, whether or not its files changed. Flux's source-watcher can
instead publish an `ExternalArtifact` per app whose revision is a digest of only
that app's files. A child sourced from it reconciles when its own content
changes, or on its interval.

### Baseline (measured 2026-12-06)

| Measure | Value |
|---|---|
| Commits to `main` | 36/day over 30 days (4–82/day); 216 of 232 in the last 7 days touched `kubernetes/`, ~80% of them a single app dir |
| Child Kustomizations | ~281 reconciling (~320 objects) |
| "Reconciliation finished" per day (Loki) | ~13k on a quiet day (8 revisions) to ~43k on a busy one (81 revisions); ~410 extra reconciles per commit; peak ~10k/hour in a merge wave |
| kustomize-controller CPU | 7k–12k CPU-seconds/day; median 0.05 cores, 5-minute peak 1.3 of its 2-core limit; throttling ~0.004% |
| Workqueue | peak depth 317; queue wait p50 8s, p95 90s |

The load is real during merge waves but cheap: the controller is well under its
limit and barely throttled. The thing a rollout would improve is merge-wave
queue latency (p95 ~90s before an unrelated app's change applies), not
capacity. Hence a one-namespace pilot, not a migration.

### The pilot: `renovate`

`renovate` was chosen because it is one app dir, it is not household-facing, and
it sits outside auth, networking, storage and databases. If its source breaks,
Renovate PRs pause; nothing else notices.

- `flux-instance` lists the `source-watcher` component. flux-operator then also
  adds `--feature-gates=ExternalArtifact=true` to kustomize-controller and
  helm-controller, so **enabling or removing the component restarts both
  controllers once**. Reconciles in flight are retried; the restart takes about
  as long as a Flux upgrade does.
- `renovate-artifacts` (Git-sourced, `dependsOn: flux-instance`) applies the
  `ArtifactGenerator` in `renovate-operator/artifacts/`. It produces the
  `renovate-operator` ExternalArtifact, which holds
  `kubernetes/apps/renovate/renovate-operator/` (minus `artifacts/` and
  `ks.yaml`) and `kubernetes/components/` at their repo paths, so the children
  keep their `path:` values.
- The three renovate children carry the literal label
  `home-ops.io/source: external-artifact` and declare
  `sourceRef: {kind: ExternalArtifact, name: renovate-operator}`. The parents'
  sourceRef patch targets `home-ops.io/source!=external-artifact`, which also
  matches unlabelled children, so every other child renders exactly as before.
  `prune`, `retryInterval`, the opt-out and the deletion defaults still apply to
  the pilot. `tools/lint-flux-ks.py` requires the label and the ExternalArtifact
  sourceRef together; `tools/lint-flux-parents.py` requires the scoped sourceRef
  patch.
- Substitution is unchanged: the parent's `postBuild` and the
  kustomize-mutating-webhook act on the child object, not its source.

Placement rules:

- **Never let a parent render an `ArtifactGenerator` directly.** If its CRD is
  missing, the parent's dry-run fails and the whole tier stops. Put it in its
  own Git-sourced child, as `renovate-artifacts` is, so a missing CRD fails only
  that child.
- **The generator's child must stay Git-sourced.** A child that reads the
  artifact it applies can't recover once the artifact is gone.

### When source-watcher is down

The artifact is served from source-watcher's own (ephemeral) storage. While it
is down, the pilot children fail to fetch their source and go NotReady. A failed
fetch never reaches apply or garbage collection, so nothing in `renovate` is
changed or deleted; Renovate just gets no new config until it is back. On
restart the generator rebuilds the artifact. If it stays down, roll back.

### Rollback

1. Delete the `home-ops.io/source` label, the `sourceRef` and the
   `renovate-artifacts` dependsOn entry from the three children in
   `renovate/renovate-operator/ks.yaml`. The parents' patch gives them the
   GitRepository again; their inventories are unchanged, so nothing is pruned.
2. Same or a later PR: remove the `renovate-artifacts` Kustomization and the
   `artifacts/` dir. Pruning the generator garbage-collects its ExternalArtifact.
3. Last, and only once no generator remains: drop `source-watcher` from the
   `flux-instance` components (another restart of both controllers).

### Judging it

After a week, compare the renovate children's "Reconciliation finished" count
in Loki with that of a Git-sourced child on the same interval. They should
reconcile on renovate commits and on their interval only. Extend the pattern
only if merge-wave queue latency is a felt problem; the CPU numbers above don't
justify it.

## Moving a dir between parents

A move changes which parent owns a set of objects. Garbage collection deletes an
object only if its live owner labels still name the pruning parent, but two
pruning parents on independent timers can race. So a move always runs in a
**window** in which every involved parent is `prune: false`:

Every check below is a mode of `tools/tier-move-gates.sh` (also
`just k8s tier-gate <mode>`), read-only against the cluster. Run it from a
checkout at the revision under test.

1. Freeze writers: suspend the home-ops RenovateJob, and merge nothing else.
   Record the baseline: `tier-gate baseline`. Once the window PR (step 2)
   merges, the `move-window-freeze` Lint job fails any PR that changes
   `kubernetes/apps/` or `kubernetes/tiers/`. It gates only CI that runs
   during the window, because branch protection does not require branches
   to be up to date, so re-run Lint on the open PRs that touch those paths:
   `tier-gate freeze-prs` lists them.
   Anything removed from a parent's root during the window is dropped from its
   inventory rather than collected.
2. PR: the source (and, if it already exists, the destination) parent →
   `prune: false`, each with the annotation
   `home-ops.io/move-window: "<this PR's number>"`. `tools/lint-flux-parents.py`
   rejects `prune: false` without it, so a window can't be left open by
   accident.
3. PR (single commit): add or extend the destination root, and remove the dirs
   from the source root. A new parent is created with `prune: false` and the
   same `home-ops.io/move-window` annotation. Its description carries the line
   `Move-Window: <window PR number>`, which exempts it from the freeze job (as
   it does a correction inside the window). Before
   pushing: build every root, check the union of all roots has no duplicates
   and equals the pre-window set (`tier-gate union`), and run both lints.
4. Reconcile destination → source → destination. Check:
   - each parent's inventory equals its render, and the moved objects have left
     the source (`tier-gate move <dest> <src>`);
   - owner labels name the new parent (`tier-gate owner`);
   - no child Kustomization's `generation` changed (`tier-gate gen`);
   - nothing was deleted (`tier-gate gcwatch <since>`).
5. Leak check: no object labelled for a parent is missing from its inventory
   (`tier-gate leak <parent>`, for every involved parent).
6. PR: every involved parent → `prune: true` (and drop the
   `home-ops.io/move-window` annotation), once each parent's
   `lastAppliedRevision` includes the move (`tier-gate flip-pre <move commit>`
   checks that plus the owner and leak gates). Then unfreeze. After each merge,
   `tier-gate postmerge <commit>` waits for CI on main and checks the runners.

A correction inside the window (a dir in the wrong tier) is safe while every
side is `prune: false`. After the window closes, any further move needs a new
window.
