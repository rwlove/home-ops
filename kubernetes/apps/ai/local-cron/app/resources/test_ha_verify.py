"""Tests for ha_verify.py -- run: python3 -m unittest test_ha_verify
(from this directory; stdlib only, also collected by pytest). NOT shipped in the
local-cron ConfigMap. Fixtures are built from the 2026-11-27 smart-home triage
email."""
import datetime
import os
import unittest
from unittest import mock

import ha_verify

NOW = datetime.datetime(2026, 11, 27, 11, 16, tzinfo=datetime.timezone.utc)  # 06:16 ET
TREE_SW = "switch.foyer_christmas_tree_foyer_christmas_tree_switch"
TREE_W = "sensor.foyer_christmas_tree_foyer_christmas_tree_electric_w_value"
BAD_KITCHEN = ("sensor.kitchen_door_outside_kitchen_door_notification_power_"
               "maintenance_status")
GOOD_KITCHEN = ("sensor.kitchen_door_outside_kitchen_door_notification_power_"
                "management_battery_maintenance_status")

# 2026-11-27 03:13 ET == 08:13 UTC
DOWN_SINCE = "2026-11-27T08:13:32+00:00"


def _row(eid, state="unavailable", exists=True, changed=DOWN_SINCE,
         battery_ok=False, live_siblings=0):
    if not exists:
        return {"id": eid, "exists": False}
    return {"id": eid, "exists": True, "state": state, "last_changed": changed,
            "has_device": True, "battery_any": False, "battery_ok": battery_ok,
            "live_siblings": live_siblings}


def _renderer(*rows):
    table = {r["id"]: r for r in rows}

    def render(ids):
        rows = [table.get(i, _row(i, exists=False)) for i in ids]
        # Like _TEMPLATE: a stem row's members get rows of their own.
        return rows + [table[m] for r in rows for m in r.get("members", [])
                       if m in table]
    return render


TREE_FINDING = (
    "PROBLEM: Foyer Christmas Tree Z-Wave entities (%s, %s) all unavailable "
    "since 2026-11-27 03:13 ET -- power monitoring + switch went dark together. "
    "Seasonal device being taken down post-holiday; not a fault. "
    "No action needed." % (TREE_SW, TREE_W))


class DismissalCheck(unittest.TestCase):
    def test_tree_outage_is_not_dismissed(self):
        out = ha_verify.verify(
            TREE_FINDING, render=_renderer(_row(TREE_SW), _row(TREE_W)), now=NOW)
        low = out.lower()
        for phrase in ("seasonal", "post-holiday", "taken down", "not a fault",
                       "no action needed"):
            self.assertNotIn(phrase, low)
        self.assertIn("[unverified dismissal removed", out)
        self.assertIn(TREE_SW, out)          # the finding itself survives
        self.assertIn("went dark together", out)
        self.assertIn("[verified: %s unavailable since 2026-11-27 03:13 ET" % TREE_SW,
                      out)

    def test_expected_down_entity_is_dropped(self):
        # 2026-12-11: the winterized pool probe was mailed as "still present".
        body = ("PROBLEM: sensor.pool_controller_water_temperature unavailable; "
                "winterized, expected unavailable until spring. No action needed.")
        out = ha_verify.verify(
            body,
            render=_renderer(_row("sensor.pool_controller_water_temperature")),
            now=NOW)
        self.assertEqual(out.strip(), "")

    def test_switched_kitchen_sink_is_dropped(self):
        body = ("light.kitchen_sink unavailable since 2026-11-27 16:54 ET; the "
                "wall switch is off, by design. Not a fault.")
        out = ha_verify.verify(
            body, render=_renderer(_row("light.kitchen_sink")), now=NOW)
        self.assertEqual(out.strip(), "")

    def test_pool_probe_battery_is_dropped(self):
        body = ("- sensor.weather_station_temperature_2 and "
                "binary_sensor.weather_station_battery_2 are unavailable.")
        out = ha_verify.verify(body, render=_renderer(
            _row("sensor.weather_station_temperature_2"),
            _row("binary_sensor.weather_station_battery_2")), now=NOW)
        self.assertEqual(out.strip(), "")

    def test_openplantbook_dropped_only_while_upload_disabled(self):
        body = ("- binary_sensor.openplantbook_upload_problem is unavailable, "
                "but by design.")
        prob = _row("binary_sensor.openplantbook_upload_problem")
        off = _row("sensor.openplantbook_upload_status", state="disabled")
        out = ha_verify.verify(body, render=_renderer(prob, off), now=NOW)
        self.assertEqual(out.strip(), "")
        on = _row("sensor.openplantbook_upload_status", state="enabled")
        out = ha_verify.verify(body, render=_renderer(prob, on), now=NOW)
        self.assertIn("openplantbook_upload_problem", out)

    def test_well_cycle_ratio_dropped_only_before_fifth_start(self):
        # 2026-12-15: mailed at 06:19 as "sensor source stopped reporting"
        # with 3 pump starts so far; the ratio is gated until the 5th.
        body = ("- sensor.well_water_per_pump_cycle: unavailable since 00:00 "
                "ET. Check well pump operation and sensor wiring.")
        ratio = _row("sensor.well_water_per_pump_cycle")
        for starts, mailed in (("3", False), ("5", True), ("unavailable", True)):
            cycles = _row("sensor.well_pump_cycles_today", state=starts)
            out = ha_verify.verify(
                body, render=_renderer(ratio, cycles), now=NOW)
            self.assertEqual("well_water_per_pump_cycle" in out, mailed, starts)

    def test_known_flaky_keeps_its_dismissal(self):
        # Propane is reportable under conditions only the agent checks: never
        # dropped, only its dismissal is protected.
        body = ("- sensor.propane_percentage unavailable; drops out of BLE range, "
                "expected unavailable.")
        out = ha_verify.verify(
            body, render=_renderer(_row("sensor.propane_percentage")), now=NOW)
        self.assertIn("expected unavailable.", out)
        self.assertNotIn("unverified", out)

    def test_mixed_allowlisted_and_real_entity_is_flagged(self):
        body = ("PROBLEM: sensor.pool_controller_ph and %s are unavailable. "
                "Seasonal, not a fault." % TREE_SW)
        out = ha_verify.verify(
            body, render=_renderer(_row("sensor.pool_controller_ph"),
                                   _row(TREE_SW)), now=NOW)
        self.assertIn("[unverified dismissal removed", out)
        self.assertNotIn("Seasonal", out)

    def test_entityless_dismissal_is_flagged(self):
        body = "PROBLEM: the holiday lights are offline. Seasonal, no action needed."
        out = ha_verify.verify(body, render=_renderer(), now=NOW)
        self.assertIn("[unverified dismissal removed", out)
        self.assertNotIn("no action needed", out.lower())

    def test_entityless_known_noise_is_left_alone(self):
        body = "PROBLEM: the propane monitor is offline. Expected unavailable."
        self.assertEqual(ha_verify.verify(body, render=_renderer(), now=NOW), body)

    def test_plain_finding_without_dismissal_untouched(self):
        body = "PROBLEM: %s unavailable since 2026-11-27 03:13 ET." % TREE_SW
        out = ha_verify.verify(body, render=_renderer(_row(TREE_SW)), now=NOW)
        self.assertNotIn("dismissal", out)

    def test_sustained_voice_pe_mirror_outage_is_not_dismissed(self):
        # #14839 is fixed, so a mirror down for hours is a regression, not noise.
        mirror = "media_player.home_assistant_voice_091f98_hass_voice_2"
        body = ("PROBLEM: %s unavailable since 2026-11-27 03:13 ET. Known Voice PE "
                "Sendspin mirror behaviour, expected unavailable. No action needed."
                % mirror)
        out = ha_verify.verify(body, render=_renderer(_row(mirror)), now=NOW)
        self.assertIn("[unverified dismissal removed", out)
        self.assertNotIn("no action needed", out.lower())

    def test_entityless_voice_pe_dismissal_is_flagged(self):
        body = "PROBLEM: the Voice PE music assistant mirrors are offline. Expected unavailable."
        out = ha_verify.verify(body, render=_renderer(), now=NOW)
        self.assertIn("[unverified dismissal removed", out)


class EntityIdCheck(unittest.TestCase):
    BODY = ("PROBLEM: Kitchen Door Deadbolt battery 23%% -- %s reads 'Replace "
            "battery soon'; see %s." % (BAD_KITCHEN, GOOD_KITCHEN))

    def test_hallucinated_id_marked_real_id_untouched(self):
        out = ha_verify.verify(
            self.BODY,
            render=_renderer(_row(BAD_KITCHEN, exists=False),
                             _row(GOOD_KITCHEN, state="Replace battery soon",
                                  battery_ok=True)),
            now=NOW)
        self.assertIn(BAD_KITCHEN + " [unverified entity]", out)
        self.assertNotIn(GOOD_KITCHEN + " [unverified entity]", out)

    def test_idempotent(self):
        render = _renderer(_row(BAD_KITCHEN, exists=False),
                           _row(GOOD_KITCHEN, state="ok", battery_ok=True))
        once = ha_verify.verify(self.BODY, render=render, now=NOW)
        twice = ha_verify.verify(once, render=render, now=NOW)
        self.assertEqual(once.count("[unverified entity]"), 1)
        self.assertEqual(once, twice)

    def test_known_noise_and_glob_stems_not_marked(self):
        body = ("PROBLEM: sensor.pool_controller_x and `sensor.pool_controller_*` "
                "and binary_sensor.openplantbook_upload_problem unavailable.")
        out = ha_verify.verify(body, render=_renderer(
            _row("sensor.pool_controller_x", exists=False),
            _row("binary_sensor.openplantbook_upload_problem", exists=False)),
            now=NOW)
        self.assertNotIn("unverified entity", out)


class ModelDurationStripped(unittest.TestCase):
    # 2026-12-15: "~29h since Dec 13 06:17 ET" survived next to the verified
    # ">7d" tag; only ISO dates were stripped.
    LAMP = "light.family_room_tall_lamp"

    def _out(self, body, eid):
        return ha_verify.verify(body, render=_renderer(_row(eid)), now=NOW)

    def test_month_name_date_and_leading_estimate_removed(self):
        body = ("- %s (Zigbee2MQTT Philips Hue): real down, unavailable ~29h "
                "since Dec 13 06:17 ET. zigbee2mqtt pod + EMQX healthy." % self.LAMP)
        out = self._out(body, self.LAMP)
        self.assertNotIn("29h", out)
        self.assertNotIn("Dec 13", out)
        self.assertIn("unavailable. zigbee2mqtt pod + EMQX healthy.", out)
        self.assertIn("[verified: %s unavailable since 2026-11-27 03:13 ET"
                      % self.LAMP, out)

    def test_bare_clock_time_removed(self):
        body = "- %s: unavailable 11h since 00:00 ET (last value 1.9 gal)." % TREE_SW
        out = self._out(body, TREE_SW)
        self.assertNotIn("11h", out)
        self.assertNotIn("00:00", out)
        self.assertIn("unavailable (last value 1.9 gal).", out)

    def test_marked_estimate_removed_plain_window_kept(self):
        body = ("- %s offline for about 3 days; no numeric reading in the "
                "last 48h." % TREE_SW)
        out = self._out(body, TREE_SW)
        self.assertNotIn("about 3 days", out)
        self.assertIn("in the last 48h", out)


class BatteryLevelCheck(unittest.TestCase):
    # 2026-12-11: the kitchen door lock's latched "Replace battery soon"
    # maintenance status was mailed three days after a swap (battery 100%).
    BODY = ("- %s reads \"Replace battery soon\"; propose replacing the "
            "battery." % GOOD_KITCHEN)

    def _out(self, level):
        row = _row(GOOD_KITCHEN, state="Replace battery soon", battery_ok=True)
        row["battery_min"] = level
        return ha_verify.verify(self.BODY, render=_renderer(row), now=NOW)

    def test_high_battery_level_drops_chunk(self):
        self.assertEqual(self._out(100.0).strip(), "")

    def test_low_battery_level_kept(self):
        self.assertIn(GOOD_KITCHEN, self._out(21.0))

    def test_unknown_level_kept(self):
        self.assertIn(GOOD_KITCHEN, self._out(None))

    def test_down_claim_is_not_a_battery_drop(self):
        row = _row(TREE_SW, battery_ok=True)
        row["battery_min"] = 100.0
        body = "- %s is unavailable; check its battery." % TREE_SW
        out = ha_verify.verify(body, render=_renderer(row), now=NOW)
        self.assertIn(TREE_SW, out)


class Formatting(unittest.TestCase):
    def test_image_entities_are_recognised(self):
        img = "image.demo_floor_map_custom"
        out = ha_verify.verify("- %s is unavailable." % img,
                               render=_renderer(_row(img, exists=False)), now=NOW)
        self.assertIn(img + " [unverified entity]", out)

    def test_dismissal_flag_is_inline(self):
        body = "- %s unavailable. Seasonal, not a fault." % TREE_SW
        out = ha_verify.verify(body, render=_renderer(_row(TREE_SW)), now=NOW)
        self.assertIn("[unverified dismissal removed", out)
        self.assertEqual(len(out.strip().splitlines()), 1)


class RecheckVerdict(unittest.TestCase):
    SWEEP = datetime.datetime(2026, 11, 27, 11, 0, tzinfo=datetime.timezone.utc)

    def test_still_down_is_present(self):
        v = ha_verify.recheck_verdict("- %s is unavailable." % TREE_SW, self.SWEEP,
                                      render=_renderer(_row(TREE_SW)))
        self.assertEqual(v, "present")

    def test_recovered_down_claim_is_cleared(self):
        v = ha_verify.recheck_verdict(
            "- %s is unavailable." % TREE_SW, self.SWEEP,
            render=_renderer(_row(TREE_SW, state="on",
                                  changed="2026-11-27T11:05:00+00:00")))
        self.assertEqual(v, "cleared")

    def test_unchanged_non_down_claim_is_present(self):
        v = ha_verify.recheck_verdict(
            "- %s reads Replace battery soon." % GOOD_KITCHEN, self.SWEEP,
            render=_renderer(_row(GOOD_KITCHEN, state="Replace battery soon")))
        self.assertEqual(v, "present")

    def test_changed_non_down_claim_asks_agent(self):
        v = ha_verify.recheck_verdict(
            "- %s reads Replace battery soon." % GOOD_KITCHEN, self.SWEEP,
            render=_renderer(_row(GOOD_KITCHEN, state="ok",
                                  changed="2026-11-27T11:05:00+00:00")))
        self.assertIsNone(v)

    def test_no_entities_or_error_asks_agent(self):
        self.assertIsNone(ha_verify.recheck_verdict("- the hub is slow.", self.SWEEP,
                                                    render=_renderer()))

        def boom(ids):
            raise RuntimeError("ha down")
        self.assertIsNone(ha_verify.recheck_verdict("- %s down" % TREE_SW,
                                                    self.SWEEP, render=boom))


class FullEmail(unittest.TestCase):
    def test_2026_11_27_email(self):
        body = TREE_FINDING + "\n\nPROBLEM: " + EntityIdCheck.BODY[len("PROBLEM: "):]
        out = ha_verify.verify(body, render=_renderer(
            _row(TREE_SW), _row(TREE_W), _row(BAD_KITCHEN, exists=False),
            _row(GOOD_KITCHEN, state="ok", battery_ok=True)), now=NOW)
        self.assertIn("[unverified dismissal removed", out)
        self.assertIn(BAD_KITCHEN + " [unverified entity]", out)


class Email20261211(unittest.TestCase):
    """The 2026-12-11 smart-home email, with the HA rows a live render
    returned that afternoon. The lock battery, the by-design plant sensor and
    the winterized pool probe must go; the dark lamp must stay."""
    LOCK = GOOD_KITCHEN
    PLANT = "binary_sensor.openplantbook_upload_problem"
    LAMP = "light.family_room_tall_lamp"

    def test_replay(self):
        lock = _row(self.LOCK, state="Replace battery soon", battery_ok=True,
                    changed="2026-12-11T14:13:41+00:00")
        lock["battery_min"] = 100.0
        body = "\n".join([
            "PROBLEM:",
            "- %s unavailable since 07:29 ET; check the bulb's power." % self.LAMP,
            "- %s reads \"Replace battery soon\"; replace the battery." % self.LOCK,
            "- %s is unavailable, but by design." % self.PLANT,
            "- sensor.weather_station_temperature_2 and "
            "binary_sensor.weather_station_battery_2 unavailable (winterized pool).",
        ])
        out = ha_verify.verify(body, render=_renderer(
            _row(self.LAMP, changed="2026-12-11T12:29:00+00:00"), lock,
            _row(self.PLANT),
            _row("sensor.openplantbook_upload_status", state="disabled"),
            _row("sensor.weather_station_temperature_2"),
            _row("binary_sensor.weather_station_battery_2")),
            now=datetime.datetime(2026, 12, 11, 17, 30, tzinfo=datetime.timezone.utc))
        self.assertIn(self.LAMP, out)
        for gone in (self.LOCK, self.PLANT, "weather_station"):
            self.assertNotIn(gone, out)


class LiveSiblingCheck(unittest.TestCase):
    # 2026-12-09: beast reported down from leftover Glances NIC/disk entities
    # while 161 other entities on the same device were updating.
    ETH = "sensor.beast_eno1_rx"
    MD = "sensor.beast_md125_disk_read"
    LAMP = "light.family_room_tall_lamp"
    STALE = "2026-11-20T08:00:00+00:00"   # a week before NOW
    BODY = ("PROBLEM: beast is down -- %s and %s are unavailable since "
            "2026-11-20 03:00 ET (~7d)." % (ETH, MD))

    def test_stale_entities_on_live_device_dropped(self):
        out = ha_verify.verify(self.BODY, render=_renderer(
            _row(self.ETH, changed=self.STALE, live_siblings=161),
            _row(self.MD, changed=self.STALE, live_siblings=161)), now=NOW)
        self.assertEqual(out.strip(), "")

    def test_fresh_partial_outage_kept_and_annotated(self):
        out = ha_verify.verify(self.BODY, render=_renderer(
            _row(self.ETH, live_siblings=161),
            _row(self.MD, changed=self.STALE, live_siblings=161)), now=NOW)
        self.assertIn(self.ETH, out)
        self.assertIn("[verified: device still reporting (161 live sibling "
                      "entities)", out)

    def test_annotation_idempotent(self):
        render = _renderer(_row(self.ETH, live_siblings=161),
                           _row(self.MD, live_siblings=161))
        once = ha_verify.verify(self.BODY, render=render, now=NOW)
        twice = ha_verify.verify(once, render=render, now=NOW)
        self.assertEqual(twice.count("device still reporting"), 1)

    def test_dark_device_still_reported(self):
        body = "PROBLEM: %s unavailable since 2026-11-20 03:00 ET." % self.LAMP
        out = ha_verify.verify(body, render=_renderer(
            _row(self.LAMP, changed=self.STALE)), now=NOW)
        self.assertIn(self.LAMP, out)
        self.assertNotIn("device still reporting", out)

    def test_one_dark_entity_keeps_chunk(self):
        body = "PROBLEM: %s and %s are unavailable." % (self.ETH, self.LAMP)
        out = ha_verify.verify(body, render=_renderer(
            _row(self.ETH, changed=self.STALE, live_siblings=161),
            _row(self.LAMP, changed=self.STALE)), now=NOW)
        self.assertIn(self.LAMP, out)
        self.assertNotIn("device still reporting", out)

    def test_old_rows_without_field_unchanged(self):
        row = _row(self.ETH, changed=self.STALE)
        del row["live_siblings"]
        out = ha_verify.verify(self.BODY, render=_renderer(row), now=NOW)
        self.assertIn(self.ETH, out)


class GlobStemCheck(unittest.TestCase):
    # 2026-12-29: "sensor.beast_* disk sensors (restored:true): all unavailable
    # since HA restart" -- Glances leftovers for device names beast's 12-16
    # reboot renamed away. The stem named no full entity_id, so the
    # live-sibling check never ran.
    STEM = "sensor.beast_"
    A = "sensor.beast_sdd1_disk_read"
    B = "sensor.beast_dm_2_disk_write"
    LAMP = "light.family_room_tall_lamp"
    STALE = "2026-11-20T08:00:00+00:00"
    FRESH = "2026-11-27T10:00:00+00:00"   # 76 min before NOW
    BODY = ("- sensor.beast_* disk sensors (restored:true): all unavailable "
            "since HA restart ~17:02 ET. May recover as node-exporter "
            "reconnects.")

    def _stem(self, *members, truncated=False):
        return {"id": self.STEM, "exists": False, "stem": True,
                "members": list(members), "truncated": truncated}

    def test_stale_stem_members_dropped(self):
        out = ha_verify.verify(self.BODY, render=_renderer(
            self._stem(self.A, self.B),
            _row(self.A, changed=self.STALE, live_siblings=163),
            _row(self.B, changed=self.STALE, live_siblings=163)), now=NOW)
        self.assertEqual(out.strip(), "")

    def test_restored_members_dropped_at_any_age(self):
        a = _row(self.A, changed=self.FRESH, live_siblings=163)
        b = _row(self.B, changed=self.FRESH, live_siblings=163)
        a["restored"] = b["restored"] = True
        out = ha_verify.verify(self.BODY, render=_renderer(
            self._stem(self.A, self.B), a, b), now=NOW)
        self.assertEqual(out.strip(), "")

    def test_fresh_unrestored_members_kept(self):
        out = ha_verify.verify(self.BODY, render=_renderer(
            self._stem(self.A, self.B),
            _row(self.A, changed=self.FRESH, live_siblings=163),
            _row(self.B, changed=self.STALE, live_siblings=163)), now=NOW)
        self.assertIn("sensor.beast_*", out)
        self.assertIn("device still reporting", out)

    def test_truncated_stem_kept(self):
        out = ha_verify.verify(self.BODY, render=_renderer(
            self._stem(self.A, self.B, truncated=True),
            _row(self.A, changed=self.STALE, live_siblings=163),
            _row(self.B, changed=self.STALE, live_siblings=163)), now=NOW)
        self.assertIn("sensor.beast_*", out)

    def test_dark_device_member_kept(self):
        out = ha_verify.verify(self.BODY, render=_renderer(
            self._stem(self.A, self.B),
            _row(self.A, changed=self.STALE, live_siblings=163),
            _row(self.B, changed=self.STALE)), now=NOW)
        self.assertIn("sensor.beast_*", out)
        self.assertNotIn("device still reporting", out)

    def test_restored_without_live_siblings_kept(self):
        row = _row(self.LAMP, changed=self.FRESH)
        row["restored"] = True
        body = "PROBLEM: %s unavailable." % self.LAMP
        out = ha_verify.verify(body, render=_renderer(row), now=NOW)
        self.assertIn(self.LAMP, out)

    def test_stem_with_no_unavailable_members_untouched(self):
        out = ha_verify.verify(self.BODY, render=_renderer(self._stem()),
                               now=NOW)
        self.assertEqual(out, self.BODY)

    def test_stem_plus_real_outage_kept(self):
        body = ("- %s and sensor.beast_* disk sensors unavailable."
                % self.LAMP)
        out = ha_verify.verify(body, render=_renderer(
            self._stem(self.A),
            _row(self.A, changed=self.STALE, live_siblings=163),
            _row(self.LAMP, changed=self.STALE)), now=NOW)
        self.assertIn(self.LAMP, out)


class FailSafe(unittest.TestCase):
    def test_render_error_passes_body_through(self):
        def boom(ids):
            raise RuntimeError("ha down")
        self.assertEqual(ha_verify.verify(TREE_FINDING, render=boom, now=NOW),
                         TREE_FINDING)

    def test_existing_down_claim_drop_still_works(self):
        body = "PROBLEM: %s is unavailable." % TREE_SW
        out = ha_verify.verify(body, render=_renderer(_row(TREE_SW, state="on")),
                               now=NOW)
        self.assertEqual(out.strip(), "")


class RecorderOutageStart(unittest.TestCase):
    # 2026-12-13: an HA restart reset last_changed, so a lamp dark for 36h was
    # "verified" as down 4h 52m. The recorder knows when the outage began.
    LAMP = "light.test_lamp"
    RESTART = "2026-11-27T10:00:00+00:00"   # 1h16m before NOW
    BODY = ("PROBLEM: %s unavailable for ~30 hours (since 2026-11-26 00:00 ET). "
            "Proposal: power-cycle the fixture." % LAMP)

    def _history(self, *rows, calls=None):
        def history(ids, start, end):
            if calls is not None:
                calls.append((ids, start, end))
            return [[dict(rows[0], entity_id=self.LAMP)] + list(rows[1:])]
        return history

    def _verify(self, history):
        return ha_verify.verify(
            self.BODY, render=_renderer(_row(self.LAMP, changed=self.RESTART)),
            now=NOW, history=history)

    def test_outage_start_read_from_recorder(self):
        calls = []
        out = self._verify(self._history(
            {"state": "on", "last_changed": "2026-11-25T12:00:00+00:00"},
            {"state": "unknown", "last_changed": "2026-11-26T05:00:00+00:00"},
            {"state": "unavailable", "last_changed": "2026-11-26T09:00:00+00:00"},
            {"state": "unavailable", "last_changed": self.RESTART}, calls=calls))
        self.assertIn("[verified: %s unavailable since 2026-11-26 00:00 ET (1d 6h)]"
                      % self.LAMP, out)
        self.assertEqual(calls[0][0], [self.LAMP])
        self.assertEqual(calls[0][1], NOW - datetime.timedelta(days=7))

    def test_down_for_whole_window(self):
        out = self._verify(self._history(
            {"state": "unavailable", "last_changed": "2026-11-20T11:16:00+00:00"},
            {"state": "unavailable", "last_changed": self.RESTART}))
        self.assertIn("unavailable since before 2026-11-20 06:16 ET (>7d 0h)]", out)

    def test_history_failure_falls_back_to_last_changed(self):
        def broken(ids, start, end):
            raise OSError("recorder down")
        out = self._verify(broken)
        self.assertIn("unavailable since 2026-11-27 05:00 ET (1h 16m)]", out)

    def test_log_names_the_duration_source(self):
        logs = []
        ha_verify.verify(
            self.BODY, log=logs.append,
            render=_renderer(_row(self.LAMP, changed=self.RESTART)), now=NOW,
            history=self._history(
                {"state": "unavailable", "last_changed": self.RESTART}))
        self.assertTrue(any("from %s recorder history" % self.LAMP in l
                            for l in logs), logs)

    def test_empty_history_is_logged(self):
        # 2026-12-14: an empty reply fell back to last_changed silently, so the
        # log could not tell a working lookup from a quiet failure.
        logs = []
        out = ha_verify.verify(
            self.BODY, log=logs.append,
            render=_renderer(_row(self.LAMP, changed=self.RESTART)), now=NOW,
            history=lambda ids, start, end: [])
        self.assertIn("unavailable since 2026-11-27 05:00 ET (1h 16m)]", out)
        self.assertTrue(any("history has no rows for %s" % self.LAMP in l
                            for l in logs), logs)
        self.assertTrue(any("from %s last_changed" % self.LAMP in l
                            for l in logs), logs)

    def test_no_empty_parens_left(self):
        out = self._verify(None)
        self.assertNotIn("()", out)
        self.assertNotIn("~30 hours (", out)
        self.assertIn("Proposal: power-cycle the fixture.", out)


class AcknowledgedEntities(unittest.TestCase):
    """HA_VERIFY_ACKNOWLEDGED_ENTITIES: chunks naming only acknowledged
    entities are dropped (2026-12-28)."""
    ACK = "camera.reolink_frontdoor, light.wled_bush"
    CAM = "- camera.reolink_frontdoor unavailable since 2026-12-27 08:00 ET."
    WLED = "- light.wled_bush unavailable; WLED unreachable."
    TREE = "- %s unavailable since 2026-11-27 03:13 ET." % TREE_SW

    def setUp(self):
        self._old = os.environ.get("HA_VERIFY_ACKNOWLEDGED_ENTITIES")
        os.environ["HA_VERIFY_ACKNOWLEDGED_ENTITIES"] = self.ACK
        self.logs = []

    def tearDown(self):
        if self._old is None:
            os.environ.pop("HA_VERIFY_ACKNOWLEDGED_ENTITIES", None)
        else:
            os.environ["HA_VERIFY_ACKNOWLEDGED_ENTITIES"] = self._old

    def _verify(self, body):
        return ha_verify.verify(
            body, log=self.logs.append, now=NOW,
            render=_renderer(_row("camera.reolink_frontdoor"),
                             _row("light.wled_bush"), _row(TREE_SW)))

    def test_listed_only_chunk_dropped_and_logged(self):
        out = self._verify("PROBLEM:\n\n%s\n\n%s" % (self.CAM, self.TREE))
        self.assertNotIn("reolink_frontdoor", out)
        self.assertIn(TREE_SW, out)
        self.assertIn("ha-verify: dropped chunk -- acknowledged-known entity "
                      "camera.reolink_frontdoor", self.logs)

    def test_mixed_chunk_kept(self):
        mixed = ("- camera.reolink_frontdoor and %s both unavailable." % TREE_SW)
        out = self._verify("PROBLEM:\n\n" + mixed)
        self.assertIn("camera.reolink_frontdoor", out)
        self.assertIn(TREE_SW, out)
        self.assertFalse([l for l in self.logs if "acknowledged" in l])

    def test_empty_list_is_noop(self):
        os.environ["HA_VERIFY_ACKNOWLEDGED_ENTITIES"] = ""
        body = "PROBLEM:\n\n%s\n\n%s" % (self.CAM, self.WLED)
        out = ha_verify.verify(body, log=self.logs.append, now=NOW,
                               render=_renderer())
        self.assertIn("reolink_frontdoor", out)
        self.assertIn("wled_bush", out)
        self.assertFalse([l for l in self.logs if "acknowledged" in l])

    def test_all_dropped_is_silent(self):
        out = self._verify("PROBLEM:\n\n%s\n\n%s" % (self.CAM, self.WLED))
        self.assertNotIn("reolink_frontdoor", out)
        self.assertNotIn("wled_bush", out)
        # Same send-gate path as an ALL CLEAR: nothing actionable left.
        for k in ("AGENT_URL", "AGENT", "AGENT_NAME", "TITLE", "PROMPT"):
            os.environ.setdefault(k, "test")  # triage_run reads these at import
        import triage_run
        self.assertTrue(triage_run.is_empty_finding(out))
        # And through the real gate (HA unreachable: filter still applies).
        with mock.patch.dict(os.environ, {"HA_VERIFY": "true"}):
            os.environ.pop("HA_TOKEN", None)
            gated = triage_run.gate_body(
                "PROBLEM:\n\n%s\n\n%s" % (self.CAM, self.WLED))
        self.assertTrue(triage_run.is_empty_finding(gated))

    def test_all_dropped_single_chunk_is_empty(self):
        out = self._verify("PROBLEM: " + self.CAM)
        self.assertEqual(out.strip(), "")

    def test_works_without_ha_token(self):
        os.environ.pop("HA_TOKEN", None)
        out = ha_verify.verify("PROBLEM:\n\n%s\n\n%s" % (self.WLED, self.TREE),
                               log=self.logs.append)
        self.assertNotIn("wled_bush", out)
        self.assertIn(TREE_SW, out)

    def test_exact_match_only(self):
        out = self._verify("PROBLEM:\n\n- light.wled_bush_2 unavailable.")
        self.assertIn("light.wled_bush_2", out)

    def test_glob_covers_whole_device(self):
        # 2027-01-01 06:38 email: 34 wled-bush entities in one chunk; only
        # light.wled_bush was listed, so the chunk was mailed.
        os.environ["HA_VERIFY_ACKNOWLEDGED_ENTITIES"] = "*wled_bush*"
        wled = ("- WLED Bush (device wled-bush) is completely unavailable -- all "
                "34 entities (light.wled_bush, light.outside_wled_bush_main, "
                "light.outside_wled_bush_segment_1, sensor.wled_bush_ip, "
                "update.wled_bush_firmware, etc.) went down.")
        out = self._verify("PROBLEM:\n\n%s\n\n%s" % (wled, self.TREE))
        self.assertNotIn("wled_bush", out)
        self.assertIn(TREE_SW, out)

    def test_glob_does_not_overreach(self):
        os.environ["HA_VERIFY_ACKNOWLEDGED_ENTITIES"] = (
            "*.shed_door_outside_shed_door_*")
        amcrest = "- sensor.amcrest_garage_shed_door_classification unavailable."
        out = self._verify("PROBLEM:\n\n" + amcrest)
        self.assertIn("amcrest_garage_shed_door", out)

    def test_deployed_list_covers_2027_01_01_emails(self):
        # The value shipped on cronjob-smart-home-triage.yaml.
        import re
        cj = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                          "cronjob-smart-home-triage.yaml")
        m = re.search(r"HA_VERIFY_ACKNOWLEDGED_ENTITIES\n\s+value: \"([^\"]+)\"",
                      open(cj).read())
        os.environ["HA_VERIFY_ACKNOWLEDGED_ENTITIES"] = m.group(1)
        chunks = [
            "- Zigbee2MQTT light.family_room_tall_lamp and "
            "light.living_room_fat_lamp unavailable.",
            "- Shed door sensor binary_sensor.shed_door_outside_shed_door_"
            "opening_state has been unknown; check battery.",
            "- sensor.outside_shed_door_outside_shed_door_battery_level_2 low.",
            "- switch.outside_pool_light_outside_pool_light_switch unavailable.",
            "- light.outside_wled_bush_main and sensor.wled_bush_ip unavailable.",
            self.CAM,
        ]
        out = self._verify("PROBLEM:\n\n" + "\n\n".join(chunks + [self.TREE]))
        kept = [c for c in out.split("\n\n") if c.startswith("- ")]
        self.assertEqual(len(kept), 1)
        self.assertTrue(kept[0].startswith("- " + TREE_SW))


class EsphomeDeviceOffline(unittest.TestCase):
    """Check 11: an ESPHome-dashboard "offline" claim for a device HA's API
    still reaches (2027-01-01 ratgdo-primary emails)."""
    EMAIL_0035 = ("- ESPHome `ratgdo-primary` (garage door controller) offline "
                  "13.7h. Primary garage door cover/light entities may have "
                  "stale states. Load-bearing. Propose: ping <internal-ip>, "
                  "check physical unit, reboot if responsive.")
    EMAIL_0638 = ("- ratgdo-primary (device `ratgdo-primary`, ESPHome, IP "
                  "<internal-ip>) is offline -- ESPHome dashboard shows `offline` "
                  "since at least 2026-12-31 11:30 ET (~24 hours). This controls "
                  "the Primary Garage Door, a load-bearing device.")
    TREE = "- %s unavailable since 2026-11-27 03:13 ET." % TREE_SW
    UP = {"id": "device:ratgdo_primary", "device": True,
          "names": ["ratgdo-primary 1bb40c"], "entities": 32, "live": 30}

    def setUp(self):
        self.logs = []

    def _verify(self, body, *rows):
        return ha_verify.verify(body, log=self.logs.append, now=NOW,
                                render=_renderer(_row(TREE_SW), *rows))

    def test_connected_device_dropped(self):
        for chunk in (self.EMAIL_0035, self.EMAIL_0638):
            out = self._verify("PROBLEM:\n\n%s\n\n%s" % (chunk, self.TREE),
                               self.UP)
            self.assertNotIn("ratgdo", out)
            self.assertIn(TREE_SW, out)
        self.assertTrue([l for l in self.logs if "ratgdo-primary 1bb40c" in l
                         and "API connection is up" in l])

    def test_disconnected_device_kept(self):
        down = dict(self.UP, live=0)
        out = self._verify("PROBLEM:\n\n" + self.EMAIL_0638, down)
        self.assertIn("ratgdo-primary", out)

    def test_unresolved_backticked_name_kept(self):
        chunk = ("- ESPHome `ratgdo-primary` and `garage-sensor-2` offline.")
        out = self._verify("PROBLEM:\n\n" + chunk, self.UP)
        self.assertIn("garage-sensor-2", out)

    def test_nothing_resolved_kept(self):
        out = self._verify("PROBLEM:\n\n" + self.EMAIL_0638)
        self.assertIn("ratgdo-primary", out)

    def test_requires_esphome_mention(self):
        chunk = "- `ratgdo-primary` offline for 13h."
        self.assertEqual(ha_verify._device_tokens(chunk), [])

    def test_requires_down_claim(self):
        chunk = "- ESPHome `ratgdo-primary` pod connectivity and stale cover state"
        self.assertEqual(ha_verify._device_tokens(chunk), [])

    def test_tokens_normalized(self):
        toks = dict(ha_verify._device_tokens(self.EMAIL_0638))
        self.assertTrue(toks["ratgdo_primary"])     # backticked
        self.assertFalse(toks["internal_ip"])       # bare, ignored if unresolved
        self.assertNotIn("2026_12_31", toks)

    def test_named_entity_uses_entity_check(self):
        # A chunk that names an entity HA knows keeps the existing checks.
        chunk = ("- ESPHome `ratgdo-primary` offline; cover.primary_bay_door "
                 "unavailable.")
        out = self._verify("PROBLEM:\n\n" + chunk, self.UP,
                           _row("cover.primary_bay_door"))
        self.assertIn("cover.primary_bay_door", out)

    def test_recheck_cleared_when_connected(self):
        since = NOW
        self.assertEqual(ha_verify.recheck_verdict(
            self.EMAIL_0638, since, render=_renderer(self.UP)), "cleared")
        self.assertIsNone(ha_verify.recheck_verdict(
            self.EMAIL_0638, since, render=_renderer(dict(self.UP, live=0))))


if __name__ == "__main__":
    unittest.main()
