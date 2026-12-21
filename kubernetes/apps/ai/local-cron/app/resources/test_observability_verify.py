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


if __name__ == "__main__":
    unittest.main()
