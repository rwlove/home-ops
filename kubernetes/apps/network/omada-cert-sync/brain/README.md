# omada-cert-sync (brain-side)

Pulls the cluster's Let's Encrypt wildcard cert (`*.thesteamedcrab.com`,
secret `thesteamedcrab-com-tls` in the `network` namespace) onto brain's
Omada controller and restarts Omada **only when the cert changed**. The
controller then serves a publicly-trusted cert on:

- the admin UI, `https://omada.thesteamedcrab.com:8043` (internal-only A
  record → 192.168.1.1, from `../app/dnsendpoint.yaml`), and
- the HTTPS captive portal, `guest-portal.thesteamedcrab.com:8843`
  (→ 10.10.30.1). Modern iOS/Android captive clients render a blank page
  on a self-signed cert, so an HTTPS portal needs this.

No public DNS record and no extra Cloudflare token: cert-manager already
holds the only token and renews the wildcard; brain just copies the result.

These files are **not Flux-managed**. They live on brain, a piece of core
network infrastructure (HOMELAB-SPEC Layer 2 #9 — human-installed, not
agent-touched). They are checked in for review and history only.

## How it works

The controller is the `mbentley/omada-controller` Podman quadlet
(`omada.service`, see lovenet-network-configuration `containers/`). Its
entrypoint rebuilds `eap.keystore` from `/cert/tls.{crt,key}` on every
container start. The quadlet drop-in
`/etc/containers/systemd/omada.container.d/10-cert.conf` bind-mounts
`/opt/omada/cert` at `/cert` read-only.

`cert-manager` renews the wildcard at 2/3 of its lifetime (~30 days before
a 90-day expiry; 21 and 15 days as Let's Encrypt shortens to 64 and 45 days)
and rewrites the Secret. The daily timer fetches it, validates it (cert/key
match, covers both hostnames, > 7 days left), and compares fingerprints.
On the renewal day it installs the new pair into `/opt/omada/cert`,
restarts `omada.service`, and waits until both `127.0.0.1:8043` and
`10.10.30.1:8843` serve the new cert. Every other day it is a no-op.
**No human action on rotation.**

Restart impact: the controller UI/API is gone for ~1-3 min. Switches and
APs keep forwarding; the WAN is unaffected.

## One-time install (run on brain as root)

The cluster side (ServiceAccount `omada-cert-reader`, its Role, and the
long-lived token Secret `omada-cert-reader-token`) is applied by Flux from
`../app`.

1. Token + CA (skip if `/etc/omada-cert-sync/{token,ca.crt}` already exist
   and the token still works — they survived the 2026-06 Podman migration).
   From a machine with cluster kubectl:

   ```bash
   kubectl -n network get secret omada-cert-reader-token \
     -o jsonpath='{.data.token}' | base64 -d > token
   kubectl -n network get secret omada-cert-reader-token \
     -o jsonpath='{.data.ca\.crt}' | base64 -d > ca.crt
   ```

   then on brain:

   ```bash
   install -d -m 700 /etc/omada-cert-sync
   install -m 600 token  /etc/omada-cert-sync/token
   install -m 644 ca.crt /etc/omada-cert-sync/ca.crt
   ```

   Check without printing anything secret (expect `200`):

   ```bash
   # header via process substitution: the token never lands on curl's argv
   curl -s -o /dev/null -w '%{http_code}\n' --cacert /etc/omada-cert-sync/ca.crt \
     -H @<(printf 'Authorization: Bearer %s\n' "$(cat /etc/omada-cert-sync/token)") \
     https://192.168.6.1:6443/api/v1/namespaces/network/secrets/thesteamedcrab-com-tls
   ```

2. Cert dir + quadlet drop-in (the drop-in is in lovenet-network-configuration
   `containers/systemd/omada.container.d/10-cert.conf`). Create the dir
   first: a missing bind source stops the container from starting.

   ```bash
   install -d -m 0700 /opt/omada/cert
   install -d -m 0755 /etc/containers/systemd/omada.container.d
   install -m 0644 10-cert.conf /etc/containers/systemd/omada.container.d/
   ```

3. Script + units:

   ```bash
   install -m 755 omada-cert-sync.sh /usr/local/bin/omada-cert-sync.sh
   install -m 644 omada-cert-sync.service /etc/systemd/system/
   install -m 644 omada-cert-sync.timer   /etc/systemd/system/
   systemctl daemon-reload
   systemctl cat omada.service | grep -- '/opt/omada/cert:/cert'   # mount is in the generated unit
   ```

4. First run, through the unit so it runs under the same sandbox as the
   timer. This restarts Omada once (the mount is picked up on that restart):

   ```bash
   systemctl start omada-cert-sync.service
   journalctl -t omada-cert-sync -n 20
   ```

5. Verify both listeners serve the LE cert:

   ```bash
   for t in 127.0.0.1:8043 10.10.30.1:8843; do
     echo | openssl s_client -connect $t -servername omada.thesteamedcrab.com 2>/dev/null \
       | openssl x509 -noout -issuer -subject -enddate
   done
   # issuer Let's Encrypt; subject CN thesteamedcrab.com (SAN *.thesteamedcrab.com)
   ```

6. Enable the timer:

   ```bash
   systemctl enable --now omada-cert-sync.timer
   systemctl list-timers omada-cert-sync.timer
   ```

## Safety properties

Exit codes: **0** ok or no-op, **1** needs attention (the unit shows failed),
**2** the controller may be down.

- **Never restarts Omada without a valid new cert.** Any failure — cluster
  unreachable, token expired, malformed or mismatched cert/key, a cert that
  doesn't cover both hostnames or has < 7 days left, the `/cert` mount
  missing from the unit — logs and leaves the current cert in place. That's
  exit 0, **unless the installed cert is within 14 days of expiry**: then
  doing nothing is the failure, and the unit exits 1.
- **Automatic, verified rollback.** If the restarted controller doesn't serve
  the new cert on both targets within 300 s (wall clock), the previous pair is
  put back, Omada is restarted, and the script waits for the previous cert to
  be served again (exit 1). If that also fails it logs `CRITICAL` and exits 2.
  On the very first install there is no previous pair, so the pre-change
  `eap.keystore` is restored instead and `/opt/omada/cert` emptied (the image
  only touches the keystore when `/cert` holds a pair). A non-zero
  `systemctl restart` still goes through verify and rollback, and
  `reset-failed` runs first, so a start-limit hit can't strand it.
- **No retry loop.** A failed install writes
  `/var/lib/omada-cert-sync/failed.<fingerprint>`. Later runs for the same
  cert exit 1 without restarting Omada, until you fix the cause and remove the
  marker. A newer cert from cert-manager isn't blocked.
- **Guest portal check (narrow).** After a successful restart the script
  also checks, for up to ~30 s, that the HTTP portal `10.10.30.1:8089`
  accepts TCP connections (past restarts have reset Access Config), and
  exits 1 with a warning if not. It runs only on restart runs, so the next
  night's no-op clears the failed unit state. It also can't see a Portal URL
  that flipped to Auto Refresh, because the port still answers. After a
  renewal, a real-phone portal test is still the only proof.
- **No first install onto a sick controller.** If nothing is installed yet and
  `:8043` isn't serving, the run defers (exit 0) rather than install with no
  baseline to roll back to.
- **Missing `/opt/omada/cert` is an error** (exit 1): with the drop-in
  installed, omada won't start without it.
- **One run at a time** (`flock` on `/run/omada-cert-sync.lock`).
- **Token never on a command line** (curl reads the header from a 0600 file).
- **Snapshots.** The previous state is kept in
  `/var/lib/omada-cert-sync/omada-cert-prev.*` (0700; the newest 3 are kept,
  older ones are deleted because they hold private keys).
- **Least privilege.** The SA token can `get` exactly one Secret
  (`thesteamedcrab-com-tls`) in `network` — nothing else.
- **Trade-off, accepted 2026-05:** the wildcard's private key sits on brain.

## Monitoring

Brain's node-exporter doesn't export systemd unit state, so a failed unit
shows up only in `systemctl --failed` and the journal. The cluster-side
backstop is a blackbox probe plus `OmadaCertSyncStale` (served cert older
than the wildcard cert-manager held 3 days ago), `OmadaCertExpiringSoon`
(under 7 days, critical) and `OmadaCertProbeFailing` alerts. They are **pending #17625**: until that
merges, the journal is the only signal.

## Manual rollback

```bash
systemctl disable --now omada-cert-sync.timer
ls -td /var/lib/omada-cert-sync/omada-cert-prev.* | head -1   # newest snapshot
ls /var/lib/omada-cert-sync/failed.* 2>/dev/null              # failure markers (rm after fixing)
# either restore its tls.crt/tls.key into /opt/omada/cert, or go back to the
# TP-Link self-signed cert: empty /opt/omada/cert and restore its eap.keystore
# (from the first-install snapshot) to /opt/omada/data/keystore/, then:
systemctl restart omada
```

## Don't upload a cert through the Omada UI

Leave the controller's built-in **HTTPS Certificate** import (Settings →
Controller) disabled. A UI-uploaded cert is stored in MongoDB and the
`/cert` path stops working. The two mechanisms are mutually exclusive.

## Never run `tpeap` on brain

The pre-2026-06-24 native install is still on disk (`/usr/bin/tpeap`,
`/opt/tplink/EAPController/`). The pre-Podman version of this script drove
it with `tpeap stop/start`; running that now would start a second controller
alongside the container and fight it for the ports. This script only uses
`systemctl restart omada`.

## Token note

The SA token is long-lived (a `kubernetes.io/service-account-token`
Secret), because brain is off-cluster and cannot use a rotated projected
token without renewal tooling — which would defeat "nothing manual." If
the token is ever revoked, re-run step 1.

## Logs

```bash
journalctl -t omada-cert-sync --since "7 days ago"
```
