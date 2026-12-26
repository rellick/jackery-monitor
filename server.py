"""
Jackery 5000 Plus Monitor — local web app.

FastAPI backend that:
  • talks to the device through a pluggable backend (mock / docker bridge)
  • polls battery / power / output status every 10 s
  • exposes a JSON API + WebSocket stream
  • keeps an in-memory ring buffer of the last N samples for the UI chart

Backend selection (env vars):
  BACKEND=mock              -> synthetic telemetry, no hardware
  BACKEND=bridge            -> talks to bridge.py over TCP (host bridge proxies the Jackery cloud)
  BRIDGE_URL=host:port      -> bridge endpoint (default host.docker.internal:8766)
  JACKERY_MOCK=1            -> shorthand for BACKEND=mock

Run:    python server.py
Mock:   JACKERY_MOCK=1 python server.py
Docker: see docker-compose.yml
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import advisor_routes
import api_auth
import auth
import automation
import backoff as _backoff
import backup
import backup_creds
import backup_discover
import cost as cost_module
import energy_db
import forecaster
import inverter_watchdog
import daikin_client
import daikin_creds
import daikin_rules
import hilo_client
import hilo_creds
import kasa_client
import kasa_creds
import location as device_location
import locations
import notifications
import rescue
import settings as user_settings
import sinope_client
import sinope_creds
import smart_charge
import solar_charge
import midea_client
import midea_creds
import midea_schedule
import thinq_client
import thinq_creds
import tesla_client
import tesla_creds
import airthings_client
import airthings_creds
import weather_client
import wemo_client
import myq_client
import myq_creds
from automation import AutomationEngine, AutomationError
from device_client import (
    DeviceClient,
    DeviceClientError,
    DeviceInfo,
    device_type_for,
    make_client,
)
from energy_db import EnergyDB, _start_of_day
from kasa_devices import KasaRegistry
from myq_devices import MyQRegistry
from wemo_devices import WemoRegistry

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jackery-monitor")

# ---------- config ----------
WEB_DIR = Path(__file__).parent / "web"
# Live chart shows the last N hours by appending one in-memory sample per
# LIVE_CHART_INTERVAL_S (independent of how often we poll the bridge — the
# poll cadence is for the energy aggregator and live KPIs). The deque is
# sized for exactly that span; the chart label and storage agree.
LIVE_CHART_HOURS = 72
LIVE_CHART_INTERVAL_S = 60
HISTORY_LIMIT = (LIVE_CHART_HOURS * 3600) // LIVE_CHART_INTERVAL_S
# Per-expansion-battery refresh cadence. The bridge subscribes to MQTT
# SubDevicePropertyChange pushes and serves packs from memory, so the
# server can poll the bridge every iteration cheaply — there's no cloud
# HTTP cost. Setting this to 0 means "every poll iteration".
BATTERY_PACK_REFRESH_S = 0
# DB persistence cadence — writing every iteration would be 4 rows/min
# for no analytical gain; daily-learning queries only need ~minute
# resolution. Cache stays fresh; only the DB write is throttled.
BATTERY_PACK_DB_PERSIST_S = 300
# Local hour-of-day for the daily Claude advisor review. Lives in
# user_settings ("advisor_trigger_hour") so it's editable from the
# Settings page without a container restart. Env-var fallback
# (JACKERY_ADVISOR_HOUR) handled automatically by settings.py.

# When the forecaster's behavior changes in a way that invalidates older
# saved predictions, bump this timestamp to the deploy time of the fix.
# The /api/forecast/accuracy endpoint exposes a "post-fix" summary using
# this as a `made_at` floor so the dashboard headline reflects current
# model behavior instead of being dragged down by stale rows that age
# out over 14 days. Most recent bump: align hourly weather intervals and
# account for the partial first forecast hour. Set conservatively after
# the expected deployment time so pre-deploy predictions stay excluded.
# Override via env var when shipping new fixes if updating in code is
# inconvenient.
FORECASTER_BREAKING_CHANGE_TS = int(
    os.environ.get("JACKERY_FORECASTER_CUTOFF_TS", "1790184600")
)

# When cloud telemetry hasn't been refreshed by the bridge in this many
# seconds we surface a WebSocket alert + sticky banner so the user
# notices BEFORE the watchdog auto-recovers. 8 min is a hair under the
# bridge watchdog's 10min restart threshold — gives the user a heads-up
# while recovery is still pending, not after the fact. Skips when the
# user has paused polling or the session is in contested cooldown.
CLOUD_STALL_ALERT_S = 8 * 60

# Cloudy-tomorrow guard horizon for solar_charge: how far ahead the
# with-diversion forecast's minimum SOC must stay above comfort_low
# before the controller is allowed to divert. 36h covers tonight + the
# whole next day's recharge + into the following evening, so an evening
# car-charge decision "sees" a forecast-cloudy tomorrow instead of
# assuming a sunny refill.
SC_GUARD_HORIZON_S = 36 * 3600

# Per-browser "viewing this Jackery" preference. Independent of the bridge's
# active-device (which the worker manages), so two browsers can look at
# different Jackerys at the same time without stomping each other. Plain
# device_id stored in the cookie — server validates against the current
# account's known devices on every read, so a stale cookie just falls back
# to the bridge-active view.
VIEW_DEVICE_COOKIE = "view_device_id"
VIEW_DEVICE_COOKIE_TTL_S = 365 * 24 * 3600


# ---------- app state ----------
class AppState:
    def __init__(self) -> None:
        self.client: DeviceClient = make_client()
        self.device: DeviceInfo | None = None
        self.energy = EnergyDB()
        self.last_status: dict[str, Any] | None = None
        self.last_update_ts: float | None = None
        self.history: deque[dict[str, Any]] = deque(maxlen=HISTORY_LIMIT)
        # Last append timestamp so we sample the live chart exactly every
        # LIVE_CHART_INTERVAL_S regardless of how fast we poll the bridge.
        self.last_history_ts: float = 0.0
        # Set the first time we hydrate the deque from the energy DB after
        # startup so a container restart doesn't blank the chart.
        self.history_hydrated: bool = False
        self.connection_status = "disconnected"   # disconnected | scanning | connecting | connected | error
        self.connection_error: str | None = None
        self.low_battery_alerted = False
        # Edge-triggered flag for the cloud-stalled alert. Fires the first
        # time we detect cloud telemetry has been stale beyond
        # CLOUD_STALL_ALERT_S; resets when fresh telemetry returns. Without
        # this we'd spam an alert every poll cycle once the bridge stalls.
        self.cloud_stalled_alerted = False
        self.poll_task: asyncio.Task | None = None
        # WebSocket -> {view_id, auth_token} captured at connect time.
        # `view_id` may be None for clients that haven't picked a device
        # (they default to bridge-active). `auth_token` uniquely
        # identifies a browser session — used by /api/view/select_device
        # to bump ONLY the requester's WSes when their cookie changes,
        # without disturbing other browsers that happened to share the
        # same prior view selection. Each broadcast renders status once
        # per unique view_id and fans out to the matching clients.
        self.ws_clients: dict[WebSocket, dict[str, Any]] = {}
        self.last_source: str | None = None
        self.last_cloud_meta: dict | None = None
        # Per-expansion-battery cache. Refreshed every BATTERY_PACK_REFRESH_S
        # by the poll loop so the UI gets near-realtime per-pack SOC without
        # hammering the cloud. Populated only when the active device has
        # at least one expansion battery.
        # Per-device pack cache. Keys are device SNs; values are the cloud's
        # raw pack-list shape. Devices without expansion packs (e.g. the
        # HomePower 3000) just stay missing from the dict so the UI knows
        # to hide the card for them.
        self.battery_packs_by_sn: dict[str, list[dict]] = {}
        self.last_packs_ts_by_sn: dict[str, float] = {}
        # Last DB-persist timestamp, separate from in-memory cache refresh.
        self.last_packs_db_ts_by_sn: dict[str, float] = {}
        # Last advisor-review timestamp per device, so the daily loop
        # doesn't re-fire on container restart within the same window.
        self.last_advisor_run_by_sn: dict[str, float] = {}
        self.advisor_task: asyncio.Task | None = None
        # Per-device fire-and-forget review job state. Reviews can run
        # 60-180s under adaptive thinking + multi-turn tool calls, well
        # past Cloudflare/proxy timeouts, so /api/algorithm/review_now
        # returns 202 immediately and the UI polls /review_status.
        # Shape: device_sn -> {status, started_at, finished_at, result, error}.
        self.advisor_jobs: dict[str, dict[str, Any]] = {}
        # Battery-SOC automation engine — rules persisted to /data/automation.json,
        # evaluated each poll cycle, edge-triggered so a rule fires once per
        # threshold crossing instead of every single poll. Each successful
        # firing writes an audit row via record_automation_fire so the
        # Automation tab's "View history" view + duration calculations have
        # a real persisted log to work from.
        async def _set_automation_device_setting(setting: str, value: Any, *, device_sn: str | None = None):
            setter = getattr(state.client, "set_setting", None)
            if not setter:
                raise RuntimeError("Backend does not support device settings")
            if device_sn and str(device_sn).strip().lower() == "all":
                target_sns: set[str] = set()
                cloud = state.last_cloud_meta or {}
                if isinstance(cloud, dict):
                    for d in cloud.get("devices") or []:
                        sn = str(d.get("device_sn") or "").strip()
                        if sn:
                            target_sns.add(sn)
                    for sn in (cloud.get("devices_telemetry") or {}).keys():
                        if sn:
                            target_sns.add(str(sn).strip())
                if state.device and state.device.device_sn:
                    target_sns.add(str(state.device.device_sn).strip())
                if not target_sns:
                    non_jackery_prefixes = (
                        "sinope_", "daikin_", "hilo_", "thinq_", "midea_",
                        "tesla_", "airthings_", "kasa_", "wemo_", "myq_",
                    )
                    for d in state.energy.list_devices():
                        sn = str(d.get("device_sn") or "").strip()
                        brand = str(d.get("brand") or "").strip().lower()
                        if sn and not sn.startswith(non_jackery_prefixes) and brand in ("", "jackery"):
                            target_sns.add(sn)
                if not target_sns:
                    return await setter(setting, value, device_sn=None)
                results = []
                last_err: Exception | None = None
                for sn in sorted(target_sns):
                    try:
                        res = await setter(setting, value, device_sn=sn)
                        results.append({"device_sn": sn, "result": res})
                    except Exception as e:
                        log.warning("automation set_setting(%s=%s) failed on %s: %s", setting, value, sn, e)
                        last_err = e
                if not results and last_err is not None:
                    raise last_err
                return results
            return await setter(setting, value, device_sn=device_sn)

        async def _set_automation_daikin_fan(rule: dict):
            if not getattr(state, "daikin", None):
                raise RuntimeError("Daikin client not initialized")
            target_id = str(rule.get("daikin_device_id") or "all").strip()
            cached = state.daikin.get_cached_devices()
            if not cached and daikin_creds.has_credentials():
                cached = await state.daikin.poll_all_devices()
            if target_id and target_id.lower() != "all":
                clean_target = target_id.removeprefix("daikin_")
                targets = [d for d in cached if str(d.get("id")) == clean_target or str(d.get("device_sn")) == target_id]
                if not targets:
                    targets = [{"id": clean_target}]
            else:
                targets = cached
            if not targets:
                raise RuntimeError("No Daikin thermostats available")

            fan_mode = str(rule.get("daikin_fan_mode") or rule.get("action") or "schedule").strip().lower()
            dur_min = int(rule.get("daikin_duration_min") if rule.get("daikin_duration_min") is not None else 45)
            speed = int(rule.get("daikin_fan_speed") if rule.get("daikin_fan_speed") is not None else 1)

            results = []
            for d in targets:
                did = str(d.get("id") or "").removeprefix("daikin_")
                if not did:
                    continue
                if fan_mode == "air_clean":
                    res = await state.daikin.start_air_clean(device_id=did)
                elif fan_mode == "air_clean_stop":
                    res = await state.daikin.stop_air_clean(device_id=did, revert_fan=True)
                elif fan_mode in ("off", "auto") or dur_min <= 0:
                    state.daikin.cancel_air_clean(did)
                    res = await state.daikin.set_fan(device_id=did, fan_circulate=0, fan_circulate_speed=speed)
                elif fan_mode == "always_on" or dur_min >= 60:
                    state.daikin.cancel_air_clean(did)
                    res = await state.daikin.set_fan(
                        device_id=did, fan_circulate=1, fan_circulate_speed=speed, fan_circulate_duration_min=60
                    )
                else:
                    state.daikin.cancel_air_clean(did)
                    res = await state.daikin.set_fan(
                        device_id=did,
                        fan_circulate=2,
                        fan_circulate_speed=speed,
                        fan_circulate_duration_min=dur_min,
                        fan_circulate_start="00:00",
                        fan_circulate_stop="23:45",
                    )
                results.append(res)
            await broadcast_status("telemetry")
            return results

        async def _set_automation_daikin_temp(rule: dict):
            if not getattr(state, "daikin", None):
                raise RuntimeError("Daikin client not initialized")
            target_id = str(rule.get("daikin_device_id") or "all").strip()
            cached = state.daikin.get_cached_devices()
            if not cached and daikin_creds.has_credentials():
                cached = await state.daikin.poll_all_devices()
            if target_id and target_id.lower() != "all":
                clean_target = target_id.removeprefix("daikin_")
                targets = [d for d in cached if str(d.get("id")) == clean_target or str(d.get("device_sn")) == target_id]
                if not targets:
                    targets = [{"id": clean_target}]
            else:
                targets = cached
            if not targets:
                raise RuntimeError("No Daikin thermostats available")

            baseline_file = os.environ.get("JACKERY_DAIKIN_PEAK_BASELINE_FILE", "/data/daikin-peak-baseline.json")
            baselines: dict[str, dict[str, Any]] = {}
            if os.path.exists(baseline_file):
                try:
                    with open(baseline_file, "r", encoding="utf-8") as bf:
                        loaded = json.load(bf)
                        if isinstance(loaded, dict):
                            baselines = loaded
                except Exception as e:
                    log.debug("Failed reading Daikin peak baseline file: %s", e)

            def _save_baselines() -> None:
                try:
                    os.makedirs(os.path.dirname(baseline_file) or ".", exist_ok=True)
                    with open(baseline_file, "w", encoding="utf-8") as bf:
                        json.dump(baselines, bf, indent=2)
                except Exception as e:
                    log.warning("Failed saving Daikin peak baseline file: %s", e)

            temp_mode = str(rule.get("daikin_temp_mode") or "offset").strip().lower()
            now_ts = time.time()
            results = []

            for d in targets:
                did = str(d.get("id") or "").removeprefix("daikin_")
                if not did:
                    continue
                cur_mode = int(d.get("mode") if d.get("mode") is not None else 1)
                if cur_mode == 0:
                    cur_mode = 1
                cur_heat = float(d.get("heat_setpoint_c") if d.get("heat_setpoint_c") is not None else 21.0)
                cur_cool = float(d.get("cool_setpoint_c") if d.get("cool_setpoint_c") is not None else 24.0)

                if temp_mode == "offset":
                    delta = float(rule.get("daikin_temp_delta") or 0.0)
                    existing_base = baselines.get(did)
                    if not isinstance(existing_base, dict) or (now_ts - float(existing_base.get("saved_at") or 0)) > 18 * 3600:
                        is_away = bool(
                            d.get("geofencing_away")
                            or (d.get("state_details") or {}).get("geofencing_away")
                        )
                        existing_base = {
                            "mode": cur_mode,
                            "heat_setpoint_c": cur_heat,
                            "cool_setpoint_c": cur_cool,
                            "schedule_enabled": bool(d.get("schedule_enabled", False)),
                            "is_away": is_away,
                            "saved_at": now_ts,
                        }
                        baselines[did] = existing_base
                        _save_baselines()
                    base_heat = float(existing_base.get("heat_setpoint_c", cur_heat))
                    base_cool = float(existing_base.get("cool_setpoint_c", cur_cool))
                    target_heat = round((base_heat + delta) * 2.0) / 2.0
                    res = await state.daikin.set_msp(
                        device_id=did,
                        mode=cur_mode,
                        heat_setpoint=target_heat,
                        cool_setpoint=base_cool,
                    )
                    results.append(res)
                elif temp_mode == "restore":
                    existing_base = baselines.pop(did, None)
                    _save_baselines()
                    was_away = bool(existing_base.get("is_away")) if isinstance(existing_base, dict) else False
                    if was_away:
                        # Scénario 1: En mode absent au début de la pointe -> reprendre en mode absent
                        log.info("Daikin %s restore: resuming Away mode (was in Away mode before peak)", did)
                        res = await state.daikin.set_away(did, True)
                    else:
                        # Scénario 2: Autre réglage au début de la pointe -> reprendre avec l'horaire programmé
                        log.info("Daikin %s restore: resuming programmed schedule (standard resumption)", did)
                        res = await state.daikin.set_schedule(did, True)
                    results.append(res)
                else:
                    # absolute setpoint
                    baselines.pop(did, None)
                    _save_baselines()
                    target_sp = round(float(rule.get("daikin_temp_setpoint") or 20.0) * 2.0) / 2.0
                    res = await state.daikin.set_msp(
                        device_id=did,
                        mode=cur_mode,
                        heat_setpoint=target_sp,
                        cool_setpoint=max(target_sp + 2.0, cur_cool),
                    )
                    results.append(res)

            await broadcast_status("telemetry")
            return results

        async def _set_automation_midea(rule: dict):
            if not getattr(state, "midea", None):
                raise RuntimeError("Midea client not initialized")
            target_id = str(rule.get("midea_device_id") or "all").strip()
            cached = state.midea.get_cached_devices()
            if not cached and midea_creds.has_credentials():
                cached = await state.midea.poll_all_locations()
            if target_id and target_id.lower() != "all":
                clean_target = target_id.removeprefix("midea_")
                targets = [
                    d for d in cached
                    if str(d.get("device_id") or d.get("id")) == clean_target
                    or str(d.get("device_sn")) == target_id
                ]
                if not targets:
                    targets = [{"device_id": clean_target, "device_sn": f"midea_{clean_target}"}]
            else:
                targets = cached
            if not targets:
                raise RuntimeError("No Danby / Midea dehumidifiers available")

            baseline_file = os.environ.get("JACKERY_MIDEA_PEAK_BASELINE_FILE", "/data/midea-peak-baseline.json")
            baselines: dict[str, dict[str, Any]] = {}
            if os.path.exists(baseline_file):
                try:
                    with open(baseline_file, "r", encoding="utf-8") as bf:
                        loaded = json.load(bf)
                        if isinstance(loaded, dict):
                            baselines = loaded
                except Exception as e:
                    log.debug("Failed reading Midea peak baseline file: %s", e)

            def _save_baselines() -> None:
                try:
                    os.makedirs(os.path.dirname(baseline_file) or ".", exist_ok=True)
                    with open(baseline_file, "w", encoding="utf-8") as bf:
                        json.dump(baselines, bf, indent=2)
                except Exception as e:
                    log.warning("Failed saving Midea peak baseline file: %s", e)

            act = str(rule.get("action") or "off").strip().lower()
            now_ts = time.time()
            results = []

            for d in targets:
                did = str(d.get("device_id") or d.get("id") or "").removeprefix("midea_")
                if not did:
                    continue
                if act == "off":
                    existing_base = baselines.get(did)
                    if not isinstance(existing_base, dict) or (now_ts - float(existing_base.get("saved_at") or 0)) > 18 * 3600:
                        baselines[did] = {
                            "power": bool(d.get("power", True)),
                            "saved_at": now_ts,
                        }
                        _save_baselines()
                    res = await state.midea.set_power(did, False)
                elif act == "restore":
                    existing_base = baselines.pop(did, None)
                    _save_baselines()
                    was_on = bool(existing_base.get("power", True)) if isinstance(existing_base, dict) else True
                    if was_on:
                        res = await state.midea.set_power(did, True)
                    else:
                        res = {"device_id": did, "power": False, "restored_skip": True}
                else:
                    baselines.pop(did, None)
                    _save_baselines()
                    res = await state.midea.set_power(did, True)

                if isinstance(res, dict) and "operational_status" in res:
                    try:
                        state.energy.record_dehumidifier(
                            device_sn=res.get("device_sn") or f"midea_{did}",
                            ts=now_ts,
                            current_humidity=float(res.get("current_humidity", 0) or 0),
                            target_humidity=float(res.get("target_humidity", 50) or 50),
                            operational_status=str(res.get("operational_status", "off")),
                            temp_c=float(res.get("current_temperature")) if res.get("current_temperature") else None,
                            fan_speed=int(res.get("fan_speed", 40) or 40),
                        )
                    except Exception as rec_e:
                        log.debug("Failed recording Midea sample after automation: %s", rec_e)
                results.append(res)

            await broadcast_status("telemetry")
            return results

        async def _set_automation_sinope_mode(rule: dict):
            loc_id = str(rule.get("sinope_location_id") or "maison").strip().lower()
            if not loc_id or loc_id in ("all", "any"):
                raise RuntimeError("sinope_location_id must target a specific location (e.g. 'maison')")
            mode = str(rule.get("action") or "away").strip().lower()
            if mode not in ("home", "away"):
                mode = "home" if mode in ("on", "present", "présent") else "away"
            res = await _apply_location_occupancy_mode(
                loc_id,
                mode,
                system="sinope",
                strict_cloud=True,
            )
            return res

        self.automation: AutomationEngine = AutomationEngine(
            firing_recorder=self.energy.record_automation_fire,
            device_setting_setter=_set_automation_device_setting,
            daikin_fan_setter=_set_automation_daikin_fan,
            daikin_temp_setter=_set_automation_daikin_temp,
            midea_setter=_set_automation_midea,
            sinope_mode_setter=_set_automation_sinope_mode,
        )
        # Dead-man rescue watchdog state, keyed by device SN. Tracks the
        # last FRESH main-unit SOC so the poll loop can fire the rescue
        # plug blind when a unit goes silent after being seen critically
        # low (2026-07-14: the unit died with its frozen telemetry still
        # reading above the automation rule's threshold).
        self.rescue_by_sn: dict[str, rescue.RescueState] = {}
        # Saved Kasa device registry — devices the user has manually added &
        # tested. Rule editor picks from this list instead of asking for an
        # IP each time.
        self.kasa: KasaRegistry = KasaRegistry()
        # Saved Belkin WeMo plug registry (local UPnP/SOAP, zero cloud).
        self.wemo: WemoRegistry = WemoRegistry()
        self.wemo_poller_task: asyncio.Task | None = None
        # Saved myQ garage door registry (IMAP alert watcher + outbound IFTTT close).
        self.myq: MyQRegistry = MyQRegistry()
        self.myq_poller_task: asyncio.Task | None = None
        self.myq_fast_poll_until: float = 0.0
        # Sinopé / Neviweb Wi-Fi device client
        self.sinope: sinope_client.SinopeClient = sinope_client.SinopeClient()
        self.sinope_poller_task: asyncio.Task | None = None
        # Daikin One Open API thermostat client
        self.daikin: daikin_client.DaikinClient = daikin_client.DaikinClient()
        self.daikin_poller_task: asyncio.Task | None = None
        # Hilo / Hydro-Québec smart meter & gateway client
        self.hilo: hilo_client.HiloClient = hilo_client.HiloClient()
        self.hilo_poller_task: asyncio.Task | None = None
        # LG ThinQ Connect Open API smart appliance client
        self.thinq: thinq_client.ThinQClient = thinq_client.ThinQClient()
        self.thinq_poller_task: asyncio.Task | None = None
        # Midea / Danby smart dehumidifiers client
        self.midea: midea_client.MideaClient = midea_client.MideaClient()
        self.midea_poller_task: asyncio.Task | None = None
        self.midea_schedule_task: asyncio.Task | None = None
        # Tesla EV & Wall Connector client
        self.tesla: tesla_client.TeslaClient = tesla_client.TeslaClient()
        self.tesla_poller_task: asyncio.Task | None = None
        # Airthings Radon & Indoor Air Quality client
        self.airthings: airthings_client.AirthingsClient = airthings_client.AirthingsClient()
        self.airthings_poller_task: asyncio.Task | None = None
        # ---------- in-process caches ----------
        # All four caches below are read/written exclusively from the
        # FastAPI/asyncio event loop on a single Python process. There's
        # no second thread or process touching them, so plain dict ops
        # are atomic and no asyncio.Lock is needed. If the deploy ever
        # moves to gunicorn-with-workers the caches go from "shared
        # in-process" to "per-worker" — which would change semantics, not
        # just safety, so we'd revisit then.
        # Per-device live-chart history cache for views other than the
        # bridge-active device. _VIEW_HISTORY_TTL_S TTL.
        self.view_history_cache: dict[str, tuple[float, list[dict]]] = {}
        # Auto-probe (model/capacity inference) per device_sn —
        # populated by the discovery flow and read by the GET endpoint
        # that exposes them. `auto_probe_in_flight` is the dedup set
        # so a slow probe doesn't get re-launched if the user clicks
        # "scan" again before the first one finishes.
        self.auto_probe_results: dict[str, dict[str, Any]] = {}
        self.auto_probe_in_flight: set[str] = set()
        # Anthropic /v1/models response cache so the model picker UI doesn't
        # round-trip the API on every page load. {ts, models}.
        self.anthropic_models_cache: dict[str, Any] = {"ts": 0.0, "models": []}
        self.openai_models_cache: dict[str, Any] = {"ts": 0.0, "models": []}

    @property
    def backend(self) -> str:
        return self.client.backend_name

    def reset_live_history(self) -> None:
        """Clear the in-memory live-chart deque + flags so the poll loop
           re-hydrates from the energy DB for whichever device is now active."""
        self.history.clear()
        self.last_history_ts = 0.0
        self.history_hydrated = False


state = AppState()


# ---------- connection flow ----------
async def connect_device() -> bool:
    state.connection_status = "scanning"
    state.connection_error = None
    await broadcast_status("status")

    try:
        ok, info, err = await state.client.connect()
    except Exception as e:
        log.exception("connect raised")
        state.connection_status = "error"
        state.connection_error = f"{type(e).__name__}: {e}"
        await broadcast_status("status")
        return False

    if not ok:
        state.connection_status = "error"
        state.connection_error = err or "connect failed"
        log.warning(state.connection_error)
        await broadcast_status("status")
        return False

    state.device = info
    state.connection_status = "connected"
    state.connection_error = None
    log.info("Connected via %s backend: %s", state.backend,
             info.name if info else "?")
    await broadcast_status("status")
    return True


def _rescue_host_for(device_sn: str) -> str | None:
    """Kasa host to fire for a dead-man rescue: borrow the plug from the
    user's enabled grid-ON automation rule for this device, so the UI
    rule stays the single source of truth (no second config to drift)."""
    try:
        for r in state.automation.list_rules():
            if not r.get("enabled", True) or r.get("action") != "on":
                continue
            sn = r.get("jackery_device_sn")
            if sn and sn != device_sn:
                continue
            if r.get("kasa_host"):
                return r["kasa_host"]
    except Exception as e:
        log.debug("rescue: rule lookup failed: %s", e)
    return None


async def poll_loop() -> None:
    # Cap at 5 min so a transient outage doesn't slow the recovery once
    # the bridge / network comes back. Matches the kasa reconciler base.
    bo = _backoff.LoopBackoff(max_s=5 * 60)
    while True:
        base_s = user_settings.get("poll_interval_s")
        try:
            # Auto-reconnect if we're not connected (e.g. bridge was down at startup,
            # or the container raced ahead of the host bridge). Without this we'd
            # sit forever with is_connected=False and never poll again.
            if not state.client.is_connected and state.backend != "mock":
                log.info("poll_loop: client not connected, attempting reconnect...")
                ok = await connect_device()
                if not ok:
                    bo.record_failure()
                    await asyncio.sleep(bo.next_sleep(base_s))
                    continue

            status_dict = await state.client.poll()

            # Always pull the latest DeviceInfo from the client even if telemetry
            # is briefly None (e.g. just after select_device clears the cache).
            new_dev = getattr(state.client, "device_info", None)
            if new_dev is not None and (
                state.device is None
                or getattr(state.device, "device_sn", None) != getattr(new_dev, "device_sn", None)
            ):
                state.reset_live_history()
                state.device = new_dev
                await broadcast_status("status")

            if status_dict:
                ts = time.time()
                # Strip and stash source metadata before storing telemetry.
                source = status_dict.pop("_source", None)
                cloud_meta = status_dict.pop("_cloud", None)
                state.last_source = source
                state.last_cloud_meta = cloud_meta
                state.last_status = status_dict
                state.last_update_ts = ts

                # Cloud-stall alerting: two distinct conditions, both
                # surfaced as one-shot banner alerts so the user notices.
                #
                # (1) Persistent session contention: another client (phone
                #     app, second bridge instance) is bouncing our token.
                #     contested_consecutive >= 3 means we've cooled down
                #     and retried three times in a row without success —
                #     not transient. User needs to sign the contender out.
                # (2) Generic stall: telemetry stale > CLOUD_STALL_ALERT_S
                #     for any other reason (hung HTTP, network loss).
                #     Watchdog will auto-restart at the 10min mark but the
                #     user wants to know before that.
                #
                # Edge-triggered via state.cloud_stalled_alerted so each
                # episode produces exactly one alert; resets on recovery.
                if cloud_meta and isinstance(cloud_meta, dict):
                    cloud_age = cloud_meta.get("age_s")
                    cloud_state = cloud_meta.get("state")
                    contested_count = (cloud_meta.get("contested_consecutive")
                                        or 0)
                    paused = cloud_state == "paused"
                    persistent_contention = contested_count >= 3
                    is_stale = (cloud_age is not None
                                and cloud_age >= CLOUD_STALL_ALERT_S
                                and not paused
                                and cloud_state != "contested")
                    should_alert = persistent_contention or is_stale
                    if should_alert and not state.cloud_stalled_alerted:
                        state.cloud_stalled_alerted = True
                        if persistent_contention:
                            msg = (
                                f"Session cloud Jackery disputée {contested_count}× "
                                "de suite (probablement l'application mobile sur votre téléphone). "
                                "Fermez la session sur le téléphone pour rétablir la télémétrie en direct."
                            )
                            log.error("persistent contention alert: "
                                       "consecutive=%d", contested_count)
                        else:
                            msg = (
                                f"Télémétrie cloud Jackery figée "
                                f"(dernière donnée il y a {int((cloud_age or 0) // 60)} min, "
                                f"état={cloud_state}). Le pont se relancera automatiquement à 10 min."
                            )
                            log.warning(
                                "cloud-stall alert: age=%.0fs state=%s",
                                cloud_age or 0, cloud_state,
                            )
                        await broadcast({
                            "type": "alert",
                            "data": {"level": "warning", "message": msg},
                        })
                        asyncio.create_task(notifications.dispatch_alert(
                            alert_key="cloud_stall",
                            alert_type="cloud_stall",
                            title="⚠️ Pont infonuagique Jackery figé",
                            details={
                                "État": "Session disputée" if persistent_contention else "Pont figé",
                                "Âge des données": f"{int((cloud_age or 0) // 60)} min" if cloud_age else "Inconnu",
                                "État du pont": str(cloud_state or "inconnu"),
                            },
                            message=msg,
                            level="warning",
                        ))
                    elif not should_alert and state.cloud_stalled_alerted:
                        state.cloud_stalled_alerted = False
                        notifications.clear_alert_state("cloud_stall")
                        log.info(
                            "cloud-stall recovered: age=%.0fs state=%s",
                            cloud_age or 0, cloud_state,
                        )

                # Log unknown model_codes ONCE per process so server logs
                # become a contribution channel — paste the warning into
                # a PR adding the model to models.json.
                _flag_unknown_models(cloud_meta)

                # Persist the device-reported UTC offset (`uo` field) so
                # _start_of_day buckets "today" at the user's local
                # midnight even when no location/Open-Meteo is configured.
                # No-op if location already has the same offset.
                tz_off = status_dict.get("utc_offset_seconds")
                if tz_off is not None and tz_off != device_location.get_tz_offset():
                    try:
                        device_location.update_timezone(int(tz_off))
                    except Exception as e:
                        log.debug("uo persist failed: %s", e)

                # Energy aggregation: integrate W over time per device.
                # The bridge polls every Jackery device on the account, so
                # we get telemetry for non-active ones via cloud_meta. Without
                # this, switching to (say) the HomePower 3000 would show
                # "Today: 0 kWh" because samples were only ever written
                # while it was the active device.
                dev = state.device
                dev_sn = dev.device_sn if dev and dev.device_sn else None
                cloud = cloud_meta or {}
                devs_telemetry_all = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
                cloud_devices = (cloud.get("devices") or []) if isinstance(cloud, dict) else []

                # Write samples for every device the bridge has telemetry for.
                samples_to_write: list[tuple] = []
                for other_sn, entry in devs_telemetry_all.items():
                    other_t = (entry or {}).get("telemetry") or {}
                    if not other_t:
                        continue
                    meta = next(
                        (d for d in cloud_devices
                         if str(d.get("device_sn")) == str(other_sn)),
                        {},
                    )
                    samples_to_write.append(
                        (other_sn, other_t, meta.get("name"),
                         meta.get("model_code"), (entry or {}).get("ts"))
                    )
                # The active device's status_dict may carry richer fields
                # than its devices_telemetry mirror — write it explicitly
                # if the loop above didn't already.
                if dev_sn and dev_sn not in devs_telemetry_all:
                    samples_to_write.append(
                        (dev_sn, status_dict,
                         getattr(dev, "name", None),
                         getattr(dev, "model_code", None), ts)
                    )
                for sn, t, name, model_code, frame_ts in samples_to_write:
                    state.energy.upsert_device(sn, name, model_code, None)
                    # When a battery disconnects from Wi-Fi, the cloud serves frozen
                    # last-known telemetry. Skip energy accrual and watchdog ticks
                    # so we don't accumulate fake Wh while the unit is offline.
                    if t.get("device_online") is False:
                        continue
                    # Default AC recovery to the Explorer 5000 Plus only;
                    # the Device tab can override this per device.
                    try:
                        await _inverter_watchdog_tick(
                            sn, t, model_code, frame_ts)
                    except Exception as e:
                        log.debug("inverter_watchdog tick failed for %s: %s",
                                   sn, e)

                    # If the solar-charge controller has the plug ON for
                    # this device, estimate the diverted_w as the JUMP
                    # in output_w above the pre-toggle house-load
                    # baseline. fit_load_profile subtracts this before
                    # learning demand patterns. See the helper's
                    # docstring for why we use the delta-from-baseline
                    # method vs. the configured car_load_w.
                    diverted_w = _solar_charge_current_diverted_w(
                        sn, current_output_w=float(t.get("output_power_w") or 0))
                    raw_temp = t.get("battery_temp_c")
                    temp_c = float(raw_temp) if raw_temp is not None else None
                    state.energy.record(
                        sn, ts,
                        float(t.get("input_power_w") or 0),
                        float(t.get("output_power_w") or 0),
                        int(t.get("battery_percent") or 0),
                        solar_w=float(t.get("solar_input_w") or 0),
                        ac_input_w=float(t.get("ac_input_w") or 0),
                        solar_charge_diverted_w=diverted_w,
                        battery_temp_c=temp_c,
                    )

                # Hydrate the live chart from the energy DB on the first
                # successful poll after startup, so the chart shows the
                # last LIVE_CHART_HOURS even immediately after a restart.
                if dev_sn and not state.history_hydrated:
                    try:
                        past = state.energy.history(
                            dev_sn,
                            hours=LIVE_CHART_HOURS,
                            bucket_s=LIVE_CHART_INTERVAL_S,
                        )
                        for p in past:
                            state.history.append(_energy_db_row_to_chart_point(p))
                        log.info("Live chart hydrated with %d historical points (last %dh)",
                                 len(past), LIVE_CHART_HOURS)
                    except Exception as e:
                        log.warning("history hydrate failed: %s", e)
                    state.history_hydrated = True

                # Per-expansion-battery refresh. Refresh packs for every
                # device on the account, not just the bridge-active one,
                # so per-browser views of secondary devices show the same
                # pack rows the bridge-active view would. The bridge
                # serves these from its MQTT push cache so a no-op
                # refresh is essentially free.
                pack_sns = {sn for sn, *_ in samples_to_write}
                if dev_sn:
                    pack_sns.add(dev_sn)
                for pack_sn in pack_sns:
                    await _refresh_packs_for(pack_sn, ts)

                # Append a live sample once per LIVE_CHART_INTERVAL_S so the
                # chart's x-axis spacing is stable (the bridge poll cadence
                # is independent and faster).
                if ts - state.last_history_ts >= LIVE_CHART_INTERVAL_S:
                    pt = {
                        "ts": ts,
                        "battery_percent": status_dict["battery_percent"],
                        "input_power_w": status_dict["input_power_w"],
                        "output_power_w": status_dict["output_power_w"],
                    }
                    if status_dict.get("battery_temp_c") is not None:
                        pt["battery_temp_c"] = status_dict["battery_temp_c"]
                    state.history.append(pt)
                    state.last_history_ts = ts
                await broadcast_status("telemetry")

                threshold = user_settings.get("low_battery_threshold")
                bp = status_dict["battery_percent"]
                # Compare the threshold against SYSTEM SOC (capacity-
                # weighted across main + packs), not the main unit's
                # reported `battery_percent`. On a 6-pack rig the main
                # can read 23% while the system is at 16% — alerting on
                # main means we'd miss the real "battery is critically
                # low" moment. _system_soc_pct returns main_pct
                # unchanged on single-unit devices.
                active_sn = state.device.device_sn if state.device else None
                active_model_code = getattr(state.device, "model_code", None) if state.device else None
                bp_system = _system_soc_pct(float(bp), active_sn, active_model_code)
                if bp_system <= threshold and not state.low_battery_alerted:
                    state.low_battery_alerted = True
                    await broadcast({
                        "type": "alert",
                        "data": {"level": "warning",
                                 "message": f"Batterie faible : {bp_system:.0f} %"},
                    })
                    dev_name = getattr(state.device, "model_name", None) or active_sn or "Jackery"
                    asyncio.create_task(notifications.dispatch_alert(
                        alert_key=f"low_battery_{active_sn or 'main'}",
                        alert_type="low_battery",
                        title=f"🔋 Batterie faible : {dev_name} ({bp_system:.0f} %)",
                        details={
                            "Appareil": str(dev_name),
                            "Niveau de batterie": f"{bp_system:.0f} %",
                            "Seuil d'alerte": f"{threshold:.0f} %",
                            "Numéro de série": str(active_sn or "N/D"),
                        },
                        message=f"La charge de la batterie {dev_name} est descendue à {bp_system:.0f} % (seuil configuré : {threshold:.0f} %).",
                        level="critical",
                    ))
                elif bp_system > threshold + 5:
                    state.low_battery_alerted = False
                    notifications.clear_alert_state(f"low_battery_{active_sn or 'main'}")

                # Run automation rules. The bridge polls every Jackery device
                # so rules can target any of them, not just the active one;
                # we build a {device_sn: soc} dict from cloud_meta and let
                # the engine pick each rule's target.
                #
                # Use SYSTEM SOC (capacity-weighted across main + every
                # expansion pack), not the main unit's `battery_percent`.
                # On a 6-pack rig the main pack runs ~6-7pp ahead of (or
                # behind) the system during BMS rebalancing, so a "<20%"
                # rule against main reads 23% while the system is actually
                # at 16% — rule never fires when it should. Same bug class
                # as the forecaster slope-fit issue we fixed 2026-05-06,
                # different consumer.
                cloud = cloud_meta or {}
                devs_telemetry = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
                model_code_by_sn = {
                    str(d.get("device_sn")): (
                        int(d.get("model_code")) if d.get("model_code") is not None else None
                    )
                    for d in (cloud.get("devices") or [])
                    if d.get("device_sn") is not None
                }
                soc_by_sn: dict[str, float] = {}
                online_by_sn: dict[str, bool] = {}
                for sn, entry in devs_telemetry.items():
                    t = (entry or {}).get("telemetry") or {}
                    online_by_sn[sn] = (t.get("device_online") is not False)
                    # Do not fire battery SOC rules against offline devices with stale data
                    if t.get("device_online") is False:
                        continue
                    bp_dev = t.get("battery_percent")
                    if bp_dev is not None:
                        soc_by_sn[sn] = _system_soc_pct(
                            float(bp_dev), sn, model_code_by_sn.get(str(sn)),
                        )
                # Always include the active device too
                if active_sn:
                    online_by_sn[active_sn] = (status_dict.get("device_online") is not False)
                    if (bp is not None and active_sn not in soc_by_sn
                            and status_dict.get("device_online") is not False):
                        soc_by_sn[active_sn] = _system_soc_pct(
                            float(bp), active_sn, active_model_code,
                        )

                try:
                    tz_off = int(device_location.get_tz_offset() or 0)
                    fired = await state.automation.evaluate(
                        soc_by_sn,
                        active_sn=active_sn,
                        tz_offset=tz_off,
                        online_by_sn=online_by_sn,
                        airthings_devices=_get_enriched_airthings_devices(),
                        hilo_challenges=state.hilo.get_cached_challenges(),
                        outdoor_temps=_build_outdoor_temps_map(),
                        daikin_devices=state.daikin.get_cached_devices() if getattr(state, "daikin", None) else [],
                        occupancy_by_loc=_build_occupancy_map(),
                    )

                    for rule in fired:
                        host = rule.get("kasa_host")
                        if host:
                            try:
                                await _kasa_update_probe_and_notify(
                                    host,
                                    success=True,
                                    is_on=(rule.get("action") in ("on", "true", "enable", "1", 1, True)),
                                )
                            except Exception as ke:
                                log.debug("kasa update probe notify failed for %s: %s", host, ke)
                        await broadcast({
                            "type": "automation_fired",
                            "data": {
                                "id": rule.get("id"),
                                "name": rule.get("name"),
                                "action": rule.get("action"),
                                "action_type": rule.get("action_type") or ("jackery_setting" if rule.get("setting") else "kasa"),
                                "setting": rule.get("setting"),
                                "kasa_alias": rule.get("kasa_alias"),
                                "kasa_host": rule.get("kasa_host"),
                                "sinope_location_id": rule.get("sinope_location_id"),
                                "sinope_location_name": rule.get("sinope_location_name"),
                                "jackery_device_sn": rule.get("jackery_device_sn"),
                                "jackery_device_name": rule.get("jackery_device_name"),
                                "last_fired": rule.get("last_fired"),
                            },
                        })
                except Exception as e:
                    log.warning("automation evaluate failed: %s", e)

                # Dead-man rescue watchdog (2026-07-14 incident). Watches
                # the MAIN unit's battery_percent — the number on the
                # device — NOT system SOC (the inverter shuts down while
                # system still reads ~12%, so a system-SOC trigger below
                # that is unfireable live). If a unit was last seen at or
                # below rescue.ARM_MAIN_SOC_PCT and then goes silent for
                # rescue.STALE_FIRE_S, fire its grid plug BLIND: the NAS,
                # router, and plug are on the UPS, so the toggle works
                # while the unit itself is dark. Runs every tick against
                # the bridge's cached entries — their `ts` freezes at
                # death, which is exactly the silence signal we need.
                rescue_now = time.time()
                for r_sn, r_entry in devs_telemetry.items():
                    r_t = (r_entry or {}).get("telemetry") or {}
                    r_st = state.rescue_by_sn.setdefault(
                        r_sn, rescue.RescueState())
                    r_why = rescue.decide(
                        rescue_now, (r_entry or {}).get("ts"),
                        r_t.get("battery_percent"), r_st)
                    if not r_why:
                        continue
                    r_host = _rescue_host_for(r_sn)
                    if not r_host:
                        log.warning("rescue watchdog: would fire (%s) for %s "
                                    "but no enabled grid-ON rule provides a "
                                    "plug host", r_why, r_sn)
                        continue
                    try:
                        await kasa_client.set_state(r_host, True)
                    except Exception as e:
                        # Don't latch — retry every tick until it lands.
                        log.warning("rescue watchdog: Kasa ON failed for %s "
                                    "(%s), retrying next tick: %s",
                                    r_sn, r_host, e)
                        continue
                    rescue.mark_fired(r_st, r_why, rescue_now)
                    log.warning(
                        "RESCUE FIRED (%s) for %s: main last seen %.0f%% "
                        "(%.0fs ago) -> %s ON",
                        r_why, r_sn, r_st.last_fresh_main or -1,
                        rescue_now - r_st.last_fresh_ts, r_host)
                    try:
                        state.energy.record_automation_fire(
                            rule_id="rescue-watchdog",
                            rule_name=f"Rescue watchdog ({r_why})",
                            action="on", kasa_host=r_host, jackery_sn=r_sn,
                            soc_at_fire=float(r_st.last_fresh_main or 0),
                            operator="<=",
                            threshold=rescue.ARM_MAIN_SOC_PCT,
                        )
                    except Exception as e:
                        log.debug("rescue firing audit write failed: %s", e)
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.exception("Poll loop error: %s", e)

        # Re-read each iteration so a settings change applies on the next
        # cycle (instead of at restart).
        await asyncio.sleep(bo.next_sleep(base_s))


# ---------- WebSocket fan-out ----------
async def broadcast(message: dict[str, Any]) -> None:
    """Send the same payload to every connected client. Use for global
    events (alerts, automation_fired) where every browser sees the same
    thing. For status/telemetry use `broadcast_status` so each client
    gets their per-view render. Skips backgrounded (`paused=True`) tabs
    so frames don't accumulate in suspended browser buffers."""
    if not state.ws_clients:
        return
    active_ws = [
        ws for ws, info in list(state.ws_clients.items())
        if not info.get("paused")
    ]
    if not active_ws:
        return
    payload = json.dumps(message)
    dead: list[WebSocket] = []
    for ws in active_ws:
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        state.ws_clients.pop(ws, None)


_broadcast_task: asyncio.Task | None = None
_pending_broadcast_type: str = "telemetry"


def _serialize_for_broadcast(view_id: str | None, include_full_history: bool) -> dict[str, Any]:
    if include_full_history:
        return serialize_status(view_device_id=view_id)
    try:
        return serialize_status(view_device_id=view_id, include_full_history=False)
    except TypeError:
        return serialize_status(view_device_id=view_id)


async def broadcast_status(message_type: str = "status") -> None:
    """Render `serialize_status` per unique view_device_id and fan out
    to the matching clients. Memoizes by view so we render once even
    when several browsers share the same selection (the common case).
    Skips backgrounded (`paused=True`) tabs so Safari/WebKit doesn't
    replay minutes/hours of buffered frames on tab return."""
    if not state.ws_clients:
        return
    include_full = (message_type == "snapshot")
    rendered: dict[str | None, str] = {}
    dead: list[WebSocket] = []
    for ws, info in list(state.ws_clients.items()):
        if info.get("paused"):
            continue
        view_id = info.get("view_id")
        if view_id not in rendered:
            data = await asyncio.to_thread(_serialize_for_broadcast, view_id, include_full)
            rendered[view_id] = json.dumps({
                "type": message_type,
                "data": data,
            })
        try:
            await ws.send_text(rendered[view_id])
        except Exception:
            dead.append(ws)
    for ws in dead:
        state.ws_clients.pop(ws, None)


def schedule_broadcast_status(message_type: str = "telemetry", delay_s: float = 0.05) -> None:
    """Coalesce rapid control/telemetry broadcasts without blocking request handlers."""
    global _broadcast_task, _pending_broadcast_type
    if not state.ws_clients:
        return
    if message_type == "snapshot" or (_pending_broadcast_type != "snapshot" and message_type == "status"):
        _pending_broadcast_type = message_type
    if _broadcast_task is not None and not _broadcast_task.done():
        return

    async def _runner() -> None:
        global _broadcast_task, _pending_broadcast_type
        try:
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            mtype = _pending_broadcast_type
            _pending_broadcast_type = "telemetry"
            await broadcast_status(mtype)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.debug("scheduled broadcast_status failed: %s", e)
        finally:
            if _broadcast_task is asyncio.current_task():
                _broadcast_task = None

    try:
        _broadcast_task = asyncio.create_task(_runner())
    except RuntimeError:
        pass


def _capacity_hints(device_sn: str | None) -> tuple[int | None, int | None]:
    """Look up (main_wh, pack_wh) from the device's model_code so
    `prediction_accuracy()` and `smart_charge_analytics()` can capacity-
    weight the actual SOC to match the (system-weighted) predicted.
    Returns (None, None) for unknown devices — callers fall back to
    main-only behavior."""
    if not device_sn:
        return (None, None)
    dev_meta = next(
        (d for d in state.energy.list_devices()
         if d.get("device_sn") == device_sn),
        None,
    )
    if not dev_meta:
        return (None, None)
    model_code = dev_meta.get("model_code")
    return (forecaster.battery_capacity_wh(model_code),
            forecaster.expansion_pack_capacity_wh(model_code))


def _system_soc_pct(main_pct: float, device_sn: str | None,
                    model_code: int | None = None) -> float:
    """Combined SOC across the main unit + every cached expansion pack
    *for the given device*, weighted by capacity. Devices without packs
    return main_pct unchanged so single-unit setups (e.g. HomePower 3000)
    behave exactly as before.
    """
    packs = state.battery_packs_by_sn.get(device_sn or "", []) if device_sn else []
    if not packs:
        return main_pct
    main_wh = forecaster.battery_capacity_wh(model_code)
    pack_wh = forecaster.expansion_pack_capacity_wh(model_code)
    total_wh = main_wh + len(packs) * pack_wh
    if total_wh <= 0:
        return main_pct
    stored = main_pct * main_wh / 100.0
    for p in packs:
        rb = p.get("rb")
        if rb is not None:
            stored += float(rb) * pack_wh / 100.0
    return max(0.0, min(100.0, stored / total_wh * 100.0))


def _total_capacity_wh(device_sn: str | None,
                       model_code: int | None = None) -> int:
    """Total system capacity for a device, including expansion packs.

    Resolution order:
      1. Manual override on the devices row (set via the Device tab).
      2. Auto-derived from the cached battery_packs list when the device
         is the active one — main + N x pack capacity. This is the new
         hands-off path; users with packs no longer have to set the
         override explicitly.
      3. Spec capacity for the model (no expansion packs assumed).
    """
    if device_sn:
        override = state.energy.get_capacity_override(device_sn)
        if override:
            return int(override)
    main_wh = forecaster.battery_capacity_wh(model_code)
    packs = state.battery_packs_by_sn.get(device_sn or "", []) if device_sn else []
    if packs:
        pack_wh = forecaster.expansion_pack_capacity_wh(model_code)
        return main_wh + len(packs) * pack_wh
    return main_wh


def _pack_count_for(device_sn: str | None) -> int:
    """Number of expansion packs attached to this device (0 if none).
    Threaded into forecaster.fit_drain_model / build_forecast so the
    per-pack BMS/balancing baseline is attributed correctly.

    Reads the live in-memory cache first; if the cache is empty for
    this SN but the DB has persisted pack rows, fall back to the DB
    count. Otherwise a hydrate-skip / cache-wipe / cold-start edge
    case could silently zero out pack_count and disable the per-pack
    drain correction. The advisor flagged this exact scenario on
    2026-05-24T17:39: rendered header showed '0 expansion packs' while
    the drain model (which reads the same source from a different code
    path) saw 5 packs."""
    if not device_sn:
        return 0
    cached = len(state.battery_packs_by_sn.get(device_sn, []))
    if cached > 0:
        return cached
    try:
        db_rows = state.energy.latest_battery_packs(device_sn)
    except Exception:
        return 0
    if db_rows:
        log.info("_pack_count_for: cache empty for %s but DB has %d "
                 "packs — using DB count (cache will re-seed on next "
                 "refresh tick)", device_sn, len(db_rows))
        return len(db_rows)
    return 0


def _in_progress_savings_row() -> dict | None:
    """A synthetic energy_db.history row covering [last_db_record, now]
    so the cost display reflects current grid/output use without waiting
    for the next 2s poll to land in the DB.

    Returns None if there's no recent telemetry or the gap is large
    enough that linear interpolation would be wrong (>60s)."""
    t = state.last_status
    if not t or not state.last_update_ts:
        return None
    now = time.time()
    dt = now - state.last_update_ts
    if dt <= 0 or dt > 60:
        return None
    h = dt / 3600.0
    return {
        "ts": int(now),  # tagged with "now" so rate_at picks the correct TOU slot
        "output_wh":   float(t.get("output_power_w") or 0) * h,
        "input_wh":    float(t.get("input_power_w") or 0) * h,
        "solar_wh":    float(t.get("solar_input_w") or 0) * h,
        "ac_input_wh": float(t.get("ac_input_w") or 0) * h,
    }


def _peak_events_for_location(location_id: str | None = None) -> list[tuple[float, float]]:
    """Return cached Hilo Flex / peak reduction windows for a location (or all locations)."""
    hilo_inst = getattr(state, "hilo", None)
    if not hilo_inst:
        return []
    try:
        return hilo_inst.get_peak_event_windows(location_id)
    except Exception:
        return []


def _cost_plan_and_peaks(device_sn: str | None) -> tuple[dict[str, Any], list[tuple[float, float]]]:
    """Resolve the effective cost plan and Hilo peak event windows for a device."""
    loc_cfg = locations.location_for_jackery(device_sn) if device_sn else None
    if not loc_cfg and device_sn and (
        device_sn.startswith("sinope_")
        or device_sn.startswith("daikin_")
        or device_sn.startswith("hilo_")
        or device_sn.startswith("thinq_")
        or device_sn.startswith("midea_")
    ):
        dev_row = next((d for d in state.energy.list_devices() if d.get("device_sn") == device_sn), None)
        loc_id = dev_row.get("location_id") if dev_row else None
        loc_cfg = locations.get_location(loc_id) if loc_id else None
    loc_id = loc_cfg.get("id") if loc_cfg else None
    return locations.plan_for_location(loc_id), _peak_events_for_location(loc_id)


_SAVINGS_HIST_CACHE: dict[tuple[int, str, int], tuple[float, list[dict], list[dict]]] = {}
_HILO_HIST_CACHE: dict[tuple[int, str, int], tuple[float, list[dict]]] = {}


def _energy_history_light(energy_inst: Any, device_sn: str, *, hours: int, bucket_s: int) -> list[dict]:
    try:
        return energy_inst.history(
            device_sn,
            hours=hours,
            bucket_s=bucket_s,
            include_state_json=False,
            include_solar_decisions=False,
        )
    except TypeError:
        return energy_inst.history(device_sn, hours=hours, bucket_s=bucket_s)


def _decorate_totals_with_savings(totals: dict, device_sn: str) -> dict:
    """Add today_savings + lifetime_savings + cost_plan to a totals dict.

    Cheap enough to do per-poll (hourly buckets over 1y is ~8760 rows
    iterated through Python). Idempotent — safe to call from any caller
    that already produced the kWh totals."""
    try:
        plan, peak_events = _cost_plan_and_peaks(device_sn)
        loc = device_location.get() or {}
        tz_offset = int(loc.get("utc_offset_seconds") or 0)
        from energy_db import _start_of_day
        now_wall = int(time.time())
        now_mono = time.monotonic()
        today_since = _start_of_day(now_wall)
        cache_key = (id(state.energy), str(device_sn), now_wall // 60)
        cached = _SAVINGS_HIST_CACHE.get(cache_key)
        if cached is not None and (now_mono - cached[0]) < 60.0:
            today_hist_base, life_hist_base = cached[1], cached[2]
        else:
            life_hist_base = _energy_history_light(
                state.energy, device_sn, hours=24 * 365, bucket_s=3600
            )
            today_hist_base = [r for r in life_hist_base if (r.get("ts") or 0) >= today_since]
            if len(_SAVINGS_HIST_CACHE) > 32:
                _SAVINGS_HIST_CACHE.clear()
            _SAVINGS_HIST_CACHE[cache_key] = (now_mono, today_hist_base, life_hist_base)
        today_hist = list(today_hist_base)
        life_hist = list(life_hist_base)
        # Tack on the in-progress sliver — covers grid/output activity
        # since the last DB record() call so the dashboard reflects
        # changes within ~2s instead of waiting for the next poll
        # cycle to land.
        in_progress = _in_progress_savings_row()
        if in_progress:
            today_hist.append(in_progress)
            life_hist.append(in_progress)
        capacity_wh = float(_total_capacity_wh(device_sn) if device_sn else 1264.0)
        totals["today_savings"] = cost_module.today_savings(
            today_hist, plan, tz_offset, capacity_wh=capacity_wh, peak_events=peak_events
        )
        totals["lifetime_savings"] = cost_module.lifetime_savings(
            life_hist, plan, tz_offset, capacity_wh=capacity_wh, peak_events=peak_events
        )
        totals["cost_plan"] = {"type": plan["type"],
                               "currency": plan.get("currency", "USD")}
    except Exception as e:
        log.debug("cost decoration failed: %s", e)
    return totals


def _record_packs_or_keep_cache(device_sn: str, packs: list, ts: float) -> None:
    """Cache writer for battery_packs that's resilient to transient
    cloud blips.

    The Jackery cloud sometimes returns an empty pack list with no
    error during warm-up (right after auth, during MQTT subscribe,
    occasional API hiccups). A naive `state.battery_packs_by_sn[sn] =
    packs` overwrites a populated cache with [], which then:
      - wipes the advisor's pack_count (forecast drain model regresses)
      - hides the Battery Packs card in the UI
      - makes _total_capacity_wh fall back to the override or model
        default, missing pack capacity

    Heuristic for treating an empty result as genuine vs transient:
      - cache already empty AND DB has no pack rows for this SN → record
        empty (this is a single-unit device like the HomePower 3000)
      - cache already empty AND DB has pack rows → transient blip;
        re-seed the cache from DB instead of recording empty
      - cache has packs → ALWAYS treat empty as transient; keep cache

    The last case means a user who physically removes packs has to
    restart the container OR clear the DB rows to drop the cache —
    that's an acceptable trade for not flickering on every cloud blip.
    """
    if packs:
        state.battery_packs_by_sn[device_sn] = packs
        state.last_packs_ts_by_sn[device_sn] = ts
        return
    existing = state.battery_packs_by_sn.get(device_sn)
    if existing:
        log.debug("battery_packs: RPC returned empty for %s but cache "
                  "has %d packs — treating as transient, keeping cache",
                  device_sn, len(existing))
        return
    try:
        db_rows = state.energy.latest_battery_packs(device_sn)
    except Exception:
        db_rows = []
    if db_rows:
        log.info("battery_packs: RPC returned empty for %s, cache empty "
                 "but DB has %d packs — re-seeding cache from DB",
                 device_sn, len(db_rows))
        state.battery_packs_by_sn[device_sn] = [
            _db_pack_to_cloud_shape(r) for r in db_rows
        ]
        state.last_packs_ts_by_sn[device_sn] = ts
        return
    # No cache, no DB rows — this device genuinely has no packs.
    state.battery_packs_by_sn[device_sn] = []
    state.last_packs_ts_by_sn[device_sn] = ts


async def _refresh_packs_for(device_sn: str, ts: float) -> None:
    """Pull the latest expansion-pack telemetry for `device_sn` and
    update the in-memory cache + (throttled) the energy DB. Throttled
    per-SN by BATTERY_PACK_REFRESH_S; on failure we deliberately do
    NOT advance the per-device timestamp so the next tick retries
    immediately rather than waiting a full refresh window."""
    last_ts = state.last_packs_ts_by_sn.get(device_sn, 0.0)
    if ts - last_ts < BATTERY_PACK_REFRESH_S:
        return
    rpc = getattr(state.client, "_rpc", None)
    if rpc is None:
        return
    try:
        result = await rpc("get_battery_packs", device_sn=device_sn)
    except Exception as e:
        log.warning("battery_packs refresh failed for %s: %s", device_sn, e)
        return
    err = (result or {}).get("error")
    packs = (result or {}).get("packs") or []
    if err:
        log.warning("battery_packs RPC error for %s: %s", device_sn, err)
        return
    if packs:
        # Strip BMS sensor garbage at ingestion so it doesn't flow into
        # the cache, the DB, or the advisor's analysis. Bad pack temps
        # in particular have shown up as 4C and 135C — impossibilities
        # the sensor would never produce if it were working. Drop them;
        # downstream code already handles missing values gracefully.
        packs = _sanitize_pack_telemetry(packs)
    _record_packs_or_keep_cache(device_sn, packs, ts)
    if packs:
        # DB persist throttled separately — the cache is fresh on every
        # iteration but the daily-learning trace only needs minute
        # resolution.
        last_db = state.last_packs_db_ts_by_sn.get(device_sn, 0.0)
        if ts - last_db >= BATTERY_PACK_DB_PERSIST_S:
            state.energy.record_battery_packs(device_sn, packs, int(ts))
            state.last_packs_db_ts_by_sn[device_sn] = ts


def _energy_db_row_to_chart_point(p: dict) -> dict:
    """Rename the energy_db.history columns into the live-chart shape
    the frontend expects. Used by both the startup hydrate path and
    the per-view history fetch."""
    pt = {
        "ts": p["ts"],
        "battery_percent": p["battery_pct"] or 0,
        "input_power_w": p["input_w"] or 0,
        "output_power_w": p["output_w"] or 0,
    }
    if p.get("battery_temp_c") is not None:
        pt["battery_temp_c"] = p["battery_temp_c"]
    return pt


_VIEW_HISTORY_TTL_S = 30


def _view_history(device_sn: str | None) -> list[dict]:
    """Live-chart points for a non-bridge-active view. Hydrated from the
    energy DB and cached for _VIEW_HISTORY_TTL_S so the broadcast loop
    doesn't requery on every tick."""
    if not device_sn:
        return []
    now = time.time()
    cached = state.view_history_cache.get(device_sn)
    if cached and now - cached[0] < _VIEW_HISTORY_TTL_S:
        return cached[1]
    try:
        rows = state.energy.history(
            device_sn, hours=LIVE_CHART_HOURS, bucket_s=LIVE_CHART_INTERVAL_S,
        )
        out = [_energy_db_row_to_chart_point(p) for p in rows]
        state.view_history_cache[device_sn] = (now, out)
        return out
    except Exception as e:
        log.debug("view history hydrate for %s failed: %s", device_sn, e)
        return []


_last_serialized_server_ts: float = 0.0


def _next_server_ts() -> float:
    """Return a strictly monotonically increasing Unix timestamp (seconds)
    for status snapshots so clients can discard out-of-order or buffered payloads."""
    global _last_serialized_server_ts
    now = time.time()
    if now <= _last_serialized_server_ts:
        now = _last_serialized_server_ts + 1e-6
    _last_serialized_server_ts = now
    return now


_HEAVY_RAW_KEYS = frozenset(("raw_state", "raw_vitals", "raw_cloud_status", "raw_samples"))


def _strip_heavy_raw_fields(devs: list[dict]) -> list[dict]:
    if not devs:
        return devs
    out: list[dict] = []
    for d in devs:
        if not isinstance(d, dict):
            out.append(d)
        elif any(k in d for k in _HEAVY_RAW_KEYS):
            out.append({k: v for k, v in d.items() if k not in _HEAVY_RAW_KEYS})
        else:
            out.append(dict(d))
    return out


def serialize_status(
    view_device_id: str | None = None,
    *,
    include_full_history: bool = True,
) -> dict[str, Any]:
    """Build the WS/REST status payload.

    `view_device_id` is the per-browser cookie value indicating which
    Jackery this client wants to see. When it matches the bridge-active
    device (or is missing/unknown), we return the same rich response we
    always have. When it points at a different device on the account, we
    synthesize the response from cached per-device data: telemetry from
    `cloud_meta.devices_telemetry`, packs from the per-device cache, live
    history from the energy DB. The bridge polls every device on every
    tick, so all this data is fresh.

    `cloud.selected_device_id` in the response is overridden with the
    chosen view so the frontend's `activeJackeryDevice()` reflects the
    per-browser selection without other code changes.
    """
    cloud_src = state.last_cloud_meta or {}
    bridge_active_id = cloud_src.get("selected_device_id")
    bridge_active_sn = state.device.device_sn if state.device else None

    # Resolve the view override against currently-known devices. A stale
    # cookie pointing at a device that's no longer on the account just
    # falls through to the bridge-active view.
    view_meta: dict | None = None
    if view_device_id and str(view_device_id) != str(bridge_active_id or ""):
        for d in (cloud_src.get("devices") or []):
            if str(d.get("device_id")) == str(view_device_id):
                view_meta = d
                break

    if view_meta is None:
        device_info = state.device.to_dict() if state.device else None
        view_sn = bridge_active_sn
        view_id = bridge_active_id
        telemetry = state.last_status
        view_packs = state.battery_packs_by_sn.get(view_sn or "", [])
        history = list(state.history)
        model_code = getattr(state.device, "model_code", None)
    else:
        view_sn = str(view_meta.get("device_sn") or "") or None
        view_id = str(view_meta["device_id"])
        device_info = {
            "name": view_meta.get("name") or view_meta.get("model_name"),
            "address": "cloud",
            "rssi": 0,
            "model_code": view_meta.get("model_code"),
            "device_sn": view_sn,
            "device_type": device_type_for(view_meta.get("model_code")),
        }
        devs_t = (cloud_src.get("devices_telemetry") or {})
        entry = devs_t.get(view_sn) or {}
        telemetry = entry.get("telemetry")
        view_packs = state.battery_packs_by_sn.get(view_sn or "", [])
        history = _view_history(view_sn)
        model_code = view_meta.get("model_code")

    # Augment telemetry with the precomputed system SOC so the SOC card
    # renders the right number on the very first paint (no main→system
    # flash). Falls back to the raw telemetry untouched when the device
    # has no expansion packs (e.g. HomePower 3000).
    if telemetry and view_packs:
        main_pct = telemetry.get("battery_percent")
        if main_pct is not None:
            sys_pct = _system_soc_pct(float(main_pct), view_sn, model_code)
            telemetry = {**telemetry,
                         "main_soc_pct": main_pct,
                         "system_soc_pct": sys_pct,
                         # System capacity (main + every cached expansion pack)
                         # so the UI can synthesize an ETA from net W + remaining
                         # Wh without having to hardcode a per-model constant.
                         # Single-unit devices fall through this branch and get
                         # capacity_wh from the else below.
                         "capacity_wh": _total_capacity_wh(view_sn, model_code)}
    elif telemetry and view_sn:
        telemetry = {**telemetry,
                     "capacity_wh": _total_capacity_wh(view_sn, model_code)}

    energy = None
    try:
        if view_sn:
            energy = _decorate_totals_with_savings(
                state.energy.totals(view_sn), view_sn,
            )
    except Exception as e:
        log.debug("energy totals lookup failed: %s", e)

    # Shallow-copy cloud_meta so we can override selected_device_id without
    # mutating the cached state shared with all other clients.
    cloud_out = dict(state.last_cloud_meta) if state.last_cloud_meta else None
    if cloud_out is not None:
        cloud_out["selected_device_id"] = view_id

    if device_info and telemetry:
        device_info["online"] = telemetry.get("device_online", True)
        device_info["last_update_ts"] = telemetry.get("device_last_update_ts")
        device_info["offline_ts"] = telemetry.get("device_offline_ts")

    # Enabled devices expose their watchdog state; disabled devices send
    # null so the UI clears any stale AC-button decoration.
    watchdog_state = None
    if view_sn and _inverter_watchdog_enabled(view_sn, model_code):
        watchdog_state = inverter_watchdog.state_to_dict(
            inverter_watchdog.get_state(view_sn))
    return {
        "server_ts": _next_server_ts(),
        "connection_status": state.connection_status,
        "connection_error": state.connection_error,
        "device_online": telemetry.get("device_online", True) if telemetry else True,
        "device": device_info,
        "last_update_ts": (telemetry.get("device_last_update_ts") if telemetry and telemetry.get("device_last_update_ts") else state.last_update_ts),
        "telemetry": telemetry,

        # Piggy-back packs on the WS broadcast so per-pack rows update at
        # the same cadence as the SOC card. Empty list for devices without
        # packs (e.g. HomePower 3000) — UI hides the card on empty.
        "battery_packs": view_packs,
        "history": history if include_full_history else None,
        **(
            {"history_tail": history[-2:] if history else []}
            if not include_full_history
            else {}
        ),
        "mock_mode": state.backend == "mock",
        "backend": state.backend,
        "low_battery_threshold": user_settings.get("low_battery_threshold"),
        "source": state.last_source,
        "cloud": cloud_out,
        "energy": energy,
        "inverter_watchdog": watchdog_state,
        "sinope_devices": _enrich_sinope_devices(state.sinope.get_cached_devices()),
        "daikin_devices": _enrich_daikin_fan_runtime(state.daikin.get_cached_devices()),
        "hilo_meters": _enrich_hilo_meters(state.hilo.get_cached_meters()),
        "hilo_devices": state.hilo.get_cached_devices(),
        "hilo_challenges": _enrich_hilo_challenges(state.hilo.get_cached_challenges()),
        "thinq_devices": _strip_heavy_raw_fields(state.thinq.get_cached_devices()),
        "midea_devices": state.midea.get_cached_devices(),
        "tesla_devices": _strip_heavy_raw_fields(state.tesla.get_cached_devices()),
        "airthings_devices": _strip_heavy_raw_fields(_get_enriched_airthings_devices()),
        "kasa_devices": [_enrich_kasa_for_ui(d) for d in state.kasa.list_devices()] if getattr(state, "kasa", None) else [],
        "wemo_devices": [_enrich_wemo_for_ui(d) for d in state.wemo.list_devices()] if getattr(state, "wemo", None) else [],
        "myq_devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()] if getattr(state, "myq", None) else [],
        "locations": locations.list_locations(),
        "automation_rules": state.automation.list_rules() if getattr(state, "automation", None) else [],
    }


def _enrich_hilo_challenges(challenges: list[dict]) -> list[dict]:
    """Attach tariff metadata, live phase, and SQLite peak-window kWh/cost to Hilo challenges."""
    if not challenges:
        return []
    now = time.time()
    energy_inst = getattr(state, "energy", None)
    hilo_inst = getattr(state, "hilo", None)
    out: list[dict] = []

    for ch in challenges:
        if not isinstance(ch, dict):
            continue
        item = dict(ch)
        loc_id = str(item.get("location_id") or "maison").strip().lower()
        loc_cfg = locations.get_location(loc_id) or {}
        plan_id = str(loc_cfg.get("plan_id") or "")
        plan = locations.plan_for_location(loc_id)
        rate_plan = str(item.get("rate_plan") or "").strip().lower()

        is_flex_d = bool(
            rate_plan == "flex"
            or plan_id.lower().startswith("hq-tarif-flex-d")
            or plan.get("dynamic_peak")
        )
        peak_rate_cad = (
            float(plan["peak_rate"])
            if plan.get("peak_rate") is not None
            else (cost_module.FLEX_D_PEAK_RATE if is_flex_d else None)
        )

        raw_prog = str(item.get("progress") or "").strip().lower()
        p_s = hilo_client._parse_iso_ts(item.get("preheat_start_ts") or item.get("preheat_start"))
        r_s = hilo_client._parse_iso_ts(item.get("reduction_start_ts") or item.get("reduction_start"))
        r_e = hilo_client._parse_iso_ts(item.get("reduction_end_ts") or item.get("reduction_end"))
        if r_s is not None and r_e is None:
            r_e = r_s + 4 * 3600
        rc_e = hilo_client._parse_iso_ts(item.get("recovery_end_ts") or item.get("recovery_end"))
        if r_e is not None and rc_e is None:
            rc_e = r_e + 3600

        if raw_prog in ("cancelled", "canceled"):
            phase = "cancelled"
        elif r_s is not None and r_e is not None:
            if p_s is not None and now < p_s:
                phase = "scheduled"
            elif p_s is not None and p_s <= now < r_s:
                phase = "preheat"
            elif now < r_s:
                phase = "scheduled"
            elif now < r_e:
                phase = "in_progress"
            elif rc_e is not None and now < rc_e:
                phase = "recovery"
            else:
                phase = "completed"
        else:
            phase = raw_prog or "unknown"

        measured_kwh: float | None = None
        measured_source: str | None = None
        if r_s is not None and r_e is not None and now >= r_s and energy_inst is not None:
            win_start = int(r_s)
            win_end = int(min(now, r_e))
            if win_end > win_start:
                meter_wh = 0.0
                if hilo_inst is not None:
                    loc_meters = sorted(
                        hilo_inst.get_cached_meters(loc_id),
                        key=lambda m: float(m.get("power_w") or 0.0),
                        reverse=True,
                    )
                    for m in loc_meters:
                        sn = m.get("device_sn")
                        if not sn:
                            continue
                        try:
                            wh, cnt = energy_inst.window_energy_wh(sn, win_start, win_end)
                            if cnt > 0 and wh > 0:
                                meter_wh = wh
                                measured_source = "meter"
                                break
                        except Exception:
                            pass
                if meter_wh > 0:
                    measured_kwh = round(meter_wh / 1000.0, 2)
                else:
                    try:
                        est_wh, est_cnt = energy_inst.location_load_window_wh(loc_id, win_start, win_end)
                        if est_cnt > 0 and est_wh > 0:
                            measured_kwh = round(est_wh / 1000.0, 2)
                            measured_source = "estimated"
                    except Exception:
                        pass

        estimated_peak_cost_cad: float | None = None
        if measured_kwh is not None and peak_rate_cad is not None:
            estimated_peak_cost_cad = round(measured_kwh * peak_rate_cad, 2)
        elif (
            item.get("current_kwh") is not None
            and peak_rate_cad is not None
            and phase in ("in_progress", "recovery", "completed")
        ):
            estimated_peak_cost_cad = round(float(item["current_kwh"]) * peak_rate_cad, 2)

        item["plan_id"] = plan_id
        item["is_flex_d"] = is_flex_d
        item["peak_rate_cad"] = peak_rate_cad
        item["phase"] = phase
        item["measured_kwh"] = measured_kwh
        item["measured_source"] = measured_source
        item["estimated_peak_cost_cad"] = estimated_peak_cost_cad
        out.append(item)

    return out


def _enrich_hilo_meters(meters: list[dict]) -> list[dict]:
    if not meters:
        return meters
    energy_inst = getattr(state, "energy", None)
    now = int(time.time())
    tz_offset = int(device_location.get_tz_offset() or 0)
    today_since = energy_db._start_of_day(now)
    out: list[dict] = []
    for raw_m in meters:
        m = dict(raw_m)
        loc_id = str(m.get("location_id") or "maison").strip().lower()
        loc_cfg = locations.get_location(loc_id) or {}
        plan_id = str(loc_cfg.get("plan_id") or "")
        plan = locations.plan_for_location(loc_id)
        peak_events = _peak_events_for_location(loc_id)
        is_flex_d = bool(plan_id.lower().startswith("hq-tarif-flex-d") or plan.get("dynamic_peak"))
        peak_rate_cad = (
            float(plan["peak_rate"])
            if plan.get("peak_rate") is not None
            else (cost_module.FLEX_D_PEAK_RATE if is_flex_d else None)
        )

        today_hist: list[dict] = []
        sn = m.get("device_sn")
        if sn and energy_inst is not None:
            try:
                wh_fn = getattr(energy_inst, "today_output_wh", None)
                if callable(wh_fn):
                    today_wh = wh_fn(sn)
                else:
                    t = energy_inst.totals(sn)
                    today_wh = t.get("today", {}).get("output_wh", 0.0)
                m["today_kwh"] = round(today_wh / 1000.0, 2)
                now_mono = time.monotonic()
                h_key = (id(energy_inst), str(sn), now // 60)
                h_cached = _HILO_HIST_CACHE.get(h_key)
                if h_cached is not None and (now_mono - h_cached[0]) < 30.0:
                    today_hist = h_cached[1]
                else:
                    today_hist = [
                        r for r in _energy_history_light(energy_inst, sn, hours=24, bucket_s=3600)
                        if (r.get("ts") or 0) >= today_since
                    ]
                    if len(_HILO_HIST_CACHE) > 32:
                        _HILO_HIST_CACHE.clear()
                    _HILO_HIST_CACHE[h_key] = (now_mono, today_hist)
            except Exception:
                pass

        cost_info = cost_module.estimate_daily_meter_cost(
            today_hist,
            plan_id=plan_id or None,
            plan=plan,
            tz_offset_seconds=tz_offset,
            peak_events=peak_events,
            now_ts=now,
        )
        m["plan_id"] = plan_id
        m["is_flex_d"] = is_flex_d
        m["peak_rate_cad"] = peak_rate_cad
        m["current_rate_cad"] = cost_info["current_rate_cad"]
        m["current_rate_label"] = cost_info["current_rate_label"]
        m["is_peak_now"] = cost_info["is_peak_now"]
        if (m.get("today_kwh") or 0) > 0 or (m.get("power_w") or 0) > 0:
            m["today_cost_cad"] = cost_info["energy_cost_cad"]
            m["today_peak_kwh"] = cost_info["peak_kwh"]
            m["today_peak_cost_cad"] = cost_info["peak_cost_cad"]
        else:
            m["today_cost_cad"] = None
        out.append(m)
    return out


def _enrich_kasa_for_ui(d: dict) -> dict:
    """Surface the registry's cached probe state on the wire shape the
    UI expects: `online`/`is_on`/`power_w`/`type`/`error`/`status` derived from the
    last poller outcome."""
    kasa_reg = getattr(state, "kasa", None)
    online = kasa_reg.is_online(d) if kasa_reg else False
    status = kasa_reg.status_of(d) if kasa_reg else "unknown"
    sn = kasa_reg.get_device_sn(d) if kasa_reg else f"kasa_{d.get('host', '').replace('.', '_')}"
    today_kwh = None
    today_runtime_min = None
    if getattr(state, "energy", None) and sn:
        try:
            wh_fn = getattr(state.energy, "today_output_wh", None)
            if callable(wh_fn):
                today_wh = wh_fn(sn)
            else:
                t = state.energy.totals(sn)
                today_wh = t.get("today", {}).get("output_wh", 0.0)
            today_kwh = round(today_wh / 1000.0, 3)
            if hasattr(state.energy, "active_runtime_min"):
                today_runtime_min = state.energy.active_runtime_min(sn, hours=24)
        except Exception:
            pass
    return {
        **d,
        "device_sn": sn,
        "today_kwh": today_kwh,
        "today_runtime_min": today_runtime_min,
        "is_on": d.get("last_known_is_on"),
        "power_w": d.get("power_w"),
        "type": d.get("type") or "Plug",
        "online": online,
        "status": status,
        "error": d.get("last_error"),
        "last_seen_ts": d.get("last_seen_ts"),
        "location_id": d.get("location_id") or "maison",
    }


def _enrich_wemo_for_ui(d: dict) -> dict:
    """Wire shape for WeMo smart plugs (status, online, power_w / estimated)."""
    wemo_reg = getattr(state, "wemo", None)
    online = wemo_reg.is_online(d) if wemo_reg else False
    status = wemo_reg.status_of(d) if wemo_reg else "unknown"
    sn = wemo_reg.get_device_sn(d) if wemo_reg else f"wemo_{d.get('host', '').replace('.', '_')}"
    eff_w, is_est = wemo_reg.effective_power(d) if wemo_reg else (d.get("power_w"), False)
    today_kwh = None
    today_runtime_min = None
    if getattr(state, "energy", None) and sn:
        try:
            wh_fn = getattr(state.energy, "today_output_wh", None)
            if callable(wh_fn):
                today_wh = wh_fn(sn)
            else:
                t = state.energy.totals(sn)
                today_wh = t.get("today", {}).get("output_wh", 0.0)
            today_kwh = round(today_wh / 1000.0, 3)
            if hasattr(state.energy, "active_runtime_min"):
                today_runtime_min = state.energy.active_runtime_min(sn, hours=24)
        except Exception:
            pass
    return {
        **d,
        "device_sn": sn,
        "today_kwh": today_kwh,
        "today_runtime_min": today_runtime_min,
        "is_on": d.get("last_known_is_on"),
        "power_w": eff_w,
        "power_estimated": is_est,
        "type": d.get("type") or "Plug",
        "online": online,
        "status": status,
        "error": d.get("last_error"),
        "last_seen_ts": d.get("last_seen_ts"),
        "location_id": d.get("location_id") or "maison",
    }


def _enrich_myq_for_ui(d: dict) -> dict:
    """Wire shape for myQ garage doors rendered in the Plugs & Switches tab."""
    myq_reg = getattr(state, "myq", None)
    online = myq_reg.is_online(d) if myq_reg else True
    status = myq_reg.status_of(d) if myq_reg else "unknown"
    sn = myq_reg.get_device_sn(d) if myq_reg else f"myq_{d.get('id', 'garage')}"
    pwr_w = myq_reg.active_power_w(d) if myq_reg else 0.0
    door_state = d.get("door_state") or "unknown"
    is_open = door_state in ("open", "opening", "stopped")

    creds_cfg = myq_creds.load_config()
    has_ifttt_key = bool(str(creds_cfg.get("ifttt_webhook_key") or "").strip())
    close_event = str(d.get("ifttt_close_event") or "").strip()
    can_close = bool(has_ifttt_key and close_event)
    imap_info = myq_creds.resolve_imap_credentials(creds_cfg)

    today_open_min = None
    if getattr(state, "energy", None) and sn:
        try:
            open_fn = getattr(state.energy, "status_open_minutes_24h", None)
            if callable(open_fn):
                today_open_min = open_fn(sn, hours=24)
            else:
                rows = state.energy.history(sn, hours=24, bucket_s=60)
                if rows:
                    today_open_min = sum(
                        1 for r in rows if (r.get("equipment_status") or 0) in (1, 2, 3)
                    )
        except Exception:
            pass

    return {
        **d,
        "device_sn": sn,
        "door_state": door_state,
        "is_open": is_open,
        "is_on": is_open,
        "power_w": pwr_w if pwr_w > 0 else None,
        "power_estimated": True,
        "today_open_min": today_open_min,
        "can_close": can_close,
        "has_ifttt_key": has_ifttt_key,
        "imap_ready": bool(imap_info.get("ready")),
        "type": "GarageDoor",
        "online": online,
        "status": status,
        "error": d.get("last_error"),
        "last_seen_ts": d.get("last_seen_ts"),
        "location_id": d.get("location_id") or "maison",
    }


def _enrich_sinope_devices(devs: list[dict]) -> list[dict]:
    if not devs or not getattr(state, "energy", None):
        return devs
    sns = [d["device_sn"] for d in devs if d.get("device_sn")]
    if not sns:
        return devs
    wh_map: dict[str, float] | None = None
    map_fn = getattr(state.energy, "today_output_wh_map", None)
    if callable(map_fn):
        try:
            wh_map = map_fn(sns)
        except Exception:
            wh_map = None
    for d in devs:
        sn = d.get("device_sn")
        if not sn:
            continue
        try:
            if wh_map is not None:
                today_wh = wh_map.get(sn, 0.0)
            else:
                t = state.energy.totals(sn)
                today_wh = t.get("today", {}).get("output_wh", 0.0)
            d["today_kwh"] = round(today_wh / 1000.0, 2)
        except Exception:
            pass
    return devs


def _enrich_daikin_fan_runtime(devs: list[dict]) -> list[dict]:
    if not devs or not getattr(state, "energy", None):
        return devs
    for d in devs:
        sn = d.get("device_sn")
        if sn:
            try:
                rt = state.energy.fan_runtime_summary(sn, hours=1)
                d["fan_circulate_runtime_1h_min"] = rt["circulating_min"]
                d["fan_total_runtime_1h_min"] = rt["total_fan_min"]
            except Exception:
                pass
        did = str(d.get("id") or "")
        if did:
            try:
                rcfg = daikin_rules.get_rules(did)
                d["rules_enabled"] = bool(rcfg.get("rules_enabled"))
                d["rules_count"] = len(rcfg.get("rules") or [])
                d["active_rule_id"] = rcfg.get("active_rule_id")
                d["active_rule_name"] = rcfg.get("active_rule_name")
                d["last_rule_applied_summary"] = rcfg.get("last_applied_summary")
            except Exception:
                pass
    return devs


_AIRTHINGS_LT_CACHE: dict[str, tuple[float, dict | None]] = {}
_AIRTHINGS_LT_CACHE_TTL_S = 60.0
AIRTHINGS_LONG_TERM_DAYS = 30


def _enrich_airthings_devices(devs: list[dict], *, force_refresh: bool = False) -> list[dict]:
    """Shallow-copy Airthings devices and compute 30-day SQLite long-term radon when native is absent."""
    if not devs:
        return []
    energy_inst = getattr(state, "energy", None)
    now_mono = time.monotonic()
    out: list[dict] = []
    for raw_d in devs:
        if not isinstance(raw_d, dict):
            continue
        d = dict(raw_d)
        if d.get("has_native_long_term") is True and d.get("radon_long_term_bq") is not None:
            d["radon_long_term_source"] = "native"
            out.append(d)
            continue

        sn = d.get("device_sn")
        lt: dict | None = None
        if sn and energy_inst is not None and hasattr(energy_inst, "airthings_long_term_radon"):
            cached = _AIRTHINGS_LT_CACHE.get(sn)
            if not force_refresh and cached is not None and (now_mono - cached[0]) < _AIRTHINGS_LT_CACHE_TTL_S:
                lt = cached[1]
            else:
                try:
                    lt = energy_inst.airthings_long_term_radon(sn, max_days=AIRTHINGS_LONG_TERM_DAYS)
                    _AIRTHINGS_LT_CACHE[sn] = (now_mono, lt)
                except Exception:
                    lt = cached[1] if cached is not None else None

        if lt is not None:
            d["radon_long_term_bq"] = lt["avg_bq"]
            d["radon_long_term_pci"] = lt["avg_pci"]
            d["radon_long_term_source"] = "computed"
            d["radon_long_term_days"] = lt["span_days"]
            d["radon_long_term_hours"] = lt["span_hours"]
            d["radon_long_term_since_ts"] = lt["first_ts"]
            d["radon_long_term_samples"] = lt["sample_count"]
        elif d.get("radon_short_term_bq") is not None:
            st_bq = d["radon_short_term_bq"]
            d["radon_long_term_bq"] = st_bq
            d["radon_long_term_pci"] = (
                d.get("radon_short_term_pci")
                if d.get("radon_short_term_pci") is not None
                else airthings_client.bq_to_pci(st_bq)
            )
            d["radon_long_term_source"] = "short_term_fallback"
            d["radon_long_term_days"] = 0.0
            d["radon_long_term_hours"] = 0.0
        out.append(d)
    return out


def _get_enriched_airthings_devices(
    location_id: str | None = None,
    *,
    force_refresh: bool = False,
) -> list[dict]:
    return _enrich_airthings_devices(
        state.airthings.get_cached_devices(location_id),
        force_refresh=force_refresh,
    )


# ---------- FastAPI ----------
def _find_sun_phases(forecast_hours: list[dict]) -> tuple[int | None, int | None, dict, dict]:
    """Walk a forecast and return (sunset_ts, sunrise_ts, sunset_entry,
    sunrise_entry). Sunset = last hour with solar_w > 0 before a dark run.
    Sunrise = first hour with solar_w > 0 after a dark run. Either may be
    None if not found within the forecast window."""
    sunset_ts: int | None = None
    sunrise_ts: int | None = None
    sunset_entry: dict = {}
    sunrise_entry: dict = {}
    in_day = (forecast_hours[0].get("solar_w") or 0) > 0 if forecast_hours else False
    for i, h in enumerate(forecast_hours):
        sun = (h.get("solar_w") or 0) > 0
        if in_day and not sun:
            # transition day → night: previous hour was sunset
            if i > 0:
                sunset_ts = int(forecast_hours[i - 1]["ts"])
                sunset_entry = forecast_hours[i - 1]
        if not in_day and sun:
            # transition night → day: previous hour was the last dark hour
            # (i.e., sunrise's predicted SOC)
            if i > 0 and sunrise_ts is None:
                sunrise_ts = int(forecast_hours[i - 1]["ts"])
                sunrise_entry = forecast_hours[i - 1]
                break
        in_day = sun
    return sunset_ts, sunrise_ts, sunset_entry, sunrise_entry


def _local_date_str(ts: int, tz_offset_seconds: int) -> str:
    """ISO YYYY-MM-DD in the user's local TZ."""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(
        ts + tz_offset_seconds, tz=timezone.utc
    ).strftime("%Y-%m-%d")


async def _update_daily_summary(device_sn: str, fcast: dict,
                                tz_offset_seconds: int) -> None:
    """Fill in today's daily_solar_summary row with whatever we currently
    know — predicted values for moments still ahead, actual values pulled
    from the samples table for moments already past. Called from the
    smart-charge tick (every 5 min) so the row converges to ground truth
    progressively."""
    fc = fcast.get("forecast") or []
    if not fc:
        return
    sunset_ts, sunrise_ts, sunset_e, sunrise_e = _find_sun_phases(fc)
    now = int(time.time())
    today = _local_date_str(now, tz_offset_seconds)

    pred_sunset = sunset_e.get("predicted_soc") if sunset_e else None
    pred_sunrise = sunrise_e.get("predicted_soc") if sunrise_e else None

    main_wh, pack_wh = _capacity_hints(device_sn)
    actual_sunset = (state.energy.system_soc_at(
                         device_sn, sunset_ts,
                         main_capacity_wh=main_wh,
                         pack_capacity_wh=pack_wh)
                     if sunset_ts and sunset_ts <= now else None)
    actual_sunrise = (state.energy.system_soc_at(
                          device_sn, sunrise_ts,
                          main_capacity_wh=main_wh,
                          pack_capacity_wh=pack_wh)
                      if sunrise_ts and sunrise_ts <= now else None)

    state.energy.upsert_daily_summary(
        device_sn=device_sn, local_date=today,
        sunset_ts=sunset_ts, sunrise_ts=sunrise_ts,
        predicted_sunset_soc_pct=pred_sunset,
        actual_sunset_soc_pct=actual_sunset,
        predicted_sunrise_soc_pct=pred_sunrise,
        actual_sunrise_soc_pct=actual_sunrise,
    )
    # Back-fill any past rows whose actuals are still null. Each row's
    # `sunrise_ts` typically falls on the FOLLOWING calendar day, so
    # today's tick can never back-fill yesterday's sunrise from the
    # single-row write above. The back-fill walks the last 14 days
    # and fills in actuals for any (sunset_ts, sunrise_ts) that has
    # aged into the past with samples available.
    try:
        state.energy.backfill_daily_actuals(
            device_sn,
            main_capacity_wh=main_wh,
            pack_capacity_wh=pack_wh,
        )
    except Exception as e:
        log.debug("daily summary backfill failed: %s", e)


# Per-pack temperature (`it`, internal °C) was historically unreliable on
# the 5000 Plus — values like 4°C at 20°C+ ambient, or 135°C next to packs
# reading 78°C. We used to strip it entirely. It's now PASSED THROUGH for
# DISPLAY ONLY: the per-pack dropdown shows each pack's reported temp so
# the user can eyeball whether a firmware update fixed reporting. It is
# NOT consumed by any logic — the drain model, forecast, and controllers
# use pack SOC (`rb`) and capacity, never temperature — and the UI flags
# any out-of-plausible-band value as untrusted (amber, with a tooltip)
# rather than treating it as real.
def _sanitize_pack_telemetry(packs: list[dict]) -> list[dict]:
    """Pass the cloud's pack list through unchanged. Retained as the
    single per-pack ingestion hook for any future field cleaning;
    per-pack temperature is intentionally NOT stripped anymore (it's
    display-only — see the note above)."""
    return packs


_unknown_models_warned: set[int] = set()


# Plausible Wh range for any "capacity-shaped" number we find. Below
# the floor it's probably a setting in some other unit (Ah, V); above
# the ceiling it's probably a counter or a timestamp leaked through.
_PROBE_WH_MIN = 500.0
_PROBE_WH_MAX = 200_000.0
# Keys whose name suggests battery capacity. Case-insensitive substring.
_PROBE_CAPACITY_KEY_RE = re.compile(
    r"capacity|battery_?wh|cell_?wh|nominal_?wh|rated_?wh", re.IGNORECASE,
)
_PROBE_KWH_KEY_RE = re.compile(r"kwh|kw_?h", re.IGNORECASE)


def _extract_capacity_candidates(probe_results: dict | None) -> list[dict]:
    """Walk a probe-endpoints response tree and find numeric values
    that look like a battery capacity. Returns a list of candidate
    dicts {endpoint, key_path, raw_value, capacity_wh, units}, sorted
    by descending plausibility (currently: prefer 5040, 2042, etc. —
    "round" Wh figures Jackery uses)."""
    if not isinstance(probe_results, dict):
        return []
    candidates: list[dict] = []

    def _walk(obj: Any, endpoint: str, path: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                _walk(v, endpoint, f"{path}.{k}" if path else k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _walk(v, endpoint, f"{path}[{i}]")
        elif isinstance(obj, (int, float)) and obj > 0:
            leaf = path.rsplit(".", 1)[-1].split("[")[0]
            if not _PROBE_CAPACITY_KEY_RE.search(leaf):
                return
            wh: float | None = None
            units = "wh"
            if _PROBE_KWH_KEY_RE.search(leaf) and 0.5 <= obj <= 200:
                wh = float(obj) * 1000.0
                units = "kwh"
            elif _PROBE_WH_MIN <= obj <= _PROBE_WH_MAX:
                wh = float(obj)
            if wh is not None:
                candidates.append({
                    "endpoint": endpoint,
                    "key_path": path,
                    "raw_value": obj,
                    "capacity_wh": wh,
                    "units": units,
                })

    for endpoint, response in probe_results.items():
        if isinstance(response, dict):
            _walk(response, endpoint, "")

    # De-duplicate identical (endpoint, value) pairs — the same number
    # often surfaces multiple times in nested structures.
    seen: set[tuple[str, float]] = set()
    deduped = []
    for c in candidates:
        key = (c["endpoint"], c["capacity_wh"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(c)
    return deduped


async def _auto_probe_device(device_sn: str, device_id: str,
                              model_code: int, model_name: str) -> None:
    """Background task: probe the cloud for an unknown device,
    extract capacity candidates, and stash results in state for the
    Device tab to render. Idempotent per device_sn so a re-trigger
    while a probe is in flight is a no-op."""
    if not device_sn or device_sn in state.auto_probe_in_flight:
        return
    state.auto_probe_in_flight.add(device_sn)
    try:
        rpc = getattr(state.client, "_rpc", None)
        if rpc is None:
            log.debug("auto-probe skipped: bridge RPC unavailable")
            return
        log.info("Auto-probing cloud for unknown model_code=%s "
                 "(device_sn=%s, name=%r) — looking for capacity hints…",
                 model_code, device_sn, model_name)
        try:
            result = await asyncio.wait_for(
                rpc("cloud_probe", device_id=device_id), timeout=30.0,
            )
        except (TimeoutError, Exception) as e:
            log.warning("auto-probe failed for device_sn=%s: %s", device_sn, e)
            state.auto_probe_results[device_sn] = {
                "device_sn": device_sn, "model_code": model_code,
                "model_name": model_name, "device_id": device_id,
                "ts": time.time(), "error": str(e)[:200],
                "candidates": [], "raw": {},
            }
            return
        raw = (result or {}).get("results") or {}
        candidates = _extract_capacity_candidates(raw)
        state.auto_probe_results[device_sn] = {
            "device_sn": device_sn, "model_code": model_code,
            "model_name": model_name, "device_id": device_id,
            "ts": time.time(), "error": None,
            "candidates": candidates, "raw": raw,
        }
        if candidates:
            log.info("Auto-probe found %d capacity candidate(s) for "
                     "device_sn=%s: %s", len(candidates), device_sn,
                     [(c["endpoint"], c["key_path"], c["capacity_wh"])
                      for c in candidates[:5]])
        else:
            log.info("Auto-probe found no capacity candidates for "
                     "device_sn=%s; user will need to set a per-device "
                     "override or PR models.json. Probed endpoints: %s",
                     device_sn, list(raw.keys()))
    finally:
        state.auto_probe_in_flight.discard(device_sn)


def _flag_unknown_models(cloud_meta: dict | None) -> None:
    """Loudly log devices whose model_code isn't in the catalog. Once
    per process per model_code so the warning stays useful instead of
    spamming. Also kicks off a background auto-probe of the cloud for
    capacity hints. The Device tab surfaces both in the UI."""
    if not isinstance(cloud_meta, dict):
        return
    for d in cloud_meta.get("devices") or []:
        if not isinstance(d, dict):
            continue
        mc = d.get("model_code")
        if mc is None:
            continue
        try:
            mc_int = int(mc)
        except (TypeError, ValueError):
            continue
        if mc_int in forecaster.BATTERY_CAPACITY_WH:
            continue
        if mc_int in _unknown_models_warned:
            continue
        _unknown_models_warned.add(mc_int)
        log.warning(
            "Unknown Jackery model_code=%s (model_name=%r, name=%r, "
            "device_sn=%s); using fallback capacity %d Wh. Consider "
            "adding it to models.json — see README's 'Adding a new "
            "Jackery model' section.",
            mc_int, d.get("model_name"), d.get("name"),
            d.get("device_sn") or "?",
            forecaster.DEFAULT_BATTERY_CAPACITY_WH,
        )
        device_sn = d.get("device_sn") or ""
        device_id = d.get("device_id") or ""
        if device_sn and device_id:
            asyncio.create_task(_auto_probe_device(
                device_sn, device_id, mc_int,
                d.get("model_name") or d.get("name") or "",
            ))


# ============================================================
# Per-device parameter resolution ladder
# ============================================================
# Single entry point for "what value should we use for parameter X on
# device Y?". Walks: user override (DB) → cached fit (DB) → live fit
# → catalog/probe → default → unknown. Every call returns a dict
# {value, source, ...} so callers can render "where this came from"
# in the UI and decide whether to ask the user.
#
# Adding a new resolvable parameter:
#  1. Append to energy_db.DEVICE_PARAM_KEYS so the UI knows about it
#  2. Add a clause below for the live-fit / catalog steps
#
# The DB rows themselves are written by either the UI ("user" source)
# or by background fits ("fit" / "probe" source) so the resolver can
# always read from DB first and avoid recomputing on every call.

# Cache the freshly-fit values on a short timer so the resolver can be
# hit on every API call without re-doing the math each time.
_param_fit_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_PARAM_FIT_CACHE_TTL_S = 60.0


def _resolved_capacity_wh(device_sn: str | None) -> int:
    """The total system capacity (main + N expansion packs) for this
    device, in Wh. Mirrors the `battery_capacity_wh` resolver branch
    so other fits (idle overhead, charge efficiency) compute against
    the same number the simulator uses. Without this helper, callers
    would have to repeat the user-override → catalog → packs ladder
    by hand, and easily skip a step (which we did — the fit branches
    were passing `model_code=None` to _total_capacity_wh, getting the
    3024 Wh fallback * pack_count instead of the real 30240 Wh)."""
    if not device_sn:
        return forecaster.DEFAULT_BATTERY_CAPACITY_WH
    override = state.energy.get_capacity_override(device_sn)
    if override:
        return int(override)
    d = next((x for x in state.energy.list_devices()
              if x.get("device_sn") == device_sn), None)
    mc = (d or {}).get("model_code")
    return _total_capacity_wh(device_sn, mc)


def _cached_history(device_sn: str) -> list[dict]:
    """One-shot 14d history pull, used by the resolver's live-fit
    branch. Memoized via _param_fit_cache so multiple param lookups
    in the same request don't re-query the DB.

    Passes capacity hints so `db.history()` populates `system_soc` on
    multi-pack rigs. Without them, the forecaster fits silently fall
    back to integer `battery_pct` (main pack only) with 1pp
    quantization noise, which on this device inflates the implied
    parasitic to ~400W via quantization rounding — a 2026-05-12
    regression bisected to this missing hint. Mirrors the canonical
    `state.energy.history` call in `build_forecast`."""
    key = (device_sn, "_history")
    now = time.time()
    cached = _param_fit_cache.get(key)
    if cached and now - cached[0] < _PARAM_FIT_CACHE_TTL_S:
        return cached[1]  # type: ignore[return-value]
    main_wh, pack_wh = _capacity_hints(device_sn)
    h = state.energy.history(
        device_sn, hours=14 * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
    )
    _param_fit_cache[key] = (now, h)
    return h


def resolve_device_param(device_sn: str, key: str) -> dict[str, Any]:
    """Walk the resolution ladder for `key` on `device_sn`. Returns a
    dict with at least {value, source}; may also include n_samples,
    confidence, note, updated_at when those make sense.

    Source values, in priority order:
      'user'    — user-set override in DB (Device tab form, etc.)
      'fit'     — cached fit from DB (auto-fit results, persisted)
      'probe'   — cloud-probe result (e.g. discovered capacity)
      'catalog' — bundled lookup (models.json for capacity)
      'default' — population fallback (cold-start)
      'unknown' — none of the above; UI should ask the user

    The resolver writes back fresh fits to DB (source='fit') so a
    subsequent call returns the cached value without recomputing.
    """
    if not device_sn or not key:
        return {"value": None, "source": "unknown"}

    # Step 1: anything stored in DB wins (user overrides + cached fits).
    stored = state.energy.get_device_param(device_sn, key)
    if stored and stored.get("value") is not None:
        if stored.get("source") == "user":
            return {**stored, "source": "user"}
        # Source-of-truth is always the live re-resolution: fits are
        # sub-millisecond once `_cached_history` memoizes the 14d
        # window for the request, and probes are bounded. The DB row
        # is a record of the latest result for UI staleness display
        # and historical analysis, NOT a cache that shadows the
        # current fit. Earlier we cached 'fit'/'probe' results for
        # 24h, which had the awful side effect of locking in buggy
        # values across deploys. Now, only `source='user'` returns
        # early — every other key re-runs the ladder.

    # Step 2: live computation per parameter.
    if key == "battery_capacity_wh":
        # Return the SYSTEM-wide capacity (main + N expansion packs),
        # not just the per-unit catalog value — that's what the
        # simulator actually uses. Source priority: user override
        # (capacity_wh_override) > catalog * packs > default.
        try:
            override = state.energy.get_capacity_override(device_sn)
            if override:
                state.energy.set_device_param(
                    device_sn, key, float(override), source="user",
                    note="capacity_wh_override",
                )
                return {"value": float(override), "source": "user",
                        "updated_at": int(time.time())}
            d = next((x for x in state.energy.list_devices()
                      if x.get("device_sn") == device_sn), None)
            mc = (d or {}).get("model_code")
            total = _total_capacity_wh(device_sn, mc)
            source = "catalog" if mc in forecaster.BATTERY_CAPACITY_WH else "default"
            n_packs = len(state.battery_packs_by_sn.get(device_sn, []))
            pack_note = f"unité principale + {n_packs} bloc{'s' if n_packs > 1 else ''}" if n_packs else "unité principale seule"
            state.energy.set_device_param(
                device_sn, key, float(total), source=source,
                note=pack_note,
            )
            return {"value": float(total), "source": source,
                    "note": pack_note,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s catalog failed: %s", device_sn, key, e)

    elif key == "max_charge_w":
        # Step 0: an explicit value in smart_charge config (set by the
        # user via the Smart-charge form on the Automation tab) wins
        # over the auto-fit. The Device-tab `device_params` 'user'
        # override is already handled by the early-return at the top
        # of this function — this is the SECOND user channel.
        try:
            if smart_charge.has_user_set_field(device_sn, "max_charge_w"):
                cfg = smart_charge.get_config(device_sn)
                cfg_w = float(cfg.get("max_charge_w") or 0)
                if cfg_w > 0:
                    state.energy.set_device_param(
                        device_sn, key, cfg_w, source="user",
                        note="depuis la Recharge intelligente (Automatisation)",
                    )
                    return {"value": cfg_w, "source": "user",
                            "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s smart_charge lookup failed: %s",
                      device_sn, key, e)

        try:
            tz_off = int(device_location.get_tz_offset() or 0)
            wx = state.energy.list_weather_observations(
                since_ts=int(time.time()) - 14 * 86400, limit=14 * 24,
            )
            w, n = forecaster.fit_max_charge_w(
                _cached_history(device_sn),
                tz_offset_seconds=tz_off, weather_hourly=wx,
            )
            if w is not None:
                state.energy.set_device_param(
                    device_sn, key, w, source="fit", n_samples=n,
                    confidence=("high" if n >= 30 else "medium" if n >= 12 else "low"),
                )
                return {"value": w, "source": "fit", "n_samples": n,
                        "updated_at": int(time.time())}
            # Fit returned None — no qualifying samples after filtering.
            # Write a default ourselves so the next call sees `default`
            # instead of falling through to whatever stale fit was here
            # before. Without this, an old buggy fit's value can't be
            # displaced even with the new filter rejecting all samples.
            default_w = float(smart_charge.DEFAULT_CONFIG.get("max_charge_w") or 800)
            state.energy.set_device_param(
                device_sn, key, default_w, source="default",
                n_samples=n, note="aucun échantillon de recharge admissible",
            )
            return {"value": default_w, "source": "default",
                    "n_samples": n, "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    elif key == "inverter_overhead_pct":
        try:
            cap = _resolved_capacity_wh(device_sn)
            # Use the joint drain-model fit so the percentage and the
            # parasitic baseline come from the same regression — the
            # standalone percentage fit systematically overestimates
            # overhead on devices with significant constant draw.
            _parasitic_w, pct, n = forecaster.fit_drain_model(
                _cached_history(device_sn), cap,
                pack_count=_pack_count_for(device_sn),
            )
            source = "fit" if n >= 5 else "default"
            state.energy.set_device_param(
                device_sn, key, pct, source=source, n_samples=n,
                confidence=("high" if n >= 20 else "medium" if n >= 10 else "low"),
            )
            return {"value": pct, "source": source, "n_samples": n,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    elif key == "parasitic_w":
        try:
            cap = _resolved_capacity_wh(device_sn)
            parasitic, _pct, n = forecaster.fit_drain_model(
                _cached_history(device_sn), cap,
                pack_count=_pack_count_for(device_sn),
            )
            source = "fit" if n >= 5 else "default"
            state.energy.set_device_param(
                device_sn, key, parasitic, source=source, n_samples=n,
                confidence=("high" if n >= 20 else "medium" if n >= 10 else "low"),
            )
            return {"value": parasitic, "source": source, "n_samples": n,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    elif key == "charge_efficiency":
        try:
            cap = _resolved_capacity_wh(device_sn)
            v, n = forecaster.fit_charge_efficiency(_cached_history(device_sn), cap)
            source = "fit" if n >= 5 else "default"
            state.energy.set_device_param(
                device_sn, key, v, source=source, n_samples=n,
                confidence=("high" if n >= 20 else "medium" if n >= 10 else "low"),
            )
            return {"value": v, "source": source, "n_samples": n,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    elif key == "solar_coefficient":
        try:
            ehist = _cached_history(device_sn)
            # The solar fit needs paired weather + energy samples; we
            # only have weather observations stored locally. Query the
            # last 14d.
            wx = state.energy.list_weather_observations(
                since_ts=int(time.time()) - 14 * 86400, limit=14 * 24,
            )
            k_val, n = forecaster.fit_solar_coefficient(ehist, wx)
            source = "fit" if n >= forecaster.MIN_FIT_SAMPLES else "default"
            state.energy.set_device_param(
                device_sn, key, k_val, source=source, n_samples=n,
                confidence=("high" if n >= 20 else "medium" if n >= 5 else "low"),
            )
            return {"value": k_val, "source": source, "n_samples": n,
                    "updated_at": int(time.time())}
        except Exception as e:
            log.debug("resolve %s/%s fit failed: %s", device_sn, key, e)

    # Last resort: a fit raised an exception or returned None but we
    # have a previously-stored value — better than telling the caller
    # "unknown" when we have history.
    if stored and stored.get("value") is not None:
        return {**stored, "source": stored.get("source") or "unknown"}

    # Nothing available — caller surfaces "ask user" UI.
    return {"value": None, "source": "unknown"}


def _smart_charge_floor_pct(device_sn: str | None) -> float | None:
    """Always returns None — the displayed/persisted prediction is now
    the unclamped truth, regardless of smart-charge mode.

    Background: an earlier iteration applied a floor in the simulator
    matching `target_sunrise_soc_pct` so that long-lead predictions
    didn't saturate at 0% (the controller would grid-charge in active
    mode, holding SOC at target). The user pushed back 2026-05-06: the
    prediction should show the TRUTH — what the battery will actually
    do without intervention. The controller's intervention is a separate
    concept, surfaced via the smart-charge plan (predicted vs target +
    deficit + charge schedule). Conflating them was a feedback loop
    where the forecast lied to make the controller's behavior look
    prettier, and it hid real model bias from the AI advisor (anomaly
    2026-05-06T03:42 explicitly recommended exposing the unclamped
    forecast).

    The function is kept (returning None) rather than ripped out so the
    git blame / rollback path is obvious. compute_plan still computes a
    deficit against the baseline; with floor=None for everyone, the
    `forecast` and `baseline_forecast` arguments to compute_plan are
    identical, which the deficit math handles correctly."""
    return None


def _car_load_w(device_sn: str | None) -> float:
    """Configured EV-charger draw for the solar-charge plug.

    Passed to `forecaster.build_forecast` so historical solar-charge
    diversion is netted out of the learned load profile (via the
    controller's plug-state log) instead of being mis-learned as
    household demand — which inflated the weekend profile ~2-3x and
    drove the forecast to predict 0% SOC on sunny days."""
    try:
        return float(solar_charge.get_config(device_sn).get("car_load_w") or 1400)
    except Exception:
        return 1400.0


async def _smart_charge_evaluate(record: bool = True,
                                 device_sn: str | None = None):
    """Pull the inputs the smart-charge module needs, compute a Plan, and
    (in active mode) toggle the configured Kasa plug. Per-device — pass
    device_sn to evaluate a specific one; defaults to the active device.
    record=False skips history + side effects."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return None
    cfg = smart_charge.get_config(device_sn)
    if cfg["mode"] == "off":
        return None

    # Resolve metadata for the target device — fall back to active device's
    # model_code if we don't have it stored, since the per-device telemetry
    # cache doesn't carry model_code.
    active_sn = state.device.device_sn if state.device else None
    if device_sn == active_sn:
        model_code = getattr(state.device, "model_code", None)
        cloud = state.last_cloud_meta or {}
        devs_t = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
        main_soc = float((state.last_status or {}).get("battery_percent") or 50)
    else:
        cloud = state.last_cloud_meta or {}
        devs = (cloud.get("devices") or []) if isinstance(cloud, dict) else []
        meta = next((d for d in devs if str(d.get("device_sn")) == device_sn), {})
        model_code = meta.get("model_code")
        devs_t = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
        entry = devs_t.get(device_sn) or {}
        t = entry.get("telemetry") or {}
        main_soc = float(t.get("battery_percent") or 50)

    # Inputs: forecast (uses the same cached weather as the Forecast tab),
    # current SOC, capacity (override-aware), TOU plan, tz offset.
    sc_plan, sc_peaks = _cost_plan_and_peaks(device_sn)
    loc = device_location.get() or {}
    if not loc.get("latitude"):
        # No location → no forecast → no decision possible. Surface this in
        # the history so the user knows.
        return smart_charge.compute_plan(
            config=cfg, current_soc_pct=None,
            forecast={"forecast": []}, cost_plan=sc_plan,
            capacity_wh=_total_capacity_wh(device_sn, model_code),
            peak_events=sc_peaks,
        )
    lat, lon = loc["latitude"], loc["longitude"]
    weather = await weather_client.fetch_irradiance(lat, lon)
    if weather.get("error"):
        return None
    # If packs are attached, the forecaster needs the system-wide SOC to
    # match the system-wide capacity it'll be paired with.
    starting_soc = _system_soc_pct(main_soc, device_sn, model_code)
    main_wh, pack_wh = _capacity_hints(device_sn)
    energy_hist = await asyncio.to_thread(
        state.energy.history,
        device_sn, hours=14 * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
    )
    capacity = _total_capacity_wh(device_sn, model_code)
    pack_count = _pack_count_for(device_sn)
    tz_off = int(weather.get("utc_offset_seconds") or device_location.get_tz_offset() or 0)
    car_load_w = _car_load_w(device_sn)
    fcast = await asyncio.to_thread(
        forecaster.build_forecast,
        energy_history=energy_hist,
        weather_hourly=weather["hourly"],
        starting_soc_pct=starting_soc,
        capacity_wh=capacity,
        ac_charge_floor_pct=_smart_charge_floor_pct(device_sn),
        car_load_w=car_load_w,
        pack_count=pack_count,
        utc_offset_seconds=tz_off,
    )
    # Counterfactual — same forecast computed without the AC charge
    # floor injected. Used by compute_plan to decide if AC is actually
    # needed; with the floor on, predicted_sunrise_soc is at the target
    # by construction and the deficit math collapses to zero.
    baseline_fcast = await asyncio.to_thread(
        forecaster.build_forecast,
        energy_history=energy_hist,
        weather_hourly=weather["hourly"],
        starting_soc_pct=starting_soc,
        capacity_wh=capacity,
        ac_charge_floor_pct=None,
        car_load_w=car_load_w,
        pack_count=pack_count,
        utc_offset_seconds=tz_off,
    )
    # If we don't have enough history yet to fit a trustworthy forecast,
    # don't act on it — return a no-op plan so the controller stays in
    # "skip" until the forecaster reports ready=True.
    if not fcast.get("ready"):
        readiness = fcast.get("readiness", {})
        return smart_charge.compute_plan(
            config=cfg, current_soc_pct=starting_soc,
            forecast={"forecast": []}, cost_plan=sc_plan,
            capacity_wh=capacity,
            tz_offset_seconds=int(loc.get("utc_offset_seconds") or 0),
            forecast_unavailable_reason=(
                f"calibrating: {readiness.get('have_hours', 0)}h of "
                f"{readiness.get('needed_hours', 24)}h captured"
            ),
            peak_events=sc_peaks,
        )
    # Persist the forecast so we have a continuous trace for predicted-vs-
    # actual analytics, regardless of whether the Forecast tab is open.
    # PK collapses multiple writes within an hour so cost is bounded.
    if record:
        try:
            state.energy.record_forecast(device_sn, time.time(), fcast["forecast"])
        except Exception as e:
            log.debug("forecast persist (smart_charge) failed: %s", e)
    plan = smart_charge.compute_plan(
        config=cfg, current_soc_pct=starting_soc,
        forecast=fcast, baseline_forecast=baseline_fcast,
        cost_plan=sc_plan,
        capacity_wh=capacity,
        tz_offset_seconds=int(loc.get("utc_offset_seconds") or 0),
        peak_events=sc_peaks,
    )

    # Always update the daily sunset/sunrise summary regardless of mode —
    # it's pure data tracking, not a control action.
    if record:
        try:
            await _update_daily_summary(
                device_sn, fcast, int(loc.get("utc_offset_seconds") or 0))
        except Exception as e:
            log.debug("daily summary update failed: %s", e)

    executed = False
    if record and cfg["mode"] == "active" and plan.action in ("on", "off"):
        host = cfg.get("kasa_device_host")
        if host:
            try:
                await kasa_client.set_state(host, plan.action == "on")
                executed = True
            except Exception as e:
                log.warning("smart_charge Kasa toggle failed: %s", e)

    if record:
        narration = ""
        # Belt-and-suspenders: even if the toggle is on, skip narration
        # when no usable key exists — covers the case where the user
        # cleared the key but didn't notice the toggle was still ticked.
        if cfg.get("claude_enabled"):
            try:
                import claude_narrator
                if claude_narrator.has_usable_key():
                    narration = await _smart_charge_narrate(plan)
            except Exception as e:
                log.debug("claude narration skipped: %s", e)
        # The decisions table was silently empty for weeks because we
        # were calling a non-existent smart_charge.record_decision —
        # the AttributeError got eaten by the loop's broad except. Use
        # the actual energy_db method, with the Plan converted to a dict.
        try:
            state.energy.record_smart_charge_decision(
                device_sn=device_sn,
                plan=plan.to_dict() if hasattr(plan, "to_dict") else plan,
                executed=executed,
                narration=narration,
            )
        except Exception as e:
            log.warning("smart_charge: failed to record decision: %s", e)
    return plan


async def _smart_charge_narrate(plan) -> str:
    """Optional Claude narration. Off by default — only invoked when the
    user explicitly enables it in Settings. Stub returns empty string until
    the Anthropic SDK is wired up."""
    try:
        import claude_narrator
        return await claude_narrator.narrate_smart_charge(plan)
    except Exception as e:
        log.debug("claude narration failed: %s", e)
        return ""


async def smart_charge_loop():
    """Periodic tick — every 5 minutes, run the smart-charge evaluator
    for every device that has a per-device config saved (mode != off)."""
    bo = _backoff.LoopBackoff(max_s=30 * 60)
    while True:
        try:
            configs = smart_charge.get_all_configs()
            # Fall back to evaluating just the active device when no
            # per-device configs exist (legacy path).
            if not configs and state.device and state.device.device_sn:
                await _smart_charge_evaluate(record=True)
            for sn, cfg in configs.items():
                if cfg.get("mode") == "off":
                    continue
                try:
                    await _smart_charge_evaluate(record=True, device_sn=sn)
                except Exception as e:
                    log.warning("smart_charge tick failed for %s: %s", sn, e)
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.warning("smart_charge loop iteration failed: %s", e)
        await asyncio.sleep(bo.next_sleep(5 * 60))


# ---------- Inverter recovery watchdog (AC-port auto-restart) ----------
# Stored in the existing per-device parameter table; an absent override
# preserves the 5000 Plus behavior and leaves every other model alone.
_INVERTER_WATCHDOG_ENABLED_KEY = "inverter_watchdog_enabled"


def _inverter_watchdog_enabled(device_sn: str, model_code: int | None) -> bool:
    override = state.energy.get_device_param(
        device_sn, _INVERTER_WATCHDOG_ENABLED_KEY)
    if override is not None and override.get("value") is not None:
        return bool(override["value"])
    return model_code in inverter_watchdog.EXPLORER_5000_PLUS_MODEL_CODES


def _inverter_watchdog_device_context(device_sn: str | None) -> tuple[str, int | None]:
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device — pass device_sn explicitly")
    if state.device and state.device.device_sn == device_sn:
        return device_sn, state.device.model_code
    for device in (state.last_cloud_meta or {}).get("devices") or []:
        if str(device.get("device_sn")) == device_sn:
            return device_sn, device.get("model_code")
    raise HTTPException(404, "Jackery device not found")


# Strong refs for in-flight AC off->on cycle tasks: asyncio holds tasks
# only weakly, and losing one between the "off" and the "on" is the
# exact outage this feature exists to prevent.
_WATCHDOG_CYCLE_TASKS: set = set()

async def _inverter_watchdog_tick(device_sn: str, telemetry: dict,
                                  model_code: int | None,
                                  frame_ts: float | None = None) -> None:
    """Drive the inverter-recovery state machine for one device.

    Called from the poll_loop per-device write-sample loop, so we
    re-evaluate every cloud poll tick (default 2s). When the state
    machine says "retry", fire an AC-on MQTT command via the cloud
    client. Best-effort: any failure logs at debug and bails — the
    inverter recovery layer must never break telemetry persistence."""
    if not device_sn or not _inverter_watchdog_enabled(device_sn, model_code):
        return
    ac_on = bool(telemetry.get("ac_on"))
    out_w = telemetry.get("output_power_w")
    solar_w = telemetry.get("solar_input_w")
    ac_input_w = telemetry.get("ac_input_w")
    rs = inverter_watchdog.get_state(device_sn)
    prior_attempts = rs.consecutive_attempts
    prior_error = rs.error_message
    prior_solar_suspended = rs.solar_suspended
    # Hardware-trip detection is OPT-IN: 0 disables. Operators set the
    # floor below their known 24/7 base load (this rig: house never drops
    # under ~450W, so 100W can only ever mean the inverter died).
    collapse_floor = float(
        user_settings.get("inverter_trip_recovery_min_w") or 0)
    action = inverter_watchdog.evaluate(
        rs, ac_on, float(out_w) if out_w is not None else None,
        solar_w=float(solar_w) if solar_w is not None else None,
        ac_input_w=float(ac_input_w) if ac_input_w is not None else None,
        sample_ts=frame_ts, collapse_floor_w=collapse_floor)
    # Edge-triggered logging: only log on state transitions so the
    # event log stays clean while we're idle.
    if action == "solar_suspended" and not prior_solar_suspended:
        log.info(
            "inverter_watchdog: %s suspended during unloaded solar charging "
            "(solar=%.0fW, load=0W)",
            device_sn, float(solar_w or 0),
        )
    elif prior_solar_suspended and not rs.solar_suspended:
        log.info(
            "inverter_watchdog: %s resumed from solar suspension "
            "(ac_on=%s, ac_input_w=%.0fW)",
            device_sn, ac_on, float(ac_input_w or 0),
        )
    if action in ("retry", "cycle"):
        phase = ("slow" if rs.consecutive_attempts
                 > inverter_watchdog.DEFAULT_MAX_ATTEMPTS else "fast")
        setter = getattr(state.client, "set_output", None)
        if action == "cycle":
            # Hardware trip: the port claims ON with collapsed output, so
            # a plain AC-on is a no-op — toggle off, pause, on. Runs as a
            # task so the 2s pause never stalls the poll loop; the 10s
            # retry pacing prevents overlapping cycles.
            log.warning(
                "inverter_watchdog: HARDWARE TRIP for %s — port claims ON "
                "but output collapsed; cycling AC off->on (%s attempt %d)",
                device_sn, phase, rs.consecutive_attempts,
            )
            if setter:
                async def _cycle(sn=device_sn, set_fn=setter):
                    try:
                        await set_fn("ac", False, device_sn=sn)
                        await asyncio.sleep(2.0)
                        await set_fn("ac", True, device_sn=sn)
                    except Exception as e:
                        log.warning("inverter_watchdog: AC cycle failed "
                                    "for %s: %s", sn, e)
                _task = asyncio.create_task(_cycle())
                _WATCHDOG_CYCLE_TASKS.add(_task)
                _task.add_done_callback(_WATCHDOG_CYCLE_TASKS.discard)
        else:
            log.warning(
                "inverter_watchdog: AC=OFF for %s — sending AC-on (%s attempt %d)",
                device_sn, phase, rs.consecutive_attempts,
            )
            if setter:
                try:
                    await setter("ac", True, device_sn=device_sn)
                except Exception as e:
                    log.warning("inverter_watchdog: AC-on MQTT command failed "
                                "for %s: %s", device_sn, e)
    elif action == "error" and not prior_error:
        log.error(
            "inverter_watchdog: %s exhausted %d fast retries; AC still OFF — "
            "continuing slow retries every %ds until it comes back",
            device_sn, inverter_watchdog.DEFAULT_MAX_ATTEMPTS,
            int(inverter_watchdog.DEFAULT_SLOW_RETRY_INTERVAL_S),
        )
    elif action == "idle" and (prior_attempts > 0 or prior_error):
        log.info("inverter_watchdog: %s recovered (AC back ON)", device_sn)


# ---------- Solar-charge (inverse controller: Jackery → car) ----------
_PLUG_POWER_FRESH_S = 90.0           # accept cached plug_power_w up to 90s old
# Pack-balance scheduler cache: {device_sn: (checked_at, last_full_ts)}.
# The DB lookup is bounded but there's no need to run it every 30s tick;
# refresh every 5 min, and stamp completion instantly when a live main
# reading hits the target so diversion resumes without waiting a tick.
_BALANCE_LAST_FULL: dict[str, tuple[float, int | None]] = {}
_BALANCE_CACHE_TTL_S = 300.0
# When each device's currently-open balance window first went due, and
# which devices we've already shouted about. Both cleared when the window
# closes. In-memory on purpose — see solar_charge.balance_window_status.
_BALANCE_WINDOW_OPEN: dict[str, float] = {}
_BALANCE_STALL_LOGGED: set[str] = set()


def _balance_window_closed(device_sn: str) -> None:
    _BALANCE_WINDOW_OPEN.pop(device_sn, None)
    _BALANCE_STALL_LOGGED.discard(device_sn)


def _balance_due_for(device_sn: str, cfg: dict, main_soc: float | None):
    """Returns (balance_due, days_since_full, pack_spread_pp, stalled_days)
    for the pack-balance gate.

    Two triggers open the window, each independently disabled with a 0:
    the calendar (`balance_every_days` since the main unit last reported
    full) and the live evidence (`balance_spread_trigger_pp` of max-min
    pack SOC). Whichever fires, the window closes the same way — the
    moment main reports the target again, which stamps completion and
    mutes the spread trigger for a day while the BMS settles.

    `stalled_days` is non-None only when the window overran
    `balance_max_window_days` without the rig ever getting there; the
    caller then gets balance_due=False (stop blocking the car) plus the
    age to report.
    """
    packs = state.battery_packs_by_sn.get(device_sn or "", [])
    spread_pp = solar_charge.pack_soc_spread_pp(packs)
    # Age-blind pre-check: only worth the last-full lookup below if some
    # trigger could still fire. The age-aware answer comes after it.
    spread_wide = solar_charge.spread_trigger_fired(cfg, spread_pp)
    bal_days = int(cfg.get("balance_every_days") or 0)
    if bal_days <= 0 and not spread_wide:
        _balance_window_closed(device_sn)
        return False, None, spread_pp, None
    target_pct = int(cfg.get("balance_target_main_pct") or 100)
    now = time.time()
    if main_soc is not None and float(main_soc) >= target_pct:
        # Live completion — the rig is full right now. Stamp and resume.
        _BALANCE_LAST_FULL[device_sn] = (now, int(now))
    cached = _BALANCE_LAST_FULL.get(device_sn)
    if cached is None or (now - cached[0]) > _BALANCE_CACHE_TTL_S:
        try:
            lf = state.energy.last_battery_full_ts(device_sn,
                                                   full_pct=target_pct)
        except Exception as e:
            log.debug("balance: last-full lookup failed for %s: %s",
                      device_sn, e)
            # Fail open on the CALENDAR trigger — it's the one that needs
            # the DB. A measured spread still deserves a window, so don't
            # bail out entirely; and don't poison the cache with a None,
            # which the next tick would read as "never been full" (i.e.
            # overdue) rather than "we couldn't look".
            if not spread_wide:
                _balance_window_closed(device_sn)
                return False, None, spread_pp, None
            cached = (now, None)
            bal_days = 0
        else:
            _BALANCE_LAST_FULL[device_sn] = (now, lf)
            cached = _BALANCE_LAST_FULL[device_sn]
    last_full = cached[1]
    days = None if last_full is None else (now - last_full) / 86400.0
    # No full charge in the lookback → overdue by definition (when the
    # calendar trigger is enabled at all).
    days_due = bal_days > 0 and (days is None or days >= bal_days)
    spread_due = solar_charge.spread_trigger_fired(cfg, spread_pp, days)
    if not (days_due or spread_due):
        _balance_window_closed(device_sn)
        return False, days, spread_pp, None

    opened, window_days, stalled = solar_charge.balance_window_status(
        config=cfg, opened_ts=_BALANCE_WINDOW_OPEN.get(device_sn), now_ts=now)
    _BALANCE_WINDOW_OPEN[device_sn] = opened
    if not stalled:
        _BALANCE_STALL_LOGGED.discard(device_sn)
        return True, days, spread_pp, None
    if device_sn not in _BALANCE_STALL_LOGGED:
        _BALANCE_STALL_LOGGED.add(device_sn)
        log.error(
            "balance: %s has held diversion OFF for %.1fd and the main unit "
            "still has not reported %d%% (pack spread %s, last full %s) — "
            "the rig may not be able to reach a full charge (dead/faulted "
            "pack, or not enough sun). Giving up on this attempt and "
            "resuming car diversion; will retry after %dd.",
            device_sn, window_days, target_pct,
            f"{spread_pp:.0f}pp" if spread_pp is not None else "unknown",
            f"{days:.1f}d ago" if days is not None else "never",
            int(cfg.get("balance_every_days") or 0),
        )
    return False, days, spread_pp, window_days
_PLUG_POWER_NOISE_FLOOR_W = 5.0      # below this, treat as "nothing plugged in"
_LEARNED_LOAD_PRESENT_RATIO = 0.5    # delta must stay ≥ half of learned to count


def _solar_charge_current_diverted_w(device_sn: str | None,
                                     current_output_w: float = 0.0) -> float:
    """Return the instantaneous solar-charge diversion rate (W) for this
    device.

    Three paths, in priority order:

    1. **Kasa emeter truth.** On plugs that support `current_consumption`
       (KP115/KP125M/EP25/HS110/HS300/KP405), `rs.plug_power_w` holds
       the live wattage cached by the 30s evaluate loop. Return it
       verbatim. Below a 5W noise floor → 0 (plug's own electronics).

    2. **Learned-load delta.** On plugs without emeter (EP10 / HS103
       / KP100), the no-load verifier captures the load that appeared
       at toggle-ON as `rs.learned_load_w` (= output_w − baseline at
       the moment verify passed). Per-tick we check whether the
       current delta is still at least half of that learned size:
         - delta ≥ learned/2 → car still drawing → return learned_load_w
           (constant during the session; we trust the size we measured
           at verification, not the noisy per-tick reading)
         - delta < learned/2 → car has disconnected; downstream draw
           collapsed back toward baseline → return 0

       This is the "calculate it when you turn the plug on, see the
       jump = plug load; if output goes back down → no car connected"
       algorithm.

    3. **Pre-verification / no-baseline.** When no measurement is
       available yet (verify hasn't completed, or `verify_pre_output_w`
       was never set), return 0. The previous behavior of falling
       back to `cfg.car_load_w` over-counted catastrophically when the
       per-bucket `min(div, out)` clamp dragged diverted_wh up to
       match output_wh — i.e. ALL Jackery output was logged as
       diverted, including idle inverter draw and ambient house loads.

    Returns 0 when the controller is off / not in active mode / plug
    off — those callers pass `solar_charge_diverted_w=0` to record().
    """
    if not device_sn:
        return 0.0
    try:
        cfg = solar_charge.get_config(device_sn)
        if cfg.get("mode") != "active":
            return 0.0
        rs = solar_charge.get_runtime(device_sn)
        if not rs.plug_is_on:
            return 0.0

        # Path 1 — Kasa emeter truth (when fresh).
        if rs.plug_power_w is not None and rs.plug_power_ts > 0:
            age = time.time() - rs.plug_power_ts
            if age <= _PLUG_POWER_FRESH_S:
                p = float(rs.plug_power_w)
                if p < _PLUG_POWER_NOISE_FLOOR_W:
                    return 0.0
                return p

        # Path 2 — learned-load delta tracker.
        if rs.learned_load_w is not None and rs.verify_pre_output_w is not None:
            learned = float(rs.learned_load_w)
            delta = float(current_output_w) - float(rs.verify_pre_output_w)
            if learned <= 0:
                return 0.0
            if delta >= learned * _LEARNED_LOAD_PRESENT_RATIO:
                # Car still drawing — report the learned load size,
                # NOT the noisy delta. Keeps house-load drift out.
                return learned
            # Delta has collapsed: car has disconnected (or never
            # really connected). Record zero diversion. The plug may
            # still be ON; the disconnect-detection feedback to the
            # controller (forcing OFF) is handled separately.
            return 0.0

        # Path 3 — no measurement available. Don't guess.
        return 0.0
    except Exception:
        return 0.0


def _solar_charge_target_sunrise_soc(device_sn: str | None) -> float:
    """Reuse smart_charge's target as the solar-charge floor (per the
    user's spec: 'use the same target the user already set'). Falls
    back to 40% if smart_charge has no config yet."""
    try:
        sc = smart_charge.get_config(device_sn) if device_sn else {}
        return float(sc.get("target_sunrise_soc_pct") or 40)
    except Exception:
        return 40.0


async def _solar_charge_evaluate(record: bool = True,
                                 device_sn: str | None = None):
    """Pull inputs the solar-charge controller needs, compute a Plan, and
    (in active mode) toggle the configured Kasa plug. Mirrors
    _smart_charge_evaluate but with inverted intent: divert surplus
    instead of import grid power."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return None
    cfg = solar_charge.get_config(device_sn)
    if cfg["mode"] == "off":
        return None

    # Pull current telemetry + forecast. Mirror the smart_charge path
    # closely so both controllers see the same view of reality.
    active_sn = state.device.device_sn if state.device else None
    if device_sn == active_sn:
        model_code = getattr(state.device, "model_code", None)
        status = state.last_status or {}
        main_soc = float(status.get("battery_percent") or 50)
        solar_w = float(status.get("solar_input_w") or 0)
        load_w = float(status.get("output_power_w") or 0)
        # ac_input_w (= the device's `acip` field) tells the controller
        # whether the Jackery is being grid-charged right now. If yes,
        # solar_charge must yield (see AC_INPUT_GRID_CHARGE_THRESHOLD_W
        # in solar_charge.py for the rationale).
        ac_input_w = float(status.get("ac_input_w") or 0)
        # last_update_ts is bumped on every successful poll; if we have
        # one, treat telemetry as fresh enough for the controller. The
        # actual cloud-stall timeout is enforced via last_update_ts
        # elsewhere (CLOUD_STALL_ALERT_S thresholding).
        telemetry_age_s = max(0.0,
                              time.time() - float(state.last_update_ts or time.time()))
    else:
        cloud = state.last_cloud_meta or {}
        devs_t = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
        entry = devs_t.get(device_sn) or {}
        t = entry.get("telemetry") or {}
        main_soc = float(t.get("battery_percent") or 50)
        solar_w = float(t.get("solar_input_w") or 0)
        load_w = float(t.get("output_power_w") or 0)
        ac_input_w = float(t.get("ac_input_w") or 0)
        # Per-device timestamps aren't tracked separately; use the
        # active-device last_update_ts as proxy.
        telemetry_age_s = max(0.0,
                              time.time() - float(state.last_update_ts or time.time()))
        devs = (cloud.get("devices") or []) if isinstance(cloud, dict) else []
        meta = next((d for d in devs if str(d.get("device_sn")) == device_sn), {})
        model_code = meta.get("model_code")

    # Forecast for the safety check. Reuse the same build_forecast call
    # path as smart_charge; the load profile is already cleaned of past
    # diversion via the fit_load_profile fix.
    # Target sunrise SOC (from smart_charge config — single source of
    # truth for both controllers). Read it up front because the
    # with-diversion forecast uses target+margin+hysteresis as the
    # simulator's "stop diverting" floor.
    target = _solar_charge_target_sunrise_soc(device_sn)
    # Inputs for the model-free overnight-reserve guard in compute_plan.
    # Computed unconditionally (the forecast try-block below may be
    # skipped on weather/location failure); sunrise_ts is filled in when
    # the forecast is available.
    sc_capacity = _total_capacity_wh(device_sn, model_code)
    sc_sunrise_ts = None

    loc = device_location.get() or {}
    predicted_sunrise_baseline = None
    predicted_sunrise_with_div = None
    predicted_min_baseline = None
    if loc.get("latitude"):
        try:
            weather = await weather_client.fetch_irradiance(
                loc["latitude"], loc["longitude"])
            if not weather.get("error"):
                starting_soc = _system_soc_pct(main_soc, device_sn, model_code)
                main_wh, pack_wh = _capacity_hints(device_sn)
                energy_hist = await asyncio.to_thread(
                    state.energy.history,
                    device_sn, hours=14 * 24, bucket_s=3600,
                    main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
                )
                capacity = _total_capacity_wh(device_sn, model_code)

                # Two forecasts: BASELINE (controller off, natural drain)
                # vs WITH-DIVERSION (controller keeps the car charging until
                # SOC would drop below comfort_low). The controller's gate
                # uses with-diversion — that's the projection that actually
                # tells us "if I keep running, will I make sunrise?" The
                # baseline stays for display/audit.
                sc_tz_off = int(weather.get("utc_offset_seconds")
                                or device_location.get_tz_offset() or 0)
                sc_car_load_w = float(cfg.get("car_load_w") or 1400)
                fcast_baseline = await asyncio.to_thread(
                    forecaster.build_forecast,
                    energy_history=energy_hist,
                    weather_hourly=weather["hourly"],
                    starting_soc_pct=starting_soc,
                    capacity_wh=capacity,
                    ac_charge_floor_pct=None,
                    car_load_w=sc_car_load_w,
                    pack_count=_pack_count_for(device_sn),
                    utc_offset_seconds=sc_tz_off,
                )
                # The simulator's floor for distributing extra_load_w is
                # the controller's ON threshold (target + margin +
                # hysteresis). That's the level the simulator's
                # optimal-distribution trough should land at — leaving
                # just enough headroom that the controller's gate sees
                # the prediction as still safe. Using comfort_low here
                # would let the sim drive the trough to the hard floor,
                # which is too aggressive and creates the "predict 14%
                # therefore stay OFF forever" trap.
                sim_floor = (
                    float(target)
                    + float(cfg.get("safety_margin_pp") or 5)
                    + float(cfg.get("on_hysteresis_pp") or 3)
                )
                fcast_with_div = await asyncio.to_thread(
                    forecaster.build_forecast,
                    energy_history=energy_hist,
                    weather_hourly=weather["hourly"],
                    starting_soc_pct=starting_soc,
                    capacity_wh=capacity,
                    ac_charge_floor_pct=None,
                    extra_load_w=sc_car_load_w,
                    extra_load_floor_pct=sim_floor,
                    car_load_w=sc_car_load_w,
                    pack_count=_pack_count_for(device_sn),
                    utc_offset_seconds=sc_tz_off,
                )

                def _sunrise_from(fcast):
                    if not fcast.get("ready"):
                        return None
                    fc_hours = fcast.get("forecast") or []
                    future = [h for h in fc_hours
                              if (h.get("ts") or 0) >= time.time()]
                    if not future:
                        return None
                    sunrise_ts = smart_charge._find_next_sunrise(future)
                    if not sunrise_ts:
                        return None
                    return smart_charge._predicted_sunrise_soc(future, sunrise_ts)

                predicted_sunrise_baseline = _sunrise_from(fcast_baseline)
                predicted_sunrise_with_div = _sunrise_from(fcast_with_div)
                # Sunrise timestamp for the overnight-reserve guard.
                _bl_future = [h for h in (fcast_baseline.get("forecast") or [])
                              if (h.get("ts") or 0) >= time.time()]
                sc_sunrise_ts = (smart_charge._find_next_sunrise(_bl_future)
                                 if _bl_future else None)
                # Cloudy-tomorrow guard input: the BASELINE forecast's
                # minimum predicted SOC through the NEXT day's recharge
                # (~36h), not just sunrise. A sunny-refill assumption
                # baked into the sunrise-only gate let the 07-12 evening
                # car charge proceed ahead of an overcast 07-13 that
                # drained the pack to 20% by midday.
                #
                # Deliberately the BASELINE (no-car) trajectory, NOT
                # fcast_with_div: the with-div simulator by design rides
                # its trough down to sim_floor (= target+margin+hyst,
                # 33% at default target 25), which sits at/below the
                # guard threshold — reading it would false-block sunny
                # days (permanent lockout when target+margin <
                # comfort_low). The natural household trajectory is the
                # honest "is a cloudy sag coming?" signal, independent
                # of the allocator's floor, and cannot be dragged down
                # by the injected car load itself (no circular
                # self-block).
                _now = time.time()
                _bl_window = [
                    h.get("predicted_soc")
                    for h in (fcast_baseline.get("forecast") or [])
                    if _now <= (h.get("ts") or 0) <= _now + SC_GUARD_HORIZON_S
                    and h.get("predicted_soc") is not None
                ]
                predicted_min_baseline = (min(_bl_window)
                                          if _bl_window else None)
        except Exception as e:
            log.debug("solar_charge forecast fetch failed: %s", e)

    rs = solar_charge.get_runtime(device_sn)
    now_ts = time.time()

    # --- Reconcile runtime with the bridge's inverter-protect trip ---
    # The bridge fires the Kasa plug OFF directly when output_power_w
    # crosses the threshold (sub-second from MQTT push). It does NOT
    # update solar_charge.RuntimeState — that's a separate process.
    # Without this reconcile, the controller would keep believing
    # plug_is_on=True for the rest of the cooldown window, logging
    # "already on; skip" decisions while the plug is actually OFF.
    #
    # Trust the overload timestamp: if it's newer than our last toggle,
    # the bridge took over more recently than we did. Treat as OFF.
    # Also clear verify_pre_output_w (no-load detection isn't valid for
    # an out-of-band OFF) and no_load_cooldown_until (the OFF wasn't a
    # no-load event).
    overload_state = solar_charge.read_overload_state()
    overload_entry = overload_state.get(device_sn, {})
    last_overload_ts = float(overload_entry.get("last_overload_ts") or 0)
    if last_overload_ts > rs.last_toggle_ts and rs.plug_is_on:
        log.info("solar_charge: reconciling runtime for %s — bridge fired "
                 "inverter-protect trip at ts=%.0f (load=%.0fW); marking "
                 "plug OFF in controller runtime",
                 device_sn, last_overload_ts,
                 float(overload_entry.get("load_w") or 0))
        solar_charge._update_runtime(
            device_sn,
            plug_is_on=False,
            last_toggle_ts=last_overload_ts,
            verify_pre_output_w=None,
            verify_deadline_ts=0.0,
            learned_load_w=None,
            no_load_cooldown_until=0.0,
        )
        rs = solar_charge.get_runtime(device_sn)  # re-read updated state
    plug_state_before = "on" if rs.plug_is_on else "off"

    # Refresh the cached plug power_w while the plug is ON, so the
    # 2-second telemetry write path can record the TRUE diverted_w
    # instead of guessing via output_w − baseline. Best-effort: Kasa
    # blips just leave the previous cache in place until the next tick.
    if rs.plug_is_on:
        host = cfg.get("kasa_device_host")
        if host:
            try:
                info = await kasa_client.status(host)
                pw = info.get("power_w")
                solar_charge._update_runtime(
                    device_sn,
                    plug_power_w=(float(pw) if pw is not None else None),
                    plug_power_ts=time.time(),
                )
            except Exception as e:
                log.debug("solar_charge: plug power refresh failed for %s: %s",
                          device_sn, e)

    # --- No-load detection ---
    # Two gates:
    #  (1) If we're in a no-load cooldown after a recent failed verify,
    #      short-circuit to a "skip" plan so the controller doesn't
    #      immediately retry. The cooldown is configurable and exists
    #      so we don't slam the plug ON every tick when nothing's
    #      plugged in.
    #  (2) If a verification window is open (plug toggled ON recently
    #      and the deadline has passed), check whether output_w actually
    #      jumped enough to indicate a real load. If not, force OFF +
    #      set cooldown. Verification is bypassed when the controller
    #      already wants OFF for other reasons (no point checking load
    #      if we're stopping anyway).
    no_load_override_plan = None
    if rs.no_load_cooldown_until and rs.no_load_cooldown_until > now_ts:
        remaining = rs.no_load_cooldown_until - now_ts
        no_load_override_plan = solar_charge.Plan(
            action="skip", reason=(
                f"no-load cooldown active ({remaining:.0f}s remaining); "
                "nothing was drawing when the plug was last on — will retry"
            ),
            mode=cfg["mode"], decided_at=int(now_ts),
            current_soc_pct=_system_soc_pct(main_soc, device_sn, model_code),
            target_sunrise_soc_pct=target, solar_w=solar_w, load_w=load_w,
            car_load_w=cfg.get("car_load_w"),
            plug_state_before=plug_state_before,
        )

    if no_load_override_plan is None:
        # Household load = live output minus the EV charger when the plug
        # is ON (the controller knows it's pulling ~car_load_w). This is
        # what the battery would drain at if we stopped diverting now —
        # the input the overnight-reserve guard projects to sunrise.
        sc_car_w = float(cfg.get("car_load_w") or 0)
        household_load_w = max(0.0, load_w - (sc_car_w if rs.plug_is_on else 0.0))
        (balance_due, days_since_full, pack_spread_pp,
         balance_stalled_days) = _balance_due_for(device_sn, cfg, main_soc)
        plan = solar_charge.compute_plan(
            config=cfg,
            current_soc_pct=_system_soc_pct(main_soc, device_sn, model_code),
            solar_w=solar_w, load_w=load_w,
            ac_input_w=ac_input_w,
            telemetry_age_s=telemetry_age_s,
            target_sunrise_soc_pct=target,
            predicted_sunrise_soc_with_diversion=predicted_sunrise_with_div,
            predicted_sunrise_soc_baseline=predicted_sunrise_baseline,
            capacity_wh=sc_capacity,
            hours_to_sunrise=(max(0.0, (sc_sunrise_ts - now_ts) / 3600.0)
                              if sc_sunrise_ts else None),
            household_load_w=household_load_w,
            predicted_min_soc_pct=predicted_min_baseline,
            guard_horizon_h=SC_GUARD_HORIZON_S / 3600.0,
            balance_due=balance_due,
            days_since_full=days_since_full,
            pack_spread_pp=pack_spread_pp,
            balance_stalled_days=balance_stalled_days,
        )
        plan = solar_charge.gate_min_hold(
            plan,
            last_toggle_ts=rs.last_toggle_ts,
            min_hold_s=cfg.get("min_hold_s") or 30,
            plug_state_before=plug_state_before,
        )
        # Pre-engage load ceiling. Refuse OFF→ON flips when current
        # system load is already at/above the configured ceiling.
        # Prevents engaging right as a heavy appliance fires.
        plan = solar_charge.gate_load_ceiling(
            plan,
            load_w=load_w,
            plug_state_before=plug_state_before,
            max_system_load_w=float(cfg.get("max_system_load_w") or 800),
        )
        # Inverter overload cooldown gate. The bridge fired the plug
        # OFF on the MQTT push the moment output_power_w exceeded the
        # per-device threshold (sub-second). This gate prevents the
        # eval loop from turning it back on until cooldown elapses
        # since the LAST high-load sample. `last_overload_ts` was read
        # at the top of this function (used to reconcile runtime first).
        plan = solar_charge.gate_inverter_protect(
            plan,
            last_overload_ts=last_overload_ts,
            cooldown_s=float(cfg.get("inverter_protect_cooldown_s") or 1800),
        )
    else:
        plan = no_load_override_plan

    # Verification check: if we recently toggled ON and the verify
    # deadline has passed, look at output_w now vs pre-toggle. If the
    # load didn't show up, force OFF + cooldown. This wins over the
    # plan we just computed.
    no_load_off_fired = False  # set when the OFF is due to no-load; the
                                # toggle path below uses this to KEEP the
                                # cooldown that was just set (the generic
                                # voluntary-OFF branch clears it).
    if (rs.plug_is_on
            and rs.verify_pre_output_w is not None
            and rs.verify_deadline_ts
            and now_ts >= rs.verify_deadline_ts):
        threshold = float(cfg.get("no_load_threshold_w") or 500)
        delta = load_w - rs.verify_pre_output_w
        if delta < threshold:
            cooldown_s = float(cfg.get("no_load_cooldown_s") or 900)
            log.info("solar_charge: no-load detected for %s (delta %.0fW < "
                     "%.0fW threshold) — forcing OFF, cooldown %.0fs",
                     device_sn, delta, threshold, cooldown_s)
            plan = solar_charge.Plan(
                action="off", reason=(
                    f"no-load detected: output_w jumped only {delta:.0f}W "
                    f"after plug ON (threshold {threshold:.0f}W); "
                    f"cooling down {cooldown_s:.0f}s before retry"
                ),
                mode=cfg["mode"], decided_at=int(now_ts),
                current_soc_pct=_system_soc_pct(main_soc, device_sn, model_code),
                target_sunrise_soc_pct=target, solar_w=solar_w, load_w=load_w,
                car_load_w=cfg.get("car_load_w"),
                plug_state_before=plug_state_before,
            )
            solar_charge._update_runtime(
                device_sn,
                verify_pre_output_w=None,
                verify_deadline_ts=0.0,
                learned_load_w=None,
                no_load_cooldown_until=now_ts + cooldown_s,
            )
            no_load_off_fired = True
        else:
            # Verification passed — clear the deadline flag (we've
            # confirmed the load showed up). KEEP verify_pre_output_w
            # as the running house-load baseline. ALSO record the
            # delta as `learned_load_w`: this is the size of the
            # load that just appeared, i.e. what the downstream plug
            # actually draws on THIS hardware. For non-emeter plugs
            # (EP10 etc) this learned value replaces the configured
            # car_load_w guess as the per-tick diverted_w and lets
            # `_solar_charge_current_diverted_w` detect disconnects
            # (delta collapsing back toward zero).
            solar_charge._update_runtime(
                device_sn,
                verify_deadline_ts=0.0,
                learned_load_w=max(0.0, delta),
            )

    executed = False
    if record and cfg["mode"] == "active" and plan.action in ("on", "off"):
        host = cfg.get("kasa_device_host")
        if host:
            try:
                await kasa_client.set_state(host, plan.action == "on")
                executed = True
                # If we just turned ON, schedule a no-load verification
                # check. Snapshot the CURRENT load_w as the pre-toggle
                # baseline; one cloud-poll cycle later, the next tick
                # will compare and detect a missing car.
                if plan.action == "on":
                    verify_delay = float(cfg.get("no_load_verify_delay_s") or 90)
                    solar_charge._update_runtime(
                        device_sn,
                        plug_is_on=True,
                        last_toggle_ts=now_ts,
                        verify_pre_output_w=load_w,
                        verify_deadline_ts=now_ts + verify_delay,
                    )
                else:
                    # Plug went OFF. Two flavors:
                    #  (a) no-load detector forced it (no_load_off_fired)
                    #      → KEEP the cooldown that was just set above
                    #  (b) any other reason (forecast undershoot, SOC
                    #      hit comfort_low, grid charging, etc.)
                    #      → clear cooldown so the next valid ON gate
                    #        isn't blocked
                    if no_load_off_fired:
                        # Keep no_load_cooldown_until untouched; just
                        # update the plug state + last_toggle_ts +
                        # clear the live-power cache (plug is OFF, no
                        # longer authoritative).
                        solar_charge._update_runtime(
                            device_sn,
                            plug_is_on=False,
                            last_toggle_ts=now_ts,
                            plug_power_w=None,
                            plug_power_ts=0.0,
                            learned_load_w=None,
                        )
                    else:
                        solar_charge._update_runtime(
                            device_sn,
                            plug_is_on=False,
                            last_toggle_ts=now_ts,
                            verify_pre_output_w=None,
                            verify_deadline_ts=0.0,
                            plug_power_w=None,
                            plug_power_ts=0.0,
                            learned_load_w=None,
                            no_load_cooldown_until=0.0,
                        )
            except Exception as e:
                log.warning("solar_charge Kasa toggle failed: %s", e)

    if record:
        try:
            state.energy.record_solar_charge_decision(
                device_sn=device_sn,
                plan=plan.to_dict(),
                executed=executed,
            )
        except Exception as e:
            log.warning("solar_charge: failed to record decision: %s", e)
    return plan


async def _solar_charge_hydrate_runtime():
    """On startup, force every configured solar_charge plug OFF.

    A container restart wipes the controller's in-memory plug_is_on
    cache. Two failure modes if we don't reset:
      1. Just hydrating from Kasa (plug_is_on = current Kasa state)
         doesn't help — the asymmetric SOC logic says "in the recovery
         band, hold current state," so a plug that's physically ON at
         restart-time keeps draining the battery even though the
         controller would never have started it at the current SOC.
      2. Defaulting to plug_is_on=False (the prior bug) means the
         controller thinks it's done when the plug is actually ON, so
         it never turns it off.

    The clean answer: treat every restart as "no session in progress."
    Force the Kasa plug OFF, set runtime to match, and let the next
    eval decide from scratch. If the controller really wants to be ON
    (SOC >= comfort_high, forecast OK), it'll re-engage within one
    30s tick. The brief gap is the cost of a clean state-reset and
    is acceptable.

    Best-effort: any failures (Kasa unreachable, no host configured)
    log a warning and leave runtime at its safe default (False)."""
    try:
        configs = solar_charge.get_all_configs()
    except Exception as e:
        log.debug("solar_charge hydrate: get_all_configs failed: %s", e)
        return
    # Restart resets the inverter-protect cooldown (user picked "no
    # persistence" — matches the rest of the runtime-reset semantics).
    # The forced-OFF below means even if a cooldown was active before
    # restart, we re-engage cleanly from the next eval tick.
    try:
        solar_charge.clear_overload_state()
    except Exception as e:
        log.debug("solar_charge hydrate: clear_overload_state failed: %s", e)
    for sn, cfg in configs.items():
        host = cfg.get("kasa_device_host")
        if not host or cfg.get("mode") == "off":
            continue
        try:
            # Force OFF — don't trust prior session state across restart.
            await kasa_client.set_state(host, False)
            solar_charge._update_runtime(
                sn, plug_is_on=False, last_toggle_ts=time.time(),
                plug_power_w=None, plug_power_ts=0.0,
                learned_load_w=None)
            log.info(
                "solar_charge hydrate: %s plug forced OFF on startup "
                "(Kasa %s); next eval will decide whether to re-engage",
                sn, host,
            )
        except Exception as e:
            log.warning(
                "solar_charge hydrate: %s Kasa force-off failed (%s); "
                "runtime defaults to plug_is_on=False. If the plug is "
                "physically ON, the next eval may not toggle it off.",
                sn, e,
            )


async def solar_charge_loop():
    """Periodic tick — every 30 seconds, evaluate solar-charge for every
    device with a per-device config saved (mode != off). Tighter than
    smart_charge's 5-minute cadence because solar conditions change fast
    (cloud cover) and the controller needs to react before draining the
    battery."""
    # Sync our runtime cache to the actual Kasa state before the first
    # eval. See _solar_charge_hydrate_runtime for why.
    await _solar_charge_hydrate_runtime()
    bo = _backoff.LoopBackoff(max_s=10 * 60)
    while True:
        try:
            configs = solar_charge.get_all_configs()
            for sn, cfg in configs.items():
                if cfg.get("mode") == "off":
                    continue
                try:
                    await _solar_charge_evaluate(record=True, device_sn=sn)
                except Exception as e:
                    log.warning("solar_charge tick failed for %s: %s", sn, e)
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.warning("solar_charge loop iteration failed: %s", e)
        # 30s base cadence; bo backs off only on hard failures.
        await asyncio.sleep(bo.next_sleep(30))


# Per-device probe cadence after a failure: 5 min, 10, 20, 30, 30, ...
# Capped so we don't drift to every-few-hours and miss a recovery for
# an hour after the plug comes back. After a success, resets to 5 min.
KASA_POLLER_INTERVAL_S = 60
KASA_DISCOVER_EVERY_N = 5  # Every 5 minutes (5 * 60s)
KASA_RECONCILER_BASE_S = 60
KASA_RECONCILER_MAX_BACKOFF_S = 10 * 60


def _kasa_device_sn(d: dict | str) -> str:
    kasa_reg = getattr(state, "kasa", None)
    if kasa_reg and hasattr(kasa_reg, "get_device_sn"):
        return kasa_reg.get_device_sn(d)
    if isinstance(d, dict):
        mac = d.get("mac")
        if mac:
            return f"kasa_{mac.lower().replace(':', '')}"
        host = d.get("host") or "unknown"
        return f"kasa_{host.replace('.', '_')}"
    return f"kasa_{str(d).replace('.', '_')}"


def _record_kasa_energy(dev_or_dict: dict, info: dict) -> None:
    """Record load sample and upsert device metadata in SQLite for NILM and telemetry."""
    if not getattr(state, "energy", None):
        return
    host = dev_or_dict.get("host") or info.get("host")
    if not host:
        return
    mac = dev_or_dict.get("mac") or info.get("mac")
    sn = _kasa_device_sn(dev_or_dict)

    t_str = str(info.get("type") or dev_or_dict.get("type") or "").lower()
    m_str = str(info.get("model") or dev_or_dict.get("model") or "").upper()
    is_switch = "switch" in t_str or m_str.startswith("HS2") or "wall" in t_str
    dev_type = "smart_switch" if is_switch else "smart_plug"

    now = time.time()
    alias = info.get("alias") or dev_or_dict.get("alias") or host
    model = info.get("model") or dev_or_dict.get("model")
    is_on = bool(info.get("is_on") if info.get("is_on") is not None else dev_or_dict.get("last_known_is_on"))
    pwr = float(info.get("power_w") if info.get("power_w") is not None else (dev_or_dict.get("power_w") or 0.0))
    loc_id = dev_or_dict.get("location_id") or "maison"

    try:
        state.energy.upsert_device(
            device_sn=sn,
            name=alias,
            model_name=model,
            brand="kasa",
            device_type=dev_type,
            location_id=loc_id,
            metadata_json=json.dumps({
                "host": host,
                "mac": mac,
                "model": model,
                "type": info.get("type") or dev_or_dict.get("type"),
            }),
        )
        state.energy.record_load(
            device_sn=sn,
            ts=now,
            power_w=pwr,
            equipment_status=1 if is_on else 0,
            state_json=json.dumps({
                "host": host,
                "mac": mac,
                "alias": alias,
                "model": model,
                "type": info.get("type") or dev_or_dict.get("type"),
                "is_on": is_on,
                "power_w": pwr,
            }),
        )
    except Exception as e:
        log.warning("failed to record kasa energy sample for %s: %s", sn, e)


def _kasa_ui_signature(d: dict | None) -> tuple | None:
    """The user-visible bits of a Kasa device record. Used to decide
    whether a probe outcome warrants a WS broadcast — routine reconciler
    polls that don't change online/is_on/error don't need to wake every
    connected browser."""
    if not d:
        return None
    return (
        state.kasa.is_online(d),
        d.get("last_known_is_on"),
        d.get("power_w"),
        d.get("last_error"),
    )


async def _kasa_update_probe_and_notify(host: str, **kwargs) -> None:
    """Wraps state.kasa.update_probe with a WS broadcast on user-visible
    state change. Cheap no-op when nothing changed (the common case
    during steady-state reconciler polls)."""
    before = _kasa_ui_signature(state.kasa.get(host))
    state.kasa.update_probe(host, **kwargs)
    after = _kasa_ui_signature(state.kasa.get(host))
    if before != after:
        await broadcast({
            "type": "kasa_updated",
            "data": {"host": host},
        })


async def kasa_reconciler_loop():
    """Periodically probe every saved Kasa device (every 60s) and record
    continuous 1-minute load samples into SQLite. Periodically run LAN discovery
    (every 5 min and on startup) to auto-enroll newly connected plugs and switches."""
    await asyncio.sleep(3)

    # Startup discovery to enroll all devices immediately on boot
    try:
        log.info("kasa poller: running initial LAN discovery...")
        await api_kasa_poll()
    except Exception as e:
        log.warning("kasa startup discovery failed: %s", e)

    tick = 0
    while True:
        try:
            await asyncio.sleep(KASA_POLLER_INTERVAL_S)
            tick += 1

            # Periodically run discovery to pick up newly added devices
            if tick >= KASA_DISCOVER_EVERY_N:
                tick = 0
                try:
                    await api_kasa_poll()
                    continue
                except Exception as e:
                    log.warning("kasa periodic discovery failed: %s", e)

            now = time.time()
            for d in state.kasa.list_devices():
                fails = d.get("consecutive_failures") or 0
                last_failed = d.get("last_failed_ts") or 0
                wait_s = min(
                    KASA_POLLER_INTERVAL_S * (2 ** min(fails, 5)),
                    KASA_RECONCILER_MAX_BACKOFF_S,
                )
                if fails > 0 and (now - last_failed) < wait_s:
                    continue
                host = d.get("host")
                if not host:
                    continue
                try:
                    info = await kasa_client.status(host)
                    await _kasa_update_probe_and_notify(
                        host, success=True,
                        is_on=info.get("is_on"),
                        model=info.get("model"),
                        alias=info.get("alias"),
                        power_w=info.get("power_w"),
                        type_=info.get("type"),
                        mac=info.get("mac"),
                    )
                    saved_d = state.kasa.get(host) or d
                    _record_kasa_energy(saved_d, info)
                except kasa_client.KasaConfigError as e:
                    await _kasa_update_probe_and_notify(
                        host, success=False, error=str(e),
                    )
                    log.warning("Kasa poller: %s misconfigured (%s)", host, e)
                except Exception as e:
                    await _kasa_update_probe_and_notify(
                        host, success=False, error=str(e),
                    )
                    log.info("Kasa poller: %s offline (%s)", host, e)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("kasa poller loop iteration failed: %s", e)


# ---------- WeMo smart plug reconciler + energy telemetry ----------
WEMO_POLLER_INTERVAL_S = 60
WEMO_DISCOVER_EVERY_N = 5
WEMO_RECONCILER_MAX_BACKOFF_S = 10 * 60


def _wemo_device_sn(d: dict | str) -> str:
    wemo_reg = getattr(state, "wemo", None)
    if wemo_reg and hasattr(wemo_reg, "get_device_sn"):
        return wemo_reg.get_device_sn(d)
    if isinstance(d, dict):
        mac = d.get("mac")
        if mac:
            return f"wemo_{mac.lower().replace(':', '')}"
        host = d.get("host") or "unknown"
        return f"wemo_{host.replace('.', '_')}"
    return f"wemo_{str(d).replace('.', '_')}"


def _record_wemo_energy(dev_or_dict: dict, info: dict) -> None:
    """Record WeMo plug state and power sample in SQLite for NILM and history."""
    if not getattr(state, "energy", None):
        return
    host = dev_or_dict.get("host") or info.get("host")
    if not host:
        return
    mac = dev_or_dict.get("mac") or info.get("mac")
    sn = _wemo_device_sn(dev_or_dict)
    t_str = str(info.get("type") or dev_or_dict.get("type") or "").lower()
    dev_type = "smart_switch" if "switch" in t_str else "smart_plug"
    now = time.time()
    alias = dev_or_dict.get("alias") or info.get("alias") or host
    model = info.get("model") or dev_or_dict.get("model")
    is_on = bool(
        info.get("is_on")
        if info.get("is_on") is not None
        else dev_or_dict.get("last_known_is_on")
    )
    raw_pwr = info.get("power_w")
    if raw_pwr is None:
        est = dev_or_dict.get("estimated_watts")
        if est is not None and float(est) > 0:
            pwr = float(est) if is_on else 0.0
        else:
            pwr = 0.0
    else:
        pwr = float(raw_pwr)
    loc_id = dev_or_dict.get("location_id") or "maison"

    try:
        state.energy.upsert_device(
            device_sn=sn,
            name=alias,
            model_name=model,
            brand="wemo",
            device_type=dev_type,
            location_id=loc_id,
            metadata_json=json.dumps({
                "host": host,
                "port": info.get("port") or dev_or_dict.get("port"),
                "mac": mac,
                "serial": info.get("serial") or dev_or_dict.get("serial"),
                "firmware": info.get("firmware") or dev_or_dict.get("firmware"),
                "model": model,
                "type": info.get("type") or dev_or_dict.get("type"),
                "estimated_watts": dev_or_dict.get("estimated_watts"),
            }),
        )
        state.energy.record_load(
            device_sn=sn,
            ts=now,
            power_w=pwr,
            equipment_status=1 if is_on else 0,
            state_json=json.dumps({
                "host": host,
                "port": info.get("port") or dev_or_dict.get("port"),
                "mac": mac,
                "alias": alias,
                "model": model,
                "type": info.get("type") or dev_or_dict.get("type"),
                "is_on": is_on,
                "power_w": pwr,
                "estimated_watts": dev_or_dict.get("estimated_watts"),
            }),
        )
    except Exception as e:
        log.warning("failed to record wemo energy sample for %s: %s", sn, e)


def _sync_wemo_alias_references(saved: dict, alias: str) -> None:
    """Keep SQLite device metadata and automation rule labels in sync on rename."""
    host = saved.get("host")
    if not host or not alias:
        return
    if getattr(state, "energy", None):
        sn = _wemo_device_sn(saved)
        t_str = str(saved.get("type") or "").lower()
        dev_type = "smart_switch" if "switch" in t_str else "smart_plug"
        try:
            state.energy.upsert_device(
                device_sn=sn,
                name=alias,
                model_name=saved.get("model"),
                brand="wemo",
                device_type=dev_type,
                location_id=saved.get("location_id") or "maison",
                metadata_json=json.dumps({
                    "host": host,
                    "port": saved.get("port"),
                    "mac": saved.get("mac"),
                    "serial": saved.get("serial"),
                    "firmware": saved.get("firmware"),
                    "model": saved.get("model"),
                    "type": saved.get("type"),
                    "estimated_watts": saved.get("estimated_watts"),
                }),
            )
        except Exception as e:
            log.warning("failed to sync wemo SQLite alias for %s: %s", sn, e)
    if getattr(state, "automation", None) and hasattr(state.automation, "update_wemo_alias"):
        try:
            state.automation.update_wemo_alias(host, alias)
        except Exception as e:
            log.warning("failed to sync wemo automation alias for %s: %s", host, e)


def _wemo_ui_signature(d: dict | None) -> tuple | None:
    if not d:
        return None
    return (
        state.wemo.is_online(d),
        d.get("last_known_is_on"),
        d.get("power_w"),
        d.get("estimated_watts"),
        d.get("last_error"),
        d.get("host"),
        d.get("alias"),
    )


async def _wemo_update_probe_and_notify(host: str, **kwargs) -> None:
    before = _wemo_ui_signature(state.wemo.get(host) or state.wemo.get_by_identity(mac=kwargs.get("mac"), serial=kwargs.get("serial")))
    state.wemo.update_probe(host, **kwargs)
    after = _wemo_ui_signature(state.wemo.get(host))
    if before != after:
        await broadcast({
            "type": "wemo_updated",
            "data": {"host": host},
        })


async def wemo_reconciler_loop():
    """Periodically probe saved WeMo plugs (every 60s) and re-run SSDP
    discovery (startup + every 5 min) so newly plugged-in F7C063 units
    auto-enroll and DHCP IP shifts reconcile transparently."""
    await asyncio.sleep(4)
    try:
        log.info("wemo poller: running initial SSDP LAN discovery...")
        await api_wemo_poll()
    except Exception as e:
        log.warning("wemo startup discovery failed: %s", e)

    tick = 0
    while True:
        try:
            await asyncio.sleep(WEMO_POLLER_INTERVAL_S)
            tick += 1
            if tick >= WEMO_DISCOVER_EVERY_N:
                tick = 0
                try:
                    await api_wemo_poll()
                    continue
                except Exception as e:
                    log.warning("wemo periodic discovery failed: %s", e)

            now = time.time()
            for d in state.wemo.list_devices():
                fails = d.get("consecutive_failures") or 0
                last_failed = d.get("last_failed_ts") or 0
                wait_s = min(
                    WEMO_POLLER_INTERVAL_S * (2 ** min(fails, 5)),
                    WEMO_RECONCILER_MAX_BACKOFF_S,
                )
                if fails > 0 and (now - last_failed) < wait_s:
                    continue
                host = d.get("host")
                if not host:
                    continue
                try:
                    info = await wemo_client.status(host, port=d.get("port"))
                    await _wemo_update_probe_and_notify(
                        host,
                        success=True,
                        is_on=info.get("is_on"),
                        model=info.get("model"),
                        alias=info.get("alias"),
                        power_w=info.get("power_w"),
                        type_=info.get("type"),
                        mac=info.get("mac"),
                        port=info.get("port"),
                        serial=info.get("serial"),
                        firmware=info.get("firmware"),
                    )
                    saved_d = state.wemo.get(host) or d
                    _record_wemo_energy(saved_d, info)
                except Exception as e:
                    await _wemo_update_probe_and_notify(
                        host, success=False, error=str(e),
                    )
                    log.info("WeMo poller: %s offline (%s)", host, e)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("wemo poller loop iteration failed: %s", e)


def _myq_equipment_status(door_state: str | None) -> int:
    s = (door_state or "unknown").lower()
    if s == "open":
        return 1
    if s in ("closing", "opening"):
        return 2
    if s == "stopped":
        return 3
    return 0


def _record_myq_energy(d: dict) -> None:
    """Record 1-minute garage door state & motor pulse sample in SQLite."""
    if not getattr(state, "energy", None) or not d:
        return
    myq_reg = getattr(state, "myq", None)
    sn = myq_reg.get_device_sn(d) if myq_reg else f"myq_{d.get('id', 'garage')}"
    now = time.time()
    alias = d.get("alias") or d.get("id") or "Porte de garage"
    door_state = d.get("door_state") or "unknown"
    eq_status = _myq_equipment_status(door_state)
    pwr = myq_reg.active_power_w(d, now=now) if myq_reg else 0.0
    loc_id = d.get("location_id") or "maison"

    try:
        state.energy.upsert_device(
            device_sn=sn,
            name=alias,
            model_name=d.get("model") or "Chamberlain / LiftMaster myQ",
            brand="myq",
            device_type="garage_door",
            location_id=loc_id,
            metadata_json=json.dumps({
                "id": d.get("id"),
                "myq_name": d.get("myq_name"),
                "ifttt_close_event": d.get("ifttt_close_event"),
                "motor_watts": d.get("motor_watts"),
            }),
        )
        state.energy.record_load(
            device_sn=sn,
            ts=now,
            power_w=pwr,
            equipment_status=eq_status,
            state_json=json.dumps({
                "id": d.get("id"),
                "alias": alias,
                "door_state": door_state,
                "last_changed_ts": d.get("last_changed_ts"),
                "last_event_source": d.get("last_event_source"),
                "power_w": pwr,
            }),
        )
    except Exception as e:
        log.warning("failed to record myQ sample for %s: %s", sn, e)


async def myq_poller_loop():
    """Background poller for myQ garage doors:
    - Polls read-only IMAP for myQ open/close alert emails (accelerated to 15s
      right after a Close command so physical closure confirms rapidly).
    - Records continuous 1-minute SQLite samples for every saved garage door.
    """
    await asyncio.sleep(6)
    last_sample_bucket = 0
    last_imap_poll_ts = 0.0

    while True:
        try:
            now = time.time()
            cfg = myq_creds.load_config()
            base_interval = max(15, min(300, int(cfg.get("poll_interval_s") or 45)))
            any_closing = any(
                d.get("door_state") == "closing" for d in state.myq.list_devices()
            )
            fast_mode = any_closing or (now < getattr(state, "myq_fast_poll_until", 0.0))
            eff_interval = 15 if fast_mode else base_interval

            changed = False
            imap_info = myq_creds.resolve_imap_credentials(cfg)
            has_doors_or_auto = bool(state.myq.list_devices()) or bool(cfg.get("auto_discover_doors", True))

            if imap_info.get("ready") and has_doors_or_auto and (now - last_imap_poll_ts) >= eff_interval:
                last_imap_poll_ts = now
                try:
                    res = await myq_client.poll_imap_events(state.myq, cfg)
                    if res.get("changed_ids"):
                        changed = True
                except Exception as e:
                    log.info("myQ IMAP poll warning: %s", e)

            # Settle optimistic "closing" state if IFTTT was fired and either
            # IMAP is disabled (settle after 35s) or no Closed email arrived within 95s.
            now = time.time()
            settle_after = 95.0 if imap_info.get("ready") else 35.0
            for d in state.myq.list_devices():
                if d.get("door_state") == "closing":
                    started = float(d.get("closing_started_ts") or d.get("last_changed_ts") or now)
                    if (now - started) >= settle_after:
                        state.myq.record_state_event(
                            d["id"],
                            "closed",
                            event_ts=now,
                            source="ifttt",
                            summary="Fermeture via IFTTT (délai écoulé)",
                        )
                        changed = True

            # Continuous 1-minute SQLite sample recording
            cur_bucket = int(now // 60)
            if cur_bucket != last_sample_bucket:
                last_sample_bucket = cur_bucket
                for d in state.myq.list_devices():
                    _record_myq_energy(d)

            if changed:
                await broadcast({
                    "type": "myq_updated",
                    "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
                })

            await asyncio.sleep(5)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("myQ poller loop iteration failed: %s", e)
            await asyncio.sleep(15)


def _db_pack_to_cloud_shape(row: dict) -> dict:
    """energy_db's per-row shape uses internal names; the UI + smart-charge
    expect the cloud's raw field names. Convert at the boundary so neither
    side has to know about the other.

    `it` (per-pack temp) is now carried through from the stored
    `internal_temp_c` so a restart-hydrated pack card shows the last
    known temp instead of a blank until the next live refresh. It's
    persisted for future algorithm use; the UI flags out-of-band values
    as untrusted and no logic consumes it yet."""
    return {
        "deviceSn": row.get("pack_sn"),
        "deviceOrder": row.get("device_order") or 0,
        "rb": row.get("soc_pct"),
        "ip": row.get("input_w"),
        "op": row.get("output_w"),
        "it": row.get("internal_temp_c"),
        "ec": row.get("error_code") or 0,
    }


def _hydrate_battery_packs_from_db() -> None:
    """Seed state.battery_packs_by_sn from the latest energy_db snapshot
    for every device so fresh boots paint the packs card immediately on
    device switch, not just for the device that was active at startup.
    Leaves last_packs_ts_by_sn at 0 so the poll loop refreshes on its
    first iteration."""
    try:
        for d in state.energy.list_devices():
            sn = d.get("device_sn")
            if not sn:
                continue
            rows = state.energy.latest_battery_packs(sn)
            if rows:
                state.battery_packs_by_sn[sn] = [
                    _db_pack_to_cloud_shape(r) for r in rows
                ]
                log.info("Hydrated %d battery packs for %s from DB",
                         len(rows), sn)
    except Exception as e:
        log.debug("battery pack hydration skipped: %s", e)


_last_sinope_wh_sync: dict[str, float] = {}
_water_heaters_initialized: set[str] = set()


async def sync_water_heater_consumption(device: dict[str, Any], initial: bool = False) -> None:
    """Synchronize metered hourly (and optionally daily) consumption from Neviweb for a water heater."""
    did = device.get("id")
    sn = device.get("device_sn")
    if not did or not sn:
        return
    try:
        if initial:
            # Backfill past 30 days of daily consumption to establish baseline history
            daily_hist = await state.sinope.fetch_device_consumption(did, period="daily")

            def _write_daily() -> None:
                for row in daily_hist:
                    dt_str = row.get("date")
                    wh = float(row.get("period") or 0.0)
                    if dt_str and wh >= 0:
                        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
                        state.energy.record_metered_daily_consumption(
                            device_sn=sn,
                            day_start_ts=int(dt.timestamp()),
                            wh=wh,
                        )

            if daily_hist:
                await asyncio.to_thread(_write_daily)
            log.info("Backfilled %d daily consumption records for %s", len(daily_hist), sn)

        # Sync recent hourly consumption (typically last ~44-48 hours)
        hourly_hist = await state.sinope.fetch_device_consumption(did, period="hourly")

        def _write_hourly() -> None:
            for row in hourly_hist:
                dt_str = row.get("date")
                wh = float(row.get("period") or 0.0)
                if dt_str and wh >= 0:
                    dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
                    state.energy.record_metered_hourly_consumption(
                        device_sn=sn,
                        period_start_ts=int(dt.timestamp()),
                        wh=wh,
                        water_temp_c=None,
                    )

        if hourly_hist:
            await asyncio.to_thread(_write_hourly)
        log.info("Synchronized %d metered hourly intervals for %s", len(hourly_hist), sn)
    except Exception as e:
        log.warning("Failed to sync water heater consumption for %s: %s", sn, e)


async def sinope_poller_loop():
    """Periodically poll Sinopé Wi-Fi devices via Neviweb (every 180s) and record samples."""
    await asyncio.sleep(5)
    while True:
        try:
            if sinope_creds.has_credentials():
                devs = await state.sinope.poll_all_devices()
                if devs:
                    now = time.time()
                    for d in devs:
                        temp_c = None
                        state.energy.upsert_device(
                            device_sn=d["device_sn"],
                            name=d["name"],
                            model_name=d.get("model"),
                            brand="sinope",
                            device_type=d.get("device_type", "load"),
                            location_id=d.get("location_id"),
                        )
                        if d.get("is_water_heater") or d.get("device_type") == "controller":
                            water_t = d.get("water_temperature_c")
                            pwr_w = d.get("power_w") or 0.0
                            state.energy.record_load(
                                device_sn=d["device_sn"],
                                ts=now,
                                power_w=pwr_w,
                                temp_c=water_t,
                            )
                            is_init = d["id"] not in _water_heaters_initialized
                            last_sync = _last_sinope_wh_sync.get(d["id"], 0)
                            if is_init or (now - last_sync >= 900):
                                _water_heaters_initialized.add(d["id"])
                                _last_sinope_wh_sync[d["id"]] = now
                                asyncio.create_task(sync_water_heater_consumption(d, initial=is_init))
                        elif d.get("device_type") == "thermostat":
                            power_w = d.get("power_w") or 0.0
                            temp_c = d.get("room_temp_c")
                            heat_pct = d.get("heat_level_pct")
                            setpoint = d.get("setpoint_c")
                            load_w = d.get("load_watt")
                            sinope_st = json.dumps({
                                "duty_pct": heat_pct,
                                "setpoint_c": setpoint,
                                "load_watt": load_w,
                                "room_temp_c": temp_c,
                            })
                            state.energy.record_thermostat(
                                device_sn=d["device_sn"],
                                ts=now,
                                power_w=power_w,
                                temp_c=temp_c,
                                outdoor_temp_c=setpoint,
                                equipment_status=heat_pct,
                                state_json=sinope_st,
                            )
                        else:
                            power_w = d.get("power_w") or 0.0
                            state.energy.record_load(
                                device_sn=d["device_sn"],
                                ts=now,
                                power_w=power_w,
                            )

                        # Sinopé Alert Triggers
                        loc_title = d.get("location_name") or d.get("location_id") or "Home"
                        dev_title = d.get("name") or d["device_sn"]

                        # 1. Water leak sensor
                        if d.get("device_type") == "leak_sensor":
                            leak_st = str(d.get("leak_status") or "").lower()
                            if leak_st and leak_st not in ("dry", "ok", "normal", "idle", "none", "0", "false"):
                                asyncio.create_task(notifications.dispatch_alert(
                                    alert_key=f"leak_{d['device_sn']}",
                                    alert_type="water_leak",
                                    title=f"🚨 FUITE D'EAU DÉTECTÉE : {dev_title} ({loc_title})",
                                    details={
                                        "Appareil": dev_title,
                                        "Pièce": d.get("room_name") or "Non spécifiée",
                                        "Emplacement": loc_title,
                                        "État du capteur": leak_st.upper(),
                                        "Modèle": d.get("model") or "Détecteur de fuite Sinopé",
                                    },
                                    message=f"Le détecteur de fuite « {dev_title} » à {loc_title} ({d.get('room_name') or 'pièce non précisée'}) signale une présence d'eau ({leak_st}) ! Vérification immédiate recommandée.",
                                    level="critical",
                                ))
                            elif not leak_st or leak_st in ("dry", "ok", "normal", "idle", "none", "0", "false"):
                                notifications.clear_alert_state(f"leak_{d['device_sn']}")

                        # Disconnected water protection device alert (leak sensors & valves)
                        if d.get("device_type") in ("leak_sensor", "valve"):
                            if d.get("is_disconnected"):
                                hours_off = d.get("hours_offline")
                                off_txt = f"{hours_off} h hors ligne" if hours_off else "hors ligne"
                                asyncio.create_task(notifications.dispatch_alert(
                                    alert_key=f"disconnect_{d['device_sn']}",
                                    alert_type="water_leak",
                                    title=f"🚨 PROTECTION D'EAU COMPROMISE : {dev_title} ({loc_title})",
                                    details={
                                        "Appareil": dev_title,
                                        "Pièce": d.get("room_name") or "Non spécifiée",
                                        "Emplacement": loc_title,
                                        "État": f"DÉCONNECTÉ ({off_txt})",
                                        "Modèle": d.get("model") or "Appareil Sinopé",
                                        "Impact": "La valve principale pourrait ne pas fermer l'eau automatiquement en cas de fuite près de ce capteur.",
                                    },
                                    message=f"L'appareil de sécurité d'eau « {dev_title} » à {loc_title} est déconnecté ({off_txt}).",
                                    level="critical",
                                ))
                            elif not d.get("is_disconnected"):
                                notifications.clear_alert_state(f"disconnect_{d['device_sn']}")

                        # 2. Freeze warning on thermostats
                        if temp_c is not None:
                            notif_cfg = notifications.load_config()
                            freeze_limit = float(notif_cfg.get("freeze_threshold_c", 5.0))
                            if temp_c <= freeze_limit:
                                asyncio.create_task(notifications.dispatch_alert(
                                    alert_key=f"freeze_{d['device_sn']}",
                                    alert_type="freeze",
                                    title=f"❄️ Alerte de gel : {dev_title} ({temp_c:.1f} °C)",
                                    details={
                                        "Appareil": dev_title,
                                        "Pièce": d.get("room_name") or "Non spécifiée",
                                        "Emplacement": loc_title,
                                        "Température": f"{temp_c:.1f} °C",
                                        "Seuil de gel": f"{freeze_limit:.1f} °C",
                                    },
                                    message=f"La température mesurée à {loc_title} ({dev_title}) est descendue à {temp_c:.1f} °C (seuil : {freeze_limit:.1f} °C). Risque de gel de la tuyauterie.",
                                    level="warning",
                                ))
                            elif temp_c >= freeze_limit + 1.0:
                                notifications.clear_alert_state(f"freeze_{d['device_sn']}")
                    await _evaluate_automations_now()
                    await broadcast_status("telemetry")
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("sinope_poller_loop failed: %s", e)
        await asyncio.sleep(180)


def _record_daikin_device_sample(d: dict[str, Any], now: float) -> None:
    """Upsert Daikin thermostat metadata and record 1-min sample including indoor/outdoor humidity."""
    state.energy.upsert_device(
        device_sn=d["device_sn"],
        name=d["name"],
        model_name=d.get("model"),
        brand="daikin",
        device_type="thermostat",
        location_id=d.get("location_id"),
    )
    power_w = d.get("power_w") or 0.0
    details = dict(d.get("state_details") or {})
    if d.get("hum_indoor") is not None:
        details["hum_indoor"] = d["hum_indoor"]
    if d.get("hum_outdoor") is not None:
        details["hum_outdoor"] = d["hum_outdoor"]
    if d.get("heat_setpoint_c") is not None:
        details["heat_setpoint_c"] = d["heat_setpoint_c"]
    if d.get("cool_setpoint_c") is not None:
        details["cool_setpoint_c"] = d["cool_setpoint_c"]

    state.energy.record_thermostat(
        device_sn=d["device_sn"],
        ts=now,
        power_w=power_w,
        temp_c=d.get("temp_indoor_c"),
        outdoor_temp_c=d.get("temp_outdoor_c"),
        equipment_status=d.get("equipment_status"),
        state_json=json.dumps(details),
    )


async def daikin_poller_loop():
    """Periodically poll Daikin Wi-Fi thermostats via Open API (every 180s) and record samples."""
    await asyncio.sleep(8)
    while True:
        try:
            if daikin_creds.has_credentials():
                devs = await state.daikin.poll_all_devices()
                if devs:
                    now = time.time()
                    for d in devs:
                        _record_daikin_device_sample(d, now)
                        temp_indoor = d.get("temp_indoor_c")
                        loc_id = d.get("location_id")
                        if loc_id and d.get("geofencing_away") is not None:
                            d_mode = "away" if d["geofencing_away"] else "home"
                            locations.sync_daikin_location_mode(loc_id, d_mode)

                        # Freeze warning alert on thermostats
                        if temp_indoor is not None:
                            notif_cfg = notifications.load_config()
                            freeze_limit = float(notif_cfg.get("freeze_threshold_c", 5.0))
                            loc_title = d.get("location_name") or d.get("location_id") or "Home"
                            dev_title = d.get("name") or d["device_sn"]
                            if temp_indoor <= freeze_limit:
                                asyncio.create_task(notifications.dispatch_alert(
                                    alert_key=f"freeze_{d['device_sn']}",
                                    alert_type="freeze",
                                    title=f"❄️ Alerte de gel : {dev_title} ({temp_indoor:.1f} °C)",
                                    details={
                                        "Appareil": dev_title,
                                        "Marque": "Daikin",
                                        "Emplacement": loc_title,
                                        "Température": f"{temp_indoor:.1f} °C",
                                        "Seuil de gel": f"{freeze_limit:.1f} °C",
                                    },
                                    message=f"Le thermostat Daikin One « {dev_title} » à {loc_title} indique une température de {temp_indoor:.1f} °C (seuil : {freeze_limit:.1f} °C). Risque de gel de la tuyauterie.",
                                    level="warning",
                                ))
                            elif temp_indoor >= freeze_limit + 1.0:
                                notifications.clear_alert_state(f"freeze_{d['device_sn']}")
                    try:
                        await daikin_rules.check_and_execute_rules(
                            state.daikin,
                            airthings_devices=_get_enriched_airthings_devices(),
                            hilo_challenges=state.hilo.get_cached_challenges(),
                        )
                    except Exception as re:
                        log.warning("daikin_rules check failed in poller: %s", re)
                    await _evaluate_automations_now()
                    await broadcast_status("telemetry")
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("daikin_poller_loop failed: %s", e)
        await asyncio.sleep(180)


def _build_outdoor_temps_map() -> dict[str, float]:
    """Return latest measured outdoor temperature (°C) keyed by location_id (e.g. 'maison')."""
    out: dict[str, float] = {}
    daikin_obj = getattr(state, "daikin", None)
    if not daikin_obj:
        return out
    for d in daikin_obj.get_cached_devices():
        if not isinstance(d, dict) or d.get("online") is False:
            continue
        t_out = d.get("temp_outdoor_c")
        if t_out is None:
            continue
        loc_id = str(d.get("location_id") or "maison").strip().lower()
        if loc_id:
            try:
                out[loc_id] = float(t_out)
            except (TypeError, ValueError):
                pass
    return out


def _build_occupancy_map() -> dict[str, dict[str, Any]]:
    """Return per-location occupancy status ('home'/'away') for Daikin, Sinopé, and auto."""
    out: dict[str, dict[str, Any]] = {}
    daikin_obj = getattr(state, "daikin", None)
    daikin_devs = daikin_obj.get_cached_devices() if daikin_obj else []
    daikin_by_loc: dict[str, list[dict[str, Any]]] = {}
    for d in daikin_devs:
        if not isinstance(d, dict):
            continue
        lid = str(d.get("location_id") or "maison").strip().lower()
        daikin_by_loc.setdefault(lid, []).append(d)

    for loc in locations.list_locations():
        lid = str(loc.get("id") or "").strip().lower()
        if not lid:
            continue
        sinope_mode = str(loc.get("sinope_occupancy_mode") or loc.get("occupancy_mode") or "home").strip().lower()
        if sinope_mode not in ("home", "away"):
            sinope_mode = "home"
        daikin_mode = str(loc.get("daikin_occupancy_mode") or "home").strip().lower()
        if daikin_mode not in ("home", "away"):
            daikin_mode = "home"
        loc_d = daikin_by_loc.get(lid) or []
        has_daikin = len(loc_d) > 0
        for d in loc_d:
            if d.get("geofencing_away") is not None:
                daikin_mode = "away" if d["geofencing_away"] else "home"
                break
        auto_mode = daikin_mode if has_daikin else sinope_mode
        out[lid] = {
            "sinope": sinope_mode,
            "daikin": daikin_mode,
            "has_daikin": has_daikin,
            "auto": auto_mode,
        }
    return out


def _build_automation_soc_maps() -> tuple[dict[str, float], dict[str, bool], str | None]:
    active_sn = state.device.device_sn if state.device else None
    active_model_code = getattr(state.device, "model_code", None) if state.device else None
    cloud = state.last_cloud_meta or {}
    devs_telemetry = (cloud.get("devices_telemetry") or {}) if isinstance(cloud, dict) else {}
    model_code_by_sn = {
        str(d.get("device_sn")): (
            int(d.get("model_code")) if d.get("model_code") is not None else None
        )
        for d in (cloud.get("devices") or [])
        if d.get("device_sn") is not None
    }
    soc_by_sn: dict[str, float] = {}
    online_by_sn: dict[str, bool] = {}
    for sn, entry in devs_telemetry.items():
        t = (entry or {}).get("telemetry") or {}
        online_by_sn[sn] = (t.get("device_online") is not False)
        if t.get("device_online") is False:
            continue
        bp_dev = t.get("battery_percent")
        if bp_dev is not None:
            soc_by_sn[sn] = _system_soc_pct(
                float(bp_dev), sn, model_code_by_sn.get(str(sn)),
            )
    if active_sn and state.last_status:
        online_by_sn[active_sn] = (state.last_status.get("device_online") is not False)
        bp = state.last_status.get("battery_percent")
        if (bp is not None and active_sn not in soc_by_sn
                and state.last_status.get("device_online") is not False):
            soc_by_sn[active_sn] = _system_soc_pct(
                float(bp), active_sn, active_model_code,
            )
    return soc_by_sn, online_by_sn, active_sn


async def hilo_poller_loop():
    """Periodically poll Hydro-Québec smart meters & devices via Hilo (every 60s) and record samples."""
    await asyncio.sleep(6)
    while True:
        try:
            if hilo_creds.has_credentials():
                res = await state.hilo.poll_all_locations()
                meters = res.get("meters", [])
                devices = res.get("devices", [])
                challenges = res.get("challenges", [])
                if meters or devices:
                    now = time.time()
                    for m in meters:
                        state.energy.upsert_device(
                            device_sn=m["device_sn"],
                            name=m.get("name"),
                            model_name="Landis+Gyr Smart Meter",
                            brand="hilo",
                            device_type="meter",
                            location_id=m.get("location_id"),
                        )
                        power_w = m.get("power_w", 0.0)
                        state.energy.record_load(
                            device_sn=m["device_sn"],
                            ts=now,
                            power_w=power_w,
                        )
                    for d in devices:
                        state.energy.upsert_device(
                            device_sn=d["device_sn"],
                            name=d.get("name"),
                            model_name=str(d.get("device_type", "device")).capitalize(),
                            brand="hilo",
                            device_type=d.get("device_type", "load"),
                            location_id=d.get("location_id"),
                        )
                        if "power_w" in d:
                            state.energy.record_load(
                                device_sn=d["device_sn"],
                                ts=now,
                                power_w=d.get("power_w", 0.0),
                                temp_c=d.get("temp_c"),
                            )
                if daikin_creds.has_credentials():
                    try:
                        await daikin_rules.check_and_execute_rules(
                            state.daikin,
                            airthings_devices=_get_enriched_airthings_devices(),
                            hilo_challenges=challenges or state.hilo.get_cached_challenges(),
                        )
                    except Exception as re:
                        log.warning("daikin_rules check failed in hilo poller: %s", re)
                try:
                    tz_off = int(device_location.get_tz_offset() or 0)
                    soc_by_sn, online_by_sn, active_sn = _build_automation_soc_maps()
                    await state.automation.evaluate(
                        soc_by_sn,
                        active_sn=active_sn,
                        tz_offset=tz_off,
                        online_by_sn=online_by_sn,
                        airthings_devices=_get_enriched_airthings_devices(),
                        hilo_challenges=challenges or state.hilo.get_cached_challenges(),
                        outdoor_temps=_build_outdoor_temps_map(),
                        daikin_devices=state.daikin.get_cached_devices() if getattr(state, "daikin", None) else [],
                        occupancy_by_loc=_build_occupancy_map(),
                    )
                except Exception as ae:
                    log.warning("automation evaluate failed in hilo poller: %s", ae)
                if meters or devices or challenges:
                    await broadcast_status("telemetry")
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("hilo_poller_loop failed: %s", e)
        await asyncio.sleep(60)


async def thinq_poller_loop():
    """Centralized polling coordinator for LG ThinQ appliances with per-device scheduling."""
    await asyncio.sleep(10)
    while True:
        sleep_s = 20  # Coordinator ticks every 20s to check which individual appliances are due
        try:
            if thinq_creds.has_credentials():
                now = time.time()
                rate_limited_until = max(state.thinq._rate_limited_until.values(), default=0.0)
                if rate_limited_until > now:
                    sleep_s = max(60, int(rate_limited_until - now))
                    log.info("ThinQ poller paused during rate limit cooldown (%ds remaining)", sleep_s)
                else:
                    updated_devs = await state.thinq.poll_all_locations()
                    if updated_devs:
                        for d in updated_devs:
                            state.energy.upsert_device(
                                device_sn=d["device_sn"],
                                name=d.get("name"),
                                model_name=d.get("model_name") or d.get("model") or d.get("device_type"),
                                brand="thinq",
                                device_type=d.get("category", "appliance"),
                                location_id=d.get("location_id"),
                            )
                            state.energy.record_thinq_appliance(
                                device_sn=d["device_sn"],
                                ts=now,
                                norm_dev=d,
                            )
                        await broadcast_status("telemetry")
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("thinq_poller_loop failed: %s", e)
        await asyncio.sleep(sleep_s)


async def midea_poller_loop():
    """Periodically poll Danby / Midea smart dehumidifiers via local LAN / MSmartHome."""
    await asyncio.sleep(12)
    while True:
        sleep_s = 60
        try:
            if midea_creds.has_credentials():
                devs = await state.midea.poll_all_locations()
                if devs:
                    now = time.time()
                    for d in devs:
                        state.energy.upsert_device(
                            device_sn=d["device_sn"],
                            name=d.get("name"),
                            model_name=d.get("model"),
                            brand="danby",
                            device_type="dehumidifier",
                            location_id=d.get("location_id"),
                        )
                        state.energy.record_dehumidifier(
                            device_sn=d["device_sn"],
                            ts=now,
                            current_humidity=float(d.get("current_humidity", 0) or 0),
                            target_humidity=float(d.get("target_humidity", 50) or 50),
                            operational_status=str(d.get("operational_status", "off")),
                            temp_c=float(d.get("current_temperature")) if d.get("current_temperature") else None,
                            fan_speed=int(d.get("fan_speed", 40) or 40),
                        )
                        if d.get("tank_full"):
                            loc_id = d.get("location_id", "maison")
                            loc_cfg = locations.get_location(loc_id) or {}
                            loc_name = loc_cfg.get("name", loc_id.capitalize())
                            await notifications.dispatch_alert(
                                alert_key=f"midea_tank_full_{d['device_id']}",
                                alert_type="tank_full",
                                title=f"Bac plein : {d.get('name')}",
                                details={
                                    "Appareil": d.get("name"),
                                    "Emplacement": loc_name,
                                    "Humidité actuelle": f"{d.get('current_humidity')}%",
                                    "Statut": "Bac d'eau plein ⚠️ (Compresseur arrêté)",
                                },
                                message=f"Le réservoir du déshumidificateur « {d.get('name')} » est plein. Veuillez vider le bac pour relancer l'appareil.",
                                level="warning",
                            )
                    await broadcast_status("telemetry")
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("midea_poller_loop failed: %s", e)
        await asyncio.sleep(sleep_s)


async def midea_schedule_loop():
    """Periodically check and trigger scheduled actions for Danby / Midea dehumidifiers."""
    await asyncio.sleep(15)
    while True:
        try:
            executed = await midea_schedule.check_and_execute_schedules(state.midea)
            if executed:
                for item in executed:
                    res = item.get("result")
                    if isinstance(res, dict) and "power" in res:
                        try:
                            state.energy.record_dehumidifier(
                                device_sn=res.get("device_sn") or f"midea_{item.get('device_id')}",
                                ts=time.time(),
                                current_humidity=float(res.get("current_humidity", 0) or 0),
                                target_humidity=float(res.get("target_humidity", 50) or 50),
                                operational_status=str(res.get("operational_status", "off")),
                                temp_c=float(res.get("current_temperature")) if res.get("current_temperature") else None,
                                fan_speed=int(res.get("fan_speed", 40) or 40),
                            )
                        except Exception as e:
                            log.warning("failed to record dehumidifier sample on schedule exec: %s", e)
                await broadcast_status("telemetry")
            if daikin_creds.has_credentials():
                applied_daikin = await daikin_rules.check_and_execute_rules(
                    state.daikin,
                    airthings_devices=_get_enriched_airthings_devices(),
                    hilo_challenges=state.hilo.get_cached_challenges(),
                )
                if applied_daikin:
                    await broadcast_status("telemetry")
            try:
                tz_off = int(device_location.get_tz_offset() or 0)
                soc_by_sn, online_by_sn, active_sn = _build_automation_soc_maps()
                await state.automation.evaluate(
                    soc_by_sn,
                    active_sn=active_sn,
                    tz_offset=tz_off,
                    online_by_sn=online_by_sn,
                    airthings_devices=_get_enriched_airthings_devices(),
                    hilo_challenges=state.hilo.get_cached_challenges(),
                    outdoor_temps=_build_outdoor_temps_map(),
                    daikin_devices=state.daikin.get_cached_devices() if getattr(state, "daikin", None) else [],
                    occupancy_by_loc=_build_occupancy_map(),
                )
            except Exception as ae:
                log.warning("automation evaluate error in schedule loop: %s", ae)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("midea_schedule_loop error: %s", e)
        await asyncio.sleep(30)


async def airthings_poller_loop():
    """Poll Airthings Cloud API every 5 min (300s) and record 1-min samples to SQLite."""
    await asyncio.sleep(7)
    cloud_tick = 5  # Force immediate cloud poll on first iteration
    while True:
        try:
            if airthings_creds.has_credentials():
                cloud_tick += 1
                if cloud_tick >= 5 or not state.airthings.get_cached_devices():
                    devs = await state.airthings.poll_all_locations()
                    cloud_tick = 0
                else:
                    devs = state.airthings.get_cached_devices()

                if devs:
                    devs = _enrich_airthings_devices(devs, force_refresh=True)
                    now = time.time()
                    for d in devs:
                        state.energy.upsert_device(
                            device_sn=d["device_sn"],
                            name=d.get("name"),
                            model_name=d.get("model") or d.get("device_type"),
                            brand="airthings",
                            device_type="iaq_sensor",
                            location_id=d.get("location_id"),
                        )
                        state.energy.record_airthings_sensor(d["device_sn"], now, d)
                        if d.get("radon_long_term_source") == "short_term_fallback":
                            _AIRTHINGS_LT_CACHE.pop(d["device_sn"], None)

                        # Radon Health Canada Action Alert (>= 200 Bq/m³)
                        radon_bq = d.get("radon_short_term_bq")
                        if radon_bq is not None:
                            if float(radon_bq) >= airthings_client.RADON_HIGH_THRESHOLD_BQ:
                                loc_id = d.get("location_id", "maison")
                                loc_cfg = locations.get_location(loc_id) or {}
                                loc_name = loc_cfg.get("name", loc_id.capitalize())
                                radon_pci = d.get("radon_short_term_pci")
                                lt_bq = d.get("radon_long_term_bq")
                                lt_days = d.get("radon_long_term_days")
                                if (
                                    lt_bq is not None
                                    and d.get("radon_long_term_source") == "computed"
                                    and lt_days
                                    and float(lt_days) >= 1
                                ):
                                    lt_detail = f"{float(lt_bq):.0f} Bq/m³ (moy. {int(round(float(lt_days)))} j)"
                                else:
                                    lt_detail = f"{float(lt_bq if lt_bq is not None else radon_bq):.0f} Bq/m³"
                                asyncio.create_task(notifications.dispatch_alert(
                                    alert_key=f"radon_high_{d['device_sn']}",
                                    alert_type="radon_high",
                                    title=f"☢️ Radon élevé : {d.get('name')} ({radon_bq:.0f} Bq/m³)",
                                    details={
                                        "Appareil": d.get("name"),
                                        "Emplacement": loc_name,
                                        "Radon (Court terme)": f"{radon_bq:.0f} Bq/m³ ({radon_pci} pCi/L)",
                                        "Radon (Long terme)": lt_detail,
                                        "Seuil Santé Canada": "200 Bq/m³ (5.4 pCi/L)",
                                    },
                                    message=(
                                        f"Le moniteur Airthings '{d.get('name')}' ({loc_name}) rapporte un niveau de radon "
                                        f"de {radon_bq:.0f} Bq/m³ ({radon_pci} pCi/L), dépassant le seuil d'action de "
                                        f"Santé Canada (200 Bq/m³). La ventilation Daikin peut être activée automatiquement."
                                    ),
                                    level="warning",
                                ))
                            elif float(radon_bq) < airthings_client.RADON_HIGH_THRESHOLD_BQ - 15.0:
                                notifications.clear_alert_state(f"radon_high_{d['device_sn']}")

                    # Evaluate Daikin circulation rules and general Automation rules against latest Airthings data
                    if daikin_creds.has_credentials():
                        try:
                            await daikin_rules.check_and_execute_rules(
                                state.daikin,
                                airthings_devices=devs,
                                hilo_challenges=state.hilo.get_cached_challenges(),
                            )
                        except Exception as re:
                            log.warning("daikin_rules check failed in airthings poller: %s", re)
                    try:
                        tz_off = int(device_location.get_tz_offset() or 0)
                        soc_by_sn, online_by_sn, active_sn = _build_automation_soc_maps()
                        await state.automation.evaluate(
                            soc_by_sn,
                            active_sn=active_sn,
                            tz_offset=tz_off,
                            online_by_sn=online_by_sn,
                            airthings_devices=devs,
                            hilo_challenges=state.hilo.get_cached_challenges(),
                            outdoor_temps=_build_outdoor_temps_map(),
                            daikin_devices=state.daikin.get_cached_devices() if getattr(state, "daikin", None) else [],
                            occupancy_by_loc=_build_occupancy_map(),
                        )
                    except Exception as ae:
                        log.warning("automation evaluate failed in airthings poller: %s", ae)

                    await broadcast_status("telemetry")
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("airthings_poller_loop error: %s", e)
        await asyncio.sleep(60)


async def tesla_poller_loop():
    """Periodically poll Tesla Wall Connectors (fast local LAN) and official Tesla API."""
    await asyncio.sleep(2)
    cloud_tick = 0

    # Initial poll on startup to discover all devices immediately
    try:
        init_devs = await state.tesla.poll_all(force=True)
        now = time.time()
        for d in init_devs:
            state.energy.upsert_device(
                device_sn=d["device_sn"],
                name=d.get("name"),
                model_name=d.get("model") or d.get("device_type"),
                brand="tesla",
                device_type=d.get("device_type", "ev"),
                location_id=d.get("location_id"),
            )
            state.energy.record_tesla_device(d["device_sn"], now, d)
        await broadcast_status("telemetry")
    except Exception as e:
        log.warning("tesla_poller_loop initial poll error: %s", e)

    while True:
        try:
            await asyncio.sleep(15)
            now = time.time()
            creds = tesla_creds.load()
            maison_ip = creds.get("maison_twc_ip") or tesla_creds.DEFAULT_MAISON_TWC_IP
            chalet_ip = creds.get("chalet_twc_ip")
            has_tesla_auth = tesla_creds.has_tesla_vehicle_auth()

            cloud_tick += 1
            # Dynamic interval: every 30s if actively charging, 60s if idle/asleep
            cached_devs = state.tesla.get_cached_devices()
            is_any_charging = any(
                (d.get("is_charging") or d.get("power_w", 0) > 100)
                for d in cached_devs
            )
            cloud_interval_ticks = 2 if is_any_charging else 4  # 30s vs 60s

            devs: list[dict[str, Any]] = []

            if has_tesla_auth and cloud_tick >= cloud_interval_ticks:
                # Full poll: local Wall Connectors + official Tesla API (vehicles & cloud Wall Connectors)
                devs = await state.tesla.poll_all()
                cloud_tick = 0
            else:
                # Fast local LAN poll for local Wall Connectors
                if maison_ip:
                    try:
                        twc = await state.tesla.poll_wall_connector(maison_ip, "maison")
                        if twc:
                            devs.append(twc)
                    except Exception as e:
                        log.warning("tesla_poller_loop Maison TWC error: %s", e)
                if chalet_ip:
                    try:
                        twc_c = await state.tesla.poll_wall_connector(chalet_ip, "chalet")
                        if twc_c:
                            devs.append(twc_c)
                    except Exception as e:
                        log.warning("tesla_poller_loop Chalet TWC error: %s", e)

            # Persist and broadcast
            if devs:
                for d in devs:
                    state.energy.upsert_device(
                        device_sn=d["device_sn"],
                        name=d.get("name"),
                        model_name=d.get("model") or d.get("device_type"),
                        brand="tesla",
                        device_type=d.get("device_type", "ev"),
                        location_id=d.get("location_id"),
                    )
                    state.energy.record_tesla_device(d["device_sn"], now, d)
                await broadcast_status("telemetry")

        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("tesla_poller_loop error: %s", e)

        await asyncio.sleep(15)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Starting Jackery monitor on backend=%s", state.backend)
    # Pre-load the last persisted pack snapshot so the UI shows something
    # immediately on subsequent boots (live refresh overwrites within seconds).
    _hydrate_battery_packs_from_db()
    # try to connect at startup, but don't block app boot if it fails
    asyncio.create_task(connect_device())
    state.poll_task = asyncio.create_task(poll_loop())
    state.smart_charge_task = asyncio.create_task(smart_charge_loop())
    state.solar_charge_task = asyncio.create_task(solar_charge_loop())
    state.sinope_poller_task = asyncio.create_task(sinope_poller_loop())
    state.daikin.set_broadcast_callback(lambda: broadcast_status("telemetry"))
    asyncio.create_task(state.daikin.init_air_clean())
    state.daikin_poller_task = asyncio.create_task(daikin_poller_loop())
    state.hilo_poller_task = asyncio.create_task(hilo_poller_loop())
    state.thinq_poller_task = asyncio.create_task(thinq_poller_loop())
    state.midea_poller_task = asyncio.create_task(midea_poller_loop())
    state.midea_schedule_task = asyncio.create_task(midea_schedule_loop())
    state.tesla_poller_task = asyncio.create_task(tesla_poller_loop())
    state.airthings_poller_task = asyncio.create_task(airthings_poller_loop())
    # Daily AI-insights auto-run is intentionally NOT started here.
    # The /api/algorithm/review_now endpoint still works for on-demand
    # reviews; this commit just removes the background daily trigger.
    # `advisor_routes.advisor_loop` and `advisor_trigger_hour` are kept
    # in place so re-enabling is a one-line change once we wire up the
    # per-device opt-in checkbox.
    state.kasa_reconciler_task = asyncio.create_task(kasa_reconciler_loop())
    state.wemo_poller_task = asyncio.create_task(wemo_reconciler_loop())
    state.myq_poller_task = asyncio.create_task(myq_poller_loop())
    state.forecast_recorder_task = asyncio.create_task(forecast_recorder_loop())
    # Backup runs daily at the user-configured local time. The schedule
    # callback re-reads settings on every iteration so the user can
    # change the time at runtime without an app restart.
    state.backup_task = asyncio.create_task(
        backup.backup_loop(
            get_schedule=lambda: user_settings.get("backup_schedule_hour"),
            get_keep_count=lambda: user_settings.get("backup_keep_count"),
        ),
    )
    yield
    if state.poll_task:
        state.poll_task.cancel()
    if getattr(state, "smart_charge_task", None):
        state.smart_charge_task.cancel()
    if getattr(state, "solar_charge_task", None):
        state.solar_charge_task.cancel()
    if getattr(state, "sinope_poller_task", None):
        state.sinope_poller_task.cancel()
    if getattr(state, "daikin_poller_task", None):
        state.daikin_poller_task.cancel()
    if getattr(state, "hilo_poller_task", None):
        state.hilo_poller_task.cancel()
    if getattr(state, "thinq_poller_task", None):
        state.thinq_poller_task.cancel()
    if getattr(state, "midea_poller_task", None):
        state.midea_poller_task.cancel()
    if getattr(state, "midea_schedule_task", None):
        state.midea_schedule_task.cancel()
    if getattr(state, "tesla_poller_task", None):
        state.tesla_poller_task.cancel()
    if getattr(state, "airthings_poller_task", None):
        state.airthings_poller_task.cancel()
    if getattr(state, "kasa_reconciler_task", None):
        state.kasa_reconciler_task.cancel()
    if getattr(state, "wemo_poller_task", None):
        state.wemo_poller_task.cancel()
    if getattr(state, "myq_poller_task", None):
        state.myq_poller_task.cancel()
    if getattr(state, "forecast_recorder_task", None):
        state.forecast_recorder_task.cancel()
    if getattr(state, "backup_task", None):
        state.backup_task.cancel()
    try:
        await state.client.disconnect()
    except Exception:
        pass


app = FastAPI(title="Vigie — Domotique & Énergie", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=5)


@app.middleware("http")
async def _no_store_api_responses(request, call_next):
    """Dynamic API data must never be cached — by the browser or an
    intermediary (we sit behind Cloudflare). Without an explicit header,
    a stale `/api/forecast` (e.g. an empty one captured during a weather
    outage) can keep being served to the client long after the origin
    recovered — which reads as "the forecast isn't updating."
    """
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


api_auth.install(
    app, WEB_DIR,
    # Pre-auth restore: lets a fresh install pull data from backup
    # before creating an admin account. The endpoint itself verifies
    # auth.has_user() == False — see _require_no_user().
    # /api/myq/webhook/ validates its own per-instance secret token via compare_digest.
    extra_public_prefixes=("/api/backup/setup_restore/", "/api/myq/webhook/"),
)

# Advisor routes + daily loop. The helpers tuple injects the three
# server-side capacity functions so advisor_routes doesn't need to
# import server.py (which would create a circular dep).
_advisor_helpers = advisor_routes.AdvisorHelpers(
    total_capacity_wh=_total_capacity_wh,
    capacity_hints=_capacity_hints,
    system_soc_pct=_system_soc_pct,
)
advisor_routes.install(app, state, _advisor_helpers)


@app.get("/api/status")
def api_status(request: Request):
    view_id = request.cookies.get(VIEW_DEVICE_COOKIE)
    return serialize_status(view_device_id=view_id)


@app.post("/api/reconnect")
async def api_reconnect():
    try:
        await state.client.disconnect()
    except Exception:
        pass
    state.device = None
    ok = await connect_device()
    return {"ok": ok, "error": state.connection_error, "backend": state.backend}


@app.get("/api/devices/params")
def api_devices_params(device_sn: str | None = None,
                        debug_key: str | None = None):
    """Return every resolvable per-device parameter, with source +
    confidence. The Device tab renders this as a "Learned parameters"
    panel: each row shows the value, where it came from
    (user/fit/probe/catalog/default/unknown), and an override field.

    The resolution ladder lives in `resolve_device_param`. The keys
    exposed here are `energy_db.DEVICE_PARAM_KEYS`, so adding a new
    resolvable param automatically gets it into the UI.

    `debug_key`: when set to a fit-backed param name, returns the
    actual samples that fed the fit so you can inspect why a value
    landed where it did. Currently supported for max_charge_w."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device")
    out = []
    for key, meta in energy_db.DEVICE_PARAM_KEYS.items():
        resolved = resolve_device_param(device_sn, key)
        out.append({"key": key, **meta, **resolved})
    response: dict[str, Any] = {
        "device_sn": device_sn,
        "params": out,
        # Expose the resolution context so the UI can show "we're
        # using tz_offset=-28800s" — useful when debugging why a fit
        # is producing weird values (a 0 here often means the user's
        # location wasn't set, which breaks the night-band fallback).
        "tz_offset_seconds": int(device_location.get_tz_offset() or 0),
    }
    if debug_key == "max_charge_w":
        try:
            ehist = state.energy.history(device_sn, hours=14 * 24, bucket_s=3600)
            tz_off = device_location.get_tz_offset() or 0
            wx = state.energy.list_weather_observations(
                since_ts=int(time.time()) - 14 * 86400, limit=14 * 24,
            )
            samples, n_used = forecaster.fit_max_charge_w(
                ehist, tz_offset_seconds=int(tz_off),
                weather_hourly=wx, return_candidates=True,
            )
            response["debug"] = {
                "key": "max_charge_w",
                "tz_offset_seconds": int(tz_off),
                "weather_observations": len(wx),
                "n_used_in_fit": n_used,
                "samples": samples,  # list of {ts, input_w, ac_input_w, solar_w, ghi_w_m2, value_used, path}
            }
        except Exception as e:
            response["debug"] = {"key": "max_charge_w", "error": str(e)}
    return response


@app.post("/api/devices/params")
async def api_devices_params_set(req: Request):
    """Manually override a per-device parameter. Body: {device_sn, key,
    value}. Writes a 'user' row that takes priority over fit/probe/
    catalog. Pass value=null to clear (resolver falls back to next
    ladder step)."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON body") from None
    device_sn = body.get("device_sn")
    key = body.get("key")
    value = body.get("value")
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn or not key:
        raise HTTPException(400, "device_sn and key required")
    if key not in energy_db.DEVICE_PARAM_KEYS:
        raise HTTPException(400, f"unknown param key: {key!r}")
    if value is None:
        state.energy.clear_device_param(device_sn, key)
    else:
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise HTTPException(400, "value must be numeric or null") from None
        state.energy.set_device_param(device_sn, key, v, source="user",
                                      note="set via Device tab")
    return {"device_sn": device_sn, "key": key,
            **resolve_device_param(device_sn, key)}


@app.post("/api/devices/params/refit")
async def api_devices_params_refit(req: Request):
    """Force-clear any cached fit/probe/catalog row and re-resolve.
    Useful when you've just deployed a fit improvement and want to see
    the new value immediately instead of waiting for next call."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON body") from None
    device_sn = body.get("device_sn")
    key = body.get("key")
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn or not key:
        raise HTTPException(400, "device_sn and key required")
    if key not in energy_db.DEVICE_PARAM_KEYS:
        raise HTTPException(400, f"unknown param key: {key!r}")
    # Drop the stored row (if any) and clear the in-process history
    # memo so the live fit picks up the latest data.
    state.energy.clear_device_param(device_sn, key)
    _param_fit_cache.pop((device_sn, "_history"), None)
    return {"device_sn": device_sn, "key": key,
            **resolve_device_param(device_sn, key)}


@app.get("/api/devices/probe_results")
def api_devices_probe_results(device_sn: str | None = None):
    """Return the latest auto-probe results for one device — the raw
    cloud responses we collected when we first noticed an unknown
    model_code, plus any capacity candidates the heuristic extractor
    found. The Device tab uses this to render a "we found 5040 Wh in
    /v1/device/info, use it?" prompt for unknown-model setups."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"error": "no device", "found": False}
    result = state.auto_probe_results.get(device_sn)
    if not result:
        return {"device_sn": device_sn, "found": False,
                "in_flight": device_sn in state.auto_probe_in_flight}
    return {"device_sn": device_sn, "found": True,
            "in_flight": device_sn in state.auto_probe_in_flight, **result}


@app.post("/api/devices/probe_now")
async def api_devices_probe_now(device_sn: str | None = None):
    """Manually trigger an auto-probe for one device. Useful when the
    automatic trigger missed (e.g. the bridge wasn't ready when the
    device was first seen)."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    cloud_meta = state.last_cloud_meta or {}
    devs = cloud_meta.get("devices") or []
    target = next((d for d in devs if d.get("device_sn") == device_sn), None)
    if not target:
        raise HTTPException(404, "device not found in current cloud_meta")
    mc = target.get("model_code")
    device_id = target.get("device_id")
    if not device_id:
        raise HTTPException(400, "no device_id available for this device")
    asyncio.create_task(_auto_probe_device(
        device_sn, device_id, int(mc) if mc is not None else 0,
        target.get("model_name") or target.get("name") or "",
    ))
    return {"device_sn": device_sn, "started": True}


@app.get("/api/devices")
def api_devices():
    """Return the list of devices on the user's Jackery account.

    Each device is annotated with `model_recognized` (whether its
    model_code is in the bundled `models.json` catalog) and
    `inferred_capacity_wh` (the capacity we'd use if no per-device
    override exists). The Device tab uses these to show a "help us add
    this model" banner when a new device shows up that isn't yet in the
    catalog — see README's "Adding a new Jackery model" for the PR
    workflow."""
    cloud_meta = state.last_cloud_meta or {}
    raw = cloud_meta.get("devices") or []
    annotated = []
    for d in raw:
        if not isinstance(d, dict):
            annotated.append(d)
            continue
        mc = d.get("model_code")
        recognized = (mc is not None
                      and int(mc) in forecaster.BATTERY_CAPACITY_WH)
        annotated.append({
            **d,
            "model_recognized": recognized,
            "inferred_capacity_wh": forecaster.battery_capacity_wh(mc),
        })
    return {
        "devices": annotated,
        "selected_device_id": cloud_meta.get("selected_device_id"),
    }


@app.get("/api/energy/totals")
def api_energy_totals(device_sn: str | None = None):
    """Lifetime + today + 7d + 30d totals + dollar savings.
       If device_sn omitted, returns totals for the currently-active device."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "lifetime": {"input_wh": 0, "output_wh": 0}}
    return _decorate_totals_with_savings(state.energy.totals(device_sn), device_sn)


@app.get("/api/cost/plan")
def api_cost_get():
    """Return the saved plan plus the list of presets the UI can offer."""
    return {"plan": cost_module.get_plan(), "presets": cost_module.list_presets()}


@app.post("/api/cost/plan")
async def api_cost_set(req: Request):
    """Persist a new electricity plan. Body shape per cost.py docstring."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    saved = cost_module.set_plan(body if isinstance(body, dict) else {})
    if saved is None:
        raise HTTPException(status_code=400, detail="invalid plan shape")
    return {"plan": saved}


@app.get("/api/cost/summary")
def api_cost_summary(device_sn: str | None = None, mode: str = "battery"):
    """4-way financial summary: today, last_7d, last_30d, lifetime."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "mode": mode, "currency": "USD", "today": None, "last_7d": None, "last_30d": None, "lifetime": None}

    if mode not in ("battery", "total"):
        mode = "battery"

    plan, peak_events = _cost_plan_and_peaks(device_sn)
    tz_offset = int(device_location.get_tz_offset() or 0)
    capacity_wh = float(_total_capacity_wh(device_sn) if device_sn else 1264.0)
    now = time.time()
    today_start = _start_of_day(int(now))
    cut_7d = now - 7 * 24 * 3600
    cut_30d = now - 30 * 24 * 3600

    life_hist = _energy_history_light(state.energy, device_sn, hours=24 * 365 * 5, bucket_s=3600)
    today_hist = [r for r in life_hist if r.get("ts", 0) >= today_start]
    hist_7d = [r for r in life_hist if r.get("ts", 0) >= cut_7d]
    hist_30d = [r for r in life_hist if r.get("ts", 0) >= cut_30d]

    return {
        "device_sn": device_sn,
        "mode": mode,
        "currency": plan.get("currency", "USD"),
        "today": cost_module.compute_savings(today_hist, plan, tz_offset, mode=mode, capacity_wh=capacity_wh, peak_events=peak_events),
        "last_7d": cost_module.compute_savings(hist_7d, plan, tz_offset, mode=mode, capacity_wh=capacity_wh, peak_events=peak_events),
        "last_30d": cost_module.compute_savings(hist_30d, plan, tz_offset, mode=mode, capacity_wh=capacity_wh, peak_events=peak_events),
        "lifetime": cost_module.compute_savings(life_hist, plan, tz_offset, mode=mode, capacity_wh=capacity_wh, peak_events=peak_events),
    }


@app.get("/api/cost/distribution")
def api_cost_distribution(device_sn: str | None = None, days: int = 30, mode: str = "battery"):
    """Energy distribution across TOU rate tiers for the active plan."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "mode": mode, "tiers": [], "arbitrage_score": 0.0}
    if mode not in ("battery", "total"):
        mode = "battery"
    days = max(1, min(days, 365))
    plan, peak_events = _cost_plan_and_peaks(device_sn)
    tz_offset = int(device_location.get_tz_offset() or 0)
    capacity_wh = float(_total_capacity_wh(device_sn) if device_sn else 1264.0)
    hist = state.energy.history(device_sn, hours=days * 24, bucket_s=3600)
    dist = cost_module.tou_distribution(hist, plan, tz_offset, mode=mode, capacity_wh=capacity_wh, peak_events=peak_events)
    return {
        "device_sn": device_sn,
        "days": days,
        "mode": mode,
        "plan_type": plan.get("type"),
        **dist,
    }


@app.get("/api/cost/history")
def api_cost_history(device_sn: str | None = None, hours: int = 24, mode: str = "battery"):
    """Time-series financial data for the Cost chart."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "mode": mode, "history": []}
    if mode not in ("battery", "total"):
        mode = "battery"
    hours = max(1, min(hours, 24 * 365))
    bucket_s = max(60, (hours * 3600) // 120)
    plan, peak_events = _cost_plan_and_peaks(device_sn)
    tz_offset = int(device_location.get_tz_offset() or 0)
    capacity_wh = float(_total_capacity_wh(device_sn) if device_sn else 1264.0)
    hist = state.energy.history(device_sn, hours=hours, bucket_s=bucket_s)
    ts_data = cost_module.cost_history_timeseries(hist, plan, tz_offset, mode=mode, capacity_wh=capacity_wh, peak_events=peak_events)
    return {
        "device_sn": device_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "mode": mode,
        "currency": plan.get("currency", "USD"),
        "history": ts_data,
    }


@app.get("/api/cost/breakdown")
def api_cost_breakdown(device_sn: str | None = None, group_by: str = "day", days: int = 365, mode: str = "battery"):
    """Aggregated financial ledger rows (day, week, month, year)."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "mode": mode, "rows": []}
    if mode not in ("battery", "total"):
        mode = "battery"
    if group_by not in ("day", "week", "month", "year"):
        group_by = "day"
    days = max(1, min(days, 365 * 5))
    plan, peak_events = _cost_plan_and_peaks(device_sn)
    tz_offset = int(device_location.get_tz_offset() or 0)
    capacity_wh = float(_total_capacity_wh(device_sn) if device_sn else 1264.0)
    hist = state.energy.history(device_sn, hours=days * 24, bucket_s=3600)
    rows = cost_module.cost_breakdown(hist, plan, tz_offset, group_by=group_by, mode=mode, capacity_wh=capacity_wh, peak_events=peak_events)
    return {
        "device_sn": device_sn,
        "group_by": group_by,
        "mode": mode,
        "currency": plan.get("currency", "USD"),
        "rows": rows,
    }


@app.get("/api/energy/history")
def api_energy_history(hours: int = 24, device_sn: str | None = None):
    """Time-series energy history for a device.
       hours: 6, 24, 168 (=7d), 720 (=30d). Bucket size auto-scales."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "history": []}
    hours = max(1, min(hours, 24 * 365))
    # Auto-pick a sensible bucket size: ~120 points across the window
    bucket_s = max(60, (hours * 3600) // 120)
    return {
        "device_sn": device_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": state.energy.history(device_sn, hours=hours, bucket_s=bucket_s),
    }


@app.get("/api/energy/devices")
def api_energy_devices():
    """All devices ever recorded, with their totals (for cross-device comparison)."""
    return {"devices": state.energy.all_totals()}


@app.get("/api/energy/daily")
def api_energy_daily(device_sn: str | None = None, days: int = 90):
    """Per-local-day energy rollups for the Energy tab's daily view.
       days: window length in days, clamped to [1, 365] (default 90).
       Records (peak solar day, etc.) are computed client-side."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "days": 0, "tz_offset_s": 0, "daily": []}
    days = max(1, min(days, 365))
    tz_offset_s = int(device_location.get_tz_offset() or 0)
    return {
        "device_sn": device_sn,
        "days": days,
        "tz_offset_s": tz_offset_s,
        "daily": state.energy.daily_rollup(device_sn, days=days,
                                           tz_offset_s=tz_offset_s),
    }


async def _build_and_record_forecast(device_sn: str | None) -> dict:
    """Resolve per-device context (model_code, current SOC, capacity)
    and build a forecast, persisting the resulting predictions to
    `prediction_accuracy` when ready. Shared by `/api/forecast` and the
    `forecast_recorder_loop` background task so both paths produce
    identical prediction rows.

    Returns the full response dict the API surfaces, including
    {error, configured} sentinels so the API can pass it through and
    the background loop can log a single line."""
    loc = device_location.get()
    if not loc:
        return {"error": "location not set", "configured": False}

    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"error": "no active device", "configured": True}

    # Resolve model_code + current SOC from the *requested* device's
    # cloud_meta entry, not from `state.device` — otherwise asking
    # about a secondary device while bridge-active is the primary
    # mixes the two devices' data into one forecast.
    bridge_active_sn = state.device.device_sn if state.device else None
    bridge_is_target = bridge_active_sn and str(bridge_active_sn) == str(device_sn)
    model_code: int | None = None
    main_soc = 50.0
    cloud = state.last_cloud_meta or {}
    if bridge_is_target:
        model_code = getattr(state.device, "model_code", None)
        if state.last_status and state.last_status.get("battery_percent") is not None:
            main_soc = float(state.last_status["battery_percent"])
    else:
        for d in (cloud.get("devices") or []):
            if str(d.get("device_sn")) == str(device_sn):
                mc = d.get("model_code")
                model_code = int(mc) if mc is not None else None
                break
        entry = (cloud.get("devices_telemetry") or {}).get(device_sn) or {}
        tele = entry.get("telemetry") or {}
        if tele.get("battery_percent") is not None:
            main_soc = float(tele["battery_percent"])

    capacity = _total_capacity_wh(device_sn, model_code)
    starting_soc = _system_soc_pct(main_soc, device_sn, model_code)
    main_wh, pack_wh = _capacity_hints(device_sn)

    energy_hist = await asyncio.to_thread(
        state.energy.history,
        device_sn, hours=14 * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
    )
    weather = await weather_client.fetch_irradiance(loc["latitude"], loc["longitude"])
    if weather.get("error"):
        # Surface a clear, user-facing reason instead of a blank forecast.
        # The raw exception (e.g. httpx ConnectTimeout) goes to the detail
        # field / logs; the heading stays readable.
        return {"error": "Weather service unreachable (Open-Meteo)",
                "error_detail": str(weather["error"]),
                "configured": True}

    result = await asyncio.to_thread(
        forecaster.build_forecast,
        energy_history=energy_hist,
        weather_hourly=weather["hourly"],
        starting_soc_pct=starting_soc,
        capacity_wh=capacity,
        ac_charge_floor_pct=_smart_charge_floor_pct(device_sn),
        car_load_w=_car_load_w(device_sn),
        pack_count=_pack_count_for(device_sn),
        utc_offset_seconds=int(weather.get("utc_offset_seconds")
                               or device_location.get_tz_offset() or 0),
    )
    # Only persist when the forecast is actually fit — recording an
    # empty placeholder would corrupt prediction-accuracy analytics.
    if result.get("ready"):
        await asyncio.to_thread(state.energy.record_forecast, device_sn, time.time(), result["forecast"])
    # Today's actual solar so far — used by the day-strip "Today" tile
    # to show full-day total (actual past + forecast remaining) rather
    # than just the forward-looking remainder. Without this the user
    # sees e.g. "12 kWh" labeled "Today" when they've already harvested
    # 15+ kWh by mid-afternoon.
    today_actual_solar_wh = 0.0
    try:
        totals = state.energy.totals(device_sn)
        today_actual_solar_wh = float((totals.get("today") or {}).get("solar_wh") or 0)
    except Exception as e:
        log.debug("today_actual_solar_wh fetch failed for %s: %s", device_sn, e)
    return {
        "device_sn": device_sn,
        "low_battery_threshold": user_settings.get("low_battery_threshold"),
        "main_soc_pct": main_soc,
        "system_soc_pct": starting_soc,
        "pack_count": len(state.battery_packs_by_sn.get(device_sn, [])),
        "today_actual_solar_wh": today_actual_solar_wh,
        # Flag when the forecast is running on the observation-derived
        # fallback (live weather API unreachable) so the UI can note it.
        "weather_synthetic": bool(weather.get("synthetic")),
        "weather_stale": bool(weather.get("stale")),
        **result,
        "configured": True,
    }


@app.get("/api/forecast")
async def api_forecast(device_sn: str | None = None, _diag: int = 0):
    """SOC forecast for the next ~5 days based on weather + per-device history.

    Returns the simulated SOC curve plus the fitted model coefficients so the
    UI can show how confident the prediction is.

    `_diag=1` augments the response with `idle_window_diag`, a per-rejection-
    reason breakdown for the inverter-overhead-fit gate. Use this when a
    device is stuck in `calibrating` and you want to know which usage
    pattern is the blocker (e.g. AC always plugged in vs solar always
    connected vs loads too light)."""
    result = await _build_and_record_forecast(device_sn)
    if _diag and device_sn:
        try:
            main_wh, pack_wh = _capacity_hints(device_sn)
            ehist = state.energy.history(
                device_sn, hours=14 * 24, bucket_s=3600,
                main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
            )
            result["idle_window_diag"] = forecaster.diagnose_idle_windows(ehist)
        except Exception as e:
            log.debug("forecast diag failed: %s", e)
            result["idle_window_diag"] = {"error": str(e)}
    return result


# Hourly cadence for the periodic forecast recorder. The advisor's
# accuracy join needs predictions that have aged into the past — at
# this cadence each device gets ~24 fresh prediction snapshots per
# day, plenty for the lead-time-bucket MAE summaries even when smart-
# charge is off and the user never opens the Forecast tab. Open-Meteo
# itself updates hourly, and weather_client caches between calls so
# multi-device accounts don't re-hit the API.
FORECAST_RECORDER_INTERVAL_S = 3600
# Wait for the bridge to populate cloud_meta + state.device before
# the first iteration; otherwise we'd skip that pass with "no
# devices" warnings on every container restart.
FORECAST_RECORDER_INITIAL_DELAY_S = 90


async def _record_forecasts_for_all_devices() -> None:
    """Build + persist a forecast for every device on the account that
    we have recent cloud_meta for. Skips devices whose forecaster isn't
    ready (returns ready=False); those will start landing rows once
    enough history accumulates. Errors are caught per-device so one
    bad device can't sink the rest of the iteration."""
    cloud = state.last_cloud_meta or {}
    devs = cloud.get("devices") or []
    if not devs:
        log.debug("forecast_recorder: no devices in cloud_meta yet, skipping")
        return
    if not device_location.get():
        log.debug("forecast_recorder: location not set, skipping")
        return
    recorded = skipped = 0
    for d in devs:
        sn = d.get("device_sn")
        if not sn:
            continue
        try:
            result = await _build_and_record_forecast(sn)
            if result.get("ready") and result.get("forecast"):
                recorded += 1
            else:
                skipped += 1
        except Exception as e:
            log.warning("forecast_recorder: build for %s failed: %s", sn, e)
            skipped += 1
    log.info("forecast_recorder: recorded predictions for %d device(s); skipped %d (calibrating or error)",
             recorded, skipped)


async def forecast_recorder_loop() -> None:
    """Build per-device forecasts on a fixed cadence so the prediction-
    accuracy table keeps accumulating data regardless of smart-charge
    state or Forecast-tab traffic. Without this, prediction_accuracy
    only gets new rows when (a) the user opens the Forecast tab or
    (b) the smart-charge controller is enabled and ticking — both can
    be quiet for days, which then leaves the daily advisor with no
    post-deploy predictions to evaluate (advisor anomaly flagged
    2026-05-02)."""
    await asyncio.sleep(FORECAST_RECORDER_INITIAL_DELAY_S)
    bo = _backoff.LoopBackoff(max_s=4 * 3600)
    while True:
        try:
            await _record_forecasts_for_all_devices()
            bo.reset()
        except Exception as e:
            bo.record_failure()
            log.warning("forecast_recorder loop iteration failed: %s", e)
        await asyncio.sleep(bo.next_sleep(FORECAST_RECORDER_INTERVAL_S))


class AccuracyBucket(TypedDict, total=False):
    """One row of the prediction-accuracy summary table. `n` is the
    sample count in this lead-time bucket; `mae` is the mean absolute
    error after summing; `bias` is the signed mean of (predicted -
    actual), so a negative bias = under-prediction. `sum_err` and
    `sum_signed` are transient accumulators stripped before return —
    declared `total=False` so the cleaned shape still type-checks."""
    n: int
    mae: float
    bias: float
    sum_err: float
    sum_signed: float


def _bucket_accuracy(samples: list[dict]) -> dict[str, AccuracyBucket]:
    """Aggregate prediction-accuracy rows into MAE+bias-per-lead-bucket.
    Pure; no I/O. Used for both the legacy 14d summary and the post-fix
    slice. `bias` is the signed mean of (predicted - actual): negative
    means the model systematically under-predicts SOC, which MAE alone
    would hide if errors are roughly symmetric in magnitude."""
    summary: dict[str, AccuracyBucket] = {}
    for s in samples:
        h = s["lead_time_h"]
        bucket = "≤6h" if h <= 6 else "≤24h" if h <= 24 else "≤72h" if h <= 72 else ">72h"
        b = summary.setdefault(bucket, {"n": 0, "sum_err": 0.0, "sum_signed": 0.0})
        b["n"] += 1
        b["sum_err"] += s["error"]
        b["sum_signed"] += float(s["predicted_soc"]) - float(s["actual_soc"])
    for b in summary.values():
        b["mae"] = round(b["sum_err"] / b["n"], 2) if b["n"] else 0
        b["bias_pp"] = round(b["sum_signed"] / b["n"], 2) if b["n"] else 0
        del b["sum_err"]
        del b["sum_signed"]
    return summary


@app.get("/api/forecast/accuracy")
def api_forecast_accuracy(device_sn: str | None = None,
                          since_ts: int | None = None):
    """Predicted vs actual SOC for past forecasts. Joins each saved
    prediction to the average actual battery_pct in the ±30 min window
    around its target. Useful for evaluating how the model improves
    as more data accumulates.

    Returns two summaries:
      - `summary`: legacy 14d window over ALL stored predictions
        (including any made by older code versions)
      - `summary_post_fix`: same buckets restricted to predictions made
        AT OR AFTER the forecaster's most recent breaking change
        (`FORECASTER_BREAKING_CHANGE_TS`). This is the more honest
        signal of current model behavior.

    `since_ts`: optional override for the post-fix cutoff. Defaults
    to FORECASTER_BREAKING_CHANGE_TS when not provided."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {
            "device_sn": None, "samples": [],
            "summary": {}, "summary_post_fix": {},
            "cutoff_ts": FORECASTER_BREAKING_CHANGE_TS,
        }
    main_wh, pack_wh = _capacity_hints(device_sn)
    samples = state.energy.prediction_accuracy(
        device_sn,
        main_capacity_wh=main_wh,
        pack_capacity_wh=pack_wh,
    )
    cutoff = int(since_ts) if since_ts is not None else FORECASTER_BREAKING_CHANGE_TS
    samples_post_fix = [s for s in samples if (s.get("made_at") or 0) >= cutoff]
    return {
        "device_sn": device_sn,
        "samples": samples,
        "summary": _bucket_accuracy(samples),
        "summary_post_fix": _bucket_accuracy(samples_post_fix),
        "cutoff_ts": cutoff,
    }


@app.get("/api/diagnostics/row_soc")
def api_diagnostics_row_soc():
    """Telemetry on whether forecaster._row_soc() is walking system_soc
    (capacity-weighted across packs) or silently falling back to
    main-pack battery_pct on multi-pack rigs. The latter is the failure
    mode advisor flagged 2026-05-06: _cached_history() and the advisor
    bundle drop the capacity-hint kwargs into history(), so system_soc
    is never attached to the rows the resolver fits consume.

    Lifetime counters track _row_soc's selection across every call;
    last_fit_window is the delta captured during the most recent fit
    (whichever of fit_drain_model / fit_inverter_overhead_pct /
    fit_charge_efficiency ran last). For each known device we also
    surface capacity hints + a count of pack snapshots in the last
    14 days, since "no system_soc" can be either a missing-kwarg bug
    or a missing-pack-snapshots data gap."""
    stats = forecaster.get_row_soc_stats()
    last_at = stats.get("last_fit_at")
    stats["last_fit_at_iso"] = (
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(last_at)))
        if last_at else None
    )
    win = stats.get("last_fit_window") or {}
    win_total = (
        int(win.get("system_soc_hits", 0))
        + int(win.get("battery_pct_fallbacks", 0))
        + int(win.get("none_returns", 0))
    )
    life_total = (
        int(stats.get("system_soc_hits", 0))
        + int(stats.get("battery_pct_fallbacks", 0))
        + int(stats.get("none_returns", 0))
    )
    fallback_ratio_lifetime = (
        round(stats["battery_pct_fallbacks"] / life_total, 4)
        if life_total else None
    )
    fallback_ratio_last_fit = (
        round(int(win.get("battery_pct_fallbacks", 0)) / win_total, 4)
        if win_total else None
    )
    if win_total == 0:
        verdict = "no_data"
    elif int(win.get("system_soc_hits", 0)) / win_total >= 0.9:
        verdict = "system_soc_dominant"
    elif int(win.get("battery_pct_fallbacks", 0)) / win_total >= 0.9:
        verdict = "fallback_dominant"
    else:
        verdict = "mixed"

    since_ts = int(time.time()) - 14 * 86400
    devices: list[dict] = []
    for d in state.energy.list_devices():
        sn = d.get("device_sn")
        if not sn:
            continue
        main_wh, pack_wh = _capacity_hints(sn)
        pack_health = state.energy.pack_snapshot_summary(sn, since_ts)
        devices.append({
            "device_sn": sn,
            "model_code": d.get("model_code"),
            "model_name": d.get("model_name"),
            "main_capacity_wh": main_wh,
            "pack_capacity_wh": pack_wh,
            "n_pack_snapshots_14d": pack_health["n_pack_snapshots"],
            "distinct_packs_seen": pack_health["distinct_packs_seen"],
            "distinct_orders_seen": pack_health["distinct_orders_seen"],
            "latest_pack_snapshot_ts": pack_health["latest_ts"],
        })

    return {
        "stats": stats,
        "interpretation": {
            "fallback_ratio_lifetime": fallback_ratio_lifetime,
            "fallback_ratio_last_fit": fallback_ratio_last_fit,
            "verdict": verdict,
        },
        "devices": devices,
    }


@app.get("/api/diagnostics/parasitic_fit_windows")
def api_diagnostics_parasitic_fit_windows(device_sn: str | None = None,
                                            hours: int = 14 * 24):
    """Walk the windows that fit_drain_model uses and emit per-window
    diagnostics. Surfaces the actual data behind the parasitic_w fit
    so we can verify whether system_soc is correctly tracking energy
    drain or if main_soc and system_soc diverge due to pack-rebalance
    lag.

    For each clean-discharge bucket pair (no solar, no AC, ≥pp gate),
    returns:
      - main_soc start/end + drop
      - system_soc start/end + drop (if available)
      - output_wh sum (load energy)
      - dt_h
      - observed_drain_w_main (= main drop × system_capacity / dt) —
        the OLD biased calc, still useful for diagnosis
      - observed_drain_w_system (= system drop × system_capacity / dt) —
        the CURRENT correct calc
      - implied_parasitic_main / _system (drain - load × 1.10 each way)

    If main and system diverge significantly (e.g. main drops 3pp/h
    but system only drops 0.5pp/h), pack rebalancing is lagging and
    the true mid-window drain is in between.
    """
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device")
    hours = max(1, min(int(hours), 30 * 24))
    main_wh, pack_wh = _capacity_hints(device_sn)
    rows = state.energy.history(
        device_sn, hours=hours, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
    )
    rows = sorted(
        (r for r in rows if r.get("ts") is not None), key=lambda r: r["ts"],
    )

    SOLAR_NOISE_WH = 50.0
    AC_NOISE_WH = 50.0
    MIN_OUT_W = 50.0
    # Resolve the device's actual model_code so we use the right
    # system capacity. Passing None defaulted to the 1500-class
    # 18144 Wh capacity and made every drain calc 1.667× too low.
    cloud = state.last_cloud_meta or {}
    model_code = None
    for d in (cloud.get("devices") or []):
        if str(d.get("device_sn")) == str(device_sn):
            mc = d.get("model_code")
            model_code = int(mc) if mc is not None else None
            break
    capacity = _total_capacity_wh(device_sn, model_code)
    overhead = forecaster.DEFAULT_INVERTER_OVERHEAD_PCT

    windows: list[dict[str, Any]] = []
    for i in range(len(rows) - 1):
        a, b = rows[i], rows[i + 1]
        if (a.get("solar_wh") or 0) > SOLAR_NOISE_WH:
            continue
        if (a.get("ac_input_wh") or 0) > AC_NOISE_WH:
            continue
        dt_h = (b["ts"] - a["ts"]) / 3600.0
        if dt_h < 0.5 or dt_h > 6.0:
            continue
        out_wh = a.get("output_wh") or 0
        if out_wh / max(dt_h, 1e-6) < MIN_OUT_W:
            continue
        main_a = a.get("battery_pct")
        main_b = b.get("battery_pct")
        sys_a = a.get("system_soc")
        sys_b = b.get("system_soc")
        if main_a is None or main_b is None:
            continue

        main_drop = float(main_a) - float(main_b)
        observed_drain_main = (main_drop * capacity / 100.0 / dt_h
                                if main_drop > 0 else None)
        observed_drain_sys = None
        sys_drop = None
        if sys_a is not None and sys_b is not None:
            sys_drop = float(sys_a) - float(sys_b)
            if sys_drop > 0:
                observed_drain_sys = sys_drop * capacity / 100.0 / dt_h

        load_w = out_wh / dt_h
        implied_parasitic_main = (
            observed_drain_main - load_w * (1 + overhead)
            if observed_drain_main is not None else None
        )
        implied_parasitic_sys = (
            observed_drain_sys - load_w * (1 + overhead)
            if observed_drain_sys is not None else None
        )

        windows.append({
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                     time.gmtime(int(a["ts"]))),
            "dt_h": round(dt_h, 2),
            "main_soc_a": main_a,
            "main_soc_b": main_b,
            "main_drop_pp": round(main_drop, 2),
            "system_soc_a": (round(sys_a, 2) if sys_a is not None else None),
            "system_soc_b": (round(sys_b, 2) if sys_b is not None else None),
            "system_drop_pp": (round(sys_drop, 2) if sys_drop is not None else None),
            "load_w": round(load_w, 1),
            "observed_drain_w_main": (round(observed_drain_main, 1)
                                       if observed_drain_main is not None else None),
            "observed_drain_w_system": (round(observed_drain_sys, 1)
                                         if observed_drain_sys is not None else None),
            "implied_parasitic_w_main": (round(implied_parasitic_main, 1)
                                          if implied_parasitic_main is not None else None),
            "implied_parasitic_w_system": (round(implied_parasitic_sys, 1)
                                            if implied_parasitic_sys is not None else None),
        })

    # Summary stats — median implied parasitic each way + sample count.
    def _median(vals: list[float]) -> float | None:
        if not vals:
            return None
        s = sorted(vals)
        return round(s[len(s) // 2], 1)

    implied_main = [w["implied_parasitic_w_main"] for w in windows
                    if w["implied_parasitic_w_main"] is not None]
    implied_sys = [w["implied_parasitic_w_system"] for w in windows
                   if w["implied_parasitic_w_system"] is not None]

    # Also expose the multi-hour clean-discharge runs that
    # fit_drain_model's narrow-load fallback uses. These are the
    # actual inputs to the fit when load distribution is narrow
    # (which it is on this device). Surface each run's dt_h plus the
    # dt²-weighted median so the user can see the headline number the
    # fit actually produces (matching what server-side surfaces).
    # Mirror fit_drain_model's strict system_soc requirement: when ANY
    # row in history has pack data, treat the device as multi-pack and
    # exclude windows that fall back to battery_pct (main-pack only).
    # Without this strict mode, the diag would show a different pool
    # than the actual fit uses and obscure the source of bias.
    require_system_soc = any(forecaster._row_has_system_soc(r) for r in rows)
    run_triples = forecaster._clean_discharge_runs(
        rows, capacity, require_system_soc=require_system_soc,
    )
    runs_detail = []
    weighted_pairs: list[tuple[float, float]] = []
    for load_w, drain_w, dt_h in run_triples:
        implied = drain_w - load_w * (1 + overhead)
        runs_detail.append({
            "dt_h": round(dt_h, 2),
            "load_w": round(load_w, 1),
            "drain_w": round(drain_w, 1),
            "implied_parasitic_w": round(implied, 1),
        })
        weighted_pairs.append((implied, dt_h * dt_h))
    runs_implied = [r["implied_parasitic_w"] for r in runs_detail]
    weighted_median = forecaster._length_weighted_median(weighted_pairs)

    return {
        "device_sn": device_sn,
        "hours": hours,
        "capacity_wh": capacity,
        "overhead_pct_assumed": overhead,
        "n_windows": len(windows),
        "median_implied_parasitic_w_main": _median(implied_main),
        "median_implied_parasitic_w_system": _median(implied_sys),
        "n_runs": len(runs_detail),
        "median_implied_parasitic_w_runs": _median(runs_implied),
        "weighted_median_implied_parasitic_w_runs": (
            round(weighted_median, 1) if weighted_median is not None else None
        ),
        "runs": runs_detail,
        "windows": windows,
    }


@app.get("/api/daily_summary")
def api_daily_summary(device_sn: str | None = None, days: int = 7):
    """Daily sunset/sunrise predicted vs actual SOC rows. Sourced from
    daily_solar_summary, written by the smart-charge tick. Used by the
    Logs → Debug panel + Forecast tab's accuracy table.

    `cutoff_ts` returned alongside the rows is the active forecaster
    breaking-change timestamp. Each row has its own `predictions_made_at`
    so the UI can split MAE into "all-shown" and "post-fix-only" — the
    latter only counts rows whose predictions were made AT or AFTER
    cutoff_ts (i.e. by current code, not stale buggy older code)."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "rows": [],
                "cutoff_ts": FORECASTER_BREAKING_CHANGE_TS}
    days = max(1, min(int(days), 90))
    return {"device_sn": device_sn, "days": days,
            "cutoff_ts": FORECASTER_BREAKING_CHANGE_TS,
            "rows": state.energy.list_daily_summary(device_sn, days=days)}


def _smart_charge_rule_conflicts(cfg: dict, device_sn: str | None) -> list[dict]:
    """Battery rules that target the same plug smart-charge controls.
    Surfaced on every smart-charge config GET/POST so the UI can show a
    warning when mode is set to "active" and a rule could fight the
    controller (e.g. "<20% turn ON" would re-enable the plug right after
    smart-charge turns it OFF, draining the budget). Empty list when no
    plug is configured or no rule matches."""
    return automation.find_conflicting_rules(
        state.automation.list_rules(),
        smart_charge_kasa_host=cfg.get("kasa_device_host"),
        smart_charge_device_sn=device_sn,
    )


@app.get("/api/smart_charge/config")
def api_smart_charge_get(device_sn: str | None = None):
    """Per-device smart-charge config. Defaults to the active device
    when device_sn is omitted. Kasa devices are fetched separately via
    /api/kasa/saved so the UI can filter by Jackery assignment.

    `conflicting_rules` lists enabled battery-driven rules that target
    the same Kasa plug as smart-charge. The UI shows a warning when
    mode is `active` and this list is non-empty, with a one-click
    "Disable" prompt that hits POST /api/automation/rules/disable."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    cfg = smart_charge.get_config(device_sn)
    return {
        "device_sn": device_sn,
        "config": cfg,
        "conflicting_rules": _smart_charge_rule_conflicts(cfg, device_sn),
    }


@app.post("/api/smart_charge/config")
async def api_smart_charge_set(req: Request, device_sn: str | None = None):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(status_code=400,
                            detail="no active device — pass device_sn explicitly")
    saved = smart_charge.set_config(body if isinstance(body, dict) else {},
                                    device_sn=device_sn)
    return {
        "device_sn": device_sn,
        "config": saved,
        "conflicting_rules": _smart_charge_rule_conflicts(saved, device_sn),
    }


@app.get("/api/solar_charge/config")
def api_solar_charge_get(device_sn: str | None = None):
    """Per-device solar-charge config. Defaults to the active device
    when device_sn is omitted. Kasa devices are fetched separately via
    /api/kasa/saved so the UI can let the user pick which plug controls
    the downstream load."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    cfg = solar_charge.get_config(device_sn)
    return {"device_sn": device_sn, "config": cfg}


@app.post("/api/solar_charge/config")
async def api_solar_charge_set(req: Request, device_sn: str | None = None):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(status_code=400,
                            detail="no active device — pass device_sn explicitly")
    saved = solar_charge.set_config(body if isinstance(body, dict) else {},
                                    device_sn=device_sn)
    return {"device_sn": device_sn, "config": saved}


@app.get("/api/solar_charge/status")
def api_solar_charge_status(device_sn: str | None = None):
    """Current solar-charge state for the dashboard card. Includes
    today's diverted energy and the last few decision-history rows."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "config": solar_charge.DEFAULT_CONFIG,
                "runtime": None, "diverted_wh_today": 0,
                "recent_decisions": []}
    cfg = solar_charge.get_config(device_sn)
    rs = solar_charge.get_runtime(device_sn)
    # Today's diverted energy: sum from start-of-local-day.
    tz_off = device_location.get_tz_offset() or 0
    now = int(time.time())
    local_now = now + tz_off
    local_midnight = local_now - (local_now % 86400)
    sod_ts = local_midnight - tz_off
    diverted_today = state.energy.solar_charge_diverted_wh_today(
        device_sn, sod_ts)
    recent = state.energy.list_solar_charge_decisions(
        device_sn=device_sn, limit=20)
    return {
        "device_sn": device_sn,
        "config": cfg,
        "runtime": {
            "plug_is_on": rs.plug_is_on,
            "last_toggle_ts": rs.last_toggle_ts,
        },
        "diverted_wh_today": diverted_today,
        "recent_decisions": recent,
    }


@app.get("/api/solar_charge/history")
def api_solar_charge_history(device_sn: str | None = None,
                              limit: int = 200,
                              hours: int = 24):
    """Decision-log history for the solar-charge controller. Defaults to
    the last 24h, capped at `limit` rows."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "decisions": []}
    since_ts = int(time.time()) - max(1, int(hours)) * 3600
    rows = state.energy.list_solar_charge_decisions(
        device_sn=device_sn, limit=max(1, min(1000, int(limit))),
        since_ts=since_ts)
    return {"device_sn": device_sn, "decisions": rows}


@app.post("/api/solar_charge/evaluate_now")
async def api_solar_charge_evaluate_now(device_sn: str | None = None):
    """Manually trigger one solar-charge evaluation (no Kasa toggle —
    record=False). Returns the resulting Plan so the user can see what
    the controller would decide right now."""
    plan = await _solar_charge_evaluate(record=False, device_sn=device_sn)
    if plan is None:
        return {"device_sn": device_sn, "plan": None,
                "reason": "controller off or no active device"}
    return {"device_sn": device_sn, "plan": plan.to_dict()}


@app.post("/api/automation/rules/disable")
async def api_automation_rules_disable(req: Request):
    """Bulk-disable a list of automation rule IDs in one call. Body:
    {"rule_ids": ["abc123", "def456"]}. Returns the IDs that were
    actually disabled (skips ones that didn't exist or were already
    disabled). Used by the smart-charge conflict-resolution prompt so
    the user can disable N rules with one click instead of N round-
    trips."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON body")
    rule_ids = body.get("rule_ids") if isinstance(body, dict) else None
    if not isinstance(rule_ids, list):
        raise HTTPException(400, "rule_ids must be a list")
    disabled = state.automation.disable_many([str(r) for r in rule_ids])
    return {"ok": True, "disabled": disabled}


@app.get("/api/smart_charge/decision_details")
def api_smart_charge_decision_details(decided_at: int, device_sn: str | None = None):
    """Drill-down for a single smart-charge decision row. Returns the
    decision plus everything the controller saw at that moment:

      - The full decision dict (raw fields incl. deficit_kwh, window
        timestamps, sunrise_ts, cheapest_rate).
      - The forecast trace that was used (forecast_predictions for this
        device with made_at within ±10min of decided_at), so you can
        see hour-by-hour predicted SOC into the next day.
      - Weather observations from sunset through sunrise (GHI + cloud
        cover) — the inputs that drove the solar piece of the forecast.
      - Sample trace from sunset through "now" (or sunrise if past) —
        the actual SOC trajectory, for visual predicted-vs-actual.
      - Current resolved device parameters (capacity, idle_overhead,
        charge_efficiency, max_charge_w) — the values the simulator
        would have used for this run.

    Most data comes from existing tables; no fresh fits or RPCs.
    """
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device")
    decisions = state.energy.list_smart_charge_decisions(device_sn, limit=200)
    decision = next((d for d in decisions
                     if int(d.get("decided_at") or 0) == int(decided_at)), None)
    if not decision:
        raise HTTPException(404, "decision not found")

    # Forecast trace from the snapshot taken closest to (and at-or-
    # before) this decision. `record_forecast` floors made_at to the
    # hour, so the matching row is typically up to 1h earlier than
    # decided_at — we find that hour explicitly rather than a tight
    # symmetric window.
    forecast_trace: list[dict] = []
    forecast_made_at: int | None = None
    try:
        with state.energy._conn() as c:
            row = c.execute(
                """SELECT MAX(made_at) FROM forecast_predictions
                    WHERE device_sn = ? AND made_at <= ?""",
                (device_sn, int(decided_at)),
            ).fetchone()
            forecast_made_at = int(row[0]) if row and row[0] else None
            if forecast_made_at is not None:
                rows = c.execute(
                    """SELECT made_at, target, predicted_soc
                         FROM forecast_predictions
                        WHERE device_sn = ? AND made_at = ?
                          AND target >= ?
                        ORDER BY target
                        LIMIT 200""",
                    (device_sn, forecast_made_at, int(decided_at)),
                ).fetchall()
                forecast_trace = [
                    {"made_at": r[0], "target": r[1],
                     "predicted_soc": float(r[2])} for r in rows
                ]
    except Exception as e:
        log.debug("forecast trace lookup failed: %s", e)

    # Weather sunset→sunrise. Pull a 24h window starting at decided_at
    # to keep the query simple; the UI filters to the sunset/sunrise
    # band visually.
    weather_obs: list[dict] = []
    try:
        for w in state.energy.list_weather_observations(
            since_ts=decided_at - 3600, limit=72,
        ):
            if w.get("ts", 0) > decided_at + 24 * 3600:
                continue
            weather_obs.append(w)
    except Exception as e:
        log.debug("weather lookup failed: %s", e)

    # Actual SOC trajectory from decided_at through now (or sunrise+1h
    # if past, so the user can see the actual sunrise SOC alongside
    # the predicted one). Use the existing history() helper at 10-min
    # resolution since the bucket aggregator runs at minute-level.
    samples_trace: list[dict] = []
    try:
        sunrise_ts = int(decision.get("sunrise_ts") or 0)
        end_ts = min(int(time.time()),
                     sunrise_ts + 3600 if sunrise_ts else int(time.time()))
        hours = max(1, (end_ts - decided_at) // 3600 + 1)
        all_history = state.energy.history(device_sn, hours=hours, bucket_s=600)
        samples_trace = [
            {"ts": r["ts"], "soc": r.get("battery_pct"),
             "input_w": r.get("input_w"), "output_w": r.get("output_w"),
             "solar_w": r.get("solar_w")}
            for r in all_history
            if r.get("ts", 0) >= decided_at and r.get("ts", 0) <= end_ts
        ]
    except Exception as e:
        log.debug("samples trace lookup failed: %s", e)

    # Resolved device params (current values — useful for "is the
    # simulator using something reasonable now?"). Same shape as
    # /api/devices/params.
    resolved_params = []
    for k, meta in energy_db.DEVICE_PARAM_KEYS.items():
        try:
            r = resolve_device_param(device_sn, k)
            resolved_params.append({"key": k, **meta, **r})
        except Exception:
            continue

    return {
        "device_sn": device_sn,
        "decision": decision,
        "forecast_trace": forecast_trace,
        "forecast_made_at": forecast_made_at,
        "weather": weather_obs,
        "samples_trace": samples_trace,
        "resolved_params": resolved_params,
    }


@app.get("/api/smart_charge/status")
def api_smart_charge_status(device_sn: str | None = None):
    """Latest decision + recent history + observed AC charging rate for
    the UI status panel. History pulls from the persisted log in
    energy_db so it survives container restarts.

    `observed_max_charge_w` is fit from the user's own input_w samples
    (95th percentile of values >= 100W), so the UI can show their
    actual charging rate instead of a hardcoded 5000-Plus number. Falls
    back to None when too few charging observations exist yet."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    history: list[dict] = []
    observed_w: float | None = None
    observed_n: int = 0
    if device_sn:
        history = state.energy.list_smart_charge_decisions(device_sn, limit=50)
        try:
            main_wh, pack_wh = _capacity_hints(device_sn)
            ehist = state.energy.history(
                device_sn, hours=14 * 24, bucket_s=3600,
                main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
            )
            tz_off = device_location.get_tz_offset() or 0
            wx = state.energy.list_weather_observations(
                since_ts=int(time.time()) - 14 * 86400, limit=14 * 24,
            )
            observed_w, observed_n = forecaster.fit_max_charge_w(
                ehist, tz_offset_seconds=int(tz_off), weather_hourly=wx,
            )
        except Exception as e:
            log.debug("observed_max_charge_w fit failed: %s", e)
    return {"device_sn": device_sn,
            "config": smart_charge.get_config(device_sn),
            "observed_max_charge_w": (round(observed_w) if observed_w is not None else None),
            "observed_max_charge_n": observed_n,
            "history": history}


@app.get("/api/smart_charge/analytics")
def api_smart_charge_analytics(device_sn: str | None = None, days: int = 14):
    """Predicted-vs-actual sunrise SOC pairs for the last N days. Joins
    every decision row whose sunrise_ts is in the past with the actual
    last_battery_pct from the samples table at that moment."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "samples": []}
    days = max(1, min(int(days), 90))
    samples = state.energy.smart_charge_analytics(device_sn, days=days)
    summary = {"n": len(samples), "target_hit_rate": None, "mae_pp": None}
    if samples:
        hits = sum(1 for s in samples if s.get("target_hit"))
        errors = [abs(s["prediction_error_pp"]) for s in samples
                  if s.get("prediction_error_pp") is not None]
        summary["target_hit_rate"] = round(hits / len(samples), 3)
        if errors:
            summary["mae_pp"] = round(sum(errors) / len(errors), 2)
    return {"device_sn": device_sn, "days": days,
            "summary": summary, "samples": samples}


@app.get("/api/smart_charge/backtest")
def api_smart_charge_backtest(
    device_sn: str | None = None,
    days: int = 7,
    target_override: float | None = None,
    limit: int = 1000,
):
    """Replay recorded smart-charge decisions through the *current*
    compute_plan, so behavior changes can be validated without waiting
    for fresh ticks to accumulate. Returns per-decision diff + a
    summary. `target_override` lets you stress-test discontinuous
    schedules by pushing target above the natural sunrise trough."""
    import backtest as bt
    if not device_sn and state.device:
        device_sn = state.device.device_sn
    if not device_sn:
        raise HTTPException(400, "device_sn required (no active device)")

    days = max(1, min(int(days), 30))
    since_ts = int(time.time()) - days * 86400
    decisions = state.energy.list_smart_charge_decisions(
        device_sn, limit=limit, since_ts=since_ts
    )
    if not decisions:
        return {
            "device_sn": device_sn, "days": days,
            "target_override": target_override,
            "summary": {"n": 0}, "results": [],
        }

    # History needs ~14d lookback for solar-coefficient + idle-overhead
    # fits at the OLDEST replay point, plus the days we're replaying.
    main_wh, pack_wh = _capacity_hints(device_sn)
    history = state.energy.history(
        device_sn, hours=(days + 14) * 24, bucket_s=3600,
        main_capacity_wh=main_wh, pack_capacity_wh=pack_wh,
    )
    weather_obs = state.energy.list_weather_observations(
        since_ts=since_ts - 14 * 86400, limit=24 * (days + 14) + 72,
    )

    cfg = smart_charge.get_config(device_sn)
    cfg_max_charge = float(cfg.get("max_charge_w") or 800)

    # Capacity + tz mirror what _smart_charge_evaluate would resolve.
    active_sn = state.device.device_sn if state.device else None
    if device_sn == active_sn:
        model_code = getattr(state.device, "model_code", None)
    else:
        cloud = state.last_cloud_meta or {}
        devs = (cloud.get("devices") or []) if isinstance(cloud, dict) else []
        meta = next((d for d in devs if str(d.get("device_sn")) == device_sn), {})
        model_code = meta.get("model_code")
    capacity = _total_capacity_wh(device_sn, model_code)
    loc = device_location.get() or {}
    tz_offset = int(loc.get("utc_offset_seconds") or 0)

    results = bt.replay_decisions(
        decisions=decisions,
        full_energy_history=history,
        weather_observations=weather_obs,
        capacity_wh=capacity,
        max_charge_w=cfg_max_charge,
        cost_plan=cost_module.get_plan(),
        tz_offset_seconds=tz_offset,
        target_override=target_override,
    )
    return {
        "device_sn": device_sn,
        "days": days,
        "target_override": target_override,
        "capacity_wh": capacity,
        "max_charge_w": cfg_max_charge,
        "tz_offset_seconds": tz_offset,
        "summary": bt.summarize(results),
        "results": results,
    }


@app.post("/api/smart_charge/evaluate_now")
async def api_smart_charge_evaluate_now(device_sn: str | None = None):
    """Compute a decision RIGHT NOW (no execution, no history write).
    Used by the UI's "Evaluate now" button to show what the controller
    would currently decide. Also returns narration when both
    claude_enabled is on AND a key is configured — lets the user verify
    the full pipeline without waiting for the next 5-min tick."""
    plan = await _smart_charge_evaluate(record=False, device_sn=device_sn)
    if not plan:
        return {"plan": None, "narration": None}
    narration = ""
    cfg_sn = device_sn or (state.device.device_sn if state.device else None)
    if cfg_sn:
        cfg = smart_charge.get_config(cfg_sn)
        if cfg.get("claude_enabled"):
            try:
                import claude_narrator
                if claude_narrator.has_usable_key():
                    narration = await claude_narrator.narrate_smart_charge(plan)
            except Exception as e:
                log.debug("evaluate_now narration failed: %s", e)
    return {"plan": plan.to_dict(), "narration": narration or None}


@app.get("/api/devices/capacity")
def api_devices_capacity():
    """List every recorded device with its current capacity (default vs
    user override). Used by the Device tab to render the capacity editor."""
    out = []
    for d in state.energy.list_devices():
        default_wh = forecaster.battery_capacity_wh(d.get("model_code"))
        override = d.get("capacity_wh_override")
        # Auto-derived from this device's own pack cache.
        sn = d["device_sn"]
        pack_count = len(state.battery_packs_by_sn.get(sn, []))
        auto_wh: int | None = None
        if pack_count:
            pack_wh = forecaster.expansion_pack_capacity_wh(d.get("model_code"))
            auto_wh = default_wh + pack_count * pack_wh
        effective = override or auto_wh or default_wh
        out.append({
            "device_sn": sn,
            "name": d.get("name"),
            "model_code": d.get("model_code"),
            "default_capacity_wh": default_wh,
            "capacity_wh_override": override,
            "auto_capacity_wh": auto_wh,
            "pack_count": pack_count,
            "effective_capacity_wh": effective,
        })
    return {"devices": out}


@app.post("/api/devices/capacity")
async def api_devices_capacity_set(req: Request):
    """Set or clear the manual total-capacity override for a device. Pass
    `capacity_wh: null` (or omit) to clear; the forecast then falls back
    to the model-default capacity."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    device_sn = (body or {}).get("device_sn")
    if not device_sn:
        raise HTTPException(status_code=400, detail="device_sn required")
    raw = (body or {}).get("capacity_wh")
    capacity_wh = None if raw in (None, "", 0) else raw
    if not state.energy.set_capacity_override(device_sn, capacity_wh):
        raise HTTPException(status_code=400, detail="capacity_wh out of range (500..200000) or device unknown")
    return {"ok": True, "device_sn": device_sn,
            "capacity_wh_override": state.energy.get_capacity_override(device_sn)}


@app.get("/api/debug/cloud_probe")
async def api_debug_cloud_probe():
    """Speculative probe of multiple cloud API endpoints to find data we
    don't currently parse — per-battery state, expansion-pack metadata,
    etc. Returns raw responses; the user can scan for useful keys."""
    rpc = getattr(state.client, "_rpc", None)
    if rpc is None:
        return {"error": "bridge not available", "results": {}}
    try:
        result = await rpc("cloud_probe")
    except Exception as e:
        return {"error": str(e), "results": {}}
    return result


@app.get("/api/debug/raw_props")
async def api_debug_raw_props(device_sn: str | None = None):
    """Diagnostic dump of the raw cloud properties dict for a device.
    Used to identify property keys we don't currently parse — extension-
    battery state, per-PV-port solar, etc. Goes through the bridge RPC."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"error": "no device", "props": {}}
    rpc = getattr(state.client, "_rpc", None)
    if rpc is None:
        return {"error": "bridge not available", "props": {}}
    try:
        result = await rpc("get_raw_props", device_sn=device_sn)
    except Exception as e:
        return {"error": str(e), "props": {}}
    return {"device_sn": device_sn, "props": (result or {}).get("props", {})}


@app.get("/api/devices/battery_packs")
async def api_devices_battery_packs(device_sn: str | None = None,
                                    fresh: bool = False):
    """Per-expansion-battery state. Defaults to the poll-loop cache (refreshed
    every BATTERY_PACK_REFRESH_S). Pass fresh=true to force a live RPC fetch
    — useful for a manual refresh button in the UI."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    active_sn = state.device.device_sn if state.device else None
    cached_packs = state.battery_packs_by_sn.get(device_sn or "", [])
    last_ts = state.last_packs_ts_by_sn.get(device_sn or "", 0.0)
    diag = {
        "active_sn": active_sn,
        "device_sn": device_sn,
        "cached_count": len(cached_packs),
        "last_packs_ts": last_ts,
        "backend": state.backend,
    }
    if not device_sn:
        return {"error": "no device", "packs": [], "_diag": diag}
    # Only return live main_soc_pct for the *active* device — that's the
    # one whose battery_percent is in state.last_status.
    main_pct = (state.last_status or {}).get("battery_percent") if device_sn == active_sn else None
    if not fresh and cached_packs:
        return {"device_sn": device_sn,
                "packs": cached_packs,
                "main_soc_pct": main_pct,
                "fetched_at": last_ts,
                "cached": True,
                "_diag": diag}
    # No cache for this device. If we've already learned (via a prior
    # successful fetch with empty packs) that this device has no packs,
    # short-circuit so the UI hides the card without another RPC.
    if not fresh and device_sn in state.battery_packs_by_sn and not cached_packs:
        return {"device_sn": device_sn,
                "packs": [],
                "main_soc_pct": main_pct,
                "fetched_at": last_ts,
                "cached": True,
                "no_packs": True,
                "_diag": diag}
    rpc = getattr(state.client, "_rpc", None)
    if rpc is None:
        return {"error": "bridge not available (backend=" + state.backend + ")",
                "packs": [], "_diag": diag}
    try:
        result = await rpc("get_battery_packs", device_sn=device_sn)
    except Exception as e:
        log.warning("battery_packs API RPC failed: %s", e)
        return {"error": f"rpc failed: {e}", "packs": [], "_diag": diag}
    packs = (result or {}).get("packs", [])
    rpc_err = (result or {}).get("error")
    if rpc_err:
        log.warning("battery_packs API RPC returned error: %s", rpc_err)
    # Cache the result. The helper distinguishes transient empty
    # (cloud blip) from genuine empty (single-unit device) by
    # consulting the DB — see _record_packs_or_keep_cache.
    if not rpc_err:
        _record_packs_or_keep_cache(device_sn, packs, time.time())
        if packs:
            try:
                state.energy.record_battery_packs(device_sn, packs)
            except Exception as e:
                log.debug("record_battery_packs failed: %s", e)
    return {"device_sn": device_sn,
            "packs": packs,
            "main_soc_pct": main_pct,
            "fetched_at": time.time(),
            "cached": False,
            "error": rpc_err,
            "_diag": diag}


@app.get("/api/location")
async def api_location_get():
    """Return the stored device location, if any.

    Lazily backfills the human-readable `label` on records that were
    saved via geolocation or raw coords (where the user never typed a
    city name). One reverse-geocode call per location update — the
    label gets persisted, so subsequent GETs return immediately."""
    loc = device_location.get()
    if not loc:
        return {"latitude": None, "longitude": None}
    if not loc.get("label") and loc.get("latitude") is not None:
        try:
            label = await weather_client.reverse_geocode(
                loc["latitude"], loc["longitude"],
            )
            if label and device_location.set_label(label):
                loc["label"] = label
        except Exception as e:
            log.debug("location label backfill failed: %s", e)
    return loc


@app.get("/api/location/geocode")
async def api_location_geocode(q: str = "", count: int = 5):
    """Free-text city/place lookup for the manual-location override UI.
    Proxies Open-Meteo's free geocoding API (no key required) so the
    browser doesn't have to know the upstream URL or hold a CORS
    relationship with it.

    Returns {results: [{name, admin1, country, latitude, longitude,
    timezone}, ...]}. Empty list on miss or transient network failure
    — callers should treat "no results" as a search miss, not a hard
    error.
    """
    return await weather_client.geocode(q, count=count)


@app.post("/api/location")
async def api_location_set(req: Request):
    """Persist the device's latitude + longitude. Called by the browser
       after the user grants the geolocation prompt on the Forecast tab."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON body")
    record = device_location.set(
        body.get("latitude"),
        body.get("longitude"),
        label=body.get("label"),
    )
    if record is None:
        raise HTTPException(status_code=400,
                            detail="latitude/longitude out of range")
    # Bust the weather cache so the next forecast pulls for the new coords.
    weather_client.clear_cache()
    return record


@app.get("/api/auth/status")
async def api_auth_status():
    """Tell the UI whether the bridge has cloud credentials, and the cloud state.
       This drives the login screen."""
    auth = getattr(state.client, "auth_status", None)
    if not auth:
        # backends like 'mock' or 'native' don't talk to a bridge
        return {
            "has_credentials": True,        # not applicable -> don't show login
            "cloud_state": "n/a",
            "backend": state.backend,
        }
    try:
        info = await auth()
    except Exception as e:
        # bridge unreachable -> show login as a safe default? No — surface error,
        # let UI keep retrying. Return has_credentials=true so we don't trap user
        # behind a login modal during a transient bridge outage.
        return {
            "has_credentials": True,
            "cloud_state": "bridge-unreachable",
            "error": str(e),
            "backend": state.backend,
        }
    info["backend"] = state.backend
    return info


@app.post("/api/auth/credentials")
async def api_set_credentials(body: dict):
    """Validate + persist Jackery cloud credentials. Bridge writes them to keychain
       and restarts the cloud poller."""
    email = (body or {}).get("email", "").strip()
    password = (body or {}).get("password", "")
    region = ((body or {}).get("region") or "US").strip().upper() or "US"
    if not email or not password:
        raise HTTPException(400, "email and password are required")
    setter = getattr(state.client, "set_credentials", None)
    if not setter:
        raise HTTPException(501, "This backend does not support setting credentials")
    try:
        result = await setter(email, password, region)
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    # Kick a fresh connect so connection state updates fast
    asyncio.create_task(connect_device())
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.post("/api/auth/forget")
async def api_clear_credentials():
    """Wipe stored Jackery cloud credentials. Bridge stops the cloud poller and
       returns to needs-credentials state. UI will show the sign-in screen again."""
    clearer = getattr(state.client, "clear_credentials", None)
    if not clearer:
        raise HTTPException(501, "This backend does not support clearing credentials")
    try:
        result = await clearer()
    except DeviceClientError as e:
        # most common: env vars are pinning the creds
        raise HTTPException(400, str(e)) from e
    # Clear cached telemetry so the UI immediately reflects logged-out state
    state.device = None
    state.last_status = None
    state.last_update_ts = None
    await broadcast_status("status")
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


async def _evaluate_automations_now() -> list[dict]:
    """Run an immediate evaluation pass of all automation rules."""
    try:
        tz_off = int(device_location.get_tz_offset() or 0)
        soc_by_sn, online_by_sn, active_sn = _build_automation_soc_maps()
        daikin_devs = state.daikin.get_cached_devices() if getattr(state, "daikin", None) else []
        fired = await state.automation.evaluate(
            soc_by_sn,
            active_sn=active_sn,
            tz_offset=tz_off,
            online_by_sn=online_by_sn,
            airthings_devices=_get_enriched_airthings_devices(),
            hilo_challenges=state.hilo.get_cached_challenges(),
            outdoor_temps=_build_outdoor_temps_map(),
            daikin_devices=daikin_devs,
            occupancy_by_loc=_build_occupancy_map(),
        )
        for rule in fired:
            host = rule.get("kasa_host")
            if host:
                try:
                    await _kasa_update_probe_and_notify(
                        host,
                        success=True,
                        is_on=(rule.get("action") in ("on", "true", "enable", "1", 1, True)),
                    )
                except Exception as ke:
                    log.debug("kasa update probe notify failed for %s: %s", host, ke)
            await broadcast({
                "type": "automation_fired",
                "data": {
                    "id": rule.get("id"),
                    "name": rule.get("name"),
                    "action": rule.get("action"),
                    "action_type": rule.get("action_type") or ("jackery_setting" if rule.get("setting") else "kasa"),
                    "setting": rule.get("setting"),
                    "kasa_alias": rule.get("kasa_alias"),
                    "kasa_host": rule.get("kasa_host"),
                    "wemo_alias": rule.get("wemo_alias"),
                    "wemo_host": rule.get("wemo_host"),
                    "sinope_location_id": rule.get("sinope_location_id"),
                    "sinope_location_name": rule.get("sinope_location_name"),
                    "jackery_device_sn": rule.get("jackery_device_sn"),
                    "jackery_device_name": rule.get("jackery_device_name"),
                    "last_fired": rule.get("last_fired"),
                },
            })
        return fired
    except Exception as e:
        log.warning("Immediate automation evaluation failed: %s", e)
        return []


@app.get("/api/automation/rules")
def api_automation_list():
    return {"rules": state.automation.list_rules()}


@app.post("/api/automation/rules")
async def api_automation_upsert(body: dict):
    try:
        rule = state.automation.upsert(body or {})
    except AutomationError as e:
        raise HTTPException(400, str(e)) from e
    asyncio.create_task(_evaluate_automations_now())
    return {"ok": True, "rule": rule}


@app.post("/api/automation/presets/peak_events")
async def api_automation_create_peak_presets():
    """Create or update standard Hilo / Hydro-Québec Flex D peak event automation rules."""
    # Resolve Kasa plug used for Jackery charging (fallback to 192.168.86.58 Salle mécanique)
    kasa_host = "192.168.86.58"
    kasa_alias = "Salle mécanique"
    for r in state.automation.list_rules():
        if r.get("action_type", "kasa") == "kasa" and r.get("kasa_host"):
            kasa_host = str(r["kasa_host"])
            kasa_alias = str(r.get("kasa_alias") or kasa_host)
            break

    presets = [
        {
            "id": "peak_daikin_fan_off",
            "name": "Pointe (Pendant) — Brassage d'air Daikin arrêté",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
            "action_type": "daikin_fan",
            "daikin_device_id": "all",
            "daikin_device_name": "Tous les thermostats Daikin",
            "daikin_fan_mode": "off",
            "daikin_duration_min": 0,
            "daikin_fan_speed": 0,
            "action": "off",
        },
        {
            "id": "peak_daikin_preheat_plus2",
            "name": "Pointe (Préchauffage) — Température Daikin +2 °C",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "preheat"}],
            "action_type": "daikin_temp",
            "daikin_device_id": "all",
            "daikin_device_name": "Tous les thermostats Daikin",
            "daikin_temp_mode": "offset",
            "daikin_temp_delta": 2.0,
            "action": "on",
        },
        {
            "id": "peak_daikin_active_minus4",
            "name": "Pointe (Pendant) — Température Daikin -4 °C",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
            "action_type": "daikin_temp",
            "daikin_device_id": "all",
            "daikin_device_name": "Tous les thermostats Daikin",
            "daikin_temp_mode": "offset",
            "daikin_temp_delta": -4.0,
            "action": "on",
        },
        {
            "id": "peak_daikin_recovery_restore",
            "name": "Pointe (Fin) — Rétablir la température Daikin",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "recovery"}],
            "action_type": "daikin_temp",
            "daikin_device_id": "all",
            "daikin_device_name": "Tous les thermostats Daikin",
            "daikin_temp_mode": "restore",
            "action": "off",
        },
        {
            "id": "peak_midea_off",
            "name": "Pointe (Pendant) — Déshumidificateurs arrêtés",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
            "action_type": "midea_dehumidifier",
            "midea_device_id": "all",
            "midea_device_name": "Tous les déshumidificateurs Danby",
            "action": "off",
        },
        {
            "id": "peak_midea_restore",
            "name": "Pointe (Fin) — Rétablir les déshumidificateurs",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "recovery"}],
            "action_type": "midea_dehumidifier",
            "midea_device_id": "all",
            "midea_device_name": "Tous les déshumidificateurs Danby",
            "action": "restore",
        },
        {
            "id": "peak_kasa_jackery_off",
            "name": "Pointe (Pendant) — Prise Kasa Jackery éteinte",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
            "action_type": "kasa",
            "kasa_host": kasa_host,
            "kasa_alias": kasa_alias,
            "action": "off",
        },
        {
            "id": "peak_jackery_85_during_peak",
            "name": "Pointe (Pendant) — Batteries Jackery limitées à 85 %",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
            "action_type": "jackery_setting",
            "setting": "battery_saving",
            "action": "on",
            "jackery_device_sn": "all",
            "jackery_device_name": "Toutes les batteries Jackery",
        },
        {
            "id": "peak_jackery_100_scheduled",
            "name": "Pointe programmée — Batteries Jackery à 100 %",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "scheduled"}],
            "action_type": "jackery_setting",
            "setting": "battery_saving",
            "action": "off",
            "jackery_device_sn": "all",
            "jackery_device_name": "Toutes les batteries Jackery",
        },
        {
            "id": "peak_jackery_85_normal",
            "name": "Hors pointe programmée — Batteries Jackery à 85 %",
            "enabled": True,
            "conditions": [{"type": "peak_event", "operator": "=", "value": "none"}],
            "action_type": "jackery_setting",
            "setting": "battery_saving",
            "action": "on",
            "jackery_device_sn": "all",
            "jackery_device_name": "Toutes les batteries Jackery",
        },
    ]

    created_rules = []
    for p in presets:
        created_rules.append(state.automation.upsert(p))

    # Also ensure Daikin per-device circulation rules include a top-priority rule
    # that stops circulation (0 min/h) during active peak events so fallback doesn't override it.
    try:
        all_daikin_rules = daikin_rules.load_all()
        target_daikin_ids = set(all_daikin_rules.keys())
        for d in state.daikin.get_cached_devices():
            did = str(d.get("id") or "").removeprefix("daikin_")
            if did:
                target_daikin_ids.add(did)
        for did in target_daikin_ids:
            cfg = daikin_rules.get_rules(did)
            existing_list = cfg.get("rules") or []
            has_peak_rule = any(
                r.get("id") == "rule_peak_fan_off"
                or (r.get("conditions") or {}).get("peak_event") == "active"
                for r in existing_list
            )
            if not has_peak_rule:
                peak_circ_rule = {
                    "id": "rule_peak_fan_off",
                    "name": "Événement de pointe (Brassage arrêté)",
                    "enabled": True,
                    "conditions": {"peak_event": "active"},
                    "action": {
                        "duration_min": 0,
                        "fan_circulate": 0,
                        "fan_circulate_duration": 0,
                        "fan_circulate_speed": 0,
                        "fan_circulate_start": "00:00",
                        "fan_circulate_stop": "23:45",
                    },
                }
                cfg["rules"] = [peak_circ_rule, *existing_list]
                daikin_rules.set_rules(did, cfg)
    except Exception as e:
        log.warning("Failed adding peak_event circulation rule to daikin_rules: %s", e)

    asyncio.create_task(_evaluate_automations_now())
    return {"ok": True, "created_count": len(created_rules), "rules": state.automation.list_rules()}


@app.post("/api/automation/presets/sinope_outdoor_maison")
async def api_automation_create_sinope_outdoor_presets():
    """Create or update outdoor temperature hysteresis rules for Sinopé at Maison only (Chalet excluded):
    - Outdoor temp >= 10 °C -> Sinopé Maison set to Away ('away')
    - Outdoor temp < 5 °C  -> Sinopé Maison set to Home ('home')
    Provides a 5 °C hysteresis band [5 °C, 10 °C).
    """
    presets = [
        {
            "id": "sinope_maison_away_10c",
            "name": "Douceur extérieure (≥ 10 °C) — Sinopé Maison en mode Absent",
            "enabled": True,
            "conditions": [
                {
                    "type": "outdoor_temp",
                    "operator": ">=",
                    "value": 10.0,
                    "location_id": "maison",
                }
            ],
            "action_type": "sinope_mode",
            "sinope_location_id": "maison",
            "sinope_location_name": "Maison",
            "action": "away",
        },
        {
            "id": "sinope_maison_home_5c",
            "name": "Froid extérieur (< 5 °C) — Sinopé Maison en mode Présent",
            "enabled": True,
            "conditions": [
                {
                    "type": "outdoor_temp",
                    "operator": "<",
                    "value": 5.0,
                    "location_id": "maison",
                }
            ],
            "action_type": "sinope_mode",
            "sinope_location_id": "maison",
            "sinope_location_name": "Maison",
            "action": "home",
        },
    ]
    created_rules = [state.automation.upsert(p) for p in presets]
    asyncio.create_task(_evaluate_automations_now())
    return {"ok": True, "created_count": len(created_rules), "rules": state.automation.list_rules()}


@app.delete("/api/automation/rules/{rule_id}")
def api_automation_delete(rule_id: str):
    deleted = state.automation.delete(rule_id)
    return {"ok": True, "deleted": deleted}


@app.get("/api/automation/rules/{rule_id}/history")
def api_automation_rule_history(rule_id: str, days: int = 30):
    """Persistent firing log for one rule over the last N days, plus
    paired ON/OFF intervals for the rule's target Kasa plug.

    Returns:
      - `firings`: every successful edge-triggered fire, newest first.
      - `intervals`: ON-time intervals built by walking ALL firings on
        the same kasa_host (so an ON from rule-X paired with an OFF
        from rule-Y still counts as one interval — what the user
        actually experienced on the plug).
      - `total_on_seconds`: sum of interval durations in the window.
    """
    days = max(1, min(int(days), 365))
    firings = state.energy.list_automation_firings(
        rule_id=rule_id, days=days, limit=2000,
    )
    # Find the rule's current Kasa host so we can pair intervals across
    # complementary rules. If the rule has been deleted, fall back to
    # the host recorded on the most recent firing.
    rule = next((r for r in state.automation.list_rules()
                 if r.get("id") == rule_id), None)
    if rule and rule.get("action_type") == "wemo" and rule.get("wemo_host"):
        kasa_host = f"wemo:{rule['wemo_host']}"
    else:
        kasa_host = (rule or {}).get("kasa_host")
    if not kasa_host and firings:
        kasa_host = firings[0]["kasa_host"]
    intervals = (state.energy.automation_on_intervals(kasa_host, days=days)
                 if kasa_host else [])
    total_on = sum(i["duration_s"] for i in intervals)
    return {
        "rule_id": rule_id,
        "rule_exists": rule is not None,
        "kasa_host": kasa_host,
        "days": days,
        "firings": firings,
        "intervals": intervals,
        "total_on_seconds": total_on,
    }


@app.get("/api/kasa/credentials")
def api_kasa_creds_status():
    """Tell the UI whether Kasa cloud credentials are saved (without
       returning the password). Used to decide whether to show the
       "credentials needed" banner on newer-device test failures."""
    creds = kasa_creds.load()
    return {
        "has_credentials": creds is not None,
        "email": creds.get("email") if creds else None,
    }


@app.post("/api/kasa/credentials")
def api_kasa_creds_save(body: dict):
    """Persist Kasa cloud-account email + password (encrypted at rest).
       Required for newer Kasa SMART devices (KP125M, EP25, KP405, etc.)."""
    email = ((body or {}).get("email") or "").strip()
    password = ((body or {}).get("password") or "")
    if not email or not password:
        raise HTTPException(400, "email and password are required")
    if not kasa_creds.save(email, password):
        raise HTTPException(500, "failed to save credentials")
    asyncio.create_task(api_kasa_poll())
    return {"ok": True, "email": email}


@app.delete("/api/kasa/credentials")
def api_kasa_creds_clear():
    kasa_creds.clear()
    return {"ok": True}


# ---------- Sinopé & Locations endpoints ----------

@app.get("/api/locations")
def api_locations_list():
    return {"locations": locations.list_locations()}


@app.post("/api/locations")
async def api_locations_save(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    locs = body.get("locations") if isinstance(body, dict) else body
    if not isinstance(locs, list):
        raise HTTPException(400, "locations must be a list")
    ok = locations.save_locations(locs)
    return {"ok": ok, "locations": locations.list_locations()}


@app.post("/api/locations/assign_jackery")
async def api_locations_assign_jackery(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    sn = (body.get("device_sn") or "").strip()
    loc_id = (body.get("location_id") or "").strip()
    if not sn or not loc_id:
        raise HTTPException(400, "device_sn and location_id required")
    ok = locations.assign_jackery_to_location(sn, loc_id)
    return {"ok": ok, "locations": locations.list_locations()}


async def _apply_location_occupancy_mode(
    location_id: str,
    mode: str,
    *,
    system: str = "sinope",
    away_setpoint_c: float | None = None,
    strict_cloud: bool = False,
) -> dict[str, Any]:
    """Apply Home ('home') or Away ('away') occupancy mode to 'sinope', 'daikin', or 'both' for a single location."""
    loc = locations.get_location(location_id)
    if not loc:
        raise ValueError(f"Location '{location_id}' not found")

    if away_setpoint_c is not None:
        away_sp = max(5.0, min(30.0, round(float(away_setpoint_c) * 2.0) / 2.0))
    else:
        away_sp = float(loc.get("away_setpoint_c") or (12.0 if loc["id"] == "chalet" else 16.0))

    default_home_sp = float(loc.get("home_setpoint_c") or (20.5 if loc["id"] == "chalet" else 21.0))
    saved_map: dict[str, float] = dict(loc.get("saved_home_setpoints") or {})
    saved_daikin: dict[str, Any] = dict(loc.get("saved_daikin_home") or {})

    updated_devices: list[dict[str, Any]] = []
    errors: list[str] = []
    neviweb_synced = False
    cloud_err: Exception | None = None

    # 1. Handle Sinopé / Neviweb occupancy mode
    if system in ("sinope", "both"):
        if sinope_creds.has_credentials():
            try:
                await state.sinope.set_location_mode(location_id, mode)
                neviweb_synced = True
            except Exception as e:
                cloud_err = e
                log.warning("Neviweb native location mode call failed for %s (%s): %s", location_id, mode, e)

        loc_devs = state.sinope.get_cached_devices(location_id)
        thermostats = [d for d in loc_devs if d.get("device_type") == "thermostat"]

        if not neviweb_synced:
            if strict_cloud and sinope_creds.has_credentials() and cloud_err is not None and not thermostats:
                raise RuntimeError(f"Neviweb location mode failed for {location_id}: {cloud_err}") from cloud_err
            # Fallback or mock/offline mode: adjust individual Sinopé thermostat setpoints directly
            if mode == "away":
                for d in thermostats:
                    did = str(d.get("id"))
                    cur_sp = d.get("setpoint_c")
                    if cur_sp is not None and float(cur_sp) > away_sp:
                        saved_map[did] = float(cur_sp)
                for d in thermostats:
                    did = str(d.get("id"))
                    try:
                        res = await state.sinope.set_thermostat_setpoint(did, away_sp)
                        if res.get("device"):
                            updated_devices.append(res["device"])
                    except Exception as e:
                        log.warning("Failed setting Away setpoint on Sinopé %s: %s", did, e)
                        errors.append(f"{d.get('name', did)}: {e}")
            else:
                for d in thermostats:
                    did = str(d.get("id"))
                    target_sp = saved_map.get(did, default_home_sp)
                    try:
                        res = await state.sinope.set_thermostat_setpoint(did, target_sp)
                        if res.get("device"):
                            updated_devices.append(res["device"])
                    except Exception as e:
                        log.warning("Failed restoring Home setpoint on Sinopé %s: %s", did, e)
                        errors.append(f"{d.get('name', did)}: {e}")
            if strict_cloud and sinope_creds.has_credentials() and not updated_devices and (errors or cloud_err):
                raise RuntimeError(f"Sinopé mode update failed for {location_id}: {errors[0] if errors else cloud_err}")
        else:
            # Neviweb updated all devices in this location natively; refresh attributes for this location
            updated_devices.extend(thermostats)
            asyncio.create_task(state.sinope.poll_all_devices(force=True))

    # 2. Handle Daikin Heat Pump occupancy mode independently
    if system in ("daikin", "both"):
        daikin_devs = state.daikin.get_cached_devices(location_id)
        daikin_away_heat = float(loc.get("daikin_away_heat_setpoint_c") or (14.0 if loc["id"] == "chalet" else 16.0))
        daikin_away_cool = float(loc.get("daikin_away_cool_setpoint_c") or 25.0)
        for d in daikin_devs:
            did = str(d.get("id"))
            if not did:
                continue
            try:
                if mode == "away":
                    saved_daikin[did] = {
                        "mode": int(d.get("mode") if d.get("mode") is not None else 3),
                        "heat_setpoint_c": float(d.get("heat_setpoint_c") or 20.0),
                        "cool_setpoint_c": float(d.get("cool_setpoint_c") or 23.0),
                        "schedule_enabled": bool(d.get("schedule_enabled")),
                    }
                    await state.daikin.set_away(
                        device_id=did,
                        away=True,
                        heat_setpoint=daikin_away_heat,
                        cool_setpoint=daikin_away_cool,
                        saved_state=saved_daikin[did],
                    )
                    updated_devices.append(d)
                else:
                    prev = saved_daikin.get(did) or {}
                    await state.daikin.set_away(
                        device_id=did,
                        away=False,
                        saved_state=prev,
                    )
                    updated_devices.append(d)
            except Exception as e:
                log.warning("Failed setting Daikin mode (%s) on %s: %s", mode, did, e)
                errors.append(f"Daikin {d.get('name', did)}: {e}")

    updated_loc = locations.set_occupancy_mode(
        location_id,
        mode,
        system=system,
        away_setpoint_c=away_sp,
        saved_home_setpoints=saved_map,
        saved_daikin_home=saved_daikin,
    )
    asyncio.create_task(_evaluate_automations_now())
    schedule_broadcast_status("telemetry")
    return {
        "ok": True,
        "system": system,
        "mode": mode,
        "neviweb_synced": neviweb_synced,
        "location": updated_loc,
        "locations": locations.list_locations(),
        "updated_count": len(updated_devices),
        "errors": errors,
    }


@app.post("/api/locations/{location_id}/mode")
async def api_locations_set_mode(location_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "expected JSON object")
    mode = (body.get("mode") or "").strip().lower()
    if mode not in ("home", "away"):
        raise HTTPException(400, "mode must be 'home' or 'away'")

    # 'system' can be 'sinope' (default), 'daikin', or 'both'
    system = (body.get("system") or "sinope").strip().lower()
    if system not in ("sinope", "daikin", "both"):
        raise HTTPException(400, "system must be 'sinope', 'daikin', or 'both'")

    loc = locations.get_location(location_id)
    if not loc:
        raise HTTPException(404, f"Location '{location_id}' not found")

    away_sp = body.get("away_setpoint_c")
    if away_sp is not None:
        try:
            away_sp = max(5.0, min(30.0, round(float(away_sp) * 2.0) / 2.0))
        except (TypeError, ValueError):
            raise HTTPException(400, "invalid away_setpoint_c")

    return await _apply_location_occupancy_mode(
        location_id,
        mode,
        system=system,
        away_setpoint_c=away_sp,
        strict_cloud=False,
    )


@app.get("/api/sinope/credentials")
def api_sinope_creds_get():
    saved = sinope_creds.has_credentials()
    creds = sinope_creds.load() if saved else None
    return {"saved": saved, "email": creds.get("email") if creds else None}


@app.post("/api/sinope/credentials")
async def api_sinope_creds_save(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    email = ((body or {}).get("email") or "").strip()
    password = ((body or {}).get("password") or "")
    if not email or not password:
        raise HTTPException(400, "email and password required")
    test_res = await state.sinope.test_credentials(email, password)
    if not test_res.get("ok"):
        raise HTTPException(400, test_res.get("error") or "Authentication failed")
    ok = sinope_creds.save(email, password)
    if not ok:
        raise HTTPException(500, "Failed to save credentials")
    asyncio.create_task(state.sinope.poll_all_devices(force=True))
    return {"ok": True, "email": email, "locations": test_res.get("locations", [])}


@app.delete("/api/sinope/credentials")
async def api_sinope_creds_delete():
    await state.sinope.logout()
    sinope_creds.clear()
    state.sinope._cached_telemetry.clear()
    return {"ok": True}


@app.get("/api/sinope/devices")
def api_sinope_devices(location_id: str | None = None):
    return {"devices": _enrich_sinope_devices(state.sinope.get_cached_devices(location_id))}


@app.put("/api/sinope/device/{device_id}/setpoint")
@app.post("/api/sinope/device/{device_id}/setpoint")
async def api_sinope_set_setpoint(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict) or "setpoint_c" not in body:
        raise HTTPException(400, "setpoint_c required")
    try:
        sp = float(body["setpoint_c"])
    except (TypeError, ValueError):
        raise HTTPException(400, "setpoint_c must be a number")
    try:
        res = await state.sinope.set_thermostat_setpoint(device_id, sp)
        dev = res.get("device")
        if dev:
            now = time.time()
            power_w = dev.get("power_w") or 0.0
            temp_c = dev.get("room_temp_c")
            heat_pct = dev.get("heat_level_pct")
            setpoint = dev.get("setpoint_c")
            load_w = dev.get("load_watt")
            sinope_st = json.dumps({
                "duty_pct": heat_pct,
                "setpoint_c": setpoint,
                "setpoint_mode": dev.get("setpoint_mode"),
                "load_watt": load_w,
                "room_temp_c": temp_c,
            })
            state.energy.record_thermostat(
                device_sn=dev["device_sn"],
                ts=now,
                power_w=power_w,
                temp_c=temp_c,
                outdoor_temp_c=setpoint,
                equipment_status=heat_pct,
                state_json=sinope_st,
            )
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed to update Sinopé setpoint for %s: %s", device_id, e)
        raise HTTPException(400, str(e))


@app.put("/api/sinope/device/{device_id}/mode")
@app.post("/api/sinope/device/{device_id}/mode")
async def api_sinope_set_mode(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict) or "mode" not in body:
        raise HTTPException(400, "mode required ('auto' or 'manual')")
    mode = str(body["mode"]).strip().lower()
    try:
        res = await state.sinope.set_thermostat_mode(device_id, mode)
        dev = res.get("device")
        if dev:
            now = time.time()
            power_w = dev.get("power_w") or 0.0
            temp_c = dev.get("room_temp_c")
            heat_pct = dev.get("heat_level_pct")
            setpoint = dev.get("setpoint_c")
            load_w = dev.get("load_watt")
            sinope_st = json.dumps({
                "duty_pct": heat_pct,
                "setpoint_c": setpoint,
                "setpoint_mode": dev.get("setpoint_mode"),
                "load_watt": load_w,
                "room_temp_c": temp_c,
            })
            state.energy.record_thermostat(
                device_sn=dev["device_sn"],
                ts=now,
                power_w=power_w,
                temp_c=temp_c,
                outdoor_temp_c=setpoint,
                equipment_status=heat_pct,
                state_json=sinope_st,
            )
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed to update Sinopé thermostat mode for %s: %s", device_id, e)
        raise HTTPException(400, str(e))


@app.put("/api/sinope/device/{device_id}/control")
@app.post("/api/sinope/device/{device_id}/control")
async def api_sinope_control_device(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict) or "is_on" not in body:
        raise HTTPException(400, "is_on (bool) required")
    try:
        res = await state.sinope.set_controller_state(device_id, bool(body["is_on"]))
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed to toggle Sinopé controller %s: %s", device_id, e)
        raise HTTPException(400, str(e))


@app.put("/api/sinope/device/{device_id}/valve")
@app.post("/api/sinope/device/{device_id}/valve")
async def api_sinope_valve_device(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict) or "is_closed" not in body:
        raise HTTPException(400, "is_closed (bool) required")
    try:
        res = await state.sinope.set_valve_state(device_id, bool(body["is_closed"]))
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed to set Sinopé valve %s: %s", device_id, e)
        raise HTTPException(400, str(e))


@app.post("/api/sinope/alert/acknowledge")
async def api_sinope_acknowledge_alert(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    device_id = body.get("device_id")
    if not device_id:
        raise HTTPException(400, "device_id is required")
    disconnect_date = body.get("disconnect_date")
    state.sinope.acknowledge_alert(device_id, disconnect_date)
    schedule_broadcast_status("telemetry")
    return {"ok": True, "device_id": str(device_id)}


@app.get("/api/sinope/custom-devices")
async def api_sinope_get_custom_devices():
    """Return all custom Sinopé device overrides (icons, load_types)."""
    return state.sinope.get_custom_device_configs()


@app.post("/api/sinope/device/{device_id}/custom")
@app.put("/api/sinope/device/{device_id}/custom")
async def api_sinope_set_custom_device(device_id: str, req: Request):
    """Set custom icon, load type, or alias for a Sinopé device."""
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    cfg = state.sinope.set_custom_device_config(device_id, body)
    schedule_broadcast_status("telemetry")
    return {"ok": True, "device_id": str(device_id), "config": cfg}


@app.post("/api/sinope/poll")
async def api_sinope_poll():
    devs = await state.sinope.poll_all_devices(force=True)
    if devs:
        now = time.time()
        for d in devs:
            state.energy.upsert_device(
                device_sn=d["device_sn"],
                name=d["name"],
                model_name=d.get("model"),
                brand="sinope",
                device_type=d.get("device_type", "load"),
                location_id=d.get("location_id"),
            )
            if d.get("is_water_heater") or d.get("device_type") == "controller":
                water_t = d.get("water_temperature_c")
                pwr_w = d.get("power_w") or 0.0
                state.energy.record_load(
                    device_sn=d["device_sn"],
                    ts=now,
                    power_w=pwr_w,
                    temp_c=water_t,
                )
                asyncio.create_task(sync_water_heater_consumption(d))
            elif d.get("device_type") == "thermostat":
                power_w = d.get("power_w") or 0.0
                temp_c = d.get("room_temp_c")
                heat_pct = d.get("heat_level_pct")
                setpoint = d.get("setpoint_c")
                load_w = d.get("load_watt")
                sinope_st = json.dumps({
                    "duty_pct": heat_pct,
                    "setpoint_c": setpoint,
                    "load_watt": load_w,
                    "room_temp_c": temp_c,
                })
                state.energy.record_thermostat(
                    device_sn=d["device_sn"],
                    ts=now,
                    power_w=power_w,
                    temp_c=temp_c,
                    outdoor_temp_c=setpoint,
                    equipment_status=heat_pct,
                    state_json=sinope_st,
                )
            else:
                power_w = d.get("power_w") or 0.0
                state.energy.record_load(
                    device_sn=d["device_sn"],
                    ts=now,
                    power_w=power_w,
                )
        await _evaluate_automations_now()
        schedule_broadcast_status("telemetry")
    return {"devices": _enrich_sinope_devices(devs)}


@app.post("/api/sinope/sync-consumption")
async def api_sinope_sync_consumption(device_sn: str | None = None):
    devs = state.sinope.get_cached_devices()
    synced = []
    for d in devs:
        if d.get("is_water_heater") or d.get("device_type") == "controller":
            if device_sn and d.get("device_sn") != device_sn:
                continue
            await sync_water_heater_consumption(d, initial=True)
            synced.append(d["device_sn"])
    return {"ok": True, "synced": synced}


@app.get("/api/sinope/history/location")
def api_sinope_location_history(location_id: str, hours: int = 24):
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)
    rows = state.energy.location_load_history(
        location_id=location_id, hours=hours, bucket_s=bucket_s, brand="sinope"
    )
    return {
        "location_id": location_id,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": rows,
    }


@app.get("/api/sinope/history/device")
def api_sinope_device_history(device_sn: str, hours: int = 24):
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)
    rows = state.energy.history(device_sn, hours=hours, bucket_s=bucket_s)
    return {
        "device_sn": device_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": [
            {
                "ts": r["ts"],
                "power_w": r.get("output_w", 0),
                "energy_wh": r.get("output_wh", 0),
                "metered_w": r.get("metered_w", 0),
                "metered_wh": r.get("metered_wh", 0),
                "temp_c": r.get("battery_temp_c"),
                "outdoor_temp_c": r.get("outdoor_temp_c"),
                "equipment_status": r.get("equipment_status"),
                "state_json": r.get("state_json"),
            }
            for r in rows
        ],
    }


# ---------- Daikin One Routes ----------
@app.get("/api/daikin/credentials")
def api_daikin_creds_get():
    saved = daikin_creds.has_credentials()
    creds = daikin_creds.load() if saved else None
    return {
        "saved": saved,
        "email": creds.get("email") if creds else None,
        "has_password": bool(creds and creds.get("password")),
        "has_integrator_token": bool(creds and creds.get("integrator_token")),
        "has_api_key": bool(creds and creds.get("api_key")),
        "active_backend": state.daikin.get_active_backend(),
    }


@app.post("/api/daikin/credentials")
async def api_daikin_creds_save(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    body = body or {}
    email = (body.get("email") or "").strip()
    password = (body.get("password") or "").strip()
    integrator_token = (body.get("integrator_token") or "").strip()
    api_key = (body.get("api_key") or "").strip()

    existing = daikin_creds.load() or {}
    final_email = email or existing.get("email") or ""
    final_password = password if password else existing.get("password")
    final_token = integrator_token if integrator_token else existing.get("integrator_token")
    final_key = api_key if api_key else existing.get("api_key")

    if not final_email:
        raise HTTPException(400, "Account email is required")
    if not final_password and (not final_token or not final_key):
        raise HTTPException(400, "Please provide Account Password (for Mobile API) or Integrator Token + API Key")

    test_res = await state.daikin.test_credentials(
        email=final_email,
        password=final_password,
        integrator_token=final_token,
        api_key=final_key,
    )
    if not test_res.get("ok"):
        err = test_res.get("mobile_error") or test_res.get("open_api_error") or "Authentication failed"
        raise HTTPException(400, err)

    ok = daikin_creds.save(
        email=final_email,
        integrator_token=final_token,
        api_key=final_key,
        password=final_password,
    )
    if not ok:
        raise HTTPException(500, "Failed to save credentials")
    asyncio.create_task(state.daikin.poll_all_devices(force=True))
    return {
        "ok": True,
        "email": final_email,
        "mobile_ok": test_res.get("mobile_ok", False),
        "open_api_ok": test_res.get("open_api_ok", False),
        "locations": test_res.get("locations", []),
        "device_count": test_res.get("device_count", 0),
        "active_backend": state.daikin.get_active_backend(),
    }


@app.delete("/api/daikin/credentials")
async def api_daikin_creds_delete():
    daikin_creds.clear()
    state.daikin._cached_devices.clear()
    state.daikin._access_token = None
    state.daikin._token_expires_at = 0.0
    state.daikin._mobile_access_token = None
    state.daikin._mobile_refresh_token = None
    state.daikin._mobile_token_expires_at = 0.0
    state.daikin._backend_in_use = "none"
    return {"ok": True}


@app.get("/api/daikin/devices")
def api_daikin_devices(location_id: str | None = None):
    return {"devices": _enrich_daikin_fan_runtime(state.daikin.get_cached_devices(location_id))}


@app.post("/api/daikin/poll")
async def api_daikin_poll():
    devs = await state.daikin.poll_all_devices(force=True)
    if devs:
        now = time.time()
        for d in devs:
            _record_daikin_device_sample(d, now)
            loc_id = d.get("location_id")
            if loc_id and d.get("geofencing_away") is not None:
                d_mode = "away" if d["geofencing_away"] else "home"
                locations.sync_daikin_location_mode(loc_id, d_mode)
        try:
            await daikin_rules.check_and_execute_rules(
                state.daikin,
                airthings_devices=_get_enriched_airthings_devices(),
                hilo_challenges=state.hilo.get_cached_challenges(),
            )
        except Exception as re:
            log.warning("daikin_rules check failed on manual poll: %s", re)
        await _evaluate_automations_now()
        schedule_broadcast_status("telemetry")
    return {"devices": _enrich_daikin_fan_runtime(state.daikin.get_cached_devices())}


@app.put("/api/daikin/device/{device_id}/msp")
async def api_daikin_set_msp(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "expected JSON object")
    mode = body.get("mode")
    heat_sp = body.get("heat_setpoint")
    cool_sp = body.get("cool_setpoint")
    if mode is None or heat_sp is None or cool_sp is None:
        raise HTTPException(400, "mode, heat_setpoint, and cool_setpoint required")
    try:
        res = await state.daikin.set_msp(
            device_id=device_id,
            mode=int(mode),
            heat_setpoint=float(heat_sp),
            cool_setpoint=float(cool_sp),
        )
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed to update Daikin setpoint: %s", e)
        raise HTTPException(400, str(e))


@app.put("/api/daikin/device/{device_id}/schedule")
async def api_daikin_set_schedule(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict) or "schedule_enabled" not in body:
        raise HTTPException(400, "schedule_enabled (bool) required")
    sched_en = bool(body["schedule_enabled"])
    try:
        res = await state.daikin.set_schedule(device_id, sched_en)
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed to update Daikin schedule: %s", e)
        raise HTTPException(400, str(e))


@app.put("/api/daikin/device/{device_id}/fan")
async def api_daikin_set_fan(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "expected JSON object")
    circulate = body.get("fan_circulate", 0)
    speed = body.get("fan_circulate_speed", 0)
    duration = body.get("fan_circulate_duration")
    duration_min = body.get("fan_circulate_duration_min")
    start_time = body.get("fan_circulate_start")
    stop_time = body.get("fan_circulate_stop")
    try:
        state.daikin.cancel_air_clean(device_id)
        res = await state.daikin.set_fan(
            device_id=device_id,
            fan_circulate=int(circulate),
            fan_circulate_speed=int(speed),
            fan_circulate_duration=int(duration) if duration is not None else None,
            fan_circulate_duration_min=int(duration_min) if duration_min is not None else None,
            fan_circulate_start=start_time,
            fan_circulate_stop=stop_time,
        )
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed to update Daikin fan: %s", e)
        raise HTTPException(400, str(e))


@app.get("/api/daikin/rules")
def api_daikin_get_all_rules():
    return daikin_rules.load_all()


@app.get("/api/daikin/device/{device_id}/rules")
def api_daikin_get_device_rules(device_id: str):
    clean_id = str(device_id).strip().removeprefix("daikin_")
    return daikin_rules.get_rules(clean_id)


@app.put("/api/daikin/device/{device_id}/rules")
async def api_daikin_set_device_rules(device_id: str, req: Request):
    clean_id = str(device_id).strip().removeprefix("daikin_")
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "expected JSON object")
    try:
        saved = daikin_rules.set_rules(clean_id, body)
        dev = next(
            (d for d in state.daikin.get_cached_devices() if str(d.get("id")) == clean_id),
            None,
        )
        eval_res = None
        if dev and saved.get("rules_enabled"):
            eval_res = await daikin_rules.evaluate_device_rules(
                state.daikin,
                dev,
                airthings_devices=_get_enriched_airthings_devices(),
                hilo_challenges=state.hilo.get_cached_challenges(),
            )
            saved = daikin_rules.get_rules(clean_id)
        schedule_broadcast_status("telemetry")
        return {**saved, "evaluation": eval_res}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.warning("Failed saving Daikin rules for %s: %s", clean_id, e)
        raise HTTPException(500, f"failed to save Daikin rules: {e}")


@app.post("/api/daikin/device/{device_id}/rules/evaluate")
async def api_daikin_evaluate_device_rules(device_id: str, req: Request):
    clean_id = str(device_id).strip().removeprefix("daikin_")
    force_apply = False
    if req.headers.get("content-length") and int(req.headers.get("content-length")) > 0:
        try:
            body = await req.json()
            if isinstance(body, dict):
                force_apply = bool(body.get("force", False))
        except Exception:
            pass
    dev = next(
        (d for d in state.daikin.get_cached_devices() if str(d.get("id")) == clean_id),
        None,
    )
    if not dev:
        raise HTTPException(404, "Daikin device not found in cache")
    try:
        res = await daikin_rules.evaluate_device_rules(
            state.daikin,
            dev,
            force_apply=force_apply,
            airthings_devices=_get_enriched_airthings_devices(),
            hilo_challenges=state.hilo.get_cached_challenges(),
        )
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed evaluating Daikin rules for %s: %s", clean_id, e)
        raise HTTPException(400, str(e))


@app.post("/api/daikin/device/{device_id}/away")
async def api_daikin_set_away(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "expected JSON object")
    away = bool(body.get("away", True))
    heat_sp = body.get("heat_setpoint")
    cool_sp = body.get("cool_setpoint")
    try:
        res = await state.daikin.set_away(
            device_id=device_id,
            away=away,
            heat_setpoint=float(heat_sp) if heat_sp is not None else None,
            cool_setpoint=float(cool_sp) if cool_sp is not None else None,
        )
        schedule_broadcast_status("telemetry")
        return res
    except Exception as e:
        log.warning("Failed to set Daikin away state for %s: %s", device_id, e)
        raise HTTPException(400, str(e))


@app.post("/api/daikin/device/{device_id}/air-clean")
async def api_daikin_start_air_clean(device_id: str, req: Request):
    duration_s = daikin_client.DEFAULT_AIRCLEAN_DURATION_S
    if req.headers.get("content-length") and int(req.headers.get("content-length")) > 0:
        try:
            body = await req.json()
            if isinstance(body, dict) and "duration_s" in body:
                duration_s = max(60, min(86400, int(body["duration_s"])))
        except Exception:
            pass
    try:
        res = await state.daikin.start_air_clean(device_id=device_id, duration_s=duration_s)
        schedule_broadcast_status("telemetry")
        return {"ok": True, "air_clean": res}
    except Exception as e:
        log.warning("Failed to start Daikin air clean for %s: %s", device_id, e)
        raise HTTPException(400, str(e))


@app.delete("/api/daikin/device/{device_id}/air-clean")
async def api_daikin_stop_air_clean(device_id: str):
    try:
        res = await state.daikin.stop_air_clean(device_id=device_id, revert_fan=True)
        schedule_broadcast_status("telemetry")
        return {"ok": True, "air_clean": res}
    except Exception as e:
        log.warning("Failed to stop Daikin air clean for %s: %s", device_id, e)
        raise HTTPException(400, str(e))


@app.get("/api/daikin/history/device")
def api_daikin_device_history(device_sn: str, hours: int = 24):
    clean_sn = str(device_sn or "").strip()
    if clean_sn and not clean_sn.startswith("daikin_"):
        clean_sn = f"daikin_{clean_sn}"
    hours = max(1, min(int(hours or 24), 24 * 90))
    bucket_s = max(60, (hours * 3600) // 120)
    rows = state.energy.daikin_history(clean_sn, hours=hours, bucket_s=bucket_s)

    # Also return co-located Airthings indoor humidity history if available at the same residence
    loc_id = None
    clean_id = clean_sn.removeprefix("daikin_")
    for d in state.daikin.get_cached_devices():
        if str(d.get("id")) == clean_id or d.get("device_sn") == clean_sn:
            loc_id = str(d.get("location_id") or "").strip().lower()
            break
    if not loc_id:
        for d in state.energy.list_devices():
            if d.get("device_sn") == clean_sn and d.get("location_id"):
                loc_id = str(d["location_id"]).strip().lower()
                break

    airthings_humidity = []
    if loc_id:
        at_devs = [
            d for d in state.energy.list_devices(loc_id)
            if str(d.get("brand") or "").lower() == "airthings"
            or str(d.get("device_sn") or "").startswith("airthings_")
        ]
        for atd in at_devs:
            at_sn = atd["device_sn"]
            at_pts = state.energy.airthings_history(at_sn, hours=hours, step_s=bucket_s)
            hum_pts = [
                {
                    "ts": p["ts"],
                    "humidity_pct": p["humidity_pct"],
                    "temp_c": p.get("temp_c"),
                }
                for p in at_pts
                if p.get("humidity_pct") is not None
            ]
            if hum_pts:
                airthings_humidity.append({
                    "device_sn": at_sn,
                    "name": atd.get("name") or "Airthings",
                    "history": hum_pts,
                })

    return {
        "device_sn": clean_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": rows,
        "airthings_humidity": airthings_humidity,
    }


# ---------- Hilo / Hydro-Québec Smart Meter Routes ----------
@app.get("/api/hilo/credentials")
def api_hilo_creds_get():
    all_creds = hilo_creds.load_all()
    configured = list(all_creds.keys())
    locations_status = {}
    for loc in locations.list_locations():
        loc_id = loc.get("id")
        if loc_id:
            c = all_creds.get(loc_id.lower())
            locations_status[loc_id] = {
                "saved": bool(c),
                "email": c.get("email") if c else None,
            }
    return {
        "saved": len(all_creds) > 0,
        "configured": configured,
        "locations": locations_status,
    }


@app.post("/api/hilo/credentials")
async def api_hilo_creds_save(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    location_id = ((body or {}).get("location_id") or "maison").strip().lower()
    email = ((body or {}).get("email") or "").strip()
    password = ((body or {}).get("password") or "").strip()
    if not email or not password:
        raise HTTPException(400, "email and password required")

    test_res = await state.hilo.test_credentials(location_id, email, password)
    if not test_res.get("ok"):
        raise HTTPException(400, test_res.get("error") or "Authentication failed")

    ok = hilo_creds.save(location_id, email, password)
    if not ok:
        raise HTTPException(500, "Failed to save credentials")

    asyncio.create_task(state.hilo.poll_location(location_id, force=True))
    return {
        "ok": True,
        "location_id": location_id,
        "email": email,
        "locations": test_res.get("locations", []),
        "meter_count": test_res.get("meter_count", 0),
    }


@app.delete("/api/hilo/credentials")
async def api_hilo_creds_delete(location_id: str | None = None):
    hilo_creds.clear(location_id)
    state.hilo._clear_session(location_id)
    if location_id:
        norm_id = location_id.strip().lower()
        state.hilo._cached_meters.pop(norm_id, None)
        state.hilo._cached_devices.pop(norm_id, None)
        state.hilo._cached_challenges.pop(norm_id, None)
        state.hilo._peak_event_windows.pop(norm_id, None)
        state.hilo._rate_plan_by_loc.pop(norm_id, None)
        for k in [key for key in state.hilo._historical_season_events if key[0] == norm_id]:
            state.hilo._historical_season_events.pop(k, None)
    else:
        state.hilo._cached_meters.clear()
        state.hilo._cached_devices.clear()
        state.hilo._cached_challenges.clear()
        state.hilo._peak_event_windows.clear()
        state.hilo._rate_plan_by_loc.clear()
        state.hilo._historical_season_events.clear()
    return {"ok": True}


@app.get("/api/hilo/devices")
def api_hilo_devices(location_id: str | None = None):
    return {
        "meters": _enrich_hilo_meters(state.hilo.get_cached_meters(location_id)),
        "devices": state.hilo.get_cached_devices(location_id),
        "challenges": _enrich_hilo_challenges(state.hilo.get_cached_challenges(location_id)),
    }


@app.post("/api/hilo/poll")
async def api_hilo_poll(location_id: str | None = None):
    if location_id:
        res = await state.hilo.poll_location(location_id, force=True)
        meters = res.get("meters", [])
        devices = res.get("devices", [])
        challenges = res.get("challenges", [])
    else:
        res = await state.hilo.poll_all_locations(force=True)
        meters = res.get("meters", [])
        devices = res.get("devices", [])
        challenges = res.get("challenges", [])

    if meters or devices:
        now = time.time()
        for m in meters:
            state.energy.upsert_device(
                device_sn=m["device_sn"],
                name=m.get("name"),
                model_name="Landis+Gyr Smart Meter",
                brand="hilo",
                device_type="meter",
                location_id=m.get("location_id"),
            )
            state.energy.record_load(
                device_sn=m["device_sn"],
                ts=now,
                power_w=m.get("power_w", 0.0),
            )
        for d in devices:
            state.energy.upsert_device(
                device_sn=d["device_sn"],
                name=d.get("name"),
                model_name=str(d.get("device_type", "device")).capitalize(),
                brand="hilo",
                device_type=d.get("device_type", "load"),
                location_id=d.get("location_id"),
            )
            if "power_w" in d:
                state.energy.record_load(
                    device_sn=d["device_sn"],
                    ts=now,
                    power_w=d.get("power_w", 0.0),
                    temp_c=d.get("temp_c"),
                )
    if daikin_creds.has_credentials():
        try:
            await daikin_rules.check_and_execute_rules(
                state.daikin,
                airthings_devices=_get_enriched_airthings_devices(),
                hilo_challenges=challenges or state.hilo.get_cached_challenges(),
            )
        except Exception as e:
            log.warning("daikin_rules check on hilo poll failed: %s", e)
    try:
        tz_off = int(device_location.get_tz_offset() or 0)
        soc_by_sn, online_by_sn, active_sn = _build_automation_soc_maps()
        await state.automation.evaluate(
            soc_by_sn,
            active_sn=active_sn,
            tz_offset=tz_off,
            online_by_sn=online_by_sn,
            airthings_devices=_get_enriched_airthings_devices(),
            hilo_challenges=challenges or state.hilo.get_cached_challenges(),
            outdoor_temps=_build_outdoor_temps_map(),
            daikin_devices=state.daikin.get_cached_devices() if getattr(state, "daikin", None) else [],
            occupancy_by_loc=_build_occupancy_map(),
        )
    except Exception as e:
        log.warning("automation evaluate on hilo poll failed: %s", e)
    if meters or devices or challenges:
        schedule_broadcast_status("telemetry")
    return {
        "meters": _enrich_hilo_meters(meters),
        "devices": devices,
        "challenges": _enrich_hilo_challenges(challenges),
    }


@app.get("/api/hilo/history/meter")
def api_hilo_meter_history(device_sn: str, hours: int = 24):
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)
    rows = state.energy.history(device_sn, hours=hours, bucket_s=bucket_s)
    return {
        "device_sn": device_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": [
            {
                "ts": r["ts"],
                "power_w": r.get("output_w", 0),
                "energy_wh": r.get("output_wh", 0),
            }
            for r in rows
        ],
    }


@app.get("/api/hilo/history/estimated")
def api_hilo_estimated_history(location_id: str = "chalet", hours: int = 24):
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)
    rows = state.energy.location_load_history(
        location_id=location_id, hours=hours, bucket_s=bucket_s, brand=None
    )
    return {
        "location_id": location_id,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": [
            {
                "ts": r["ts"],
                "power_w": r.get("total_w", 0),
                "energy_wh": r.get("total_wh", 0),
            }
            for r in rows
        ],
    }


# ---------- LG ThinQ Smart Appliances Routes ----------
@app.get("/api/thinq/credentials")
def api_thinq_creds_get():
    all_creds = thinq_creds.load_all()
    configured = list(all_creds.keys())
    locations_status = {}
    for loc in locations.list_locations():
        loc_id = loc.get("id")
        if loc_id:
            c = all_creds.get(loc_id.lower())
            masked = f"...{c['pat'][-6:]}" if (c and c.get("pat")) else None
            locations_status[loc_id] = {
                "saved": bool(c),
                "country": c.get("country", "CA") if c else "CA",
                "masked_token": masked,
            }
    return {
        "saved": len(all_creds) > 0,
        "configured": configured,
        "locations": locations_status,
    }


@app.post("/api/thinq/credentials")
async def api_thinq_creds_save(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    location_id = ((body or {}).get("location_id") or "maison").strip().lower()
    raw_token = ((body or {}).get("token") or (body or {}).get("pat") or "").strip()
    token = re.sub(r'^(?:PAT_TOKEN|token|pat)\s*=\s*', '', raw_token, flags=re.I).strip().strip('"\'')
    country = ((body or {}).get("country") or "CA").strip().upper()
    if not token:
        raise HTTPException(400, "Personal Access Token (PAT) required")

    test_res = await state.thinq.test_credentials(token, country)
    if not test_res.get("ok"):
        raise HTTPException(400, test_res.get("error") or "Authentication failed")

    ok = thinq_creds.save(location_id, token, country)
    if not ok:
        raise HTTPException(500, "Failed to save credentials")

    asyncio.create_task(state.thinq.poll_location(location_id, force=True))
    return {
        "ok": True,
        "location_id": location_id,
        "country": country,
        "device_count": test_res.get("device_count", 0),
    }


@app.delete("/api/thinq/credentials")
async def api_thinq_creds_delete(location_id: str | None = None):
    thinq_creds.clear(location_id)
    if location_id:
        norm_id = location_id.strip().lower()
        state.thinq._cached_devices.pop(norm_id, None)
    else:
        state.thinq._cached_devices.clear()
    return {"ok": True}


@app.get("/api/thinq/devices")
def api_thinq_devices(location_id: str | None = None):
    return {
        "devices": state.thinq.get_cached_devices(location_id),
    }


@app.post("/api/thinq/poll")
async def api_thinq_poll(location_id: str | None = None):
    if location_id:
        devs = await state.thinq.poll_location(location_id, force=True)
    else:
        devs = await state.thinq.poll_all_locations(force=True)

    if devs:
        now = time.time()
        for d in devs:
            state.energy.upsert_device(
                device_sn=d["device_sn"],
                name=d.get("name"),
                model_name=d.get("model_name") or d.get("model") or d.get("device_type"),
                brand="thinq",
                device_type=d.get("category", "appliance"),
                location_id=d.get("location_id"),
            )
            state.energy.record_thinq_appliance(
                device_sn=d["device_sn"],
                ts=now,
                norm_dev=d,
            )
        schedule_broadcast_status("telemetry")
    return {"devices": devs}


@app.get("/api/thinq/history/device")
def api_thinq_device_history(device_sn: str, hours: int = 24):
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)
    rows = state.energy.history(device_sn, hours=hours, bucket_s=bucket_s)
    return {
        "device_sn": device_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": [
            {
                "ts": r["ts"],
                "power_w": r.get("output_w", 0),
                "energy_wh": r.get("output_wh", 0),
                "equipment_status": r.get("equipment_status"),
                "temp_c": r.get("battery_temp_c"),
                "outdoor_temp_c": r.get("outdoor_temp_c"),
                "state_json": r.get("state_json"),
            }
            for r in rows
        ],
    }


@app.post("/api/thinq/device/{device_id}/control")
async def api_thinq_control(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    location_id = ((body or {}).get("location_id") or "maison").strip().lower()
    payload = (body or {}).get("payload")
    if not isinstance(payload, dict):
        raise HTTPException(400, "payload dict required")
    try:
        res = await state.thinq.control_device(location_id, device_id, payload)
        asyncio.create_task(state.thinq.poll_location(location_id, force=True))
        return res
    except thinq_client.ThinQConfigError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"ThinQ control failed: {e}")


# ---------- Midea / Danby Smart Dehumidifiers ----------
@app.get("/api/midea/credentials")
def api_midea_creds_get():
    all_creds = midea_creds.load_all()
    configured = {}
    for loc_id, c in all_creds.items():
        configured[loc_id] = {
            "configured": bool(c.get("email") and c.get("password")),
            "email": c.get("email") or "",
            "app_name": c.get("app_name") or "MSmartHome",
        }
    return {
        "has_credentials": midea_creds.has_credentials(),
        "configured_locations": midea_creds.configured_locations(),
        "locations": configured,
    }


@app.post("/api/midea/credentials")
async def api_midea_creds_post(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    location_id = str((body or {}).get("location_id") or "maison").strip().lower()
    email = str((body or {}).get("email") or "").strip()
    password = str((body or {}).get("password") or "")
    app_name = str((body or {}).get("app_name") or "MSmartHome").strip()

    if not email:
        raise HTTPException(400, "email is required")

    # If password is bullet placeholder or empty, reuse existing valid saved password
    if not password or password == "••••••••":
        existing = midea_creds.load(location_id)
        if existing and existing.get("password") and existing["password"] != "••••••••":
            password = existing["password"]
        else:
            raise HTTPException(400, "password is required")

    # Test authenticating with Midea Cloud before saving
    try:
        test_res = await state.midea.test_credentials(email, password, app_name)
    except Exception as e:
        log.warning("Midea credentials verification failed for %s: %s", location_id, e)
        raise HTTPException(400, f"Authentication failed: {e}")

    saved_app_name = test_res.get("app_name") or app_name
    ok = midea_creds.save(location_id, email, password, saved_app_name)
    if not ok:
        raise HTTPException(500, "failed to save credentials")

    # Invalidate old cloud instance & trigger poll immediately in background
    state.midea._cloud_instances.pop(location_id, None)
    asyncio.create_task(state.midea.poll_all_locations())
    return {
        "ok": True,
        "location_id": location_id,
        "app_name": saved_app_name,
        "device_count": test_res.get("device_count", 0),
    }


@app.delete("/api/midea/credentials")
async def api_midea_creds_delete(location_id: str | None = None):
    midea_creds.clear(location_id)
    if location_id:
        norm_id = location_id.strip().lower()
        state.midea._cloud_instances.pop(norm_id, None)
    else:
        state.midea._cloud_instances.clear()
        state.midea._cached_devices.clear()
    return {"ok": True}


@app.get("/api/midea/devices")
def api_midea_devices():
    return {
        "devices": state.midea.get_cached_devices(),
    }


@app.post("/api/midea/poll")
async def api_midea_poll():
    devs = await state.midea.poll_all_locations()
    if devs:
        for d in devs:
            state.energy.upsert_device(
                device_sn=d["device_sn"],
                name=d.get("name"),
                model_name=d.get("model"),
                brand="danby",
                device_type="dehumidifier",
                location_id=d.get("location_id"),
            )
        schedule_broadcast_status("telemetry")
    return {"devices": devs}


@app.post("/api/midea/device/{device_id}/control")
async def api_midea_control(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")

    kwargs = {}
    if "power" in body:
        kwargs["running"] = bool(body["power"])
    if "target_humidity" in body:
        kwargs["target_humidity"] = max(30, min(80, int(body["target_humidity"])))
    if "fan_speed" in body:
        kwargs["fan_speed"] = int(body["fan_speed"]) if str(body["fan_speed"]).isdigit() else body["fan_speed"]
    if "mode" in body:
        kwargs["mode"] = int(body["mode"]) if str(body["mode"]).isdigit() else body["mode"]

    if not kwargs:
        raise HTTPException(400, "at least one valid control parameter (power, target_humidity, fan_speed, mode) required")

    try:
        res = await state.midea.control_device(device_id, **kwargs)
        if isinstance(res, dict) and "power" in res:
            try:
                state.energy.record_dehumidifier(
                    device_sn=res.get("device_sn") or f"midea_{device_id}",
                    ts=time.time(),
                    current_humidity=float(res.get("current_humidity", 0) or 0),
                    target_humidity=float(res.get("target_humidity", 50) or 50),
                    operational_status=str(res.get("operational_status", "off")),
                    temp_c=float(res.get("current_temperature")) if res.get("current_temperature") else None,
                    fan_speed=int(res.get("fan_speed", 40) or 40),
                )
            except Exception as e:
                log.warning("failed to record dehumidifier sample on control: %s", e)
        schedule_broadcast_status("telemetry")
        return res
    except midea_client.MideaConfigError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(502, f"Midea control failed: {e}")


@app.post("/api/midea/device/{device_id}/location")
async def api_midea_set_location(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    location_id = str((body or {}).get("location_id") or "maison").strip().lower()
    state.midea.set_device_location(device_id, location_id)
    schedule_broadcast_status("telemetry")
    return {"ok": True, "device_id": device_id, "location_id": location_id}


@app.get("/api/midea/history/device")
def api_midea_device_history(device_sn: str, hours: int = 24):
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)
    rows = state.energy.history(device_sn, hours=hours, bucket_s=bucket_s)
    summary = state.energy.dehumidifier_runtime_summary(device_sn, hours=hours)
    return {
        "device_sn": device_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "summary": summary,
        "history": [
            {
                "ts": r["ts"],
                "current_humidity": r.get("battery_pct"),
                "target_humidity": r.get("battery_temp_c"),
                "temp_c": r.get("outdoor_temp_c"),
                "equipment_status": r.get("equipment_status"),
                "power_w": r.get("output_w", 0),
                "energy_wh": r.get("output_wh", 0),
            }
            for r in rows
        ],
    }


@app.get("/api/midea/schedules")
def api_midea_get_all_schedules():
    return midea_schedule.load_all()


@app.get("/api/midea/device/{device_id}/schedule")
def api_midea_get_schedule(device_id: str):
    clean_id = str(device_id).strip().removeprefix("midea_")
    return midea_schedule.get_schedule(clean_id)


@app.put("/api/midea/device/{device_id}/schedule")
async def api_midea_set_schedule(device_id: str, req: Request):
    clean_id = str(device_id).strip().removeprefix("midea_")
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "schedule dict required")
    try:
        saved = midea_schedule.set_schedule(clean_id, body)
        schedule_broadcast_status("telemetry")
        return saved
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"failed to save schedule: {e}")


# ---------- Tesla EV & Wall Connectors ----------
@app.get("/api/tesla/credentials")
def api_tesla_creds_get():
    creds = tesla_creds.load()
    ref_tok = creds.get("refresh_token") or ""
    acc_tok = creds.get("access_token") or ""
    masked_ref = f"...{ref_tok[-6:]}" if len(ref_tok) >= 6 else ("configured" if ref_tok else None)
    masked_acc = f"...{acc_tok[-6:]}" if len(acc_tok) >= 6 else ("configured" if acc_tok else None)
    return {
        "saved": bool(ref_tok or acc_tok or creds.get("maison_twc_ip")),
        "has_tesla_auth": bool(ref_tok or acc_tok),
        "has_access_token": bool(acc_tok),
        "masked_access_token": masked_acc,
        "has_refresh_token": bool(ref_tok),
        "masked_refresh_token": masked_ref,
        "client_id": creds.get("client_id") or "ownerapi",
        "has_client_secret": bool(creds.get("client_secret")),
        "region": creds.get("region", "na"),
        "maison_twc_ip": creds.get("maison_twc_ip", tesla_creds.DEFAULT_MAISON_TWC_IP),
        "chalet_twc_ip": creds.get("chalet_twc_ip", ""),
        "chalet_lat": creds.get("chalet_lat"),
        "chalet_lon": creds.get("chalet_lon"),
        "geofences": creds.get("geofences", {}),
    }


@app.post("/api/tesla/credentials")
async def api_tesla_creds_post(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    body = body or {}
    refresh_token = body.get("refresh_token")
    access_token = body.get("access_token")
    client_id = body.get("client_id")
    client_secret = body.get("client_secret")
    region = body.get("region")
    maison_twc_ip = body.get("maison_twc_ip")
    chalet_twc_ip = body.get("chalet_twc_ip")
    chalet_lat = body.get("chalet_lat")
    chalet_lon = body.get("chalet_lon")
    geofences = body.get("geofences") or {}

    if chalet_lat and chalet_lon:
        try:
            geofences["chalet"] = {"lat": float(chalet_lat), "lon": float(chalet_lon), "radius_m": 350.0}
        except (ValueError, TypeError):
            pass

    test_res = await state.tesla.test_credentials(
        refresh_token=refresh_token,
        access_token=access_token,
        client_id=client_id,
        client_secret=client_secret,
        maison_twc_ip=maison_twc_ip,
    )

    saved = tesla_creds.save(
        refresh_token=refresh_token,
        access_token=access_token,
        client_id=client_id,
        client_secret=client_secret,
        region=region,
        maison_twc_ip=maison_twc_ip,
        chalet_twc_ip=chalet_twc_ip,
        chalet_lat=chalet_lat,
        chalet_lon=chalet_lon,
        geofences=geofences,
    )
    if not saved:
        raise HTTPException(500, "failed to save tesla credentials")

    asyncio.create_task(state.tesla.poll_all(force=True))
    return {"ok": True, "test": test_res}


@app.delete("/api/tesla/credentials")
def api_tesla_creds_delete():
    tesla_creds.clear()
    return {"ok": True}


@app.get("/api/tesla/devices")
async def api_tesla_devices(location_id: str | None = None):
    all_cached = state.tesla.get_cached_devices()
    if (not all_cached or len(all_cached) <= 1) and tesla_creds.has_tesla_vehicle_auth():
        try:
            all_cached = await state.tesla.poll_all()
        except Exception as e:
            log.warning("api_tesla_devices poll_all fallback error: %s", e)
    if location_id and location_id.strip().lower() != "all":
        norm_id = location_id.strip().lower()
        devs = [d for d in all_cached if d.get("location_id") == norm_id]
    else:
        devs = all_cached
    return {"devices": devs, "count": len(devs)}


@app.post("/api/tesla/poll")
async def api_tesla_poll():
    devs = await state.tesla.poll_all(force=True)
    now = time.time()
    for d in devs:
        state.energy.upsert_device(
            device_sn=d["device_sn"],
            name=d.get("name"),
            model_name=d.get("model") or d.get("device_type"),
            brand="tesla",
            device_type=d.get("device_type", "ev"),
            location_id=d.get("location_id"),
        )
        state.energy.record_tesla_device(d["device_sn"], now, d)
    schedule_broadcast_status("telemetry")
    return {"devices": devs, "count": len(devs)}


@app.post("/api/tesla/vehicle/{vin}/wake")
async def api_tesla_vehicle_wake(vin: str):
    try:
        res = await state.tesla.wake_vehicle(vin)
    except Exception as e:
        log.warning("api_tesla_vehicle_wake error for %s: %s", vin[-6:], e)
        raise HTTPException(status_code=502, detail=str(e))

    if not res:
        raise HTTPException(status_code=504, detail="Vehicle did not respond to wake command within timeout")

    now = time.time()
    state.energy.upsert_device(
        device_sn=res["device_sn"],
        name=res.get("name"),
        model_name=res.get("model") or "Model Y",
        brand="tesla",
        device_type="ev_vehicle",
        location_id=res.get("location_id"),
    )
    state.energy.record_tesla_device(res["device_sn"], now, res)
    schedule_broadcast_status("telemetry")
    return {"ok": True, "vehicle": res}


@app.get("/api/tesla/history/device")
def api_tesla_device_history(device_sn: str = "tesla_twc_maison", hours: int = 24):
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)
    rows = state.energy.history(device_sn, hours=hours, bucket_s=bucket_s)
    return {
        "device_sn": device_sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": [
            {
                "ts": r["ts"],
                "power_w": r.get("output_w", 0),
                "energy_wh": r.get("output_wh", 0),
                "equipment_status": r.get("equipment_status"),
                "battery_pct": r.get("battery_pct"),
                "handle_temp_c": r.get("battery_temp_c"),
                "outdoor_temp_c": r.get("outdoor_temp_c"),
                "state_json": r.get("state_json"),
            }
            for r in rows
        ],
    }


# ---------- Airthings Radon & Indoor Air Quality Routes ----------
@app.get("/api/airthings/credentials")
def api_airthings_creds_get():
    all_creds = airthings_creds.load_all()
    configured = list(all_creds.keys())
    locations_status = {}
    for loc in locations.list_locations():
        loc_id = loc.get("id")
        if loc_id:
            c = all_creds.get(loc_id.lower())
            cid = c.get("client_id") if c else ""
            csec = c.get("client_secret") if c else ""
            masked_secret = f"...{csec[-6:]}" if len(csec) >= 6 else ("configured" if csec else None)
            locations_status[loc_id] = {
                "saved": bool(c),
                "client_id": cid or None,
                "masked_secret": masked_secret,
                "email": c.get("email") if c else None,
            }
    return {
        "saved": len(all_creds) > 0,
        "configured": configured,
        "locations": locations_status,
        "last_poll_ts": state.airthings.last_poll_ts,
        "last_error": state.airthings.last_error,
    }


@app.post("/api/airthings/credentials")
async def api_airthings_creds_save(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    body = body or {}
    location_id = (body.get("location_id") or "maison").strip().lower()
    client_id = (body.get("client_id") or "").strip()
    client_secret = (body.get("client_secret") or "").strip()
    email = (body.get("email") or "").strip()

    # Allow keeping existing secret if user only edits client_id or email
    if not client_secret:
        existing = airthings_creds.load(location_id)
        if existing and existing.get("client_secret"):
            client_secret = existing["client_secret"]
    if not client_id:
        existing = airthings_creds.load(location_id)
        if existing and existing.get("client_id"):
            client_id = existing["client_id"]

    if not client_id or not client_secret:
        raise HTTPException(400, "Client ID et Client Secret Airthings requis")

    log.info("Testing Airthings credentials for location %s (client_id=%s...)", location_id, client_id[:8] if client_id else "")
    ok_test, msg, dev_count = await state.airthings.test_credentials(client_id, client_secret)
    if not ok_test:
        log.warning("Airthings test_credentials failed for %s: %s", location_id, msg)
        raise HTTPException(400, msg)

    ok_save = airthings_creds.save(location_id, client_id, client_secret, email=email)
    if not ok_save:
        raise HTTPException(500, "Échec de l'enregistrement des identifiants Airthings")

    devs = _enrich_airthings_devices(await state.airthings.poll_all_locations(), force_refresh=True)
    now = time.time()
    for d in devs:
        state.energy.upsert_device(
            device_sn=d["device_sn"],
            name=d.get("name"),
            model_name=d.get("model") or d.get("device_type"),
            brand="airthings",
            device_type="iaq_sensor",
            location_id=d.get("location_id"),
        )
        state.energy.record_airthings_sensor(d["device_sn"], now, d)
        if d.get("radon_long_term_source") == "short_term_fallback":
            _AIRTHINGS_LT_CACHE.pop(d["device_sn"], None)
    schedule_broadcast_status("telemetry")

    return {
        "ok": True,
        "location_id": location_id,
        "message": msg,
        "device_count": dev_count,
        "devices": devs,
    }


@app.delete("/api/airthings/credentials")
async def api_airthings_creds_delete(location_id: str | None = None):
    airthings_creds.clear(location_id)
    if not airthings_creds.has_credentials():
        state.airthings._devices_by_id.clear()
        state.airthings._tokens.clear()
        _AIRTHINGS_LT_CACHE.clear()
    schedule_broadcast_status("telemetry")
    return {"ok": True}


@app.get("/api/airthings/devices")
async def api_airthings_devices(location_id: str | None = None):
    all_cached = state.airthings.get_cached_devices()
    if not all_cached and airthings_creds.has_credentials():
        try:
            await state.airthings.poll_all_locations()
        except Exception as e:
            log.warning("api_airthings_devices fallback poll failed: %s", e)
    devs = _get_enriched_airthings_devices(location_id)
    return {
        "devices": devs,
        "count": len(devs),
        "last_poll_ts": state.airthings.last_poll_ts,
        "last_error": state.airthings.last_error,
    }


@app.post("/api/airthings/poll")
async def api_airthings_poll():
    if not airthings_creds.has_credentials():
        raise HTTPException(400, "Aucun compte Airthings configuré")
    devs = _enrich_airthings_devices(await state.airthings.poll_all_locations(), force_refresh=True)
    now = time.time()
    for d in devs:
        state.energy.upsert_device(
            device_sn=d["device_sn"],
            name=d.get("name"),
            model_name=d.get("model") or d.get("device_type"),
            brand="airthings",
            device_type="iaq_sensor",
            location_id=d.get("location_id"),
        )
        state.energy.record_airthings_sensor(d["device_sn"], now, d)
        if d.get("radon_long_term_source") == "short_term_fallback":
            _AIRTHINGS_LT_CACHE.pop(d["device_sn"], None)
    if daikin_creds.has_credentials():
        try:
            await daikin_rules.check_and_execute_rules(
                state.daikin,
                airthings_devices=devs,
                hilo_challenges=state.hilo.get_cached_challenges(),
            )
        except Exception as e:
            log.warning("daikin_rules check on airthings poll failed: %s", e)
    try:
        tz_off = int(device_location.get_tz_offset() or 0)
        soc_by_sn, online_by_sn, active_sn = _build_automation_soc_maps()
        await state.automation.evaluate(
            soc_by_sn,
            active_sn=active_sn,
            tz_offset=tz_off,
            online_by_sn=online_by_sn,
            airthings_devices=devs,
            hilo_challenges=state.hilo.get_cached_challenges(),
            outdoor_temps=_build_outdoor_temps_map(),
            daikin_devices=state.daikin.get_cached_devices() if getattr(state, "daikin", None) else [],
            occupancy_by_loc=_build_occupancy_map(),
        )
    except Exception as e:
        log.warning("automation evaluate on airthings poll failed: %s", e)
    schedule_broadcast_status("telemetry")
    return {"ok": True, "devices": devs, "count": len(devs)}


@app.post("/api/airthings/device/{device_id}/location")
async def api_airthings_set_device_location(device_id: str, req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    loc_id = str((body or {}).get("location_id") or "maison").strip().lower()
    if loc_id not in ("maison", "chalet"):
        raise HTTPException(400, "location_id must be 'maison' or 'chalet'")
    updated = state.airthings.set_device_location(device_id, loc_id)
    if not updated:
        raise HTTPException(404, "Airthings device not found")
    schedule_broadcast_status("telemetry")
    return {"ok": True, "device": updated}


@app.get("/api/airthings/history/device")
def api_airthings_device_history(device_sn: str, hours: int = 24, step_s: int | None = None):
    clean_sn = str(device_sn or "").strip()
    if not clean_sn:
        raise HTTPException(400, "device_sn required")
    if not clean_sn.startswith("airthings_"):
        clean_sn = f"airthings_{clean_sn}"
    hours = max(1, min(int(hours or 24), 24 * 90))
    if step_s is None:
        eff_step_s = 300 if hours <= 48 else (900 if hours <= 24 * 7 else 3600)
    else:
        eff_step_s = max(60, min(int(step_s), 3600))
    cached_dev = next(
        (d for d in state.airthings.get_cached_devices() if d.get("device_sn") == clean_sn),
        None,
    )
    if cached_dev is not None and cached_dev.get("has_native_long_term") is False:
        compute_long_term: bool | None = True
    elif cached_dev is not None and cached_dev.get("has_native_long_term") is True:
        compute_long_term = False
    else:
        compute_long_term = None
    pts = state.energy.airthings_history(
        clean_sn,
        hours=hours,
        step_s=eff_step_s,
        compute_long_term=compute_long_term,
        lt_max_days=AIRTHINGS_LONG_TERM_DAYS,
    )
    lt_source = (
        pts[0].get("radon_long_term_source")
        if pts
        else ("computed" if compute_long_term is True else ("native" if compute_long_term is False else None))
    )
    return {
        "device_sn": clean_sn,
        "hours": hours,
        "step_s": eff_step_s,
        "radon_long_term_source": lt_source,
        "history": pts,
        "samples": pts,
    }


# ---------- Notifications / Email Alerts ----------
@app.get("/api/notifications/config")
def api_notifications_config_get():
    return notifications.get_public_config()


@app.post("/api/notifications/config")
async def api_notifications_config_save(req: Request):
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "expected JSON object")
    ok = notifications.save_config(body)
    if not ok:
        raise HTTPException(500, "Failed to save notifications configuration")
    return {"ok": True, "config": notifications.get_public_config()}


@app.post("/api/notifications/test")
async def api_notifications_test(req: Request):
    try:
        body = await req.json()
    except Exception:
        body = {}
    override_cfg = body if isinstance(body, dict) else None
    test_recipient = body.get("recipient") if isinstance(body, dict) else None
    ok, msg = await notifications.send_test_email(override_cfg=override_cfg, test_recipient=test_recipient)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}


@app.delete("/api/notifications/config")
def api_notifications_config_delete():
    ok = notifications.clear_config()
    notifications.clear_alert_state()
    return {"ok": ok, "config": notifications.get_public_config()}


@app.get("/api/anthropic/key")
def api_anthropic_key_status():
    """Tell the UI whether an Anthropic API key is saved (without
    returning the key itself). Drives the Settings page status badge
    and gates the smart-charge `claude_enabled` toggle."""
    import anthropic_creds as ac
    return {
        "has_key": ac.has_key() or bool(os.environ.get("ANTHROPIC_API_KEY")),
        "source": "env" if (not ac.has_key() and os.environ.get("ANTHROPIC_API_KEY"))
                  else ("saved" if ac.has_key() else None),
    }


@app.post("/api/anthropic/key")
async def api_anthropic_key_save(body: dict):
    """Validate the candidate key by making a 1-token API call, then
    persist it. We refuse to save a key that doesn't actually work —
    user-side guarantee that flipping `claude_enabled` will produce
    narration instead of silent empty strings."""
    import anthropic_creds as ac
    import claude_narrator
    api_key = ((body or {}).get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(400, "api_key required")
    ok, msg = await claude_narrator.validate_key(api_key)
    if not ok:
        raise HTTPException(400, f"key validation failed: {msg}")
    if not ac.save(api_key):
        raise HTTPException(500, "failed to save key")
    return {"ok": True}


@app.delete("/api/anthropic/key")
def api_anthropic_key_clear():
    """Forget the saved key. The env-var fallback (if set) keeps working."""
    import anthropic_creds as ac
    ac.clear()
    return {"ok": True}


# Cache TTL for Anthropic's /v1/models response — held on AppState
# (state.anthropic_models_cache). Anthropic's API is cheap, but we
# don't want to hammer it on every Settings tab open + we need a
# graceful fallback when the API key is missing or the network is down.
ANTHROPIC_MODELS_CACHE_TTL_S = 5 * 60

# Static fallback list — what the UI offers when no key is configured
# or the live fetch fails. Order = recommended first. IDs match the
# aliases users typically see in Anthropic's docs.
ANTHROPIC_MODELS_FALLBACK: list[dict[str, str]] = [
    {"id": "claude-opus-4-7", "display_name": "Claude Opus 4.7"},
    {"id": "claude-sonnet-4-7", "display_name": "Claude Sonnet 4.7"},
    {"id": "claude-haiku-4-5", "display_name": "Claude Haiku 4.5"},
]

# Substring patterns for model IDs that support the 1M-context beta.
# Applied case-insensitively. Override via env var when Anthropic
# extends 1M to a new family — no code change needed.
#   JACKERY_1M_MODEL_PATTERNS="opus,sonnet"  → flags both families
# As of this writing, only the Opus 4.x line ships with 1M support.
ANTHROPIC_1M_PATTERNS: tuple[str, ...] = tuple(
    p.strip().lower()
    for p in os.environ.get("JACKERY_1M_MODEL_PATTERNS", "opus").split(",")
    if p.strip()
)


def _model_supports_1m(model_id: str) -> bool:
    """Heuristic: does this model id match any configured 1M-capable
    pattern? Used by the UI to decide whether to synthesize a "(1M
    context)" entry alongside the bare model entry in the dropdown."""
    if not model_id:
        return False
    needle = model_id.lower()
    return any(p in needle for p in ANTHROPIC_1M_PATTERNS)


def _annotate_models(models: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Tag each model with `supports_1m` so the UI can decide which
    ones to synthesize a `(1M context)` dropdown variant for. Pure;
    just adds a flag, doesn't filter."""
    return [
        {**m, "supports_1m": _model_supports_1m(m.get("id", ""))}
        for m in models
    ]


@app.get("/api/anthropic/models")
async def api_anthropic_models(refresh: bool = False):
    """Return the list of Claude models the user can pick from, each
    annotated with `supports_1m` (matched against
    JACKERY_1M_MODEL_PATTERNS, default `opus`).

    When an Anthropic API key is configured, fetches the live list
    from the Anthropic API (cached 5 min). When no key is configured
    or the fetch fails, falls back to a static list of well-known
    aliases. Always succeeds — the UI dropdown will always have
    options to render.

    `refresh=true` busts the cache."""
    import anthropic_creds as ac
    now = time.time()
    if not refresh and (now - state.anthropic_models_cache["ts"]) < ANTHROPIC_MODELS_CACHE_TTL_S:
        cached = state.anthropic_models_cache["models"]
        if cached:
            return {"models": _annotate_models(cached), "source": "cache"}

    api_key = ac.load() or os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return {"models": _annotate_models(ANTHROPIC_MODELS_FALLBACK),
                "source": "fallback_no_key"}

    try:
        from anthropic import AsyncAnthropic
    except ImportError:
        return {"models": _annotate_models(ANTHROPIC_MODELS_FALLBACK),
                "source": "fallback_no_sdk"}

    try:
        client = AsyncAnthropic(api_key=api_key)
        # SDK exposes models.list() but the page is small enough that
        # one call is fine.
        page = await client.models.list(limit=50)
        models = [
            {"id": m.id, "display_name": getattr(m, "display_name", m.id)}
            for m in (page.data or [])
        ]
    except Exception as e:
        log.info("anthropic models list failed (%s); using fallback", e)
        return {"models": _annotate_models(ANTHROPIC_MODELS_FALLBACK),
                "source": "fallback_fetch_failed",
                "error": str(e)[:200]}

    if not models:
        return {"models": _annotate_models(ANTHROPIC_MODELS_FALLBACK),
                "source": "fallback_empty"}
    state.anthropic_models_cache["ts"] = now
    state.anthropic_models_cache["models"] = models
    return {"models": _annotate_models(models), "source": "live"}


@app.get("/api/anthropic/prefs")
def api_anthropic_prefs_get():
    """Current model preference per role (advisor, narrator). Defaults
    fill in missing keys so the UI always renders something."""
    import anthropic_prefs
    return anthropic_prefs.get_all()


@app.post("/api/anthropic/prefs")
async def api_anthropic_prefs_save(body: dict):
    """Persist any subset of the user's preferences. Missing keys
    leave the existing preference untouched.

    Accepted fields:
      - advisor_model:           Claude model id for the advisor role
      - advisor_1m_context:      bool — send context-1m beta header
      - advisor_thinking_effort: "low" | "medium" | "high"
      - narrator_model:          Claude model id for the narrator role

    Returns the resulting full snapshot so the UI can re-render."""
    import anthropic_prefs
    body = body or {}
    advisor_model = body.get("advisor_model")
    narrator_model = body.get("narrator_model")
    raw_1m = body.get("advisor_1m_context")
    advisor_1m = bool(raw_1m) if raw_1m is not None else None
    advisor_effort = body.get("advisor_thinking_effort")
    provider = body.get("provider")
    openai_advisor_model = body.get("openai_advisor_model")
    openai_narrator_model = body.get("openai_narrator_model")
    openai_advisor_effort = body.get("openai_advisor_effort")
    if all(v is None for v in (advisor_model, narrator_model, advisor_1m,
                               advisor_effort, provider, openai_advisor_model,
                               openai_narrator_model, openai_advisor_effort)):
        raise HTTPException(400, "at least one preference field required")
    return anthropic_prefs.set_models(
        provider=provider,
        advisor_model=advisor_model,
        advisor_1m_context=advisor_1m,
        advisor_thinking_effort=advisor_effort,
        narrator_model=narrator_model,
        openai_advisor_model=openai_advisor_model,
        openai_narrator_model=openai_narrator_model,
        openai_advisor_effort=openai_advisor_effort,
    )


# ---------------------------------------------------------------------------
# OpenAI provider — key management, model list, and the AI-provider selector.
# Mirrors the /api/anthropic/* endpoints so the Settings UI is symmetric.
# ---------------------------------------------------------------------------
OPENAI_MODELS_CACHE_TTL_S = 5 * 60

# Static fallback offered when no key is configured or the live fetch
# fails. Order = recommended first. o-series = reasoning (advisor);
# gpt-4o-mini = cheap/fast (narrator).
OPENAI_MODELS_FALLBACK: list[dict[str, str]] = [
    {"id": "o4-mini", "display_name": "o4-mini (reasoning)"},
    {"id": "o3", "display_name": "o3 (reasoning)"},
    {"id": "gpt-4.1", "display_name": "GPT-4.1"},
    {"id": "gpt-4o", "display_name": "GPT-4o"},
    {"id": "gpt-4o-mini", "display_name": "GPT-4o mini"},
]


@app.get("/api/openai/key")
def api_openai_key_status():
    """Whether an OpenAI API key is saved (without returning it)."""
    import openai_creds as oc
    return {
        "has_key": oc.has_key() or bool(os.environ.get("OPENAI_API_KEY")),
        "source": "env" if (not oc.has_key() and os.environ.get("OPENAI_API_KEY"))
                  else ("saved" if oc.has_key() else None),
    }


@app.post("/api/openai/key")
async def api_openai_key_save(body: dict):
    """Validate the candidate OpenAI key with a 1-token call, then persist."""
    import claude_narrator
    import openai_creds as oc
    api_key = ((body or {}).get("api_key") or "").strip()
    if not api_key:
        raise HTTPException(400, "api_key required")
    ok, msg = await claude_narrator.validate_key(api_key, provider="openai")
    if not ok:
        raise HTTPException(400, f"key validation failed: {msg}")
    if not oc.save(api_key):
        raise HTTPException(500, "failed to save key")
    return {"ok": True}


@app.delete("/api/openai/key")
def api_openai_key_clear():
    """Forget the saved OpenAI key. The env-var fallback (if set) stays."""
    import openai_creds as oc
    oc.clear()
    return {"ok": True}


@app.get("/api/openai/models")
async def api_openai_models(refresh: bool = False):
    """List OpenAI chat models the user can pick from. Live list (cached
    5 min) when a key is configured; static fallback otherwise. Always
    succeeds so the dropdown always renders."""
    import openai_creds as oc
    now = time.time()
    if not refresh and (now - state.openai_models_cache["ts"]) < OPENAI_MODELS_CACHE_TTL_S:
        cached = state.openai_models_cache["models"]
        if cached:
            return {"models": cached, "source": "cache"}
    api_key = oc.load() or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return {"models": OPENAI_MODELS_FALLBACK, "source": "fallback_no_key"}
    try:
        from openai import AsyncOpenAI
    except ImportError:
        return {"models": OPENAI_MODELS_FALLBACK, "source": "fallback_no_sdk"}
    try:
        client = AsyncOpenAI(api_key=api_key)
        page = await client.models.list()
        # Only chat-capable families are useful here; filter to gpt-*/o*.
        models = [
            {"id": m.id, "display_name": m.id}
            for m in (page.data or [])
            if m.id.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-"))
        ]
        models.sort(key=lambda m: m["id"])
    except Exception as e:
        log.info("openai models list failed (%s); using fallback", e)
        return {"models": OPENAI_MODELS_FALLBACK,
                "source": "fallback_fetch_failed", "error": str(e)[:200]}
    if not models:
        return {"models": OPENAI_MODELS_FALLBACK, "source": "fallback_empty"}
    state.openai_models_cache["ts"] = now
    state.openai_models_cache["models"] = models
    return {"models": models, "source": "live"}


@app.get("/api/ai/provider")
def api_ai_provider_get():
    """Active AI provider + per-provider key status, for the Settings UI."""
    import anthropic_creds as ac
    import anthropic_prefs
    import openai_creds as oc
    return {
        "provider": anthropic_prefs.get_provider(),
        "anthropic_has_key": ac.has_key() or bool(os.environ.get("ANTHROPIC_API_KEY")),
        "openai_has_key": oc.has_key() or bool(os.environ.get("OPENAI_API_KEY")),
    }


@app.post("/api/ai/provider")
def api_ai_provider_set(body: dict):
    """Switch the active AI provider ('anthropic' | 'openai')."""
    import anthropic_prefs
    provider = ((body or {}).get("provider") or "").strip().lower()
    if provider not in anthropic_prefs.VALID_PROVIDERS:
        raise HTTPException(400, f"provider must be one of {anthropic_prefs.VALID_PROVIDERS}")
    anthropic_prefs.set_models(provider=provider)
    return {"provider": anthropic_prefs.get_provider()}


@app.get("/api/kasa/devices")
async def api_kasa_devices():
    """Discover Kasa devices on the LAN. May return [] if Docker bridge
       networking blocks UDP broadcasts — caller should still allow manual
       IP entry as a fallback."""
    try:
        return {"devices": await kasa_client.discover()}
    except kasa_client.KasaError as e:
        raise HTTPException(500, str(e)) from e


@app.post("/api/kasa/test")
async def api_kasa_test(body: dict):
    """Toggle a specific Kasa device by IP — used on the rule-editor "Test"
       button so the user can confirm the IP works before saving the rule."""
    host = (body or {}).get("host")
    on = bool((body or {}).get("on"))
    if not host:
        raise HTTPException(400, "host required")
    try:
        result = await kasa_client.set_state(str(host), on)
    except kasa_client.KasaError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, **result}


@app.get("/api/kasa/status")
async def api_kasa_status(host: str):
    """Read the current on/off state of a single Kasa device."""
    try:
        return {"ok": True, **(await kasa_client.status(host))}
    except kasa_client.KasaError as e:
        raise HTTPException(400, str(e)) from e


# ---- saved Kasa device registry (separate from rules) ----
@app.get("/api/kasa/saved")
async def api_kasa_saved_list(refresh: bool = False,
                              jackery_sn: str | None = None,
                              location_id: str | None = None):
    """Return saved Kasa devices. If `jackery_sn` is provided, restrict
    to plugs assigned to that Jackery (or unassigned legacy entries).

    By default returns CACHED probe state from the kasa_reconciler_loop
    background task (every ~5 min, exponential backoff per device on
    failure). If `refresh=true`, force an immediate parallel probe and
    update the cache — useful for the user's "I just plugged it back
    in, refresh now" path. Both routes update the persisted
    consecutive_failures counter."""
    devices = state.kasa.list_devices(jackery_device_sn=jackery_sn)
    if location_id and location_id.lower() != "all":
        devices = [d for d in devices if (d.get("location_id") or "maison").lower() == location_id.lower()]

    if not refresh or not devices:
        enriched_cached = await asyncio.to_thread(lambda: [_enrich_kasa_for_ui(d) for d in devices])
        return {"devices": enriched_cached}

    async def _probe(d):
        try:
            info = await kasa_client.status(d["host"])
            await _kasa_update_probe_and_notify(
                d["host"], success=True,
                is_on=info.get("is_on"),
                model=info.get("model"),
                alias=info.get("alias"),
                power_w=info.get("power_w"),
                type_=info.get("type"),
            )
        except Exception as e:
            await _kasa_update_probe_and_notify(
                d["host"], success=False, error=str(e),
            )
        return _enrich_kasa_for_ui(state.kasa.get(d["host"]) or d)

    enriched = await asyncio.gather(*[_probe(d) for d in devices])
    return {"devices": list(enriched)}


@app.get("/api/kasa/health")
def api_kasa_health():
    """Lightweight summary the dashboard polls to decide whether to
    show the Automation tab dot. No probing — reads cached state."""
    return {
        "offline_count": state.kasa.offline_count(),
        "device_count": len(state.kasa.list_devices()),
    }


@app.post("/api/kasa/saved")
async def api_kasa_saved_upsert(body: dict):
    """Add or update a saved Kasa device. Probes the device first so the
    saved record always has accurate model/alias and `last_tested`
    reflects a real successful contact. Pass `jackery_device_sn` to
    assign the plug to a specific Jackery (smart-charge / per-device
    rule pickers filter by this); empty string explicitly unassigns;
    omitting the field leaves the existing assignment alone."""
    host = ((body or {}).get("host") or "").strip()
    requested_alias = ((body or {}).get("alias") or "").strip()
    if not host:
        raise HTTPException(400, "host required")
    try:
        info = await kasa_client.status(host)
    except kasa_client.KasaError as e:
        raise HTTPException(400, str(e)) from e
    # Distinguish "not provided" (None) from "explicit unassign" ("").
    j_sn = body.get("jackery_device_sn", None) if isinstance(body, dict) else None
    loc_id = body.get("location_id", None) if isinstance(body, dict) else None
    saved = state.kasa.upsert(
        host=host,
        alias=requested_alias or info.get("alias") or "",
        model=info.get("model"),
        type_=info.get("type"),
        mark_tested=True,
        jackery_device_sn=j_sn,
        location_id=loc_id,
    )
    state.kasa.update_probe(
        host,
        success=True,
        is_on=info.get("is_on"),
        model=info.get("model"),
        alias=info.get("alias"),
        power_w=info.get("power_w"),
        type_=info.get("type"),
    )
    return {"ok": True, "device": {**saved, "is_on": info.get("is_on"), "power_w": info.get("power_w")}}


@app.delete("/api/kasa/saved/{host:path}")
async def api_kasa_saved_delete(host: str):
    """Delete a saved device. Doesn't touch any rule that references it —
       those rules will start failing on next evaluation, visible in Logs."""
    deleted = state.kasa.delete(host)
    in_use = [r for r in state.automation.list_rules() if r.get("kasa_host") == host]
    return {"ok": True, "deleted": deleted,
            "rules_referencing": [r["id"] for r in in_use]}


@app.post("/api/kasa/poll")
async def api_kasa_poll(location_id: str | None = None):
    """Discover Kasa devices on the LAN, auto-register newly found ones into
    the saved registry, and probe any known saved devices. Returns enriched
    devices list and broadcasts state update."""
    try:
        discovered = await kasa_client.discover(timeout=4.0)
    except Exception as e:
        log.warning("api_kasa_poll discover failed: %s", e)
        discovered = []

    disc_map = {d["host"]: d for d in discovered if d.get("host")}

    for host, dev in disc_map.items():
        existing = state.kasa.get(host)
        if not existing:
            state.kasa.upsert(
                host=host,
                alias=dev.get("alias") or host,
                model=dev.get("model"),
                type_=dev.get("type"),
                mac=dev.get("mac"),
                mark_tested=True,
                location_id="maison",
            )
        state.kasa.update_probe(
            host,
            success=True,
            is_on=dev.get("is_on"),
            model=dev.get("model"),
            alias=dev.get("alias"),
            power_w=dev.get("power_w"),
            type_=dev.get("type"),
            mac=dev.get("mac"),
        )
        saved_d = state.kasa.get(host) or dev
        _record_kasa_energy(saved_d, dev)

    for d in state.kasa.list_devices():
        host = d.get("host")
        if host and host not in disc_map:
            try:
                info = await kasa_client.status(host)
                await _kasa_update_probe_and_notify(
                    host,
                    success=True,
                    is_on=info.get("is_on"),
                    model=info.get("model"),
                    alias=info.get("alias"),
                    power_w=info.get("power_w"),
                    type_=info.get("type"),
                    mac=info.get("mac"),
                )
                saved_d = state.kasa.get(host) or d
                _record_kasa_energy(saved_d, info)
            except Exception as e:
                await _kasa_update_probe_and_notify(host, success=False, error=str(e))

    all_devs = state.kasa.list_devices()
    if location_id and location_id.lower() != "all":
        all_devs = [d for d in all_devs if (d.get("location_id") or "maison").lower() == location_id.lower()]

    enriched = [_enrich_kasa_for_ui(d) for d in all_devs]
    await broadcast({
        "type": "kasa_updated",
        "data": {"devices": [_enrich_kasa_for_ui(d) for d in state.kasa.list_devices()]},
    })
    return {"ok": True, "devices": enriched}


@app.post("/api/kasa/device/{host:path}/toggle")
async def api_kasa_device_toggle(host: str, body: dict | None = None):
    """Toggle a Kasa device (plug or wall switch) on or off."""
    target_on: bool
    if body is not None and "on" in body:
        target_on = bool(body["on"])
    else:
        existing = state.kasa.get(host)
        current_on = bool(existing.get("last_known_is_on")) if existing else False
        target_on = not current_on

    try:
        result = await kasa_client.set_state(host, target_on)
    except kasa_client.KasaError as e:
        raise HTTPException(400, str(e)) from e

    await _kasa_update_probe_and_notify(
        host,
        success=True,
        is_on=result.get("is_on"),
        model=result.get("model"),
        alias=result.get("alias"),
        power_w=result.get("power_w"),
        type_=result.get("type"),
        mac=result.get("mac"),
    )

    saved_d = state.kasa.get(host) or result
    _record_kasa_energy(saved_d, result)

    updated = state.kasa.get(host) or result
    return {"ok": True, "device": _enrich_kasa_for_ui(updated)}


@app.get("/api/kasa/history/device")
def api_kasa_device_history(device_sn: str, hours: int = 24):
    """Query time-series sample history for a Kasa smart plug or switch."""
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)

    sn = device_sn
    # Support lookup by IP host as well
    if not sn.startswith("kasa_"):
        dev = state.kasa.get(device_sn)
        if dev:
            sn = _kasa_device_sn(dev)

    rows = state.energy.history(sn, hours=hours, bucket_s=bucket_s) if getattr(state, "energy", None) else []
    # If no rows under mac-based sn, fallback to host-based sn
    if not rows and getattr(state, "energy", None):
        dev = state.kasa.get(device_sn) or next((d for d in state.kasa.list_devices() if _kasa_device_sn(d) == sn), None)
        if dev and dev.get("host"):
            alt_sn = f"kasa_{dev['host'].replace('.', '_')}"
            if alt_sn != sn:
                rows = state.energy.history(alt_sn, hours=hours, bucket_s=bucket_s)
                if rows:
                    sn = alt_sn

    return {
        "device_sn": sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": [
            {
                "ts": r["ts"],
                "power_w": r.get("output_w", 0),
                "energy_wh": r.get("output_wh", 0),
                "equipment_status": r.get("equipment_status"),
                "state_json": r.get("state_json"),
            }
            for r in rows
        ],
    }


# ---- Belkin WeMo smart plugs (local UPnP/SOAP, zero cloud) ----
@app.get("/api/wemo/devices")
async def api_wemo_devices():
    """Run live SSDP discovery on the LAN for Belkin WeMo plugs."""
    try:
        return {"devices": await wemo_client.discover(timeout=3.5)}
    except wemo_client.WemoError as e:
        raise HTTPException(500, str(e)) from e


@app.post("/api/wemo/test")
async def api_wemo_test(body: dict):
    """Toggle a WeMo plug by IP to verify local control."""
    host = (body or {}).get("host")
    on = bool((body or {}).get("on"))
    port = (body or {}).get("port")
    if not host:
        raise HTTPException(400, "host required")
    try:
        result = await wemo_client.set_state(str(host), on, port=int(port) if port else None)
    except wemo_client.WemoError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, **result}


@app.get("/api/wemo/status")
async def api_wemo_status(host: str, port: int | None = None):
    """Read current on/off state and metadata from a single WeMo plug."""
    try:
        return {"ok": True, **(await wemo_client.status(host, port=port))}
    except wemo_client.WemoError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/wemo/saved")
async def api_wemo_saved_list(
    refresh: bool = False,
    jackery_sn: str | None = None,
    location_id: str | None = None,
):
    devices = state.wemo.list_devices(jackery_device_sn=jackery_sn)
    if location_id and location_id.lower() != "all":
        devices = [
            d for d in devices
            if (d.get("location_id") or "maison").lower() == location_id.lower()
        ]
    if not refresh or not devices:
        enriched_cached = await asyncio.to_thread(lambda: [_enrich_wemo_for_ui(d) for d in devices])
        return {"devices": enriched_cached}

    async def _probe(d):
        try:
            info = await wemo_client.status(d["host"], port=d.get("port"))
            await _wemo_update_probe_and_notify(
                d["host"],
                success=True,
                is_on=info.get("is_on"),
                model=info.get("model"),
                alias=info.get("alias"),
                power_w=info.get("power_w"),
                type_=info.get("type"),
                mac=info.get("mac"),
                port=info.get("port"),
                serial=info.get("serial"),
                firmware=info.get("firmware"),
            )
        except Exception as e:
            await _wemo_update_probe_and_notify(
                d["host"], success=False, error=str(e),
            )
        return _enrich_wemo_for_ui(state.wemo.get(d["host"]) or d)

    enriched = await asyncio.gather(*[_probe(d) for d in devices])
    return {"devices": list(enriched)}


@app.get("/api/wemo/health")
def api_wemo_health():
    return {
        "offline_count": state.wemo.offline_count(),
        "device_count": len(state.wemo.list_devices()),
    }


@app.post("/api/wemo/saved")
async def api_wemo_saved_upsert(body: dict):
    """Add or update a saved WeMo plug. Probes the plug over UPnP first."""
    host_raw = ((body or {}).get("host") or "").strip()
    requested_alias = ((body or {}).get("alias") or "").strip()
    if not host_raw:
        raise HTTPException(400, "host required")
    port_raw = (body or {}).get("port")
    try:
        clean_host, parsed_port = wemo_client.parse_host_port(
            host_raw, int(port_raw) if port_raw else None,
        )
        info = await wemo_client.status(clean_host, port=parsed_port)
    except (wemo_client.WemoError, ValueError) as e:
        raise HTTPException(400, str(e)) from e

    j_sn = body.get("jackery_device_sn", None) if isinstance(body, dict) else None
    loc_id = body.get("location_id", None) if isinstance(body, dict) else None
    est_raw = body.get("estimated_watts", None) if isinstance(body, dict) else None
    sync_device = bool((body or {}).get("sync_device", True))
    clear_est = False
    est_val: float | None = None
    if isinstance(body, dict) and "estimated_watts" in body:
        if est_raw is None or str(est_raw).strip() == "":
            clear_est = True
        else:
            try:
                est_val = max(0.0, float(est_raw))
            except (TypeError, ValueError) as e:
                raise HTTPException(400, "estimated_watts must be a number") from e

    synced_to_device = False
    sync_warning: str | None = None
    target_host = info.get("host") or clean_host
    target_port = info.get("port") or parsed_port
    if requested_alias and requested_alias != (info.get("alias") or ""):
        try:
            requested_alias = wemo_client._validate_friendly_name(requested_alias)
        except wemo_client.WemoConfigError as e:
            raise HTTPException(400, str(e)) from e
        if sync_device:
            try:
                info = await wemo_client.rename(target_host, requested_alias, port=target_port)
                synced_to_device = True
            except wemo_client.WemoConfigError as e:
                raise HTTPException(400, str(e)) from e
            except wemo_client.WemoError as e:
                sync_warning = str(e)
                log.warning("WeMo hardware rename failed for %s: %s", target_host, e)

    saved = state.wemo.upsert(
        host=info.get("host") or clean_host,
        port=info.get("port") or parsed_port or 49153,
        alias=requested_alias or info.get("alias") or "",
        model=info.get("model"),
        type_=info.get("type"),
        mac=info.get("mac"),
        serial=info.get("serial"),
        firmware=info.get("firmware"),
        mark_tested=True,
        jackery_device_sn=j_sn,
        location_id=loc_id,
        estimated_watts=est_val,
        clear_estimated_watts=clear_est,
    )
    state.wemo.update_probe(
        saved["host"],
        success=True,
        is_on=info.get("is_on"),
        model=info.get("model"),
        alias=info.get("alias"),
        power_w=info.get("power_w"),
        type_=info.get("type"),
        mac=info.get("mac"),
        port=info.get("port"),
        serial=info.get("serial"),
        firmware=info.get("firmware"),
    )
    final_dev = state.wemo.get(saved["host"]) or saved
    _sync_wemo_alias_references(final_dev, final_dev.get("alias") or final_dev["host"])
    _record_wemo_energy(final_dev, info)
    await broadcast({"type": "wemo_updated", "data": {"host": final_dev["host"]}})
    return {
        "ok": True,
        "synced_to_device": synced_to_device,
        "sync_warning": sync_warning,
        "device": _enrich_wemo_for_ui(final_dev),
    }


@app.delete("/api/wemo/saved/{host:path}")
async def api_wemo_saved_delete(host: str):
    deleted = state.wemo.delete(host)
    in_use = [r for r in state.automation.list_rules() if r.get("wemo_host") == host]
    if deleted:
        await broadcast({"type": "wemo_updated", "data": {"host": host}})
    return {
        "ok": True,
        "deleted": deleted,
        "rules_referencing": [r["id"] for r in in_use],
    }


@app.post("/api/wemo/poll")
async def api_wemo_poll(location_id: str | None = None):
    """Run SSDP discovery on the LAN, auto-enroll newly found WeMo plugs,
    reconcile DHCP IP changes, probe saved offline/unseen plugs, and record
    1-minute SQLite samples."""
    try:
        discovered = await wemo_client.discover(timeout=3.5)
    except Exception as e:
        log.warning("api_wemo_poll discover failed: %s", e)
        discovered = []

    seen_hosts: set[str] = set()
    for dev in discovered:
        host = dev.get("host")
        if not host:
            continue
        seen_hosts.add(host)
        existing = state.wemo.get(host) or state.wemo.get_by_identity(
            mac=dev.get("mac"), serial=dev.get("serial"),
        )
        if not existing:
            state.wemo.upsert(
                host=host,
                port=dev.get("port"),
                alias=dev.get("alias") or host,
                model=dev.get("model"),
                type_=dev.get("type"),
                mac=dev.get("mac"),
                serial=dev.get("serial"),
                firmware=dev.get("firmware"),
                mark_tested=True,
                location_id="maison",
            )
        else:
            # Update host/port if DHCP shifted IP for the same MAC/serial.
            old_host = existing.get("host")
            if old_host and old_host != host:
                seen_hosts.add(old_host)
                log.info("WeMo %s DHCP IP updated: %s -> %s",
                         existing.get("alias") or dev.get("mac"), old_host, host)
                existing["host"] = host
            state.wemo.update_probe(
                host,
                success=True,
                is_on=dev.get("is_on"),
                model=dev.get("model"),
                alias=dev.get("alias"),
                power_w=dev.get("power_w"),
                type_=dev.get("type"),
                mac=dev.get("mac"),
                port=dev.get("port"),
                serial=dev.get("serial"),
                firmware=dev.get("firmware"),
            )
        if not existing:
            state.wemo.update_probe(
                host,
                success=True,
                is_on=dev.get("is_on"),
                model=dev.get("model"),
                alias=dev.get("alias"),
                power_w=dev.get("power_w"),
                type_=dev.get("type"),
                mac=dev.get("mac"),
                port=dev.get("port"),
                serial=dev.get("serial"),
                firmware=dev.get("firmware"),
            )
        saved_d = state.wemo.get(host) or dev
        _record_wemo_energy(saved_d, dev)

    for d in state.wemo.list_devices():
        host = d.get("host")
        if host and host not in seen_hosts:
            try:
                info = await wemo_client.status(host, port=d.get("port"))
                await _wemo_update_probe_and_notify(
                    host,
                    success=True,
                    is_on=info.get("is_on"),
                    model=info.get("model"),
                    alias=info.get("alias"),
                    power_w=info.get("power_w"),
                    type_=info.get("type"),
                    mac=info.get("mac"),
                    port=info.get("port"),
                    serial=info.get("serial"),
                    firmware=info.get("firmware"),
                )
                saved_d = state.wemo.get(host) or d
                _record_wemo_energy(saved_d, info)
            except Exception as e:
                await _wemo_update_probe_and_notify(host, success=False, error=str(e))

    all_devs = state.wemo.list_devices()
    if location_id and location_id.lower() != "all":
        all_devs = [
            d for d in all_devs
            if (d.get("location_id") or "maison").lower() == location_id.lower()
        ]
    enriched = [_enrich_wemo_for_ui(d) for d in all_devs]
    await broadcast({
        "type": "wemo_updated",
        "data": {"devices": [_enrich_wemo_for_ui(d) for d in state.wemo.list_devices()]},
    })
    return {"ok": True, "devices": enriched}


@app.post("/api/wemo/device/{host:path}/toggle")
async def api_wemo_device_toggle(host: str, body: dict | None = None):
    """Toggle a WeMo smart plug On or Off over local UPnP/SOAP."""
    existing = state.wemo.get(host)
    if body is not None and "on" in body:
        target_on = bool(body["on"])
    else:
        current_on = bool(existing.get("last_known_is_on")) if existing else False
        target_on = not current_on

    port = existing.get("port") if existing else None
    try:
        result = await wemo_client.set_state(host, target_on, port=port)
    except wemo_client.WemoError as e:
        raise HTTPException(400, str(e)) from e

    if not existing:
        state.wemo.upsert(
            host=result.get("host") or host,
            port=result.get("port") or 49153,
            alias=result.get("alias") or host,
            model=result.get("model"),
            type_=result.get("type"),
            mac=result.get("mac"),
            serial=result.get("serial"),
            firmware=result.get("firmware"),
            mark_tested=True,
        )

    await _wemo_update_probe_and_notify(
        host,
        success=True,
        is_on=result.get("is_on"),
        model=result.get("model"),
        alias=result.get("alias"),
        power_w=result.get("power_w"),
        type_=result.get("type"),
        mac=result.get("mac"),
        port=result.get("port"),
        serial=result.get("serial"),
        firmware=result.get("firmware"),
    )

    saved_d = state.wemo.get(host) or result
    _record_wemo_energy(saved_d, result)
    updated = state.wemo.get(host) or result
    return {"ok": True, "device": _enrich_wemo_for_ui(updated)}


@app.post("/api/wemo/device/{host:path}/rename")
async def api_wemo_device_rename(host: str, body: dict):
    """Rename a WeMo smart plug on the hardware (UPnP ChangeFriendlyName) and across Vigie."""
    payload = body or {}
    if "name" in payload and payload.get("name") is not None:
        raw_name = str(payload.get("name"))
    elif "alias" in payload and payload.get("alias") is not None:
        raw_name = str(payload.get("alias"))
    else:
        raw_name = ""
    try:
        clean_name = wemo_client._validate_friendly_name(raw_name)
    except wemo_client.WemoConfigError as e:
        raise HTTPException(400, str(e)) from e

    sync_device = bool(payload.get("sync_device", True))
    existing = state.wemo.get(host)
    port = existing.get("port") if existing else None

    synced_to_device = False
    sync_warning: str | None = None
    hw_info: dict | None = None
    if sync_device:
        try:
            hw_info = await wemo_client.rename(host, clean_name, port=port)
            synced_to_device = True
        except wemo_client.WemoConfigError as e:
            raise HTTPException(400, str(e)) from e
        except wemo_client.WemoError as e:
            if not existing:
                raise HTTPException(400, str(e)) from e
            sync_warning = str(e)
            log.warning("WeMo hardware rename failed for %s (saving locally): %s", host, e)

    if existing:
        saved = state.wemo.rename(host, clean_name) or existing
        if hw_info is not None:
            state.wemo.update_probe(
                saved["host"],
                success=True,
                is_on=hw_info.get("is_on"),
                model=hw_info.get("model"),
                alias=clean_name,
                power_w=hw_info.get("power_w"),
                type_=hw_info.get("type"),
                mac=hw_info.get("mac"),
                port=hw_info.get("port"),
                serial=hw_info.get("serial"),
                firmware=hw_info.get("firmware"),
            )
            saved = state.wemo.get(saved["host"]) or saved
            _record_wemo_energy(saved, hw_info)
    elif hw_info is not None:
        saved = state.wemo.upsert(
            host=hw_info.get("host") or host,
            port=hw_info.get("port") or 49153,
            alias=clean_name,
            model=hw_info.get("model"),
            type_=hw_info.get("type"),
            mac=hw_info.get("mac"),
            serial=hw_info.get("serial"),
            firmware=hw_info.get("firmware"),
            mark_tested=True,
        )
        state.wemo.update_probe(
            saved["host"],
            success=True,
            is_on=hw_info.get("is_on"),
            model=hw_info.get("model"),
            alias=clean_name,
            power_w=hw_info.get("power_w"),
            type_=hw_info.get("type"),
            mac=hw_info.get("mac"),
            port=hw_info.get("port"),
            serial=hw_info.get("serial"),
            firmware=hw_info.get("firmware"),
        )
        saved = state.wemo.get(saved["host"]) or saved
        _record_wemo_energy(saved, hw_info)
    else:
        raise HTTPException(404, f"WeMo plug {host} not found")

    _sync_wemo_alias_references(saved, clean_name)
    await broadcast({"type": "wemo_updated", "data": {"host": saved["host"]}})
    return {
        "ok": True,
        "synced_to_device": synced_to_device,
        "sync_warning": sync_warning,
        "device": _enrich_wemo_for_ui(saved),
    }


@app.get("/api/wemo/history/device")
def api_wemo_device_history(device_sn: str, hours: int = 24):
    """Query time-series sample history for a WeMo plug."""
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)

    sn = device_sn
    if not sn.startswith("wemo_"):
        dev = state.wemo.get(device_sn)
        if dev:
            sn = _wemo_device_sn(dev)

    rows = state.energy.history(sn, hours=hours, bucket_s=bucket_s) if getattr(state, "energy", None) else []
    if not rows and getattr(state, "energy", None):
        dev = state.wemo.get(device_sn) or next(
            (d for d in state.wemo.list_devices() if _wemo_device_sn(d) == sn),
            None,
        )
        if dev and dev.get("host"):
            alt_sn = f"wemo_{dev['host'].replace('.', '_')}"
            if alt_sn != sn:
                rows = state.energy.history(alt_sn, hours=hours, bucket_s=bucket_s)
                if rows:
                    sn = alt_sn

    return {
        "device_sn": sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "history": [
            {
                "ts": r["ts"],
                "power_w": r.get("output_w", 0),
                "energy_wh": r.get("output_wh", 0),
                "equipment_status": r.get("equipment_status"),
                "state_json": r.get("state_json"),
            }
            for r in rows
        ],
    }


# ---- Chamberlain / LiftMaster myQ garage doors (IMAP state + IFTTT close) ----
@app.get("/api/myq/config")
def api_myq_get_config():
    cfg = myq_creds.get_public_config()
    cfg["last_poll_ts"] = state.myq.last_poll_ts
    cfg["last_poll_error"] = state.myq.last_poll_error
    cfg["device_count"] = len(state.myq.list_devices())
    return cfg


@app.post("/api/myq/config")
async def api_myq_save_config(body: dict):
    ok = myq_creds.save_config(body or {})
    if not ok:
        raise HTTPException(500, "Échec de l'enregistrement de la configuration myQ.")
    cfg = myq_creds.load_config()
    resolved = myq_creds.resolve_imap_credentials(cfg)
    poll_res = None
    if resolved.get("ready"):
        try:
            poll_res = await myq_client.poll_imap_events(state.myq, cfg)
            for d in state.myq.list_devices():
                _record_myq_energy(d)
        except Exception as e:
            log.info("Initial myQ IMAP poll after config save failed: %s", e)
    await broadcast({
        "type": "myq_updated",
        "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
    })
    pub = myq_creds.get_public_config()
    pub["last_poll_ts"] = state.myq.last_poll_ts
    pub["last_poll_error"] = state.myq.last_poll_error
    pub["poll_result"] = poll_res
    return {"ok": True, "config": pub}


@app.post("/api/myq/test-imap")
async def api_myq_test_imap(body: dict | None = None):
    try:
        res = await myq_client.test_imap_connection(body or {})
        return res
    except myq_client.MyQError as e:
        raise HTTPException(400, str(e)) from e


@app.post("/api/myq/test-ifttt")
async def api_myq_test_ifttt(body: dict):
    payload = body or {}
    event_name = str(payload.get("event_name") or payload.get("ifttt_close_event") or "").strip()
    raw_key = str(payload.get("ifttt_webhook_key") or "").strip()
    if not raw_key or raw_key == "••••••••":
        raw_key = str(myq_creds.load_config().get("ifttt_webhook_key") or "").strip()
    try:
        return await myq_client.fire_ifttt_event(
            event_name=event_name,
            webhook_key=raw_key,
            value1=str(payload.get("alias") or "Test Vigie"),
            value2="test",
            value3="close",
        )
    except myq_client.MyQError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/myq/saved")
def api_myq_saved_list(
    jackery_sn: str | None = None,
    location_id: str | None = None,
):
    devices = state.myq.list_devices(jackery_device_sn=jackery_sn)
    if location_id and location_id.lower() != "all":
        devices = [
            d for d in devices
            if (d.get("location_id") or "maison").lower() == location_id.lower()
        ]
    return {"devices": [_enrich_myq_for_ui(d) for d in devices]}


@app.post("/api/myq/saved")
async def api_myq_saved_upsert(body: dict):
    payload = body or {}
    door_id = payload.get("id") or payload.get("door_id")
    alias = str(payload.get("alias") or "").strip()
    myq_name = payload.get("myq_name")
    loc_id = payload.get("location_id")
    close_ev = payload.get("ifttt_close_event")
    init_state = payload.get("initial_state")
    j_sn = payload.get("jackery_device_sn")

    clear_watts = False
    motor_val: float | None = None
    if "motor_watts" in payload:
        raw_w = payload.get("motor_watts")
        if raw_w is None or str(raw_w).strip() == "":
            clear_watts = True
        else:
            try:
                motor_val = max(0.0, float(raw_w))
            except (TypeError, ValueError) as e:
                raise HTTPException(400, "motor_watts doit être un nombre") from e

    try:
        saved = state.myq.upsert(
            door_id=str(door_id).strip() if door_id else None,
            alias=alias,
            myq_name=str(myq_name) if myq_name is not None else None,
            location_id=str(loc_id) if loc_id is not None else None,
            ifttt_close_event=str(close_ev) if close_ev is not None else None,
            motor_watts=motor_val,
            clear_motor_watts=clear_watts,
            initial_state=str(init_state).strip().lower() if init_state else None,
            jackery_device_sn=str(j_sn) if j_sn is not None else None,
        )
    except ValueError as e:
        raise HTTPException(400, str(e)) from e

    _record_myq_energy(saved)
    await broadcast({
        "type": "myq_updated",
        "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
    })
    return {"ok": True, "device": _enrich_myq_for_ui(saved)}


@app.delete("/api/myq/saved/{door_id}")
async def api_myq_saved_delete(door_id: str):
    deleted = state.myq.delete(door_id)
    if deleted:
        await broadcast({
            "type": "myq_updated",
            "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
        })
    return {"ok": True, "deleted": deleted}


@app.post("/api/myq/poll")
async def api_myq_poll(location_id: str | None = None):
    cfg = myq_creds.load_config()
    poll_info: dict[str, Any] = {"polled": False}
    try:
        poll_info = await myq_client.poll_imap_events(state.myq, cfg)
    except myq_client.MyQError as e:
        poll_info = {"polled": False, "error": str(e)}

    for d in state.myq.list_devices():
        _record_myq_energy(d)

    all_devs = state.myq.list_devices()
    if location_id and location_id.lower() != "all":
        all_devs = [
            d for d in all_devs
            if (d.get("location_id") or "maison").lower() == location_id.lower()
        ]
    enriched_all = [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]
    await broadcast({"type": "myq_updated", "data": {"devices": enriched_all}})
    return {
        "ok": True,
        "poll": poll_info,
        "devices": [_enrich_myq_for_ui(d) for d in all_devs],
    }


@app.post("/api/myq/device/{door_id}/close")
async def api_myq_device_close(door_id: str):
    """Trigger an outbound IFTTT Maker Webhook to close a myQ garage door."""
    door = state.myq.get(door_id)
    if not door:
        raise HTTPException(404, f"Porte de garage introuvable : {door_id}")
    try:
        res = await myq_client.trigger_close(door)
    except myq_client.MyQError as e:
        state.myq.record_error(door["id"], str(e))
        await broadcast({
            "type": "myq_updated",
            "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
        })
        raise HTTPException(400, str(e)) from e

    updated, _ = state.myq.record_state_event(
        door["id"],
        "closing",
        event_ts=time.time(),
        source="ifttt",
        summary=f"Commande IFTTT « {door.get('ifttt_close_event')} » envoyée",
    )
    # Accelerate IMAP polling for 2 minutes to catch physical close confirmation
    state.myq_fast_poll_until = time.time() + 120.0
    if updated:
        _record_myq_energy(updated)
    await broadcast({
        "type": "myq_updated",
        "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
    })
    return {
        "ok": True,
        "ifttt": res,
        "device": _enrich_myq_for_ui(updated or door),
    }


@app.post("/api/myq/device/{door_id}/state")
async def api_myq_device_set_state(door_id: str, body: dict):
    """Manually synchronize a door's Open/Closed state in Vigie."""
    door = state.myq.get(door_id)
    if not door:
        raise HTTPException(404, f"Porte de garage introuvable : {door_id}")
    new_state = str((body or {}).get("state") or "").strip().lower()
    if new_state not in ("open", "closed", "stopped", "unknown"):
        raise HTTPException(400, "État invalide (attendu: open, closed, stopped, unknown)")
    updated, _ = state.myq.record_state_event(
        door["id"],
        new_state,
        event_ts=time.time(),
        source="manual",
        summary="Synchronisation manuelle dans Vigie",
    )
    if updated:
        _record_myq_energy(updated)
    await broadcast({
        "type": "myq_updated",
        "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
    })
    return {"ok": True, "device": _enrich_myq_for_ui(updated or door)}


@app.post("/api/myq/device/{door_id}/rename")
async def api_myq_device_rename(door_id: str, body: dict):
    raw_name = str((body or {}).get("name") or (body or {}).get("alias") or "").strip()
    if not raw_name:
        raise HTTPException(400, "Le nom est requis.")
    saved = state.myq.rename(door_id, raw_name)
    if not saved:
        raise HTTPException(404, f"Porte de garage introuvable : {door_id}")
    _record_myq_energy(saved)
    await broadcast({
        "type": "myq_updated",
        "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
    })
    return {"ok": True, "device": _enrich_myq_for_ui(saved)}


@app.post("/api/myq/webhook/{token}")
async def api_myq_inbound_webhook(token: str, request: Request):
    """Token-authenticated webhook for LAN automations (Shortcuts, Homebridge)
    or future external tunnels."""
    import secrets as _secrets
    expected = myq_creds.ensure_webhook_token()
    if not token or not expected or not _secrets.compare_digest(token.strip(), expected):
        raise HTTPException(403, "Jeton webhook invalide.")

    payload: dict[str, Any] = dict(request.query_params)
    try:
        body_json = await request.json()
        if isinstance(body_json, dict):
            payload.update(body_json)
    except Exception:
        pass

    door_key = str(payload.get("door_id") or payload.get("door") or payload.get("name") or "").strip()
    raw_state = str(payload.get("state") or payload.get("status") or "").strip().lower()
    state_map = {
        "open": "open", "opened": "open", "ouverte": "open", "ouvert": "open", "1": "open", "true": "open",
        "close": "closed", "closed": "closed", "fermee": "closed", "fermée": "closed", "ferme": "closed", "0": "closed", "false": "closed",
        "stopped": "stopped", "closing": "closing", "opening": "opening",
    }
    norm_state = state_map.get(raw_state)
    if not norm_state:
        raise HTTPException(400, "Paramètre 'state' invalide (attendu: open / closed).")

    door = state.myq.get(door_key) if door_key else None
    if door is None:
        door = state.myq.match_door(door_key, door_key)
    if door is None and door_key and myq_creds.load_config().get("auto_discover_doors", True):
        door = state.myq.upsert(alias=door_key, myq_name=door_key, initial_state=norm_state)
    if door is None:
        raise HTTPException(404, "Aucune porte correspondante trouvée.")

    updated, _ = state.myq.record_state_event(
        door["id"],
        norm_state,
        event_ts=time.time(),
        source="webhook",
        summary=f"Webhook ({norm_state})",
    )
    if updated:
        _record_myq_energy(updated)
    await broadcast({
        "type": "myq_updated",
        "data": {"devices": [_enrich_myq_for_ui(d) for d in state.myq.list_devices()]},
    })
    return {"ok": True, "device": _enrich_myq_for_ui(updated or door)}


@app.get("/api/myq/history/device")
def api_myq_device_history(device_sn: str, hours: int = 24):
    """Query 1-minute sample history for a myQ garage door."""
    hours = max(1, min(hours, 24 * 30))
    bucket_s = max(60, (hours * 3600) // 120)
    sn = device_sn if device_sn.startswith("myq_") else state.myq.get_device_sn(device_sn)
    rows = state.energy.history(sn, hours=hours, bucket_s=bucket_s) if getattr(state, "energy", None) else []

    open_min = 0
    if getattr(state, "energy", None):
        open_fn = getattr(state.energy, "status_open_minutes_24h", None)
        if callable(open_fn):
            open_min = open_fn(sn, hours=hours)
        else:
            open_min = sum(1 for r in rows if (r.get("equipment_status") or 0) in (1, 2, 3))
    open_events = 0
    prev_open = False
    for r in rows:
        is_op = (r.get("equipment_status") or 0) in (1, 2, 3)
        if is_op and not prev_open:
            open_events += 1
        prev_open = is_op

    return {
        "device_sn": sn,
        "hours": hours,
        "bucket_s": bucket_s,
        "open_minutes": open_min,
        "open_events": open_events,
        "history": [
            {
                "ts": r["ts"],
                "power_w": r.get("output_w", 0),
                "energy_wh": r.get("output_wh", 0),
                "equipment_status": r.get("equipment_status"),
                "state_json": r.get("state_json"),
            }
            for r in rows
        ],
    }


@app.get("/api/events")
async def api_events(limit: int = 100, since: float = 0.0):
    """Return the bridge's recent event log (auth, poll, mqtt, session, etc.)
       for the dashboard's Logs tab. `since` is unix-seconds; older events
       are filtered out so the UI can do incremental polling cheaply."""
    fetcher = getattr(state.client, "get_events", None)
    if not fetcher:
        # Mock backend has no event log — return empty so the tab still loads.
        return {"events": []}
    try:
        events = await fetcher(limit=limit, since=since)
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    return {"events": events}


@app.get("/api/settings")
def api_settings_get():
    """Return the schema (label/hint/min/max/value for each setting) so the
       UI can render the form without hardcoding it."""
    return {"settings": user_settings.schema()}


@app.post("/api/settings")
def api_settings_post(body: dict):
    """Persist setting overrides to /data/settings.json. Out-of-range values
       are clamped to the schema bounds. Changes take effect on next poll
       cycle of the server / bridge — no restart needed."""
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    new_values = user_settings.update(body)
    return {"ok": True, "settings": new_values}


@app.post("/api/set_output")
async def api_set_output(body: dict):
    """Toggle one of the device's outputs (AC/DC/USB/Car) via the cloud MQTT
       channel. Body: {port: 'ac'|'dc'|'usb'|'car', on: bool,
                       device_sn: optional}.

    `device_sn` lets the per-browser view route the toggle to the device
    the user is actually looking at — without it, the bridge sends the
    command to whatever device it happens to be polling, which silently
    targets the wrong Jackery for any browser whose view doesn't match
    the bridge-active device. Defaults to the bridge-active SN when
    omitted (back-compat for older clients)."""
    port = (body or {}).get("port")
    on = bool((body or {}).get("on"))
    device_sn = (body or {}).get("device_sn") or None
    if port not in ("ac", "dc", "usb", "car"):
        raise HTTPException(400, "port must be one of: ac, dc, usb, car")
    setter = getattr(state.client, "set_output", None)
    if not setter:
        raise HTTPException(501, "Backend does not support output toggles")
    try:
        await setter(port, on, device_sn=device_sn)
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    # If the user just toggled AC OFF, mark the watchdog so it doesn't
    # fight the action by re-clicking ON 10s later. The grace window
    # (DEFAULT_USER_GRACE_S) covers an intentional brief OFF; after it
    # expires the watchdog assumes the user forgot and re-engages.
    if port == "ac" and not on:
        target_sn = device_sn or (state.device.device_sn if state.device else None)
        if target_sn:
            inverter_watchdog.record_user_off(
                inverter_watchdog.get_state(target_sn))
    return {"ok": True, "port": port, "on": on, "device_sn": device_sn}


@app.get("/api/devices/settings")
async def api_devices_settings_get(device_sn: str | None = None):
    """Return hardware settings for the device."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        return {"device_sn": None, "settings": {}}
    rpc = getattr(state.client, "_rpc", None)
    if rpc is not None:
        try:
            res = await rpc("get_settings", device_sn=device_sn)
            if res.get("ok"):
                return res
        except Exception as e:
            log.debug("get_settings rpc failed: %s", e)
    cloud_src = state.last_cloud_meta or {}
    devs_t = (cloud_src.get("devices_telemetry") or {})
    entry = devs_t.get(device_sn) or {}
    tele = entry.get("telemetry") or state.last_status or {}
    return {
        "ok": True,
        "device_sn": device_sn,
        "settings": tele.get("settings") or {},
    }


@app.post("/api/devices/setting")
@app.post("/api/devices/settings")
async def api_devices_setting_set(body: dict):
    """Set a hardware setting on the Jackery device via MQTT."""
    device_sn = (body or {}).get("device_sn") or (state.device.device_sn if state.device else None)
    setter = getattr(state.client, "set_setting", None)
    if not setter:
        raise HTTPException(501, "Backend does not support device settings")

    setting = (body or {}).get("setting")
    value = (body or {}).get("value")
    if not setting:
        from cloud_client import JackeryCloudClient
        for k in JackeryCloudClient.SETTING_TO_ACTION:
            if k in (body or {}):
                setting = k
                value = (body or {})[k]
                break

    if not setting:
        raise HTTPException(400, "setting and value required")

    try:
        res = await setter(setting, value, device_sn=device_sn)
        return {"ok": True, "setting": setting, "value": value, "device_sn": device_sn, "result": res}
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/inverter_watchdog/config")
def api_inverter_watchdog_config(device_sn: str | None = None):
    """Return this device's persisted AC recovery preference and default."""
    device_sn, model_code = _inverter_watchdog_device_context(device_sn)
    override = state.energy.get_device_param(
        device_sn, _INVERTER_WATCHDOG_ENABLED_KEY)
    return {
        "device_sn": device_sn,
        "model_code": model_code,
        "enabled": _inverter_watchdog_enabled(device_sn, model_code),
        "source": "user" if override and override.get("value") is not None
                  else "default",
    }


@app.put("/api/inverter_watchdog/config")
def api_set_inverter_watchdog_config(body: dict):
    """Change AC auto-recovery for one device; takes effect on the next poll."""
    device_sn, model_code = _inverter_watchdog_device_context(
        body.get("device_sn"))
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(400, "enabled must be true or false")
    state.energy.set_device_param(
        device_sn, _INVERTER_WATCHDOG_ENABLED_KEY,
        int(enabled), source="user")
    if not enabled:
        inverter_watchdog.reset_state(device_sn)
    log.info("inverter_watchdog: %s for %s (model_code=%s)",
             "enabled" if enabled else "disabled", device_sn, model_code)
    return api_inverter_watchdog_config(device_sn)


@app.get("/api/inverter_watchdog/status")
def api_inverter_watchdog_status(device_sn: str | None = None):
    """Per-device watchdog snapshot for the UI. Returns attempts so far
    (0 = idle), error_message (set after max retries exhausted), and
    timestamps. UI uses error_message to decorate the AC button."""
    device_sn, model_code = _inverter_watchdog_device_context(device_sn)
    if not _inverter_watchdog_enabled(device_sn, model_code):
        return {"device_sn": device_sn, "state": None}
    rs = inverter_watchdog.get_state(device_sn)
    return {"device_sn": device_sn,
            "state": inverter_watchdog.state_to_dict(rs)}


@app.post("/api/inverter_watchdog/dismiss")
def api_inverter_watchdog_dismiss(device_sn: str | None = None):
    """Reset the watchdog error. The next AC=OFF observation will start
    a fresh retry sequence. Called from the UI's dismiss click on the
    AC button's error badge."""
    if not device_sn:
        device_sn = state.device.device_sn if state.device else None
    if not device_sn:
        raise HTTPException(400, "no active device — pass device_sn explicitly")
    inverter_watchdog.dismiss_error(inverter_watchdog.get_state(device_sn))
    return {"ok": True, "device_sn": device_sn}


@app.post("/api/pause_polling")
async def api_pause_polling(body: dict | None = None):
    """Pause the cloud poller so the user can use the phone app without the
       bridge stealing the session back. Body: {seconds: int} (default 600)."""
    seconds = int((body or {}).get("seconds") or 600)
    pauser = getattr(state.client, "pause_polling", None)
    if not pauser:
        raise HTTPException(501, "Backend does not support pause_polling")
    try:
        result = await pauser(seconds)
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    await broadcast_status("status")
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.post("/api/resume_polling")
async def api_resume_polling():
    """Cancel any active pause / contested cooldown and reclaim the cloud session."""
    resumer = getattr(state.client, "resume_polling", None)
    if not resumer:
        raise HTTPException(501, "Backend does not support resume_polling")
    try:
        result = await resumer()
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    await broadcast_status("status")
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.post("/api/select_device")
async def api_select_device(body: dict):
    device_id = (body or {}).get("device_id")
    if not device_id:
        raise HTTPException(400, "device_id required")
    select = getattr(state.client, "select_device", None)
    if not select:
        raise HTTPException(501, "Backend does not support device switching")
    try:
        result = await select(str(device_id))
    except DeviceClientError as e:
        raise HTTPException(400, str(e)) from e
    # Clear cached device + telemetry IMMEDIATELY so the UI stops showing the
    # old device while the next poll is in flight. The Device tab will go to
    # "—" for ~1-2s, then refill with the new device's name/SN.
    state.device = None
    state.last_status = None
    state.last_update_ts = None
    state.reset_live_history()
    await broadcast_status("status")

    asyncio.create_task(force_poll())
    return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}


@app.post("/api/view/select_device")
async def api_view_select_device(body: dict, request: Request, response: Response):
    """Per-browser device-view picker. Sets a `view_device_id` cookie so
    this browser's UI renders that Jackery's data, without changing what
    the bridge polls (every device is polled on every tick) or which
    device the automation worker manages. Two browsers can therefore
    look at different Jackerys at the same time without stomping each
    other.

    Validates against the current account's known devices so a typo
    can't poison the cookie. Also bumps the connected WS (if any) so
    the same browser's open WebSocket switches view immediately
    instead of waiting until reconnect."""
    device_id = (body or {}).get("device_id")
    if not device_id:
        raise HTTPException(400, "device_id required")
    cloud = state.last_cloud_meta or {}
    devs = cloud.get("devices") or []
    if not any(str(d.get("device_id")) == str(device_id) for d in devs):
        raise HTTPException(404, "device not found in current account")
    api_auth.set_app_cookie(response, VIEW_DEVICE_COOKIE, str(device_id),
                            VIEW_DEVICE_COOKIE_TTL_S)
    # Update only THIS browser's open WS connections so the next
    # broadcast switches view without waiting for a reconnect. We
    # identify "this browser" by the auth session cookie — uniquely
    # per-login — instead of by prior view_device_id, which would
    # incorrectly bump another browser that happened to share the same
    # prior selection (e.g. both still on the bridge-active default).
    # That earlier prior-view match caused a 2s "jump back and forth"
    # on the other screen: the WS pushed the wrong-bumped view while
    # the safety-net /api/status poll continued to read its actual
    # cookie and snapped back.
    request_auth = request.cookies.get(auth.COOKIE_NAME)
    new_id = str(device_id)
    session = auth.verify_session(request_auth) if request_auth else None
    request_user = session.get("u") if session else None
    for _ws, info in state.ws_clients.items():
        ws_auth = info.get("auth_token")
        ws_session = auth.verify_session(ws_auth) if ws_auth else None
        ws_user = ws_session.get("u") if ws_session else None
        # Match if the authenticated username matches, or exact token matches,
        # or if neither has an auth token, or if prior view matched cookie.
        if (request_user and ws_user == request_user) or (ws_auth and ws_auth == request_auth) or (not request_auth and not ws_auth):
            info["view_id"] = new_id
        elif info.get("view_id") == request.cookies.get(VIEW_DEVICE_COOKIE):
            info["view_id"] = new_id

    # Compute immediate status for this view so the caller can update the UI instantly
    new_status = serialize_status(view_device_id=new_id)
    await broadcast_status("status")
    return {"ok": True, "device_id": new_id, "status": new_status}


async def force_poll():
    # Give the bridge a moment to swap its active device + clear stale telemetry
    await asyncio.sleep(0.5)
    try:
        status_dict = await state.client.poll()
    except Exception:
        return

    # Refresh the cached DeviceInfo regardless of whether telemetry came back —
    # the bridge clears its cloud_telemetry on device-switch, so the very next
    # poll often returns telemetry=None but DOES return the new device dict.
    new_dev = getattr(state.client, "device_info", None)
    if new_dev is not None:
        state.device = new_dev

    if status_dict:
        state.last_source = status_dict.pop("_source", state.last_source)
        state.last_cloud_meta = status_dict.pop("_cloud", state.last_cloud_meta)
        state.last_status = status_dict
        state.last_update_ts = time.time()

    await broadcast_status("telemetry")


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    # Mirror the HTTP-side auth gate. WS doesn't go through the FastAPI
    # http middleware, so we have to check the same session cookie here.
    auth_token: str | None = None
    if auth.has_user():
        auth_token = ws.cookies.get(auth.COOKIE_NAME)
        if not auth.verify_session(auth_token):
            await ws.close(code=1008)  # policy violation
            return
    # Stash both the per-browser view selection AND the auth session
    # token from the cookie. The auth token uniquely identifies a
    # browser session — used by /api/view/select_device to bump only
    # this browser's WSes when the cookie changes, instead of
    # spuriously dragging other browsers along.
    view_id = ws.cookies.get(VIEW_DEVICE_COOKIE) or None
    await ws.accept()
    state.ws_clients[ws] = {"view_id": view_id, "auth_token": auth_token, "paused": False}
    try:
        init_data = await asyncio.to_thread(serialize_status, view_device_id=view_id)
        await ws.send_text(json.dumps({
            "type": "snapshot",
            "data": init_data,
        }))
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            info = state.ws_clients.get(ws)
            if info is None:
                continue
            mtype = msg.get("type")
            if mtype == "visibility":
                hidden = bool(msg.get("hidden"))
                info["paused"] = hidden
                if not hidden:
                    cur_view = info.get("view_id")
                    snap_data = await asyncio.to_thread(serialize_status, view_device_id=cur_view)
                    await ws.send_text(json.dumps({
                        "type": "snapshot",
                        "data": snap_data,
                    }))
            elif mtype == "sync":
                info["paused"] = False
                cur_view = info.get("view_id")
                snap_data = await asyncio.to_thread(serialize_status, view_device_id=cur_view)
                await ws.send_text(json.dumps({
                    "type": "snapshot",
                    "data": snap_data,
                }))
    except WebSocketDisconnect:
        pass
    finally:
        state.ws_clients.pop(ws, None)


# ==========================================================================
# Backup & Restore
# ==========================================================================
# Daily snapshot of /data to a remote SMB/CIFS share. Configured + monitored
# from the Settings page. The actual work lives in backup.py — this section
# is a thin REST veneer.
#
# Two auth tiers:
#   - Normal endpoints: require an authenticated session (covered by the
#     global /api/* middleware).
#   - "setup_restore_*" endpoints: usable BEFORE first-run setup, so a
#     user installing on a new NAS can pull their data back from backup
#     without first creating a fresh admin account on top of an empty DB.
#     They self-disable as soon as auth.has_user() becomes True.

@app.get("/api/backup/credentials")
def api_backup_creds_status():
    """Return the saved SMB credentials with the password redacted.
    Drives the "configured / not configured" UI state in the Settings
    page."""
    return {
        "has_credentials": backup_creds.has_credentials(),
        "remote": backup_creds.public_view(),
    }


# Required fields per transport. Kept here (rather than imported from
# backup_creds) so the API can return a clean 400 with a "missing fields"
# message before we even try to save / test. backup_creds.save() also
# validates, but this layer gives nicer error feedback for the UI.
_BACKUP_REQUIRED_PER_TRANSPORT: dict[str, tuple[str, ...]] = {
    "smb": ("host", "share", "username", "password"),
    "rsync_ssh": ("host", "ssh_user", "ssh_key", "target_dir"),
    "rsyncd": ("host", "rsync_module", "rsyncd_user", "rsyncd_password"),
    "rsyncd_ssh": ("host", "ssh_user", "ssh_password", "rsync_module"),
}


def _build_backup_creds_from_body(body: dict) -> dict:
    """Normalise an incoming /api/backup/* body into a creds dict.
    Defaults `transport` to "smb" so callers (login.html's setup
    restore wizard, the legacy SMB UI before transport-aware JS lands)
    that don't pass it keep working unchanged.

    Raises HTTPException(400) on unknown transport or missing fields.
    """
    transport = (body.get("transport") or "smb").strip() or "smb"
    if transport not in _BACKUP_REQUIRED_PER_TRANSPORT:
        raise HTTPException(400, f"unknown transport: {transport!r}")
    required = _BACKUP_REQUIRED_PER_TRANSPORT[transport]
    missing = [k for k in required if not body.get(k)]
    if missing:
        raise HTTPException(
            400,
            f"required fields missing for {transport}: {', '.join(missing)}",
        )
    return {**body, "transport": transport}


@app.post("/api/backup/credentials")
def api_backup_creds_save(body: dict):
    """Persist remote-backup credentials. Body shape varies by transport:

      smb:       {transport:"smb",       host, share, subdir?, username,
                  password, domain?}
      rsync_ssh: {transport:"rsync_ssh", host, ssh_user, ssh_key,
                  target_dir}
      rsyncd:    {transport:"rsyncd",    host, rsync_module,
                  target_subpath?, rsyncd_user, rsyncd_password}

    `transport` defaults to "smb" if omitted. Saving overwrites any
    prior config. The save itself doesn't validate connectivity — the
    UI is expected to call /api/backup/test immediately after to
    surface errors before the user leaves the form."""
    creds = _build_backup_creds_from_body(body or {})
    if not backup_creds.save(**creds):
        raise HTTPException(500, "failed to save backup credentials")
    return {"ok": True}


@app.delete("/api/backup/credentials")
def api_backup_creds_clear():
    backup_creds.clear()
    return {"ok": True}


@app.post("/api/backup/test")
async def api_backup_test(body: dict | None = None):
    """Connectivity test: write a probe file, read it back, delete it.
    Doesn't run a real backup. Returns {ok, latency_ms} on success or
    {ok: False, error: ...} on failure. Runs in a thread since the
    underlying smbclient/rsync calls block.

    If `body` includes a `host` field, the supplied creds are tested
    instead of the saved ones — lets the UI validate before persisting.
    Otherwise the saved creds are loaded and tested.
    """
    creds = None
    if body and body.get("host"):
        creds = _build_backup_creds_from_body(body)
    return await asyncio.to_thread(backup.test_connectivity, creds)


@app.get("/api/backup/discover")
async def api_backup_discover():
    """Sweep the container's local subnet for SMB hosts (port 445).
    Drives the auto-discovery hint on the Settings → Backup card when
    no credentials are saved yet. Returns:
        {"hosts": [{"ip":..., "name":..., "port":445}, ...]}
    Latency is bounded (~5s worst case on a /24). Best-effort: returns
    an empty list rather than erroring if the subnet can't be inferred.
    """
    hosts = await asyncio.to_thread(backup_discover.discover_smb_hosts)
    return {"hosts": hosts}


@app.post("/api/backup/list-shares")
async def api_backup_list_shares(body: dict):
    """Enumerate share names on a host using supplied creds. The UI uses
    this to populate the share dropdown after the user has typed host +
    username + password. Returns {ok, shares} or {ok: False, error}.

    We deliberately don't fall back to saved creds here — discovery is
    only useful while the user is actively configuring a NEW destination.
    """
    body = body or {}
    host = (body.get("host") or "").strip()
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    domain = (body.get("domain") or "WORKGROUP").strip()
    if not host or not username or not password:
        raise HTTPException(400, "host, username, password are required")
    return await asyncio.to_thread(
        backup_discover.list_shares,
        host, username, password, domain=domain,
    )


@app.post("/api/backup/list-rsync-modules")
async def api_backup_list_rsync_modules(body: dict):
    """Enumerate rsyncd modules on a server. Used by the UI to populate
    the module dropdown after the user has filled in host + creds for
    the rsyncd or rsyncd_ssh transports — same UX as Synology Hyper
    Backup's "Backup module" auto-fill. Returns {ok, modules} or
    {ok: False, error}.

    For rsyncd_ssh: needs host + ssh_port + ssh_user + ssh_password.
    For rsyncd:     needs host + rsyncd_user + rsyncd_password.
    """
    body = body or {}
    transport = (body.get("transport") or "").strip()
    if transport not in ("rsyncd", "rsyncd_ssh"):
        raise HTTPException(400, "transport must be 'rsyncd' or 'rsyncd_ssh'")
    host = (body.get("host") or "").strip()
    if not host:
        raise HTTPException(400, "host is required")
    if transport == "rsyncd_ssh":
        creds = {
            "transport": "rsyncd_ssh",
            "host": host,
            "ssh_port": int(body.get("ssh_port") or 22),
            "ssh_user": (body.get("ssh_user") or "").strip(),
            "ssh_password": body.get("ssh_password") or "",
        }
        if not creds["ssh_user"] or not creds["ssh_password"]:
            raise HTTPException(400, "ssh_user and ssh_password are required")
    else:
        creds = {
            "transport": "rsyncd",
            "host": host,
            "rsyncd_user": (body.get("rsyncd_user") or "").strip(),
            "rsyncd_password": body.get("rsyncd_password") or "",
        }
        if not creds["rsyncd_user"] or not creds["rsyncd_password"]:
            raise HTTPException(400, "rsyncd_user and rsyncd_password are required")
    return await asyncio.to_thread(backup.list_rsync_modules, creds)


@app.get("/api/backup/status")
def api_backup_status():
    """Top-level UI status: whether backups are configured, when the last
    successful run was, and the last 20 run results (success+failure).
    Cheap — reads /data/backup-status.json."""
    return backup.get_status()


@app.post("/api/backup/run")
async def api_backup_run_now():
    """Trigger a one-shot backup right now. Same code path as the
    scheduled run, including post-upload retention pruning. Returns
    the BackupResult so the UI can show inline success/failure
    without waiting for the next status poll."""
    keep = user_settings.get("backup_keep_count")
    result = await asyncio.to_thread(backup.run_backup, keep_count=keep)
    return result.as_dict()


@app.get("/api/backup/snapshots")
async def api_backup_list_snapshots():
    """List every snapshot directory on the remote share. Used by the
    Restore picker."""
    snaps = await asyncio.to_thread(backup.list_remote_snapshots)
    return {"snapshots": snaps}


@app.post("/api/backup/restore")
async def api_backup_restore(body: dict):
    """Restore a named snapshot into /data.

    Body:
      {
        "snapshot": "2026-05-02_030000",
        "scope":    {"full": true}        // OR
                    {"files": ["energy.db", "settings.json"]}
      }

    The encryption key is restored only if scope.include_key is true
    AND the manifest contains it.
    """
    body = body or {}
    snapshot = (body.get("snapshot") or "").strip()
    if not snapshot:
        raise HTTPException(400, "snapshot is required")
    scope = body.get("scope") or {"full": True}
    return await asyncio.to_thread(
        backup.run_restore,
        snapshot_dir_name=snapshot, scope=scope,
    )


# ---- fresh-install restore ----------------------------------------------
# These three endpoints are exempt from the auth middleware (see
# _AUTH_PUBLIC_PREFIXES below). They self-disable once the admin user is
# created. The UX flow on a new NAS install:
#   1. User hits the dashboard, gets redirected to /setup.
#   2. /setup page offers "Restore from backup" alongside "Create account".
#   3. If they pick restore: enter SMB creds -> test -> list snapshots ->
#      pick one -> restore -> redirect to /setup so they can sign in (the
#      restored auth.json contains their old credentials, so login works).
#
# Why a separate endpoint set instead of just exempting the main ones:
# we don't want pre-auth callers poking at /api/backup/run (which writes
# fresh data on a remote) or modifying credentials in a way that
# affects an already-set-up app.

def _require_no_user():
    if auth.has_user():
        raise HTTPException(403, "already_set_up")


@app.post("/api/backup/setup_restore/test")
async def api_backup_setup_restore_test(body: dict):
    """Pre-auth connectivity test. Same logic as /api/backup/test but
    only works on a fresh install. Accepts the same per-transport body
    shape as /api/backup/credentials."""
    _require_no_user()
    creds = _build_backup_creds_from_body(body or {})
    return await asyncio.to_thread(backup.test_connectivity, creds)


@app.post("/api/backup/setup_restore/snapshots")
async def api_backup_setup_restore_snapshots(body: dict):
    """Pre-auth snapshot listing."""
    _require_no_user()
    creds = _build_backup_creds_from_body(body or {})
    snaps = await asyncio.to_thread(backup.list_remote_snapshots, creds)
    return {"snapshots": snaps}


@app.post("/api/backup/setup_restore/restore")
async def api_backup_setup_restore_run(body: dict):
    """Pre-auth restore. Drops the snapshot into /data and persists the
    creds for the daily backup loop. After this returns ok=True the
    UI redirects to /login (the restored auth.json has the old user)."""
    _require_no_user()
    body = body or {}
    snapshot = (body.get("snapshot") or "").strip()
    if not snapshot:
        raise HTTPException(400, "snapshot is required")
    creds = _build_backup_creds_from_body(body)
    scope = body.get("scope") or {"full": True}
    result = await asyncio.to_thread(
        backup.run_restore,
        snapshot_dir_name=snapshot, scope=scope, creds=creds,
    )
    if result.get("ok"):
        # Persist the same creds so the daily loop can keep
        # backing up to the same destination after the user signs in.
        backup_creds.save(**creds)
    return result


# Static UI
@app.get("/")
def index():
    return FileResponse(
        WEB_DIR / "index.html",
        headers={"Cache-Control": "no-cache"},
    )


# PWA manifest + service worker MUST live at the site root for the browser
# to honor them as PWA assets — `/static/sw.js` would have a scope limited
# to `/static/`, breaking the install + offline-shell flow.
@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(WEB_DIR / "manifest.webmanifest",
                        media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    return FileResponse(
        WEB_DIR / "sw.js",
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


# Wrap StaticFiles to send `Cache-Control: no-cache` so caching CDNs (e.g.
# Cloudflare in front of a Tunnel) revalidate every request instead of
# happily serving 14-hour-old CSS after a deploy. ETag handling already
# makes revalidation cheap — `no-cache` doesn't mean "don't store", just
# "always check with origin first".
class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):  # type: ignore[override]
        resp = await super().get_response(path, scope)
        qs = scope.get("query_string") or b""
        if "cache-control" not in {k.lower() for k in resp.headers.keys()}:
            if b"v=" in qs:
                resp.headers["Cache-Control"] = "public, max-age=3600, stale-while-revalidate=86400"
            else:
                resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", _NoCacheStaticFiles(directory=WEB_DIR), name="static")


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "0.0.0.0")
    uvicorn.run(app, host=host, port=port, log_level="info")
