# tools/

Operational helper scripts for the home-ops cluster. Most assume `kubectl`,
`flux`, and `ssh root@<node>` access. None of them are part of the GitOps
flow — they're for ad-hoc operator work.

**Convention:** a *one-shot* `kubectl`/`flux` incantation belongs as a `just`
recipe (`just k8s …`), not a new standalone script here — recipes are
discoverable via `just --list` and can't rot into dead doc links. Reserve
`tools/` for genuinely multi-step scripts. Cluster lifecycle is `just cluster …`
(see [`init/README.md`](../init/README.md)); bootstrap is `just bootstrap …`.

## Cluster lifecycle / bootstrap

| Script | Purpose |
|---|---|
| `check-kubeadm-config-drift.sh` | Advisory diff of `init/clusterconfiguration.yaml` (what a rebuild installs) vs the live `kubeadm-config` ConfigMap. Run before any rebuild. |

## Cluster-wide

| Script | Purpose |
|---|---|
| `run-on-all-nodes.sh` | Run a command via `ssh root@<node>` on every node (discovered via kubectl). |
| `events.sh` | Watch cluster events with the chatty Flux ones filtered out. Env vars: `NAMESPACE`, `WARNINGS_ONLY=1`, `SHOW_FILTERED=1` (audit), `EVENTS_FILTER_EXTRA`. |
| `get_unfulfilled_deployments.sh` | List Deployments / ReplicaSets / StatefulSets whose ready < desired. |

## CNPG Postgres

| Script | Purpose |
|---|---|
| `check-postgres-dbs.sh` | Show Status / Instances / Ready instances for every CNPG cluster. |
| `check-cnpg-soak.sh` | Post-rollout soak check (restarts, OOMs, memory headroom). |
| `kill-postgres-pod.sh` | Wipe a CNPG replica's PV+PVC+pod so cnpg re-clones from primary. |

## Rook / Ceph

| Script | Purpose |
|---|---|
| `destroy-rook-ceph-cluster.sh` | Catastrophic: tear down the entire Ceph cluster. |

## NFS

| Script | Purpose |
|---|---|
| `replace-and-apply-pvc.sh` | `envsubst` NFS host placeholders into a PVC file then apply. |
| `stop-NFS_HOST_0-volumes.sh` | Scale workloads off NFS volumes served by `brain.${SECRET_DOMAIN}`. |

## Networking & debugging

| Script | Purpose |
|---|---|
| `check_jellyfin-internal.sh` | curl the internal jellyfin hostname. |
| `clear-stuck-cni-sandbox.sh` | Force-remove a cri-o sandbox stuck on a missing CNI plugin. |
| `mcp-stateless-sweep.sh` | Probe every MCP gateway backend with one `initialize` and fail on any that returns an `Mcp-Session-Id` and isn't on its allowlist (the broker never closes backend sessions, so those leak). Run when adding an MCP backend; also `just k8s mcp-stateless-sweep`. |

## GPU / NVIDIA

| Script | Purpose |
|---|---|
| `list_pods_on_nvidia_runtimeclass.sh` | List pods using `runtimeClassName: nvidia`. |

## Cilium / etcd

| Script | Purpose |
|---|---|
| `etcd-defrag.sh` | Defrag the etcd cluster (fixes the `EtcdDatabaseHighFragmentationRatio` alert). |

## Cleanup

| Script | Purpose |
|---|---|
| `remove-failed-storage-jobs.sh` | Delete Failed Jobs in the `storage` namespace. |
| `enable-disable-hr.sh` | Pause/unpause a HelmRelease via the `disable-<app>` commit pattern. |

## Auth + registry helpers

| Script | Purpose |
|---|---|
| `gen-oauth-client-secret.sh` | Generate an Authelia OAuth2 client secret + matching argon2 hash (paste both into `clients.yaml` / 1Password). |
| `check-image-registry.sh` | Verify image registries used in the repo against the allowlist (renovate / PR-review aid). |

## Lint + pre-commit hooks

| Script | Purpose |
|---|---|
| `lint-cnp-empty-rules.py` | Reject CiliumNetworkPolicy manifests that select endpoints but define no ingress/egress rules — Cilium 1.19 silently fails to apply them. Wired into `.pre-commit-config.yaml` and the `Lint` GitHub Actions workflow. |
| `lint-data-classification.py` | App-name (and download-protocol word) scan for the data-classification gate. `files`: every tracked text file except manifests (`kubernetes/**` non-Markdown) and machine image config; `pii-files`: personal identifiers from `$PII_REGEX`, fails if unset; `pr-text`: PR title, body and commit messages (CI only). The restricted app-name list is the `RESTRICTED_APP_NAMES` secret, synced from 1Password by `dataclass-sync.sh` (CI fails closed if unset or if its entry count differs from the `RESTRICTED_APP_NAMES_COUNT` variable); locally it comes from `$DATACLASS_APP_NAMES` or `~/.config/home-ops/data-classification-names`, and the local run warns and skips if neither exists. Tests: `test-lint-data-classification.py`. Wired into `.pre-commit-config.yaml` (`files`) and the `Docs: Data Classification Scrub` workflow. |
| `dataclass-sync.sh` | Push the restricted-name list from its 1Password source (`data-classification` / `restricted_app_names`) to the `RESTRICTED_APP_NAMES` repo secret, the `RESTRICTED_APP_NAMES_COUNT` variable and the local list file, after scanning this checkout with it. `--check` compares entry counts across every copy (incl. the pr-mcp gauge); `--dry-run`. Never prints a name. `just k8s dataclass-sync`. |
| `lint-flux-ks.py` | Require explicit `wait` and `timeout` on every child Flux Kustomization, and reject child `sourceRef` / `retryInterval` / `prune: true` (the tier parents' patch injects and overrides all three). See `.agents/instructions/flux.dependencies.md`. Wired into `.pre-commit-config.yaml` and the `Lint` GitHub Actions workflow. |
| `lint-flux-parents.py` | Require every Flux tier parent in `kubernetes/flux/cluster/ks.yaml` to carry the `home-ops.io/tier-parent` label and the same spec apart from `path`/`prune`, with Orphan, both substitution sources, sourceRef, dependsOn cluster-config and the child-default patches; the parent paths equal the roots one to one; the expected three child-default patches including the `child-prune=disabled` opt-out; `prune: false` only with a `home-ops.io/move-window` annotation; and no other YAML (or root-level patches) in that dir. The parents are inline copies because flate never applies kustomize Component patches. Wired into `.pre-commit-config.yaml` and the `Lint` workflow. |
| `tier-move-gates.sh` | Read-only gates for a move between tier parents (baseline, render union, inventory/owner/leak/generation checks, GC watch, the `prune: true` precondition, post-merge CI). Parents and roots are read from `kubernetes/flux/cluster/ks.yaml`. Steps in `docs/src/gitops_layout.md`; also `just k8s tier-gate <mode>`. |
| `gen-mcp-tool-authz.py` | Generate `kubernetes/apps/mcp-system/mcp-gateway/app/authorizationpolicy-tool-authz.yaml`, the MCP gateway's call-time authorization (Istio DENY rules, stage 3 ships them in dry-run), from the MCPVirtualServers, the MCPServerRegistration prefixes and the consumer edge routes. `--check` fails when the file is stale, or when any MCPGatewayExtension, MCPServerRegistration or MCPVirtualServer is outside `mcp-system` (the controller's write Role covers only that namespace, #17495); `--live` also compares the repo CRs with the cluster. Tests: `test-gen-mcp-tool-authz.py`. Wired into `.pre-commit-config.yaml` and the `Lint` workflow. See `docs/src/mcp_gateway_access_design.md` ("Call-time authorization (stage 3)"). |
| `lint-longhorn-static.py` | Reject any PVC that binds a Longhorn StorageClass without an explicit `volumeName` (dynamic Longhorn is prohibited; Longhorn volumes are static-named, see `.agents/instructions/storage-class.instructions.md`). Also fails when a static volume's PVC request, PV capacity and Volume CR `spec.size` disagree (units normalized; a missing Volume CR is skipped), the romm #17680 drift. Tests: `test-lint-longhorn-static.py`. Wired into `.pre-commit-config.yaml` and the `Lint` workflow. |
| `lint-move-window-freeze.py` | While any tier parent at the PR base carries a `home-ops.io/move-window` annotation, fail a PR that changes `kubernetes/apps/` or `kubernetes/tiers/`, unless its description has the line `Move-Window: <that window's PR number>`. Enforces the move freeze (`docs/src/gitops_layout.md`). CI only (it needs the PR description): the `Lint` workflow's `move-window-freeze` job. |
| `lint-tier-membership.py` | Require every namespace dir under `kubernetes/apps/` to be listed by exactly one Flux parent root (`kubernetes/apps/kustomization.yaml` or `kubernetes/tiers/*/kustomization.yaml`), or commented out in exactly one; roots may list only whole namespace dirs. An unlisted dir is silently unmanaged; a doubly-listed one makes two parents fight over its owner labels. Wired into `.pre-commit-config.yaml` and the `Lint` workflow. |
| `test-prometheusrules.sh` | `promtool check rules` on every `kind: PrometheusRule` document under `kubernetes/` (whatever the file is called), then `promtool test rules` for every `*prometheusrule.test.yaml` (`.spec` extracted from the sibling PrometheusRule), in the pinned Prometheus image (docker or podman, needs yq). Adding a rule or test needs no CI edit. Run by the `Promtool` GitHub Actions workflow (`Rule tests` job, when any `kubernetes/**/*.yaml` changes). |
| `test-app-python.py` | Run every `kubernetes/**/test_*.py` suite (unittest discover) offline in **each** `docker.io/library/python` image its app pins in `app/*.yaml`, so the tests meet the runtime the cluster ships, not the host's. Fails on a failure, zero tests, any skipped test, or no pinned image. Adding tests needs no CI edit. Needs docker or podman. Run by the `Lint` workflow (`python-tests` job). |
| `lint-envsubst-shell-vars.py` | Reject container commands with unescaped shell vars that Flux's `envsubst` post-build would clobber, and `configMapGenerator`/`secretGenerator` source files (comments included) that use a braced variable Flux doesn't define for them (cluster-config, the cluster-secrets keys in `.github/flate-supply.yaml`, or the owning Kustomization's `postBuild.substitute`). Generators annotated `kustomize.toolkit.fluxcd.io/substitute: disabled` are skipped (bit the repo in #17510, fixed #17512). Tests: `test-lint-envsubst-shell-vars.py`. Wired into `.pre-commit-config.yaml` and the `Lint` workflow. |
| `lint-esphome-config-substitutions.py` | Reject unescaped ESPHome `${var}` substitutions in the git-tracked device configs under `kubernetes/apps/home/esphome/app/resources/` — Flux's `envsubst` post-build runs strict-mode over the `esphome-devices` ConfigMap and wedges the Kustomization (bit the repo in #15068/#15070, fixed #15071). Wired into `.pre-commit-config.yaml` and the `Lint` workflow. |
| `lint-readme-drift.py` | Verify that `README.md` badge values match live cluster data. Wired into `.pre-commit-config.yaml`. |
| `check-readme-drift-vs-main.sh` | CI helper that compares README badge values against `origin/main`. Wired into `.pre-commit-config.yaml`. |

## Claude Code operator

> TODO: consider relocating these to `~/.claude-personal/scripts/` — they are Claude Code session helpers, not cluster ops tools, and don't belong alongside `destroy-rook-ceph-cluster.sh`.

| Script | Purpose |
|---|---|
| `claude-worktree.sh` | Create a git worktree (`home-ops.worktrees/<slug>`) on a new `claude/<slug>` branch off `origin/main`. Merged worktrees are removed nightly by the workstation's worktree-reaper (ansible role `desktop/worktree-reaper`). |

## App-specific

| Script | Purpose |
|---|---|
| `frigate_copy_speed.sh` | Tail Frigate logs and print recording copy throughput. |
| `ollama-pull-models.sh` | Pull a predefined set of models into the Ollama instance. |
| `romm-apply-tags.sh` | Apply per-ROM tags in the RomM database after a scan. |
| `immich-frame-video-transcode.sh` | Transcode a video for an Immich frame (reads the Immich API key from 1Password). |

## Subdirectories

| Path | Contents |
|---|---|
| `cluster-upgrade/` | Control-plane / node OS upgrade helpers. |
| `os-cve-scan/` | Host-OS CVE scanning helpers. |
| `git-hooks/` | Repo git hooks (e.g. `pre-commit`). |
| `data/` | Static data used by other tools. |

## One-liner operations (retired scripts)

These were previously stand-alone scripts; recorded here as `kubectl`/`flux`/`ssh` one-liners so the history is grep-able without the file noise.

| Operation | Command |
|---|---|
| Force-reconcile a tier parent | `flux reconcile source git home-ops-kubernetes -n flux-system`, then `flux reconcile kustomization cluster-<infra\|platform\|apps\|media> -n flux-system` (see `docs/src/gitops_layout.md`) |
| Print Ceph dashboard password | `just k8s ceph-password` |
| Spawn netshoot | `just k8s netshoot` (or `kubectl -n downloads run tmp-shell --rm -i --tty --image nicolaka/netshoot`) |
| Run nvidia-smi on a GPU node | `kubectl -n default run nvidia-shell -i --tty --overrides='{"apiVersion":"v1","spec":{"nodeSelector":{"nvidia.com/gpu.present":"true"},"runtimeClassName":"nvidia"}}' --image nvidia/cuda:12.6.2-devel-ubuntu22.04 -- nvidia-smi` |
| nvtop on worker7 (P40) | `ssh -t root@worker7 nvtop` |
| One-time CNPG backup | `just k8s pg-backup-now <app>` |
