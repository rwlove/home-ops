#!/usr/bin/env python3
"""Deterministic ground-truth backstop for the smart-home-triage watcher.

Opt-in (HA_VERIFY=true, set only on cronjob-smart-home-triage.yaml): before
the shared triage_run.py send-gate emails a PROBLEM body, every finding chunk
that names a Home Assistant entity_id is checked against live HA state, read
through one POST /api/template call.

Six classes of claim the local model has gotten wrong (2026-11-24 test runs
and the 2026-11-27 production email of the smart-home triage):

1. BATTERY ON A DEVICE WITH NO WORKING BATTERY SENSOR. "Check/replace the
   battery" was proposed for a hardwired in-wall paddle switch whose
   zwave-js-ui discovery entity had never held a value. A chunk that makes a
   battery claim is DROPPED when no device behind its entities has a battery
   sensor with a numeric state.

2. "DOWN" CLAIMS FOR ENTITIES THAT ARE UP. A chunk that says its entities are
   unavailable / unknown / offline is DROPPED when every named entity
   currently reports a normal state (it recovered, or the claim was wrong).

3. WRONG OUTAGE DURATIONS. A camera down ~1h was reported as "~6h". For a
   down-claim chunk whose first-named entity is still unavailable/unknown,
   the model's own "since ..." and "(~Nh)" figures are removed and replaced
   with the duration computed from the entity's last_changed.
   An HA restart resets last_changed on every entity, so a lamp dark for 36h
   was "verified" as down 4h 52m on 2026-12-13 (HA restarted at 13:26 ET). The
   outage start is now read from the recorder (GET /api/history/period, last
   HISTORY_DAYS): the first bad-state row after the last normal state. Down
   for the whole window reads "since before <window start>". If history can't
   be read, last_changed is used as before. The model's figures are cut
   cleanly: a "(since ...)" left empty goes too, never a stray "()".

4. CONFABULATED DISMISSALS (2026-11-27). A real 03:13-07:39 ET Z-Wave outage
   on the foyer Christmas tree was written off as "seasonal device being taken
   down post-holiday; not a fault. No action needed." A chunk containing
   dismissal reasoning (seasonal / holiday / taken down / not a fault / no
   action needed / expected unavailable / by design) is only allowed to keep
   it when the chunk names ONLY entities on the known-noise allowlist
   (_KNOWN_NOISE_*, mirroring the KNOWN/EXPECTED paragraphs in
   cronjob-smart-home-triage.yaml). Otherwise the dismissal sentences are
   REMOVED and a visible "[unverified dismissal removed ...]" line is appended,
   so the finding still reaches the human as a real problem.

5. HALLUCINATED ENTITY IDS (2026-11-27). The email cited
   sensor.kitchen_door_outside_kitchen_door_notification_power_maintenance_status;
   the real entity is ..._notification_power_management_battery_maintenance_status.
   Every entity_id in the body that HA does not know gets an inline
   " [unverified entity]" marker (allowlisted known-noise ids excepted -- those
   are often disabled and absent from states by design). The id is not
   guessed or substituted.

6. "HOST DOWN" FROM STALE ENTITIES (2026-12-09). The email reported beast as
   down because sensor.beast_eno1_rx and other Glances entities were
   unavailable. Those were leftovers for NICs and disks that no longer
   exist; the 160+ other entities on the same device were updating
   normally. For a down claim, every named unavailable/unknown entity is
   checked for live siblings: other sensor/binary_sensor entities on the
   same device that hold a normal state and reported within the last hour.
   If all of them have live siblings, the device is up. The chunk is
   DROPPED when every such entity has been unavailable for >= 24h (stale
   leftovers). Otherwise a "[verified: device still reporting ...]" tag is
   added so the human sees the device is up and only those entities are
   gone. An entity with no device, or whose device has no live siblings
   (the whole device is dark), keeps the existing behaviour.

7. BY-DESIGN ENTITIES MAILED ANYWAY (2026-12-11). The allowlist only used to
   protect a dismissal, so a chunk about the winterized pool probe or the
   disabled OpenPlantbook upload was still mailed once the model filed it as a
   finding. A chunk whose named entities are ALL expected-down
   (_EXPECTED_PREFIXES, plus the OpenPlantbook problem sensor while
   sensor.openplantbook_upload_status reads `disabled`, and the well
   gallons-per-cycle ratio before the pump's 5th start of the day) is
   DROPPED. The KNOWN FLAKY entities (propane, front-door camera) are not in that set: they are
   reportable under conditions only the agent checks.

8. STALE "REPLACE BATTERY" NOTIFICATIONS (2026-12-11). A Z-Wave lock kept
   reporting its latched "Replace battery soon" maintenance status three days
   after a battery swap, with its battery level at 100%. A battery chunk that
   is not a down claim is DROPPED when every device behind it has a numeric
   battery level of at least BATTERY_OK_PCT.

9. ACKNOWLEDGED-KNOWN ENTITIES (2026-12-28, Rob's standing rule of 2026-12-27:
   don't report the reolink-frontdoor outage or the wled-bush alert). The env
   var HA_VERIFY_ACKNOWLEDGED_ENTITIES (comma-separated entity_ids, set on
   cronjob-smart-home-triage.yaml) lists entities Rob has acknowledged. A chunk
   is DROPPED when it names at least one entity_id and EVERY entity it names is
   on the list; a chunk that also names an unlisted entity is kept untouched.
   An entry is an exact entity_id or an fnmatch glob (2027-01-01: the 06:38
   email named 34 wled-bush entities, only `light.wled_bush` was listed, so the
   chunk was kept; `*wled_bush*` covers the whole device). Unset or empty =
   no-op. This runs first and needs no HA access, so it still applies when HA
   is unreachable.

10. GLOB STEMS AND RESTORED ORPHANS (2026-12-29). The email said
   "sensor.beast_* disk sensors (restored:true): all unavailable since HA
   restart". They were Glances entities for kernel device names (sdd1, dm-2)
   that beast's 2026-12-16 reboot renamed away, unavailable for 13 days. A glob
   stem ("sensor.beast_*") named no full entity_id, so check 6 never ran. A
   stem in a down claim is now expanded to its unavailable/unknown entities
   (up to STEM_LIMIT; past that the stem counts as unchecked) and they join
   check 6. An entity HA only restored from the registry (attribute
   `restored: true`) is no longer provided by its integration; on a device
   with live siblings it counts as a stale leftover at any age.

11. ESPHOME DASHBOARD "OFFLINE" FOR A CONNECTED DEVICE (2027-01-01). Two emails
   said "ESPHome `ratgdo-primary` ... offline" for ~24h. The dashboard's status
   comes from mDNS, and the ESP8266's responder had gone quiet; HA's native API
   connection was up and the garage door cover reported normally. The chunk
   named no entity_id, so check 2 never ran. A down-claim chunk that mentions
   ESPHome and names no entity HA knows now has its device-name tokens
   (`ratgdo-primary`, hyphen or underscore slugs) resolved against HA's ESPHome
   devices (slug of name or name_by_user, equal or followed by "_"). HA marks
   every entity of a disconnected ESPHome device unavailable, so a device with
   any entity in a normal state is connected. The chunk is DROPPED when at
   least one token resolves, every backticked slug token resolves, and every
   resolved device is connected. An unresolved backticked name, or a device
   with no live entity, keeps the chunk.

recheck_verdict() is the deterministic re-check for triage_run's transient
recheck: "present" when the named entities are still down, or none of them
changed since the sweep; "cleared" when a down claim's entities all recovered;
None (ask the agent) otherwise.

FAIL-SAFE DIRECTION: HA_TOKEN unset, HA unreachable, a template error or an
unparseable reply -> the body is returned UNCHANGED. Chunks naming no
entity_id pass through byte-for-byte unless they carry dismissal wording.

Stdlib only -- no deps, matches the rest of this app.
"""
import datetime
import fnmatch
import json
import os
import re
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import longhorn_verify  # reuse its markdown chunk splitter (same discipline)

TZ = ZoneInfo("America/New_York")
BAD_STATES = ("unavailable", "unknown")
# An entity down this long on a device that still reports is a leftover
# (a removed NIC/disk, a retired child entity), not an outage.
STALE_SECONDS = 86400
# How far back the recorder is read for an outage's real start.
HISTORY_DAYS = 7
# Most unavailable entities one glob stem ("sensor.beast_*") is expanded to.
STEM_LIMIT = 50
# A battery level at or above this is not "replace the battery".
BATTERY_OK_PCT = 50
_DEVICE_UP = "[verified: device still reporting"

_ENTITY = re.compile(
    r"\b((?:sensor|binary_sensor|camera|switch|light|lock|cover|climate|fan|"
    r"media_player|device_tracker|assist_satellite|alarm_control_panel|"
    r"water_heater|vacuum|number|select|button|update|event|image|text|siren|"
    r"valve|remote|humidifier|lawn_mower|weather)\.[a-z0-9_]+)\b"
)
# Known-noise allowlist -- keep in sync with the KNOWN/EXPECTED, KNOWN FLAKY and
# UNAVAILABLE BY DESIGN paragraphs in cronjob-smart-home-triage.yaml. An entity
# is only allowed to be dismissed ("expected", "not a fault", ...) if it is here.
_KNOWN_NOISE_PREFIXES = (
    "sensor.pool_controller_",
    "binary_sensor.pool_controller_",
    "sensor.outside_pool_controller_pool_pump_energy",
    "device_tracker.whisperflo_pool_pump",
    "sensor.weather_station_temperature_2",   # winterized pool temp probe
    "binary_sensor.weather_station_battery_2",  # ... and its battery
    "sensor.pro_check_universal_a2dc_battery",
    "sensor.propane_percentage",
    "camera.reolink_frontdoor",
    "binary_sensor.openplantbook_upload_problem",
    "sensor.well_water_per_pump_cycle",
    "light.kitchen_sink",                     # Hue bulb on a dumb wall switch
    "select.0x0017880106758823_",             # ... and its Z2M config entities
    "number.0x0017880106758823_",
    "text.0x0017880106758823_",
    "update.0x0017880106758823",
    "button.kitchen_sink_",
)
# The subset that is down BY DESIGN at any duration: a chunk naming only these
# is dropped, not mailed. Remove the pool lines when the pool reopens (same
# trigger as the KNOWN/EXPECTED paragraph in cronjob-smart-home-triage.yaml).
_EXPECTED_PREFIXES = (
    "sensor.pool_controller_",
    "binary_sensor.pool_controller_",
    "sensor.outside_pool_controller_pool_pump_energy",
    "device_tracker.whisperflo_pool_pump",
    "sensor.weather_station_temperature_2",
    "binary_sensor.weather_station_battery_2",
    "light.kitchen_sink",
    "select.0x0017880106758823_",
    "number.0x0017880106758823_",
    "text.0x0017880106758823_",
    "update.0x0017880106758823",
    "button.kitchen_sink_",
)
# Expected-down only while another entity holds a state (a string), or while
# its state passes a predicate.
_EXPECTED_WHEN = {
    "binary_sensor.openplantbook_upload_problem":
        ("sensor.openplantbook_upload_status", "disabled"),
    # Gated until the pump's 5th start of the day (HA well_pressure_tank.yaml).
    "sensor.well_water_per_pump_cycle":
        ("sensor.well_pump_cycles_today", lambda s: _num(s) < 5),
}
# For a chunk that names no entity_id at all: these name-fragments stand in for
# the allowlist.
_KNOWN_NOISE_WORDS = re.compile(
    r"(?i)pool[ _]controller|whisperflo|pool (?:pump|temperature|temp probe|light)|"
    r"propane|pro check|openplantbook|front[- ]?door camera|reolink[_ ]frontdoor|"
    r"kitchen[ _]sink|water per (?:well )?pump cycle"
)
# Dismissal reasoning. Deliberately narrow: wording the model used to write off a
# real outage, not general prose.
_DISMISSAL = re.compile(
    r"(?i)\b(?:seasonal(?:ly)?|(?:post|after)[- ]?(?:the[- ])?holidays?|holidays?|"
    r"(?:being |been |is |are )?(?:taken|take|took) down|not (?:a|an) (?:fault|problem|issue)|"
    r"no (?:further )?action (?:is )?(?:needed|required|necessary)|"
    r"expected (?:to be )?(?:unavailable|offline|down|off|behaviou?r)|by design)\b"
)
_SENT_SPLIT = re.compile(r"(?<=[.!?;])\s+")
_UNVERIFIED = " [unverified entity]"

_BATTERY_CLAIM = re.compile(r"(?i)\bbatter(?:y|ies)\b")
_DOWN_CLAIM = re.compile(
    r"(?i)\b(unavailable|unknown|offline|not reporting|stopped reporting|"
    r"no (?:numeric )?reading|dropped (?:off|out)|went down|is down|dead)\b"
)
# The model's own duration figures, removed before the verified one is added.
_DUR = (r"\d+(?:\.\d+)?\+?\s*"
        r"(?:h|hrs?|hours?|d|days?|m|mins?|minutes?)\b")
_APPROX = r"(?:~|about |approx\.? |approximately |roughly |over |nearly )"
_MONTH = (r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
          r"\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?")
_CLOCK = r"\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
# "since 2026-12-13 06:17 ET", "since Dec 13, 06:17 ET", "since 00:00 ET",
# with any duration right before it: "~29h since Dec 13" (2026-12-15).
_SINCE = re.compile(
    r"(?i)(?:\s*(?:for\s+)?" + _APPROX + r"?\s*" + _DUR + r")?"
    r"\s*\bsince\s+(?:~\s*)?"
    r"(?:(?:\d{4}-\d{2}-\d{2}|" + _MONTH + r")(?:,?[ T]+" + _CLOCK + r")?"
    r"|" + _CLOCK + r")"
    r"(?:\s*(?:ET|EST|EDT|UTC|Z))?"
)
_PAREN_DUR = re.compile(
    r"(?i)\s*\(" + _APPROX + r"?\s*" + _DUR + r"\)"
)
# A free-standing estimate: "~29h", "for about 3 days". A bare figure with no
# estimate marker ("in the last 48h") is left alone.
_APPROX_DUR = re.compile(
    r"(?i)\s*(?:\bfor\s+" + _APPROX + r"?|" + _APPROX + r")\s*" + _DUR
)
# What _SINCE / _PAREN_DUR leave behind: "for ~29 hours (since <date>)" -> "()".
_EMPTY_PAREN = re.compile(r"[ \t]*\([\s,;:]*\)")

# Check 11: ESPHome device names in prose ("`ratgdo-primary`").
_ESPHOME = re.compile(r"(?i)\besphome\b")
_SLUG = r"[a-z0-9]+(?:[-_][a-z0-9]+)+"
_BARE_SLUG = re.compile(r"(?<![\w.-])(" + _SLUG + r")(?![\w-])")
_TICKED_SLUG = re.compile(r"`(" + _SLUG + r")`")
_DEVICE = "device:"   # id prefix for a device-name token in render()
DEVICE_TOKEN_LIMIT = 20

# One render returns facts for every entity the body names.
_TEMPLATE = r"""
{%- set ns = namespace(rows=[], extra=[]) -%}
{%- for st in stems -%}
  {%- set m = states[st.split('.')[0]]
        | selectattr('state', 'in', ['unavailable', 'unknown'])
        | map(attribute='entity_id')
        | select('match', st | replace('.', '\\.')) | list -%}
  {%- set ns.rows = ns.rows + [{'id': st, 'exists': false, 'stem': true,
        'members': m[:stem_limit], 'truncated': m | length > stem_limit}] -%}
  {%- set ns.extra = ns.extra + m[:stem_limit] -%}
{%- endfor -%}
{%- for e in ids + ns.extra -%}
  {%- set s = states[e] -%}
  {%- if s is none -%}
    {%- set ns.rows = ns.rows + [{'id': e, 'exists': false}] -%}
  {%- else -%}
    {%- set d = device_id(e) -%}
    {%- set bn = namespace(ok=false, any=false, lvl=[]) -%}
    {%- if d -%}
      {%- for x in device_entities(d) -%}
        {%- if state_attr(x, 'device_class') == 'battery' -%}
          {%- set bn.any = true -%}
          {%- if x.startswith('sensor.') and states(x) | is_number -%}
            {%- set bn.ok = true -%}
            {%- set bn.lvl = bn.lvl + [states(x) | float] -%}
          {%- elif x.startswith('binary_sensor.')
                and states(x) in ['on', 'off'] -%}
            {%- set bn.ok = true -%}
          {%- endif -%}
        {%- endif -%}
      {%- endfor -%}
    {%- endif -%}
    {%- set lv = namespace(n=0) -%}
    {%- if d and s.state in ['unavailable', 'unknown'] -%}
      {%- for x in device_entities(d) if x != e
            and x.split('.')[0] in ['sensor', 'binary_sensor'] -%}
        {%- set o = states[x] -%}
        {%- if o is not none and o.state not in ['unavailable', 'unknown'] -%}
          {%- set seen = o.last_reported if o.last_reported is defined
                         else o.last_updated -%}
          {%- if as_timestamp(now()) - as_timestamp(seen) < 3600 -%}
            {%- set lv.n = lv.n + 1 -%}
          {%- endif -%}
        {%- endif -%}
      {%- endfor -%}
    {%- endif -%}
    {%- set ns.rows = ns.rows + [{
        'id': e, 'exists': true, 'state': s.state,
        'last_changed': s.last_changed.isoformat(),
        'restored': state_attr(e, 'restored') == true,
        'has_device': d is not none,
        'battery_any': bn.any, 'battery_ok': bn.ok,
        'battery_min': (bn.lvl | min) if bn.lvl else none,
        'live_siblings': lv.n}] -%}
  {%- endif -%}
{%- endfor -%}
{%- if devtokens -%}
  {%- set devs = integration_entities('esphome') | map('device_id')
        | reject('none') | unique | list -%}
  {%- for t in devtokens -%}
    {%- set dm = namespace(names=[], n=0, live=0) -%}
    {%- for d in devs -%}
      {%- set nm = [device_attr(d, 'name'), device_attr(d, 'name_by_user')]
            | reject('none') | map('slugify') | list -%}
      {%- if t in nm or nm | select('match', t ~ '_') | list | count > 0 -%}
        {%- set dm.names = dm.names + [device_attr(d, 'name')] -%}
        {%- for x in device_entities(d) -%}
          {%- set dm.n = dm.n + 1 -%}
          {%- if states(x) not in ['unavailable', 'unknown'] -%}
            {%- set dm.live = dm.live + 1 -%}
          {%- endif -%}
        {%- endfor -%}
      {%- endif -%}
    {%- endfor -%}
    {%- set ns.rows = ns.rows + [{'id': 'device:' ~ t, 'device': true,
          'names': dm.names, 'entities': dm.n, 'live': dm.live}] -%}
  {%- endfor -%}
{%- endif -%}
{{ ns.rows | to_json }}
"""


def _render(ids, timeout=15):
    """Facts for every id. A glob stem (ending in "_") gets a row listing its
    unavailable/unknown members, and each member gets a row of its own. A
    "device:<token>" id gets the ESPHome devices it names and their live
    entity counts (check 11)."""
    url = os.environ.get("HA_URL", "http://home-assistant.home:8123").rstrip("/")
    token = os.environ["HA_TOKEN"]
    devtokens = [i[len(_DEVICE):] for i in ids if i.startswith(_DEVICE)]
    ids = [i for i in ids if not i.startswith(_DEVICE)]
    variables = {"ids": [i for i in ids if not i.endswith("_")],
                 "stems": [i for i in ids if i.endswith("_")],
                 "devtokens": devtokens,
                 "stem_limit": STEM_LIMIT}
    req = urllib.request.Request(
        url + "/api/template",
        data=json.dumps({"template": _TEMPLATE,
                         "variables": variables}).encode(),
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _fetch_history(ids, start, end, timeout=15):
    """Recorder rows for `ids` between start and end, one list per entity
    (oldest first), from GET /api/history/period."""
    url = os.environ.get("HA_URL", "http://home-assistant.home:8123").rstrip("/")
    query = urllib.parse.urlencode({
        "filter_entity_id": ",".join(ids), "end_time": end.isoformat(),
        "minimal_response": "", "no_attributes": "",
        "significant_changes_only": ""})
    req = urllib.request.Request(
        url + "/api/history/period/" + urllib.parse.quote(start.isoformat())
        + "?" + query,
        headers={"Authorization": "Bearer " + os.environ["HA_TOKEN"]})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _down_starts(history, window_start):
    """{entity_id: (iso start, bounded)} for each entity's current bad-state
    run: the first bad row after its last normal row. bounded=True when every
    row in the window is bad, so the outage began before window_start."""
    out = {}
    for rows in history or []:
        if not rows or not rows[0].get("entity_id"):
            continue
        start = None
        for r in reversed(rows):
            if r.get("state") not in BAD_STATES:
                break
            start = r.get("last_changed")
        else:
            out[rows[0]["entity_id"]] = (window_start.isoformat(), True)
            continue
        if start:
            out[rows[0]["entity_id"]] = (start, False)
    return out


def _fmt_duration(seconds):
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return "%dd %dh" % (days, hours)
    if hours:
        return "%dh %02dm" % (hours, mins)
    return "%dm" % mins


def _down_start(fact):
    """When the outage began: the recorder's answer when verify() could read
    it, else last_changed (which an HA restart resets)."""
    return datetime.datetime.fromisoformat(
        fact.get("down_since") or fact["last_changed"])


def _down_seconds(fact, now):
    return (now - _down_start(fact)).total_seconds()


def _verified_since(fact, now):
    changed = _down_start(fact)
    local = changed.astimezone(TZ)
    before = fact.get("down_bounded")
    return "%s since %s%s ET (%s%s)" % (
        fact["state"], "before " if before else "",
        local.strftime("%Y-%m-%d %H:%M"), ">" if before else "",
        _fmt_duration((now - changed).total_seconds()))


def _stale(fact, now):
    """A leftover rather than an outage: down >= STALE_SECONDS, or only
    restored from the registry (its integration no longer provides it)."""
    return fact.get("restored") or _down_seconds(fact, now) >= STALE_SECONDS


def _stem_members(named, facts):
    """Facts for the unavailable entities behind the glob stems in `named`,
    and whether every stem was fully expanded."""
    members, complete = [], True
    for e in named:
        row = facts.get(e, {})
        if not row.get("stem"):
            continue
        complete = complete and not row.get("truncated")
        members += [facts[m] for m in row.get("members", [])
                    if facts.get(m, {}).get("exists")]
    return members, complete


def _known_noise(entity_id):
    return entity_id.startswith(_KNOWN_NOISE_PREFIXES)


def _num(state):
    """A numeric state as float; NaN (fails every comparison) when it isn't."""
    try:
        return float(state)
    except (TypeError, ValueError):
        return float("nan")


def _expected_down(entity_id, facts):
    if entity_id.startswith(_EXPECTED_PREFIXES):
        return True
    cond = _EXPECTED_WHEN.get(entity_id)
    if not cond:
        return False
    state = facts.get(cond[0], {}).get("state")
    return cond[1](state) if callable(cond[1]) else state == cond[1]


def _mark_unverified(chunk, facts):
    """Append _UNVERIFIED after every entity_id HA does not know (idempotent).
    Known-noise ids and glob stems ("sensor.pool_controller_*") are left alone."""
    def sub(m):
        eid = m.group(1)
        rest = chunk[m.end():m.end() + len(_UNVERIFIED)]
        if (eid.endswith("_") or _known_noise(eid) or rest == _UNVERIFIED
                or facts.get(eid, {}).get("exists", True)):
            return m.group(0)
        return m.group(0) + _UNVERIFIED
    return _ENTITY.sub(sub, chunk)


def _strip_dismissals(chunk, facts):
    """Remove dismissal sentences from a chunk that is not backed by the
    known-noise allowlist and append a visible flag. Returns the new chunk, or
    the chunk unchanged when no dismissal applies."""
    prose = _ENTITY.sub("", chunk)
    if not _DISMISSAL.search(prose):
        return chunk
    named = list(dict.fromkeys(_ENTITY.findall(chunk)))
    if named:
        unbacked = [e for e in named if not _known_noise(e)]
    else:
        unbacked = [] if _KNOWN_NOISE_WORDS.search(chunk) else ["(no entity named)"]
    if not unbacked:
        return chunk
    out = []
    for line in chunk.split("\n"):
        parts = _SENT_SPLIT.split(line)
        kept = [p for p in parts if not _DISMISSAL.search(_ENTITY.sub("", p))]
        out.append(" ".join(kept))
    stripped = "\n".join(l for l in out if l.strip())
    flag = ("[unverified dismissal removed: %s not on the known-noise list -- "
            "treat as a real problem and check it]" % ", ".join(unbacked[:3]))
    return stripped.rstrip() + " " + flag


def _acknowledged_entities():
    """The operator-acknowledged entity_ids or fnmatch globs from
    HA_VERIFY_ACKNOWLEDGED_ENTITIES (comma-separated, case-insensitive). Empty
    set when unset."""
    raw = os.environ.get("HA_VERIFY_ACKNOWLEDGED_ENTITIES", "")
    return frozenset(e.strip().lower() for e in raw.split(",") if e.strip())


def _drop_acknowledged(body, log=None):
    """Drop every chunk whose named entity_ids are ALL acknowledged. Returns the
    body unchanged when nothing matched (byte-for-byte), else the remaining
    chunks joined (possibly empty -- the caller's send-gate then goes silent
    exactly as for an ALL CLEAR)."""
    ack = _acknowledged_entities()
    if not ack:
        return body
    kept, dropped = [], False
    for chunk in longhorn_verify._split_chunks(body):
        named = set(_ENTITY.findall(chunk))
        if named and all(any(fnmatch.fnmatchcase(e, p) for p in ack)
                         for e in named):
            dropped = True
            if log:
                log("ha-verify: dropped chunk -- acknowledged-known entity %s"
                    % ", ".join(sorted(named)))
            continue
        kept.append(chunk)
    return "\n\n".join(kept).rstrip() if dropped else body


def _device_tokens(chunk):
    """[(token, backticked)] for the device-name slugs in a down-claim chunk
    that mentions ESPHome, underscore-normalized like HA's slugify. Entity ids
    are removed first; a slug needs a letter ("2026-12-31" is not a name).
    Empty when the chunk makes no down claim or doesn't mention ESPHome."""
    prose = _ENTITY.sub("", chunk).lower()
    if not (_ESPHOME.search(prose) and _DOWN_CLAIM.search(prose)):
        return []
    ticked = {t.replace("-", "_") for t in _TICKED_SLUG.findall(prose)}
    out = {}
    for t in _BARE_SLUG.findall(prose):
        t = t.replace("-", "_")
        if re.search(r"[a-z]", t):
            out[t] = t in ticked
    return sorted(out.items())[:DEVICE_TOKEN_LIMIT]


def _connected_devices(chunk, facts):
    """Check 11: the connected ESPHome devices a chunk's "offline" claim is
    about, or None when the claim can't be disproved (nothing resolved, a
    backticked name unresolved, or a resolved device with no live entity)."""
    tokens = _device_tokens(chunk)
    rows = {t: facts.get(_DEVICE + t) for t, _ in tokens}
    if any(not (rows[t] or {}).get("names") for t, ticked in tokens if ticked):
        return None
    resolved = [r for r in rows.values() if r and r.get("names")]
    if not resolved or any(r.get("live", 0) <= 0 for r in resolved):
        return None
    return resolved


def _check_chunk(chunk, facts, now):
    """Return (new_chunk_or_None, reason). None = drop the chunk."""
    reasons = []
    work = _mark_unverified(chunk, facts)
    if work != chunk:
        reasons.append("unknown entity_id marked unverified")

    named = [e for e in dict.fromkeys(_ENTITY.findall(work))]
    known = [facts[e] for e in named if facts.get(e, {}).get("exists")]
    members, stems_complete = _stem_members(named, facts)

    if named and all(_expected_down(e, facts) for e in named):
        return None, "names only entities that are expected down by design"

    if not known and not members:
        devices = _connected_devices(work, facts)
        if devices:
            return None, ("down claim for ESPHome device %s, but HA's API "
                          "connection is up (%d live entities)" % (
                              ", ".join(sorted({n for d in devices
                                                for n in d["names"]})),
                              min(d["live"] for d in devices)))

    if known or members:
        prose = _ENTITY.sub("", work)  # "battery" inside an entity_id is not a claim
        if _BATTERY_CLAIM.search(prose):
            devs = [f for f in known if f["has_device"]]
            if devs and not any(f["battery_ok"] for f in devs):
                return None, "battery claim, no device has a working battery sensor"
            levels = [f.get("battery_min") for f in devs]
            if (devs and not _DOWN_CLAIM.search(prose)
                    and all(l is not None and l >= BATTERY_OK_PCT for l in levels)):
                return None, ("battery claim, device battery level reads %d%%"
                              % min(levels))

        if _DOWN_CLAIM.search(prose):
            pool = known + [m for m in members if m not in known]
            if all(f["state"] not in BAD_STATES for f in pool):
                return None, "down claim, every named entity reports a normal state"
            bad = [f for f in pool if f["state"] in BAD_STATES]
            device_up = bad and all(f.get("live_siblings", 0) > 0 for f in bad)
            if (device_up and stems_complete
                    and all(_stale(f, now) for f in bad)):
                return None, ("down claim, every unavailable entity is a stale "
                              "leftover (>=24h or restored) on a device that "
                              "still reports")
            first = pool[0]
            if first["state"] in BAD_STATES:
                stripped = _EMPTY_PAREN.sub("", _APPROX_DUR.sub(
                    "", _PAREN_DUR.sub("", _SINCE.sub("", work))))
                tag = "[verified: %s %s]" % (first["id"],
                                             _verified_since(first, now))
                lines = stripped.split("\n")
                lines[0] = lines[0].rstrip() + " " + tag
                new = "\n".join(lines)
                if new != work:
                    work = new
                    reasons.append("duration replaced from %s %s" % (
                        first["id"], "recorder history"
                        if first.get("down_since") else "last_changed"))
            if device_up and _DEVICE_UP not in work:
                lines = work.split("\n")
                lines[0] = lines[0].rstrip() + (
                    " %s (%d live sibling entities) -- the device is up, only "
                    "the named entities are unavailable]"
                    % (_DEVICE_UP, min(f["live_siblings"] for f in bad)))
                work = "\n".join(lines)
                reasons.append("device still up, live sibling entities")

    after = _strip_dismissals(work, facts)
    if after != work:
        work = after
        reasons.append("dismissal not backed by known-noise list removed")

    if work == chunk:
        return chunk, None
    return work, "; ".join(reasons)


def _lookup_ids(text):
    ids = set(_ENTITY.findall(text))
    ids |= {_EXPECTED_WHEN[e][0] for e in ids if e in _EXPECTED_WHEN}
    for chunk in longhorn_verify._split_chunks(text):
        ids |= {_DEVICE + t for t, _ in _device_tokens(chunk)}
    return sorted(ids)


def recheck_verdict(text, since, render=None):
    """Deterministic re-check of one finding against live HA state: "present",
    "cleared", or None when HA can't tell (no known entity, no token, any
    error) and the agent is asked instead. `since` is when the sweep ran."""
    try:
        named = list(dict.fromkeys(_ENTITY.findall(text or "")))
        tokens = [_DEVICE + t for t, _ in _device_tokens(text or "")]
        if not named and not tokens:
            return None
        if render is None:
            if not os.environ.get("HA_TOKEN"):
                return None
            render = _render
        facts = {r["id"]: r for r in render(named + tokens)}
        known = [facts[e] for e in named if facts.get(e, {}).get("exists")]
        if not known:
            # Check 11: an "ESPHome device offline" item whose device is
            # connected in HA has cleared (or never was down).
            return "cleared" if _connected_devices(text, facts) else None
        if _DOWN_CLAIM.search(_ENTITY.sub("", text)):
            if any(f["state"] in BAD_STATES for f in known):
                return "present"
            return "cleared"
        if all(datetime.datetime.fromisoformat(f["last_changed"]) < since
               for f in known):
            return "present"   # nothing the sweep saw has changed since
        return None
    except Exception:  # noqa: BLE001 -- unknown, let the agent answer
        return None


def verify(body, log=None, render=None, now=None, history=None):
    """Apply the HA backstops. On ANY failure the body is returned UNCHANGED.
    `history(ids, start, end)` reads the recorder; it defaults to the live API
    only when `render` does too."""
    try:
        body = _drop_acknowledged(body, log=log)
        ids = _lookup_ids(body)
        if ids:
            if render is None:
                if not os.environ.get("HA_TOKEN"):
                    return body
                render = _render
                history = history or _fetch_history
            rows = render(ids)
        else:
            rows = []  # no entity to look up; the dismissal check is still local
        facts = {r["id"]: r for r in rows}
        now = now or datetime.datetime.now(datetime.timezone.utc)
        down = sorted(e for e, f in facts.items()
                      if f.get("exists") and f.get("state") in BAD_STATES)
        if down and history:
            window = now - datetime.timedelta(days=HISTORY_DAYS)
            try:
                starts = _down_starts(history(down, window, now), window)
            except Exception as e:  # noqa: BLE001 -- fall back to last_changed
                starts = None
                if log:
                    log("ha-verify: recorder history unavailable (%s); "
                        "durations from last_changed" % e)
            missing = [e for e in down if starts is not None and e not in starts]
            if missing and log:
                log("ha-verify: recorder history has no rows for %s; "
                    "durations from last_changed" % ", ".join(missing))
            starts = starts or {}
            for eid, (start, bounded) in starts.items():
                if eid in facts:
                    facts[eid]["down_since"] = start
                    facts[eid]["down_bounded"] = bounded
        kept, changed = [], False
        for chunk in longhorn_verify._split_chunks(body):
            new, reason = _check_chunk(chunk, facts, now)
            if reason and log:
                log("ha-verify: %s -- %s" % (
                    "dropped chunk" if new is None else "rewrote chunk", reason))
            if new is None:
                changed = True
                continue
            changed = changed or new != chunk
            kept.append(new)
        if not changed:
            return body
        return "\n\n".join(kept).rstrip()
    except Exception as e:  # noqa: BLE001 -- a verify failure must not bury a finding
        if log:
            log("ha-verify: failed (%s) -- passing body through unchanged" % e)
        return body
