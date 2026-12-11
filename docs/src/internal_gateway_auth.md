# Internal gateway auth (login by default)

The internal gateway's `https` listener requires an Authelia login by
default, the same way the external gateway does. One Gateway-level
`SecurityPolicy`, `internal-default-extauth`
(`kubernetes/apps/network/envoy-gateway/config/securitypolicy-internal.yaml`),
sends every route through Authelia ext-authz with `failOpen: false`. It is
a field-for-field copy of `external-default-extauth`.

A route opts out of the default only by carrying a `SecurityPolicy` of its
own. With `mergeType` unset (as everywhere in this repo), Envoy Gateway
applies only the most specific policy, so a route-level policy fully
replaces the gateway default for that route.

## The convention: a new route is denied until it is classified

Authelia runs with `default_policy: deny`. A new route on `internal:https`
with no policy of its own is therefore gated by the gateway default, and
then **denied** to everyone until its host is in an Authelia ACL rule. Give
every new internal route exactly one of these:

| Class | What to add | Use for |
|---|---|---|
| **Gated** (the default) | The host in an Authelia `access_control` rule (`kubernetes/apps/auth/authelia/app/configmap.yaml`): the admin tier (`group:lldap_admin`) or the household tier | Admin UIs, dashboards, anything without its own login |
| **Own auth** | A route-level `SecurityPolicy` with extAuth, JWT or OIDC | Routes that need a different gate than the default |
| **Public** | `securitypolicy-public.yaml` next to the HelmRelease, named `<route>-public`, with only `authorization.defaultAction: Allow` targeting the route | Apps with their own login, machine clients (APIs, registries, ingest), kiosks and media clients that cannot follow a login redirect |

A `-public` policy must say **why** in its header comment, starting with
"Deliberate PUBLIC exemption from the internal gateway's default extAuth".
Target the narrowest route: split admin or write paths onto a separate
route that stays gated (for example `ollama-admin`, `grafana` vs
`grafana-public`).

**Pin the listener.** Every `parentRefs` entry to the `internal` or
`external` Gateway must set `sectionName: https`. The default policy targets
the `https` listener only; a parentRef without `sectionName` also attaches
the route to the `http` listener, where no default applies. Only the
http-to-https redirect routes and the PUMP ingest route (a device that can
only POST plain http, authenticated by the app) may use `sectionName: http`.
`tools/lint-gateway-section-name.py` enforces this in pre-commit and CI, for
raw HTTPRoutes and HelmRelease `route:` values alike; its allowlist is the
place to add a reviewed exception.

Precedence across routes on the same hostname follows Envoy Gateway's
ordering: Exact, then RegularExpression, then PathPrefix, with the longer
prefix first. A path-scoped `-public` route therefore wins over a gated
catch-all `/` route on the same host.

## What the gateway gate does not cover

The gate applies only to traffic that goes through the Gateway. A
`type: LoadBalancer` Service is reached directly on its own VIP and is not
covered, for example a UI also published on a LoadBalancer VIP; its access
control is the app's own and the network's. Prefer an HTTPRoute over a
LoadBalancer Service for anything with a web UI.

## Authelia side

- Login sessions are shared across hosts (one cookie on the parent domain).
- Session inactivity is **5 minutes** (expiration 1 hour, remember-me
  1 month). Apps that hold long-lived API or WebSocket calls and have their
  own login (Open WebUI) are `-public` for this reason.
- Changing the ACL edits the Authelia ConfigMap; Reloader rolls the
  Authelia pods (2 replicas, PDB `minAvailable: 1`).

## SPOF and break-glass

Authelia is the gate for every gated internal route. With
`failOpen: false`, an Authelia outage denies those routes rather than
opening them; `-public` routes do not touch Authelia and keep working.

Authelia's dependencies: lldap (2 replicas), its CNPG Postgres, the
`dragonfly-auth` session store (3 replicas) and `postgres-authelia`.

An Authelia outage shows up as **403** from Envoy on gated routes, not a
503: the policy leaves `statusOnError` unset, and Envoy's ext_authz default
on a failed check is 403 Forbidden. Check Authelia's pods before debugging
the app.

Break-glass when Authelia is down:

- `kubectl port-forward` to the app's Service bypasses the gateway; or
- revert the PR that added `internal-default-extauth` (one file plus one
  kustomization line). Flux prunes the policy and every route returns to
  route-level policies only.

## Interim exemptions

- `kagent-mcp` (the kagent agents-as-MCP endpoint) is `-public` as an
  interim, because its CLI MCP clients cannot complete a browser login.
  Follow-up: give the client configuration a token-minting header helper,
  then replace `kagent-mcp-public` with a JWT or extAuth policy (with a
  security review before that change).

## Grafana public dashboard (Home Assistant GPU panel)

The Home Assistant GPU panel embeds a Grafana public dashboard served by
the `grafana-public` route. The `gpu-public` dashboard is provisioned from
the repo, but the public share is a row in Grafana's database, with a fixed
uid and an access token kept in 1Password
(`op://kubernetes/grafana/GPU_PUBLIC_DASHBOARD_TOKEN`, 32 lowercase hex
characters). Create or repair it with:

```sh
just k8s grafana-public-dashboard --dry-run   # report only
just k8s grafana-public-dashboard
```

The recipe is idempotent:

- if the share is missing, it creates it;
- if the share is disabled, it re-enables it;
- if the share is present and enabled, it changes nothing;
- if a share exists with a different token, it stops with an error.

It uses a short-lived `kubectl port-forward` to the Grafana Service and
never prints the token. **Rerun it after any Grafana database restore.**

The iframe URL must be exactly `https://grafana.<domain>/public-dashboards/<token>`,
with **no trailing slash**. The route's regular expression matches the whole
path, so with a trailing slash the request falls through to the gated route
and the panel shows a login redirect.

## Checking coverage

Before adding the gateway default, or after adding routes, list every
route attached to `internal:https` and confirm each one has either its own
`SecurityPolicy` or an Authelia ACL host:

```sh
kubectl get httproute -A -o json   # parentRefs name=internal, sectionName https or unset
kubectl get securitypolicy -A      # Accepted; the gateway default shows Overridden for exempt routes
```

A gated route with no ACL host is a lockout for everyone.
