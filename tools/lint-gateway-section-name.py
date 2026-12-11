#!/usr/bin/env python3
"""Require every route parentRef to the internal/external Gateway to pin a listener.

Both Gateways have an `http` and an `https` listener. The default extAuth
SecurityPolicies (`internal-default-extauth`, `external-default-extauth`)
target the `https` listener only. A parentRef with no `sectionName` attaches
the route to EVERY listener, including `http`, where no default policy
applies. The internal Gateway's `http` listener also allows routes from all
namespaces. So an unpinned route would serve its app over plain http with no
gateway auth.

This lint walks every YAML document under the given paths and checks every
`parentRefs` list it finds, wherever it sits. That covers raw HTTPRoute /
GRPCRoute manifests and HelmRelease values (app-template `route.<key>`, the
grafana chart's `route.<key>`, and any other chart that takes `parentRefs`).
For each parentRef whose `name` is `internal` or `external`:

- `sectionName` must be set;
- it must be `https`, or `http` for an entry on the allowlist below.

The allowlist holds the routes that must serve plain http on purpose: the two
http->https redirect routes, and the PUMP ingest route (a device that can only
POST plain http; the app authenticates it).

Usage:
    tools/lint-gateway-section-name.py [PATH ...]

If no PATHs are given, scans `kubernetes/`. Exits 0 if clean, 1 otherwise.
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

GATEWAYS = {"internal", "external"}
LISTENERS = {"http", "https"}

# (file path suffix, document "<kind>/<metadata.name>", parentRefs location)
# allowed to attach to the `http` listener.
HTTP_ALLOWLIST = {
    # http -> https redirect routes, defined next to their Gateways.
    ("apps/network/envoy-gateway/config/internal.yaml", "HTTPRoute/internal", "spec"),
    ("apps/network/envoy-gateway/config/external.yaml", "HTTPRoute/external", "spec"),
    # PUMP ingest: a device POSTs plain http; the app checks its ingest key.
    ("apps/collab/pump/app/helmrelease.yaml", "HelmRelease/pump", "spec.values.route.ingest"),
}


def _iter_yaml_docs(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return [("__read_error__", str(e))]
    try:
        return list(yaml.safe_load_all(text))
    except yaml.YAMLError as e:
        return [("__parse_error__", str(e))]


def _walk_parent_refs(obj: object, loc: list[str]):
    """Yield (location, parentRefs list) for every `parentRefs` key in obj."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "parentRefs" and isinstance(v, list):
                yield ".".join(loc), v
            else:
                yield from _walk_parent_refs(v, [*loc, str(k)])
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk_parent_refs(v, [*loc, str(i)])


def _allowed_http(path: Path, ident: str, loc: str) -> bool:
    p = path.as_posix()
    return any(
        p.endswith(sfx) and ident == i and loc == lo for sfx, i, lo in HTTP_ALLOWLIST
    )


def lint_file(path: Path) -> list[str]:
    errors: list[str] = []
    docs = _iter_yaml_docs(path)
    for idx, doc in enumerate(docs):
        if isinstance(doc, tuple) and doc[0] in ("__read_error__", "__parse_error__"):
            # yamllint owns read/parse errors; skip silently here.
            return []
        if not isinstance(doc, dict):
            continue
        meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
        ident = f"{doc.get('kind')}/{meta.get('name', '<unnamed>')}"
        doc_loc = f" (doc {idx})" if len(docs) > 1 else ""
        for loc, refs in _walk_parent_refs(doc, []):
            for ref in refs:
                if not isinstance(ref, dict) or ref.get("name") not in GATEWAYS:
                    continue
                where = f"{path}{doc_loc}: {ident} {loc}.parentRefs -> {ref.get('name')}"
                sec = ref.get("sectionName")
                if sec is None:
                    errors.append(
                        f"{where}: no sectionName, so the route attaches to the "
                        "http listener too, where the default extAuth does not "
                        "apply. Set sectionName: https."
                    )
                elif sec not in LISTENERS:
                    errors.append(f"{where}: unknown sectionName '{sec}'.")
                elif sec == "http" and not _allowed_http(path, ident, loc):
                    errors.append(
                        f"{where}: sectionName http is not on the allowlist in "
                        "tools/lint-gateway-section-name.py. Plain-http routes "
                        "bypass the default extAuth; use https, or add a "
                        "reviewed allowlist entry."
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

    all_errors: list[str] = []
    for f in find_yaml_files(args.paths or [Path("kubernetes")]):
        all_errors.extend(lint_file(f))

    if all_errors:
        print(
            "ERROR: gateway parentRef(s) without a pinned https listener "
            "(see docs/src/internal_gateway_auth.md):",
            file=sys.stderr,
        )
        for msg in all_errors:
            print(f"  {msg}", file=sys.stderr)
        print(f"\n{len(all_errors)} parentRef(s) to fix.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
