#!/usr/bin/env python3
"""Reject database CRs that do not run at the databases-cluster-critical priority.

Database pods must outrank the apps that depend on them. With no globalDefault
PriorityClass, a CNPG Cluster or Dragonfly CR that omits `priorityClassName`
runs its pods at priority 0. Any higher-priority app on a tight node can then
preempt them: on 2026-11-29 a review found Home Assistant's own Postgres
replica sitting at 0 on the node where frigate (home-cluster-critical) was
evicting lower-priority pods to fit.

This lint scans every CNPG `Cluster` (apiVersion postgresql.cnpg.io/*) and
every `Dragonfly` CR and fails on any whose `spec.priorityClassName` is not
`databases-cluster-critical`. New clusters scaffolded with the add-cnpg-cluster
skill already set it.

Usage:
    tools/lint-db-priority.py [PATH ...]

If no PATHs are given, scans `kubernetes/`. Supports multi-document YAML
files. Exits 0 if every database CR sets the class, 1 otherwise.
"""
from __future__ import annotations

import argparse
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

PRIORITY_CLASS = "databases-cluster-critical"


def _iter_yaml_docs(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return [("__read_error__", str(e))]
    try:
        return list(yaml.safe_load_all(text))
    except yaml.YAMLError as e:
        return [("__parse_error__", str(e))]


def _is_database_cr(doc: object) -> bool:
    if not isinstance(doc, dict):
        return False
    kind = doc.get("kind")
    api = doc.get("apiVersion")
    if not isinstance(api, str):
        return False
    if kind == "Cluster" and api.startswith("postgresql.cnpg.io/"):
        return True
    return kind == "Dragonfly" and api.startswith("dragonflydb.io/")


def lint_file(path: Path) -> list[str]:
    """Return a list of error messages for this file (empty if clean)."""
    errors: list[str] = []
    docs = _iter_yaml_docs(path)
    for idx, doc in enumerate(docs):
        if isinstance(doc, tuple) and doc[0] in ("__read_error__", "__parse_error__"):
            # yamllint owns read/parse errors; skip silently here.
            return []
        if not _is_database_cr(doc):
            continue
        spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else {}
        pc = spec.get("priorityClassName")
        if pc == PRIORITY_CLASS:
            continue
        meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        name = meta.get("name", "<unnamed>")
        doc_loc = f" (doc {idx})" if len(docs) > 1 else ""
        found = f"'{pc}'" if pc else "unset (priority 0)"
        errors.append(
            f"{path}{doc_loc}: {doc['kind']} {name} has priorityClassName "
            f"{found}; set spec.priorityClassName: {PRIORITY_CLASS} so its "
            f"pods outrank the apps that depend on them."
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

    files = find_yaml_files(args.paths or [Path("kubernetes")])

    all_errors: list[str] = []
    for f in files:
        all_errors.extend(lint_file(f))

    if all_errors:
        print(
            f"ERROR: database CR(s) not on the {PRIORITY_CLASS} PriorityClass "
            "(route database config to the storage-operator):",
            file=sys.stderr,
        )
        for msg in all_errors:
            print(f"  {msg}", file=sys.stderr)
        print(f"\n{len(all_errors)} database CR(s) missing the class.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
