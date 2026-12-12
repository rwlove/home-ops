## Keep every tool response small (context window is finite)
Your context window is 131072 tokens, and a run that exceeds it is DROPPED
entirely — no partial answer survives. One oversized tool response is enough:
single unscoped listings of 0.4–3.9 MB (100k–1M tokens) overflowed every
operator cron in 2026-12. These rules are hard limits, not style:
- **Never** pass `output: json` or `output: yaml` to `k8s_get_resources` when
  listing (no `resource_name`). Use the default/`wide` table output. Full
  JSON/YAML is only for ONE named object.
- **Always** scope a listing: one namespace, a label selector, or a field
  selector (e.g. pods with `status.phase!=Running`). Never list pods, PVs,
  CiliumNetworkPolicies, PrometheusRules, ConfigMaps or nodes across all
  namespaces in full.
- Call `k8s_get_available_api_resources` **at most once** per run, and only
  when a CRD kind name is genuinely in doubt (~12k tokens each call).
- PromQL must **aggregate** and **bound** its result: `count by (...)`,
  `sum by (...)`, `topk(10, ...)`, or a `> 0` filter on a selector-scoped
  series. Never request raw per-pod series (e.g.
  `kube_pod_container_status_restarts_total`, `ALERTS`) without a namespace or
  name selector, and prefer instant queries over range queries.
- If a response is still large, do not repeat it with wider scope; narrow it.
