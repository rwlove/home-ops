#!/usr/bin/env python3
"""Run every app's Python unit tests inside the image the app actually ships.

Some apps under kubernetes/ run Python mounted from a ConfigMap
(`app/resources/*.py`) on a stock `docker.io/library/python` image, with
`test_*.py` files next to the code. Nothing ran those tests in CI until
2026-12-07, so ~300 tests only ran when someone remembered to.

For each directory under kubernetes/ that holds a `test_*.py`:

1. The app dir is the parent of `resources/`. Every `docker.io/library/python`
   image its manifests pin (`image: <ref>` or a `repository:` + `tag:` pair,
   in `app/*.yaml`) is collected. The tests run once in **each** distinct
   image, because a host or CI Python is not the runtime the code meets in the
   cluster (a test passing on the host and failing in the shipped image is how
   the vdf ffmpeg drift hid, #673).
2. `python3 -m unittest discover -p 'test_*.py'` runs in that image, offline
   (`--network=none`), from the test dir inside a read-only mount of the repo.

A directory fails when its app pins no python image, when no tests run, or
when any test is skipped: a silently skipped test is a test that never runs
(the vdf DB tests skipped in CI for weeks, #670).

Adding a test file or a new app with tests needs no CI edit.

Usage:
    tools/test-app-python.py [ROOT]

ROOT defaults to `kubernetes`. Needs docker or podman. Exits 0 when every
suite passes in every image, 1 otherwise. Run by the `Lint` workflow's
`python-tests` job.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

IMAGE_LINE = re.compile(r"^\s*(?:-\s*)?image:\s*[\"']?(docker\.io/library/python:[^\s\"']+)")
REPO_LINE = re.compile(r"^\s*repository:\s*[\"']?(docker\.io/library/python)[\"']?\s*$")
TAG_LINE = re.compile(r"^\s*tag:\s*[\"']?([^\s\"']+)")
RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)
SKIPPED = re.compile(r"\bskipped=(\d+)")


def images_for(app_dir: Path) -> list[str]:
    """Every python image pinned by the app's manifests, in file order."""
    found: list[str] = []
    for manifest in sorted(app_dir.glob("*.yaml")):
        lines = manifest.read_text().splitlines()
        for i, line in enumerate(lines):
            m = IMAGE_LINE.match(line)
            if m:
                found.append(m.group(1))
                continue
            m = REPO_LINE.match(line)
            if m:
                for nxt in lines[i + 1:i + 4]:
                    t = TAG_LINE.match(nxt)
                    if t:
                        found.append("%s:%s" % (m.group(1), t.group(1)))
                        break
    return list(dict.fromkeys(found))


def runtime() -> str:
    for rt in ("docker", "podman"):
        if shutil.which(rt):
            return rt
    sys.exit("docker or podman is required")


def repo_root() -> Path:
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, check=True).stdout.strip()
        return Path(top)
    except (OSError, subprocess.CalledProcessError):
        return Path.cwd()


def run_suite(rt: str, repo: Path, test_dir: Path, image: str) -> tuple[bool, str]:
    # The whole repo is mounted read-only at its real layout: some tests read a
    # sibling manifest (test_bridge checks the kagent Agent CR). SELinux
    # labelling is disabled for the container instead of relabelling the tree.
    work = "/repo/%s" % test_dir.resolve().relative_to(repo)
    cmd = [rt, "run", "--rm", "--network=none", "--security-opt", "label=disable",
           "-v", "%s:/repo:ro" % repo, "-w", work,
           "-e", "PYTHONPATH=%s" % work, "-e", "PYTHONDONTWRITEBYTECODE=1",
           image, "python3", "-m", "unittest", "discover", "-p", "test_*.py"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    out = proc.stdout + proc.stderr
    ran = RAN.search(out)
    tail = out.strip().splitlines()[-1] if out.strip() else ""
    if proc.returncode != 0:
        return False, out
    if not ran or int(ran.group(1)) == 0:
        return False, out + "\nno tests ran"
    skipped = SKIPPED.search(tail)
    if skipped:
        return False, out + "\n%s test(s) skipped: a skipped test never runs; fix or delete it" % skipped.group(1)
    return True, "%s tests OK" % ran.group(1)


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "kubernetes")
    test_dirs = sorted({p.parent for p in root.rglob("test_*.py")})
    if not test_dirs:
        print("no test_*.py under %s" % root)
        return 0
    rt = runtime()
    repo = repo_root()
    fail = False
    for test_dir in test_dirs:
        app_dir = test_dir.parent if test_dir.name == "resources" else test_dir
        images = images_for(app_dir)
        if not images:
            print("::error file=%s::no docker.io/library/python image pinned in %s/*.yaml; "
                  "cannot tell which runtime these tests must pass in" % (test_dir, app_dir))
            fail = True
            continue
        for image in images:
            ok, detail = run_suite(rt, repo, test_dir, image)
            short = image.split("@")[0]
            if ok:
                print("ok   %s [%s] %s" % (test_dir, short, detail))
            else:
                print("::error file=%s::unit tests failed in %s" % (test_dir, image))
                print(detail)
                fail = True
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
