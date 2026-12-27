#!/usr/bin/env python3
"""Tests for tools/lint-data-classification.py.

Hermetic: builds a throwaway git repo and injects PLACEHOLDER names through
the environment, so no real restricted name is committed here.
Run: tools/test-lint-data-classification.py
"""

import atexit
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "lint-data-classification.py"
ENV_BASE = {
    "DATACLASS_APP_NAMES": "fooarr|barbox|quuxlike",
    "DATACLASS_PROTOCOL_NAMES": "bazproto",
    "PATH": os.environ["PATH"],
    "HOME": os.environ.get("HOME", "/tmp"),
}


class Repo:
    def __init__(self, files):
        self.dir = tempfile.TemporaryDirectory()
        atexit.register(self.dir.cleanup)
        self.path = Path(self.dir.name)
        git = lambda *a: subprocess.run(["git", *a], cwd=self.path, check=True, capture_output=True)
        git("init", "-q")
        for rel, content in files.items():
            f = self.path / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(content if isinstance(content, bytes) else content.encode())
        git("add", "-A")

    def run(self, *args, env=None):
        e = {**ENV_BASE, **(env or {})}
        e = {k: v for k, v in e.items() if v is not None}
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            cwd=self.path, env=e, capture_output=True, text=True,
        )


class FilesScan(unittest.TestCase):
    def test_clean_repo_passes(self):
        r = Repo({"README.md": "hello\n", "kubernetes/apps/x/a.yaml": "name: ok\n"}).run("files")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_markdown_hit_fails_and_does_not_echo(self):
        r = Repo({"docs/a.md": "we run FooArr here\n"}).run("files")
        self.assertEqual(r.returncode, 1)
        self.assertIn("docs/a.md:1", r.stdout)
        self.assertNotIn("fooarr", r.stdout.lower().replace("restricted-tier", ""))

    def test_show_flag_prints_line(self):
        r = Repo({"docs/a.md": "we run fooarr here\n"}).run("files", "--show")
        self.assertIn("we run fooarr here", r.stdout)

    def test_non_markdown_outside_kubernetes_now_scanned(self):
        for path in ("tools/x.sh", ".github/workflows/y.yaml", "docs/book.toml", "bootstrap/z.txt"):
            r = Repo({path: "# talks to barbox\n"}).run("files")
            self.assertEqual(r.returncode, 1, path)

    def test_manifest_paths_exempt_but_k8s_markdown_scanned(self):
        ok = Repo({"kubernetes/apps/media/fooarr/app/hr.yaml": "image: x/fooarr\n",
                   "kubernetes/apps/media/fooarr/ks.yaml": "# fooarr\n"}).run("files")
        self.assertEqual(ok.returncode, 0, ok.stdout)
        bad = Repo({"kubernetes/apps/media/fooarr/README.md": "fooarr notes\n"}).run("files")
        self.assertEqual(bad.returncode, 1)

    def test_exemptions(self):
        r = Repo({
            ".agents/instructions/data-classification.md": "fooarr\n",
            "docs/src/audit/old.md": "fooarr\n",
            ".github/renovate/packageRules.json5": "'/fooarr/'\n",
            ".github/image-registry-allowlist.txt": "docker.io/x/barbox\n",
        }).run("files")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_embedded_identifier_and_separators_hit(self):
        for line in ("SVC_FOOARR_ADDR: 1", "fooarr-bridge", "x.fooarr.y", "see fooarr.", "(barbox)"):
            r = Repo({"a.md": line + "\n"}).run("files")
            self.assertEqual(r.returncode, 1, line)

    def test_substrings_inside_words_do_not_hit(self):
        for line in ("notfooarrs", "myfooarr2", "barboxes"):
            r = Repo({"a.md": line + "\n"}).run("files")
            self.assertEqual(r.returncode, 0, line)

    def test_protocol_name_hit(self):
        self.assertEqual(Repo({"a.md": "the BazProto client\n"}).run("files").returncode, 1)

    def test_binary_skipped(self):
        self.assertEqual(Repo({"img.png": b"\0\x89fooarr\0"}).run("files").returncode, 0)

    def test_unset_list_fails_closed_in_ci(self):
        r = Repo({"a.md": "x\n"}).run(
            "files", env={"DATACLASS_APP_NAMES": "", "GITHUB_ACTIONS": "true", "XDG_CONFIG_HOME": "/nonexistent"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("::error", r.stderr)

    def test_unset_list_warns_and_skips_locally(self):
        r = Repo({"a.md": "fooarr\n"}).run(
            "files", env={"DATACLASS_APP_NAMES": "", "XDG_CONFIG_HOME": "/nonexistent"})
        self.assertEqual(r.returncode, 0)
        self.assertIn("SKIPPED", r.stderr)

    def test_local_file_source_and_newline_separated(self):
        with tempfile.TemporaryDirectory() as xdg:
            d = Path(xdg) / "home-ops"
            d.mkdir()
            (d / "data-classification-names").write_text("# c\nfooarr\nbarbox\n")
            r = Repo({"a.md": "uses BarBox\n"}).run(
                "files", env={"DATACLASS_APP_NAMES": "", "XDG_CONFIG_HOME": xdg})
            self.assertEqual(r.returncode, 1)

    def test_newline_separated_env(self):
        r = Repo({"a.md": "uses barbox\n"}).run("files", env={"DATACLASS_APP_NAMES": "fooarr\nbarbox"})
        self.assertEqual(r.returncode, 1)

    def test_comment_lines_in_env_ignored(self):
        r = Repo({"a.md": "uses barbox\n"}).run("files", env={"DATACLASS_APP_NAMES": "# note\nbarbox"})
        self.assertEqual(r.returncode, 1)

    def test_re_entry_matches_and_plain_dot_is_literal(self):
        env = {"DATACLASS_APP_NAMES": "fooarr\nre:\\*zed\nq.x"}
        self.assertEqual(Repo({"a.md": "the *zed apps\n"}).run("files", env=env).returncode, 1)
        self.assertEqual(Repo({"a.md": "q.x here\n"}).run("files", env=env).returncode, 1)
        # `.` in a plain entry is literal, as in pr-mcp (it was a wildcard before)
        self.assertEqual(Repo({"a.md": "qzx here\n"}).run("files", env=env).returncode, 0)

    def test_malformed_re_entry_fails(self):
        r = Repo({"a.md": "x\n"}).run("files", env={"DATACLASS_APP_NAMES": "fooarr\nre:(oops"})
        self.assertEqual(r.returncode, 2)
        self.assertNotIn("oops", r.stdout + r.stderr)

    def test_non_word_plain_entry_fails(self):
        r = Repo({"a.md": "x\n"}).run("files", env={"DATACLASS_APP_NAMES": "foo*arr"})
        self.assertEqual(r.returncode, 2)

    def test_count_parity_match_and_mismatch(self):
        repo = Repo({"a.md": "clean\n"})
        ok = repo.run("files", env={"DATACLASS_APP_NAMES_COUNT": "3"})
        self.assertEqual(ok.returncode, 0, ok.stderr)
        bad = repo.run("files", env={"DATACLASS_APP_NAMES_COUNT": "4"})
        self.assertEqual(bad.returncode, 2)
        self.assertIn("drifted", bad.stderr)
        self.assertNotIn("barbox", bad.stderr)
        unset = repo.run("files", env={"DATACLASS_APP_NAMES_COUNT": ""})
        self.assertEqual(unset.returncode, 0)

    def test_pr_text_unset_list_fails_closed_in_ci(self):
        repo = Repo({"a.md": "x\n"})
        r = repo.run("pr-text", env={"DATACLASS_APP_NAMES": "", "GITHUB_ACTIONS": "true",
                                     "XDG_CONFIG_HOME": "/nonexistent", "PII_REGEX": "zz"})
        self.assertEqual(r.returncode, 2)


class PiiScan(unittest.TestCase):
    def test_unset_secret_fails_loudly(self):
        for val in (None, "", "   "):
            r = Repo({"a.md": "x\n"}).run("pii-files", env={"PII_REGEX": val})
            self.assertEqual(r.returncode, 2, repr(val))
            self.assertIn("::error", r.stderr)

    def test_hit_anywhere_incl_manifests_and_no_echo(self):
        r = Repo({"kubernetes/apps/a/b.yaml": "owner: Zaphod Beeblebrox\n"}).run(
            "pii-files", env={"PII_REGEX": "zaphod|42 nowhere lane"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("kubernetes/apps/a/b.yaml:1", r.stdout)
        self.assertNotIn("zaphod", r.stdout.lower())

    def test_clean(self):
        r = Repo({"a.md": "fine\n"}).run("pii-files", env={"PII_REGEX": "zaphod"})
        self.assertEqual(r.returncode, 0)


class PrText(unittest.TestCase):
    PII = {"PII_REGEX": "zaphod"}

    def run_pr(self, title="feat: ok", body="body", commits=(), env=None):
        repo = Repo({"a.md": "x\n"})
        cf = repo.path / "commits.jsonl"
        cf.write_text("\n".join(json.dumps(c) for c in commits))
        return repo.run("pr-text", "--commits", str(cf),
                        env={"PR_TITLE": title, "PR_BODY": body, **self.PII, **(env or {})})

    def test_clean(self):
        self.assertEqual(self.run_pr(commits=["fix: a\n\nbody"]).returncode, 0)

    def test_title_body_commit_hits(self):
        self.assertEqual(self.run_pr(title="fix fooarr").returncode, 1)
        self.assertEqual(self.run_pr(body="line1\nuses SVC_BARBOX_ADDR").returncode, 1)
        r = self.run_pr(commits=["ok", "fix: thing\n\nmentions bazproto"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("commit #2", r.stdout)

    def test_pii_in_body_hits_without_echo(self):
        r = self.run_pr(body="ping Zaphod")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("zaphod", r.stdout.lower())

    def test_unset_pii_secret_fails(self):
        self.assertEqual(self.run_pr(env={"PII_REGEX": ""}).returncode, 2)

    def test_hostile_payload_is_inert_data(self):
        evil = '"; touch PWNED; $(touch PWNED) `touch PWNED`\n'
        repo = Repo({"a.md": "x\n"})
        r = repo.run("pr-text", env={"PR_TITLE": evil, "PR_BODY": evil, **self.PII})
        self.assertEqual(r.returncode, 0)
        self.assertFalse((repo.path / "PWNED").exists())


if __name__ == "__main__":
    unittest.main()
