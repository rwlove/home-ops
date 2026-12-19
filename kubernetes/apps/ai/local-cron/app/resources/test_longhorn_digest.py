"""Tests for longhorn_digest.py -- run:
    PYTHONPATH=. python3 -m unittest test_longhorn_digest

Volume and group names are invented placeholders; the Longhorn API is stubbed.
"""
import datetime
import unittest
from unittest import mock

import longhorn_digest as ld

NOW = datetime.datetime(2026, 12, 8, 12, 0, tzinfo=datetime.timezone.utc)
INTERVALS = {"weekly-backup": 7, "monthly-backup": 30}


def vol(name, last=None, groups=("weekly-backup",), state="attached", pv="Bound",
        workloads=1):
    labels = {"recurring-job-group.longhorn.io/%s" % g: "enabled" for g in groups}
    labels["longhornvolume"] = name
    return {"metadata": {"name": name, "labels": labels},
            "status": {"state": state, "robustness": "healthy", "lastBackupAt": last,
                       "kubernetesStatus": {"pvStatus": pv,
                                            "workloadsStatus": [{}] * workloads}}}


def ago(days):
    return (NOW - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Classify(unittest.TestCase):
    def test_current_within_1_5x(self):
        self.assertEqual(ld.classify(vol("a", ago(10)), INTERVALS, NOW)[0], "CURRENT")

    def test_stale_beyond_1_5x(self):
        self.assertEqual(ld.classify(vol("a", ago(10.6)), INTERVALS, NOW)[0], "STALE")

    def test_monthly_threshold_is_45_days(self):
        v = vol("a", ago(40), groups=("monthly-backup",))
        self.assertEqual(ld.classify(v, INTERVALS, NOW)[0], "CURRENT")

    def test_fastest_group_wins(self):
        v = vol("a", ago(20), groups=("weekly-backup", "monthly-backup"))
        self.assertEqual(ld.classify(v, INTERVALS, NOW)[0], "STALE")

    def test_no_backup_ever(self):
        self.assertEqual(ld.classify(vol("a", None), INTERVALS, NOW)[0], "NO-BACKUP")

    def test_fallback_used_when_status_empty(self):
        fb = mock.Mock(return_value=(ago(1), {}))
        self.assertEqual(ld.classify(vol("a", None), INTERVALS, NOW, fb)[0], "CURRENT")

    def test_fallback_error_is_no_backup(self):
        fb = mock.Mock(side_effect=OSError("boom"))
        self.assertEqual(ld.classify(vol("a", None), INTERVALS, NOW, fb)[0], "NO-BACKUP")

    def test_unparseable_timestamp_is_not_current(self):
        self.assertEqual(ld.classify(vol("a", "garbage"), INTERVALS, NOW)[0],
                         "NO-BACKUP")

    def test_no_covering_job_is_no_schedule(self):
        v = vol("a", ago(1), groups=("unknown-group",))
        self.assertEqual(ld.classify(v, INTERVALS, NOW)[0], "NO-SCHEDULE")


class Digest(unittest.TestCase):
    def test_current_volumes_collapse_to_one_line(self):
        text = ld.build_digest([vol("a", ago(1)), vol("b", ago(2))], INTERVALS, NOW)
        self.assertIn("2 volumes: 2 CURRENT, 0 need attention", text)
        self.assertIn("No volume has a stale or missing backup.", text)
        self.assertIn("a(1.0d), b(2.0d)", text)

    def test_exceptions_listed_with_detail(self):
        text = ld.build_digest(
            [vol("ok", ago(1)),
             vol("old", ago(30), state="detached", pv="Released", workloads=0),
             vol("never", None)], INTERVALS, NOW)
        self.assertIn("- old: STALE; last backup 30.0d ago (limit 10.5d); "
                      "state=detached robustness=healthy pv=Released workloads=0",
                      text)
        self.assertIn("- never: NO-BACKUP; last backup never", text)
        self.assertIn("3 volumes: 1 CURRENT, 2 need attention", text)

    def test_digest_is_short_at_fleet_scale(self):
        vols = [vol("volume-%03d" % i, ago(1)) for i in range(150)]
        self.assertLess(len(ld.build_digest(vols, INTERVALS, NOW)), 4000)


class Runner(unittest.TestCase):
    def test_api_failure_returns_fallback(self):
        with mock.patch.object(ld.lv, "_backup_task_group_intervals",
                               side_effect=OSError("rbac denied")):
            self.assertEqual(ld.digest_text(), ld.FALLBACK)

    def test_no_volumes_returns_fallback(self):
        with mock.patch.object(ld.lv, "_backup_task_group_intervals", return_value={}), \
             mock.patch.object(ld.lv, "_get", return_value={"items": []}):
            self.assertEqual(ld.digest_text(), ld.FALLBACK)

    def test_happy_path(self):
        # digest_text() reads the real clock, so the fixture age must be relative to
        # it, not to the fixed NOW: ago(0.1) went STALE once NOW was 10.5d past.
        recent = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(days=0.1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(ld.lv, "_backup_task_group_intervals",
                               return_value=INTERVALS), \
             mock.patch.object(ld.lv, "_get",
                               return_value={"items": [vol("a", recent)]}):
            self.assertIn("1 volumes: 1 CURRENT", ld.digest_text())


if __name__ == "__main__":
    unittest.main()
