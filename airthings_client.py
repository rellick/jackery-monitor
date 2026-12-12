"""
Airthings Cloud REST API Client for Radon & Indoor Air Quality (IAQ) Monitors.

Supports Airthings View Plus, View Radon, Wave Plus, Wave Radon (1st/2nd gen),
Wave Mini, Corentium Home 2, and Hub-connected devices via the official
Airthings Consumer/Enterprise Ext API (https://ext-api.airthings.com/v1/).

Authentication: OAuth2 client_credentials flow against
https://accounts-api.airthings.com/v1/token
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

import httpx

from http_pool import shared_async_client

import airthings_creds

log = logging.getLogger("airthings_client")

TOKEN_URL = "https://accounts-api.airthings.com/v1/token"
API_BASE = "https://ext-api.airthings.com/v1"
CACHE_PATH = os.environ.get("JACKERY_AIRTHINGS_CACHE_FILE", "/data/airthings-cache.json")

# Conversion constant: 1 pCi/L = 37 Bq/m³
BQ_PER_PCI = 37.0

# Health Canada / WHO Radon thresholds (Bq/m³)
RADON_FAIR_THRESHOLD_BQ = 100.0  # WHO reference level (100 Bq/m³ ~ 2.7 pCi/L)
RADON_HIGH_THRESHOLD_BQ = 200.0  # Health Canada action guideline (200 Bq/m³ ~ 5.4 pCi/L)

DEVICE_TYPE_LABELS: dict[str, str] = {
    "VIEW_PLUS": "Airthings View Plus",
    "VIEW_RADON": "Airthings View Radon",
    "VIEW_POLLUTION": "Airthings View Pollution",
    "WAVE_PLUS": "Airthings Wave Plus",
    "WAVE_RADON": "Airthings Wave Radon",
    "WAVE_GEN2": "Airthings Wave Radon (2e gén.)",
    "WAVE": "Airthings Wave",
    "WAVE_MINI": "Airthings Wave Mini",
    "CORENTIUM_HOME": "Airthings Corentium Home",
    "HUB": "Airthings Hub",
}


def bq_to_pci(bq: float | None) -> float | None:
    if bq is None:
        return None
    try:
        return round(float(bq) / BQ_PER_PCI, 2)
    except (TypeError, ValueError):
        return None


def classify_radon_bq(bq: float | None) -> str:
    """Classify radon level in Bq/m³: 'good' (<100), 'fair' (100-199), 'high' (>=200), or 'unknown'."""
    if bq is None:
        return "unknown"
    try:
        val = float(bq)
    except (TypeError, ValueError):
        return "unknown"
    if val >= RADON_HIGH_THRESHOLD_BQ:
        return "high"
    if val >= RADON_FAIR_THRESHOLD_BQ:
        return "fair"
    return "good"


radon_status_from_bq = classify_radon_bq


def classify_co2_ppm(co2: float | None) -> str:
    """Classify CO2 in ppm: 'good' (<800), 'fair' (800-999), 'high' (>=1000)."""
    if co2 is None:
        return "unknown"
    try:
        val = float(co2)
    except (TypeError, ValueError):
        return "unknown"
    if val >= 1000.0:
        return "high"
    if val >= 800.0:
        return "fair"
    return "good"


def classify_voc_ppb(voc: float | None) -> str:
    """Classify airborne VOC in ppb: 'good' (<250), 'fair' (250-1999), 'high' (>=2000)."""
    if voc is None:
        return "unknown"
    try:
        val = float(voc)
    except (TypeError, ValueError):
        return "unknown"
    if val >= 2000.0:
        return "high"
    if val >= 250.0:
        return "fair"
    return "good"


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return round(float(val), 2)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _infer_location_id(
    dev_id: str,
    api_location_name: str,
    segment_name: str,
    default_location_id: str,
    overrides: dict[str, str],
) -> str:
    if dev_id in overrides:
        return overrides[dev_id]
    combined = f"{api_location_name} {segment_name}".lower()
    if any(k in combined for k in ("chalet", "cottage", "camp")):
        return "chalet"
    if any(k in combined for k in ("maison", "home", "house", "principale")):
        return "maison"
    return default_location_id or "maison"


class AirthingsClient:
    """Async client for Airthings Cloud API with token & device state caching."""

    def __init__(self) -> None:
        self._devices_by_id: dict[str, dict[str, Any]] = {}
        self._tokens: dict[str, dict[str, Any]] = {}  # client_id -> {access_token, expires_at}
        self._lock = asyncio.Lock()
        self.last_poll_ts: float = 0.0
        self.last_error: str | None = None
        self._load_cache_from_disk()

    def _load_cache_from_disk(self) -> None:
        try:
            with open(CACHE_PATH) as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("devices"), list):
                overrides = airthings_creds.load_device_locations()
                for d in data["devices"]:
                    if isinstance(d, dict) and d.get("id"):
                        dev_id = str(d["id"])
                        if dev_id in overrides:
                            d["location_id"] = overrides[dev_id]
                        self._devices_by_id[dev_id] = d
                self.last_poll_ts = float(data.get("last_poll_ts") or 0.0)
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("Failed to load airthings cache from %s: %s", CACHE_PATH, e)

    def _save_cache_to_disk(self) -> None:
        try:
            os.makedirs(os.path.dirname(CACHE_PATH) or ".", exist_ok=True)
            tmp = CACHE_PATH + ".tmp"
            payload = {
                "last_poll_ts": self.last_poll_ts,
                "devices": list(self._devices_by_id.values()),
            }
            with open(tmp, "w") as f:
                json.dump(payload, f)
            os.replace(tmp, CACHE_PATH)
        except Exception as e:
            log.debug("Failed to save airthings cache: %s", e)

    def get_cached_devices(self, location_id: str | None = None) -> list[dict[str, Any]]:
        """Return list of normalized Airthings devices (optionally filtered by location_id)."""
        overrides = airthings_creds.load_device_locations()
        devices = []
        for dev_id, dev in self._devices_by_id.items():
            d = dict(dev)
            if dev_id in overrides:
                d["location_id"] = overrides[dev_id]
            if location_id and d.get("location_id") != location_id.strip().lower():
                continue
            devices.append(d)
        devices.sort(key=lambda x: (str(x.get("location_id", "")), str(x.get("name", ""))))
        return devices

    def set_device_location(self, device_id: str, location_id: str) -> dict[str, Any] | None:
        """Update location_id ('maison' or 'chalet') for a cached Airthings device."""
        raw_id = str(device_id or "").strip()
        if raw_id.startswith("airthings_"):
            raw_id = raw_id[len("airthings_"):]
        loc = str(location_id or "").strip().lower()
        if not raw_id or loc not in ("maison", "chalet"):
            return None
        airthings_creds.save_device_location(raw_id, loc)
        if raw_id in self._devices_by_id:
            self._devices_by_id[raw_id]["location_id"] = loc
            self._save_cache_to_disk()
            return dict(self._devices_by_id[raw_id])
        return {"id": raw_id, "location_id": loc}

    async def _get_access_token(
        self,
        client: httpx.AsyncClient,
        client_id: str,
        client_secret: str,
        force_refresh: bool = False,
    ) -> str:
        cid = client_id.strip()
        csec = client_secret.strip()
        now = time.time()
        cached = self._tokens.get(cid)
        if not force_refresh and cached and cached.get("expires_at", 0) > now + 60:
            return str(cached["access_token"])

        # Method 1 (Official Airthings standard): HTTP Basic Auth + form-urlencoded data
        # POST https://accounts-api.airthings.com/v1/token
        # Auth: Basic (client_id, client_secret)
        # Body: grant_type=client_credentials&scope=read:device:current_values
        form_payload = {
            "grant_type": "client_credentials",
            "scope": "read:device:current_values",
        }
        resp = await client.post(
            TOKEN_URL,
            data=form_payload,
            auth=(cid, csec),
            headers={"Accept": "application/json"},
            timeout=15.0,
        )

        # Fallback 1: Form body credentials without Basic Auth
        if resp.status_code != 200:
            log.info("Airthings Basic Auth returned %d (%s), trying form body...", resp.status_code, resp.text[:120])
            body_payload = {
                "grant_type": "client_credentials",
                "client_id": cid,
                "client_secret": csec,
                "scope": "read:device:current_values",
            }
            resp_body = await client.post(
                TOKEN_URL,
                data=body_payload,
                headers={"Accept": "application/json"},
                timeout=15.0,
            )
            if resp_body.status_code == 200:
                resp = resp_body
            else:
                # Fallback 2: JSON payload
                resp_json = await client.post(
                    TOKEN_URL,
                    json=body_payload,
                    headers={"Accept": "application/json"},
                    timeout=15.0,
                )
                if resp_json.status_code == 200:
                    resp = resp_json

        body_text = resp.text
        if resp.status_code != 200:
            log.warning("Airthings OAuth token error (%d): %s", resp.status_code, body_text)
            err_msg = body_text
            try:
                err_data = resp.json()
                if isinstance(err_data, dict):
                    err_msg = err_data.get("error_description") or err_data.get("error") or body_text
            except Exception:
                pass
            raise RuntimeError(
                f"Erreur OAuth Airthings ({resp.status_code}): {err_msg}"
            )
        data = resp.json()
        token = str(data.get("access_token") or "").strip()
        if not token:
            raise RuntimeError("Airthings OAuth response missing access_token")
        expires_in = float(data.get("expires_in") or 3600)
        self._tokens[cid] = {
            "access_token": token,
            "expires_at": now + expires_in,
        }
        return token

    async def test_credentials(
        self, client_id: str, client_secret: str
    ) -> tuple[bool, str, int]:
        """Validate Client ID & Secret against Airthings API and return (ok, msg, device_count)."""
        try:
            async with shared_async_client(scope="airthings", timeout=15.0, httpx_mod=httpx) as client:
                token = await self._get_access_token(
                    client, client_id, client_secret, force_refresh=True
                )
                resp = await client.get(
                    f"{API_BASE}/devices",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                )
                if resp.status_code != 200:
                    txt = resp.text
                    return False, f"Erreur API Airthings ({resp.status_code}): {txt[:160]}", 0
                data = resp.json()
                devs = data.get("devices") if isinstance(data, dict) else []
                count = len(devs) if isinstance(devs, list) else 0
                return True, f"Connexion réussie ({count} appareil(s) Airthings détecté(s))", count
        except Exception as e:
            return False, str(e), 0

    def _normalize_device(
        self,
        dev_meta: dict[str, Any],
        sample_data: dict[str, Any],
        default_location_id: str,
        overrides: dict[str, str],
        prev_dev: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dev_id = str(dev_meta.get("id") or "").strip()
        raw_type = str(dev_meta.get("deviceType") or "AIRTHINGS").strip().upper()
        model_label = DEVICE_TYPE_LABELS.get(raw_type, raw_type.replace("_", " ").title())

        segment = dev_meta.get("segment") if isinstance(dev_meta.get("segment"), dict) else {}
        loc_obj = dev_meta.get("location") if isinstance(dev_meta.get("location"), dict) else {}
        segment_name = str(segment.get("name") or "").strip()
        api_loc_name = str(loc_obj.get("name") or "").strip()

        name = segment_name or api_loc_name or f"{model_label} ({dev_id[-4:]})"
        location_id = _infer_location_id(
            dev_id, api_loc_name, segment_name, default_location_id, overrides
        )

        # Merge previous sample values if current sample_data is partial
        if isinstance(sample_data, dict) and isinstance(sample_data.get("data"), dict):
            sample_data = sample_data["data"]
        prev_samples = (prev_dev or {}).get("raw_samples") if isinstance(prev_dev, dict) else {}
        if not isinstance(prev_samples, dict):
            prev_samples = {}
        merged_samples = {**prev_samples, **(sample_data or {})}

        radon_st_bq = _to_float(merged_samples.get("radonShortTermAvg"))
        radon_lt_bq = _to_float(merged_samples.get("radonLongTermAvg"))
        # If API device only returns radonShortTermAvg in /latest-samples, preserve long-term if known
        # or provide short-term as estimate with explicit flag
        has_native_lt = radon_lt_bq is not None
        if radon_lt_bq is None and radon_st_bq is not None:
            radon_lt_bq = radon_st_bq

        radon_st_pci = bq_to_pci(radon_st_bq)
        radon_lt_pci = bq_to_pci(radon_lt_bq)

        temp_c = _to_float(merged_samples.get("temp"))
        humidity_pct = _to_float(merged_samples.get("humidity"))
        co2_ppm = _to_float(merged_samples.get("co2"))
        voc_ppb = _to_float(merged_samples.get("voc"))
        pm1_ugm3 = _to_float(merged_samples.get("pm1"))
        pm25_ugm3 = _to_float(merged_samples.get("pm25"))
        pressure_hpa = _to_float(merged_samples.get("pressure"))
        battery_pct = _to_int(merged_samples.get("battery"))
        sample_time = _to_int(merged_samples.get("time"))
        relay_type = str(merged_samples.get("relayDeviceType") or "").strip()

        now = time.time()
        # Consider online if sample was reported within last 3 hours or if it's an active hub/device
        if sample_time:
            online = (now - sample_time) < 10800
        else:
            online = bool(segment.get("active", True))

        radon_status = classify_radon_bq(radon_st_bq)
        co2_status = classify_co2_ppm(co2_ppm)
        voc_status = classify_voc_ppb(voc_ppb)

        # Overall IAQ status: worst of radon, co2, voc
        status_rank = {"good": 0, "unknown": 0, "fair": 1, "high": 2}
        worst_rank = max(
            status_rank.get(radon_status, 0),
            status_rank.get(co2_status, 0),
            status_rank.get(voc_status, 0),
        )
        overall_status = (
            "high" if worst_rank == 2 else "fair" if worst_rank == 1 else "good"
        )

        sensors_list = dev_meta.get("sensors") if isinstance(dev_meta.get("sensors"), list) else []

        return {
            "id": dev_id,
            "device_sn": f"airthings_{dev_id}",
            "name": name,
            "room_name": segment_name or name,
            "api_location_name": api_loc_name,
            "device_type": raw_type,
            "model": model_label,
            "location_id": location_id,
            "online": online,
            "battery_pct": battery_pct,
            "radon_short_term_bq": radon_st_bq,
            "radon_long_term_bq": radon_lt_bq,
            "has_native_long_term": has_native_lt,
            "radon_short_term_pci": radon_st_pci,
            "radon_long_term_pci": radon_lt_pci,
            "radon_status": radon_status,
            "temp_c": temp_c,
            "humidity_pct": humidity_pct,
            "co2_ppm": co2_ppm,
            "co2_status": co2_status,
            "voc_ppb": voc_ppb,
            "voc_status": voc_status,
            "pm1_ugm3": pm1_ugm3,
            "pm25_ugm3": pm25_ugm3,
            "pressure_hpa": pressure_hpa,
            "overall_status": overall_status,
            "sensors": sensors_list,
            "relay_device_type": relay_type,
            "last_sample_ts": sample_time or int(now),
            "last_update_ts": int(now),
            "raw_samples": merged_samples,
        }

    async def poll_all_locations(self) -> list[dict[str, Any]]:
        """Poll all configured Airthings accounts and update cached devices."""
        all_creds = airthings_creds.load_all()
        if not all_creds:
            return []

        async with self._lock:
            overrides = airthings_creds.load_device_locations()
            seen_client_ids: set[str] = set()
            updated_devices: dict[str, dict[str, Any]] = dict(self._devices_by_id)

            async with shared_async_client(scope="airthings", timeout=20.0, httpx_mod=httpx) as client:
                for loc_id, cred in all_creds.items():
                    cid = str(cred.get("client_id") or "").strip()
                    csec = str(cred.get("client_secret") or "").strip()
                    if not cid or not csec or cid in seen_client_ids:
                        continue
                    seen_client_ids.add(cid)

                    try:
                        token = await self._get_access_token(client, cid, csec)
                        headers = {
                            "Authorization": f"Bearer {token}",
                            "Accept": "application/json",
                        }
                        resp = await client.get(
                            f"{API_BASE}/devices",
                            headers=headers,
                        )
                        if resp.status_code == 401:
                            token = await self._get_access_token(
                                client, cid, csec, force_refresh=True
                            )
                            headers["Authorization"] = f"Bearer {token}"
                            resp = await client.get(
                                f"{API_BASE}/devices",
                                headers=headers,
                            )
                        if resp.status_code != 200:
                            txt = resp.text
                            self.last_error = f"HTTP {resp.status_code}: {txt[:160]}"
                            log.warning("Airthings /devices failed: %s", self.last_error)
                            continue
                        payload = resp.json()

                        dev_list = payload.get("devices") if isinstance(payload, dict) else []
                        if not isinstance(dev_list, list):
                            continue

                        for dev_meta in dev_list:
                            if not isinstance(dev_meta, dict):
                                continue
                            dev_id = str(dev_meta.get("id") or "").strip()
                            if not dev_id:
                                continue
                            raw_type = str(dev_meta.get("deviceType") or "").upper()
                            sensors = dev_meta.get("sensors") or []

                            sample_data: dict[str, Any] = {}
                            if raw_type != "HUB" and len(sensors) > 0:
                                try:
                                    sresp = await client.get(
                                        f"{API_BASE}/devices/{dev_id}/latest-samples",
                                        headers=headers,
                                    )
                                    if sresp.status_code == 200:
                                        sjson = sresp.json()
                                        if isinstance(sjson, dict) and isinstance(
                                            sjson.get("data"), dict
                                        ):
                                            sample_data = sjson["data"]
                                        elif isinstance(sjson, dict):
                                            sample_data = sjson
                                except Exception as se:
                                    log.warning(
                                        "Airthings latest-samples failed for %s: %s", dev_id, se
                                    )

                            norm = self._normalize_device(
                                dev_meta,
                                sample_data,
                                default_location_id=loc_id,
                                overrides=overrides,
                                prev_dev=updated_devices.get(dev_id),
                            )
                            updated_devices[dev_id] = norm

                        self.last_error = None
                        self.last_poll_ts = time.time()
                    except Exception as e:
                        self.last_error = str(e)
                        log.warning("Airthings poll error for %s: %s", loc_id, e)

            self._devices_by_id = updated_devices
            self._save_cache_to_disk()
            return self.get_cached_devices()
