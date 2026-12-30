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
- **Palette:** Git-managed. `app/resources/package.json` +
  `package-lock.json` (ConfigMap `node-red-palette`) list the palette
  modules at exact versions. The `palette` init container
  (`app/resources/palette-install.sh`, same image as the app) runs
  `npm ci` into `/data` before Node-RED starts, but only when the
  lockfile's sha256 differs from `/data/.palette-lock.sha256`, so routine
  restarts never touch the npm registry. The install is staged and
  swapped in only on success. If it fails (registry down, bad release,
  180s cap hit) Node-RED starts on the previous palette with an `ERROR`
  line in the `palette` container log, and the next restart retries.
  Renovate opens one `Node-RED palette` group PR per bump, merged by hand.
  Merging it changes the ConfigMap, Reloader restarts the pod, and the
  init container installs the new set. The editor's Palette Manager is
  disabled in `settings.js` (`externalModules.palette`): to add or remove
  a palette, edit `package.json`, regenerate the lockfile
  (`npm install --package-lock-only --ignore-scripts` in the Node-RED
  image), and open a PR. npm 11 skips unapproved install scripts, so a
  palette that needs a native build step needs extra handling.
- **Git commit and push:** Projects runs in workflow mode `manual`
  (`settings.js`), so Deploy only saves the files. Mode `auto` runs `git add`
  on `flows_cred.json` at every Deploy, and that file is gitignored to keep
  credentials off GitHub, so every Deploy failed. The per-user override in
  the editor (User Settings → Git config → Workflow) must stay on Manual: it
  lives in `/data/.config.users.json` and beats `settings.js`. The `git-push`
  native sidecar (`app/resources/git-push.sh`) runs every 10 minutes, commits
  `flows.json` (only that path, as "Update flow files") when it differs from
  HEAD, and pushes to the project's GitHub remote. It's fast-forward only: it
  never force-pushes or pulls, and refuses any commit that touches a
  credential file. It authenticates with a fine-grained PAT scoped to that
  one repo, from 1Password via the `node-red-git` ExternalSecret; the token
  is mounted only in the sidecar, never in the Node-RED container. If local
  history diverges from the remote, it logs an error and stops pushing until
  someone reconciles by hand (it keeps committing locally).

## Integrations

- **Home Assistant** — via the `node-red-contrib-home-assistant-websocket`
  palette, pinned in `app/resources/package.json`. Keep it compatible with
  the Node-RED companion integration in HA when merging its bumps.
- **MQTT** — the in-namespace EMQX broker.
- **External HTTP** — arbitrary HTTP-request nodes (egress allowed to
  ports 80/443); flow URLs live in the flow DB and change at user
  discretion.
