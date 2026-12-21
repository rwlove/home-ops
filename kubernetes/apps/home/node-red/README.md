# Node-RED

Visual, flow-based automation that complements Home Assistant for wiring
IoT devices and services together. Deployed as an app-template
`StatefulSet` in the `home` namespace.

## Deployment notes

- **Image:** `ghcr.io/node-red/node-red`; editor/UI on port `1880`,
  exposed via the internal HTTPRoute at `node-red.${SECRET_DOMAIN}`. Only
  envoy reaches `1880`: `node-red-ingress-deny` (`app/cnp-ingress-deny.yaml`)
  blocks every `home` pod and node traffic, which the shared intra-namespace
  and host-probe baselines would otherwise admit.
- **IoT VLAN:** a Multus secondary NIC (`node-red-iot-static`) attaches the
  pod directly to the IoT VLAN (20) so flows can reach IoT devices, mDNS,
  and broadcasts; the pod is pinned via node affinity to `vlan-iot` nodes.
- **Settings:** `settings.js` is Git-managed
  (`app/resources/settings.js`, ConfigMap `node-red-settings`, mounted
  read-only at `/data/settings.js`). It binds the editor and admin API to
  the pod's cluster IP (`uiHost` from the downward-API `POD_IP`), not
  every interface. The credential key is not in `settings.js`; it stays
  on the data volume.
- **Persistence:** flows and credentials live on the `node-red-data-pvc`
  Longhorn volume (projects mode enabled).
- **Context stores:** `default` is in-memory; `file` (localfilesystem,
  `/data/context`, outside the project repo) is persistent. The Home
  Assistant nodes keep their state in context and must be pointed at
  `file` once, in the editor's Home Assistant storage prompt (saved in
  Node-RED's runtime settings on the volume).
- **Runs as UID/GID 568** with `NET_ADMIN`/`NET_RAW` for IoT probing.
- **Git push:** Node-RED commits the project on every Deploy (Projects
  workflow mode `auto`) but has no auto-push. The `git-push` native sidecar
  (`app/resources/git-push.sh`) pushes those commits to the project's GitHub
  remote every 10 minutes. It's fast-forward only: it never force-pushes or
  pulls, and refuses any commit that touches a credential file
  (`flows_cred.json` is gitignored). It authenticates with a fine-grained
  PAT scoped to that one repo, from 1Password via the `node-red-git`
  ExternalSecret; the token is mounted only in the sidecar, never in the
  Node-RED container. If local history diverges from the remote, it logs an
  error and stops pushing until someone reconciles by hand.

## Integrations

- **Home Assistant** — via the `node-red-contrib-home-assistant-websocket`
  palette. Install it through the Palette Manager, per the
  [upstream guide](https://zachowj.github.io/node-red-contrib-home-assistant-websocket/guide/#using-the-palette-manager).
- **MQTT** — the in-namespace EMQX broker.
- **External HTTP** — arbitrary HTTP-request nodes (egress allowed to
  ports 80/443); flow URLs live in the flow DB and change at user
  discretion.
