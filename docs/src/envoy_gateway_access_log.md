# Envoy Gateway access log

Status: **Implemented.** Owner: network-operator. Last updated: 2026-12-27.

Source: `kubernetes/apps/network/envoy-gateway/config/envoy.yaml`
(`EnvoyProxy.spec.telemetry.accessLog`). The `internal` and `external` Gateways
share this one `EnvoyProxy`, so both emit the same fields.

## Format

One JSON object per request on the proxy container's stdout. Vector ships it
untouched; Loki labels stay `app`, `namespace`, `node` (no field is a label).
Query with `| json`:

```logql
{namespace="network", app="envoy"} | json | listener=~".*internal.*" | response_code >= 500
{namespace="network", app="envoy"} | json | response_flags != "-"
```

| Field | Source | Note |
|---|---|---|
| `start_time`, `authority`, `method`, `protocol` | request | |
| `path` | `%PATH(NQ:ORIG_OR_PATH)%` | Pre-rewrite path, **query string stripped** |
| `response_code`, `response_flags`, `response_code_details` | response | `response_flags` is `-` when clean |
| `upstream_transport_failure_reason` | upstream | Set on TLS or connect failures |
| `bytes_received`, `bytes_sent`, `duration_ms` | stream | |
| `upstream_host`, `route_name` | routing | `route_name` encodes the HTTPRoute namespace and name |
| `listener` | `%LISTENER_NAME%` | Names the Gateway; both gateways log as `app="envoy"` in Loki |
| `request_id`, `user_agent` | request headers | |
| `client_ip` | `CF-Connecting-IP`, else the TCP peer | See below |
| `peer_ip` | TCP peer | Cloudflared pod, or the LAN client |

## Trust

`client_ip` takes `CF-Connecting-IP` when present. On the external path
cloudflared sets it. On the internal gateway any LAN client can send that
header, so `client_ip` is a log field only. Never use it for an authorization
decision; `peer_ip` is the address the proxy actually saw.

## Why not the default

The Envoy Gateway default is also JSON, but it logs the original path including
the query string, has no Cloudflare client address (only `x-forwarded-for`), and
carries upstream-defined keys we do not control.

## Rollout and rollback

The access log is part of the listener configuration Envoy Gateway pushes over
xDS. The proxy bootstrap (the container args) is not changed, so the proxy pods
do not restart. Rollback: revert the commit; Flux restores the default format.

## Volume

About 1.2M requests per week through the `https` listener of both Gateways
(mean 2 per second, 5-minute peak 8 per second), so about 170k lines a day at
roughly 500 bytes each. The default format already logs every request; this
format is slightly smaller, so Loki volume does not grow.
