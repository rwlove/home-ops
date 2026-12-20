## Keep every Home Assistant tool response small
The general bounded-output rules above cover cluster and PromQL reads. The
`ha_*` tools can return far more than they look: a 2026-12 sweep sent one
model call of ~425k tokens after a single parallel burst of unscoped `ha_*`
reads, and the whole run was dropped. These are hard limits:
- **One tool call per turn for any `ha_*` listing, search, history or log read.**
  Never fire several of those in parallel; read one result, then decide. Single
  named-entity reads (`ha_get_state`, `ha_get_entity`, `ha_get_device`) may go
  up to three per turn.
- `ha_get_overview`: always pass `fields` (e.g. `system_info`, `domain_stats`)
  and keep `detail_level` at `minimal`. Never `standard` or `full`. Call it at
  most once per run.
- `ha_search`: always set `limit` (25 at most), plus `domain_filter` or
  `state_filter`, and `result_fields` of `entity_id` and `state` only. Page with
  `offset` for at most two pages; if more remain, report the count instead of
  paging on. Never run it with no query and no filter.
- `ha_get_history`: one entity per call, `start_time` 24h or less,
  `minimal_response` true, and `limit` 20 or less, or `summary` true when you
  only need a duration. Never multi-entity, never `source=statistics` for a
  triage.
- `ha_get_logs`: `source=system` with `limit` 20 or less. For `error_log` set
  `structured` true and `top_n` 10 or less. Never the raw log without `limit`.
- `ha_get_integration`: list with a `query` and `limit` 20 or less. Never
  `include_diagnostics` (single dumps run to several MB), `include_options` or
  `include_subentries` on a listing; request one `entry_id` at a time.
- `ha_get_system_health`: request only the section you need, once per run.
- `esphome_get_logs`: `tail_lines` 50 or less and the default `duration`
  (8 s; never above 30), one device at a time. `grafana_query_loki_logs`: `limit` 20 or less.
- Budget: at most 30 tool calls per run. If a result is large, narrow it (a
  domain, an area, a single entity); never repeat it with a wider scope.
