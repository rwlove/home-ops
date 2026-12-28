set quiet := true
set shell := ['bash', '-euo', 'pipefail', '-c']

[private]
default:
    just -l k8s

[doc('Browse a PVC interactively')]
browse-pvc namespace claim:
    kubectl browse-pvc -n {{ namespace }} -i mirror.gcr.io/alpine:latest {{ claim }}

[doc('Open a shell on a node')]
node-shell node:
    kubectl debug node/{{ node }} -n kube-system -it --image='mirror.gcr.io/alpine:latest' --profile sysadmin
    kubectl delete pod -n kube-system -l app.kubernetes.io/managed-by=kubectl-debug

[doc('Power on a switched-off node with Wake-on-LAN, sent from a peer node; [--dry-run|--force] <node>')]
wake-node *args:
    cd "{{ justfile_directory() }}" && tools/wake-node.sh {{ args }}

[doc('Drop a netshoot pod for ad-hoc network debugging')]
netshoot:
    kubectl run -it --rm netshoot --image=ghcr.io/nicolaka/netshoot --restart=Never -- /bin/bash

[doc('Prune pods in Failed or Succeeded state')]
prune-pods:
    for phase in Failed Succeeded; do \
      kubectl delete pods -A --field-selector status.phase="$phase" --ignore-not-found=true; \
    done

[doc('Force-reconcile a single Flux HelmRelease')]
sync-hr ns name:
    kubectl -n "{{ ns }}" annotate --field-manager flux-client-side-apply --overwrite hr "{{ name }}" \
      reconcile.fluxcd.io/requestedAt="$(date +%s)" \
      reconcile.fluxcd.io/forceAt="$(date +%s)"

[doc('Force-reconcile a single Flux Kustomization')]
sync-ks ns name:
    kubectl -n "{{ ns }}" annotate --field-manager flux-client-side-apply --overwrite ks "{{ name }}" \
      reconcile.fluxcd.io/requestedAt="$(date +%s)"

[doc('Force-resync a single ExternalSecret')]
sync-es ns name:
    kubectl -n "{{ ns }}" annotate --field-manager flux-client-side-apply --overwrite es "{{ name }}" \
      force-sync="$(date +%s)"

[doc('Reconcile every HelmRelease (requestedAt only — no forced reinstall)')]
sync-all-hr:
    kubectl get hr --no-headers -A | while read -r ns name _; do \
      echo "reconcile hr $ns/$name"; \
      kubectl -n "$ns" annotate --field-manager flux-client-side-apply --overwrite hr "$name" \
        reconcile.fluxcd.io/requestedAt="$(date +%s)"; \
    done

[doc('Force-reconcile every Kustomization in the cluster')]
sync-all-ks:
    kubectl get ks --no-headers -A | while read -r ns name _; do \
      just k8s sync-ks "$ns" "$name"; \
    done

[doc('Force-resync every ExternalSecret in the cluster')]
sync-all-es:
    kubectl get es --no-headers -A | while read -r ns name _; do \
      just k8s sync-es "$ns" "$name"; \
    done

[doc('Tail recent cluster events sorted by time')]
events ns="":
    if [[ -n "{{ ns }}" ]]; then \
      kubectl get events -n "{{ ns }}" --sort-by=.lastTimestamp; \
    else \
      kubectl get events -A --sort-by=.lastTimestamp; \
    fi

[doc('Print CNPG cluster status across the databases namespace')]
pg-status:
    kubectl get cluster.postgresql.cnpg.io -n databases \
      -o custom-columns=NAME:.metadata.name,INSTANCES:.spec.instances,READY:.status.readyInstances,STATUS:.status.phase

[doc('Print the Ceph dashboard admin password')]
ceph-password:
    kubectl -n rook-ceph get secret rook-ceph-dashboard-password -o jsonpath="{.data.password}" | base64 -d && echo

[doc('Trigger an on-demand backup for one CNPG cluster')]
pg-backup-now app:
    printf '%s\n' \
      'apiVersion: postgresql.cnpg.io/v1' \
      'kind: Backup' \
      'metadata:' \
      '  generateName: postgres-{{ app }}-manual-' \
      'spec:' \
      '  cluster:' \
      '    name: postgres-{{ app }}' \
      '  method: plugin' \
      '  target: primary' \
      '  pluginConfiguration:' \
      '    name: barman-cloud.cloudnative-pg.io' \
      | kubectl -n databases create -f -

[doc('Pin the Voice PE satellites in Music Assistant Sendspin discovery (#14839); [--dry-run] [host...]')]
ma-sendspin-discovery *args:
    cd "{{ justfile_directory() }}" && tools/ma-sendspin-discovery.sh {{ args }}

[doc('Ensure the Grafana gpu-public share exists (token from 1Password); rerun after a Grafana DB restore; [--dry-run]')]
grafana-public-dashboard *args:
    cd "{{ justfile_directory() }}" && tools/grafana-public-dashboard.sh {{ args }}

[doc('Push the restricted-name list from 1Password to the CI secret, count var and local file; [--check|--dry-run]')]
dataclass-sync *args:
    cd "{{ justfile_directory() }}" && tools/dataclass-sync.sh {{ args }}

[doc('Fail on MCP gateway backends that keep sessions and are not allowlisted')]
mcp-stateless-sweep:
    cd "{{ justfile_directory() }}" && tools/mcp-stateless-sweep.sh

[doc('Tier-move window gates (docs/src/gitops_layout.md); run with no mode for usage')]
tier-gate *args:
    cd "{{ justfile_directory() }}" && tools/tier-move-gates.sh {{ args }}
