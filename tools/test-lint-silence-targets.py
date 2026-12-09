#!/usr/bin/env python3
"""Tests for tools/lint-silence-targets.py.

Hermetic: writes a throwaway tree of manifests and runs the lint against it.
Run: tools/test-lint-silence-targets.py
"""

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "lint-silence-targets.py"

PVCS = """\
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: app-data-pvc
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: scan1-pvc
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: scan2-pvc
"""

CHART_CLAIM = """\
---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: chart-app
spec:
  values:
    persistence:
      data:
        existingClaim: chart-made-pvc
"""


def silence(matchers: str) -> str:
    return textwrap.dedent(
        """\
        ---
        apiVersion: observability.giantswarm.io/v1alpha2
        kind: Silence
        metadata:
          name: test-silence
        spec:
          matchers:
            - name: alertname
              value: KubePersistentVolumeFillingUp
        """
    ) + textwrap.indent(textwrap.dedent(matchers), "    ")


def run(silence_yaml: str):
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "pvcs.yaml").write_text(PVCS)
        (root / "chart.yaml").write_text(CHART_CLAIM)
        (root / "silence.yaml").write_text(silence_yaml)
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(root)], capture_output=True, text=True
        )


class SilenceTargets(unittest.TestCase):
    def test_literal_known(self):
        r = run(silence("- name: persistentvolumeclaim\n  value: app-data-pvc\n"))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_literal_unknown(self):
        r = run(silence("- name: persistentvolumeclaim\n  value: gone-pvc\n"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("'gone-pvc' matches no PVC", r.stderr)

    def test_chart_claim_counts(self):
        r = run(silence("- name: persistentvolumeclaim\n  value: chart-made-pvc\n"))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_regex_alternation_flags_only_dead_names(self):
        r = run(
            silence(
                '- matchType: "=~"\n  name: persistentvolumeclaim\n'
                "  value: app-data-pvc|gone-pvc|scan1-pvc\n"
            )
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("'gone-pvc'", r.stderr)
        self.assertNotIn("'app-data-pvc'", r.stderr)

    def test_regex_alternative_must_match_something(self):
        ok = run(silence('- matchType: "=~"\n  name: persistentvolumeclaim\n  value: scan[12]-pvc\n'))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        bad = run(silence('- matchType: "=~"\n  name: persistentvolumeclaim\n  value: scan[34]-pvc\n'))
        self.assertEqual(bad.returncode, 1)

    def test_negative_matcher_skipped(self):
        r = run(silence('- matchType: "!="\n  name: persistentvolumeclaim\n  value: gone-pvc\n'))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_other_labels_ignored(self):
        r = run(silence("- name: instance\n  value: some-host.*\n"))
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
