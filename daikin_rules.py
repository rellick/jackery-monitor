"""
Per-device Air Circulation Rules Engine for Daikin One Smart Thermostats.

Rules persist to /data/daikin-rules.json.
Each thermostat has:
  - an IANA timezone (default: America/Toronto)
  - a master `rules_enabled` toggle
  - an ordered priority list of rules (first matching rule applies)
  - an optional `fallback` action when no rule matches

Supported rule conditions:
  - Outdoor temperature (°C): <, <=, >, >=, between (min..max)
  - Indoor temperature (°C): <, <=, >, >=, between (min..max)
  - Indoor / Outdoor humidity (%): <, <=, >, >=, between (min..max)
  - Time of day window (HH:MM to HH:MM, supporting overnight windows) & days of week (1=Mon..7=Sun)
  - Occupancy state: any, home, away
  - HVAC mode: any, heat, cool, auto, active (heating/cooling enabled), off

Supported rule actions:
  - Duration per hour (`duration_min`): 0 (Off/Auto), 5, 15, 30, 45, or 60 min/h
  - Fan circulation mode (`fan_circulate`): 0 (Auto), 1 (Always On 60m/h), 2 (Schedule 5/15/30/45/60m/h)
  - Fan circulation speed (`fan_circulate_speed`): 0 (Low), 1 (Medium), 2 (High)
  - Thermostat schedule window (`fan_circulate_start`, `fan_circulate_stop`): default 00:00 to 23:45
"""

from __future__ import annotations

from datetime import datetime
import copy
import json
import logging
import os
import threading
import time
import uuid
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import automation
import daikin_client
import locations

log = logging.getLogger("daikin.rules")

RULES_FILE = os.environ.get("JACKERY_DAIKIN_RULES_FILE", "/data/daikin-rules.json")
DEFAULT_TIMEZONE = "America/Toronto"

VALID_NUM_OPS = ("any", "<", "<=", ">", ">=", "between")
VALID_OCCUPANCY = ("any", "home", "away")
VALID_HVAC_MODES = ("any", "heat", "cool", "auto", "active", "off")
VALID_PEAK_EVENTS = ("any", "active", "preheat", "scheduled", "upcoming", "recovery", "none")
VALID_DURATIONS_MIN = (0, 5, 15, 30, 45, 60)

SPEED_LABELS_FR = {0: "Faible", 1: "Moyenne", 2: "Élevée"}

# Runtime status per device_id so we don't thrash disk on every 60s evaluation tick
_runtime_status: dict[str, dict[str, Any]] = {}
_RULES_CACHE_LOCK = threading.Lock()
_RULES_CACHE: tuple[str, int, int, dict[str, dict[str, Any]]] | None = None


def _clean_time(val: Any, default: str = "00:00") -> str:
    """Normalize time string to 'HH:MM' format or return default."""
    if val is None:
        return default
    clean = str(val).strip()
    if not clean:
        return default
    parts = clean.split(":")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1])))
        return f"{h:02d}:{m:02d}"
    return default


def _clean_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        return round(float(val), 1)
    except (ValueError, TypeError):
        return None


def validate_timezone(tz_name: str | None) -> str:
    """Validate IANA timezone string or fallback to DEFAULT_TIMEZONE."""
    if not tz_name or not str(tz_name).strip():
        return DEFAULT_TIMEZONE
    clean = str(tz_name).strip()
    try:
        ZoneInfo(clean)
        return clean
    except (ZoneInfoNotFoundError, Exception) as e:
        raise ValueError(f"Invalid timezone '{clean}': {e}") from e


def load_all() -> dict[str, dict[str, Any]]:
    """Load all Daikin rules configurations from disk."""
    global _RULES_CACHE
    path = RULES_FILE
    with _RULES_CACHE_LOCK:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            _RULES_CACHE = None
            return {}
        except Exception as e:
            _RULES_CACHE = None
            log.warning("Failed to load Daikin rules from %s: %s", path, e)
            return {}
        cached = _RULES_CACHE
        if cached and cached[0] == path and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            return copy.deepcopy(cached[3])
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                out = data if isinstance(data, dict) else {}
                _RULES_CACHE = (path, st.st_mtime_ns, st.st_size, copy.deepcopy(out))
                return out
        except Exception as e:
            log.warning("Failed to load Daikin rules from %s: %s", path, e)
            return {}


def save_all(data: dict[str, Any]) -> None:
    """Save all Daikin rules configurations to disk atomically."""
    global _RULES_CACHE
    path = RULES_FILE
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, path)
        with _RULES_CACHE_LOCK:
            try:
                st = os.stat(path)
                _RULES_CACHE = (path, st.st_mtime_ns, st.st_size, copy.deepcopy(data))
            except OSError:
                _RULES_CACHE = None
    except Exception as e:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        log.error("Failed to save Daikin rules to %s: %s", path, e)
        raise


def _normalize_action(raw_act: dict[str, Any] | None) -> dict[str, Any]:
    act = raw_act if isinstance(raw_act, dict) else {}
    raw_dur = act.get("duration_min")
    if raw_dur is not None:
        try:
            dur_min = int(raw_dur)
        except (ValueError, TypeError):
            dur_min = 0
    else:
        fc = int(act.get("fan_circulate", 0) or 0)
        if fc == 0:
            dur_min = 0
        elif fc == 1:
            dur_min = 60
        else:
            dur_code = int(act.get("fan_circulate_duration", 2) or 2)
            dur_min = daikin_client.FAN_CIRCULATE_DURATION_MAP.get(dur_code, 15)

    if dur_min not in VALID_DURATIONS_MIN:
        dur_min = min(VALID_DURATIONS_MIN, key=lambda x: abs(x - dur_min))

    speed = max(0, min(2, int(act.get("fan_circulate_speed", 0) or 0)))
    start_time = _clean_time(act.get("fan_circulate_start"), "00:00")
    stop_time = _clean_time(act.get("fan_circulate_stop"), "23:45")

    if dur_min == 0:
        fan_circulate = 0
        dur_code = 0
    elif dur_min == 60:
        # Allow 60 min/h either as Always On (1) or full schedule window (2)
        req_fc = act.get("fan_circulate")
        fan_circulate = 2 if req_fc == 2 else 1
        dur_code = 0
    else:
        fan_circulate = 2
        dur_code = daikin_client.MINUTES_TO_DURATION_CODE.get(dur_min, 2)

    return {
        "duration_min": dur_min,
        "fan_circulate": fan_circulate,
        "fan_circulate_duration": dur_code,
        "fan_circulate_speed": speed,
        "fan_circulate_start": start_time,
        "fan_circulate_stop": stop_time,
    }


def _normalize_conditions(raw_cond: dict[str, Any] | None) -> dict[str, Any]:
    c = raw_cond if isinstance(raw_cond, dict) else {}

    def _norm_num_cond(prefix: str) -> tuple[str, float | None, float | None]:
        op = str(c.get(f"{prefix}_op") or "any").strip().lower()
        if op not in VALID_NUM_OPS:
            op = "any"
        val = _clean_float(c.get(f"{prefix}_val"))
        max_val = _clean_float(c.get(f"{prefix}_max"))
        if op == "any" or val is None:
            return "any", None, None
        if op == "between":
            if max_val is None:
                max_val = val
            if val > max_val:
                val, max_val = max_val, val
        return op, val, max_val

    t_out_op, t_out_val, t_out_max = _norm_num_cond("temp_outdoor")
    t_in_op, t_in_val, t_in_max = _norm_num_cond("temp_indoor")
    h_in_op, h_in_val, h_in_max = _norm_num_cond("hum_indoor")
    h_out_op, h_out_val, h_out_max = _norm_num_cond("hum_outdoor")
    radon_op, radon_val, radon_max = _norm_num_cond("radon")
    co2_op, co2_val, co2_max = _norm_num_cond("co2")
    voc_op, voc_val, voc_max = _norm_num_cond("voc")
    at_dev_sn = str(c.get("airthings_device_sn") or "any").strip() or "any"

    time_en = bool(c.get("time_enabled", False))
    start_time = _clean_time(c.get("start_time"), "07:00")
    end_time = _clean_time(c.get("end_time"), "22:00")

    raw_days = c.get("days", [1, 2, 3, 4, 5, 6, 7])
    days = [int(d) for d in raw_days if str(d).isdigit() and 1 <= int(d) <= 7] if isinstance(raw_days, list) else [1, 2, 3, 4, 5, 6, 7]
    if not days:
        days = [1, 2, 3, 4, 5, 6, 7]

    occ = str(c.get("occupancy") or "any").strip().lower()
    if occ not in VALID_OCCUPANCY:
        occ = "any"

    hvac = str(c.get("hvac_mode") or "any").strip().lower()
    if hvac not in VALID_HVAC_MODES:
        hvac = "any"

    peak_ev = str(c.get("peak_event") or "any").strip().lower()
    if peak_ev in ("in_progress", "inprogress", "during"):
        peak_ev = "active"
    if peak_ev not in VALID_PEAK_EVENTS:
        peak_ev = "any"

    return {
        "temp_outdoor_op": t_out_op,
        "temp_outdoor_val": t_out_val,
        "temp_outdoor_max": t_out_max,
        "temp_indoor_op": t_in_op,
        "temp_indoor_val": t_in_val,
        "temp_indoor_max": t_in_max,
        "hum_indoor_op": h_in_op,
        "hum_indoor_val": h_in_val,
        "hum_indoor_max": h_in_max,
        "hum_outdoor_op": h_out_op,
        "hum_outdoor_val": h_out_val,
        "hum_outdoor_max": h_out_max,
        "radon_op": radon_op,
        "radon_val": radon_val,
        "radon_max": radon_max,
        "co2_op": co2_op,
        "co2_val": co2_val,
        "co2_max": co2_max,
        "voc_op": voc_op,
        "voc_val": voc_val,
        "voc_max": voc_max,
        "airthings_device_sn": at_dev_sn,
        "time_enabled": time_en,
        "start_time": start_time,
        "end_time": end_time,
        "days": days,
        "occupancy": occ,
        "hvac_mode": hvac,
        "peak_event": peak_ev,
    }


def get_rules(device_id: str) -> dict[str, Any]:
    """Retrieve air circulation rules configuration and live status for a thermostat."""
    dev_id = str(device_id).strip().removeprefix("daikin_")
    all_data = load_all()
    item = all_data.get(dev_id) or all_data.get(f"daikin_{dev_id}") or {}

    tz_str = item.get("timezone", DEFAULT_TIMEZONE)
    try:
        ZoneInfo(tz_str)
    except Exception:
        tz_str = DEFAULT_TIMEZONE

    raw_fb = item.get("fallback") if isinstance(item.get("fallback"), dict) else {}
    fb_act = _normalize_action(raw_fb)
    fallback = {
        "enabled": bool(raw_fb.get("enabled", False)),
        **fb_act,
    }

    clean_rules: list[dict[str, Any]] = []
    for idx, r in enumerate(item.get("rules", [])):
        if not isinstance(r, dict):
            continue
        clean_rules.append({
            "id": str(r.get("id") or f"rule_{uuid.uuid4().hex[:8]}"),
            "name": str(r.get("name") or f"Règle {idx + 1}"),
            "enabled": bool(r.get("enabled", True)),
            "conditions": _normalize_conditions(r.get("conditions")),
            "action": _normalize_action(r.get("action")),
        })

    rt = _runtime_status.get(dev_id) or {}
    return {
        "device_id": dev_id,
        "timezone": tz_str,
        "rules_enabled": bool(item.get("rules_enabled", False)),
        "fallback": fallback,
        "rules": clean_rules,
        "active_rule_id": rt.get("active_rule_id", item.get("active_rule_id")),
        "active_rule_name": rt.get("active_rule_name", item.get("active_rule_name")),
        "last_evaluated_ts": rt.get("last_evaluated_ts", item.get("last_evaluated_ts")),
        "last_applied_ts": rt.get("last_applied_ts", item.get("last_applied_ts")),
        "last_applied_summary": rt.get("last_applied_summary", item.get("last_applied_summary")),
    }


def set_rules(device_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and save air circulation rules for a thermostat."""
    dev_id = str(device_id).strip().removeprefix("daikin_")
    tz_str = validate_timezone(payload.get("timezone", DEFAULT_TIMEZONE))
    rules_enabled = bool(payload.get("rules_enabled", False))

    raw_fb = payload.get("fallback") if isinstance(payload.get("fallback"), dict) else {}
    fb_act = _normalize_action(raw_fb)
    fallback = {
        "enabled": bool(raw_fb.get("enabled", False)),
        **fb_act,
    }

    clean_rules: list[dict[str, Any]] = []
    for idx, r in enumerate(payload.get("rules", [])):
        if not isinstance(r, dict):
            continue
        r_id = str(r.get("id") or f"rule_{uuid.uuid4().hex[:8]}")
        r_name = str(r.get("name") or f"Règle {idx + 1}").strip() or f"Règle {idx + 1}"
        r_en = bool(r.get("enabled", True))
        clean_rules.append({
            "id": r_id,
            "name": r_name,
            "enabled": r_en,
            "conditions": _normalize_conditions(r.get("conditions")),
            "action": _normalize_action(r.get("action")),
        })

    all_data = load_all()
    existing = all_data.get(dev_id) or {}
    all_data.pop(f"daikin_{dev_id}", None)
    all_data[dev_id] = {
        "device_id": dev_id,
        "timezone": tz_str,
        "rules_enabled": rules_enabled,
        "fallback": fallback,
        "rules": clean_rules,
        "active_rule_id": existing.get("active_rule_id"),
        "active_rule_name": existing.get("active_rule_name"),
        "last_evaluated_ts": existing.get("last_evaluated_ts"),
        "last_applied_ts": existing.get("last_applied_ts"),
        "last_applied_summary": existing.get("last_applied_summary"),
    }
    if not rules_enabled:
        all_data[dev_id]["active_rule_id"] = None
        all_data[dev_id]["active_rule_name"] = None
        if dev_id in _runtime_status:
            _runtime_status[dev_id]["active_rule_id"] = None
            _runtime_status[dev_id]["active_rule_name"] = None

    save_all(all_data)
    return get_rules(dev_id)


def _match_numeric(op: str, val: float | None, max_val: float | None, measured: float | None) -> bool:
    if op == "any" or val is None:
        return True
    if measured is None:
        return False
    m = float(measured)
    if op == "<":
        return m < val
    if op == "<=":
        return m <= val
    if op == ">":
        return m > val
    if op == ">=":
        return m >= val
    if op == "between":
        hi = max_val if max_val is not None else val
        return val <= m <= hi
    return True


def _match_time_window(cond: dict[str, Any], local_now: datetime) -> bool:
    if not cond.get("time_enabled"):
        return True
    start_time = _clean_time(cond.get("start_time"), "07:00")
    end_time = _clean_time(cond.get("end_time"), "22:00")
    days = cond.get("days") or [1, 2, 3, 4, 5, 6, 7]

    current_iso_day = local_now.isoweekday()
    prev_iso_day = (current_iso_day - 2) % 7 + 1
    current_hm = local_now.strftime("%H:%M")

    if start_time == end_time:
        return current_iso_day in days
    if end_time > start_time:
        return (current_iso_day in days) and (start_time <= current_hm < end_time)
    else:
        # Overnight window (e.g., 22:00 to 07:00)
        if current_iso_day in days and current_hm >= start_time:
            return True
        if prev_iso_day in days and current_hm < end_time:
            return True
        return False


def _resolve_airthings_metric(
    dev: dict[str, Any],
    airthings_devices: list[dict[str, Any]] | None,
    target_sn: str,
    metric_key: str,
    dev_fallback_key: str,
) -> float | None:
    if dev.get(dev_fallback_key) is not None and (not airthings_devices or target_sn == "any"):
        try:
            return float(dev[dev_fallback_key])
        except (ValueError, TypeError):
            pass

    if not airthings_devices:
        return None

    clean_target = (target_sn or "any").strip()
    if clean_target and clean_target != "any":
        raw_target = clean_target.removeprefix("airthings_")
        for at in airthings_devices:
            if not isinstance(at, dict):
                continue
            if str(at.get("device_sn") or "") == clean_target or str(at.get("id") or "") == raw_target:
                v = at.get(metric_key)
                return float(v) if v is not None else None
        return None

    dev_loc = str(dev.get("location_id") or "maison").strip().lower()
    loc_vals: list[float] = []
    all_vals: list[float] = []
    for at in airthings_devices:
        if not isinstance(at, dict) or not at.get("online", True):
            continue
        v = at.get(metric_key)
        if v is None:
            continue
        try:
            fv = float(v)
        except (ValueError, TypeError):
            continue
        all_vals.append(fv)
        if str(at.get("location_id") or "maison").strip().lower() == dev_loc:
            loc_vals.append(fv)

    if loc_vals:
        return max(loc_vals)
    if all_vals:
        return max(all_vals)
    return None


def _match_rule(
    rule: dict[str, Any],
    dev: dict[str, Any],
    local_now: datetime,
    airthings_devices: list[dict[str, Any]] | None = None,
    hilo_challenges: list[dict[str, Any]] | None = None,
) -> bool:
    if not rule.get("enabled", True):
        return False
    cond = rule.get("conditions") or {}

    # 1. Outdoor temperature
    if not _match_numeric(
        cond.get("temp_outdoor_op", "any"),
        cond.get("temp_outdoor_val"),
        cond.get("temp_outdoor_max"),
        dev.get("temp_outdoor_c"),
    ):
        return False

    # 2. Indoor temperature
    if not _match_numeric(
        cond.get("temp_indoor_op", "any"),
        cond.get("temp_indoor_val"),
        cond.get("temp_indoor_max"),
        dev.get("temp_indoor_c"),
    ):
        return False

    # 3. Indoor humidity
    if not _match_numeric(
        cond.get("hum_indoor_op", "any"),
        cond.get("hum_indoor_val"),
        cond.get("hum_indoor_max"),
        dev.get("hum_indoor"),
    ):
        return False

    # 4. Outdoor humidity
    if not _match_numeric(
        cond.get("hum_outdoor_op", "any"),
        cond.get("hum_outdoor_val"),
        cond.get("hum_outdoor_max"),
        dev.get("hum_outdoor"),
    ):
        return False

    # 4b. Airthings Radon (Bq/m³), CO2 (ppm), VOC (ppb)
    at_target_sn = str(cond.get("airthings_device_sn") or "any")
    radon_op = cond.get("radon_op", "any")
    if radon_op != "any":
        measured_radon = _resolve_airthings_metric(
            dev, airthings_devices, at_target_sn, "radon_short_term_bq", "radon_bq"
        )
        if not _match_numeric(
            radon_op,
            cond.get("radon_val"),
            cond.get("radon_max"),
            measured_radon,
        ):
            return False

    co2_op = cond.get("co2_op", "any")
    if co2_op != "any":
        measured_co2 = _resolve_airthings_metric(
            dev, airthings_devices, at_target_sn, "co2_ppm", "co2_ppm"
        )
        if not _match_numeric(
            co2_op,
            cond.get("co2_val"),
            cond.get("co2_max"),
            measured_co2,
        ):
            return False

    voc_op = cond.get("voc_op", "any")
    if voc_op != "any":
        measured_voc = _resolve_airthings_metric(
            dev, airthings_devices, at_target_sn, "voc_ppb", "voc_ppb"
        )
        if not _match_numeric(
            voc_op,
            cond.get("voc_val"),
            cond.get("voc_max"),
            measured_voc,
        ):
            return False

    # 5. Time of day & day of week
    if not _match_time_window(cond, local_now):
        return False

    # 6. Occupancy mode (Home / Away)
    occ_target = cond.get("occupancy", "any")
    if occ_target in ("home", "away"):
        if dev.get("geofencing_away") is not None:
            dev_occ = "away" if dev.get("geofencing_away") else "home"
        else:
            loc_id = (dev.get("location_id") or "maison").lower()
            loc_obj = locations.get_location(loc_id) or {}
            dev_occ = str(loc_obj.get("daikin_occupancy_mode") or "home").lower()
        if dev_occ != occ_target:
            return False

    # 7. HVAC Operating Mode
    hvac_target = cond.get("hvac_mode", "any")
    if hvac_target != "any":
        mode_int = int(dev.get("mode") if dev.get("mode") is not None else 0)
        if hvac_target == "off" and mode_int != 0:
            return False
        elif hvac_target == "heat" and mode_int not in (1, 4):
            return False
        elif hvac_target == "cool" and mode_int != 2:
            return False
        elif hvac_target == "auto" and mode_int != 3:
            return False
        elif hvac_target == "active" and mode_int == 0:
            return False

    # 8. Hilo / Hydro-Québec Peak Event Phase
    peak_target = str(cond.get("peak_event") or "any").strip().lower()
    if peak_target != "any":
        loc_id = str(dev.get("location_id") or "maison").strip().lower() or None
        if not automation.evaluate_peak_event_condition(
            val=peak_target,
            op="=",
            hilo_challenges=hilo_challenges,
            now_ts=local_now.timestamp(),
            location_id=loc_id,
        ):
            return False

    return True


def format_action_summary(action: dict[str, Any]) -> str:
    dur = int(action.get("duration_min", 0) or 0)
    spd = int(action.get("fan_circulate_speed", 0) or 0)
    spd_label = SPEED_LABELS_FR.get(spd, "Faible")
    if dur <= 0:
        return "Auto (0 min/h)"
    if dur >= 60 and int(action.get("fan_circulate", 1)) == 1:
        return f"Continu 60 min/h ({spd_label})"
    return f"{dur} min/h ({spd_label})"


def _device_matches_action(dev: dict[str, Any], action: dict[str, Any]) -> bool:
    """Return True if thermostat's current fan circulation state already matches `action`."""
    target_fc = int(action.get("fan_circulate", 0))
    cur_fc = int(dev.get("fan_circulate", 0) or 0)
    if cur_fc != target_fc:
        return False
    if target_fc == 0:
        return True

    target_spd = int(action.get("fan_circulate_speed", 0))
    cur_spd = int(dev.get("fan_circulate_speed", 0) or 0)
    if cur_spd != target_spd:
        return False

    if target_fc == 2:
        target_dur = int(action.get("fan_circulate_duration", 0))
        cur_dur = int(dev.get("fan_circulate_duration", 0) or 0)
        if cur_dur != target_dur:
            return False
        target_start = daikin_client._hhmm_to_slot(action.get("fan_circulate_start", "00:00"), 0)
        target_stop = daikin_client._hhmm_to_slot(action.get("fan_circulate_stop", "23:45"), 95)
        cur_start = int(dev.get("fan_circulate_start_slot", 0) or 0)
        cur_stop = int(dev.get("fan_circulate_stop_slot", 95) or 95)
        if cur_start != target_start or cur_stop != target_stop:
            return False

    return True


async def evaluate_device_rules(
    client: daikin_client.DaikinClient,
    dev: dict[str, Any],
    force_apply: bool = False,
    airthings_devices: list[dict[str, Any]] | None = None,
    hilo_challenges: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate configured rules for a single Daikin thermostat and apply if needed."""
    dev_id = str(dev.get("id") or "").strip().removeprefix("daikin_")
    if not dev_id:
        return {"evaluated": False, "reason": "missing_device_id"}

    cfg = get_rules(dev_id)
    now_ts = time.time()
    rt = _runtime_status.setdefault(dev_id, {})
    rt["last_evaluated_ts"] = now_ts

    if not cfg.get("rules_enabled"):
        rt["active_rule_id"] = None
        rt["active_rule_name"] = None
        return {"evaluated": False, "reason": "rules_disabled", "config": get_rules(dev_id)}

    # Do not interrupt active Air Clean (Purification d'air) session
    air_clean = dev.get("air_clean") or client.get_air_clean_state(dev_id)
    if isinstance(air_clean, dict) and air_clean.get("active"):
        return {
            "evaluated": False,
            "reason": "air_clean_active",
            "config": get_rules(dev_id),
        }

    tz_str = cfg.get("timezone", DEFAULT_TIMEZONE)
    try:
        tz = ZoneInfo(tz_str)
    except Exception:
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    local_now = datetime.now(tz)

    matched_id: str | None = None
    matched_name: str | None = None
    matched_action: dict[str, Any] | None = None

    for rule in cfg.get("rules", []):
        if _match_rule(
            rule,
            dev,
            local_now,
            airthings_devices=airthings_devices,
            hilo_challenges=hilo_challenges,
        ):
            matched_id = rule["id"]
            matched_name = rule["name"]
            matched_action = rule["action"]
            break

    if matched_action is None:
        fb = cfg.get("fallback") or {}
        if fb.get("enabled"):
            matched_id = "fallback"
            matched_name = "Par défaut (aucune règle correspondante)"
            matched_action = _normalize_action(fb)

    rt["active_rule_id"] = matched_id
    rt["active_rule_name"] = matched_name

    if matched_action is None:
        return {
            "evaluated": True,
            "matched": False,
            "applied": False,
            "config": get_rules(dev_id),
        }

    already_matches = _device_matches_action(dev, matched_action)
    if already_matches and not force_apply:
        return {
            "evaluated": True,
            "matched": True,
            "applied": False,
            "active_rule_id": matched_id,
            "active_rule_name": matched_name,
            "action": matched_action,
            "config": get_rules(dev_id),
        }

    summary = f"{matched_name} → {format_action_summary(matched_action)}"
    log.info("Applying Daikin circulation rule for %s: %s", dev_id, summary)

    res = await client.set_fan(
        device_id=dev_id,
        fan_circulate=int(matched_action["fan_circulate"]),
        fan_circulate_speed=int(matched_action["fan_circulate_speed"]),
        fan_circulate_duration=int(matched_action["fan_circulate_duration"]),
        fan_circulate_start=matched_action.get("fan_circulate_start", "00:00"),
        fan_circulate_stop=matched_action.get("fan_circulate_stop", "23:45"),
    )

    rt["last_applied_ts"] = now_ts
    rt["last_applied_summary"] = summary

    # Persist last applied state to disk
    try:
        all_data = load_all()
        if dev_id in all_data:
            all_data[dev_id]["active_rule_id"] = matched_id
            all_data[dev_id]["active_rule_name"] = matched_name
            all_data[dev_id]["last_evaluated_ts"] = now_ts
            all_data[dev_id]["last_applied_ts"] = now_ts
            all_data[dev_id]["last_applied_summary"] = summary
            save_all(all_data)
    except Exception as e:
        log.debug("Failed persisting Daikin rule status for %s: %s", dev_id, e)

    return {
        "evaluated": True,
        "matched": True,
        "applied": True,
        "active_rule_id": matched_id,
        "active_rule_name": matched_name,
        "action": matched_action,
        "result": res,
        "config": get_rules(dev_id),
    }


async def check_and_execute_rules(
    client: daikin_client.DaikinClient,
    airthings_devices: list[dict[str, Any]] | None = None,
    hilo_challenges: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate rules across all cached Daikin thermostats."""
    devs = client.get_cached_devices()
    applied_list: list[dict[str, Any]] = []
    for dev in devs:
        try:
            res = await evaluate_device_rules(
                client,
                dev,
                airthings_devices=airthings_devices,
                hilo_challenges=hilo_challenges,
            )
            if res.get("applied"):
                applied_list.append(res)
        except Exception as e:
            log.warning("Failed evaluating Daikin rules for %s: %s", dev.get("id"), e)
    return applied_list
