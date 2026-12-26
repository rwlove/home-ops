"""Tests for esphome_reconcile.failure_excerpt and exec_pod.

Run from this directory: python3 -m unittest test_esphome_reconcile

Regression case: the 2026-12-20 "esphome-reconciler: 2 flashed, 1 compile
failed" email. The compile error ("ESP8266 boards need a uart: block ...") sits
above the YAML block ESPHome quotes after it, and the old last-8-lines tail
showed only that quoted YAML, so the email read as if `homeassistant.service`
were the problem.
"""
import sys
import types
import unittest

# The reconciler imports the kubernetes client at module load; the tests run
# offline in the stock python image, so stub it.
_k8s = types.ModuleType("kubernetes")
_k8s.client = types.ModuleType("kubernetes.client")
_k8s.config = types.ModuleType("kubernetes.config")
_stream = types.ModuleType("kubernetes.stream")
_stream.stream = None
sys.modules.setdefault("kubernetes", _k8s)
sys.modules.setdefault("kubernetes.client", _k8s.client)
sys.modules.setdefault("kubernetes.config", _k8s.config)
sys.modules.setdefault("kubernetes.stream", _stream)

import esphome_reconcile as r  # noqa: E402

RATGDO_2026_12_20 = """\
INFO ESPHome 2026.12.1
INFO Reading configuration /config/ratgdo_primary-1bb40c.yaml...
INFO Updating https://github.com/ratgdo/esphome-ratgdo@main
Failed config

ratgdo: [source /cache/data/packages/36069ab7/base.yaml:26]

  ESP8266 boards need a uart: block for the garage door opener since ESPHome 2026.12.0; re-import the board yaml from https://ratgdo.github.io/esphome-ratgdo/.
  id: ratgdov25i
  input_gdo_pin: D2
  output_gdo_pin: D1
  input_obst_pin: D7
  on_sync_failed:
    then:
      - homeassistant.service:
          service: persistent_notification.create
          data:
            title: ratgdo-primary 1bb40c sync failed
            message: Failed to communicate with garage opener on startup.
            notification_id: esphome_ratgdo_ratgdov25i_sync_failed
"""


class FailureExcerptTest(unittest.TestCase):
    def test_ratgdo_regression_keeps_error_line(self):
        ex = r.failure_excerpt(RATGDO_2026_12_20, "")
        self.assertTrue(ex.startswith("Failed config"))
        self.assertIn("ESP8266 boards need a uart: block", ex)
        self.assertNotIn("INFO Reading configuration", ex)

    def test_old_tail_would_have_missed_it(self):
        tail = "\n".join(RATGDO_2026_12_20.splitlines()[-8:])
        self.assertNotIn("uart: block", tail)

    def test_marker_on_stderr_is_found(self):
        out = "INFO Compiling app...\n" * 5
        err = "src/main.cpp:12:3: error: 'foo' was not declared in this scope\n"
        ex = r.failure_excerpt(out, err)
        self.assertIn("error: 'foo' was not declared", ex)
        self.assertNotIn("INFO Compiling", ex)

    def test_long_excerpt_is_capped_with_count(self):
        out = "ERROR boom\n" + "".join("line %d\n" % i for i in range(100))
        ex = r.failure_excerpt(out, "", max_lines=10)
        lines = ex.splitlines()
        self.assertEqual(len(lines), 11)
        self.assertEqual(lines[-1], "[... 91 more lines]")

    def test_no_marker_falls_back_to_tail(self):
        out = "".join("step %d\n" % i for i in range(20))
        ex = r.failure_excerpt(out, "")
        self.assertEqual(ex.splitlines(), ["step %d" % i for i in range(12, 20)])

    def test_timeout_note_on_stderr_without_marker(self):
        ex = r.failure_excerpt("INFO Compiling\n", "\n[reconciler] exec timed out after 1500s")
        self.assertIn("timed out after 1500s", ex)


class _FakeResp:
    """A closed exec stream with no output: the command never ran."""

    def __init__(self, returncode_exc=None, returncode=None):
        self._exc = returncode_exc
        self._rc = returncode

    def is_open(self):
        return False

    def close(self):
        pass

    @property
    def returncode(self):
        if self._exc:
            raise self._exc
        return self._rc


class ExecPodTest(unittest.TestCase):
    def _run(self, resp):
        saved = (r.stream, r._core)
        r.stream = lambda *a, **kw: resp
        r._core = types.SimpleNamespace(connect_get_namespaced_pod_exec=None)
        try:
            return r.exec_pod("true")
        finally:
            r.stream, r._core = saved

    def test_container_not_running_is_a_failed_exec_not_a_crash(self):
        # Regression: 2026-12-24 run died with this ValueError after the
        # compile OOM-killed esphome-0 and the next exec hit the restarting
        # container.
        exc = ValueError(
            "invalid literal for int() with base 10: 'Internal error occurred: "
            "error executing command in container: container is not created "
            "or running'")
        rc, out, err = self._run(_FakeResp(returncode_exc=exc))
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("[reconciler] exec failed", err)
        self.assertIn("not created or running", err)

    def test_exec_connect_failure_is_a_failed_exec_not_a_crash(self):
        # Regression: 2026-12-25 run died with a kubernetes ApiException
        # (websocket handshake 500 'container not found ("app")') raised from
        # stream() itself, so the run crashed and never emailed its results.
        class ApiException(Exception):
            pass

        def boom(*a, **kw):
            raise ApiException(
                '(500) Reason: Handshake status 500 Internal Server Error: '
                'container not found ("app")')

        saved = (r.stream, r._core)
        r.stream = boom
        r._core = types.SimpleNamespace(connect_get_namespaced_pod_exec=None)
        try:
            rc, out, err = r.exec_pod("true")
        finally:
            r.stream, r._core = saved
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("[reconciler] exec connect failed", err)
        self.assertIn("ApiException", err)
        self.assertIn('container not found ("app")', err)

    def test_load_state_exec_failure_dies_instead_of_empty_state(self):
        # An empty state would baseline-seed every device at its current hash
        # and silently drop pending config updates; a failed exec must abort.
        saved = r.exec_pod
        r.exec_pod = lambda cmd, timeout=60: (1, "", "exec connect failed")
        try:
            with self.assertRaises(SystemExit) as cm:
                r.load_state()
        finally:
            r.exec_pod = saved
        self.assertNotEqual(cm.exception.code, 0)

    def test_load_state_missing_file_is_empty_state(self):
        saved = r.exec_pod
        r.exec_pod = lambda cmd, timeout=60: (0, "{}\n", "")
        try:
            self.assertEqual(r.load_state(), {})
        finally:
            r.exec_pod = saved

    def test_no_sentinel_uses_client_returncode(self):
        rc, _, _ = self._run(_FakeResp(returncode=7))
        self.assertEqual(rc, 7)

    def test_no_sentinel_no_returncode_is_failure(self):
        rc, _, _ = self._run(_FakeResp(returncode=None))
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
