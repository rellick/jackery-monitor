"""
Chamberlain / LiftMaster myQ Garage Door client for Vigie (LAN-only friendly).

Architecture:
  1. IMAP Email Alert Watcher (`poll_imap_events`, `test_imap_connection`):
     Reads incoming myQ notification emails ("Garage Door just opened",
     "Garage Door was closed", French equivalents, or IFTTT notifications)
     over SSL in strictly READ-ONLY mode (`M.select(folder, readonly=True)`)
     so personal emails are never marked as read or modified.

  2. Outbound IFTTT Maker Webhook (`trigger_close`, `test_ifttt_webhook`):
     Sends `POST https://maker.ifttt.com/trigger/<event>/with/key/<key>`
     to close a specific garage door without requiring any inbound ports
     or new hardware.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.utils import parsedate_to_datetime
import hashlib
import html
import imaplib
import logging
import re
import ssl
import time
from typing import Any

import httpx

from errors import ConfigError, IntegrationError, TransientError
import myq_creds
from myq_devices import MyQRegistry

log = logging.getLogger("myq_client")

IMAP_TIMEOUT_S = 12.0
IFTTT_TIMEOUT_S = 10.0


class MyQError(IntegrationError, RuntimeError):
    """Base error for myQ garage door operations."""


class MyQTransientError(MyQError, TransientError):
    """Retryable network / IMAP / IFTTT upstream failure."""


class MyQConfigError(MyQError, ConfigError):
    """Missing or invalid IMAP / IFTTT configuration."""


def _decode_mime_words(raw: str | bytes | None) -> str:
    if not raw:
        return ""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    parts: list[str] = []
    try:
        for chunk, enc in decode_header(raw):
            if isinstance(chunk, bytes):
                charset = enc or "utf-8"
                try:
                    parts.append(chunk.decode(charset, errors="replace"))
                except LookupError:
                    parts.append(chunk.decode("utf-8", errors="replace"))
            else:
                parts.append(str(chunk))
    except Exception:
        return str(raw).strip()
    return "".join(parts).strip()


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    # Strip style/script blocks first
    cleaned = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", raw)
    cleaned = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


# Ordered regex patterns extracting (door_name, normalized_state) from
# myQ / LiftMaster / Chamberlain / IFTTT notification subjects & bodies
# in both English and French.
_PREFIX_STRIP_RE = re.compile(
    r"^(?:(?:re|fw|fwd|tr)\s*:\s*|\[?\s*myq(?:\s+alert|\s+notification)?\s*\]?\s*[:\-–—]\s*)+",
    re.IGNORECASE,
)

_DOOR_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # --- English Open ---
    (re.compile(r"^(.+?)\s+(?:just\s+opened|was\s+opened|has\s+opened|has\s+been\s+opened|remained\s+open|is\s+still\s+open|left\s+open|opened)\b", re.I), "open"),
    (re.compile(r"\b(?:garage\s+door|door|gate)\s+[\"“']?([^\"”'\n:.,]+?)[\"”']?\s+(?:just\s+opened|was\s+opened|remained\s+open|opened)\b", re.I), "open"),
    # --- English Closed ---
    (re.compile(r"^(.+?)\s+(?:just\s+closed|was\s+closed|has\s+closed|has\s+been\s+closed|closed)\b", re.I), "closed"),
    (re.compile(r"\b(?:garage\s+door|door|gate)\s+[\"“']?([^\"”'\n:.,]+?)[\"”']?\s+(?:just\s+closed|was\s+closed|closed)\b", re.I), "closed"),
    # --- English Stopped ---
    (re.compile(r"^(.+?)\s+(?:just\s+stopped|was\s+stopped|stopped)\b", re.I), "stopped"),

    # --- French Open ---
    (re.compile(r"^(.+?)\s+(?:vient\s+de\s+s['’]ouvrir|s['’]est\s+ouverte?|a\s+été\s+ouverte?|est\s+restée?\s+ouverte?|demeure\s+ouverte?|est\s+ouverte?)\b", re.I), "open"),
    (re.compile(r"\bouverture\s+de\s+(?:la\s+porte\s+)?[\"«]?([^\"»\n:.,]+?)[\"»]?(?:\s+à\b|\s+le\b|$)", re.I), "open"),
    # --- French Closed ---
    (re.compile(r"^(.+?)\s+(?:vient\s+de\s+se\s+fermer|s['’]est\s+fermée?|a\s+été\s+fermée?|est\s+fermée?)\b", re.I), "closed"),
    (re.compile(r"\bfermeture\s+de\s+(?:la\s+porte\s+)?[\"«]?([^\"»\n:.,]+?)[\"»]?(?:\s+à\b|\s+le\b|$)", re.I), "closed"),
    # --- French Stopped ---
    (re.compile(r"^(.+?)\s+(?:s['’]est\s+arrêtée?|a\s+été\s+arrêtée?)\b", re.I), "stopped"),
]

_GENERIC_DOOR_PREFIXES = (
    "alert:", "alerte:", "notification:", "myq:", "your ", "votre ", "la ", "le ",
)


def _clean_extracted_door_name(raw_name: str) -> str:
    name = (raw_name or "").strip(" \t\r\n\"'“”«»:-–—•*")
    lower = name.lower()
    for p in _GENERIC_DOOR_PREFIXES:
        if lower.startswith(p) and len(name) > len(p) + 2:
            name = name[len(p):].strip(" \t\"'“”«»:-–—")
            lower = name.lower()
    # Ignore pure boilerplate words that aren't actual door names
    if lower in ("myq", "alert", "alerte", "notification", "chamberlain", "liftmaster"):
        return ""
    return name[:64]


def parse_myq_email(subject: str, body_text: str = "") -> dict[str, str] | None:
    """Parse a myQ / LiftMaster / Chamberlain / IFTTT alert email into
    `{"door_name": str, "state": "open"|"closed"|"stopped"}` or None."""
    candidates = []
    clean_subj = _PREFIX_STRIP_RE.sub("", (subject or "").strip()).strip()
    if clean_subj:
        candidates.append(clean_subj)
    if body_text:
        plain_body = _strip_html(body_text)
        # Split sentences/lines from body for structured templates
        for seg in re.split(r"[\r\n.!]+", plain_body):
            s = seg.strip()
            if 5 <= len(s) <= 180:
                candidates.append(s)

    for line in candidates:
        for pattern, state_val in _DOOR_PATTERNS:
            m = pattern.search(line)
            if m:
                door_name = _clean_extracted_door_name(m.group(1))
                return {
                    "door_name": door_name,
                    "state": state_val,
                    "matched_text": line[:140],
                }

    # Fallback keyword scan if subject is e.g. "myQ Notification" and body says "Status: Closed"
    combined = f"{clean_subj} {_strip_html(body_text)[:500]}".lower()
    if any(k in combined for k in ("just closed", "was closed", "est fermée", "a été fermée", "s'est fermée", "status: closed", "état: fermée")):
        return {"door_name": "", "state": "closed", "matched_text": clean_subj[:140] or "Courriel myQ (fermée)"}
    if any(k in combined for k in ("just opened", "was opened", "remained open", "est ouverte", "a été ouverte", "s'est ouverte", "restée ouverte", "status: open", "état: ouverte")):
        return {"door_name": "", "state": "open", "matched_text": clean_subj[:140] or "Courriel myQ (ouverte)"}

    return None


def _parse_header_block(raw_headers: bytes) -> dict[str, str]:
    text = raw_headers.decode("utf-8", errors="replace")
    # Unfold RFC 5322 multi-line headers
    unfolded = re.sub(r"\r?\n[ \t]+", " ", text)
    out: dict[str, str] = {}
    for line in unfolded.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        out[k.strip().lower()] = v.strip()
    return out


def _parse_email_ts(date_hdr: str) -> float:
    if date_hdr:
        try:
            dt = parsedate_to_datetime(date_hdr)
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
        except Exception:
            pass
    return time.time()


def _matches_sender_filter(from_str: str, subject_str: str, filter_csv: str) -> bool:
    tokens = [t.strip().lower() for t in (filter_csv or "").split(",") if t.strip()]
    if not tokens:
        tokens = ["myq", "chamberlain", "liftmaster"]
    hay_from = (from_str or "").lower()
    hay_subj = (subject_str or "").lower()
    return any(tok in hay_from or tok in hay_subj for tok in tokens)


def _imap_fetch_sync(imap_cfg: dict[str, Any], lookback_days: int = 2) -> list[dict[str, Any]]:
    """Blocking IMAP read-only scan executed inside a worker thread."""
    host = imap_cfg["host"]
    port = int(imap_cfg["port"])
    username = imap_cfg["username"]
    password = imap_cfg["password"]
    folder = imap_cfg.get("folder") or "INBOX"
    sender_filter = imap_cfg.get("sender_filter") or "myq,chamberlain,liftmaster,ifttt"

    ctx = ssl.create_default_context()
    conn: imaplib.IMAP4_SSL | None = None
    try:
        conn = imaplib.IMAP4_SSL(host, port, ssl_context=ctx, timeout=IMAP_TIMEOUT_S)
        conn.login(username, password)
        typ, _ = conn.select(f'"{folder}"' if " " in folder and not folder.startswith('"') else folder, readonly=True)
        if typ != "OK":
            raise MyQConfigError(f"Impossible d'ouvrir le dossier IMAP « {folder} ».")

        since_dt = datetime.now(timezone.utc) - timedelta(days=max(1, lookback_days))
        months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
        since_str = f"{since_dt.day:02d}-{months[since_dt.month - 1]}-{since_dt.year}"

        typ, data = conn.search(None, f'(SINCE "{since_str}")')
        if typ != "OK" or not data or not data[0]:
            return []

        seq_ids = data[0].split()
        # Inspect at most the 80 most recent messages in the lookback window
        recent_ids = seq_ids[-80:]
        id_set = b",".join(recent_ids).decode("ascii")

        typ, hdr_rows = conn.fetch(
            id_set,
            "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])",
        )
        if typ != "OK" or not hdr_rows:
            return []

        candidates: list[dict[str, Any]] = []
        for item in hdr_rows:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta_line = item[0].decode("ascii", errors="ignore")
            m_seq = re.match(r"^(\d+)\s", meta_line)
            seq_num = m_seq.group(1) if m_seq else ""
            hdrs = _parse_header_block(item[1])
            from_str = _decode_mime_words(hdrs.get("from", ""))
            subj_str = _decode_mime_words(hdrs.get("subject", ""))
            date_str = hdrs.get("date", "")
            msg_id = hdrs.get("message-id", "").strip()
            if not msg_id:
                msg_id = "sha1:" + hashlib.sha1(
                    f"{from_str}|{subj_str}|{date_str}".encode("utf-8", errors="ignore")
                ).hexdigest()[:24]

            if not _matches_sender_filter(from_str, subj_str, sender_filter):
                continue

            candidates.append({
                "seq": seq_num,
                "msg_id": msg_id,
                "from": from_str,
                "subject": subj_str,
                "ts": _parse_email_ts(date_str),
            })

        events: list[dict[str, Any]] = []
        for cand in candidates:
            parsed = parse_myq_email(cand["subject"])
            # Fetch a small body snippet only if the subject alone wasn't enough
            if (parsed is None or not parsed.get("door_name")) and cand["seq"]:
                try:
                    b_typ, b_rows = conn.fetch(cand["seq"], "(BODY.PEEK[TEXT]<0.3072>)")
                    if b_typ == "OK" and b_rows:
                        for b_item in b_rows:
                            if isinstance(b_item, tuple) and len(b_item) >= 2:
                                raw_body = b_item[1].decode("utf-8", errors="replace")
                                parsed = parse_myq_email(cand["subject"], raw_body)
                                break
                except Exception:
                    pass

            if parsed:
                events.append({
                    "msg_id": cand["msg_id"],
                    "ts": cand["ts"],
                    "subject": cand["subject"],
                    "from": cand["from"],
                    "door_name": parsed.get("door_name") or "",
                    "state": parsed["state"],
                    "summary": parsed.get("matched_text") or cand["subject"],
                })

        events.sort(key=lambda e: e["ts"])
        return events

    except imaplib.IMAP4.error as e:
        msg = str(e)
        lower = msg.lower()
        if "authenticationfailed" in lower or "invalid credentials" in lower or "login" in lower:
            raise MyQConfigError(
                f"Authentification IMAP refusée pour {username} (utilisez un mot de passe d'application Gmail) : {msg}"
            ) from e
        raise MyQTransientError(f"Erreur IMAP ({host}) : {msg}") from e
    except MyQError:
        raise
    except (OSError, TimeoutError) as e:
        raise MyQTransientError(f"Connexion IMAP à {host}:{port} échouée : {e}") from e
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass


async def test_imap_connection(override_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Verify IMAP credentials (read-only) and report how many recent myQ
    alert emails were detected in the last 7 days."""
    base_cfg = myq_creds.load_config()
    if override_cfg:
        merged = dict(base_cfg)
        for k, v in override_cfg.items():
            if v is not None and v != "••••••••":
                merged[k] = v
        resolved = myq_creds.resolve_imap_credentials(merged)
    else:
        resolved = myq_creds.resolve_imap_credentials(base_cfg)

    if not resolved.get("username") or not resolved.get("password"):
        raise MyQConfigError(
            "Aucun identifiant Gmail / IMAP configuré. Activez la réutilisation du compte Gmail des Notifications ou entrez un compte IMAP."
        )

    events = await asyncio.to_thread(_imap_fetch_sync, resolved, 7)
    return {
        "ok": True,
        "host": resolved["host"],
        "username": resolved["username"],
        "source": resolved.get("source"),
        "matched_emails": len(events),
        "latest_event": events[-1] if events else None,
    }


async def poll_imap_events(
    registry: MyQRegistry,
    creds_cfg: dict[str, Any] | None = None,
    *,
    lookback_days: int = 2,
) -> dict[str, Any]:
    """Poll IMAP for new myQ alert emails and update `registry`."""
    cfg = creds_cfg if creds_cfg is not None else myq_creds.load_config()
    resolved = myq_creds.resolve_imap_credentials(cfg)
    if not resolved.get("ready"):
        return {
            "polled": False,
            "reason": "imap_not_configured",
            "applied": 0,
            "changed_ids": [],
        }

    try:
        events = await asyncio.to_thread(_imap_fetch_sync, resolved, lookback_days)
    except MyQError as e:
        registry.record_poll_outcome(error=str(e))
        raise

    auto_discover = bool(cfg.get("auto_discover_doors", True))
    applied = 0
    changed_ids: list[str] = []

    for ev in events:
        msg_id = ev["msg_id"]
        if registry.has_seen_email_id(msg_id):
            continue

        door = registry.match_door(ev["door_name"], ev.get("subject", ""))
        if door is None and auto_discover and ev["door_name"]:
            log.info("myQ IMAP auto-discovered garage door: %s", ev["door_name"])
            door = registry.upsert(
                alias=ev["door_name"],
                myq_name=ev["door_name"],
                location_id="maison",
                initial_state=ev["state"],
            )
            changed_ids.append(door["id"])

        if door is not None:
            _, changed = registry.record_state_event(
                door["id"],
                ev["state"],
                event_ts=ev["ts"],
                source="imap",
                summary=ev["summary"],
            )
            applied += 1
            if changed and door["id"] not in changed_ids:
                changed_ids.append(door["id"])

        registry.mark_seen_email_id(msg_id)

    registry.record_poll_outcome(error=None)
    return {
        "polled": True,
        "matched_emails": len(events),
        "applied": applied,
        "changed_ids": changed_ids,
    }


async def trigger_close(
    door: dict[str, Any],
    creds_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Trigger an outbound IFTTT Maker Webhook to close `door`."""
    cfg = creds_cfg if creds_cfg is not None else myq_creds.load_config()
    key = str(cfg.get("ifttt_webhook_key") or "").strip()
    event_name = str(door.get("ifttt_close_event") or "").strip()

    if not key:
        raise MyQConfigError(
            "Clé Webhook IFTTT manquante. Configurez votre clé Maker IFTTT dans Paramètres → Intégrations → Portes de garage myQ."
        )
    if not event_name:
        raise MyQConfigError(
            f"Aucun nom d'événement IFTTT configuré pour « {door.get('alias') or door.get('id')} ». Ajoutez-le dans les paramètres de la porte."
        )

    return await fire_ifttt_event(
        event_name=event_name,
        webhook_key=key,
        value1=str(door.get("alias") or door.get("id") or ""),
        value2=str(door.get("id") or ""),
        value3="close",
    )


async def fire_ifttt_event(
    *,
    event_name: str,
    webhook_key: str,
    value1: str = "",
    value2: str = "",
    value3: str = "",
) -> dict[str, Any]:
    clean_event = re.sub(r"[^a-zA-Z0-9_.\-]", "", (event_name or "").strip())
    clean_key = (webhook_key or "").strip()
    if not clean_event:
        raise MyQConfigError("Nom d'événement IFTTT invalide ou vide.")
    if not clean_key:
        raise MyQConfigError("Clé Webhook IFTTT manquante.")

    url = f"https://maker.ifttt.com/trigger/{clean_event}/with/key/{clean_key}"
    payload = {"value1": value1, "value2": value2, "value3": value3}
    try:
        async with httpx.AsyncClient(timeout=IFTTT_TIMEOUT_S) as client:
            resp = await client.post(url, json=payload)
    except httpx.RequestError as e:
        raise MyQTransientError(f"Impossible de joindre IFTTT Maker Webhooks : {e}") from e

    body_preview = (resp.text or "").strip()[:180]
    if resp.status_code in (401, 403):
        raise MyQConfigError(f"Clé Webhook IFTTT refusée (HTTP {resp.status_code}) : {body_preview}")
    if resp.status_code >= 500:
        raise MyQTransientError(f"Erreur serveur IFTTT (HTTP {resp.status_code}) : {body_preview}")
    if resp.status_code >= 400:
        raise MyQError(f"Requête IFTTT rejetée (HTTP {resp.status_code}) : {body_preview}")

    return {
        "ok": True,
        "event": clean_event,
        "status_code": resp.status_code,
        "message": body_preview or "Commande envoyée à IFTTT.",
    }
