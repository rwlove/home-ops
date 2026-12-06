# Envoy Gateway TLS policy

Status: **Implemented.** Owner: network-operator. Last updated: 2026-12-06.

Source: `kubernetes/apps/network/envoy-gateway/config/envoy.yaml`.

## Policy

Two `ClientTrafficPolicy` objects, one per Gateway, with explicit `targetRefs`:

| Policy | Gateway | `minVersion` | `ecdhCurves` |
|---|---|---|---|
| `envoy` | `external` | 1.2 | `X25519MLKEM768`, `X25519`, `P-256` |
| `envoy-internal` | `internal` | 1.3 | `X25519MLKEM768`, `X25519`, `P-256` |

Every other setting (client IP detection, buffers, HTTP/2 windows, HTTP/3,
timeouts, ALPN) is identical in both. Keep them identical when editing.

**Why two policies, not an override.** Envoy Gateway resolves overlapping
ClientTrafficPolicies by target specificity (listener `sectionName` over
Gateway) and then by oldest creation time. `targetRefs` vs `targetSelectors`
carries no precedence. A second Gateway-wide policy would therefore lose to
the older one. The policies must not overlap, so each names its Gateway.

## Post-quantum key exchange

`X25519MLKEM768` is a hybrid: the classical X25519 exchange is still performed,
so a client that does not offer ML-KEM falls back to X25519 with no failure.
Envoy 1.40 (BoringSSL) already negotiated it by default (about 99% of
handshakes) before this change; listing it explicitly pins the behaviour so a
future default change cannot silently drop it. An unknown curve name makes
Envoy reject the listener, so the names were validated against the deployed
Envoy build (`envoy --mode validate`, with a bogus name as a negative control).

## Evidence (envoy 1.40.2, Envoy Gateway 1.10.0, about 6.6 days of listener counters)

| Gateway | TLS handshakes | TLS 1.3 | TLS 1.2 | X25519MLKEM768 | X25519 only | connection errors |
|---|---|---|---|---|---|---|
| internal | 61518 | 61518 | 0 | 61183 | 335 | 0 |
| external | 5941 | 5941 | 0 | 5498 | 443 | 0 |

Counters are the proxy pods' own `envoy_listener_ssl_*` stats (pods up since
the last rollout). Prometheus was not Ready when this was measured, so the
7-day Prometheus series was not used. Envoy does not emit a counter for a
version that has never been negotiated, and none exists for TLS 1.2.

## Rollout and rollback

Envoy Gateway pushes the new listener TLS context over xDS and Envoy drains the
old listener; the proxies do not restart. Established connections finish on the
old context.

Rollback: revert the commit. Flux restores the single `envoy` policy
(`targetSelectors` on all Gateways, `minVersion: "1.2"`).

## Follow-ups

- External TLS 1.3 floor: no TLS 1.2 handshakes were seen there either, but the
  443 X25519-only handshakes mean not every client is a Go/ML-KEM client, and
  the clients on that listener were not individually identified. Measure for a
  longer window before raising it.
