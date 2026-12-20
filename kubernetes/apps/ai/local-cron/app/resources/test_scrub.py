"""Tests for scrub.py and its wiring into triage_run.notify_email --
run: python3 -m unittest test_scrub
"""
import json
import os
import unittest
from unittest import mock

for _k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT"):
    os.environ.setdefault(_k, "test")

import scrub  # noqa: E402
import triage_run  # noqa: E402


class Ips(unittest.TestCase):
    def test_rfc1918_ranges_replaced(self):
        for ip in ("10.0.0.1", "10.255.255.254", "172.16.0.9", "172.31.255.1",
                   "192.168.5.65", "192.168.1.22"):
            out, n = scrub.scrub("target %s down" % ip)
            self.assertEqual(out, "target <internal-ip> down", ip)
            self.assertEqual(n, 1)

    def test_non_private_and_malformed_untouched(self):
        for t in ("8.8.8.8", "172.15.0.1", "172.32.0.1", "192.169.1.1",
                  "1192.168.1.1", "10.1.2.3.4", "300.1.1.1", "version 1.2.3"):
            out, _ = scrub.scrub(t)
            self.assertNotIn("<internal-ip>", out, t)

    def test_several_and_with_port_or_cidr(self):
        out, n = scrub.scrub("peers 192.168.5.36, 192.168.5.65:161 and 10.10.20.0/24")
        self.assertEqual(out, "peers <internal-ip>, <internal-ip>:161 and <internal-ip>/24")
        self.assertEqual(n, 3)


class Hosts(unittest.TestCase):
    def test_builtin_internal_suffixes(self):
        for h, short in (("grafana.observability.svc.cluster.local", "grafana"),
                         ("mcp.local", "mcp"), ("nas.lan", "nas"),
                         ("router.home.arpa", "router"), ("db.internal", "db"),
                         ("svc.ai.svc", "svc")):
            out, n = scrub.scrub("dial %s now" % h)
            self.assertEqual(out, "dial %s now" % short, h)
            self.assertEqual(n, 1)

    def test_public_names_and_files_untouched(self):
        for t in ("see example.com", "edit snmp.yaml", "github.com/rwlove/home-ops",
                  "cluster-local storage"):
            self.assertEqual(scrub.scrub(t)[0], t)

    def test_env_domains(self):
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": ".example.test, other.test"}):
            out, n = scrub.scrub("a.example.test and b.other.test and c.example.org")
        self.assertEqual(out, "a and b and c.example.org")
        self.assertEqual(n, 2)

    def test_env_domain_with_port_keeps_short_name(self):
        # The 2026-12-09 case: an exporter instance label rendered as "<host>".
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": "example.test"}):
            out, _ = scrub.scrub("brain.example.test:9100: age-move.service failed")
        self.assertEqual(out, "brain:9100: age-move.service failed")

    def test_bare_env_domain_glued_to_host_is_dropped(self):
        # The 2026-12-20 06:18 mail: the model wrote host/domain/alert, with no
        # host label in front of the domain, so the FQDN rule never matched.
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": "example.test"}):
            out, n = scrub.scrub("- beast/example.test/NodeDiskIOSaturation_pending_dm-10"
                                 " \u2014 pending on sdj; monitor")
        self.assertEqual(out, "- beast/NodeDiskIOSaturation_pending_dm-10"
                              " \u2014 pending on sdj; monitor")
        self.assertEqual(n, 1)
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": "example.test"}):
            self.assertEqual(scrub.scrub("beast:example.test down")[0], "beast down")

    def test_bare_env_domain_alone_gets_placeholder(self):
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": "example.test"}):
            out, n = scrub.scrub("the example.test zone; see https://example.test/x "
                                 "and EXAMPLE.TEST.")
        self.assertEqual(out, "the <internal-domain> zone; see https://<internal-domain>/x "
                              "and <internal-domain>.")
        self.assertEqual(n, 3)

    def test_bare_domain_lookalikes_untouched(self):
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": "example.test"}):
            for text in ("notexample.test", "example.testing", "example.test.org",
                         "example.test-two", "a bare svc and local and lan word"):
                self.assertEqual(scrub.scrub(text), (text, 0), text)

    def test_fqdn_still_wins_over_bare(self):
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": "example.test"}):
            self.assertEqual(scrub.scrub("beast.example.test:9100/x")[0], "beast:9100/x")

    def test_bad_env_domain_ignored(self):
        with mock.patch.dict(os.environ, {"SCRUB_DOMAINS": "x.test;evil, ("}):
            self.assertEqual(scrub.scrub("hello world")[0], "hello world")


class SendPath(unittest.TestCase):
    def _send(self, subject, body):
        sent = {}

        def fake_post(url, data, ctype, timeout=30):
            sent.update(json.loads(data))
            return 200

        logs = []
        with mock.patch.object(triage_run, "_post", side_effect=fake_post), \
                mock.patch.object(triage_run, "log", side_effect=logs.append):
            triage_run.notify_email(subject, body)
        return sent, logs

    def test_outgoing_body_and_subject_scrubbed_raw_not_logged(self):
        body = ("PROBLEM: - exporter for 192.168.5.36 returns nothing; "
                "check grafana.ai.svc.cluster.local")
        sent, logs = self._send("infra triage 192.168.1.22", body)
        self.assertNotIn("192.168", sent["body"] + sent["subject"])
        self.assertNotIn("cluster.local", sent["body"])
        self.assertIn("check grafana", sent["body"])
        self.assertIn("<internal-ip>", sent["body"])
        joined = " ".join(logs)
        self.assertNotIn("192.168", joined)
        self.assertIn("scrubbed 3", joined)

    def test_address_only_finding_is_still_sent(self):
        # A finding that is nothing but addresses. The finding gate sees the
        # RAW body (scrub runs only at send), so scrubbing cannot turn it into
        # an "empty" finding and get it dropped.
        body = "PROBLEM:\n- 192.168.5.36, 192.168.5.65, 192.168.1.22"
        self.assertFalse(triage_run.is_empty_finding(body))
        sent, _ = self._send("t", body)
        self.assertEqual(
            sent["body"], "PROBLEM:\n- <internal-ip>, <internal-ip>, <internal-ip>")

    def test_main_path_gate_runs_before_scrub(self):
        body = "PROBLEM:\n- 192.168.5.36, 192.168.5.65, 192.168.1.22"
        sent = {}

        def fake_post(url, data, ctype, timeout=30):
            sent.update(json.loads(data))
            return 200

        with mock.patch.object(triage_run.a2a_client, "call_agent_detail",
                               return_value=(body, "completed", {})), \
                mock.patch.object(triage_run, "_post", side_effect=fake_post), \
                mock.patch.object(triage_run, "log"):
            rc = triage_run.main()
        self.assertEqual(rc, 0)
        self.assertIn("<internal-ip>", sent.get("body", ""))
        self.assertNotIn("192.168", sent.get("body", ""))

    def test_clean_body_unchanged_and_no_scrub_log(self):
        sent, logs = self._send("t", "PROBLEM: - a pod is crash-looping")
        self.assertEqual(sent["body"], "PROBLEM: - a pod is crash-looping")
        self.assertFalse(any("scrubbed" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
