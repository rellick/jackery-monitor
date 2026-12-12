"""
myQ Garage Door integration credentials & configuration.

Because Vigie runs LAN-only without public inbound ports and Chamberlain
blocks direct third-party myQ cloud API logins, Vigie combines two
outbound-only mechanisms that require zero extra hardware:

  1. State monitoring (Open / Closed / Stopped):
     Polls incoming myQ mobile app email alerts over IMAP SSL (read-only).
     By default, reuses the Gmail credentials already saved in
     `notifications.py` (/data/notifications.json) so no duplicate App
     Password setup is needed, with an optional dedicated IMAP override.

  2. Close command ("Fermer"):
     Fires an outbound HTTPS POST to IFTTT Maker Webhooks
     (`https://maker.ifttt.com/trigger/<event>/with/key/<key>`), where each
     door specifies its own IFTTT applet event name (optional).

  3. Optional local LAN / tunnel webhook token:
     Allows local automations (Apple Shortcuts on Wi-Fi, Tasker, Homebridge,
     or a future Cloudflare Tunnel) to push door state directly.

Encrypted at /data/myq-creds.json (AES-256-GCM via crypto_util).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from typing import Any

import crypto_util
import notifications

log = logging.getLogger("myq_creds")

PATH = os.environ.get("JACKERY_MYQ_CREDS_FILE", "/data/myq-creds.json")
_CFG_LOCK = threading.Lock()
_CFG_CACHE: tuple[str, int, int, dict[str, Any]] | None = None

DEFAULT_CONFIG: dict[str, Any] = {
    "imap_enabled": True,
    "use_notifications_gmail": True,
    "imap_host": "imap.gmail.com",
    "imap_port": 993,
    "imap_username": "",
    "imap_password": "",
    "imap_folder": "INBOX",
    "sender_filter": "myq,chamberlain,liftmaster,ifttt",
    "poll_interval_s": 45,
    "auto_discover_doors": True,
    "ifttt_webhook_key": "",
    "webhook_token": "",
}


def has_config() -> bool:
    """Cheap existence check — does NOT decrypt."""
    try:
        return os.path.getsize(PATH) > 0
    except OSError:
        return False


def load_config() -> dict[str, Any]:
    """Return full decrypted configuration merged over DEFAULT_CONFIG."""
    global _CFG_CACHE
    path = PATH
    with _CFG_LOCK:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            _CFG_CACHE = None
            return dict(DEFAULT_CONFIG)
        except Exception as e:
            _CFG_CACHE = None
            log.warning("myQ config file %s unreadable: %s", path, e)
            return dict(DEFAULT_CONFIG)
        cached = _CFG_CACHE
        if cached and cached[0] == path and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            return dict(cached[3])
        cfg = dict(DEFAULT_CONFIG)
        try:
            with open(path, encoding="utf-8") as f:
                blob = json.load(f)
        except FileNotFoundError:
            _CFG_CACHE = None
            return cfg
        except Exception as e:
            log.warning("myQ config file %s unreadable: %s", path, e)
            return cfg

        if not isinstance(blob, dict) or "ct" not in blob:
            return cfg

        pt = crypto_util.decrypt(blob)
        if pt is None:
            log.error("Failed to decrypt myQ config")
            return cfg

        try:
            data = json.loads(pt.decode("utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception as e:
            log.error("Invalid JSON in decrypted myQ config: %s", e)
            return cfg

        _CFG_CACHE = (path, st.st_mtime_ns, st.st_size, dict(cfg))
        return cfg


def ensure_webhook_token() -> str:
    """Return the persisted webhook token, generating and saving one if blank."""
    cfg = load_config()
    tok = str(cfg.get("webhook_token") or "").strip()
    if not tok:
        tok = secrets.token_hex(16)
        cfg["webhook_token"] = tok
        save_config(cfg)
    return tok


def resolve_imap_credentials(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve effective IMAP connection settings (reusing notifications.py
    Gmail credentials when `use_notifications_gmail` is enabled)."""
    c = cfg if cfg is not None else load_config()
    enabled = bool(c.get("imap_enabled", True))
    use_notif = bool(c.get("use_notifications_gmail", True))
    folder = str(c.get("imap_folder") or "INBOX").strip() or "INBOX"
    sender_filter = (
        str(c.get("sender_filter") or DEFAULT_CONFIG["sender_filter"]).strip()
        or DEFAULT_CONFIG["sender_filter"]
    )
    host = str(c.get("imap_host") or "imap.gmail.com").strip() or "imap.gmail.com"
    try:
        port = int(c.get("imap_port") or 993)
    except (TypeError, ValueError):
        port = 993

    notif_cfg = notifications.load_config()
    notif_user = str(notif_cfg.get("username") or "").strip()
    notif_pwd = str(notif_cfg.get("password") or "").strip()
    notif_smtp = str(notif_cfg.get("smtp_host") or "").lower()

    if use_notif and notif_user and notif_pwd:
        inferred_host = "imap.gmail.com" if ("gmail" in notif_smtp or notif_user.lower().endswith("@gmail.com")) else host
        return {
            "enabled": enabled,
            "ready": enabled,
            "source": "notifications",
            "host": inferred_host,
            "port": 993 if inferred_host == "imap.gmail.com" else port,
            "username": notif_user,
            "password": notif_pwd,
            "folder": folder,
            "sender_filter": sender_filter,
        }

    custom_user = str(c.get("imap_username") or "").strip()
    custom_pwd = str(c.get("imap_password") or "").strip()
    has_custom = bool(custom_user and custom_pwd)
    return {
        "enabled": enabled,
        "ready": bool(enabled and has_custom),
        "source": "custom" if has_custom else None,
        "host": host,
        "port": port,
        "username": custom_user,
        "password": custom_pwd,
        "folder": folder,
        "sender_filter": sender_filter,
    }


def get_public_config() -> dict[str, Any]:
    """Return frontend-safe configuration with secrets masked."""
    cfg = load_config()
    if not cfg.get("webhook_token"):
        cfg["webhook_token"] = ensure_webhook_token()

    has_imap_pwd = bool(cfg.get("imap_password"))
    has_ifttt_key = bool(cfg.get("ifttt_webhook_key"))

    notif_cfg = notifications.load_config()
    notif_user = str(notif_cfg.get("username") or "").strip()
    notif_avail = bool(notif_user and notif_cfg.get("password"))

    resolved = resolve_imap_credentials(cfg)

    return {
        "imap_enabled": bool(cfg.get("imap_enabled", True)),
        "use_notifications_gmail": bool(cfg.get("use_notifications_gmail", True)),
        "imap_host": str(cfg.get("imap_host") or "imap.gmail.com"),
        "imap_port": int(cfg.get("imap_port") or 993),
        "imap_username": str(cfg.get("imap_username") or ""),
        "imap_password": "••••••••" if has_imap_pwd else "",
        "has_imap_password": has_imap_pwd,
        "imap_folder": str(cfg.get("imap_folder") or "INBOX"),
        "sender_filter": str(cfg.get("sender_filter") or DEFAULT_CONFIG["sender_filter"]),
        "poll_interval_s": int(cfg.get("poll_interval_s") or 45),
        "auto_discover_doors": bool(cfg.get("auto_discover_doors", True)),
        "ifttt_webhook_key": "••••••••" if has_ifttt_key else "",
        "has_ifttt_key": has_ifttt_key,
        "webhook_token": str(cfg.get("webhook_token") or ""),
        "notifications_gmail_available": notif_avail,
        "notifications_gmail_user": notif_user,
        "imap_ready": bool(resolved.get("ready")),
        "effective_imap_user": resolved.get("username") or "",
        "effective_imap_source": resolved.get("source"),
    }


def save_config(new_cfg: dict[str, Any]) -> bool:
    """Encrypt and persist myQ configuration, preserving masked secrets."""
    existing = load_config()
    merged = dict(existing)

    for key in (
        "imap_enabled",
        "use_notifications_gmail",
        "imap_host",
        "imap_port",
        "imap_username",
        "imap_folder",
        "sender_filter",
        "poll_interval_s",
        "auto_discover_doors",
    ):
        if key in new_cfg and new_cfg[key] is not None:
            merged[key] = new_cfg[key]

    # Sanitize numeric bounds
    try:
        merged["imap_port"] = max(1, min(65535, int(merged.get("imap_port") or 993)))
    except (TypeError, ValueError):
        merged["imap_port"] = 993
    try:
        merged["poll_interval_s"] = max(15, min(300, int(merged.get("poll_interval_s") or 45)))
    except (TypeError, ValueError):
        merged["poll_interval_s"] = 45

    # Handle IMAP password (preserve if masked or omitted unless explicitly cleared)
    if new_cfg.get("clear_imap_password"):
        merged["imap_password"] = ""
    elif "imap_password" in new_cfg:
        raw_pwd = str(new_cfg.get("imap_password") or "").strip()
        if raw_pwd and raw_pwd != "••••••••":
            merged["imap_password"] = raw_pwd

    # Handle IFTTT Maker Webhook key
    if new_cfg.get("clear_ifttt_key"):
        merged["ifttt_webhook_key"] = ""
    elif "ifttt_webhook_key" in new_cfg:
        raw_key = str(new_cfg.get("ifttt_webhook_key") or "").strip()
        if raw_key and raw_key != "••••••••":
            merged["ifttt_webhook_key"] = raw_key

    if new_cfg.get("regenerate_webhook_token") or not merged.get("webhook_token"):
        merged["webhook_token"] = secrets.token_hex(16)

    payload = json.dumps(merged).encode("utf-8")
    blob = crypto_util.encrypt(payload)
    try:
        global _CFG_CACHE
        os.makedirs(os.path.dirname(PATH) or ".", exist_ok=True)
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(blob, f)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, PATH)
        with _CFG_LOCK:
            try:
                st = os.stat(PATH)
                _CFG_CACHE = (PATH, st.st_mtime_ns, st.st_size, dict(merged))
            except OSError:
                _CFG_CACHE = None
        return True
    except Exception as e:
        log.error("Failed to save myQ config: %s", e)
        return False


def clear() -> bool:
    global _CFG_CACHE
    with _CFG_LOCK:
        _CFG_CACHE = None
    try:
        os.remove(PATH)
        return True
    except FileNotFoundError:
        return True
    except Exception as e:
        log.error("Failed to delete myQ config: %s", e)
        return False
