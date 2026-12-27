set quiet := true
set shell := ['bash', '-euo', 'pipefail', '-c']

# Laptop-side cluster lifecycle entry points. Thin wrappers over the init/
# scripts so operators get one discoverable surface (`just cluster …`)
# alongside `just bootstrap …` and `just k8s …`.
#
# Module recipes run with cwd = init/, but the scripts expect the repo root
# (they reference ./kubernetes/… and bootstrap/…), so each recipe cd's up.

[doc('End-to-end cluster bring-up from the laptop (kube-vip → kubeadm → join → bootstrap apps)')]
create:
    cd .. && ./init/create-cluster.sh

[doc('DESTRUCTIVE teardown — drains nodes, kubeadm reset, wipes Ceph/etcd (prompts to confirm)')]
destroy:
    cd .. && ./init/destroy-cluster.sh

[doc('Re-sync one node kubelet config (ConfigMap + git patches) and restart the kubelet')]
kubelet-resync node:
    cd .. && ./init/kubelet-resync.sh {{node}}

[doc('Copy init/patches/ to every control-plane node (static-pod requests). Restarts nothing: kubeadm applies them when it next renders a manifest')]
control-plane-patches-sync:
    cd .. && : "${SECRET_DOMAIN:?SECRET_DOMAIN must be set}" && source ./init/nodes.sh && for n in "$MASTER_INIT" "${JOIN_MASTERS[@]}"; do echo "== $n"; sync_kubelet_patches "$n"; done

[doc('Copy init/audit-policy.yaml to every control-plane node (the apiserver reads it at start; restart per node to apply)')]
audit-policy-sync:
    cd .. && : "${SECRET_DOMAIN:?SECRET_DOMAIN must be set}" && source ./init/nodes.sh && for n in "$MASTER_INIT" "${JOIN_MASTERS[@]}"; do echo "== $n"; sync_audit_policy "$n"; done

[doc('Approve pending kubelet CSRs that pass the approver rules (fallback when kubelet-csr-approver is down); --dry-run to preview')]
approve-csrs *args:
    cd .. && ./init/approve-csrs.sh {{args}}

[doc('Label the mediaops nodes (home-ops.io/mediaops=true) from init/nodes.sh (idempotent)')]
mediaops-labels:
    cd .. && : "${SECRET_DOMAIN:?SECRET_DOMAIN must be set}" && source ./init/nodes.sh && label_mediaops_nodes

[doc('Label every Ceph OSD node with its topology.rook.io/chassis from init/nodes.sh (idempotent; run before a new node gets an OSD)')]
ceph-chassis-labels:
    cd .. && : "${SECRET_DOMAIN:?SECRET_DOMAIN must be set}" && source ./init/nodes.sh && label_ceph_chassis
