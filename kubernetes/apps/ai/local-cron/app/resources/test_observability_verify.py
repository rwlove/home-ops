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


if __name__ == "__main__":
    unittest.main()
