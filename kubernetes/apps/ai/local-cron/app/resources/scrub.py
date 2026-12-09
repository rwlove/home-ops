#!/usr/bin/env python3
"""Deterministic scrub of internal addresses from text that leaves the runner.

HOMELAB-SPEC L2 #1 / data classification: specific internal IPs and hostnames
stay out of anything that reaches a notification sink. The agent prompts say so,
but a model does not reliably obey (the first infra-triage run named three
device IPs in its reply). This is the harness-level backstop, applied once at
the shared send path (triage_run.notify_email).

  * RFC1918 IPv4 (10/8, 172.16/12, 192.168/16) -> <internal-ip>
  * internal FQDNs -> their short host name (first label): names ending in a
    built-in internal suffix (cluster.local, .svc, .local, .lan, .internal,
    .home.arpa) plus any comma-separated suffixes in SCRUB_DOMAINS (set from
    ${SECRET_DOMAIN} in the cron env, never committed). The domain is what
    stays private; the short name ("brain", "grafana") is already public in
    this repo and is what makes a finding actionable ("<host>" was not).

It runs AFTER the finding gate (is_empty_finding), on the outgoing body only, so
a body that is nothing but addresses is still a real finding and still sent
("PROBLEM: <internal-ip> unreachable"). Nothing here logs the raw text.

Stdlib only -- no deps, matches the rest of this app.
"""
import os
import re

IP_PLACEHOLDER = "<internal-ip>"

_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_RFC1918 = re.compile(
    r"(?<![\d.])(?:"
    r"10\.%(o)s\.%(o)s\.%(o)s|"
    r"172\.(?:1[6-9]|2\d|3[01])\.%(o)s\.%(o)s|"
    r"192\.168\.%(o)s\.%(o)s"
    r")(?![\d]|\.\d)" % {"o": _OCTET}
)

_BUILTIN_SUFFIXES = ("cluster.local", "svc", "local", "lan", "internal", "home.arpa")


def _fqdn_re():
    suffixes = list(_BUILTIN_SUFFIXES)
    for d in os.environ.get("SCRUB_DOMAINS", "").split(","):
        d = d.strip().lstrip(".").lower()
        if d and re.fullmatch(r"[a-z0-9.-]+", d):
            suffixes.append(d)
    alt = "|".join(re.escape(x) for x in sorted(set(suffixes), key=len, reverse=True))
    return re.compile(
        r"(?i)\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
        r"\.(?:%s)\b" % alt
    )


def _short_name(m):
    return m.group(0).split(".", 1)[0]


def scrub(text):
    """Return (scrubbed_text, n_replacements)."""
    if not text:
        return text, 0
    out, n1 = _RFC1918.subn(IP_PLACEHOLDER, text)
    out, n2 = _fqdn_re().subn(_short_name, out)
    return out, n1 + n2
