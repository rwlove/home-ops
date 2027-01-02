#!/usr/bin/env python3
"""Tests for tools/lint-unattended-claude-mcp.py.

Hermetic: writes a throwaway tree and runs the lint against it.
Run: tools/test-lint-unattended-claude-mcp.py
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "lint-unattended-claude-mcp.py"

OWN = "env:\n  - name: MCP_GATEWAY_URL\n    value: https://mcp.${SECRET_DOMAIN}/claude-jobs/mcp/stateful\n"


def run(files: dict[str, str]) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        for rel, body in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
        return subprocess.run([sys.executable, str(SCRIPT), str(root)], capture_output=True, text=True)


class Lint(unittest.TestCase):
    def test_own_route_passes(self):
        r = run({"kubernetes/apps/ai/claude-jobs/app/cronjob.yaml": OWN})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_own_rotator_client_passes(self):
        r = run({"kubernetes/apps/ai/claude-jobs-mcp-auth/app/externalsecret.yaml": "key: mcp-claude-jobs-authelia\n"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_other_route_fails(self):
        r = run({"kubernetes/apps/ai/claude-jobs/app/cronjob.yaml": OWN.replace("claude-jobs/mcp", "laptop/mcp")})
        self.assertEqual(r.returncode, 1)
        self.assertIn("another consumer's route", r.stderr)

    def test_bare_gateway_url_fails(self):
        r = run({"kubernetes/apps/ai/claude-jobs/app/resources/mcp.json": '{"url": "https://mcp.${SECRET_DOMAIN}/mcp"}'})
        self.assertEqual(r.returncode, 1)
        self.assertIn("not the lane's own", r.stderr)

    def test_header_chosen_virtual_server_fails(self):
        r = run({"kubernetes/apps/ai/claude-jobs/app/resources/mcp.json": '{"headers": {"X-Mcp-Virtualserver": "mcp-system/laptop"}}'})
        self.assertEqual(r.returncode, 1)

    def test_foreign_tokens_fail(self):
        for body in ("name: mcp-gateway-jwt-current\n", "name: kagent-mcp-gateway-jwt\n", "key: mcp-kagent-authelia\n"):
            r = run({"kubernetes/apps/ai/claude-runner/app/x.yaml": body})
            self.assertEqual(r.returncode, 1, body)

    def test_rotator_secret_names_pass(self):
        # The lane's own rotator writes claude-jobs-mcp-gateway-jwt and reads
        # the mcp-claude-jobs-authelia client; neither is a foreign name.
        body = "name: claude-jobs-mcp-gateway-jwt\nkey: mcp-claude-jobs-authelia\nx: claude-jobs-mcp-gateway-authelia\n"
        r = run({"kubernetes/apps/ai/claude-jobs-mcp-auth/app/rotator-cronjob.yaml": body})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_comments_and_markdown_not_wiring(self):
        r = run({
            "kubernetes/apps/ai/claude-jobs/app/cronjob.yaml": OWN + "# never the laptop's /laptop/mcp route or mcp-gateway-jwt-current\n",
            "kubernetes/apps/ai/claude-jobs/README.md": "Not the laptop route: https://mcp.${SECRET_DOMAIN}/laptop/mcp\n",
        })
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_gateway_consumer_config_not_scanned(self):
        r = run({"kubernetes/apps/mcp-system/mcp-gateway/app/httproute-claude-jobs.yaml": "key: mcp-gateway-authelia\n"})
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_other_paths_not_scanned(self):
        r = run({"kubernetes/apps/ai/kagent/app/x.yaml": "url: https://mcp.${SECRET_DOMAIN}/kagent/mcp/stateful\n"})
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
