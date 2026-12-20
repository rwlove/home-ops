#!/usr/bin/env python3
"""Reject unescaped ${VAR} inside container command/args.

Flux postBuild envsubst runs in STRICT mode over every built manifest, and
it substitutes the BRACED form `${VAR}`. A shell script embedded in a
container's `command`/`args` therefore cannot write `${MY_VAR}` for a shell
variable: Flux reads it as a substitution variable and, when it is not
defined in cluster-config/cluster-secrets, fails the whole Kustomization:

    post build failed for 'CronJob.v1.batch/windmill-watchdog':
    envsubst error: variable substitution failed:
    variable not set (strict mode): "WINDMILL_TOKEN"

Nothing catches this before merge — `flate` cannot read cluster-secrets
offline, so it renders the vars empty and passes. The break only appears at
reconcile time, and it blocks every subsequent change to that Kustomization
until someone notices. This happened on 2026-07-26 (home-ops#13318, fixed
in #13321).

The fix is to escape shell references as `$${VAR}`, which envsubst emits as
a literal `${VAR}`. See ai/opencode/app/helmrelease.yaml for the convention.

Scope, deliberately narrow so this stays zero-false-positive:
  * Only `command` and `args` of `containers` / `initContainers`.
  * Only the BRACED `${VAR}` form. Unbraced `$VAR` is left alone — this
    repo has ~16 live instances ($HOME, $AFTER, ...) that reconcile fine,
    which is empirical proof envsubst does not touch the unbraced form.
  * `$${VAR}` (already escaped) is fine and is what this lint asks for.

If you genuinely want a Flux substitution variable inside a container
command, this lint will flag it. That is intentional: it is worth an
explicit look, because it means the container's behaviour depends on
cluster-config/cluster-secrets rendering correctly.

Second check: configMapGenerator / secretGenerator source files.
  A file a kustomization.yaml generates into a ConfigMap or Secret goes
  through the same strict envsubst, comments included. On 2026-12-20 a
  comment in garage-replica's replicate.sh that mentioned `${VAR}` failed
  the Kustomization (home-ops#17512). Config files there legitimately use
  Flux variables (`${SECRET_DOMAIN}`), so this check only flags a braced
  name that Flux does NOT define for that file:
    * cluster-config keys (kubernetes/flux/meta/cluster-config.yaml),
    * cluster-secrets keys as stubbed in .github/flate-supply.yaml,
    * the owning Flux Kustomization's postBuild.substitute keys (the
      nearest ancestor directory that some ks.yaml `path:` points at).
  Skipped: generators annotated
  `kustomize.toolkit.fluxcd.io/substitute: disabled` (the fix for a script),
  and files whose owning Kustomization uses a per-app `substituteFrom`,
  whose keys are not knowable offline.

Defaulted forms. `${VAR:-default}` / `${VAR:=x}` (and the colon-less forms)
never fail strict mode, which is exactly why they are dangerous: Flux
silently replaces them with the default at apply time. On 2026-12-20 the
node-red git-push sidecar's `${GITHUB_TOKEN:-}` became `""`, so it idled with
the token in its environment and nothing errored (home-ops#17519). So the
command/args check flags defaulted references too (same rule as `${VAR}`:
any braced reference there gets a look), and the generator check flags a
defaulted reference whose name Flux does not define. A defaulted reference
to a name Flux DOES define (for example `${SECRET_DOMAIN:-x}`) in a
generated file is a deliberate Flux default and is left alone.

Usage:
    tools/lint-envsubst-shell-vars.py [PATH ...]

If no PATHs are given, scans `kubernetes/`. Supports multi-document YAML.
Exits 0 if clean, 1 if any unescaped reference is found.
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

# A `$` that is NOT preceded by another `$`, followed by {IDENTIFIER}.
# The negative lookbehind is what distinguishes ${VAR} (eaten by envsubst)
# from $${VAR} (survives as a literal ${VAR} for the shell).
UNESCAPED_BRACED = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# The same, with a shell-style default (`:-`, `:=`, `-`, `=`). Flux envsubst
# resolves these instead of failing, so an unknown name is silently rewritten.
UNESCAPED_DEFAULTED = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*):?[-=]")

CONTAINER_KEYS = ("containers", "initContainers")
SCRIPT_FIELDS = ("command", "args")


def _iter_containers(node: object):
    """Yield every container-like dict anywhere in the document.

    Walks the whole tree rather than assuming a fixed path, so this works
    for bare Pods, Deployments, CronJob jobTemplates, and HelmRelease
    `values:` blocks that inline a pod spec.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key in CONTAINER_KEYS and isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        yield item
            yield from _iter_containers(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_containers(item)


def _container_name(container: dict) -> str:
    name = container.get("name")
    return name if isinstance(name, str) else "<unnamed>"


def _iter_yaml_docs(path: Path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    try:
        return list(yaml.safe_load_all(text))
    except yaml.YAMLError:
        # Unrelated parse problems are yamllint's job, not ours.
        return []


def lint_file(path: Path) -> list[str]:
    errors: list[str] = []
    for doc in _iter_yaml_docs(path):
        if not doc:
            continue
        for container in _iter_containers(doc):
            for field in SCRIPT_FIELDS:
                value = container.get(field)
                if not value:
                    continue
                entries = value if isinstance(value, list) else [value]
                for entry in entries:
                    if not isinstance(entry, str):
                        continue
                    seen: list[str] = []
                    for match in UNESCAPED_BRACED.finditer(entry):
                        if match.group(1) not in seen:
                            seen.append(match.group(1))
                    defaulted: list[str] = []
                    for match in UNESCAPED_DEFAULTED.finditer(entry):
                        if match.group(1) not in defaulted:
                            defaulted.append(match.group(1))
                    if defaulted:
                        names = ", ".join(defaulted)
                        errors.append(
                            f"{path}: container '{_container_name(container)}' "
                            f"{field} has defaulted ${{VAR:-...}}-style "
                            f"references ({names}). Flux postBuild envsubst "
                            f"silently replaces them with the default at apply "
                            f"time. Escape them as $${{VAR:-...}}."
                        )
                    if seen:
                        rendered = ", ".join(f"${{{v}}}" for v in seen)
                        fixed = ", ".join(f"$${{{v}}}" for v in seen)
                        errors.append(
                            f"{path}: container '{_container_name(container)}' "
                            f"{field} contains unescaped {rendered} — Flux "
                            f"postBuild envsubst will consume these and fail "
                            f"the Kustomization in strict mode. Write them as "
                            f"{fixed} instead."
                        )
    return errors


SUBSTITUTE_ANNOTATION = "kustomize.toolkit.fluxcd.io/substitute"
GENERATOR_KEYS = ("configMapGenerator", "secretGenerator")
CLUSTER_CONFIG = Path("kubernetes/flux/meta/cluster-config.yaml")
FLATE_SUPPLY = Path(".github/flate-supply.yaml")
# The cluster-wide substituteFrom sources every tier parent injects; any other
# substituteFrom entry is per-app and its keys are unknown offline.
CLUSTER_WIDE_SOURCES = {("ConfigMap", "cluster-config"), ("Secret", "cluster-secrets")}


def _cluster_wide_vars() -> set[str]:
    known: set[str] = set()
    for doc in _iter_yaml_docs(CLUSTER_CONFIG):
        if isinstance(doc, dict):
            known.update((doc.get("data") or {}).keys())
    for doc in _iter_yaml_docs(FLATE_SUPPLY):
        if isinstance(doc, dict) and (doc.get("metadata") or {}).get("name") == "cluster-secrets":
            known.update((doc.get("stringData") or doc.get("data") or {}).keys())
    return known


def _flux_ks_by_path(roots: list[Path]) -> dict[Path, tuple[set[str], bool]]:
    """Map each Flux Kustomization `path:` to (substitute keys, has per-app substituteFrom)."""
    owners: dict[Path, tuple[set[str], bool]] = {}
    for f in find_yaml_files(roots):
        for doc in _iter_yaml_docs(f):
            if not isinstance(doc, dict) or doc.get("kind") != "Kustomization":
                continue
            if not str(doc.get("apiVersion", "")).startswith("kustomize.toolkit.fluxcd.io/"):
                continue
            spec = doc.get("spec") or {}
            path = spec.get("path")
            if not isinstance(path, str):
                continue
            post = spec.get("postBuild") or {}
            keys = set((post.get("substitute") or {}).keys())
            per_app = any(
                (src.get("kind"), src.get("name")) not in CLUSTER_WIDE_SOURCES
                for src in post.get("substituteFrom") or []
                if isinstance(src, dict)
            )
            owners[Path(path).resolve()] = (keys, per_app)
    return owners


def _owner(directory: Path, owners: dict[Path, tuple[set[str], bool]]):
    d = directory.resolve()
    for candidate in (d, *d.parents):
        if candidate in owners:
            return owners[candidate]
    return (set(), False)


def lint_generators(kustomization: Path, known: set[str], owners) -> list[str]:
    errors: list[str] = []
    for doc in _iter_yaml_docs(kustomization):
        if not isinstance(doc, dict):
            continue
        global_ann = ((doc.get("generatorOptions") or {}).get("annotations")) or {}
        ks_keys, per_app = _owner(kustomization.parent, owners)
        if per_app:
            continue
        for gen_key in GENERATOR_KEYS:
            for gen in doc.get(gen_key) or []:
                if not isinstance(gen, dict):
                    continue
                ann = {**global_ann, **(((gen.get("options") or {}).get("annotations")) or {})}
                if ann.get(SUBSTITUTE_ANNOTATION) == "disabled":
                    continue
                for entry in gen.get("files") or []:
                    if not isinstance(entry, str):
                        continue
                    src = kustomization.parent / entry.split("=", 1)[-1]
                    try:
                        text = src.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        continue
                    unknown: list[str] = []
                    for match in UNESCAPED_BRACED.finditer(text):
                        name = match.group(1)
                        if name not in known and name not in ks_keys and name not in unknown:
                            unknown.append(name)
                    defaulted: list[str] = []
                    for match in UNESCAPED_DEFAULTED.finditer(text):
                        name = match.group(1)
                        if name not in known and name not in ks_keys and name not in defaulted:
                            defaulted.append(name)
                    if defaulted:
                        names = ", ".join(defaulted)
                        errors.append(
                            f"{src}: {gen_key} '{gen.get('name', '<unnamed>')}' "
                            f"(in {kustomization}) has defaulted ${{VAR:-...}}-style "
                            f"references to names Flux does not define ({names}). "
                            f"Strict mode won't catch them: Flux silently replaces "
                            f"each with its default at apply time. For a script, "
                            f"add options.annotations {SUBSTITUTE_ANNOTATION}: "
                            f"disabled to the generator; otherwise escape it as "
                            f"$${{VAR:-...}}."
                        )
                    if unknown:
                        rendered = ", ".join(f"${{{v}}}" for v in unknown)
                        errors.append(
                            f"{src}: {gen_key} '{gen.get('name', '<unnamed>')}' "
                            f"(in {kustomization}) contains {rendered}, which Flux "
                            f"does not define, so strict envsubst will fail the "
                            f"Kustomization (comments count). For a script, add "
                            f"options.annotations {SUBSTITUTE_ANNOTATION}: "
                            f"disabled to the generator; otherwise escape it as "
                            f"$${{VAR}}."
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

    known = _cluster_wide_vars()
    owners = _flux_ks_by_path(args.paths or [Path("kubernetes")])
    for f in files:
        if f.name == "kustomization.yaml":
            all_errors.extend(lint_generators(f, known, owners))

    if all_errors:
        print(
            "ERROR: unescaped ${VAR} found inside container command/args or "
            "generated ConfigMap/Secret files — "
            "Flux postBuild envsubst either fails the whole Kustomization "
            "(strict mode) or silently rewrites the reference (a default):",
            file=sys.stderr,
        )
        for msg in all_errors:
            print(f"  {msg}", file=sys.stderr)
        print(
            f"\n{len(all_errors)} unescaped reference(s) found. Escape shell "
            f"variables as $${{VAR}}; see ai/opencode/app/helmrelease.yaml "
            f"and kubernetes/apps/home/windmill/README.md.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
