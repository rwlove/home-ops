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
        workloads=1, created=None):
    labels = {"recurring-job-group.longhorn.io/%s" % g: "enabled" for g in groups}
    labels["longhornvolume"] = name
    meta = {"name": name, "labels": labels}
    if created:
        meta["creationTimestamp"] = created
    return {"metadata": meta,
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

    def test_new_volume_without_backup_is_not_yet_due(self):
        # 2026-12-31: volumes 1-2 days old on a weekly schedule were mailed as
        # "no backups". Their first backup simply hadn't run yet.
        v = vol("a", None, created=ago(1.5))
        self.assertEqual(ld.classify(v, INTERVALS, NOW)[0], "NOT-YET-DUE")

    def test_old_volume_without_backup_is_still_no_backup(self):
        v = vol("a", None, created=ago(11))
        self.assertEqual(ld.classify(v, INTERVALS, NOW)[0], "NO-BACKUP")

    def test_new_volume_with_no_schedule_is_no_backup(self):
        v = vol("a", None, groups=("unknown-group",), created=ago(1))
        self.assertEqual(ld.classify(v, INTERVALS, NOW)[0], "NO-BACKUP")

    def test_unparseable_creation_time_is_no_backup(self):
        v = vol("a", None, created="garbage")
        self.assertEqual(ld.classify(v, INTERVALS, NOW)[0], "NO-BACKUP")

    def test_no_covering_job_is_no_schedule(self):
        v = vol("a", ago(1), groups=("unknown-group",))
        self.assertEqual(ld.classify(v, INTERVALS, NOW)[0], "NO-SCHEDULE")


class Digest(unittest.TestCase):
    def test_current_volumes_collapse_to_one_line(self):
        text = ld.build_digest([vol("a", ago(1)), vol("b", ago(2))], INTERVALS, NOW)
        self.assertIn("2 volumes: 2 CURRENT, 0 NOT-YET-DUE, 0 need attention", text)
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
        self.assertIn("3 volumes: 1 CURRENT, 0 NOT-YET-DUE, 2 need attention", text)

    def test_not_yet_due_listed_apart_from_attention_rows(self):
        text = ld.build_digest(
            [vol("ok", ago(1)), vol("fresh", None, created=ago(0.6))],
            INTERVALS, NOW)
        self.assertIn("2 volumes: 1 CURRENT, 1 NOT-YET-DUE, 0 need attention", text)
        self.assertIn("No volume has a stale or missing backup.", text)
        self.assertNotIn("- fresh:", text)
        self.assertIn("NOT-YET-DUE (new volumes", text)
        self.assertTrue(text.rstrip().endswith("fresh"))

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


class VerifyBackstop(unittest.TestCase):
    """longhorn_verify.is_confirmed_protected / suppress_confirmed with the
    Longhorn API stubbed. Ages are relative to the real clock (the module reads
    it)."""

    @staticmethod
    def _stamp(days):
        return (datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _api(self, vols):
        by_name = {v["metadata"]["name"]: v for v in vols}

        def get(path, timeout=8):
            if path.endswith("/volumes"):
                return {"items": vols}
            if "/volumes/" in path:
                return by_name[path.rsplit("/", 1)[1]]
            if "/backups" in path:
                return {"items": []}
            raise AssertionError(path)
        return get

    def test_new_volume_confirmed_old_volume_not(self):
        fresh = vol("fresh-vol", None, created=self._stamp(1))
        old = vol("old-vol", None, created=self._stamp(30))
        nodate = vol("nodate-vol", None)
        with mock.patch.object(ld.lv, "_get", side_effect=self._api([fresh, old, nodate])):
            self.assertTrue(ld.lv.is_confirmed_protected("fresh-vol", INTERVALS))
            self.assertFalse(ld.lv.is_confirmed_protected("old-vol", INTERVALS))
            self.assertFalse(ld.lv.is_confirmed_protected("nodate-vol", INTERVALS))

    def test_finding_and_its_proposal_dropped_together(self):
        fresh = vol("fresh-vol", None, created=self._stamp(1))
        old = vol("old-vol", None, created=self._stamp(30))
        body = ("- `demo/fresh-vol` -- no backups, volume is active.\n"
                "- **Propose:** trigger an immediate backup of fresh-vol.\n"
                "- `demo/old-vol` -- no backups ever.\n"
                "- **Propose:** trigger an immediate backup, then verify.")
        with mock.patch.object(ld.lv, "_get", side_effect=self._api([fresh, old])), \
             mock.patch.object(ld.lv, "_backup_task_group_intervals",
                               return_value=INTERVALS):
            out = ld.lv.suppress_confirmed(body)
        self.assertNotIn("fresh-vol", out)
        self.assertEqual(out, "- `demo/old-vol` -- no backups ever.\n"
                              "- **Propose:** trigger an immediate backup, then verify.")


class Chunks(unittest.TestCase):
    def test_proposal_bullet_joins_its_finding(self):
        # The 2026-12-31 mail shape: finding and proposal as separate bullets.
        body = ("- finding one\n- **Propose:** fix one. Precondition: none.\n"
                "- finding two\n- **Propose:** fix two.\n- finding three")
        self.assertEqual(ld.lv._split_chunks(body), [
            "- finding one\n- **Propose:** fix one. Precondition: none.",
            "- finding two\n- **Propose:** fix two.",
            "- finding three"])

    def test_label_variants_and_paragraphs(self):
        for lead in ("Propose:", "**Proposed fix:**", "Next step:", "*Precondition*:",
                     "1. Likely cause: x", "Note: y", "`Fix:`"):
            self.assertEqual(len(ld.lv._split_chunks("- finding\n\n" + lead + " z")),
                             1, lead)

    def test_prose_mentioning_a_label_is_not_joined(self):
        self.assertEqual(len(ld.lv._split_chunks(
            "- finding one\n- Proposals for x are pending: y\n- fix the noted z")), 3)

    def test_leading_continuation_is_kept(self):
        self.assertEqual(ld.lv._split_chunks("Propose: x\n- finding"),
                         ["Propose: x", "- finding"])


if __name__ == "__main__":
    unittest.main()
