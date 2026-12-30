#!/bin/bash
# Canonical node inventory for the init/ bootstrap + teardown scripts.
# Source this (don't execute it). Short hostnames only; callers append
# ".${SECRET_DOMAIN}". Keeping the lists here means adding or removing a
# node is a one-file edit instead of hunting through create/destroy.

# The node kubeadm init runs on (control-plane bootstrap host).
MASTER_INIT="master1"

# Additional control-plane nodes joined after init.
JOIN_MASTERS=(master2 master3)

# Nodes that get the kubelet patches in init/patches/small-control-plane/: the
# ~10Gi VM master (master3), where the cluster-wide memory reservations leave
# too little headroom above the eviction threshold (see
# docs/src/kubelet_tuning.md). master2 is bare metal (MS-01) and keeps the
# cluster-wide values.
SMALL_CONTROL_PLANE=(master3)

# Nodes that get the MemoryQoS pilot kubelet patch in
# init/patches/memoryqos-pilot/ (memory.high throttling plus memory.min/low
# reservations; see docs/src/kubelet_tuning.md). Pilot started 2026-12-30.
MEMORYQOS_PILOT=(worker7)

# Make a node's /etc/kubernetes/patches match git: the control-plane patches
# (static-pod resource requests, init/patches/control-plane/) on every
# control-plane node, plus the small-control-plane kubelet patches on
# SMALL_CONTROL_PLANE nodes, the MemoryQoS pilot patch on MEMORYQOS_PILOT
# nodes, empty on other workers. kubeadm reads this directory on
# init (clusterconfiguration.yaml), join (joinconfiguration-control-plane.yaml)
# and on every upgrade or re-sync (upgradeconfiguration.yaml). Copying files
# changes nothing running: a static pod picks its patch up only when kubeadm
# next renders its manifest (docs/src/control_plane_flags.md). Needs
# SECRET_DOMAIN.
sync_kubelet_patches() {
    local host="root@${1}.${SECRET_DOMAIN}"
    ssh "$host" "mkdir -p /etc/kubernetes/patches && find /etc/kubernetes/patches -maxdepth 1 -name '*.yaml' -delete"
    if [[ " ${MASTER_INIT} ${JOIN_MASTERS[*]} " == *" ${1} "* ]]; then
        scp -q ./init/patches/control-plane/*.yaml "${host}:/etc/kubernetes/patches/"
    fi
    if [[ " ${SMALL_CONTROL_PLANE[*]} " == *" ${1} "* ]]; then
        scp -q ./init/patches/small-control-plane/*.yaml "${host}:/etc/kubernetes/patches/"
    fi
    if [[ " ${MEMORYQOS_PILOT[*]} " == *" ${1} "* ]]; then
        scp -q ./init/patches/memoryqos-pilot/*.yaml "${host}:/etc/kubernetes/patches/"
    fi
}

# Install init/audit-policy.yaml as the node's kube-apiserver audit policy.
# Run on every control-plane node before kubeadm renders its apiserver
# manifest (init, join, upgrade): the manifest mounts the file as a hostPath of
# type File, so without it the apiserver never starts. The apiserver reads the
# policy only at start, so a changed policy needs a per-node apiserver restart
# (docs/src/apiserver_audit_logging.md). Needs SECRET_DOMAIN.
sync_audit_policy() {
    local host="root@${1}.${SECRET_DOMAIN}"
    scp -q ./init/audit-policy.yaml "${host}:/etc/kubernetes/audit-policy.yaml.new"
    ssh "$host" "chmod 600 /etc/kubernetes/audit-policy.yaml.new && mv -f /etc/kubernetes/audit-policy.yaml.new /etc/kubernetes/audit-policy.yaml"
}

# Worker nodes joined to the cluster.
WORKERS=(worker1 worker2 worker3 worker4 worker5 worker6 worker7)

# Nodes labelled for a default Longhorn disk (create-default-disk=true on
# /var/lib/longhorn). worker7, the P40 VM (worker8 until 2026-12), is
# excluded: its Longhorn disk is a dedicated passthrough NVMe at
# /var/lib/longhorn-nvme, configured by rwlove/ansible
# (worker-longhorn-nvme.yaml, create-default-disk=config).
LONGHORN_NODES=(master1 worker1 worker2 worker3 worker4 worker5 worker6)

# Ceph CRUSH chassis per OSD node: the physical machine it runs on. worker4-7
# are KVM guests on beast (2026-12 renames: worker7 -> worker4, then the
# P40 VM worker8 -> worker7), so they share one chassis; with the pools'
# failureDomain set to chassis, no PG keeps more than one replica on beast
# and taking beast offline leaves every PG active. Rook reads
# topology.rook.io/chassis only when it first creates a node's OSDs, so a
# new OSD node (master2, the MS-01; chassis ms01) must be labelled before it joins the CephCluster
# storage list. Chassis names must not collide with CRUSH host bucket names
# (<host>-<domain-with-dashes>), so the short machine name is safe.
declare -A CEPH_CHASSIS=(
    [master1]=master1
    [master2]=ms01
    [worker1]=worker1
    [worker2]=worker2
    [worker3]=worker3
    [worker4]=beast
    [worker5]=beast
    [worker6]=beast
    [worker7]=beast
)

# Label every OSD node with its chassis (idempotent). Needs SECRET_DOMAIN.
label_ceph_chassis() {
    local host
    for host in "${!CEPH_CHASSIS[@]}"; do
        kubectl label node "${host}.${SECRET_DOMAIN}" \
            "topology.rook.io/chassis=${CEPH_CHASSIS[$host]}" --overwrite
    done
}

# Nodes that run mediaops' main controller (home-ops.io/mediaops=true): the
# two zone-beast workers that will be on the media shares' read-write client
# list (mediaops design Q33). The HelmRelease requires the label, so without
# it mediaops stays Pending.
MEDIAOPS_NODES=(worker4 worker5)

# Label the mediaops nodes (idempotent). Needs SECRET_DOMAIN.
label_mediaops_nodes() {
    local host
    for host in "${MEDIAOPS_NODES[@]}"; do
        kubectl label node "${host}.${SECRET_DOMAIN}" home-ops.io/mediaops=true --overwrite
    done
}

# Teardown drain/delete order: workers first, then masters in reverse so
# master1 (init node, etcd leader, VIP holder) goes last.
DRAIN_ORDER=("${WORKERS[@]}" master3 master2 master1)

# Nodes that get the Ceph device cleanup during teardown.
CEPH_CLEANUP_NODES=(master1 "${WORKERS[@]}")
