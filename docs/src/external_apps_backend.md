# Off-cluster appliance UIs on the internal gateway

Status: **Implemented.** Owner: network-operator. Last updated: 2026-12-27.

Source: `kubernetes/apps/network/external-apps/`. The Authelia ACL entries are in
`kubernetes/apps/auth/authelia/app/configmap.yaml` (admin tier).

## What

Management UIs of devices that are not in the cluster are published on the
`internal` Gateway, so they get the real wildcard certificate and an Authelia
login instead of a per-device self-signed certificate.

| Host | Device | Backend endpoint (internal zone) |
|---|---|---|
| `idrac-ui.<domain>` | Dell iDRAC (beast) | `idrac.<domain>:443` |
| `ups-1500-ui.<domain>` | APC UPS-1500 network management card | `ups-1500-mgmt.<domain>:443` |
| `ups-3000-ui.<domain>` | APC UPS-3000 network management card | `ups-3000-mgmt.<domain>:443` |

Each device is one `Backend` (`gateway.envoyproxy.io/v1alpha1`, an FQDN
endpoint on 443 with `tls.insecureSkipVerify`) plus one `HTTPRoute` on
`internal:https`. The route host is `<device>-ui`, never the device's own name:
the bare name is the device's A record on brain and must keep pointing at it.

The devices all serve a self-signed certificate over TLS 1.2. The proxy
re-encrypts to them without verifying, because there is nothing to verify
against. The hop is a LAN hop inside the house.

## Auth

The routes carry no SecurityPolicy of their own, so the gateway default
(`internal-default-extauth`, see [internal_gateway_auth.md](internal_gateway_auth.md))
applies. The three hosts are in the `group:lldap_admin` Authelia rule; there is no
household tier and no public exemption. Authelia down means these UIs are denied
(403); the devices' own addresses still work.

## `enableBackend`

The `Backend` API is off by default in Envoy Gateway. It is enabled in the
`envoy-gateway` HelmRelease (`extensionApis.enableBackend: true`). With it on,
any HTTPRoute can target an arbitrary FQDN or IP the proxy can reach. That is
accepted here because only Flux writes routes. Do not allow a namespace where
users create their own HTTPRoutes without revisiting it.

The controller reads `extensionApis` only at startup and the chart has no
checksum annotation, so a values change does not restart it. The HelmRelease
therefore carries the Reloader annotation on the controller Deployment, plus a
pod-template annotation that forced the one restart needed to turn Backend on.
Check `kubectl -n network get pods -l control-plane=envoy-gateway` shows a fresh
pod after any change to these values.

## Network path

The proxy resolves the FQDN through CoreDNS, which forwards the internal zone to
brain. Egress from the proxy pods is `envoy-proxy-allow`
(`kubernetes/apps/network/envoy-gateway/app/cnp-allow-envoy-proxy.yaml`): the
devices are outside the cluster (Cilium identity `world`) and already match its
`world` 80/443 egress rule. A Backend on any other port needs a rule added
there, or the drop is silent (a 503 with `upstream_connect_error` or a timeout).

## Not included

- **Omada controller.** It already has a trusted-certificate name,
  `omada.<domain>:8043`, from `omada-cert-sync` (brain's own DNS record and the
  cluster wildcard). Routing it through the cluster would add Authelia, Envoy and
  Cilium to the path to the controller that manages the network, for no
  certificate gain.

## Adding a device

1. Confirm the device has a stable internal-zone DNS name (NetBox `dns_name`);
   otherwise leave it out.
2. Copy one of the files in `app/`, change the names, add it to the
   kustomization.
3. Add `<name>-ui.${SECRET_DOMAIN}` to the admin rule in the Authelia ConfigMap in
   the same PR; without it the route is denied.
4. If the device has a trusted certificate, drop `tls.insecureSkipVerify` and use
   a `BackendTLSPolicy` or `tls.caCertificateRefs` instead.

## Rollback

Revert the PR. Flux prunes the Backends and routes; the devices are untouched and
keep their own addresses. `enableBackend` can stay on or be reverted with it.
