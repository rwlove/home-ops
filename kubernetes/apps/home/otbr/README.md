# otbr

[OpenThread Border Router](https://github.com/openthread/ot-br-posix): routes
between the Thread mesh and the IoT VLAN, so Home Assistant and matter-server
can commission and control Matter-over-Thread devices.

## Radio

A Sonoff ZBDongle-E (EFR32MG21) reflashed with the OpenThread RCP firmware
(`zbdonglee_openthread_rcp_2.5.3.0`, 460800 baud, no flow control, from
darkxst/silabs-firmware-builder). It is a different chip, bridge and serial
from the zigbee2mqtt coordinator, so the two never collide:

| | zigbee2mqtt | otbr |
|---|---|---|
| USB vendor:product | `10c4:ea60` (CP2102N) | `1a86:55d4` (CH9102) |
| Host symlink (ansible udev rule) | `/dev/sonoff` | `/dev/thread` |
| Path inside the container | `/dev/ttyACM0` | `/dev/thread` |
| NFD label | `zigbee.feature.node.kubernetes.io/sonoff` | `thread.feature.node.kubernetes.io/rcp` |

The udev rules come from ansible (`roles/kubernetes/node/files/udev/`) and are
installed on every node, so the dongle keeps its name on whichever node it is
plugged into; NFD then steers the pod there.

Reflash or roll back with `universal-silabs-flasher` (Nabu Casa) from a
throwaway venv; the Gecko bootloader is not overwritten, so stock Zigbee
firmware can be restored the same way.

## Networking

- `net1` (multus macvlan, `otbr-iot-static`, IoT VLAN 20) is the Thread
  infrastructure link (`OT_INFRA_IF`). otbr-agent sends router advertisements
  there (on-link and OMR prefixes, the route to the Thread mesh) and
  publishes `_meshcop._udp` over mDNS. matter-server's `net1` already accepts
  those routes (`accept_ra_rt_info_max_plen` in its NAD).
- The pod forwards between `wpan0` and `net1`; an init container enables
  forwarding inside the pod's network namespace only.
- The REST API (`8081`) is unauthenticated and can read and replace the Thread
  dataset. It binds to the pod's cluster IP (never `net1`), and only Home
  Assistant may reach it (`otbr-allow` + `app/cnp-ingress-deny.yaml`). The web
  UI stays on loopback.

## Home Assistant

Add the **OpenThread Border Router** integration with URL
`http://otbr.home.svc.cluster.local:8081`, then make its network the preferred
Thread network (Settings → Thread). Phones get the Thread credentials from the
Companion app for commissioning.

## Data

`/data/thread` holds the Thread dataset (network key, PAN, channel) and
frame counters. It is on a Longhorn volume with the default backup group;
losing it means re-pairing every Thread device.

## Alerting

No otbr-specific rules. The stock alerts cover it at 15m:
`KubePodStuckPending` (dongle or `/dev/thread` missing, master2 down),
`KubePodCrashLooping` (otbr-agent exits) and `KubePodNotReady`. The readiness
probe runs `ot-ctl state` and is ready only as `leader`, `router` or `child`,
so a live but wedged agent goes not-ready after about 5 minutes and then trips
`KubePodNotReady`. It is readiness only and never restarts the pod. While not
ready, Home Assistant cannot reach the REST API.
