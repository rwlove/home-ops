"""Tests for observability_verify.drop_pending_only -- run:
    PYTHONPATH=. python3 -m unittest test_observability_verify

Prometheus is stubbed. Bodies are shaped on the 2026-12-20 06:18 mail; the
internal domain is a placeholder.
"""
import unittest

import observability_verify as ov

CAMERA = ("- observability/probe/reolink-frontdoor/BlackboxIoTDeviceUnreachable"
          " — probe_success=0; recheck in 15 min")
DISK = "- beast/example.test/NodeDiskIOSaturation_pending_dm-10 — pending on sdj; monitor"
THROTTLE = "- CPUThrottlingHigh pending on demo/app-a — monitor"


# The 2026-12-21 12:18 mail: same alert, one instance firing, one pending.
FRONTDOOR = ("- observability/BlackboxIoTDeviceUnreachable/reolink-frontdoor"
             " — probe_success=0 for 1h+; verify camera power/WiFi")
BEDROOM = ("- observability/BlackboxIoTDeviceUnreachable/kodi-bedroom"
           " — currently pending (not yet firing); monitor for `for:` threshold breach")
IOT = "BlackboxIoTDeviceUnreachable"


def fake_series(now, seen_extra=()):
    """now: [(alertname, alertstate, {labels})] live; all seen in 6h, plus
    seen_extra [(alertname, alertstate, {labels})] seen only in 6h."""
    def rows(series):
        return [(dict(lbl, alertname=a, alertstate=st, job="probe/x"), 1.0)
                for a, st, lbl in series]

    def query(expr):
        if expr == ov.Q_ALERTS_SEEN:
            return rows(list(now) + list(seen_extra))
        if expr == ov.Q_ALERTS_NOW:
            return rows(now)
        raise AssertionError(expr)
    return query


def fake(alerts):
    """alerts: {alertname: set of alertstates live now}; all were seen in 6h."""
    def query(expr):
        if expr == ov.Q_ALERTS_SEEN:
            return [({"alertname": a}, 1.0) for a in alerts]
        if expr == ov.Q_ALERTS_NOW:
            return [({"alertname": a, "alertstate": st}, 1.0)
                    for a, sts in alerts.items() for st in sts]
        raise AssertionError(expr)
    return query


class DropPendingOnly(unittest.TestCase):
    def test_underscore_glued_alertname_is_recognised(self):
        # The alert was only pending: the chunk is dropped. Before the tokenizer
        # fix, "NodeDiskIOSaturation_pending_dm" was one unknown token, so the
        # chunk named no alert and was always kept.
        q = fake({"NodeDiskIOSaturation": {"pending"},
                  "BlackboxIoTDeviceUnreachable": {"firing"}})
        out = ov.drop_pending_only("PROBLEM:\n" + CAMERA + "\n" + DISK, query=q)
        self.assertIn("BlackboxIoTDeviceUnreachable", out)
        self.assertNotIn("NodeDiskIOSaturation", out)

    def test_firing_alert_kept_even_if_chunk_says_pending(self):
        # The real 06:18 state: NodeDiskIOSaturation was firing on sdj (only
        # dm-10 was pending), so the finding is real and stays.
        q = fake({"NodeDiskIOSaturation": {"firing", "pending"},
                  "BlackboxIoTDeviceUnreachable": {"firing"}})
        body = "PROBLEM:\n" + CAMERA + "\n" + DISK
        self.assertEqual(ov.drop_pending_only(body, query=q), body)

    def test_pending_only_chunk_dropped(self):
        q = fake({"CPUThrottlingHigh": {"pending"},
                  "BlackboxIoTDeviceUnreachable": {"firing"}})
        out = ov.drop_pending_only("PROBLEM:\n" + THROTTLE + "\n" + CAMERA, query=q)
        self.assertNotIn("CPUThrottlingHigh", out)
        self.assertTrue(out.startswith("PROBLEM"))
        self.assertIn("BlackboxIoTDeviceUnreachable", out)

    def test_probe_success_is_not_an_alert_token(self):
        # "probe_success" splits into "probe" (too short) and "success" (not an
        # alert); the camera chunk still names exactly one alert.
        self.assertEqual(
            {t for t in ov._ALERT_TOKEN.findall(CAMERA)} & {"probe_success"}, set())
        self.assertIn("BlackboxIoTDeviceUnreachable", ov._ALERT_TOKEN.findall(CAMERA))


class DropPendingInstance(unittest.TestCase):
    BODY = "PROBLEM:\n" + FRONTDOOR + "\n" + BEDROOM

    def test_pending_instance_of_firing_alert_dropped(self):
        q = fake_series([(IOT, "firing", {"instance": "reolink-frontdoor"}),
                         (IOT, "pending", {"instance": "kodi-bedroom"})])
        out = ov.drop_pending_only(self.BODY, query=q)
        self.assertIn("reolink-frontdoor", out)
        self.assertNotIn("kodi-bedroom", out)

    def test_instance_resolved_since_still_dropped(self):
        # Pending at agent time, gone from ALERTS by verify time.
        q = fake_series([(IOT, "firing", {"instance": "reolink-frontdoor"})],
                        seen_extra=[(IOT, "pending", {"instance": "kodi-bedroom"})])
        self.assertNotIn("kodi-bedroom", ov.drop_pending_only(self.BODY, query=q))

    def test_both_instances_firing_kept(self):
        q = fake_series([(IOT, "firing", {"instance": "reolink-frontdoor"}),
                         (IOT, "firing", {"instance": "kodi-bedroom"})])
        self.assertEqual(ov.drop_pending_only(self.BODY, query=q), self.BODY)

    def test_chunk_naming_a_firing_instance_kept(self):
        # Mirrors the 06:18 disk case at series level: sdj firing, dm-10
        # pending, the chunk mentions both -> real finding, kept.
        q = fake_series([("NodeDiskIOSaturation", "firing", {"instance": "beast", "device": "sdj"}),
                         ("NodeDiskIOSaturation", "pending", {"instance": "beast", "device": "dm-10"})])
        body = "PROBLEM:\n" + DISK
        self.assertEqual(ov.drop_pending_only(body, query=q), body)

    def test_no_pending_word_kept(self):
        q = fake_series([(IOT, "firing", {"instance": "reolink-frontdoor"}),
                         (IOT, "pending", {"instance": "kodi-bedroom"})])
        body = ("PROBLEM:\n" + FRONTDOOR + "\n- observability/" + IOT
                + "/kodi-bedroom — unreachable, check the cable")
        self.assertEqual(ov.drop_pending_only(body, query=q), body)


# The 2026-12-27 12:17 mail. rclone RSS peaked ~201Mi of its 2048Mi limit while cgroup
# usage hit 2048Mi (live Prometheus at 17:15Z, 12:15 ET): NFS page cache, not undersizing.
GARAGE = ("- storage/garage-replica: 4 OOMKilled/Error runs in the last 10 h; alerts "
          "CronJobLastRunFailed and GarageReplicaStale firing. The backup CronJob is "
          "consistently exceeding its memory ceiling and failing before completion. "
          "Proposed fix: inspect the current resources.limits.memory on the garage-replica "
          "CronJob, bump it by ~50 %, then manually trigger a re-run of the latest failed "
          "batch and verify it completes.")
OTHER = "- home/esphome: compile job slow; next step: check the build cache"
MIB = 1048576.0
RCLONE = "ghcr.io/rclone/rclone:1.76.1@sha256:62dae32d"


def fake_mem(rss=201, usage=2048.25, limit=2048, images=(RCLONE,), live=(RCLONE,),
             known=("storage/garage-replica",)):
    calls = []

    def query(expr):
        calls.append(expr)
        if not any('namespace="%s",pod=~"%s-.*"' % tuple(k.split("/")) in expr
                   for k in known):
            return []
        if "kube_pod_container_resource_limits" in expr:
            return [({"container": "rclone"}, limit * MIB)]
        if "container_memory_rss" in expr:
            return [({"container": "rclone"}, rss * MIB), ({"container": "POD"}, 0.0)]
        if "container_memory_usage_bytes" in expr:
            return [({"container": "rclone"}, usage * MIB)]
        if "max_over_time(kube_pod_container_info" in expr:
            return [({"image_spec": i}, 1.0) for i in images]
        if "kube_pod_container_info" in expr:
            return [({"image_spec": i}, 1.0) for i in live]
        raise AssertionError(expr)
    query.calls = calls
    return query


class LimitBump(unittest.TestCase):
    def test_garage_miss_is_annotated_and_kept(self):
        body = "PROBLEM:\n" + GARAGE + "\n\n" + OTHER
        out = ov.annotate_limit_bumps(body, query=fake_mem())
        self.assertIn(GARAGE, out)
        self.assertIn("[automated check: LIMIT BUMP UNLIKELY TO FIX -- storage/garage-replica "
                      "rclone: RSS peaked at 201Mi (10% of the 2048Mi limit) while cgroup "
                      "usage reached 2048Mi in 24h", out)
        self.assertTrue(out.rstrip().endswith(OTHER))

    def test_rss_near_the_limit_is_left_alone(self):
        body = "PROBLEM:\n" + GARAGE
        self.assertEqual(ov.annotate_limit_bumps(body, query=fake_mem(rss=1900)), body)

    def test_image_change_is_noted(self):
        old = "ghcr.io/rclone/rclone:1.76.0@sha256:aaaa"
        out = ov.annotate_limit_bumps("PROBLEM:\n" + GARAGE, query=fake_mem(
            rss=1900, images=(old, RCLONE)))
        self.assertIn("image changed in the last 7d (rclone:1.76.0 -> rclone:1.76.1)", out)

    def test_unknown_workload_ref_is_ignored(self):
        body = "PROBLEM:\n" + GARAGE.replace("storage/garage-replica", "demo/app")
        self.assertEqual(ov.annotate_limit_bumps(body, query=fake_mem()), body)

    def test_no_limit_advice_makes_no_queries(self):
        q = fake_mem()
        body = "PROBLEM:\n" + OTHER
        self.assertEqual(ov.annotate_limit_bumps(body, query=q), body)
        self.assertEqual(q.calls, [])

    def test_negated_advice_is_not_advice(self):
        self.assertFalse(ov.advises_limit_bump(
            "storage/garage-replica: do not raise the memory limit; fix the NFS write path"))

    def test_verify_fails_open_on_a_query_error(self):
        def boom(expr):
            if "ALERTS" in expr:
                return []
            raise OSError("prometheus down")
        body = "PROBLEM:\n" + GARAGE
        self.assertEqual(ov.verify(body, query=boom), body)


if __name__ == "__main__":
    unittest.main()
