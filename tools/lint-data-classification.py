#!/usr/bin/env python3
"""Data-classification scrub: the logic behind `data-classification-scrub.yaml`.

Restricted-tier app names (HOMELAB-SPEC Layer 2 #2, #1) must not reach any
artifact a third party can read in this PUBLIC repo. Three subcommands:

  files      App-name scan of tracked files (see SCOPE below).
  pii-files  Personal-identifier scan (home address / household names) of
             EVERY tracked file, no exemptions. Pattern from $PII_REGEX.
  pr-text    App-name + PII scan of a pull request's title, body and commit
             messages (squash merges copy the title and the commit list into
             the commit on main, so those are the merge-time artifacts).

The restricted app-name list is NOT in this repo. It is the
`RESTRICTED_APP_NAMES` repo secret, exposed to the script as
DATACLASS_APP_NAMES. Format (the same parser as pr-mcp's restricted_filter
and the Windmill restricted-name-audit): `|`- or newline-separated entries,
`#` lines are comments, a plain entry is a literal word, and an entry prefixed
`re:` is a regex (it cannot contain `|`). The canonical copy is the 1Password
item `data-classification` / `restricted_app_names`; `just k8s dataclass-sync`
pushes it to the repo secret, the count variable and the local file.
Source order:
  1. $DATACLASS_APP_NAMES
  2. a local file, `${XDG_CONFIG_HOME:-~/.config}/home-ops/data-classification-names`
     (outside every worktree, so it can't be committed; one copy serves all).
Count parity: when $DATACLASS_APP_NAMES_COUNT is set (CI passes the
`RESTRICTED_APP_NAMES_COUNT` repo variable), a list with a different number of
entries fails (exit 2): the secret drifted from the last sync.
If neither exists: in CI (GITHUB_ACTIONS=true) the scan FAILS CLOSED (exit 2);
on a workstation it prints a loud warning and skips, so a fresh clone can still
commit. The generic download-protocol words (DATACLASS_PROTOCOL_NAMES) are not
secret and stay in the workflow's `env:`; they are read from there when unset.
Tests inject placeholders.

A name is a hit when it is delimited by anything that is not a letter or
digit, so `SVC_<APP>_ADDR`, `<app>-bridge` and `<app>.example` all match,
where a plain `\\b` would miss the underscore forms. The protocol list covers
words that stand in for the apps (the download protocols).

Output never echoes the matched text: CI logs of a public repo are public, so
reporting `path:line` (or `title`/`body`/`commit <sha>`) is enough to find
it. Pass --show for a local run that prints the offending line.

SCOPE of `files`: every tracked text file, except
  - `kubernetes/**` that is not Markdown. Manifests (names in paths,
    `image:` keys, comments) are exempt by convention; narrative belongs in a
    manifest comment. `kubernetes/**/*.md` READMEs are narrative: scanned.
  - machine config that names images, like the manifests:
    `.github/image-registry-allowlist.txt`, `.github/renovate/**`.
  - the files that define or cite the convention (EXEMPT_FILES, unchanged
    from the original `*.md`-only job, plus the workflow) and `docs/src/audit/**` (frozen).
Exit: 0 clean, 1 hit(s), 2 usage/config error (including an unset
$PII_REGEX for the PII scans: fail closed, never a silent skip).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path

WORKFLOW = ".github/workflows/data-classification-scrub.yaml"

EXEMPT_FILES = (
    ".agents/instructions/data-classification.md",
    ".agents/skills/historian.md",
    ".agents/skills/data-classification-audit.md",
    ".github/image-registry-allowlist.txt",
    WORKFLOW,  # holds the protocol-word list
)
EXEMPT_GLOBS = (
    "docs/src/audit/*",
    ".github/renovate/*",
)
MANIFEST_PREFIX = "kubernetes/"


def repo_root() -> Path:
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True
    )
    return Path(out.stdout.strip())


def _workflow_env(key: str) -> str | None:
    wf = repo_root() / WORKFLOW
    if not wf.is_file():
        return None
    m = re.search(rf"^\s{{2}}{key}:\s*(.+?)\s*$", wf.read_text(), re.M)
    return m.group(1).strip("'\"") if m else None


LOCAL_NAMES_FILE = (
    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    / "home-ops" / "data-classification-names"
)


def _local_names() -> str | None:
    try:
        text = LOCAL_NAMES_FILE.read_text()
    except OSError:
        return None
    return "|".join(_entries(text)) or None


def _entries(raw: str) -> list[str]:
    """Split a name list: `|`/newline separators, `#` comment lines."""
    out: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        out.extend(p.strip() for p in line.split("|") if p.strip())
    return out


def load_names() -> str | None:
    """Return the `a|b|c` alternation (apps + protocol words), or None for a
    local run with no list (caller warns and skips). CI without it exits 2."""
    env_apps = _entries(os.environ.get("DATACLASS_APP_NAMES") or "")
    want = (os.environ.get("DATACLASS_APP_NAMES_COUNT") or "").strip()
    if env_apps and want:
        if not want.isdigit() or int(want) != len(env_apps):
            die(
                f"restricted-name list has {len(env_apps)} entries but "
                f"DATACLASS_APP_NAMES_COUNT says {want}: the RESTRICTED_APP_NAMES "
                "secret drifted from 1Password. Run `just k8s dataclass-sync`."
            )
    apps = "|".join(env_apps) or _local_names()
    if not apps:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(
                "::error title=RESTRICTED_APP_NAMES unset::The restricted app-name "
                "scan cannot run, so it cannot pass. Set the RESTRICTED_APP_NAMES "
                "repo secret (Settings > Secrets and variables > Actions). Failing "
                "closed on purpose.",
                file=sys.stderr,
            )
            sys.exit(2)
        return None
    proto = os.environ.get("DATACLASS_PROTOCOL_NAMES") or _workflow_env("DATACLASS_PROTOCOL_NAMES")
    return "|".join(p for p in (apps, proto) if p)


def skip_warning() -> int:
    print(
        "WARNING: data-classification app-name scan SKIPPED: no name list. Set\n"
        "  DATACLASS_APP_NAMES, or put the list in\n"
        f"  {LOCAL_NAMES_FILE}\n"
        "(one name per line). CI still enforces it; this only skips your local check.",
        file=sys.stderr,
    )
    return 0


def compile_app_regex(names: str) -> re.Pattern[str]:
    # Unlike pr-mcp (which skips and counts a bad entry), CI fails on one: a
    # silently dropped entry is a hole in the merge gate.
    parts: list[str] = []
    for n in names.split("|"):
        if n.startswith("re:"):
            try:
                re.compile(n[3:])
            except re.error:
                die("name list has a malformed `re:` entry")
            parts.append(f"(?:{n[3:]})")
        elif n and re.fullmatch(r"[A-Za-z0-9._ -]+", n):
            parts.append(re.escape(n))
        else:
            die("name list entries must be plain words or `re:` regexes")
    alt = "|".join(parts)
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alt})(?![A-Za-z0-9])", re.I)


def die(msg: str) -> "None":
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(2)


def in_scope(path: str) -> bool:
    if path in EXEMPT_FILES:
        return False
    if any(fnmatch.fnmatch(path, g) for g in EXEMPT_GLOBS):
        return False
    if path.startswith(MANIFEST_PREFIX) and not path.endswith(".md"):
        return False
    return True


def tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], capture_output=True, check=True, cwd=repo_root()
    )
    return [p for p in out.stdout.decode().split("\0") if p]


def read_text(path: str) -> str | None:
    try:
        data = (repo_root() / path).read_bytes()
    except OSError:
        return None  # symlink to nowhere, submodule, deleted-in-worktree
    if b"\0" in data:
        return None  # binary
    return data.decode("utf-8", "replace")


def report(where: str, line: str, show: bool) -> None:
    print(f"  {where}" + (f": {line.strip()[:200]}" if show else ""))


def cmd_files(args: argparse.Namespace) -> int:
    names = load_names()
    if names is None:
        return skip_warning()
    rx = compile_app_regex(names)
    hits = 0
    for path in tracked_files():
        if not in_scope(path):
            continue
        text = read_text(path)
        if text is None:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits += 1
                report(f"{path}:{i}", line, args.show)
    if hits:
        print(
            f"\nFAIL: {hits} restricted-tier name(s) in narrative artifacts "
            "(HOMELAB-SPEC Inv 2, .agents/instructions/data-classification.md).\n"
            "Rewrite with neutral descriptors (the media stack, the download\n"
            "client). Manifest paths under kubernetes/ (non-Markdown) are exempt;\n"
            "discuss the app in a manifest comment instead. Re-run locally with\n"
            "`tools/lint-data-classification.py files --show`."
        )
        return 1
    print("OK: no restricted-tier names in narrative artifacts.")
    return 0


def pii_regex() -> str:
    rx = (os.environ.get("PII_REGEX") or "").strip()
    if not rx:
        print(
            "::error title=RESTRICTED_PII_REGEX unset::The personal-identifier "
            "scan cannot run, so it cannot pass. Set the RESTRICTED_PII_REGEX "
            "repo secret (Settings > Secrets and variables > Actions). "
            "Failing closed on purpose: a silent skip is an unenforced gate.",
            file=sys.stderr,
        )
        sys.exit(2)
    return rx


def cmd_pii_files(args: argparse.Namespace) -> int:
    rx = pii_regex()
    # git grep -E: the secret is written as a POSIX ERE. -I skips binaries.
    p = subprocess.run(
        ["git", "grep", "-nEiI", "-e", rx], capture_output=True, text=True, cwd=repo_root()
    )
    if p.returncode == 1:
        print("OK: no restricted personal identifiers in tracked files.")
        return 0
    if p.returncode != 0:
        print(f"error: git grep failed (rc={p.returncode}); invalid RESTRICTED_PII_REGEX?",
              file=sys.stderr)
        return 2
    lines = p.stdout.splitlines()
    for ln in lines:
        loc = ":".join(ln.split(":", 2)[:2])
        print(f"  {loc}")  # never the content: the match IS the secret
    print(
        f"\nFAIL: {len(lines)} restricted personal identifier hit(s). Home address\n"
        "and household names must not appear anywhere in this public repo. Use a\n"
        "generic descriptor and fetch specifics at runtime via tools."
    )
    return 1


def pii_in_text(rx: str, text: str) -> list[int]:
    p = subprocess.run(
        ["grep", "-nEi", "-e", rx], input=text, capture_output=True, text=True
    )
    if p.returncode > 1:
        die("grep failed on RESTRICTED_PII_REGEX (invalid ERE?)")
    return [int(ln.split(":", 1)[0]) for ln in p.stdout.splitlines()]


def pr_artifacts(commits_file: str | None) -> list[tuple[str, str]]:
    arts = [
        ("PR title", os.environ.get("PR_TITLE", "")),
        ("PR body", os.environ.get("PR_BODY", "")),
    ]
    if commits_file:
        # One JSON string per line (gh api --jq '.[].commit.message | @json').
        for n, raw in enumerate(Path(commits_file).read_text().splitlines(), 1):
            if raw.strip():
                arts.append((f"commit #{n} message", json.loads(raw)))
    return arts


def cmd_pr_text(args: argparse.Namespace) -> int:
    names = load_names()
    if names is None:
        return skip_warning()
    rx = compile_app_regex(names)
    pii = pii_regex()
    hits = 0
    for label, text in pr_artifacts(args.commits):
        for i, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits += 1
                report(f"{label}, line {i} (app name)", line, args.show)
        for i in pii_in_text(pii, text):
            hits += 1
            report(f"{label}, line {i} (personal identifier)", "", False)
    if hits:
        print(
            f"\nFAIL: {hits} restricted hit(s) in the PR title/body/commit messages.\n"
            "These become public history (a squash merge copies the title and the\n"
            "commit list into main). Edit the PR title/body, and `git commit --amend`\n"
            "or reword any offending commit, then push. Use neutral descriptors."
        )
        return 1
    print("OK: PR title, body and commit messages are clean.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("files", cmd_files), ("pii-files", cmd_pii_files), ("pr-text", cmd_pr_text)):
        sp = sub.add_parser(name)
        sp.add_argument("--show", action="store_true", help="local only: print matched app-name lines")
        if name == "pr-text":
            sp.add_argument("--commits", help="file of JSON-encoded commit messages, one per line")
        sp.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
