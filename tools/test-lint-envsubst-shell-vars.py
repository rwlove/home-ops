#!/usr/bin/env python3
"""Tests for tools/lint-envsubst-shell-vars.py.

Hermetic: writes a throwaway repo-shaped tree (kubernetes/, .github/) and runs
the lint from inside it, so the cluster-config / flate-supply lookups resolve
against the fixtures, not the real repo.
Run: tools/test-lint-envsubst-shell-vars.py
"""

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "lint-envsubst-shell-vars.py"

CLUSTER_CONFIG = """\
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: cluster-config
data:
  TIMEZONE: "America/New_York"
"""

FLATE_SUPPLY = """\
---
apiVersion: v1
kind: Secret
metadata:
  name: cluster-secrets
  namespace: flux-system
stringData:
  SECRET_DOMAIN: "example.com"
"""


def ks(path: str, substitute: str = "", substitute_from: str = "") -> str:
    post = ""
    if substitute or substitute_from:
        post = "  postBuild:\n"
        if substitute:
            post += "    substitute:\n" + textwrap.indent(substitute, "      ")
        if substitute_from:
            post += "    substituteFrom:\n" + textwrap.indent(substitute_from, "      ")
    return (
        "---\n"
        "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
        "kind: Kustomization\n"
        "metadata:\n"
        "  name: app\n"
        "spec:\n"
        f"  path: ./{path}\n" + post
    )


def kustomization(file_entry: str, disabled: bool = False) -> str:
    options = ""
    if disabled:
        options = (
            "    options:\n"
            "      annotations:\n"
            "        kustomize.toolkit.fluxcd.io/substitute: disabled\n"
        )
    return (
        "---\n"
        "apiVersion: kustomize.config.k8s.io/v1beta1\n"
        "kind: Kustomization\n"
        "configMapGenerator:\n"
        "  - name: app-script\n"
        "    files:\n"
        f"      - {file_entry}\n" + options
    )


class GeneratorCheck(unittest.TestCase):
    def run_lint(self, files: dict) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = {
                "kubernetes/flux/meta/cluster-config.yaml": CLUSTER_CONFIG,
                ".github/flate-supply.yaml": FLATE_SUPPLY,
            }
            for rel, text in {**base, **files}.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
            return subprocess.run(
                [sys.executable, str(SCRIPT), "kubernetes"],
                cwd=root,
                capture_output=True,
                text=True,
            )

    APP = "kubernetes/apps/ns/app"

    def tree(self, script: str, disabled: bool = False, ks_text: str = "") -> dict:
        return {
            f"{self.APP}/../ks.yaml": ks_text or ks(f"{self.APP}/app"),
            f"{self.APP}/app/kustomization.yaml": kustomization(
                "run.sh=./resources/run.sh", disabled
            ),
            f"{self.APP}/app/resources/run.sh": script,
        }

    def test_undefined_var_in_comment_fails(self):
        # The 2026-12-20 garage-replica break: a comment mentioning ${VAR}.
        r = self.run_lint(self.tree("#!/bin/sh\n# uses the ${VAR} form\necho hi\n"))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("${VAR}", r.stderr)
        self.assertIn("app-script", r.stderr)

    def test_substitute_disabled_passes(self):
        r = self.run_lint(self.tree("#!/bin/sh\necho ${VAR} ${OTHER}\n", disabled=True))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_cluster_wide_vars_pass(self):
        r = self.run_lint(self.tree("url=https://x.${SECRET_DOMAIN}\ntz=${TIMEZONE}\n"))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_owning_ks_substitute_keys_pass(self):
        r = self.run_lint(
            self.tree(
                "name=${APP}\n",
                ks_text=ks(f"{self.APP}/app", substitute="APP: app\n"),
            )
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_defaulted_undefined_var_fails(self):
        # The 2026-12-20 node-red break: Flux rewrote ${GITHUB_TOKEN:-} to "".
        for script in ('[ -z "${GITHUB_TOKEN:-}" ]\n', "b=${OTHER:=y}\n", "c=${BARE-z}\n"):
            with self.subTest(script=script):
                r = self.run_lint(self.tree(script))
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("defaulted", r.stderr)
                self.assertIn("app-script", r.stderr)

    def test_defaulted_defined_var_and_escapes_pass(self):
        r = self.run_lint(
            self.tree("a=${SECRET_DOMAIN:-x}\nb=$${VAR:-x}\nc=$${SHELLVAR}\nd=$PLAIN\n")
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_defaulted_with_substitute_disabled_passes(self):
        r = self.run_lint(self.tree('[ -z "${GITHUB_TOKEN:-}" ]\n', disabled=True))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_per_app_substitute_from_is_skipped(self):
        r = self.run_lint(
            self.tree(
                "key=${BUCKET_NAME}\n",
                ks_text=ks(
                    f"{self.APP}/app",
                    substitute_from="- kind: Secret\n  name: app-bucket\n",
                ),
            )
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_cluster_wide_substitute_from_still_checked(self):
        r = self.run_lint(
            self.tree(
                "key=${NOT_DEFINED}\n",
                ks_text=ks(
                    f"{self.APP}/app",
                    substitute_from="- kind: Secret\n  name: cluster-secrets\n",
                ),
            )
        )
        self.assertEqual(r.returncode, 1, r.stderr)

    def test_nested_dir_inherits_owner(self):
        files = self.tree("x\n", ks_text=ks(f"{self.APP}/app", substitute="APP: app\n"))
        files[f"{self.APP}/app/sub/kustomization.yaml"] = kustomization(
            "cfg.txt=./resources/cfg.txt"
        )
        files[f"{self.APP}/app/sub/resources/cfg.txt"] = "n=${APP}\n"
        r = self.run_lint(files)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_command_args_check_unchanged(self):
        files = self.tree("x\n")
        files[f"{self.APP}/app/job.yaml"] = textwrap.dedent(
            """\
            ---
            apiVersion: batch/v1
            kind: Job
            metadata:
              name: j
            spec:
              template:
                spec:
                  containers:
                    - name: c
                      command: ["/bin/sh", "-c", "echo ${MY_VAR}"]
            """
        )
        r = self.run_lint(files)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("$${MY_VAR}", r.stderr)

    def test_command_args_defaulted_fails(self):
        files = self.tree("x\n")
        files[f"{self.APP}/app/job.yaml"] = textwrap.dedent(
            """\
            ---
            apiVersion: batch/v1
            kind: Job
            metadata:
              name: j
            spec:
              template:
                spec:
                  containers:
                    - name: c
                      command: ["/bin/sh", "-c", "echo ${MY_VAR:-d} $${OK:-d}"]
            """
        )
        r = self.run_lint(files)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("defaulted", r.stderr)
        self.assertIn("MY_VAR", r.stderr)
        self.assertNotIn("OK", r.stderr.split("defaulted", 1)[1].split("\n", 1)[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
