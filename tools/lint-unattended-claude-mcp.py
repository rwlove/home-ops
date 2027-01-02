#!/usr/bin/env python3
"""Guard: an unattended Claude lane reaches the MCP gateway only through its
own consumer route.

Unattended Claude jobs (`kubernetes/apps/*/claude-jobs*/`, and the retired
`claude-runner` name) may use the MCP gateway only as the `claude-jobs`
consumer: the `/claude-jobs/mcp` route, whose read-only virtual server the
gateway enforces on every `tools/call` (stage 4, 2026-12-27). They must never
borrow another consumer's route or credential, and never pick a virtual server
by header. Either would hand an unattended loop a wider (and for the laptop,
mutating) tool surface than the one reviewed for it.

This replaces the older "claude-runner never touches the broker" check, which
predates per-consumer call-time authz.

Scoped to the lane's own app directories (`kubernetes/apps/ai/claude-jobs*/`
and `kubernetes/apps/ai/claude-runner*/`). The gateway's per-consumer config
(`mcp-system/.../*-claude-jobs.yaml`) legitimately names the other consumers
and is out of scope. Markdown and comment lines are skipped: they describe
the wiring, they don't wire anything.

Usage:
    tools/lint-unattended-claude-mcp.py [PATH ...]

If no PATHs are given, scans `kubernetes/` and `.github/`. Exits 0 if clean,
1 if a lane file references a route or credential that is not its own.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

LANE_PATH = re.compile(r"(?:^|/)kubernetes/apps/ai/claude-(?:jobs|runner)[^/]*/")
SUFFIXES = {".yaml", ".yml", ".json", ".sh", ""}
COMMENT = re.compile(r"^\s*#")

# Another consumer's route, credential, or a client-chosen virtual server.
FOREIGN = (
    (re.compile(r"X-Mcp-Virtualserver", re.IGNORECASE), "a client-chosen virtual-server header"),
    (re.compile(r"/(laptop|kagent|openwebui)/mcp\b"), "another consumer's route"),
    (re.compile(r"(?<![\w-])mcp-(laptop|kagent|openwebui|conformance|gateway)-authelia\b"), "another consumer's Authelia client"),
    (re.compile(r"\bmcp-gateway-jwt-current\b"), "the laptop's gateway token"),
    (re.compile(r"\bkagent-mcp-gateway-jwt\b"), "kagent's gateway token"),
)
# Any gateway URL must be the lane's own route.
GATEWAY_URL = re.compile(r"mcp\.\$\{SECRET_DOMAIN\}(/[^\s\"']*)?")
OWN_ROUTE = "/claude-jobs/mcp"


def find_files(roots: list[Path]) -> list[Path]:
    found: set[Path] = set()
    for root in roots:
        if root.is_file():
            found.add(root)
        elif root.is_dir():
            found.update(p for p in root.rglob("*") if p.is_file())
    return sorted(p for p in found if LANE_PATH.search(p.as_posix()) and p.suffix in SUFFIXES)


def lint_file(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    text = "\n".join(line for line in text.splitlines() if not COMMENT.match(line))
    errors = [f"{path}: references {why} ({rx.pattern})" for rx, why in FOREIGN if rx.search(text)]
    for m in GATEWAY_URL.finditer(text):
        if not (m.group(1) or "").startswith(OWN_ROUTE):
            errors.append(f"{path}: gateway URL {m.group(0)!r} is not the lane's own {OWN_ROUTE} route")
    return errors


def main(argv: list[str]) -> int:
    roots = [Path(a) for a in argv] or [Path("kubernetes"), Path(".github")]
    errors = [e for f in find_files(roots) for e in lint_file(f)]
    if errors:
        print("ERROR: unattended Claude lane wired to a route or credential that is not its own:", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        print("  Use the claude-jobs consumer route; widen its virtual server instead.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
