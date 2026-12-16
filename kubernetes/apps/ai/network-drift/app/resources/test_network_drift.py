"""Unit tests for network-drift: the kube-apiserver read retry (k8s_api._get) and
the two-strike gate on source-unreadable items (netbox_sync.main). Synthetic
fixtures only. Stdlib only, offline: no apiserver, NetBox, MCP or notify call."""
from __future__ import annotations

import email.message
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

import k8s_api
import netbox_sync as ns


def _http_error(code, retry_after=None):
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://apiserver/x", code, "err", hdrs,
                                  io.BytesIO(b""))


def _ok(payload):
    return io.BytesIO(json.dumps(payload).encode())


class GetRetryTest(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(k8s_api, "_token", return_value="t"),
                  mock.patch.object(k8s_api, "_ctx", return_value=None),
                  mock.patch.object(ns, "log")):
            p.start()
            self.addCleanup(p.stop)
        sleep_patch = mock.patch.object(k8s_api.time, "sleep")
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    def test_429_then_success_returns_body(self):
        with mock.patch.object(k8s_api.urllib.request, "urlopen", side_effect=[
                _http_error(429, "1"), _ok({"items": [1]})]) as uo:
            self.assertEqual(k8s_api._get("/apis/x"), {"items": [1]})
        self.assertEqual(uo.call_count, 2)
        self.sleep.assert_called_once_with(1.0)

    def test_retry_after_is_capped(self):
        with mock.patch.object(k8s_api.urllib.request, "urlopen", side_effect=[
                _http_error(503, "120"), _ok({})]):
            k8s_api._get("/x")
        self.sleep.assert_called_once_with(float(k8s_api._MAX_WAIT))

    def test_no_or_bad_retry_after_uses_linear_backoff(self):
        with mock.patch.object(k8s_api.urllib.request, "urlopen", side_effect=[
                _http_error(500), _http_error(502, "Wed, 16 Dec 2026 12:00:00 GMT"),
                _ok({})]):
            k8s_api._get("/x")
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1.0, 2.0])

    def test_gives_up_after_three_attempts(self):
        with mock.patch.object(k8s_api.urllib.request, "urlopen",
                               side_effect=[_http_error(429)] * 3) as uo:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                k8s_api._get("/x")
        self.assertEqual(cm.exception.code, 429)
        self.assertEqual(uo.call_count, 3)

    def test_non_transient_code_is_not_retried(self):
        with mock.patch.object(k8s_api.urllib.request, "urlopen",
                               side_effect=[_http_error(403)]) as uo:
            with self.assertRaises(urllib.error.HTTPError):
                k8s_api._get("/x")
        self.assertEqual(uo.call_count, 1)
        self.sleep.assert_not_called()

    def test_connection_error_is_retried(self):
        with mock.patch.object(k8s_api.urllib.request, "urlopen", side_effect=[
                urllib.error.URLError("connection refused"), _ok({"a": 1})]):
            self.assertEqual(k8s_api._get("/x"), {"a": 1})


class ReadPathTest(unittest.TestCase):
    def test_k8s_sources_point_at_apiserver(self):
        for s in ("cilium-lb-pools", "k8s-nodes", "k8s-lb-services"):
            self.assertIn("kube-apiserver", ns._read_path(s))

    def test_other_sources_point_at_mcp(self):
        for s in ("omada", "netbox", "github", "dhcpd", "dns:named/x"):
            self.assertIn("MCP", ns._read_path(s))


class TwoStrikeGateTest(unittest.TestCase):
    """Drives main() across consecutive sweeps with compute_drifts and notify
    mocked, state in a temp dir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = self.tmp.name
        acked = os.path.join(state, "acked.txt")
        open(acked, "w").close()
        patches = [
            mock.patch.object(ns, "STATE_DIR", state),
            mock.patch.object(ns, "SEEN_PATH", os.path.join(state, "seen.json")),
            mock.patch.object(ns, "PENDING_PATH",
                              os.path.join(state, "unreadable_pending.json")),
            mock.patch.object(ns, "ACKED_FILE", acked),
            mock.patch.object(ns, "endpoints", return_value={}),
            mock.patch.object(ns, "log"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.notify = mock.patch.object(ns, "notify").start()
        self.addCleanup(mock.patch.stopall)

    @staticmethod
    def _unreadable(name="cilium-lb-pools"):
        return ns.Drift("source-unreadable", "source=%s" % name,
                        reality="live read of '%s' failed" % name, record="n/a",
                        proposal="HUMAN-ONLY: check it")

    @staticmethod
    def _real():
        return ns.Drift("lb-ip-missing-in-netbox", "ip=10.0.0.9",
                        reality="r", record="n/a", proposal="p")

    def _sweep(self, drifts):
        findings = [("x", "e")] * sum(d.category == "source-unreadable"
                                      for d in drifts)
        self.notify.reset_mock()
        with mock.patch.object(ns, "compute_drifts", return_value=(drifts, findings)):
            self.assertEqual(ns.main(), 0)
        return self.notify.call_count

    def test_single_failure_is_silent(self):
        self.assertEqual(self._sweep([self._unreadable()]), 0)
        self.assertEqual(self._sweep([]), 0)

    def test_second_consecutive_failure_emails_once(self):
        self.assertEqual(self._sweep([self._unreadable()]), 0)
        self.assertEqual(self._sweep([self._unreadable()]), 1)
        body = self.notify.call_args.args[1]
        self.assertIn("source-unreadable", body)
        self.assertEqual(self._sweep([self._unreadable()]), 0)  # known now

    def test_intermittent_failures_never_email(self):
        for drifts in ([self._unreadable()], [], [self._unreadable()], []):
            self.assertEqual(self._sweep(drifts), 0)

    def test_real_drift_still_emails_first_time(self):
        self.assertEqual(self._sweep([self._real(), self._unreadable()]), 1)
        body = self.notify.call_args.args[1]
        self.assertNotIn("source-unreadable", body)


if __name__ == "__main__":
    unittest.main()
