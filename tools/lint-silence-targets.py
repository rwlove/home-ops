#!/usr/bin/env python3
"""Reject Silence CRs whose persistentvolumeclaim matchers target no PVC.

A permanent silence-operator `Silence` keeps matching by name long after the
thing it was written for is gone. Nothing notices: a silence that matches
nothing never shows up anywhere. The 2026-12-09 audit found three such names:
the zot data PVC (gone since zot moved to ceph-block, silenced for a year) and
two PVCs dropped from the bulk-storage regex. A real alert on a future PVC that
reused one of those names would have been muted.

This lint reads every `Silence` (apiVersion observability.giantswarm.io/*) and
checks each positive `persistentvolumeclaim` matcher against the PVC names the
repo defines:

- a PersistentVolumeClaim manifest's `metadata.name`, or
- an `existingClaim:` / `claimName:` value (chart-created PVCs).

A literal value (or each `|`-separated alternative of a `=~` regex) must name a
known PVC. An alternative that is itself a regex (e.g. `scan[12]-pvc`) must
fully match at least one known PVC. Negative matchers (`!=`, `!~`) are skipped.

Usage:
    tools/lint-silence-targets.py [PATH ...]

If no PATHs are given, scans `kubernetes/`. Exits 0 if every target resolves,
1 otherwise.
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

LABEL = "persistentvolumeclaim"
CLAIM_KEYS = ("existingClaim", "claimName")
LITERAL = re.compile(r"^[A-Za-z0-9._-]+$")


def _iter_docs(path: Path):
    try:
        return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d is not None]
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        # yamllint owns read/parse errors.
        return []


def _walk_claims(node, out: set[str]) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k in CLAIM_KEYS and isinstance(v, str):
                out.add(v)
            else:
                _walk_claims(v, out)
    elif isinstance(node, list):
        for v in node:
            _walk_claims(v, out)


def _is_silence(doc: object) -> bool:
    return (
        isinstance(doc, dict)
        and doc.get("kind") == "Silence"
        and str(doc.get("apiVersion", "")).startswith("observability.giantswarm.io/")
    )


def collect(paths: list[Path]):
    pvcs: set[str] = set()
    silences: list[tuple[Path, dict]] = []
    for root in paths:
        files = [root] if root.is_file() else sorted(root.rglob("*.yaml"))
        for f in files:
            for doc in _iter_docs(f):
                if not isinstance(doc, dict):
                    continue
                if doc.get("kind") == "PersistentVolumeClaim":
                    name = (doc.get("metadata") or {}).get("name")
                    if isinstance(name, str):
                        pvcs.add(name)
                elif _is_silence(doc):
                    silences.append((f, doc))
                _walk_claims(doc, pvcs)
    return pvcs, silences


def check(pvcs: set[str], silences: list[tuple[Path, dict]]) -> list[str]:
    errors: list[str] = []
    for path, doc in silences:
        sname = (doc.get("metadata") or {}).get("name", "<unnamed>")
        for m in (doc.get("spec") or {}).get("matchers") or []:
            if not isinstance(m, dict) or m.get("name") != LABEL:
                continue
            match_type = m.get("matchType", "=~" if m.get("isRegex") else "=")
            if m.get("isEqual") is False or match_type in ("!=", "!~"):
                continue
            value = str(m.get("value", ""))
            alts = value.split("|") if match_type == "=~" else [value]
            for alt in alts:
                if LITERAL.match(alt):
                    ok = alt in pvcs
                else:
                    try:
                        rx = re.compile(alt)
                    except re.error as e:
                        errors.append(f"{path}: Silence {sname}: bad regex {alt!r}: {e}")
                        continue
                    ok = any(rx.fullmatch(p) for p in pvcs)
                if not ok:
                    errors.append(
                        f"{path}: Silence {sname}: {LABEL} {alt!r} matches no PVC "
                        "defined in the repo; remove it from the silence"
                    )
    return errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("paths", nargs="*", default=["kubernetes"])
    args = ap.parse_args()
    pvcs, silences = collect([Path(p) for p in args.paths])
    errors = check(pvcs, silences)
    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)
    if errors:
        print(f"\n{len(errors)} silence target(s) match no PVC.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
