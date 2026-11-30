"""Persisted registry of myQ garage doors monitored and controlled by Vigie.

Mirrors `kasa_devices.py` and `wemo_devices.py` so garage doors live
alongside smart plugs and wall switches in the unified Plugs & Switches tab,
while tracking door-specific state (`open`, `closed`, `closing`, `stopped`,
`unknown`), state transition timestamps, optional IFTTT Maker close event
names, and processed IMAP email Message-IDs.

Storage: /data/myq_devices.json.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import unicodedata
from typing import Any

log = logging.getLogger("myq_devices")

DEVICES_PATH = os.environ.get("JACKERY_MYQ_DEVICES_FILE", "/data/myq_devices.json")
VALID_STATES = ("closed", "open", "closing", "opening", "stopped", "unknown")
MAX_SEEN_EMAIL_IDS = 400


def _slugify(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    ascii_text = norm.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_text).strip("_")
    return slug[:48] or "garage"


def _norm_match_key(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    ascii_text = norm.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", ascii_text).strip()


class MyQRegistry:
    def __init__(self) -> None:
        self.devices: list[dict[str, Any]] = []
        self.seen_email_ids: list[str] = []
        self.last_poll_ts: float | None = None
        self.last_poll_error: str | None = None
        self._lock = asyncio.Lock()
        self._load()

    def _load(self) -> None:
        try:
            with open(DEVICES_PATH, encoding="utf-8") as f:
                data = json.load(f)
            self.devices = list(data.get("devices") or [])
            self.seen_email_ids = list(data.get("seen_email_ids") or [])[-MAX_SEEN_EMAIL_IDS:]
            self.last_poll_ts = data.get("last_poll_ts")
            self.last_poll_error = data.get("last_poll_error")
        except FileNotFoundError:
            self.devices = []
            self.seen_email_ids = []
        except Exception as e:
            log.warning("myQ devices file %s unreadable: %s; starting empty", DEVICES_PATH, e)
            self.devices = []
            self.seen_email_ids = []

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(DEVICES_PATH) or ".", exist_ok=True)
            tmp = DEVICES_PATH + ".tmp"
            payload = {
                "devices": self.devices,
                "seen_email_ids": self.seen_email_ids[-MAX_SEEN_EMAIL_IDS:],
                "last_poll_ts": self.last_poll_ts,
                "last_poll_error": self.last_poll_error,
            }
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            os.replace(tmp, DEVICES_PATH)
        except Exception as e:
            log.error("Failed to save myQ devices: %s", e)

    def list_devices(self, jackery_device_sn: str | None = None) -> list[dict[str, Any]]:
        if jackery_device_sn is None:
            return list(self.devices)
        return [
            d for d in self.devices
            if not d.get("jackery_device_sn")
            or d.get("jackery_device_sn") == jackery_device_sn
        ]

    def get(self, door_id: str) -> dict[str, Any] | None:
        target = (door_id or "").strip()
        if not target:
            return None
        if target.startswith("myq_"):
            alt = target[4:]
        else:
            alt = target
        return next(
            (d for d in self.devices if d.get("id") in (target, alt)),
            None,
        )

    def get_device_sn(self, d: dict[str, Any] | str) -> str:
        if isinstance(d, str):
            found = self.get(d)
            if found:
                return f"myq_{found['id']}"
            clean = d[4:] if d.startswith("myq_") else d
            return f"myq_{_slugify(clean)}"
        door_id = str(d.get("id") or _slugify(d.get("alias") or "garage"))
        return f"myq_{door_id}"

    def _unique_id(self, base_slug: str) -> str:
        existing_ids = {d.get("id") for d in self.devices}
        if base_slug not in existing_ids:
            return base_slug
        idx = 2
        while f"{base_slug}_{idx}" in existing_ids:
            idx += 1
        return f"{base_slug}_{idx}"

    def upsert(
        self,
        *,
        door_id: str | None = None,
        alias: str = "",
        myq_name: str | None = None,
        location_id: str | None = None,
        ifttt_close_event: str | None = None,
        motor_watts: float | None = None,
        clear_motor_watts: bool = False,
        initial_state: str | None = None,
        jackery_device_sn: str | None = None,
    ) -> dict[str, Any]:
        clean_alias = (alias or "").strip()
        clean_myq_name = (myq_name or "").strip() if myq_name is not None else None
        if not clean_alias and clean_myq_name:
            clean_alias = clean_myq_name
        if not clean_alias and not door_id:
            raise ValueError("Le nom de la porte de garage est requis.")

        now = time.time()
        norm_assignment = (
            None if jackery_device_sn is None
            else (jackery_device_sn.strip() or None)
        )

        existing = self.get(door_id) if door_id else None
        if existing:
            if clean_alias:
                existing["alias"] = clean_alias
            if myq_name is not None:
                existing["myq_name"] = clean_myq_name or ""
            if location_id is not None:
                existing["location_id"] = (location_id or "maison").strip().lower() or "maison"
            if ifttt_close_event is not None:
                existing["ifttt_close_event"] = ifttt_close_event.strip()
            if jackery_device_sn is not None:
                existing["jackery_device_sn"] = norm_assignment
            if clear_motor_watts:
                existing["motor_watts"] = None
            elif motor_watts is not None:
                existing["motor_watts"] = max(0.0, float(motor_watts))
            if initial_state and initial_state in VALID_STATES:
                if existing.get("door_state") != initial_state:
                    existing["door_state"] = initial_state
                    existing["last_changed_ts"] = now
                    existing["last_seen_ts"] = now
                    existing["last_event_source"] = "manual"
        else:
            base = _slugify(door_id or clean_alias or clean_myq_name or "garage")
            new_id = self._unique_id(base)
            state_val = (
                initial_state if initial_state in VALID_STATES else "unknown"
            )
            existing = {
                "id": new_id,
                "alias": clean_alias or new_id,
                "myq_name": clean_myq_name if clean_myq_name is not None else "",
                "model": "Chamberlain / LiftMaster myQ",
                "type": "GarageDoor",
                "location_id": (location_id or "maison").strip().lower() or "maison",
                "ifttt_close_event": (ifttt_close_event or "").strip(),
                "motor_watts": (
                    max(0.0, float(motor_watts))
                    if motor_watts is not None and not clear_motor_watts
                    else 350.0
                ),
                "jackery_device_sn": norm_assignment,
                "door_state": state_val,
                "added": now,
                "last_changed_ts": None,
                "last_seen_ts": now if state_val != "unknown" else None,
                "last_event_source": "initial" if state_val != "unknown" else None,
                "last_event_summary": None,
                "last_error": None,
                "consecutive_failures": 0,
            }
            self.devices.append(existing)

        self._save()
        return existing

    def rename(self, door_id: str, alias: str) -> dict[str, Any] | None:
        clean_alias = (alias or "").strip()
        if not clean_alias:
            raise ValueError("Le nom est requis.")
        d = self.get(door_id)
        if not d:
            return None
        d["alias"] = clean_alias
        self._save()
        return d

    def delete(self, door_id: str) -> bool:
        target = self.get(door_id)
        if not target:
            return False
        tid = target.get("id")
        before = len(self.devices)
        self.devices = [d for d in self.devices if d.get("id") != tid]
        changed = len(self.devices) != before
        if changed:
            self._save()
        return changed

    def match_door(self, extracted_name: str, full_text: str = "") -> dict[str, Any] | None:
        """Match an extracted door name from a myQ alert email or webhook
        against registered doors (case- and accent-insensitive)."""
        if not self.devices:
            return None

        cand_key = _norm_match_key(extracted_name)
        text_key = _norm_match_key(full_text)

        # 1. Exact normalized match on id, myq_name, or alias
        if cand_key:
            for d in self.devices:
                keys = [
                    _norm_match_key(d.get("id") or ""),
                    _norm_match_key(d.get("myq_name") or ""),
                    _norm_match_key(d.get("alias") or ""),
                ]
                if cand_key in [k for k in keys if k]:
                    return d

        # 2. Substring match (longest configured name wins to disambiguate
        #    e.g. "Porte double" vs "Porte")
        best: tuple[int, dict[str, Any]] | None = None
        haystack = f"{cand_key} {text_key}".strip()
        for d in self.devices:
            for raw_k in (d.get("myq_name"), d.get("alias")):
                k = _norm_match_key(raw_k or "")
                if len(k) >= 3 and (
                    (cand_key and (k in cand_key or cand_key in k))
                    or (haystack and k in haystack)
                ):
                    score = len(k)
                    if best is None or score > best[0]:
                        best = (score, d)
        if best is not None:
            return best[1]

        # 3. Single-door convenience fallback: if only one garage door is
        #    configured and has no conflicting explicit myq_name, route
        #    generic myQ alerts (e.g. "Garage Door" vs "Porte de garage") to it.
        if len(self.devices) == 1:
            only = self.devices[0]
            explicit_myq = _norm_match_key(only.get("myq_name") or "")
            if not explicit_myq or not cand_key:
                return only

        return None

    def record_state_event(
        self,
        door_id: str,
        new_state: str,
        *,
        event_ts: float | None = None,
        source: str = "imap",
        summary: str | None = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Record a door state observation. Returns (device, changed).

        Ignores out-of-order historical events older than `last_changed_ts`.
        Preserves `last_changed_ts` when the state is unchanged (e.g. a
        "remained open" reminder email) so open-duration timers stay exact.
        """
        d = self.get(door_id)
        if not d:
            return None, False
        norm_state = (new_state or "").strip().lower()
        if norm_state not in VALID_STATES:
            return d, False

        now = time.time()
        ts = float(event_ts) if event_ts else now
        prev_changed = d.get("last_changed_ts")
        if prev_changed and ts < (float(prev_changed) - 2.0) and source == "imap":
            # Historical email older than a newer known transition — skip.
            return d, False

        prev_state = d.get("door_state") or "unknown"
        state_changed = prev_state != norm_state

        d["door_state"] = norm_state
        if state_changed or not prev_changed:
            d["last_changed_ts"] = ts
            if norm_state in ("open", "closed", "closing", "opening"):
                d["last_motion_ts"] = ts
        if norm_state != "closing":
            d.pop("closing_started_ts", None)
        else:
            d["closing_started_ts"] = now

        d["last_seen_ts"] = max(now, ts) if source != "imap" else now
        d["last_event_source"] = source
        if summary:
            d["last_event_summary"] = str(summary)[:200]
        d["last_error"] = None
        d["consecutive_failures"] = 0
        self._save()
        return d, state_changed

    def record_error(self, door_id: str, error: str) -> dict[str, Any] | None:
        d = self.get(door_id)
        if not d:
            return None
        d["last_error"] = str(error)[:240]
        d["consecutive_failures"] = (d.get("consecutive_failures") or 0) + 1
        self._save()
        return d

    def has_seen_email_id(self, msg_id: str) -> bool:
        if not msg_id:
            return False
        return msg_id in self.seen_email_ids

    def mark_seen_email_id(self, msg_id: str) -> None:
        if not msg_id:
            return
        if msg_id not in self.seen_email_ids:
            self.seen_email_ids.append(msg_id)
            if len(self.seen_email_ids) > MAX_SEEN_EMAIL_IDS:
                self.seen_email_ids = self.seen_email_ids[-MAX_SEEN_EMAIL_IDS:]

    def record_poll_outcome(self, *, error: str | None = None) -> None:
        now = time.time()
        self.last_poll_ts = now
        self.last_poll_error = str(error)[:240] if error else None
        if error is None:
            for d in self.devices:
                d["last_seen_ts"] = now
                if d.get("last_event_source") == "imap":
                    d["last_error"] = None
                d["consecutive_failures"] = 0
        self._save()

    def status_of(self, d: dict[str, Any]) -> str:
        if (d.get("consecutive_failures") or 0) > 2:
            return "offline"
        if d.get("last_seen_ts") or d.get("door_state") not in (None, "unknown"):
            return "online"
        return "unknown"

    def is_online(self, d: dict[str, Any]) -> bool:
        return self.status_of(d) != "offline"

    def active_power_w(self, d: dict[str, Any], now: float | None = None) -> float:
        """Return brief motor wattage during physical door travel (~30s window
        around a state transition) for NILM disaggregation, and 0.0 W idle."""
        ts_now = now if now is not None else time.time()
        state_val = d.get("door_state")
        motion_ts = d.get("last_motion_ts")
        motor_w = d.get("motor_watts")
        if motor_w is None or float(motor_w) <= 0:
            return 0.0
        if state_val in ("closing", "opening"):
            return float(motor_w)
        if motion_ts and (ts_now - float(motion_ts)) <= 65.0:
            # Capture a 1-minute pulse on transition for SQLite 60s buckets
            return round(float(motor_w) * 0.25, 1)
        return 0.0
