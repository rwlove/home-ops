#!/usr/bin/env python3
"""Reject PersistentVolumeClaims that bind a Longhorn StorageClass dynamically.

Longhorn in this repo is the *irreplaceable-data* tier, and the standing
convention (`.agents/instructions/storage-class.instructions.md`) is that a
Longhorn volume is ALWAYS statically provisioned: a readable-named Longhorn
`Volume` CR under `longhorn/volumes/`, a static PV pinning it via
`csi.volumeHandle`, and a PVC that binds it with an explicit `volumeName`.
Dynamic Longhorn provisioning (a PVC on a Longhorn-provisioner StorageClass
with no `volumeName`) produces an opaque `pvc-<uuid>` volume that is neither
greppable nor restorable by name — the exact anti-pattern homebox + grocy hit
(#15538), which then needed a full rename-via-copy migration (#16045) to undo.

ceph-block (rook-ceph) is the dynamic *durable-in-cluster* default and is NOT
affected by this lint — only Longhorn-provisioner StorageClasses are.

This lint catches the regression at PR time by scanning every PVC in the repo
and failing on any that bind a Longhorn StorageClass without a `volumeName`.
Any such change must instead be authored as a static volume — route it to the
storage-operator.

It also requires every Longhorn `Volume` CR to carry a *functional* recurring-
backup group label (`recurring-job-group.longhorn.io/{default,weekly-backup,
monthly-backup}: enabled`). A Volume CR with only non-backup labels (e.g. just
`weekly-filesystem-trim`, or named labels copied over from a PV) silently drops
out of auto-`default` and is never backed up.

Finally it requires the three sizes of one static volume to agree: the PVC
`spec.resources.requests.storage`, the PV `spec.capacity.storage` and the
Longhorn `Volume` CR `spec.size` (bytes as a string, or a quantity). Growing a
volume means moving all three together; if the GitOps Volume CR is left behind,
the longhorn-volumes Kustomization fails (the webhook refuses the implied
shrink) and blocks everything behind it (romm, #17680, stopped the 2026-12-27
k8s upgrade at a Flux gate). The Volume CR is optional here: a PV with no
Volume CR in the repo still has its PVC and PV compared. Longhorn never
shrinks, so the fix is always to grow the smaller side.

Usage:
    tools/lint-longhorn-static.py [PATH ...]

If no PATHs are given, scans `kubernetes/`. Supports multi-document YAML
files. Exits 0 if all Longhorn PVCs are static, 1 if any bind dynamically.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    print(
        "ERROR: PyYAML is required. Install with: pip install pyyaml",
        file=sys.stderr,
    )
    sys.exit(2)

LONGHORN_PROVISIONER = "driver.longhorn.io"
# Chart-provided Longhorn StorageClasses that are not defined as YAML manifests
# in this repo (they ship with the Longhorn HelmRelease), so they can't be
# discovered by scanning. A PVC referencing one of these still must be static.
BUILTIN_LONGHORN_SCS = {"longhorn", "longhorn-static"}


def _iter_yaml_docs(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return [("__read_error__", str(e))]
    try:
        return list(yaml.safe_load_all(text))
    except yaml.YAMLError as e:
        return [("__parse_error__", str(e))]


def _is_doc(doc: object, kind: str) -> bool:
    return isinstance(doc, dict) and doc.get("kind") == kind


def collect_longhorn_scs(files: list[Path]) -> set[str]:
    """Names of all StorageClasses in the repo whose provisioner is Longhorn,
    plus the chart-provided builtins."""
    names: set[str] = set(BUILTIN_LONGHORN_SCS)
    for path in files:
        for doc in _iter_yaml_docs(path):
            if not _is_doc(doc, "StorageClass"):
                continue
            if doc.get("provisioner") != LONGHORN_PROVISIONER:
                continue
            meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
            name = meta.get("name")
            if isinstance(name, str) and name:
                names.add(name)
    return names


BACKUP_GROUP_PREFIX = "recurring-job-group.longhorn.io/"
BACKUP_GROUPS = {"default", "weekly-backup", "monthly-backup"}


def _lint_volume(path: Path, doc: dict) -> list[str]:
    api = str(doc.get("apiVersion", ""))
    if not api.startswith("longhorn.io/"):
        return []
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    labels = meta.get("labels") if isinstance(meta.get("labels"), dict) else {}
    for group in BACKUP_GROUPS:
        if str(labels.get(BACKUP_GROUP_PREFIX + group, "")).lower() == "enabled":
            return []
    return [
        f"{path}: Longhorn Volume {meta.get('name', '<unnamed>')} has no "
        f"functional backup group label (one of "
        f"{', '.join(BACKUP_GROUP_PREFIX + g for g in sorted(BACKUP_GROUPS))}"
        f": enabled) — it would never be backed up. Add "
        f"{BACKUP_GROUP_PREFIX}default: enabled. See "
        f".agents/instructions/storage-class.instructions.md."
    ]


_UNITS = {
    "": 1,
    "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "E": 10**18,
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60,
}
_QTY = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)\s*$")


def parse_quantity(value: object) -> int | None:
    """Normalize a k8s quantity (int, "32212254720", "30Gi", "30G", "512Mi")
    to bytes. Returns None when it is not a quantity we understand."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    m = _QTY.match(value)
    if not m or m.group(2) not in _UNITS:
        return None
    return int(float(m.group(1)) * _UNITS[m.group(2)])


def _meta(doc: dict) -> dict:
    return doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}


def _get(doc: dict, *keys: str) -> object:
    cur: object = doc
    for k in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def collect_sizes(files: list[Path]):
    """Gather Longhorn Volume CR sizes, Longhorn-CSI PVs and PVCs that pin a
    volumeName, across `files`.

    Returns (volumes, pvs, pvcs):
      volumes: {volume name: (path, bytes)}
      pvs:     {pv name: (path, bytes, csi volumeHandle)}
      pvcs:    {volumeName: [(path, "ns/name", bytes)]}
    """
    volumes: dict[str, tuple[Path, int]] = {}
    pvs: dict[str, tuple[Path, int, str]] = {}
    pvcs: dict[str, list[tuple[Path, str, int]]] = {}
    # The same file can arrive as a relative and an absolute path (the repo
    # scan unioned with explicit PATHs); read each once.
    unique = {p.resolve(): p for p in files}
    for path in unique.values():
        for doc in _iter_yaml_docs(path):
            if not isinstance(doc, dict):
                continue
            name = _meta(doc).get("name")
            if not isinstance(name, str):
                continue
            kind = doc.get("kind")
            if kind == "Volume" and str(doc.get("apiVersion", "")).startswith("longhorn.io/"):
                size = parse_quantity(_get(doc, "spec", "size"))
                if size is not None:
                    volumes[name] = (path, size)
            elif kind == "PersistentVolume":
                if _get(doc, "spec", "csi", "driver") != LONGHORN_PROVISIONER:
                    continue
                size = parse_quantity(_get(doc, "spec", "capacity", "storage"))
                handle = _get(doc, "spec", "csi", "volumeHandle")
                if size is not None and isinstance(handle, str):
                    pvs[name] = (path, size, handle)
            elif kind == "PersistentVolumeClaim":
                vn = _get(doc, "spec", "volumeName")
                size = parse_quantity(_get(doc, "spec", "resources", "requests", "storage"))
                if isinstance(vn, str) and size is not None:
                    ns = _meta(doc).get("namespace", "<no-ns>")
                    pvcs.setdefault(vn, []).append((path, f"{ns}/{name}", size))
    return volumes, pvs, pvcs


def _fmt(size: int) -> str:
    gi = size / 2**30
    return f"{size} ({gi:g}Gi)" if size % 2**20 == 0 else str(size)


def lint_sizes(volumes, pvs, pvcs) -> list[str]:
    """PVC request, PV capacity and Volume CR size of one static volume must
    agree. Only Longhorn-CSI PVs are checked; the Volume CR is optional."""
    errors: list[str] = []
    for pv_name, (pv_path, pv_size, handle) in sorted(pvs.items()):
        sizes = [(f"PV {pv_name} capacity", pv_size, pv_path)]
        if handle in volumes:
            v_path, v_size = volumes[handle]
            sizes.append((f"Volume CR {handle} spec.size", v_size, v_path))
        for c_path, c_name, c_size in pvcs.get(pv_name, []):
            sizes.append((f"PVC {c_name} request", c_size, c_path))
        if len({s for _, s, _ in sizes}) <= 1:
            continue
        top = max(s for _, s, _ in sizes)
        detail = "; ".join(f"{label} = {_fmt(s)} [{p}]" for label, s, p in sizes)
        behind = [label for label, s, _ in sizes if s < top]
        errors.append(
            f"Longhorn volume {handle}: sizes disagree: {detail}. Grow "
            f"{', '.join(behind)} to {_fmt(top)} so all three move together "
            f"(Longhorn refuses a shrink, and a Volume CR left behind fails "
            f"the longhorn-volumes Kustomization). See "
            f".agents/instructions/storage-class.instructions.md."
        )
    return errors


def lint_file(path: Path, longhorn_scs: set[str]) -> list[str]:
    """Return a list of error messages for this file (empty if clean)."""
    errors: list[str] = []
    docs = _iter_yaml_docs(path)
    for idx, doc in enumerate(docs):
        if isinstance(doc, tuple) and doc[0] in ("__read_error__", "__parse_error__"):
            # yamllint owns read/parse errors; skip silently here.
            return []
        if _is_doc(doc, "Volume"):
            errors.extend(_lint_volume(path, doc))
            continue
        if not _is_doc(doc, "PersistentVolumeClaim"):
            continue
        spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else None
        if not isinstance(spec, dict):
            continue
        sc = spec.get("storageClassName")
        if not isinstance(sc, str) or sc not in longhorn_scs:
            continue
        # A Longhorn-backed PVC MUST pin a volume by name (static).
        if spec.get("volumeName"):
            continue
        meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        name = meta.get("name", "<unnamed>")
        ns = meta.get("namespace", "<no-ns>")
        doc_loc = f" (doc {idx})" if len(docs) > 1 else ""
        errors.append(
            f"{path}{doc_loc}: PVC {ns}/{name} binds Longhorn StorageClass "
            f"'{sc}' with no volumeName — this is DYNAMIC Longhorn provisioning "
            f"(opaque pvc-<uuid> volume), which is prohibited. Longhorn is "
            f"static-named only: add a readable-named Volume CR under "
            f"longhorn/volumes/, a static PV with csi.volumeHandle, and set "
            f"volumeName on this PVC. Route the change to the storage-operator. "
            f"(If the data is regenerable/in-cluster-durable, use ceph-block "
            f"instead.) See .agents/instructions/storage-class.instructions.md."
        )
    return errors


def find_yaml_files(roots: list[Path]) -> list[Path]:
    found: list[Path] = []
    for root in roots:
        if root.is_file():
            if root.suffix in (".yaml", ".yml"):
                found.append(root)
            continue
        if not root.is_dir():
            continue
        for ext in ("*.yaml", "*.yml"):
            found.extend(root.rglob(ext))
    return sorted(set(found))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Files or directories to scan (default: kubernetes/)",
    )
    args = parser.parse_args(argv)

    roots = args.paths or [Path("kubernetes")]
    files = find_yaml_files(roots)

    # StorageClasses are repo-global, so discover them across the whole repo
    # (not just the staged subset) to avoid false negatives when only a PVC
    # file is in scope — UNION the scanned paths so a self-contained new app
    # (its new Longhorn SC + dynamic PVC in the same changeset) is caught even
    # when the files live outside kubernetes/ or are passed explicitly.
    sc_scan_roots = sorted(set(find_yaml_files([Path("kubernetes")])) | set(files))
    longhorn_scs = collect_longhorn_scs(sc_scan_roots)

    all_errors: list[str] = []
    for f in files:
        all_errors.extend(lint_file(f, longhorn_scs))
    # Sizes are cross-file (PVC, PV and Volume CR live in different dirs), so
    # collect them repo-wide like the StorageClasses, plus any explicit paths.
    all_errors.extend(lint_sizes(*collect_sizes(sc_scan_roots)))

    if all_errors:
        print(
            "ERROR: Longhorn storage lint failed (dynamic PVC, Volume CR without "
            "a backup group, or PVC/PV/Volume CR size mismatch) — route storage config to the storage-operator:",
            file=sys.stderr,
        )
        for msg in all_errors:
            print(f"  {msg}", file=sys.stderr)
        print(
            f"\n{len(all_errors)} Longhorn lint error(s) found.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
