# matter-server

[python-matter-server](https://github.com/matter-js/python-matter-server)
— the Matter controller Home Assistant's Matter integration talks to.

## Networking

Runs with a Multus macvlan secondary NIC (`net1`) on the IoT VLAN (20,
`matter-server-iot-static`) and `--primary-interface=net1`, so Matter device
traffic (mDNS / IPv6 multicast / commissioning) reaches the IoT segment and
bypasses Cilium. The pod's primary `eth0` stays on the cluster network for the
WebSocket API, the LoadBalancer VIP, and startup egress (PAA certs / DCL vendor
info — see the `egress` block in `app/cnp-allow.yaml`).

## Thread

Matter-over-Thread devices are reached through the in-cluster border router
([`../otbr`](../otbr/README.md)), which shares the IoT VLAN. matter-server
needs no Thread configuration of its own: its `net1` accepts the router
advertisements OTBR sends (`accept_ra: 1`, `accept_ra_rt_info_max_plen: 128`
in `net-attach/net-attach.yaml`), which carry the route to the Thread mesh.
Don't remove those two sysctls.

## Dashboard UI and API access

The image bundles the matter-server dashboard, served on port `5580`. Port
`5580` is an **unauthenticated control WebSocket**: it can commission and remove
devices. Access is limited in layers:

- The server binds the WebSocket to the pod's cluster IP only
  (`--listen-address=$(POD_IP)`, from the downward-API `POD_IP`), so `5580` is
  not listened on the secondary interface or loopback. The flag affects
  only the WebSocket server; Matter device traffic still follows
  `--primary-interface=net1`.
- It is **not** published on a LoadBalancer VIP; the Service is ClusterIP only.
- On the cluster interface, only envoy (the HTTPRoute) and Home Assistant
  reach `5580`: `matter-server-allow` admits them, and
  `matter-server-ingress-deny` (`app/cnp-ingress-deny.yaml`) blocks every
  other `home` pod and node traffic, which the shared intra-namespace and
  host-probe baselines would otherwise admit.

Matter device traffic never uses this Service (it rides the multus `net1`
NIC), so none of this affects devices.

- **Dashboard:** `https://matter.${SECRET_DOMAIN}/` (internal HTTPRoute, gated
  by `matter-server-extauth`, an admin-only Authelia policy). The dashboard
  auto-connects its WebSocket only when the page URL contains `:5580`; on the
  HTTPS host it prompts once for a WS URL. Enter
  `wss://matter.${SECRET_DOMAIN}/ws` (envoy proxies the upgrade over
  HTTP/1.1). The value is stored in that browser's localStorage, so it is a
  one-time step per browser. The Glance tile links to this host.
- **Home Assistant (if the Matter integration is configured):** use in-cluster
  Service DNS, `ws://matter-server.home.svc.cluster.local:5580/ws`, never a
  LAN address.
