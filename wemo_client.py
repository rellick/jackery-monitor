"""Local UPnP/SOAP client for Belkin WeMo smart plugs (e.g. F7C063 Mini).

Belkin deprecated/shut down cloud support for older WeMo devices, but the
plugs continue to expose an unauthenticated local UPnP HTTP/SOAP API on
ports 49152-49155 on the LAN. This module discovers them via SSDP UDP
multicast (239.255.255.250:1900) and controls/polls them directly over
HTTP without any cloud dependency.
"""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

import httpx

from http_pool import shared_async_client

from errors import ConfigError, IntegrationError, TransientError

log = logging.getLogger("wemo_client")

# WeMo devices typically bind UPnP HTTP on 49153, shifting across
# 49152-49155 after power cycles or firmware reboots.
CANDIDATE_PORTS: tuple[int, ...] = (49153, 49154, 49152, 49155)

_SSDP_ADDR = ("239.255.255.250", 1900)
_SSDP_TARGETS = (
    "urn:Belkin:service:basicevent:1",
    "upnp:rootdevice",
)

_RETRY_ATTEMPTS = 3
_RETRY_BACKOFF_S = (0.3, 0.7)
_HTTP_TIMEOUT_S = 3.5


class WemoError(IntegrationError, RuntimeError):
    """Generic WeMo local UPnP failure."""


class WemoTransientError(WemoError, TransientError):
    """Retryable: timeout, connection refused, or socket reset."""


class WemoConfigError(WemoError, ConfigError):
    """Invalid host or malformed user-supplied configuration."""


def parse_host_port(host: str, port: int | None = None) -> tuple[str, int | None]:
    """Split optional `:port` suffix from a host string."""
    raw = (host or "").strip()
    if not raw:
        raise WemoConfigError("host is required")
    if "://" in raw:
        parsed = urlparse(raw)
        h = parsed.hostname or ""
        p = parsed.port or port
        if not h:
            raise WemoConfigError(f"invalid WeMo host: {host!r}")
        return h, p
    if ":" in raw and raw.count(":") == 1:
        h, p_str = raw.split(":", 1)
        h = h.strip()
        try:
            p = int(p_str.strip())
        except ValueError as e:
            raise WemoConfigError(f"invalid WeMo port in {host!r}") from e
        if not 1 <= p <= 65535:
            raise WemoConfigError(f"port out of range: {p}")
        return h, p
    return raw, port


def _candidate_ports(preferred: int | None = None) -> list[int]:
    ports: list[int] = []
    if preferred and 1 <= int(preferred) <= 65535:
        ports.append(int(preferred))
    for p in CANDIDATE_PORTS:
        if p not in ports:
            ports.append(p)
    return ports


def _format_mac(mac: str | None) -> str | None:
    if not mac:
        return None
    cleaned = re.sub(r"[^0-9a-fA-F]", "", mac).upper()
    if len(cleaned) != 12:
        return mac.strip()
    return ":".join(cleaned[i:i + 2] for i in range(0, 12, 2))


def _strip_doctype(xml_text: str) -> str:
    """Remove any DOCTYPE declaration before XML parsing."""
    return re.sub(r"<!DOCTYPE[^>]*>", "", xml_text, flags=re.IGNORECASE)


def _xml_text(root: ET.Element, tag: str) -> str | None:
    """Find the first element whose local tag name matches `tag`, ignoring namespaces."""
    for el in root.iter():
        local = el.tag.rsplit("}", 1)[-1] if "}" in el.tag else el.tag
        if local == tag and el.text is not None:
            val = el.text.strip()
            return val if val else None
    return None


def _parse_setup_xml(xml_text: str, host: str, port: int) -> dict[str, Any]:
    """Parse `/setup.xml` from a WeMo device into a normalized metadata dict."""
    try:
        root = ET.fromstring(_strip_doctype(xml_text))
    except ET.ParseError as e:
        raise WemoTransientError(f"invalid setup.xml from {host}:{port}: {e}") from e

    device_type_raw = _xml_text(root, "deviceType") or ""
    friendly_name = _xml_text(root, "friendlyName") or host
    model_name = _xml_text(root, "modelName") or "Socket"
    model_number = _xml_text(root, "modelNumber")
    hw_version = _xml_text(root, "hwVersion")
    serial = _xml_text(root, "serialNumber")
    udn = _xml_text(root, "UDN")
    mac = _format_mac(_xml_text(root, "macAddress"))
    firmware = _xml_text(root, "firmwareVersion")
    hk_code = _xml_text(root, "hkSetupCode")
    binary_state_raw = _xml_text(root, "binaryState")

    dt_lower = device_type_raw.lower()
    mn_lower = model_name.lower()
    if "insight" in dt_lower or "insight" in mn_lower:
        short_type = "Insight"
    elif "lightswitch" in dt_lower or "dimmer" in dt_lower or "switch" in mn_lower:
        short_type = "Switch"
    else:
        short_type = "Plug"

    # Build a descriptive model label. HomeKit-capable Mini plugs (F7C063)
    # advertise modelName="Socket" with hwVersion="v2"/"v3" and hkSetupCode.
    parts = [model_name]
    if hw_version:
        parts.append(hw_version)
    base_model = " ".join(parts).strip()
    if short_type == "Plug" and hk_code and "f7c063" not in base_model.lower():
        model_label = f"F7C063 ({base_model})"
    else:
        model_label = base_model

    is_on: bool | None = None
    if binary_state_raw is not None:
        try:
            is_on = int(binary_state_raw.split("|", 1)[0]) != 0
        except ValueError:
            is_on = None

    return {
        "host": host,
        "port": port,
        "alias": friendly_name,
        "model": model_label,
        "model_name": model_name,
        "model_number": model_number,
        "hw_version": hw_version,
        "firmware": firmware,
        "serial": serial,
        "udn": udn,
        "mac": mac,
        "type": short_type,
        "device_type": device_type_raw,
        "is_on": is_on,
        "power_w": None,
    }


def _soap_envelope(service: str, action: str, body_inner: str = "") -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        f'<u:{action} xmlns:u="{service}">{body_inner}</u:{action}>'
        "</s:Body>"
        "</s:Envelope>"
    ).encode("utf-8")


async def _soap_call(
    client: httpx.AsyncClient,
    host: str,
    port: int,
    control_path: str,
    service: str,
    action: str,
    body_inner: str = "",
) -> ET.Element:
    url = f"http://{host}:{port}{control_path}"
    headers = {
        "Content-Type": 'text/xml; charset="utf-8"',
        "SOAPACTION": f'"{service}#{action}"',
    }
    payload = _soap_envelope(service, action, body_inner)
    resp = await client.post(url, content=payload, headers=headers)
    resp.raise_for_status()
    try:
        return ET.fromstring(_strip_doctype(resp.text))
    except ET.ParseError as e:
        raise WemoTransientError(f"invalid SOAP response from {host}:{port}: {e}") from e


def _parse_binary_state_text(raw: str | None) -> bool:
    if raw is None:
        raise WemoTransientError("missing BinaryState in WeMo SOAP response")
    token = raw.strip().split("|", 1)[0]
    try:
        return int(token) != 0
    except ValueError as e:
        raise WemoTransientError(f"unexpected BinaryState value: {raw!r}") from e


def _parse_insight_params(raw: str | None) -> tuple[bool, float | None]:
    """Parse Belkin InsightParams pipe-delimited string.
    Format: state|last_change|on_for|on_today|on_total|timeperiod|avg_w|current_mw|today_mw|total_mw
    """
    if not raw:
        return False, None
    parts = raw.strip().split("|")
    is_on = False
    try:
        is_on = int(parts[0]) != 0
    except (IndexError, ValueError):
        pass
    power_w: float | None = None
    if len(parts) > 7:
        try:
            mw = float(parts[7])
            power_w = round(mw / 1000.0, 2) if is_on else 0.0
        except ValueError:
            power_w = None
    return is_on, power_w


def _ssdp_discover_sync(timeout: float = 3.0) -> list[tuple[str, int, str]]:
    """Synchronously broadcast SSDP M-SEARCH and collect Belkin setup.xml URLs."""
    found: dict[tuple[str, int], str] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.settimeout(0.35)
        for st in _SSDP_TARGETS:
            msg = (
                "M-SEARCH * HTTP/1.1\r\n"
                f"HOST: {_SSDP_ADDR[0]}:{_SSDP_ADDR[1]}\r\n"
                'MAN: "ssdp:discover"\r\n'
                f"MX: {max(1, int(round(timeout)))}\r\n"
                f"ST: {st}\r\n\r\n"
            ).encode("ascii")
            try:
                sock.sendto(msg, _SSDP_ADDR)
            except OSError as e:
                log.debug("SSDP sendto(%s) failed: %s", st, e)

        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            text = data.decode("utf-8", errors="ignore")
            lower = text.lower()
            if "belkin" not in lower and "wemo" not in lower and "setup.xml" not in lower:
                continue
            loc_match = re.search(r"^LOCATION:\s*(.+)$", text, flags=re.IGNORECASE | re.MULTILINE)
            if not loc_match:
                continue
            loc_url = loc_match.group(1).strip()
            parsed = urlparse(loc_url)
            host = parsed.hostname or addr[0]
            port = parsed.port or 49153
            if "belkin" not in lower and parsed.port not in CANDIDATE_PORTS:
                continue
            found[(host, port)] = loc_url
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return [(h, p, url) for (h, p), url in found.items()]


async def _fetch_device_info(client: httpx.AsyncClient, host: str, port: int) -> dict[str, Any]:
    """Fetch setup.xml + live BinaryState (and Insight power if supported)."""
    setup_resp = await client.get(f"http://{host}:{port}/setup.xml")
    setup_resp.raise_for_status()
    info = _parse_setup_xml(setup_resp.text, host, port)

    if info.get("type") == "Insight":
        try:
            root = await _soap_call(
                client, host, port,
                "/upnp/control/insight1",
                "urn:Belkin:service:insight:1",
                "GetInsightParams",
            )
            params_raw = _xml_text(root, "InsightParams")
            is_on, power_w = _parse_insight_params(params_raw)
            info["is_on"] = is_on
            info["power_w"] = power_w
            return info
        except Exception:
            pass

    root = await _soap_call(
        client, host, port,
        "/upnp/control/basicevent1",
        "urn:Belkin:service:basicevent:1",
        "GetBinaryState",
    )
    info["is_on"] = _parse_binary_state_text(_xml_text(root, "BinaryState"))
    return info


async def discover(timeout: float = 3.0) -> list[dict[str, Any]]:
    """Best-effort SSDP discovery of WeMo devices on the LAN."""
    try:
        candidates = await asyncio.to_thread(_ssdp_discover_sync, timeout)
    except Exception as e:
        log.warning("WeMo SSDP discover failed: %s", e)
        return []

    if not candidates:
        log.info("WeMo discovery found 0 devices")
        return []

    async with shared_async_client(scope="wemo", timeout=_HTTP_TIMEOUT_S, httpx_mod=httpx) as client:
        async def _probe(host: str, port: int) -> dict[str, Any] | None:
            try:
                return await _fetch_device_info(client, host, port)
            except Exception as e:
                log.debug("WeMo describe %s:%s failed: %s", host, port, e)
                return None

        results = await asyncio.gather(*[_probe(h, p) for h, p, _ in candidates])

    out = [r for r in results if r is not None]
    log.info("WeMo discovery found %d device(s)", len(out))
    return out


async def _with_retry(operation_name: str, fn):
    last_err: Exception | None = None
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            return await fn()
        except WemoConfigError:
            raise
        except Exception as e:
            last_err = e
        if attempt < _RETRY_ATTEMPTS - 1:
            delay = _RETRY_BACKOFF_S[min(attempt, len(_RETRY_BACKOFF_S) - 1)]
            log.debug(
                "WeMo %s attempt %d/%d failed: %s; retrying in %.1fs",
                operation_name, attempt + 1, _RETRY_ATTEMPTS, last_err, delay,
            )
            await asyncio.sleep(delay)
    if isinstance(last_err, WemoError):
        raise last_err
    raise WemoTransientError(
        f"{operation_name} failed: {type(last_err).__name__}: {last_err}"
    ) from last_err


async def status(host: str, port: int | None = None) -> dict[str, Any]:
    """Read current state and metadata from a WeMo plug by IP."""
    clean_host, parsed_port = parse_host_port(host, port)
    ports = _candidate_ports(parsed_port)

    async def _attempt() -> dict[str, Any]:
        last_err: Exception | None = None
        async with shared_async_client(scope="wemo", timeout=_HTTP_TIMEOUT_S, httpx_mod=httpx) as client:
            for p in ports:
                try:
                    return await _fetch_device_info(client, clean_host, p)
                except Exception as e:
                    last_err = e
        raise WemoTransientError(
            f"could not reach WeMo device at {clean_host} (ports {ports}): {last_err}"
        )

    return await _with_retry(f"status({clean_host})", _attempt)


async def set_state(host: str, on: bool, port: int | None = None) -> dict[str, Any]:
    """Turn a WeMo plug On or Off over local UPnP/SOAP."""
    clean_host, parsed_port = parse_host_port(host, port)
    ports = _candidate_ports(parsed_port)
    target_val = "1" if on else "0"

    async def _attempt() -> dict[str, Any]:
        last_err: Exception | None = None
        async with shared_async_client(scope="wemo", timeout=_HTTP_TIMEOUT_S, httpx_mod=httpx) as client:
            for p in ports:
                try:
                    await _soap_call(
                        client, clean_host, p,
                        "/upnp/control/basicevent1",
                        "urn:Belkin:service:basicevent:1",
                        "SetBinaryState",
                        f"<BinaryState>{target_val}</BinaryState>",
                    )
                    return await _fetch_device_info(client, clean_host, p)
                except Exception as e:
                    last_err = e
        raise WemoTransientError(
            f"could not toggle WeMo device at {clean_host} (ports {ports}): {last_err}"
        )

    return await _with_retry(f"set_state({clean_host}, on={on})", _attempt)


# Official WeMo app limit is 30 characters; F7C063 firmware also has an
# unpatched 68-byte stack buffer overflow in ChangeFriendlyName (CVE-2023-27217).
# Enforcing both <= 30 characters and <= 60 UTF-8 bytes keeps names safely
# within both limits (including French accents and multi-byte symbols).
MAX_FRIENDLY_NAME_CHARS = 30
MAX_FRIENDLY_NAME_UTF8_BYTES = 60


def _validate_friendly_name(name: str) -> str:
    """Validate and normalize a WeMo friendly name."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise WemoConfigError("friendly name is required")
    if any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise WemoConfigError("friendly name cannot contain control characters")
    if len(cleaned) > MAX_FRIENDLY_NAME_CHARS:
        raise WemoConfigError(
            f"friendly name must be {MAX_FRIENDLY_NAME_CHARS} characters or fewer"
        )
    if len(cleaned.encode("utf-8")) > MAX_FRIENDLY_NAME_UTF8_BYTES:
        raise WemoConfigError(
            f"friendly name must be {MAX_FRIENDLY_NAME_UTF8_BYTES} UTF-8 bytes or fewer"
        )
    return cleaned


async def rename(host: str, name: str, port: int | None = None) -> dict[str, Any]:
    """Rename a WeMo plug via local UPnP/SOAP ChangeFriendlyName."""
    clean_name = _validate_friendly_name(name)
    clean_host, parsed_port = parse_host_port(host, port)
    ports = _candidate_ports(parsed_port)
    body_inner = f"<FriendlyName>{xml_escape(clean_name)}</FriendlyName>"

    async def _attempt() -> dict[str, Any]:
        last_err: Exception | None = None
        async with shared_async_client(scope="wemo", timeout=_HTTP_TIMEOUT_S, httpx_mod=httpx) as client:
            for p in ports:
                try:
                    root = await _soap_call(
                        client, clean_host, p,
                        "/upnp/control/basicevent1",
                        "urn:Belkin:service:basicevent:1",
                        "ChangeFriendlyName",
                        body_inner,
                    )
                    resp_name = _xml_text(root, "FriendlyName")
                    if (
                        resp_name is not None
                        and resp_name.strip().lower() == "error"
                        and clean_name.lower() != "error"
                    ):
                        raise WemoConfigError(
                            f"WeMo device at {clean_host}:{p} rejected friendly name {clean_name!r}"
                        )
                    info = await _fetch_device_info(client, clean_host, p)
                    if (
                        resp_name
                        and resp_name.strip().lower() != "error"
                        and (not info.get("alias") or info.get("alias") == clean_host)
                    ):
                        info["alias"] = resp_name
                    return info
                except WemoConfigError:
                    raise
                except Exception as e:
                    last_err = e
        raise WemoTransientError(
            f"could not rename WeMo device at {clean_host} (ports {ports}): {last_err}"
        )

    return await _with_retry(f"rename({clean_host})", _attempt)
