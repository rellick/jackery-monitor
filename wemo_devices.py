"""Persisted registry of Belkin WeMo plugs discovered or manually added.

Mirrors kasa_devices.py with WeMo-specific fields (UPnP port, serial,
firmware, optional user-configured estimated_watts for non-metering plugs
like F7C063) and MAC/serial reconciliation if DHCP assigns a new IP.

Storage: /data/wemo_devices.json.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

log = logging.getLogger("wemo_devices")

DEVICES_PATH = os.environ.get("JACKERY_WEMO_DEVICES_FILE", "/data/wemo_devices.json")


class WemoRegistry:
    def __init__(self) -> None:
        self.devices: list[dict] = []
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        try:
            with open(DEVICES_PATH) as f:
                data = json.load(f)
            self.devices = list(data.get("devices") or [])
        except FileNotFoundError:
            self.devices = []
        except Exception as e:
            log.warning("wemo devices file %s unreadable: %s; starting empty",
                        DEVICES_PATH, e)
            self.devices = []

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(DEVICES_PATH) or ".", exist_ok=True)
            tmp = DEVICES_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"devices": self.devices}, f, indent=2)
            os.replace(tmp, DEVICES_PATH)
        except Exception as e:
            log.error("failed to save wemo devices: %s", e)

    def list_devices(self, jackery_device_sn: str | None = None) -> list[dict]:
        if jackery_device_sn is None:
            return list(self.devices)
        return [
            d for d in self.devices
            if not d.get("jackery_device_sn")
            or d.get("jackery_device_sn") == jackery_device_sn
        ]

    def get(self, host: str) -> dict | None:
        target = (host or "").strip()
        return next((d for d in self.devices if d.get("host") == target), None)

    def get_by_identity(self, *, mac: str | None = None,
                        serial: str | None = None) -> dict | None:
        norm_mac = (mac or "").lower().replace(":", "").strip()
        norm_ser = (serial or "").upper().strip()
        for d in self.devices:
            d_mac = (d.get("mac") or "").lower().replace(":", "").strip()
            d_ser = (d.get("serial") or "").upper().strip()
            if norm_mac and d_mac and norm_mac == d_mac:
                return d
            if norm_ser and d_ser and norm_ser == d_ser:
                return d
        return None

    def get_device_sn(self, d: dict | str) -> str:
        """Derive standard device_sn (e.g. wemo_302303f3bf78 or wemo_192_168_86_39)."""
        if isinstance(d, str):
            dev = self.get(d)
            if dev:
                d = dev
            else:
                return f"wemo_{d.replace('.', '_')}"
        mac = d.get("mac")
        if mac:
            return f"wemo_{mac.lower().replace(':', '')}"
        serial = d.get("serial")
        if serial:
            return f"wemo_{serial.lower()}"
        host = d.get("host") or "unknown"
        return f"wemo_{host.replace('.', '_')}"

    def upsert(
        self,
        host: str,
        alias: str = "",
        port: int | None = None,
        model: str | None = None,
        type_: str | None = None,
        mark_tested: bool = False,
        jackery_device_sn: str | None = None,
        location_id: str | None = None,
        mac: str | None = None,
        serial: str | None = None,
        firmware: str | None = None,
        estimated_watts: float | None = None,
        clear_estimated_watts: bool = False,
    ) -> dict:
        host = (host or "").strip()
        if not host:
            raise ValueError("host is required")
        alias = (alias or "").strip() or host
        now = time.time()
        normalised_assignment = (
            None if jackery_device_sn is None
            else (jackery_device_sn.strip() or None)
        )

        # Prefer matching by exact host; fall back to MAC/serial so DHCP IP
        # changes update the existing record rather than creating duplicates.
        existing = self.get(host) or self.get_by_identity(mac=mac, serial=serial)
        if existing:
            existing["host"] = host
            if alias and (alias != host or not existing.get("alias")):
                existing["alias"] = alias
            if port is not None:
                existing["port"] = int(port)
            if model is not None:
                existing["model"] = model
            if type_ is not None:
                existing["type"] = type_
            if mac is not None:
                existing["mac"] = mac
            if serial is not None:
                existing["serial"] = serial
            if firmware is not None:
                existing["firmware"] = firmware
            if mark_tested:
                existing["last_tested"] = now
            if jackery_device_sn is not None:
                existing["jackery_device_sn"] = normalised_assignment
            if location_id is not None:
                existing["location_id"] = location_id.strip() or "maison"
            if clear_estimated_watts:
                existing["estimated_watts"] = None
            elif estimated_watts is not None:
                existing["estimated_watts"] = max(0.0, float(estimated_watts))
        else:
            existing = {
                "host": host,
                "port": int(port) if port else 49153,
                "alias": alias,
                "model": model,
                "type": type_ or "Plug",
                "mac": mac,
                "serial": serial,
                "firmware": firmware,
                "estimated_watts": (
                    max(0.0, float(estimated_watts))
                    if estimated_watts is not None and not clear_estimated_watts
                    else None
                ),
                "added": now,
                "last_tested": now if mark_tested else None,
                "jackery_device_sn": normalised_assignment,
                "location_id": (location_id or "maison").strip() or "maison",
            }
            self.devices.append(existing)
        self._save()
        return existing

    def rename(self, host: str, alias: str) -> dict | None:
        """Update a saved plug's friendly alias and persist to disk."""
        clean_alias = (alias or "").strip()
        if not clean_alias:
            raise ValueError("alias is required")
        d = self.get(host)
        if not d:
            return None
        d["alias"] = clean_alias
        self._save()
        return d

    def delete(self, host: str) -> bool:
        before = len(self.devices)
        self.devices = [d for d in self.devices if d.get("host") != host]
        changed = len(self.devices) != before
        if changed:
            self._save()
        return changed

    def hosts_in_use(self, rules: list[dict]) -> set[str]:
        return {r.get("wemo_host") for r in (rules or []) if r.get("wemo_host")}

    def update_probe(
        self,
        host: str,
        *,
        success: bool,
        is_on: bool | None = None,
        error: str | None = None,
        model: str | None = None,
        alias: str | None = None,
        power_w: float | None = None,
        type_: str | None = None,
        mac: str | None = None,
        port: int | None = None,
        serial: str | None = None,
        firmware: str | None = None,
    ) -> dict | None:
        d = self.get(host) or self.get_by_identity(mac=mac, serial=serial)
        if not d:
            return None
        now = time.time()
        if success:
            d["host"] = host
            d["last_seen_ts"] = now
            d["last_error"] = None
            d["consecutive_failures"] = 0
            if port is not None:
                d["port"] = int(port)
            if is_on is not None:
                d["last_known_is_on"] = bool(is_on)
            if power_w is not None:
                d["power_w"] = float(power_w)
            if type_ and not d.get("type"):
                d["type"] = type_
            if mac and not d.get("mac"):
                d["mac"] = mac
            if serial and not d.get("serial"):
                d["serial"] = serial
            if firmware:
                d["firmware"] = firmware
            if model and not d.get("model"):
                d["model"] = model
            # Keep user-edited alias; only populate if empty or equal to raw host.
            if alias and (not d.get("alias") or d.get("alias") == d.get("host")):
                d["alias"] = alias
        else:
            d["last_error"] = (str(error)[:240] if error else "probe failed")
            d["consecutive_failures"] = (d.get("consecutive_failures") or 0) + 1
            d["last_failed_ts"] = now
        self._save()
        return d

    def effective_power(self, d: dict) -> tuple[float | None, bool]:
        """Return (watts, is_estimated) for UI & telemetry."""
        if d.get("power_w") is not None:
            return float(d["power_w"]), False
        est = d.get("estimated_watts")
        if est is not None and float(est) > 0:
            is_on = bool(d.get("last_known_is_on"))
            return (float(est) if is_on else 0.0), True
        return None, False

    def status_of(self, d: dict) -> str:
        if (d.get("consecutive_failures") or 0) > 0:
            return "offline"
        if d.get("last_seen_ts"):
            return "online"
        return "unknown"

    def is_online(self, d: dict) -> bool:
        return self.status_of(d) == "online"

    def offline_count(self) -> int:
        return sum(1 for d in self.devices if self.status_of(d) == "offline")
