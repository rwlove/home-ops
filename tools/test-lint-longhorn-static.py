#!/usr/bin/env python3
"""Tests for the size-agreement check in tools/lint-longhorn-static.py.

Hermetic: writes a throwaway tree of manifests and runs the lint against it.
Run: tools/test-lint-longhorn-static.py
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

SCRIPT = Path(__file__).resolve().parent / "lint-longhorn-static.py"


def volume(name: str, size) -> dict:
    return {
        "apiVersion": "longhorn.io/v1beta2",
        "kind": "Volume",
        "metadata": {
            "name": name,
            "labels": {"recurring-job-group.longhorn.io/default": "enabled"},
        },
        "spec": {"size": size},
    }


def pv(name: str, handle: str, size: str, driver: str = "driver.longhorn.io") -> dict:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolume",
        "metadata": {"name": name},
        "spec": {
            "capacity": {"storage": size},
            "storageClassName": "sc-static",
            "csi": {"driver": driver, "volumeHandle": handle},
        },
    }


def pvc(name: str, pv_name: str, size: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": name, "namespace": "ns"},
        "spec": {
            "volumeName": pv_name,
            "storageClassName": "sc-static",
            "resources": {"requests": {"storage": size}},
        },
    }


def run(*docs: dict):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "kubernetes"
        root.mkdir()
        (root / "all.yaml").write_text(
            "\n---\n".join(yaml.safe_dump(d, sort_keys=False) for d in docs)
        )
        r = subprocess.run(
            [sys.executable, str(SCRIPT), str(root)],
            capture_output=True,
            text=True,
            cwd=tmp,
        )
    return r.returncode, r.stderr


class SizeAgreement(unittest.TestCase):
    def test_all_match(self):
        rc, err = run(volume("v", "32212254720"), pv("pv", "v", "30Gi"), pvc("c", "pv", "30Gi"))
        self.assertEqual(rc, 0, err)

    def test_pvc_and_pv_grown_volume_cr_left_behind(self):
        # the romm #17680 case: PVC and PV 30Gi, Volume CR 20Gi
        rc, err = run(volume("v", "21474836480"), pv("pv", "v", "30Gi"), pvc("c", "pv", "30Gi"))
        self.assertEqual(rc, 1)
        self.assertIn("sizes disagree", err)
        self.assertIn("Grow Volume CR v spec.size to", err)

    def test_pvc_larger_than_volume_and_pv(self):
        rc, err = run(volume("v", "21474836480"), pv("pv", "v", "20Gi"), pvc("c", "pv", "30Gi"))
        self.assertEqual(rc, 1)
        self.assertIn("PV pv capacity", err)
        self.assertIn("Volume CR v spec.size", err)

    def test_volume_larger_than_pvc_and_pv(self):
        rc, err = run(volume("v", "32212254720"), pv("pv", "v", "20Gi"), pvc("c", "pv", "20Gi"))
        self.assertEqual(rc, 1)
        self.assertIn("Grow PV pv capacity, PVC ns/c request to", err)

    def test_unit_normalization(self):
        # 30Gi == 32212254720 bytes == 30720Mi; 10G (decimal) != 10Gi
        rc, err = run(volume("v", "32212254720"), pv("pv", "v", "30720Mi"), pvc("c", "pv", "30Gi"))
        self.assertEqual(rc, 0, err)
        rc, _ = run(volume("v", 10 * 10**9), pv("pv", "v", "10G"), pvc("c", "pv", "10000000000"))
        self.assertEqual(rc, 0)
        rc, err = run(volume("v", "10737418240"), pv("pv", "v", "10G"), pvc("c", "pv", "10Gi"))
        self.assertEqual(rc, 1, err)

    def test_no_volume_cr_still_compares_pvc_and_pv(self):
        rc, err = run(pv("pv", "v", "10Gi"), pvc("c", "pv", "10Gi"))
        self.assertEqual(rc, 0, err)
        rc, err = run(pv("pv", "v", "10Gi"), pvc("c", "pv", "20Gi"))
        self.assertEqual(rc, 1)
        self.assertNotIn("Volume CR", err.split("sizes disagree")[-1].split("Grow")[0])

    def test_non_longhorn_pv_ignored(self):
        rc, err = run(pv("pv", "v", "10Gi", driver="rook-ceph.rbd.csi.ceph.com"), pvc("c", "pv", "20Gi"))
        self.assertEqual(rc, 0, err)


if __name__ == "__main__":
    unittest.main()
