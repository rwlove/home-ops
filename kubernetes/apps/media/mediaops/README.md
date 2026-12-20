# mediaops

Consolidated media operations: one service, one schema, one UI for the
media shares. The image lives in the `containers` repo under `mediaops/`.

Operations (first deploy, stage ceilings, network policy, alerts,
rollback): [docs/src/mediaops.md](../../../../docs/src/mediaops.md).

| Path | What |
|---|---|
| `ks.yaml` | `mediaops-secrets` (waits on the ExternalSecrets) and `mediaops` |
| `secrets/` | `mediaops-vars` (PV hosts and exports) and `mediaops-main` (credentials, roots, rules) |
| `app/helmrelease.yaml` | the `main` StatefulSet, Service, ServiceMonitor, route |
| `app/nfs-pvc.yaml` | static NFS PV/PVC per root |
| `app/nfs-selftest-jobs.yaml`, `app/nfs-selftest-pvc.yaml` | suspended NFS self-test Jobs and their read-write scratch PV/PVCs |
| `app/cnp-allow.yaml`, `app/cnp-deny.yaml` | network policy |
| `app/prometheusrule.yaml` | alerts (tests in `prometheusrule.test.yaml`) |
| `app/resources/mediaops-config/` | `ceilings.yaml`, `tunables.yaml` |
