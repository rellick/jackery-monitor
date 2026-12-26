"""
Battery-state-of-charge automation engine.

A "rule" is: when SOC <op> threshold, turn a Kasa device on or off. Rules
are edge-triggered — the action fires once when the condition transitions
from false to true, NOT on every poll. So a "<20% turn off heater" rule
fires the moment SOC drops below 20%, and won't fire again until SOC has
gone back above 20% and dropped below it again.

Rules persist to /data/automation.json; the schema is the same dict shape
the dashboard uses, so the UI form and the JSON file are 1:1.

Rule schema:
{
  "id":            "8-char hex",
  "name":          "Turn off heater when low",
  "enabled":       true,
  "trigger":       "battery_percent",
  "operator":      "<" | "<=" | "=" | ">=" | ">",
  "value":         20,
  "action":        "off" | "on",
  "kasa_host":     "192.168.1.50",
  "kasa_alias":    "Heater",
  "jackery_device_sn": "ABC123",   # which Jackery device to watch; null = any
  "jackery_device_name": "Explorer 5000 Plus",  # for display only
  "last_fired":    <unix-ts | null>,
  "last_state":    <bool | null>,
  "last_error":    <str | null>,
}
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid

import kasa_client
import wemo_client
from errors import ConfigError

log = logging.getLogger("automation")

RULES_PATH = os.environ.get("JACKERY_RULES_FILE", "/data/automation.json")
EQUALS_TOLERANCE = 0.5   # SOC is noisy; "= 50" matches 49.5..50.5 to avoid flap


VALID_OPERATORS = ("<", "<=", "=", "==", "!=", ">=", ">", "in", "not in")
VALID_ACTIONS = (
    "on", "off", "enable", "disable", "true", "false",
    "schedule", "always_on", "auto", "air_clean", "air_clean_stop",
    "offset", "restore", "absolute", "away", "home",
)
AIRTHINGS_CONDITION_TYPES = (
    "airthings_radon",
    "airthings_radon_lt",
    "airthings_co2",
    "airthings_voc",
    "airthings_humidity",
    "airthings_temp",
)
VALID_TRIGGERS = (
    "battery_percent", "time_of_day", "day_of_week", "weekday",
    "day_of_month", "device_status", "peak_event", "outdoor_temp",
    "occupancy",
    *AIRTHINGS_CONDITION_TYPES,
)
VALID_CONDITION_TYPES = (
    "battery_percent", "time_of_day", "day_of_week",
    "day_of_month", "device_status", "peak_event", "outdoor_temp",
    "occupancy",
    *AIRTHINGS_CONDITION_TYPES,
)
VALID_ACTION_TYPES = (
    "kasa", "jackery_setting", "setting", "daikin_fan",
    "daikin_temp", "midea_dehumidifier", "dehumidifier", "midea",
    "sinope_mode",
)

PEAK_EVENT_VALUE_ALIASES = {
    "active": "active",
    "reduction": "active",
    "in_progress": "active",
    "inprogress": "active",
    "during": "active",
    "pendant": "active",
    "on": "active",
    "preheat": "preheat",
    "pre_heat": "preheat",
    "before": "preheat",
    "avant": "preheat",
    "prechauffage": "preheat",
    "recovery": "recovery",
    "after": "recovery",
    "apres": "recovery",
    "reprise": "recovery",
    "scheduled": "scheduled",
    "announced": "scheduled",
    "programme": "scheduled",
    "planifie": "scheduled",
    "upcoming": "upcoming",
    "a_venir": "upcoming",
    "pending": "upcoming",
    "none": "none",
    "off": "none",
    "inactive": "none",
    "hors_pointe": "none",
    "normal": "none",
}
VALID_PEAK_EVENT_VALUES = ("active", "preheat", "recovery", "scheduled", "upcoming", "none")

OCCUPANCY_VALUE_ALIASES = {
    "home": "home",
    "present": "home",
    "présent": "home",
    "maison": "home",
    "at_home": "home",
    "true": "home",
    "1": "home",
    "away": "away",
    "absent": "away",
    "absente": "away",
    "false": "away",
    "0": "away",
}
VALID_OCCUPANCY_VALUES = ("home", "away")

OCCUPANCY_SOURCE_ALIASES = {
    "auto": "auto",
    "any": "auto",
    "residence": "auto",
    "daikin": "daikin",
    "thermopompe": "daikin",
    "heatpump": "daikin",
    "geofencing": "daikin",
    "sinope": "sinope",
    "sinopé": "sinope",
    "plinthes": "sinope",
    "neviweb": "sinope",
}
VALID_OCCUPANCY_SOURCES = ("auto", "daikin", "sinope")

CONDITION_TYPE_ALIASES = {
    "soc": "battery_percent",
    "battery": "battery_percent",
    "battery_soc": "battery_percent",
    "battery_percent": "battery_percent",
    "time": "time_of_day",
    "time_of_day": "time_of_day",
    "tod": "time_of_day",
    "weekday": "day_of_week",
    "weekdays": "day_of_week",
    "day": "day_of_week",
    "day_of_week": "day_of_week",
    "days": "day_of_week",
    "dom": "day_of_month",
    "day_of_month": "day_of_month",
    "month_day": "day_of_month",
    "mday": "day_of_month",
    "device_status": "device_status",
    "status": "device_status",
    "device_online": "device_status",
    "online_status": "device_status",
    "connection": "device_status",
    "peak_event": "peak_event",
    "hilo_event": "peak_event",
    "defi_hilo": "peak_event",
    "pointe": "peak_event",
    "periode_de_pointe": "peak_event",
    "evenement_de_pointe": "peak_event",
    "radon": "airthings_radon",
    "radon_bq": "airthings_radon",
    "radon_short_term": "airthings_radon",
    "airthings_radon": "airthings_radon",
    "radon_lt": "airthings_radon_lt",
    "radon_long_term": "airthings_radon_lt",
    "airthings_radon_lt": "airthings_radon_lt",
    "co2": "airthings_co2",
    "airthings_co2": "airthings_co2",
    "voc": "airthings_voc",
    "airthings_voc": "airthings_voc",
    "airthings_humidity": "airthings_humidity",
    "airthings_temp": "airthings_temp",
    "outdoor_temp": "outdoor_temp",
    "temp_outdoor": "outdoor_temp",
    "outdoor_temperature": "outdoor_temp",
    "temperature_exterieure": "outdoor_temp",
    "outside_temp": "outdoor_temp",
    "occupancy": "occupancy",
    "occupancy_mode": "occupancy",
    "presence": "occupancy",
    "présence": "occupancy",
    "home_away": "occupancy",
    "present_absent": "occupancy",
}

AIRTHINGS_METRIC_MAP = {
    "airthings_radon": "radon_short_term_bq",
    "airthings_radon_lt": "radon_long_term_bq",
    "airthings_co2": "co2_ppm",
    "airthings_voc": "voc_ppb",
    "airthings_humidity": "humidity_pct",
    "airthings_temp": "temp_c",
}



def _parse_time_of_day(val: str | int | float) -> int:
    """Parse a time-of-day specification into minute-of-day (0..1439).

    Supports:
      - '20:00', '20:30', '8:15', '08:15'
      - '20h00', '20h', '8h30'
      - '8:30 PM', '8:30pm', '8pm', '12:00 AM', '12:00 PM'
      - '20:00:00'
      - integers/floats (treated as minutes from midnight)
    """
    if isinstance(val, (int, float)):
        val_int = int(val)
        if 0 <= val_int < 1440:
            return val_int
        return val_int % 1440

    s = str(val).strip().lower()
    if not s:
        raise AutomationError("Time of day cannot be empty")

    is_pm = "pm" in s
    is_am = "am" in s
    s = s.replace("pm", "").replace("am", "").strip()
    s = s.replace("h", ":")

    parts = s.split(":")
    try:
        hours = int(parts[0])
        minutes = int(parts[1]) if len(parts) > 1 and parts[1].strip() else 0
    except (TypeError, ValueError):
        raise AutomationError(f"Invalid time format: {val}")

    if is_pm:
        if hours < 12:
            hours += 12
    elif is_am:
        if hours == 12:
            hours = 0

    if not (0 <= hours <= 23) or not (0 <= minutes <= 59):
        raise AutomationError(f"Invalid time of day: {val} (hours 0-23, minutes 0-59)")

    return hours * 60 + minutes


def _format_time_of_day(minute_of_day: int) -> str:
    m = int(minute_of_day) % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _resolve_tz_offset(tz_offset: int | None = None, now_ts: float | None = None) -> int:
    if tz_offset is not None:
        return int(tz_offset)
    try:
        import location as device_location
        off = device_location.get_tz_offset()
        if off is not None:
            return int(off)
    except Exception:
        pass
    ts = now_ts if now_ts is not None else time.time()
    return int(getattr(time.localtime(ts), "tm_gmtoff", 0))


def find_conflicting_rules(rules: list[dict], *,
                           smart_charge_kasa_host: str | None,
                           smart_charge_device_sn: str | None,
                           ) -> list[dict]:
    """Return enabled rules that would conflict with smart-charge.

    A rule conflicts when:
      • It targets the SAME Kasa plug smart-charge controls (matching
        `kasa_host`), AND
      • It applies to the smart-charge Jackery (matching device sn, or
        `jackery_device_sn=None` which means "any active device").

    Disabled rules are skipped — they can't fire and won't interfere.
    Returns the rule dicts as-is so callers can show them to the user
    or pass the IDs to a bulk-disable endpoint."""
    if not smart_charge_kasa_host:
        return []
    target_host = smart_charge_kasa_host.strip().lower()
    out: list[dict] = []
    for r in rules or []:
        if not r.get("enabled", True):
            continue
        rule_host = (r.get("kasa_host") or "").strip().lower()
        if rule_host != target_host:
            continue
        rule_sn = r.get("jackery_device_sn") or None
        if rule_sn and smart_charge_device_sn and rule_sn != smart_charge_device_sn:
            continue
        out.append(r)
    return out


class AutomationError(ConfigError, ValueError):
    """Invalid automation rule (bad operator, missing host, etc.).
    Multiple inheritance preserves `except ValueError` callers."""
    pass


def _resolve_airthings_value(
    cond_type: str,
    cond_device_sn: str | None,
    rule_device_sn: str | None,
    airthings_devices: list[dict] | None,
) -> float | None:
    if not airthings_devices:
        return None
    metric_key = AIRTHINGS_METRIC_MAP.get(cond_type)
    if not metric_key:
        return None

    target_sn = (cond_device_sn or rule_device_sn or "").strip()
    if target_sn and target_sn != "any":
        raw_id = target_sn.removeprefix("airthings_")
        for dev in airthings_devices:
            if not isinstance(dev, dict):
                continue
            if str(dev.get("device_sn") or "") == target_sn or str(dev.get("id") or "") == raw_id:
                v = dev.get(metric_key)
                if v is None:
                    return None
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None
        return None

    vals: list[float] = []
    for dev in airthings_devices:
        if not isinstance(dev, dict) or not dev.get("online", True):
            continue
        v = dev.get(metric_key)
        if v is None:
            continue
        try:
            vals.append(float(v))
        except (TypeError, ValueError):
            pass
    return max(vals) if vals else None


def _parse_iso_timestamp(val: str | int | float | None) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.timestamp()
    except Exception:
        return None


def resolve_peak_event_phases(
    hilo_challenges: list[dict] | None,
    now_ts: float,
    location_id: str | None = None,
) -> dict[str, bool]:
    """Determine active Hilo / Hydro-Québec peak event phase flags at `now_ts`.

    Returns a dict of booleans:
      - `active`: True during the peak reduction window (06:00-10:00 or 16:00-20:00)
      - `preheat`: True during the pre-heating window (2h before reduction: 04:00-06:00 or 14:00-16:00)
      - `recovery`: True during the recovery window (1h after reduction: 10:00-11:00 or 20:00-21:00)
      - `upcoming`: True when an event is scheduled/announced in the future (within 48h before reduction_start)
      - `scheduled`: True when an event is upcoming, in preheat, or currently active
      - `none`: True when no event is scheduled, in preheat, or active
    """
    is_active = False
    is_preheat = False
    is_recovery = False
    is_upcoming = False

    loc_filter = (location_id or "").strip().lower()
    if loc_filter in ("", "any", "all"):
        loc_filter = ""

    for ch in hilo_challenges or []:
        if not isinstance(ch, dict):
            continue
        if ch.get("is_participating") is False:
            continue
        if loc_filter:
            ch_loc = str(ch.get("location_id") or "").strip().lower()
            if ch_loc and ch_loc != loc_filter:
                continue

        phases_sub = ch.get("phases") if isinstance(ch.get("phases"), dict) else {}
        red_start = _parse_iso_timestamp(
            ch.get("reduction_start_ts") or ch.get("reduction_start")
            or phases_sub.get("reduction_start_ts") or phases_sub.get("reduction_start")
        )
        red_end = _parse_iso_timestamp(
            ch.get("reduction_end_ts") or ch.get("reduction_end")
            or phases_sub.get("reduction_end_ts") or phases_sub.get("reduction_end")
        )
        pre_start = _parse_iso_timestamp(
            ch.get("preheat_start_ts") or ch.get("preheat_start")
            or phases_sub.get("preheat_start_ts") or phases_sub.get("preheat_start")
        )
        pre_end = _parse_iso_timestamp(
            ch.get("preheat_end_ts") or ch.get("preheat_end")
            or phases_sub.get("preheat_end_ts") or phases_sub.get("preheat_end")
        )
        rec_start = _parse_iso_timestamp(
            ch.get("recovery_start_ts") or ch.get("recovery_start")
            or phases_sub.get("recovery_start_ts") or phases_sub.get("recovery_start")
        )
        rec_end = _parse_iso_timestamp(
            ch.get("recovery_end_ts") or ch.get("recovery_end")
            or phases_sub.get("recovery_end_ts") or phases_sub.get("recovery_end")
        )

        if red_start is not None:
            if red_end is None:
                red_end = red_start + 4 * 3600
            if pre_start is None:
                pre_start = red_start - 2 * 3600
            if pre_end is None:
                pre_end = red_start
            if rec_start is None:
                rec_start = red_end
            if rec_end is None:
                rec_end = red_end + 3600

        prog = str(ch.get("progress") or "").strip().lower()

        # 1. Active / Reduction window
        if red_start is not None and red_end is not None:
            if red_start <= now_ts < red_end:
                is_active = True
        elif prog in ("inprogress", "in_progress", "active", "reduction"):
            is_active = True

        # 2. Preheat window (before event)
        if pre_start is not None and pre_end is not None:
            if pre_start <= now_ts < pre_end:
                is_preheat = True
        elif prog == "preheat":
            is_preheat = True

        # 3. Recovery window (after event)
        if rec_start is not None and rec_end is not None:
            if rec_start <= now_ts < rec_end:
                is_recovery = True
        elif prog == "recovery":
            is_recovery = True

        # 4. Upcoming / Scheduled (announced for today/tomorrow, up to 48h ahead)
        if red_start is not None:
            if now_ts < red_start and (red_start - now_ts) <= 48 * 3600:
                is_upcoming = True
            elif prog in ("scheduled", "upcoming", "announced") and (red_end is None or now_ts < red_end):
                is_upcoming = True
        elif prog in ("scheduled", "upcoming", "announced"):
            is_upcoming = True

    is_has_future = is_upcoming or is_preheat
    # 'scheduled' is True when an event is planned ahead (upcoming or preheat) and NOT currently in active reduction
    is_scheduled = is_has_future and not is_active
    is_none = not is_has_future and not is_active
    return {
        "active": is_active,
        "preheat": is_preheat,
        "recovery": is_recovery,
        "upcoming": is_upcoming,
        "scheduled": is_scheduled,
        "none": is_none,
    }


def evaluate_peak_event_condition(
    val: str | Any,
    op: str | None,
    hilo_challenges: list[dict] | None,
    now_ts: float,
    location_id: str | None = None,
) -> bool:
    phases = resolve_peak_event_phases(hilo_challenges, now_ts, location_id=location_id)
    raw_val = str(val or "").strip().lower()
    tokens = [t.strip() for t in raw_val.split(",") if t.strip()]
    if not tokens:
        return False

    def _match_token(tok: str) -> bool:
        norm = PEAK_EVENT_VALUE_ALIASES.get(tok, tok)
        return bool(phases.get(norm, False))

    is_match = any(_match_token(t) for t in tokens)
    norm_op = (op or "=").strip().lower()
    if norm_op in ("=", "==", "in"):
        return is_match
    if norm_op in ("!=", "<>", "not in"):
        return not is_match
    return False


def _resolve_outdoor_temp(
    cond_location_id: str | None,
    rule_location_id: str | None,
    outdoor_temps: dict[str, float] | None,
    daikin_devices: list[dict] | None = None,
) -> float | None:
    """Resolve live outdoor temperature (°C) strictly for the target location_id (default 'maison')."""
    loc_id = (cond_location_id or rule_location_id or "maison").strip().lower()
    if not loc_id or loc_id in ("any", "all"):
        loc_id = "maison"

    if isinstance(outdoor_temps, dict):
        for k, v in outdoor_temps.items():
            if str(k).strip().lower() == loc_id and v is not None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    pass

    if daikin_devices:
        for dev in daikin_devices:
            if not isinstance(dev, dict) or dev.get("online") is False:
                continue
            dev_loc = str(dev.get("location_id") or "maison").strip().lower()
            if dev_loc != loc_id:
                continue
            v = dev.get("temp_outdoor_c")
            if v is not None:
                try:
                    return float(v)
                except (TypeError, ValueError):
                    pass
    return None


def _resolve_occupancy_mode(
    cond_location_id: str | None,
    cond_source: str | None,
    rule_location_id: str | None,
    occupancy_by_loc: dict[str, Any] | None,
    daikin_devices: list[dict] | None = None,
) -> str | None:
    """Resolve current occupancy mode ('home' or 'away') for a location & source."""
    loc_id = (cond_location_id or rule_location_id or "maison").strip().lower()
    if not loc_id or loc_id in ("any", "all"):
        loc_id = "maison"

    raw_src = (cond_source or "auto").strip().lower()
    src = OCCUPANCY_SOURCE_ALIASES.get(raw_src, "auto")

    def _norm_mode(v: Any) -> str | None:
        if v is None or v == "":
            return None
        if isinstance(v, bool):
            return "home" if v else "away"
        return OCCUPANCY_VALUE_ALIASES.get(str(v).strip().lower())

    def _daikin_live_mode() -> str | None:
        if not daikin_devices:
            return None
        for dev in daikin_devices:
            if not isinstance(dev, dict):
                continue
            dev_loc = str(dev.get("location_id") or "maison").strip().lower()
            if dev_loc != loc_id:
                continue
            gf = dev.get("geofencing_away")
            if gf is not None:
                return "away" if bool(gf) else "home"
        return None

    entry = None
    if isinstance(occupancy_by_loc, dict):
        for k, v in occupancy_by_loc.items():
            if str(k).strip().lower() == loc_id:
                entry = v
                break

    if isinstance(entry, str):
        return _norm_mode(entry)

    if isinstance(entry, dict):
        if src == "daikin":
            live = _daikin_live_mode()
            if live is not None:
                return live
            return _norm_mode(entry.get("daikin") or entry.get("daikin_occupancy_mode"))
        if src == "sinope":
            return _norm_mode(
                entry.get("sinope")
                or entry.get("sinope_occupancy_mode")
                or entry.get("occupancy_mode")
            )
        # src == "auto": prefer Daikin when the location has a Daikin thermostat, else Sinopé
        explicit_auto = _norm_mode(entry.get("auto"))
        if explicit_auto is not None:
            return explicit_auto
        if entry.get("has_daikin"):
            live = _daikin_live_mode()
            if live is not None:
                return live
            d_val = _norm_mode(entry.get("daikin") or entry.get("daikin_occupancy_mode"))
            if d_val is not None:
                return d_val
        s_val = _norm_mode(
            entry.get("sinope")
            or entry.get("sinope_occupancy_mode")
            or entry.get("occupancy_mode")
        )
        if s_val is not None:
            return s_val
        return _norm_mode(entry.get("daikin") or entry.get("daikin_occupancy_mode"))

    if src in ("auto", "daikin"):
        live = _daikin_live_mode()
        if live is not None:
            return live
    return None


def _evaluate_condition(
    cond: dict,
    soc: float | None,
    now_ts: float,
    tz_offset: int,
    is_online: bool | None = None,
    airthings_devices: list[dict] | None = None,
    rule_airthings_sn: str | None = None,
    hilo_challenges: list[dict] | None = None,
    outdoor_temps: dict[str, float] | None = None,
    daikin_devices: list[dict] | None = None,
    rule_location_id: str | None = None,
    occupancy_by_loc: dict[str, Any] | None = None,
) -> bool:
    raw_type = cond.get("type") or cond.get("trigger") or "battery_percent"
    cond_type = CONDITION_TYPE_ALIASES.get(raw_type, raw_type)
    op = cond.get("operator")
    val = cond.get("value")

    if cond_type == "occupancy":
        current_mode = _resolve_occupancy_mode(
            cond.get("location_id"),
            cond.get("occupancy_source"),
            rule_location_id,
            occupancy_by_loc,
            daikin_devices,
        )
        if current_mode is None:
            return False
        target_mode = OCCUPANCY_VALUE_ALIASES.get(str(val or "").strip().lower())
        if target_mode not in VALID_OCCUPANCY_VALUES:
            return False
        if op in ("=", "=="):
            return current_mode == target_mode
        if op in ("!=", "<>"):
            return current_mode != target_mode
        return False

    if cond_type == "outdoor_temp":
        measured = _resolve_outdoor_temp(
            cond.get("location_id"),
            rule_location_id,
            outdoor_temps,
            daikin_devices,
        )
        if measured is None:
            return False
        try:
            threshold = float(val)
        except (TypeError, ValueError):
            return False
        if op == "<":
            return measured < threshold
        if op == "<=":
            return measured <= threshold
        if op in ("=", "=="):
            return abs(measured - threshold) <= EQUALS_TOLERANCE
        if op == "!=":
            return abs(measured - threshold) > EQUALS_TOLERANCE
        if op == ">=":
            return measured >= threshold
        if op == ">":
            return measured > threshold
        return False

    if cond_type == "peak_event":
        return evaluate_peak_event_condition(
            val=val,
            op=op,
            hilo_challenges=hilo_challenges,
            now_ts=now_ts,
            location_id=cond.get("location_id"),
        )

    if cond_type in AIRTHINGS_CONDITION_TYPES:
        measured = _resolve_airthings_value(
            cond_type,
            cond.get("airthings_device_sn"),
            rule_airthings_sn,
            airthings_devices,
        )
        if measured is None:
            return False
        try:
            threshold = float(val)
        except (TypeError, ValueError):
            return False
        if op == "<":
            return measured < threshold
        if op == "<=":
            return measured <= threshold
        if op in ("=", "=="):
            return abs(measured - threshold) <= EQUALS_TOLERANCE
        if op == "!=":
            return abs(measured - threshold) > EQUALS_TOLERANCE
        if op == ">=":
            return measured >= threshold
        if op == ">":
            return measured > threshold
        return False

    if cond_type == "battery_percent":
        if soc is None:
            return False
        try:
            threshold = float(val)
        except (TypeError, ValueError):
            return False
        if op == "<":
            return soc < threshold
        if op == "<=":
            return soc <= threshold
        if op == "=":
            return abs(soc - threshold) <= EQUALS_TOLERANCE
        if op == ">=":
            return soc >= threshold
        if op == ">":
            return soc > threshold
        return False

    elif cond_type == "occupancy":
        raw_val = str(val).strip().lower()
        clean_val = OCCUPANCY_VALUE_ALIASES.get(raw_val)
        if clean_val not in VALID_OCCUPANCY_VALUES:
            raise AutomationError("occupancy value must be 'home' or 'away'")
        if op not in ("=", "==", "!="):
            raise AutomationError("occupancy operator must be '=' or '!='")
    elif cond_type == "device_status":
        if is_online is None:
            return False
        raw_val = str(val).strip().lower()
        target_offline = raw_val in ("offline", "disconnected", "false", "0")
        device_is_offline = not is_online
        if op in ("=", "=="):
            return device_is_offline if target_offline else is_online
        if op in ("!=", "<>"):
            return not (device_is_offline if target_offline else is_online)
        return False

    elif cond_type == "time_of_day":

        try:
            target_min = _parse_time_of_day(val)
        except Exception:
            return False
        local_ts = now_ts + tz_offset
        gm = time.gmtime(local_ts)
        curr_min = gm.tm_hour * 60 + gm.tm_min
        if op == "<":
            return curr_min < target_min
        if op == "<=":
            return curr_min <= target_min
        if op == "=":
            return curr_min == target_min
        if op == ">=":
            return curr_min >= target_min
        if op == ">":
            return curr_min > target_min
        return False

    elif cond_type == "day_of_week":
        local_ts = now_ts + tz_offset
        gm = time.gmtime(local_ts)
        isoweekday = gm.tm_wday + 1  # 1=Monday .. 7=Sunday
        is_weekend = isoweekday in (6, 7)
        is_weekday = isoweekday in (1, 2, 3, 4, 5)

        is_hol = False
        try:
            from datetime import date
            import cost
            d = date(gm.tm_year, gm.tm_mon, gm.tm_mday)
            plan = cost.get_plan()
            if plan:
                is_hol = cost.is_holiday(d, plan)
        except Exception:
            pass

        raw_val = str(val).strip().lower()

        def match_single(token: str) -> bool:
            tok = token.strip().lower()
            if tok in ("weekend_or_holiday", "weekend_holiday", "weekends_holidays",
                       "weekends and holidays", "weekend/holiday", "weekends_or_holidays"):
                return is_weekend or is_hol
            if tok in ("weekday_not_holiday", "weekday_excl_holiday",
                       "weekdays excluding holidays", "weekday_no_holiday", "weekdays_not_holidays"):
                return is_weekday and not is_hol
            if tok in ("weekend", "weekends", "sat-sun"):
                return is_weekend
            if tok in ("weekday", "weekdays", "mon-fri"):
                return is_weekday
            if tok in ("holiday", "holidays"):
                return is_hol

            day_names = {
                "mon": 1, "monday": 1,
                "tue": 2, "tuesday": 2,
                "wed": 3, "wednesday": 3,
                "thu": 4, "thursday": 4,
                "fri": 5, "friday": 5,
                "sat": 6, "saturday": 6,
                "sun": 7, "sunday": 7,
            }
            if tok in day_names:
                return isoweekday == day_names[tok]
            try:
                return isoweekday == int(tok)
            except ValueError:
                return False

        tokens = [t for t in raw_val.split(",") if t.strip()]
        is_match = any(match_single(t) for t in tokens)

        if op in ("=", "==", "in"):
            return is_match
        if op in ("!=", "not in"):
            return not is_match

        try:
            int_val = int(raw_val)
            if op == "<":
                return isoweekday < int_val
            if op == "<=":
                return isoweekday <= int_val
            if op == ">=":
                return isoweekday >= int_val
            if op == ">":
                return isoweekday > int_val
        except ValueError:
            pass

        return False

    elif cond_type == "day_of_month":
        import calendar
        local_ts = now_ts + tz_offset
        gm = time.gmtime(local_ts)
        dom = gm.tm_mday  # 1..31
        last_day = calendar.monthrange(gm.tm_year, gm.tm_mon)[1]

        raw_val = str(val).strip().lower()

        def match_single_dom(token: str) -> bool:
            tok = token.strip().lower()
            if tok in ("last", "last_day", "end_of_month"):
                return dom == last_day
            try:
                return dom == int(tok)
            except ValueError:
                return False

        tokens = [t for t in raw_val.split(",") if t.strip()]
        is_match = any(match_single_dom(t) for t in tokens)

        if op in ("=", "==", "in"):
            return is_match
        if op in ("!=", "not in"):
            return not is_match

        try:
            target_num = last_day if raw_val in ("last", "last_day", "end_of_month") else int(raw_val)
            if op == "<":
                return dom < target_num
            if op == "<=":
                return dom <= target_num
            if op == ">=":
                return dom >= target_num
            if op == ">":
                return dom > target_num
        except ValueError:
            pass

        return False

    return False


def _matches(
    rule: dict,
    soc: float | None,
    now_ts: float | None = None,
    tz_offset: int | None = None,
    is_online: bool | None = None,
    airthings_devices: list[dict] | None = None,
    hilo_challenges: list[dict] | None = None,
    outdoor_temps: dict[str, float] | None = None,
    daikin_devices: list[dict] | None = None,
    occupancy_by_loc: dict[str, Any] | None = None,
) -> bool:
    ts = now_ts if now_ts is not None else time.time()
    tz = _resolve_tz_offset(tz_offset, ts)
    rule_at_sn = rule.get("airthings_device_sn")
    rule_loc_id = rule.get("sinope_location_id")
    conditions = rule.get("conditions")
    if conditions:
        return all(
            _evaluate_condition(
                c, soc, ts, tz,
                is_online=is_online,
                airthings_devices=airthings_devices,
                rule_airthings_sn=rule_at_sn,
                hilo_challenges=hilo_challenges,
                outdoor_temps=outdoor_temps,
                daikin_devices=daikin_devices,
                rule_location_id=rule_loc_id,
                occupancy_by_loc=occupancy_by_loc,
            )
            for c in conditions
        )
    # Legacy fallback: single trigger condition
    legacy_cond = {
        "type": rule.get("trigger") or "battery_percent",
        "operator": rule.get("operator"),
        "value": rule.get("value"),
        "airthings_device_sn": rule_at_sn,
        "location_id": rule_loc_id,
    }
    return _evaluate_condition(
        legacy_cond, soc, ts, tz,
        is_online=is_online,
        airthings_devices=airthings_devices,
        rule_airthings_sn=rule_at_sn,
        hilo_challenges=hilo_challenges,
        outdoor_temps=outdoor_temps,
        daikin_devices=daikin_devices,
        rule_location_id=rule_loc_id,
        occupancy_by_loc=occupancy_by_loc,
    )


def _validate_condition(cond: dict) -> dict:
    if not isinstance(cond, dict):
        raise AutomationError("Each condition must be an object")
    raw_type = cond.get("type") or cond.get("trigger") or "battery_percent"
    cond_type = CONDITION_TYPE_ALIASES.get(raw_type, raw_type)
    if cond_type not in VALID_CONDITION_TYPES:
        raise AutomationError(f"condition type must be one of {VALID_CONDITION_TYPES}")
    op = cond.get("operator")
    if op not in VALID_OPERATORS:
        raise AutomationError(f"operator must be one of {VALID_OPERATORS}")
    val = cond.get("value")
    if val is None or val == "":
        raise AutomationError("condition value is required")

    if cond_type == "battery_percent":
        try:
            val_num = float(val)
        except (TypeError, ValueError):
            raise AutomationError("value must be a number")
        if not (0 <= val_num <= 100):
            raise AutomationError("battery_percent value must be between 0 and 100")
        clean_val = val_num
    elif cond_type in AIRTHINGS_CONDITION_TYPES or cond_type == "outdoor_temp":
        try:
            val_num = float(val)
        except (TypeError, ValueError):
            raise AutomationError(f"{cond_type} value must be a number")
        clean_val = val_num
        if cond_type == "outdoor_temp" and op not in ("<", "<=", "=", "==", "!=", ">=", ">"):
            raise AutomationError("outdoor_temp operator must be numeric (<, <=, =, !=, >=, >)")
    elif cond_type == "occupancy":
        raw_val = str(val).strip().lower()
        clean_val = OCCUPANCY_VALUE_ALIASES.get(raw_val)
        if clean_val not in VALID_OCCUPANCY_VALUES:
            raise AutomationError("occupancy value must be 'home' or 'away'")
        if op not in ("=", "==", "!="):
            raise AutomationError("occupancy operator must be '=' or '!='")
    elif cond_type == "device_status":
        raw_val = str(val).strip().lower()
        if raw_val in ("offline", "disconnected", "false", "0"):
            clean_val = "offline"
        elif raw_val in ("online", "connected", "true", "1"):
            clean_val = "online"
        else:
            raise AutomationError("device_status value must be 'offline' or 'online'")
        if op not in ("=", "==", "!="):
            raise AutomationError("device_status operator must be '=' or '!='")
    elif cond_type == "peak_event":
        raw_val = str(val).strip().lower()
        tokens = [t.strip() for t in raw_val.split(",") if t.strip()]
        if not tokens:
            raise AutomationError("peak_event value cannot be empty")
        norm_tokens = []
        for t in tokens:
            norm = PEAK_EVENT_VALUE_ALIASES.get(t)
            if not norm:
                raise AutomationError(
                    f"peak_event value must be one of {VALID_PEAK_EVENT_VALUES} (got {t!r})"
                )
            norm_tokens.append(norm)
        clean_val = ",".join(norm_tokens)
        if op not in ("=", "==", "!=", "in", "not in"):
            raise AutomationError("peak_event operator must be '=', '!=', 'in', or 'not in'")
    elif cond_type == "time_of_day":
        min_of_day = _parse_time_of_day(val)
        clean_val = _format_time_of_day(min_of_day)
    elif cond_type == "day_of_week":
        clean_val = str(val).strip().lower()
        if not clean_val:
            raise AutomationError("day_of_week value cannot be empty")
    elif cond_type == "day_of_month":
        clean_val = str(val).strip().lower()
        if not clean_val:
            raise AutomationError("day_of_month value cannot be empty")
        tokens = [t.strip() for t in clean_val.split(",") if t.strip()]
        if not tokens:
            raise AutomationError("day_of_month value cannot be empty")
        for t in tokens:
            if t in ("last", "last_day", "end_of_month"):
                continue
            try:
                n = int(t)
                if not (1 <= n <= 31):
                    raise ValueError()
            except ValueError:
                raise AutomationError(
                    f"Invalid day_of_month value: '{t}'. Must be between 1 and 31 (or 'last')"
                )
    else:
        clean_val = val

    out_cond = {
        "type": cond_type,
        "operator": op,
        "value": clean_val,
    }
    if cond.get("airthings_device_sn"):
        out_cond["airthings_device_sn"] = str(cond["airthings_device_sn"]).strip()
    if cond.get("location_id"):
        out_cond["location_id"] = str(cond["location_id"]).strip().lower()
    elif cond_type in ("outdoor_temp", "occupancy"):
        out_cond["location_id"] = "maison"
    if cond_type == "occupancy":
        raw_src = str(cond.get("occupancy_source") or "auto").strip().lower()
        out_cond["occupancy_source"] = OCCUPANCY_SOURCE_ALIASES.get(raw_src, "auto")
    return out_cond


def _validate(rule: dict) -> dict:
    """Normalise + reject obviously bad rules. Returns a clean rule dict."""
    name = (rule.get("name") or "").strip() or "Règle sans nom"
    raw_action_type = (rule.get("action_type") or "").strip().lower()
    if not raw_action_type:
        if rule.get("sinope_location_id"):
            action_type = "sinope_mode"
        elif rule.get("daikin_temp_mode") or rule.get("daikin_temp_delta") is not None:
            action_type = "daikin_temp"
        elif rule.get("midea_device_id"):
            action_type = "midea_dehumidifier"
        elif rule.get("daikin_fan_mode") or rule.get("daikin_device_id"):
            action_type = "daikin_fan"
        elif rule.get("wemo_host"):
            action_type = "wemo"
        elif rule.get("setting"):
            action_type = "jackery_setting"
        else:
            action_type = "kasa"
    elif raw_action_type in ("sinope_mode", "sinope_occupancy", "sinope", "neviweb_mode"):
        action_type = "sinope_mode"
    elif raw_action_type in ("wemo", "wemo_plug"):
        action_type = "wemo"
    elif raw_action_type in ("daikin_temp", "daikin_setpoint", "daikin_temperature"):
        action_type = "daikin_temp"
    elif raw_action_type in ("midea_dehumidifier", "dehumidifier", "midea", "danby"):
        action_type = "midea_dehumidifier"
    elif raw_action_type in ("daikin_fan", "daikin"):
        action_type = "daikin_fan"
    elif raw_action_type in ("jackery_setting", "setting", "jackery", "device"):
        action_type = "jackery_setting"
    else:
        action_type = "kasa"

    action = (rule.get("action") or "").strip().lower()
    if action_type == "sinope_mode":
        if action in ("absent", "away", "off"):
            action = "away"
        elif action in ("present", "présent", "home", "on"):
            action = "home"
        elif not action:
            action = "away"
        else:
            raise AutomationError("sinope_mode action must be 'away' or 'home'")
    elif action_type == "daikin_fan" and not action:
        action = str(rule.get("daikin_fan_mode") or "schedule").strip().lower()
    elif action_type == "daikin_temp" and not action:
        action = str(rule.get("daikin_temp_mode") or "offset").strip().lower()
    elif action_type == "midea_dehumidifier" and not action:
        action = "off"
    if action not in VALID_ACTIONS:
        raise AutomationError(f"action must be one of {VALID_ACTIONS}")

    daikin_device_id = None
    daikin_device_name = None
    daikin_fan_mode = None
    daikin_duration_min = None
    daikin_fan_speed = None
    daikin_temp_mode = None
    daikin_temp_delta = None
    daikin_temp_setpoint = None
    midea_device_id = None
    midea_device_name = None
    sinope_location_id = None
    sinope_location_name = None

    wemo_host = ""
    wemo_alias = ""
    if action_type == "sinope_mode":
        setting = None
        host = ""
        alias = ""
        raw_sloc = (rule.get("sinope_location_id") or "maison").strip().lower()
        if not raw_sloc or raw_sloc in ("all", "any"):
            raise AutomationError("sinope_location_id must target a specific location (e.g. 'maison')")
        sinope_location_id = raw_sloc
        sinope_location_name = (rule.get("sinope_location_name") or "").strip() or sinope_location_id.capitalize()
    elif action_type == "jackery_setting":
        setting = (rule.get("setting") or "battery_saving").strip().lower()
        host = ""
        alias = ""
    elif action_type == "daikin_fan":
        setting = None
        host = ""
        alias = ""
        daikin_device_id = (rule.get("daikin_device_id") or "all").strip() or "all"
        daikin_device_name = (rule.get("daikin_device_name") or "").strip() or None
        raw_fmode = (rule.get("daikin_fan_mode") or action or "schedule").strip().lower()
        if raw_fmode not in ("schedule", "always_on", "off", "air_clean", "air_clean_stop"):
            raw_fmode = "schedule"
        daikin_fan_mode = raw_fmode
        try:
            dur = int(rule.get("daikin_duration_min", 45))
        except (TypeError, ValueError):
            dur = 45
        if dur not in (0, 5, 15, 30, 45, 60):
            dur = 45
        if daikin_fan_mode == "always_on":
            dur = 60
        elif daikin_fan_mode == "off":
            dur = 0
        daikin_duration_min = dur
        try:
            spd = int(rule.get("daikin_fan_speed", 1))
        except (TypeError, ValueError):
            spd = 1
        daikin_fan_speed = max(0, min(2, spd))
    elif action_type == "daikin_temp":
        setting = None
        host = ""
        alias = ""
        daikin_device_id = (rule.get("daikin_device_id") or "all").strip() or "all"
        daikin_device_name = (rule.get("daikin_device_name") or "").strip() or None
        raw_tmode = (rule.get("daikin_temp_mode") or action or "offset").strip().lower()
        if raw_tmode not in ("offset", "restore", "absolute"):
            raw_tmode = "offset"
        daikin_temp_mode = raw_tmode
        action = "off" if raw_tmode == "restore" else "on"
        if raw_tmode == "offset":
            raw_delta = rule.get("daikin_temp_delta")
            if raw_delta is None:
                raw_delta = rule.get("daikin_temp_c", -4.0)
            try:
                delta_f = float(raw_delta)
            except (TypeError, ValueError):
                raise AutomationError("daikin_temp_delta must be a number")
            daikin_temp_delta = max(-10.0, min(10.0, round(delta_f * 2.0) / 2.0))
        elif raw_tmode == "absolute":
            raw_sp = rule.get("daikin_temp_setpoint")
            if raw_sp is None:
                raw_sp = rule.get("daikin_temp_c", 20.0)
            try:
                sp_f = float(raw_sp)
            except (TypeError, ValueError):
                raise AutomationError("daikin_temp_setpoint must be a number")
            daikin_temp_setpoint = max(10.0, min(30.0, round(sp_f * 2.0) / 2.0))
    elif action_type == "midea_dehumidifier":
        setting = None
        host = ""
        alias = ""
        midea_device_id = (rule.get("midea_device_id") or "all").strip() or "all"
        midea_device_name = (rule.get("midea_device_name") or "").strip() or None
        if action in ("on", "true", "enable", "1"):
            action = "on"
        elif action == "restore":
            action = "restore"
        else:
            action = "off"
    elif action_type == "wemo":
        setting = None
        host = ""
        alias = ""
        wemo_host = (rule.get("wemo_host") or "").strip()
        if not wemo_host:
            raise AutomationError("wemo_host is required")
        wemo_alias = (rule.get("wemo_alias") or "").strip() or wemo_host
    else:
        setting = None
        host = (rule.get("kasa_host") or "").strip()
        if not host:
            raise AutomationError("kasa_host is required")
        alias = (rule.get("kasa_alias") or "").strip() or host

    raw_conditions = rule.get("conditions")
    if raw_conditions is not None:
        if not isinstance(raw_conditions, list) or len(raw_conditions) == 0:
            raise AutomationError("conditions must be a non-empty list")
        conditions = [_validate_condition(c) for c in raw_conditions]
    else:
        # Legacy rule format: top-level trigger, operator, value
        trigger = rule.get("trigger") or "battery_percent"
        op = rule.get("operator")
        val = rule.get("value")
        conditions = [_validate_condition({"type": trigger, "operator": op, "value": val})]

    # For backward-compatibility with logs/legacy consumers, populate top-level
    # trigger, operator, and value from the first battery condition, or first condition
    batt_cond = next((c for c in conditions if c["type"] == "battery_percent"), None)
    primary = batt_cond or conditions[0]

    return {
        "id":         (rule.get("id") or uuid.uuid4().hex[:8]),
        "name":       name,
        "enabled":    bool(rule.get("enabled", True)),
        "conditions": conditions,
        "trigger":    primary["type"],
        "operator":   primary["operator"],
        "value":      primary["value"],
        "action":     action,
        "action_type": action_type,
        "setting":    setting,
        "kasa_host":  host,
        "kasa_alias": alias,
        "wemo_host":  wemo_host,
        "wemo_alias": wemo_alias,
        "daikin_device_id": daikin_device_id,
        "daikin_device_name": daikin_device_name,
        "daikin_fan_mode": daikin_fan_mode,
        "daikin_duration_min": daikin_duration_min,
        "daikin_fan_speed": daikin_fan_speed,
        "daikin_temp_mode": daikin_temp_mode,
        "daikin_temp_delta": daikin_temp_delta,
        "daikin_temp_setpoint": daikin_temp_setpoint,
        "midea_device_id": midea_device_id,
        "midea_device_name": midea_device_name,
        "sinope_location_id": sinope_location_id,
        "sinope_location_name": sinope_location_name,
        "airthings_device_sn": (rule.get("airthings_device_sn") or None),
        "airthings_device_name": (rule.get("airthings_device_name") or "").strip() or None,
        # null means "any/active device" — preserves behavior of pre-multi-
        # device rules. New rules from the UI always set a specific sn or "all".
        "jackery_device_sn":   (rule.get("jackery_device_sn") or None),
        "jackery_device_name": (rule.get("jackery_device_name") or "").strip() or None,
        "last_fired": rule.get("last_fired"),
        "last_state": rule.get("last_state"),
        "last_error": rule.get("last_error"),
    }


class AutomationEngine:
    """Stateful rule store + edge-triggered evaluator. One instance per server."""

    def __init__(
        self,
        firing_recorder=None,
        device_setting_setter=None,
        daikin_fan_setter=None,
        daikin_temp_setter=None,
        midea_setter=None,
        sinope_mode_setter=None,
    ) -> None:
        """`firing_recorder` is an optional callable invoked on every
        successful firing — server.py wires it to
        `EnergyDB.record_automation_fire` so each fire lands in a
        persistent audit table. Kept as a callback (rather than a
        direct DB import) to avoid a circular dependency and to keep
        unit tests free of DB setup.

        `device_setting_setter` is an optional callable or coroutine
        `(setting, value, device_sn=None)` used to change hardware
        settings on Jackery devices.

        `daikin_fan_setter` is an optional callable or coroutine
        `(rule: dict)` used to adjust Daikin fan schedule or Air Clean.

        `daikin_temp_setter` is an optional callable or coroutine
        `(rule: dict)` used to adjust or restore Daikin temperature setpoints.

        `midea_setter` is an optional callable or coroutine
        `(rule: dict)` used to turn Danby/Midea dehumidifiers on/off.

        `sinope_mode_setter` is an optional callable or coroutine
        `(rule: dict)` used to switch Sinopé occupancy mode ('away'/'home')
        for a specific location (e.g. 'maison')."""
        self.rules: list[dict] = []
        self._lock = asyncio.Lock()
        self._firing_recorder = firing_recorder
        self._device_setting_setter = device_setting_setter
        self._daikin_fan_setter = daikin_fan_setter
        self._daikin_temp_setter = daikin_temp_setter
        self._midea_setter = midea_setter
        self._sinope_mode_setter = sinope_mode_setter
        self._load()

    # ---- persistence ----
    def _load(self) -> None:
        try:
            with open(RULES_PATH) as f:
                data = json.load(f)
            self.rules = list(data.get("rules") or [])
        except FileNotFoundError:
            self.rules = []
        except Exception as e:
            log.warning("rules file %s unreadable: %s; starting empty", RULES_PATH, e)
            self.rules = []

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(RULES_PATH) or ".", exist_ok=True)
            tmp = RULES_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"rules": self.rules}, f, indent=2)
            os.replace(tmp, RULES_PATH)
        except Exception as e:
            log.error("failed to save rules: %s", e)

    # ---- CRUD ----
    def list_rules(self) -> list[dict]:
        return list(self.rules)

    def upsert(self, rule: dict) -> dict:
        clean = _validate(rule)
        for i, r in enumerate(self.rules):
            if r["id"] == clean["id"]:
                # Preserve runtime state on edit unless caller passed it explicitly.
                clean["last_fired"] = clean.get("last_fired") or r.get("last_fired")
                clean["last_state"] = clean.get("last_state")
                self.rules[i] = clean
                self._save()
                return clean
        self.rules.append(clean)
        self._save()
        return clean

    def delete(self, rule_id: str) -> bool:
        before = len(self.rules)
        self.rules = [r for r in self.rules if r["id"] != rule_id]
        changed = len(self.rules) != before
        if changed:
            self._save()
        return changed

    def disable_many(self, rule_ids: list[str]) -> list[str]:
        """Set `enabled=false` on the listed rule IDs in one save. Returns
        the IDs that were actually disabled (skips IDs that don't exist
        or were already disabled). Used by the smart-charge "Disable
        conflicting rules" prompt — one round-trip rather than N
        upserts."""
        wanted = set(rule_ids or [])
        if not wanted:
            return []
        disabled: list[str] = []
        for r in self.rules:
            if r.get("id") in wanted and r.get("enabled", True):
                r["enabled"] = False
                # Reset edge state — when re-enabled later, the rule
                # should re-evaluate from scratch rather than carry a
                # stale `last_state` that could suppress an immediate
                # fire.
                r["last_state"] = None
                disabled.append(r["id"])
        if disabled:
            self._save()
        return disabled

    def update_wemo_alias(self, host: str, alias: str) -> int:
        """Update stored wemo_alias for rules targeting `host`."""
        target = (host or "").strip()
        clean_alias = (alias or "").strip()
        if not target or not clean_alias:
            return 0
        updated = 0
        for r in self.rules:
            if r.get("action_type") == "wemo" and r.get("wemo_host") == target:
                if r.get("wemo_alias") != clean_alias:
                    r["wemo_alias"] = clean_alias
                    updated += 1
        if updated > 0:
            self._save()
        return updated

    # ---- evaluation ----
    async def evaluate(self, soc_by_sn: dict, active_sn: str | None = None,
                       now_ts: float | None = None, tz_offset: int | None = None,
                       online_by_sn: dict | None = None,
                       airthings_devices: list[dict] | None = None,
                       hilo_challenges: list[dict] | None = None,
                       outdoor_temps: dict[str, float] | None = None,
                       daikin_devices: list[dict] | None = None,
                       occupancy_by_loc: dict[str, Any] | None = None) -> list[dict]:
        """Walk all enabled rules. `soc_by_sn` is a dict mapping each Jackery
           device's serial number to its current battery_percent.
           `online_by_sn` is an optional dict mapping device SN to online bool.
           `airthings_devices` is an optional list of normalized Airthings devices.
           `hilo_challenges` is an optional list of Hilo challenge / peak events.
           `outdoor_temps` is an optional dict mapping location_id -> outdoor °C.
           `daikin_devices` is an optional list of cached Daikin devices.
           `occupancy_by_loc` is an optional dict mapping location_id -> occupancy state.
           Each rule is evaluated against ITS target device's SOC and online status;
           rules with no target sn fall back to the active device.

           Edge-triggered: fire (and return) the ones whose condition just
           transitioned from false to true. State is mutated in place and
           persisted on any change."""
        soc_map = soc_by_sn or {}
        online_map = online_by_sn or {}
        at_list = airthings_devices or []
        hilo_list = hilo_challenges or []
        out_temp_map = outdoor_temps or {}
        daikin_list = daikin_devices or []
        occ_map = occupancy_by_loc or {}
        if not self.rules:
            return []

        # Check if rules require battery data, device status, Airthings, or outdoor temperature data
        def _requires_batt(r: dict) -> bool:
            conds = r.get("conditions")
            if conds:
                return any(
                    CONDITION_TYPE_ALIASES.get(c.get("type") or "battery_percent", c.get("type")) == "battery_percent"
                    for c in conds
                )
            return CONDITION_TYPE_ALIASES.get(r.get("trigger") or "battery_percent", r.get("trigger")) == "battery_percent"

        def _requires_status(r: dict) -> bool:
            conds = r.get("conditions")
            if conds:
                return any(
                    CONDITION_TYPE_ALIASES.get(c.get("type") or "", c.get("type")) == "device_status"
                    for c in conds
                )
            return CONDITION_TYPE_ALIASES.get(r.get("trigger") or "", r.get("trigger")) == "device_status"

        def _requires_airthings(r: dict) -> bool:
            conds = r.get("conditions")
            if conds:
                return any(
                    CONDITION_TYPE_ALIASES.get(c.get("type") or "", c.get("type")) in AIRTHINGS_CONDITION_TYPES
                    for c in conds
                )
            return CONDITION_TYPE_ALIASES.get(r.get("trigger") or "", r.get("trigger")) in AIRTHINGS_CONDITION_TYPES

        def _missing_outdoor_temp(r: dict) -> bool:
            rule_loc = r.get("sinope_location_id")
            conds = r.get("conditions")
            if conds:
                for c in conds:
                    if CONDITION_TYPE_ALIASES.get(c.get("type") or "", c.get("type")) == "outdoor_temp":
                        if _resolve_outdoor_temp(c.get("location_id"), rule_loc, out_temp_map, daikin_list) is None:
                            return True
                return False
            if CONDITION_TYPE_ALIASES.get(r.get("trigger") or "", r.get("trigger")) == "outdoor_temp":
                return _resolve_outdoor_temp(None, rule_loc, out_temp_map, daikin_list) is None
            return False

        def _missing_occupancy(r: dict) -> bool:
            rule_loc = r.get("sinope_location_id")
            conds = r.get("conditions")
            if conds:
                for c in conds:
                    if CONDITION_TYPE_ALIASES.get(c.get("type") or "", c.get("type")) == "occupancy":
                        if _resolve_occupancy_mode(
                            c.get("location_id"),
                            c.get("occupancy_source"),
                            rule_loc,
                            occ_map,
                            daikin_list,
                        ) is None:
                            return True
                return False
            if CONDITION_TYPE_ALIASES.get(r.get("trigger") or "", r.get("trigger")) == "occupancy":
                return _resolve_occupancy_mode(None, None, rule_loc, occ_map, daikin_list) is None
            return False

        enabled_rules = [r for r in self.rules if r.get("enabled", True)]
        if not enabled_rules:
            return []
        if (
            not soc_map
            and not online_map
            and not at_list
            and not out_temp_map
            and not daikin_list
            and not occ_map
            and all(
                _requires_batt(r) or _requires_status(r) or _requires_airthings(r)
                or _missing_outdoor_temp(r) or _missing_occupancy(r)
                for r in enabled_rules
            )
        ):
            return []

        ts = now_ts if now_ts is not None else time.time()
        tz = _resolve_tz_offset(tz_offset, ts)
        fired: list[dict] = []
        dirty = False
        async with self._lock:
            for rule in self.rules:
                if not rule.get("enabled", True):
                    rule["last_state"] = None  # reset edge state when disabled
                    continue
                target_sn = rule.get("jackery_device_sn") or active_sn
                soc = soc_map.get(target_sn) if (target_sn and target_sn != "all") else (
                    soc_map.get(active_sn) if active_sn else None
                )
                is_online = online_map.get(target_sn) if (target_sn and target_sn != "all") else (
                    online_map.get(active_sn) if active_sn else None
                )
                if _requires_batt(rule) and soc is None:
                    # No data for this rule's target device; skip without
                    # changing edge state so we don't spuriously fire when
                    # it comes back online.
                    continue
                if _requires_status(rule) and is_online is None:
                    continue
                if _requires_airthings(rule) and not at_list:
                    continue
                if _missing_outdoor_temp(rule):
                    continue
                if _missing_occupancy(rule):
                    continue
                matches_now = _matches(
                    rule,
                    float(soc) if soc is not None else None,
                    ts,
                    tz,
                    is_online=is_online,
                    airthings_devices=at_list,
                    hilo_challenges=hilo_list,
                    outdoor_temps=out_temp_map,
                    daikin_devices=daikin_list,
                    occupancy_by_loc=occ_map,
                )

                last = rule.get("last_state")
                if matches_now and not last:
                    # Edge: transition from false -> true (or unknown -> true)
                    try:
                        action_type = rule.get("action_type") or (
                            "sinope_mode" if rule.get("sinope_location_id") else (
                                "daikin_temp" if rule.get("daikin_temp_mode") else (
                                    "midea_dehumidifier" if rule.get("midea_device_id") else (
                                        "daikin_fan" if rule.get("daikin_fan_mode") else (
                                            "jackery_setting" if rule.get("setting") else "kasa"
                                        )
                                    )
                                )
                            )
                        )
                        if action_type == "sinope_mode":
                            if self._sinope_mode_setter:
                                res = self._sinope_mode_setter(rule)
                                if asyncio.iscoroutine(res):
                                    await res
                            else:
                                raise RuntimeError("No sinope_mode_setter configured on AutomationEngine")
                            log.info(
                                "Automation fired: %s -> sinope_mode (location=%s, mode=%s)",
                                rule["name"],
                                rule.get("sinope_location_id") or "maison",
                                rule.get("action"),
                            )
                        elif action_type == "daikin_fan":
                            if self._daikin_fan_setter:
                                res = self._daikin_fan_setter(rule)
                                if asyncio.iscoroutine(res):
                                    await res
                            else:
                                raise RuntimeError("No daikin_fan_setter configured on AutomationEngine")
                            log.info(
                                "Automation fired: %s -> daikin_fan (%s, mode=%s, dur=%s, speed=%s)",
                                rule["name"],
                                rule.get("daikin_device_id"),
                                rule.get("daikin_fan_mode"),
                                rule.get("daikin_duration_min"),
                                rule.get("daikin_fan_speed"),
                            )
                        elif action_type == "daikin_temp":
                            if self._daikin_temp_setter:
                                res = self._daikin_temp_setter(rule)
                                if asyncio.iscoroutine(res):
                                    await res
                            else:
                                raise RuntimeError("No daikin_temp_setter configured on AutomationEngine")
                            log.info(
                                "Automation fired: %s -> daikin_temp (%s, mode=%s, delta=%s, sp=%s)",
                                rule["name"],
                                rule.get("daikin_device_id"),
                                rule.get("daikin_temp_mode"),
                                rule.get("daikin_temp_delta"),
                                rule.get("daikin_temp_setpoint"),
                            )
                        elif action_type == "midea_dehumidifier":
                            if self._midea_setter:
                                res = self._midea_setter(rule)
                                if asyncio.iscoroutine(res):
                                    await res
                            else:
                                raise RuntimeError("No midea_setter configured on AutomationEngine")
                            log.info(
                                "Automation fired: %s -> midea_dehumidifier (%s, action=%s)",
                                rule["name"],
                                rule.get("midea_device_id"),
                                rule.get("action"),
                            )
                        elif action_type == "jackery_setting":
                            setting = rule.get("setting") or "battery_saving"
                            is_on = rule["action"] in ("on", "true", "enable", "1", 1, True)
                            val = 1 if is_on else 0
                            if self._device_setting_setter:
                                res = self._device_setting_setter(setting, val, device_sn=target_sn)
                                if asyncio.iscoroutine(res):
                                    await res
                            else:
                                raise RuntimeError("No device_setting_setter configured on AutomationEngine")
                            log.info("Automation fired: %s [%s] -> set %s to %s",
                                     rule["name"], target_sn, setting, val)
                        elif action_type == "wemo":
                            await wemo_client.set_state(
                                rule["wemo_host"],
                                rule["action"] in ("on", "true", "enable", "1", 1, True),
                            )
                            log.info("Automation fired: %s [%s SOC=%s] -> WeMo %s %s",
                                     rule["name"], target_sn, soc,
                                     rule["action"], rule["wemo_alias"])
                        else:
                            await kasa_client.set_state(
                                rule["kasa_host"],
                                rule["action"] in ("on", "true", "enable", "1", 1, True),
                            )
                            log.info("Automation fired: %s [%s SOC=%s] -> %s %s",
                                     rule["name"], target_sn, soc,
                                     rule["action"], rule["kasa_alias"])
                        rule["last_fired"] = ts
                        rule["last_error"] = None
                        rule["last_state"] = True   # consume the edge ONLY on success
                        fired.append(rule)
                        # Persist a row to the firings audit table. Best-
                        # effort — DB hiccups shouldn't roll back the
                        # successful action or block subsequent rules.
                        if self._firing_recorder:
                            try:
                                conds = rule.get("conditions") or []
                                batt_cond = next(
                                    (c for c in conds
                                     if CONDITION_TYPE_ALIASES.get(c.get("type", "battery_percent"), c.get("type")) == "battery_percent"),
                                    None,
                                )
                                primary = batt_cond or (conds[0] if conds else {})
                                op = primary.get("operator") or rule.get("operator")
                                val = primary.get("value") or rule.get("value")
                                thresh = float(val) if val is not None and isinstance(val, (int, float)) else None
                                if action_type == "kasa":
                                    kasa_target = rule.get("kasa_host")
                                elif action_type == "wemo":
                                    kasa_target = f"wemo:{rule.get('wemo_host')}"
                                elif action_type == "daikin_fan":
                                    kasa_target = f"daikin:{rule.get('daikin_device_id', 'all')}:{rule.get('daikin_fan_mode', 'schedule')}"
                                elif action_type == "daikin_temp":
                                    kasa_target = f"daikin_temp:{rule.get('daikin_device_id', 'all')}:{rule.get('daikin_temp_mode', 'offset')}"
                                elif action_type == "midea_dehumidifier":
                                    kasa_target = f"midea:{rule.get('midea_device_id', 'all')}:{rule.get('action', 'off')}"
                                elif action_type == "sinope_mode":
                                    kasa_target = f"sinope_mode:{rule.get('sinope_location_id', 'maison')}:{rule.get('action', 'away')}"
                                else:
                                    kasa_target = f"setting:{rule.get('setting', 'battery_saving')}"
                                self._firing_recorder(
                                    rule_id=rule["id"],
                                    rule_name=rule.get("name"),
                                    action=rule["action"],
                                    kasa_host=kasa_target,
                                    jackery_sn=target_sn or rule.get("airthings_device_sn"),
                                    soc_at_fire=float(soc) if soc is not None else None,
                                    operator=op,
                                    threshold=thresh,
                                    fired_at=int(ts),
                                )
                            except Exception as e:
                                log.warning(
                                    "Automation firing audit-log write failed for %s: %s",
                                    rule["name"], e,
                                )
                    except Exception as e:
                        rule["last_error"] = str(e)
                        # Leave last_state unchanged so we retry on the next
                        # poll. Avoids the "stuck failed rule" footgun where
                        # one transient error means the rule never fires
                        # again until the battery exits and re-enters range.
                        log.warning("Automation %s failed (will retry): %s",
                                    rule["name"], e)
                    dirty = True
                else:
                    if last != matches_now:
                        dirty = True  # state changed but didn't fire
                    rule["last_state"] = matches_now
            if dirty:
                self._save()
        return fired
