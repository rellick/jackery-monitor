"""
Airthings Cloud API credentials (OAuth2 Client ID & Client Secret) per location.

Persists credentials encrypted at /data/airthings-creds.json (AES-256-GCM via crypto_util)
and provides load/save/clear helpers. airthings_client uses load() to authenticate
against Airthings Cloud API (accounts-api.airthings.com / ext-api.airthings.com).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any

import crypto_util

log = logging.getLogger("airthings_creds")

PATH = os.environ.get("JACKERY_AIRTHINGS_CREDS_FILE", "/data/airthings-creds.json")
DEVICE_LOCS_PATH = os.environ.get(
    "JACKERY_AIRTHINGS_DEVICE_LOCS_FILE", "/data/airthings-device-locations.json"
)
_DEV_LOCS_LOCK = threading.Lock()
_DEV_LOCS_CACHE: tuple[str, int, int, dict[str, str]] | None = None


def has_credentials(location_id: str | None = None) -> bool:
    """Cheap existence check — checks if creds file exists and has entries."""
    all_creds = load_all()
    if not all_creds:
        return False
    if location_id:
        return location_id.strip().lower() in all_creds
    return len(all_creds) > 0


def configured_locations() -> list[str]:
    """Return list of location IDs with saved credentials."""
    return list(load_all().keys())


def load_all() -> dict[str, dict[str, str]]:
    """Return dict of {location_id: {client_id, client_secret, email}} or empty dict."""
    try:
        with open(PATH) as f:
            blob = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning("airthings creds file %s unreadable: %s", PATH, e)
        return {}

    if not isinstance(blob, dict) or "ct" not in blob:
        return {}
    pt = crypto_util.decrypt(blob)
    if pt is None:
        return {}
    try:
        data: Any = json.loads(pt.decode())
    except Exception as e:
        log.error("airthings creds invalid JSON after decrypt: %s", e)
        return {}

    if not isinstance(data, dict):
        return {}

    if "client_id" in data and "client_secret" in data:
        cid = str(data.get("client_id") or "").strip()
        csec = str(data.get("client_secret") or "").strip()
        email = str(data.get("email") or "").strip()
        if cid and csec:
            return {"maison": {"client_id": cid, "client_secret": csec, "email": email}}
        return {}

    result: dict[str, dict[str, str]] = {}
    for loc_id, cred in data.items():
        if isinstance(cred, dict):
            cid = str(cred.get("client_id") or "").strip()
            csec = str(cred.get("client_secret") or "").strip()
            if cid and csec:
                result[str(loc_id).strip().lower()] = {
                    "client_id": cid,
                    "client_secret": csec,
                    "email": str(cred.get("email") or "").strip(),
                }
    return result


def load(location_id: str) -> dict[str, str] | None:
    """Return {client_id, client_secret, email} for specific location_id or None."""
    norm_id = (location_id or "").strip().lower()
    return load_all().get(norm_id)


def save(location_id: str, client_id: str, client_secret: str, email: str = "") -> bool:
    """Encrypt and save Airthings API credentials for a specific location."""
    norm_id = (location_id or "").strip().lower()
    if not norm_id or not client_id.strip() or not client_secret.strip():
        return False

    current = load_all()
    current[norm_id] = {
        "client_id": client_id.strip(),
        "client_secret": client_secret.strip(),
        "email": (email or "").strip(),
    }

    payload = json.dumps(current).encode()
    blob = crypto_util.encrypt(payload)
    try:
        os.makedirs(os.path.dirname(PATH) or ".", exist_ok=True)
        tmp = PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(blob, f)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, PATH)
        return True
    except Exception as e:
        log.error("failed to save airthings creds: %s", e)
        return False


def clear(location_id: str | None = None) -> bool:
    """Remove Airthings credentials for a location, or all locations if None."""
    if location_id is None:
        try:
            os.remove(PATH)
            return True
        except FileNotFoundError:
            return True
        except Exception as e:
            log.error("failed to delete airthings creds file: %s", e)
            return False

    norm_id = location_id.strip().lower()
    current = load_all()
    if norm_id in current:
        del current[norm_id]
        if not current:
            return clear(None)
        payload = json.dumps(current).encode()
        blob = crypto_util.encrypt(payload)
        try:
            tmp = PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(blob, f)
            os.replace(tmp, PATH)
            return True
        except Exception as e:
            log.error("failed to update airthings creds after removal: %s", e)
            return False
    return True


def load_device_locations() -> dict[str, str]:
    """Return per-device location_id override mapping {device_id: location_id}."""
    global _DEV_LOCS_CACHE
    path = DEVICE_LOCS_PATH
    with _DEV_LOCS_LOCK:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            _DEV_LOCS_CACHE = None
            return {}
        except Exception as e:
            _DEV_LOCS_CACHE = None
            log.warning("airthings device locations file unreadable: %s", e)
            return {}
        cached = _DEV_LOCS_CACHE
        if cached and cached[0] == path and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            return dict(cached[3])
        try:
            with open(path) as f:
                data = json.load(f)
            if isinstance(data, dict):
                out = {
                    str(k).strip(): str(v).strip().lower()
                    for k, v in data.items()
                    if k and v
                }
                _DEV_LOCS_CACHE = (path, st.st_mtime_ns, st.st_size, dict(out))
                return out
        except FileNotFoundError:
            _DEV_LOCS_CACHE = None
        except Exception as e:
            log.warning("airthings device locations file unreadable: %s", e)
        return {}


def save_device_location(device_id: str, location_id: str) -> bool:
    """Save location override ('maison' or 'chalet') for a specific Airthings device."""
    global _DEV_LOCS_CACHE
    dev_id = str(device_id or "").strip()
    if dev_id.startswith("airthings_"):
        dev_id = dev_id[len("airthings_"):]
    loc_id = str(location_id or "").strip().lower()
    if not dev_id or not loc_id:
        return False
    current = load_device_locations()
    current[dev_id] = loc_id
    path = DEVICE_LOCS_PATH
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(current, f)
        os.replace(tmp, path)
        with _DEV_LOCS_LOCK:
            try:
                st = os.stat(path)
                _DEV_LOCS_CACHE = (path, st.st_mtime_ns, st.st_size, dict(current))
            except OSError:
                _DEV_LOCS_CACHE = None
        return True
    except Exception as e:
        log.error("failed to save airthings device location: %s", e)
        return False
