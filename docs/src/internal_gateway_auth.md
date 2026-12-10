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

Precedence across routes on the same hostname follows Envoy Gateway's
ordering: Exact, then RegularExpression, then PathPrefix, with the longer
prefix first. A path-scoped `-public` route therefore wins over a gated
catch-all `/` route on the same host.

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

## Checking coverage

Before adding the gateway default, or after adding routes, list every
route attached to `internal:https` and confirm each one has either its own
`SecurityPolicy` or an Authelia ACL host:

```sh
kubectl get httproute -A -o json   # parentRefs name=internal, sectionName https or unset
kubectl get securitypolicy -A      # Accepted; the gateway default shows Overridden for exempt routes
```

A gated route with no ACL host is a lockout for everyone.
