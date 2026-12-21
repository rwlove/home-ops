# GPU routing

This file is the source of truth for model-to-GPU routing in this
cluster. It used to defer to a canonical doc in the `langgraph-agents`
repo (`hardware-routing.md`), but that doc described langgraph-agents'
own internal per-agent routing factory — machinery that no longer
exists (the fleet was decommissioned 2026-07-06, no value delivered).
There was no cluster-wide routing content there beyond what's already
below; nothing was migrated because there was nothing left to migrate.

## Local cluster GPU inventory

- **P40** (Pascal, sm_61, 24GB VRAM) — on worker7, a beast VM (CRI-O; worker8 until 2026-12). Used for
  ≤8b-class inference (qwen2.5:7b, qwen2.5vl:3b) and the bge-m3
  embedder for paperless; Ollama-served. **A
  permanent cluster member, not a transitional one** — it coexists with
  the Spark long term. Serving longevity is bounded by the NVIDIA **R580**
  driver branch (NVIDIA's last to support Pascal; host-managed via
  `driver.enabled: false`): keep worker7's host driver on 580.x, never
  bump to 590+ or the card drops off the cluster. gpu-operator's
  `cuda-validation` can't validate Pascal under CUDA 13 (a false
  negative), so the `operator-validator` DaemonSet is disabled on this
  node by PCI id via
  `node-feature-discovery/rules/gpu-operator-pascal-validator-skip.yaml`
  (home-ops#13689).
- **DGX Spark** (NVIDIA GB10, Grace-Blackwell) — on its own host
  running Ubuntu 24.04 / containerd (the lone non-CRI-O node — see
  `reference_cluster_runtime_inventory` in memory). Used for larger
  inference. It **adds** big-model capacity alongside the P40; it does
  not replace it.

## Runtime split matters for gpu-operator

- Every node except Spark runs CRI-O on CentOS Stream 10; Spark is the
  lone containerd (Ubuntu) outlier.
- gpu-operator's `container-toolkit` DaemonSet is containerd-only.
- PR #11760 installed a `NodeFeatureRule` that auto-labels CRI-O nodes
  (`OS ID = centos/fedora/rhel`) with
  `nvidia.com/gpu.deploy.container-toolkit=false`, skipping the
  toolkit DS on those nodes.
- The CRI-O nodes are staying on CentOS Stream (the 2026-12 migration
  went CS9 → CS10, not to Ubuntu), so the rule is permanent.

## DCGM counters on GB10

Re-verified live 2026-07-24 (driver 580.142). The picture improved
since the original May observation — `GPU_UTIL` now works:

- **Working:** `GPU_UTIL` (tracks load — read 36→96 under comfyui load),
  `GPU_TEMP`, `POWER_USAGE`, `SM_CLOCK`, `TOTAL_ENERGY_CONSUMPTION`.
  Prefer `GPU_UTIL` for "is GB10 busy" now; `POWER_USAGE` is a fine
  secondary (no longer the *only* proxy).
- **Still dead:** `MEM_COPY_UTIL` and `MEMORY_TEMP` stuck at 0;
  `GR_ENGINE_ACTIVE` and all `FB_*` (memory) fields **absent** (field
  not registered).
- **GPU memory (`FB_USED`) is permanently unavailable** — unified
  LPDDR5X, no discrete framebuffer, so `nvmlDeviceGetMemoryInfo`
  returns `NOT_SUPPORTED`. NVIDIA states "no plans to support DCGM on
  Spark." **No firmware/BIOS/driver fix exists.** Read GPU memory from
  `/proc/meminfo` on the Spark host (`kubectl top` undercounts CUDA on
  GB10). The `dcgmi dmon -e 1001` workaround for `GR_ENGINE_ACTIVE`
  (dcgm-exporter#662) is **not runnable** here — the exporter build is
  distroless with no `dcgmi`, and the field isn't registered on GB10.
- The fix for `GPU_UTIL` landed with the driver string unchanged
  (580.142), so it came from the DCGM-exporter/gpu-operator side or
  firmware, not the driver.

## GB10 power-delivery / clock-limit gotcha

Community-reported (NVIDIA DGX Spark GB10 forum + r/LocalLLM), not yet
independently reproduced on our unit — treat as a lead, not gospel:

- There's a **power-delivery bug** that sneakily degrades throughput.
  A reboot does **not** clear it; check the NVIDIA dev forum GB10
  category if the Spark feels slow with no obvious cause. Pairs with
  the DCGM caveat above — `POWER_USAGE` is a live counter, watch it
  for anomalies.
- Two operational levers users run to keep it stable:

  ```sh
  # drop page-cache remnants periodically
  sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches'
  # cap GPU clocks if you hit crashes under load
  sudo nvidia-smi -lgc 200,2300
  ```

  The clock cap trades a little peak throughput for stability; only
  reach for it if the Spark is crashing under inference load.

## Community model picks for a single GB10 (reference)

External signal from r/LocalLLM DGX Spark owners — anchors for what
"larger → Spark" means in practice. Not a mandate; we haven't
benchmarked these on our unit:

- **Qwen 3.5 122B-A10B** — the common single-Spark top pick; users
  report comfortable 192k-token context.
- **Qwen 3.6 27B (with MTP) / 35B-A3B** — faster MoE option; the
  35B-A3B reportedly follows the Claude/opencode/codex agentic-coding
  loop better.
- **MiniMax M2.7 AWQ 4-bit** — favored on 2× Spark clusters (~25 tok/s
  on a 110k-token session, ~2K tok/s prompt-processing); too big for a
  single node.
- Utility models people co-locate until capacity-bound: **bge-m3**
  (embeddings, which we already run), **Parakeet** / **Qwen TTS**
  (speech).
- Serving consensus is **vLLM over Ollama** for the Spark (headless
  inference server), vs the P40's current Ollama serving.

Benchmarks aggregator: <https://spark-arena.com>.

## Routing decisions

- Rule of thumb: ≤8b → P40; larger → Spark. Both are permanent — this
  is a stable capacity split, not a transition.

## P40 warm set

The P40 Ollama keeps a fixed set of models loaded at all times. This list
is the source of truth for it:

| Model | VRAM | Consumers | Warm probe |
|---|---|---|---|
| `qwen2.5:7b` | 4.9 GB | HA voice / ai_task, litellm `fast` + `strong` fallback, Open WebUI tasks, opencode `small_model` | `ollama-chat-warm` |
| `qwen2.5vl:3b` | 2.9 GB | Frigate GenAI, wardrowbe vision | `ollama-vlm-warm` |
| `bge-m3` | 0.7 GB | paperless embeddings | `ollama-embed` |

- **Pinned.** `OLLAMA_KEEP_ALIVE=-1`, so nothing unloads on idle. Each
  model also has a 5-minute warm probe that reloads it after any unload.
- **Packed.** `OLLAMA_MAX_LOADED_MODELS` equals the size of this set, and
  the model PVC holds only these models. At the cap, a fourth model's load
  evicts the least-recently-used one whatever its keep-alive. So adding a
  P40 model changes four things together: this table, the cap, an
  `ollama-resident-*` probe and module, and its warm probe. Check P40
  headroom against Immich CLIP bursts first (see `docs/src/p40.md`).
- **Watched.** `ollama:model_resident{model}` (1 = loaded) is each
  model's load/unload timeline. `OllamaWarmModelNotResident` fires when
  self-heal fails. The Loki rules `OllamaModelEvicted`,
  `OllamaKeepAliveNotPinned` and `OllamaModelExpired` record why. The
  runbook is in `docs/src/p40.md` § Model residency.

## Model tiers (litellm)

Consumers do not point at a GPU backend directly. They call a **model
group** on `litellm` (`ai/litellm`), which fronts both GPUs with
automatic failover. Source of truth: `kubernetes/apps/ai/litellm/app/config.yaml`.

| Group | Primary | Fallback | Used by |
|---|---|---|---|
| `strong` | Spark vLLM `qwen3.6-35b-a3b` (`vllm-driver-spark`) | P40 Ollama `qwen2.5:7b` (6144-token input cap, pre-call checked; must track `OLLAMA_CONTEXT_LENGTH` 8192) | every kagent agent (`ModelConfig` `strong`) |
| `fast` | P40 Ollama `qwen2.5:7b` | Spark vLLM `qwen3.6-35b-a3b` | `ModelConfig` `fast` exists; no agent uses it today |
| `decompile` | Spark vLLM `llm4decompile-9b-v2` (4096 ctx) — **parked at 0 replicas by default** | **none, deliberately** — a general model is not a safe substitute | re-toolbox (`decai`, RE sessions only) |

- New agents/consumers pick a **group**, not a backend. Default to
  `strong`; use `fast` only for short mechanical work.
- Changing a group's model is a one-line `litellm` config edit; check
  the Spark memory budget against ComfyUI (shared GB10) before pinning
  anything bigger.
- **`decompile` is parked by design (scale-to-zero since 2026-10-29).**
  `vllm-llm4decompile-spark` rests at `replicas: 0` so its ~22 GiB is not
  held on the shared GB10 pool between RE sessions. The group stays
  defined on purpose: with no endpoints behind the Service, a call fails
  fast (connection refused / 503 after litellm's 2 retries) instead of
  silently degrading to a general model. Its only caller is re-toolbox
  `decai`, used interactively, so nothing else sees the error. Unpark for a
  session (weights are cached on the PVC; warm start ~2-3 min):
  `kubectl scale statefulset vllm-llm4decompile-spark -n ai --replicas=1`,
  wait for rollout, run the session, then scale back to 0. Check Spark
  `MemAvailable` first (`vllm-driver-spark` holds ~41 GiB as of the
  2026-12-12 re-measure; 7-day minimum `MemAvailable` was ~43 GiB).
  A Flux upgrade of that HelmRelease mid-session resets it to 0. The
  `SparkVllmDecompilePodDown` alert is expected to be quiet while parked.
  `vllm-coder-spark` is likewise parked at 0. Heavy coding rides the
  driver; no coder model is warm on the P40 (opencode's `small_model` is
  `qwen2.5:7b`).
- The fallback leg is the degraded path: an over-window prompt to the
  7B fallback is rejected (`ContextWindowExceededError`), not silently
  truncated.

## What this is NOT

- Not a snapshot of every node's hardware — `kubectl get nodes -o yaml
  | grep nvidia` is the source of truth.
