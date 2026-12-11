#!/usr/bin/env python3
"""Tests for tools/lint-gateway-section-name.py.

Hermetic: writes a throwaway tree of manifests and runs the lint against it.
Run: tools/test-lint-gateway-section-name.py
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

SCRIPT = Path(__file__).resolve().parent / "lint-gateway-section-name.py"


def _ref(gateway: str, section: str | None) -> dict:
    ref = {"name": gateway, "namespace": "network"}
    if section:
        ref["sectionName"] = section
    return ref


def raw_route(name: str, section: str | None, gateway: str = "internal") -> str:
    doc = {
        "apiVersion": "gateway.networking.k8s.io/v1",
        "kind": "HTTPRoute",
        "metadata": {"name": name},
        "spec": {"parentRefs": [_ref(gateway, section)]},
    }
    return "---\n" + yaml.safe_dump(doc, sort_keys=False)


def hr_route(name: str, key: str, section: str | None) -> str:
    doc = {
        "apiVersion": "helm.toolkit.fluxcd.io/v2",
        "kind": "HelmRelease",
        "metadata": {"name": name},
        "spec": {"values": {"route": {key: {"parentRefs": [_ref("internal", section)]}}}},
    }
    return "---\n" + yaml.safe_dump(doc, sort_keys=False)


class LintTest(unittest.TestCase):
    def run_lint(self, files: dict[str, str]) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "kubernetes"
            for rel, text in files.items():
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
            return subprocess.run(
                [sys.executable, str(SCRIPT), str(root)],
                capture_output=True,
                text=True,
                check=False,
            )

    def test_https_passes(self):
        r = self.run_lint(
            {
                "apps/a/app/route.yaml": raw_route("a", "https", "external"),
                "apps/b/app/helmrelease.yaml": hr_route("b", "app", "https"),
            }
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_unpinned_raw_route_fails(self):
        r = self.run_lint({"apps/a/app/route.yaml": raw_route("a", None)})
        self.assertEqual(r.returncode, 1)
        self.assertIn("no sectionName", r.stderr)

    def test_unpinned_helmrelease_route_fails(self):
        r = self.run_lint({"apps/b/app/helmrelease.yaml": hr_route("b", "app", None)})
        self.assertEqual(r.returncode, 1)
        self.assertIn("spec.values.route.app", r.stderr)

    def test_http_not_allowlisted_fails(self):
        r = self.run_lint({"apps/b/app/helmrelease.yaml": hr_route("b", "app", "http")})
        self.assertEqual(r.returncode, 1)
        self.assertIn("not on the allowlist", r.stderr)

    def test_unknown_section_fails(self):
        r = self.run_lint({"apps/a/app/route.yaml": raw_route("a", "grpc")})
        self.assertEqual(r.returncode, 1)
        self.assertIn("unknown sectionName", r.stderr)

    def test_allowlisted_http_passes(self):
        r = self.run_lint(
            {
                "apps/network/envoy-gateway/config/internal.yaml": raw_route(
                    "internal", "http"
                ),
                "apps/collab/pump/app/helmrelease.yaml": hr_route(
                    "pump", "ingest", "http"
                ),
            }
        )
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_allowlist_is_per_route_key(self):
        r = self.run_lint(
            {"apps/collab/pump/app/helmrelease.yaml": hr_route("pump", "app", "http")}
        )
        self.assertEqual(r.returncode, 1)

    def test_other_gateways_ignored(self):
        r = self.run_lint({"apps/a/app/route.yaml": raw_route("a", None, "mcp-gateway")})
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
