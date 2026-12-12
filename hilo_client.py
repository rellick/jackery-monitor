"""
Hilo Cloud API Client.

Interfaces with Hydro-Québec's Hilo smart home platform to poll:
  - Real-time whole-home power draw from Landis+Gyr smart meters (via Hilo Zigbee gateway)
  - Hilo gateway status & connected devices (thermostats, switches, smart plugs)
  - Hilo Défi (peak demand / challenge) events

Multi-location support:
  Allows separate credentials for different locations (e.g. Maison and Chalet).
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.parse
from zoneinfo import ZoneInfo

import httpx

from http_pool import shared_async_client

from errors import ConfigError, IntegrationError, TransientError
import hilo_creds
import locations

log = logging.getLogger("hilo_client")

# Auth Endpoints & Constants
AUTH_HOSTNAME = "connexion.hiloenergie.com"
AUTH_ENDPOINT = "/HiloDirectoryB2C.onmicrosoft.com/B2C_1A_SIGN_IN/oauth2/v2.0/"
AUTH_AUTHORIZE = f"https://{AUTH_HOSTNAME}{AUTH_ENDPOINT}authorize"
AUTH_TOKEN = f"https://{AUTH_HOSTNAME}{AUTH_ENDPOINT}token"
AUTH_SELF_ASSERTED = f"https://{AUTH_HOSTNAME}/HiloDirectoryB2C.onmicrosoft.com/B2C_1A_SIGN_IN/SelfAsserted"
AUTH_CONFIRMED = f"https://{AUTH_HOSTNAME}/HiloDirectoryB2C.onmicrosoft.com/B2C_1A_SIGN_IN/api/CombinedSigninAndSignup/confirmed"
AUTH_CLIENT_ID = "1ca9f585-4a55-4085-8e30-9746a65fa561"
AUTH_SCOPE = "openid https://HiloDirectoryB2C.onmicrosoft.com/hiloapis/user_impersonation offline_access"
AUTH_REDIRECT_URI = "https://my.home-assistant.io/redirect/oauth"
SUBSCRIPTION_KEY = "20eeaedcb86945afa3fe792cea89b8bf"

# API Endpoints
API_HOSTNAME = "api.hiloenergie.com"
API_LOCATIONS_URL = f"https://{API_HOSTNAME}/Automation/v1/api/Locations"
API_CHALLENGE_EVENTS_URL = f"https://{API_HOSTNAME}/challenge/v1/api/Locations/{{loc_id}}/Events"
PLATFORM_GRAPHQL_URL = "https://platform.hiloenergie.com/api/digital-twin/v3/graphql"

SESSION_PATH = Path(os.environ.get("JACKERY_HILO_SESSION_FILE", "/data/hilo-session.json"))

DEFAULT_REQUEST_TIMEOUT = 15.0
MIN_POLL_INTERVAL_S = 45.0  # Smart meter broadcasts Zigbee SEP power every ~60s
CHALLENGE_RECENT_WINDOW_S = 48 * 3600  # Keep active, upcoming, or finished within 48h
_HQ_TZ = ZoneInfo("America/Toronto")

# Digital Twin GraphQL Query for location and devices
QUERY_GET_LOCATION = """query getLocation($locationHiloId: String!) {
    getLocation(id:$locationHiloId) {
        hiloId
        lastUpdate
        lastUpdateVersion
        devices {
            deviceType
            hiloId
            physicalAddress
            connectionStatus
            ... on Gateway {
                connectionStatus
                controllerSoftwareVersion
                lastConnectionTime
                willBeConnectedToSmartMeter
                zigBeeChannel
                zigBeePairingModeEnhanced
                smartMeterZigBeeChannel
                smartMeterPairingStatus
            }
            ... on BasicSmartMeter {
                deviceType
                hiloId
                physicalAddress
                connectionStatus
                zigBeeChannel
                power {
                    value
                    kind
                }
            }
            ... on LowVoltageThermostat {
                coolTempSetpoint {
                    value
                }
                fanMode
                fanSpeed
                mode
                currentState
                power {
                    value
                    kind
                }
                ambientHumidity
                gDState
                ambientTemperature {
                    value
                    kind
                }
                ambientTempSetpoint {
                    value
                    kind
                }
                version
                zigbeeVersion
                connectionStatus
            }
            ... on BasicThermostat {
                deviceType
                hiloId
                physicalAddress
                connectionStatus
                ambientHumidity
                gDState
                version
                zigbeeVersion
                ambientTemperature {
                    value
                    kind
                }
                ambientTempSetpoint {
                    value
                    kind
                }
                heatDemand
                power {
                    value
                    kind
                }
                mode
            }
            ... on HeatingFloorThermostat {
                deviceType
                hiloId
                physicalAddress
                connectionStatus
                ambientHumidity
                power {
                    value
                    kind
                }
                ambientTemperature {
                    value
                    kind
                }
                ambientTempSetpoint {
                    value
                    kind
                }
            }
            ... on BasicSwitch {
                deviceType
                hiloId
                physicalAddress
                connectionStatus
                state
                power {
                    value
                    kind
                }
            }
            ... on BasicDimmer {
                deviceType
                hiloId
                physicalAddress
                connectionStatus
                state
                level
                power {
                    value
                    kind
                }
            }
            ... on WaterHeater {
                deviceType
                hiloId
                physicalAddress
                connectionStatus
                probeTemp {
                    value
                    kind
                }
                state
                power {
                    value
                    kind
                }
            }
            ... on BasicEVCharger {
                deviceType
                hiloId
                physicalAddress
                connectionStatus
                status
                power {
                    value
                    kind
                }
            }
        }
    }
}"""


class HiloError(IntegrationError, RuntimeError):
    """Base error for Hilo API failures."""


class HiloTransientError(HiloError, TransientError):
    """Temporary failure: network timeout, upstream error."""


class HiloConfigError(HiloError, ConfigError):
    """Auth failed or credentials missing."""


def _get_code_verifier() -> str:
    """Generate random cryptographic key string for PKCE code verifier."""
    code = base64.urlsafe_b64encode(os.urandom(40)).decode("utf-8")
    return re.sub(r"[^a-zA-Z0-9]+", "", code)


def _get_code_challenge(verifier: str) -> str:
    """Generate SHA-256 code challenge for PKCE."""
    sha = hashlib.sha256(verifier.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(sha).decode("utf-8").replace("=", "")


def _parse_iso_ts(val: Any) -> float | None:
    """Parse an ISO-8601 string or numeric epoch into unix seconds."""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    try:
        s = str(val).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _derive_flex_phases(raw_start_utc: Any, period: str) -> dict[str, str | None]:
    """Derive exact Hydro-Québec / Hilo phase windows in America/Toronto local time:
    AM: preheat 04:00-06:00, reduction 06:00-10:00, recovery 10:00-11:00
    PM: preheat 14:00-16:00, reduction 16:00-20:00, recovery 20:00-21:00
    """
    if not raw_start_utc:
        return {}
    try:
        dt_utc = datetime.fromisoformat(str(raw_start_utc).replace("Z", "+00:00"))
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        ld = dt_utc.astimezone(_HQ_TZ).date()
        if (period or "").upper() == "PM":
            p_s = datetime(ld.year, ld.month, ld.day, 14, 0, 0, tzinfo=_HQ_TZ)
            p_e = datetime(ld.year, ld.month, ld.day, 16, 0, 0, tzinfo=_HQ_TZ)
            r_s = p_e
            r_e = datetime(ld.year, ld.month, ld.day, 20, 0, 0, tzinfo=_HQ_TZ)
            rc_s = r_e
            rc_e = datetime(ld.year, ld.month, ld.day, 21, 0, 0, tzinfo=_HQ_TZ)
        else:
            p_s = datetime(ld.year, ld.month, ld.day, 4, 0, 0, tzinfo=_HQ_TZ)
            p_e = datetime(ld.year, ld.month, ld.day, 6, 0, 0, tzinfo=_HQ_TZ)
            r_s = p_e
            r_e = datetime(ld.year, ld.month, ld.day, 10, 0, 0, tzinfo=_HQ_TZ)
            rc_s = r_e
            rc_e = datetime(ld.year, ld.month, ld.day, 11, 0, 0, tzinfo=_HQ_TZ)
        return {
            "preheat_start": p_s.astimezone(timezone.utc).isoformat(),
            "preheat_end": p_e.astimezone(timezone.utc).isoformat(),
            "reduction_start": r_s.astimezone(timezone.utc).isoformat(),
            "reduction_end": r_e.astimezone(timezone.utc).isoformat(),
            "recovery_start": rc_s.astimezone(timezone.utc).isoformat(),
            "recovery_end": rc_e.astimezone(timezone.utc).isoformat(),
        }
    except Exception:
        return {"reduction_start": str(raw_start_utc)}


def _extract_event_window(ev: dict[str, Any]) -> tuple[float, float] | None:
    """Return (reduction_start_ts, reduction_end_ts) for a raw or normalized Hilo event."""
    phases = ev.get("phases") if isinstance(ev.get("phases"), dict) else {}
    red_start = (
        ev.get("reduction_start")
        or phases.get("reductionStartDateUTC")
        or phases.get("reduction_start")
    )
    red_end = (
        ev.get("reduction_end")
        or phases.get("reductionEndDateUTC")
        or phases.get("reduction_end")
    )
    if not red_start and ev.get("startDateUtc"):
        derived = _derive_flex_phases(ev.get("startDateUtc"), str(ev.get("period") or ""))
        red_start = derived.get("reduction_start")
        red_end = red_end or derived.get("reduction_end")
    r_s = _parse_iso_ts(red_start)
    if r_s is None:
        return None
    r_e = _parse_iso_ts(red_end)
    if r_e is None:
        r_e = r_s + 4 * 3600
    if r_e <= r_s:
        return None
    return (r_s, r_e)


class HiloClient:
    """Async client managing Hilo Azure B2C authentication, telemetry, and challenges."""

    def __init__(self, timeout: float = DEFAULT_REQUEST_TIMEOUT) -> None:
        self.timeout = timeout
        self._sessions: dict[str, dict[str, Any]] = {}
        self._cached_devices: dict[str, list[dict[str, Any]]] = {}
        self._cached_meters: dict[str, list[dict[str, Any]]] = {}
        self._cached_challenges: dict[str, list[dict[str, Any]]] = {}
        self._peak_event_windows: dict[str, list[tuple[float, float]]] = {}
        self._rate_plan_by_loc: dict[str, str] = {}
        self._historical_season_events: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._last_poll_ts: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._load_sessions()

    def _load_sessions(self) -> None:
        """Load persisted session tokens from disk."""
        try:
            if SESSION_PATH.exists():
                data = json.loads(SESSION_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._sessions = data
                    log.info("Restored persisted Hilo sessions for locations: %s", list(data.keys()))
        except Exception as e:
            log.debug("Failed to load persisted Hilo session: %s", e)

    def _save_sessions(self) -> None:
        """Persist session tokens to disk."""
        try:
            SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = str(SESSION_PATH) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._sessions, f)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, SESSION_PATH)
        except Exception as e:
            log.debug("Failed to save Hilo sessions: %s", e)

    def _clear_session(self, location_id: str | None = None) -> None:
        """Clear cached session for a location or all locations."""
        if location_id is None:
            self._sessions.clear()
            try:
                if SESSION_PATH.exists():
                    SESSION_PATH.unlink()
            except Exception:
                pass
        else:
            norm_id = location_id.strip().lower()
            if norm_id in self._sessions:
                del self._sessions[norm_id]
                self._save_sessions()

    async def login(
        self,
        location_id: str,
        email: str | None = None,
        password: str | None = None,
    ) -> dict[str, Any]:
        """
        Authenticate against Hilo Azure B2C portal using PKCE OAuth2 flow.
        Stores access_token and refresh_token for the location.
        """
        norm_id = (location_id or "").strip().lower()
        if not norm_id:
            raise HiloConfigError("Location ID required for Hilo login")

        if not email or not password:
            creds = hilo_creds.load(norm_id)
            if not creds:
                raise HiloConfigError(f"No Hilo credentials configured for location '{norm_id}'")
            email = creds["email"]
            password = creds["password"]

        verifier = _get_code_verifier()
        challenge = _get_code_challenge(verifier)

        auth_params = {
            "client_id": AUTH_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": AUTH_REDIRECT_URI,
            "response_mode": "query",
            "scope": AUTH_SCOPE,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }

        user_agent = (
            "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
        )

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            # Step 1: Request authorize page to get B2C transaction ID and CSRF token
            try:
                auth_res = await client.get(
                    AUTH_AUTHORIZE,
                    params=auth_params,
                    headers={"User-Agent": user_agent},
                )
                auth_res.raise_for_status()
            except httpx.HTTPError as e:
                raise HiloTransientError(f"Failed to reach Hilo login portal: {e}") from e

            m_settings = re.search(r"var SETTINGS = ({.*?});", auth_res.text, re.DOTALL)
            if not m_settings:
                raise HiloError("Failed to parse Azure B2C SETTINGS configuration")

            try:
                settings = json.loads(m_settings.group(1))
                trans_id = settings["transId"]
                csrf = settings["csrf"]
            except Exception as e:
                raise HiloError(f"Failed to extract transId or csrf token: {e}") from e

            # Step 2: Submit credentials to SelfAsserted endpoint
            self_asserted_url = (
                f"{AUTH_SELF_ASSERTED}?tx={urllib.parse.quote(trans_id)}&p=B2C_1A_SIGN_IN"
            )
            sa_headers = {
                "X-CSRF-TOKEN": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "User-Agent": user_agent,
            }
            sa_data = {
                "request_type": "RESPONSE",
                "signInName": email,
                "password": password,
            }

            try:
                sa_res = await client.post(self_asserted_url, headers=sa_headers, data=sa_data)
                sa_res.raise_for_status()
                sa_json = sa_res.json()
            except httpx.HTTPError as e:
                raise HiloTransientError(f"Error communicating with Hilo auth: {e}") from e
            except Exception as e:
                raise HiloError(f"Failed to parse auth response: {e}") from e

            if str(sa_json.get("status")) != "200":
                msg = sa_json.get("message") or sa_json.get("errorCode") or "Authentication failed"
                raise HiloConfigError(f"Hilo login error: {msg}")

            # Step 3: Call confirmed endpoint to obtain redirect with authorization code
            confirmed_url = (
                f"{AUTH_CONFIRMED}?csrf_token={urllib.parse.quote(csrf)}"
                f"&tx={urllib.parse.quote(trans_id)}&p=B2C_1A_SIGN_IN"
            )

            # We don't follow redirect so we can read the Location header with auth code
            conf_client = httpx.AsyncClient(
                timeout=self.timeout,
                cookies=client.cookies,
                follow_redirects=False,
            )
            async with conf_client:
                try:
                    conf_res = await conf_client.get(confirmed_url, headers={"User-Agent": user_agent})
                except httpx.HTTPError as e:
                    raise HiloTransientError(f"Failed to get authorization confirmation: {e}") from e

                redirect_url = conf_res.headers.get("Location")
                if not redirect_url:
                    raise HiloError("Missing redirect Location header from Hilo auth confirmation")

                parsed = urllib.parse.urlparse(redirect_url)
                qs = urllib.parse.parse_qs(parsed.query)
                code_list = qs.get("code")
                if not code_list or not code_list[0]:
                    err_desc = qs.get("error_description", ["Unknown auth error"])[0]
                    raise HiloConfigError(f"Hilo auth error during redirect: {err_desc}")
                auth_code = code_list[0]

            # Step 4: Exchange code for OAuth2 access & refresh tokens
            token_data = {
                "grant_type": "authorization_code",
                "client_id": AUTH_CLIENT_ID,
                "code": auth_code,
                "redirect_uri": AUTH_REDIRECT_URI,
                "code_verifier": verifier,
            }

            try:
                token_res = await client.post(AUTH_TOKEN, data=token_data)
                token_res.raise_for_status()
                token_json = token_res.json()
            except httpx.HTTPError as e:
                raise HiloTransientError(f"Token exchange failed: {e}") from e

            access_token = token_json.get("access_token")
            refresh_token = token_json.get("refresh_token")
            expires_in = int(token_json.get("expires_in", 3600))
            if not access_token:
                raise HiloError("No access_token returned by Hilo token endpoint")

            session_record = {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "expires_at": time.time() + expires_in,
                "email": email,
            }
            self._sessions[norm_id] = session_record
            self._save_sessions()
            log.info("Successfully authenticated Hilo for location '%s' (%s)", norm_id, email)
            return session_record

    async def _refresh_token(self, location_id: str) -> str | None:
        """Attempt to refresh OAuth access token using refresh_token."""
        norm_id = location_id.strip().lower()
        sess = self._sessions.get(norm_id)
        if not sess or not sess.get("refresh_token"):
            return None

        refresh_token = sess["refresh_token"]
        token_data = {
            "grant_type": "refresh_token",
            "client_id": AUTH_CLIENT_ID,
            "refresh_token": refresh_token,
        }

        async with shared_async_client(scope="hilo", timeout=self.timeout, httpx_mod=httpx) as client:
            try:
                res = await client.post(AUTH_TOKEN, data=token_data)
                res.raise_for_status()
                data = res.json()
                access_token = data.get("access_token")
                if not access_token:
                    return None
                sess["access_token"] = access_token
                if data.get("refresh_token"):
                    sess["refresh_token"] = data["refresh_token"]
                sess["expires_at"] = time.time() + int(data.get("expires_in", 3600))
                self._save_sessions()
                log.info("Refreshed Hilo access token for location '%s'", norm_id)
                return access_token
            except Exception as e:
                log.warning("Failed to refresh Hilo token for '%s': %s", norm_id, e)
                return None

    async def get_valid_token(self, location_id: str) -> str:
        """Return a valid access token, refreshing or re-authenticating as needed."""
        norm_id = location_id.strip().lower()
        sess = self._sessions.get(norm_id)
        now = time.time()

        if sess and sess.get("access_token") and sess.get("expires_at", 0) > (now + 300):
            return sess["access_token"]

        if sess and sess.get("refresh_token"):
            refreshed = await self._refresh_token(norm_id)
            if refreshed:
                return refreshed

        # Need full login
        sess_data = await self.login(norm_id)
        return sess_data["access_token"]

    async def test_credentials(
        self,
        location_id: str,
        email: str,
        password: str,
    ) -> dict[str, Any]:
        """
        Verify credentials by executing login and fetching location list.
        Returns {"ok": True, "locations": [...], "meters": [...]} or {"ok": False, "error": "..."}.
        """
        norm_id = (location_id or "").strip().lower()
        try:
            await self.login(norm_id, email, password)
            locs = await self.get_locations(norm_id)
            meters = []
            for loc in locs:
                loc_hilo_id = loc.get("locationHiloId")
                if loc_hilo_id:
                    devs = await self.query_digital_twin(norm_id, loc_hilo_id)
                    meters.extend([d for d in devs if d.get("deviceType") == "BasicSmartMeter"])
            return {
                "ok": True,
                "locations": locs,
                "meter_count": len(meters),
            }
        except Exception as e:
            log.warning("Hilo test_credentials failed for '%s': %s", norm_id, e)
            return {"ok": False, "error": str(e)}

    def _api_headers(self, token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Ocp-Apim-Subscription-Key": SUBSCRIPTION_KEY,
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "JackeryMonitor/1.0",
        }

    async def get_locations(self, location_id: str) -> list[dict[str, Any]]:
        """Fetch list of Hilo locations associated with the account."""
        norm_id = location_id.strip().lower()
        token = await self.get_valid_token(norm_id)

        async with shared_async_client(scope="hilo", timeout=self.timeout, httpx_mod=httpx) as client:
            try:
                res = await client.get(API_LOCATIONS_URL, headers=self._api_headers(token))
                res.raise_for_status()
                data = res.json()
                if isinstance(data, list):
                    return data
                return []
            except httpx.HTTPError as e:
                raise HiloTransientError(f"Failed to fetch Hilo locations: {e}") from e

    async def query_digital_twin(
        self,
        location_id: str,
        location_hilo_id: str,
    ) -> list[dict[str, Any]]:
        """Query Hilo digital twin GraphQL API for real-time device states."""
        norm_id = location_id.strip().lower()
        token = await self.get_valid_token(norm_id)

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "JackeryMonitor/1.0",
        }
        payload = {
            "query": QUERY_GET_LOCATION,
            "variables": {"locationHiloId": location_hilo_id},
        }

        async with shared_async_client(scope="hilo", timeout=self.timeout, httpx_mod=httpx) as client:
            try:
                res = await client.post(PLATFORM_GRAPHQL_URL, headers=headers, json=payload)
                res.raise_for_status()
                data = res.json()
                if "errors" in data:
                    log.warning("GraphQL errors in digital twin response: %s", data["errors"])
                loc_data = (data.get("data") or {}).get("getLocation") or {}
                devices = loc_data.get("devices") or []
                return devices
            except httpx.HTTPError as e:
                raise HiloTransientError(f"Failed to query Hilo digital twin: {e}") from e

    def _record_peak_windows(self, location_id: str, windows: list[tuple[float, float]]) -> None:
        """Merge and deduplicate (reduction_start_ts, reduction_end_ts) windows for a location."""
        norm_id = location_id.strip().lower()
        existing = set(self._peak_event_windows.get(norm_id, []))
        for s, e in windows:
            if e > s:
                existing.add((float(s), float(e)))
        self._peak_event_windows[norm_id] = sorted(existing)

    def get_peak_event_windows(self, location_id: str | None = None) -> list[tuple[float, float]]:
        """Return known Hilo Flex / peak reduction windows [(start_ts, end_ts)]."""
        if location_id:
            return list(self._peak_event_windows.get(location_id.strip().lower(), []))
        merged: set[tuple[float, float]] = set()
        for wins in self._peak_event_windows.values():
            merged.update(wins)
        return sorted(merged)

    async def get_challenges(
        self,
        location_id: str,
        hilo_loc_id: int | str,
        loc_hilo_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch Hilo Défi (peak demand challenge) events for a location."""
        norm_id = location_id.strip().lower()
        token = await self.get_valid_token(norm_id)
        now = time.time()

        events: list[dict[str, Any]] = []
        peak_windows: list[tuple[float, float]] = []
        url = API_CHALLENGE_EVENTS_URL.format(loc_id=hilo_loc_id)
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "JackeryMonitor/1.0",
        }

        async with shared_async_client(scope="hilo", timeout=self.timeout, httpx_mod=httpx) as client:
            try:
                res = await client.get(url, headers=headers)
                if res.status_code == 200:
                    data = res.json()
                    if isinstance(data, list):
                        events = data
                    elif isinstance(data, dict):
                        events = [data]
            except Exception as e:
                log.debug("Active events endpoint check for %s: %s", norm_id, e)

            # If no active challenge returned and loc_hilo_id is present, query season events
            if not events and loc_hilo_id:
                try:
                    summary_url = f"https://{API_HOSTNAME}/challenge/v1/api/Locations/{loc_hilo_id}/seasonssummary"
                    s_res = await client.get(summary_url, headers=self._api_headers(token))
                    if s_res.status_code == 200:
                        seasons = s_res.json()
                        if isinstance(seasons, list) and seasons:
                            def _season_sort_key(s: dict[str, Any]) -> int:
                                try:
                                    return int(s.get("season") or 0)
                                except (TypeError, ValueError):
                                    return 0

                            sorted_seasons = sorted(
                                [s for s in seasons if isinstance(s, dict)],
                                key=_season_sort_key,
                                reverse=True,
                            )
                            if sorted_seasons and sorted_seasons[0].get("ratePlan"):
                                self._rate_plan_by_loc[norm_id] = str(sorted_seasons[0]["ratePlan"])

                            for idx, s_info in enumerate(sorted_seasons[:2]):
                                season_yr = s_info.get("season")
                                r_plan = s_info.get("ratePlan")
                                p_id = s_info.get("periodId")
                                if not (season_yr and r_plan and p_id):
                                    continue

                                cache_key = (norm_id, f"{r_plan}_{season_yr}_{p_id}")
                                s_events: list[dict[str, Any]] | None = None
                                if idx > 0 and cache_key in self._historical_season_events:
                                    s_events = self._historical_season_events[cache_key]
                                else:
                                    s_events_url = (
                                        f"https://{API_HOSTNAME}/challenge/v1/api/Locations/{loc_hilo_id}"
                                        f"/rates/{r_plan}/seasons/{season_yr}/events?periodId={p_id}"
                                    )
                                    ev_res = await client.get(s_events_url, headers=self._api_headers(token))
                                    if ev_res.status_code == 200:
                                        s_data = ev_res.json()
                                        raw_list = s_data.get("events") if isinstance(s_data, dict) else s_data
                                        if isinstance(raw_list, list):
                                            s_events = raw_list
                                            if idx > 0:
                                                self._historical_season_events[cache_key] = raw_list

                                for ev in s_events or []:
                                    if not isinstance(ev, dict):
                                        continue
                                    ev_copy = dict(ev)
                                    ev_copy["_rate_plan"] = r_plan
                                    ev_copy["_season"] = season_yr
                                    win = _extract_event_window(ev_copy)
                                    if win is not None and ev_copy.get("isParticipating", True) is not False:
                                        peak_windows.append(win)
                                    # Only surface upcoming, active, or recently completed (<= 48h) events
                                    if win is not None and win[1] >= (now - CHALLENGE_RECENT_WINDOW_S):
                                        events.append(ev_copy)
                except Exception as e:
                    log.debug("Season events fetch failed for %s (%s): %s", norm_id, loc_hilo_id, e)

        if peak_windows:
            self._record_peak_windows(norm_id, peak_windows)

        return events

    async def poll_location(self, location_id: str, force: bool = False) -> dict[str, Any]:
        """
        Poll smart meters, connected devices, and challenges for a specific location.
        Updates internal cache and returns normalized summary.
        """
        norm_id = location_id.strip().lower()
        now = time.time()
        last_poll = self._last_poll_ts.get(norm_id, 0.0)
        if not force and (now - last_poll) < MIN_POLL_INTERVAL_S:
            return {
                "location_id": norm_id,
                "meters": self._cached_meters.get(norm_id, []),
                "devices": self._cached_devices.get(norm_id, []),
                "challenges": self._cached_challenges.get(norm_id, []),
            }

        async with self._lock:
            # Recheck after lock
            if not force and (time.time() - self._last_poll_ts.get(norm_id, 0.0)) < MIN_POLL_INTERVAL_S:
                return {
                    "location_id": norm_id,
                    "meters": self._cached_meters.get(norm_id, []),
                    "devices": self._cached_devices.get(norm_id, []),
                    "challenges": self._cached_challenges.get(norm_id, []),
                }

            loc_cfg = locations.get_location(norm_id)
            loc_title = loc_cfg.get("name") if loc_cfg else norm_id.capitalize()

            hilo_locs = await self.get_locations(norm_id)
            if not hilo_locs:
                log.warning("No Hilo locations found for '%s'", norm_id)
                return {"location_id": norm_id, "meters": [], "devices": [], "challenges": []}

            # Map matching location: match by name or use first location if only one
            matched_hilo_loc = None
            for hl in hilo_locs:
                h_name = (hl.get("name") or "").strip().lower()
                if h_name == norm_id or h_name == loc_title.lower():
                    matched_hilo_loc = hl
                    break
            if not matched_hilo_loc:
                matched_hilo_loc = hilo_locs[0]

            loc_hilo_id = matched_hilo_loc.get("locationHiloId")
            hilo_numeric_id = matched_hilo_loc.get("id")

            raw_devices: list[dict[str, Any]] = []
            if loc_hilo_id:
                raw_devices = await self.query_digital_twin(norm_id, loc_hilo_id)

            raw_challenges: list[dict[str, Any]] = []
            if hilo_numeric_id:
                raw_challenges = await self.get_challenges(norm_id, hilo_numeric_id, loc_hilo_id=loc_hilo_id)

            normalized_meters: list[dict[str, Any]] = []
            normalized_devices: list[dict[str, Any]] = []

            for d in raw_devices:
                dtype = d.get("deviceType") or "unknown"
                h_id = d.get("hiloId") or ""
                addr = d.get("physicalAddress") or ""
                clean_id = re.sub(r"[^a-zA-Z0-9_]", "_", h_id or addr or "dev")
                power_dict = d.get("power") or {}
                raw_power = power_dict.get("value")
                power_val = float(raw_power) if raw_power is not None else 0.0
                if (power_dict.get("kind") or "").upper() == "KILOWATT":
                    power_val *= 1000.0
                is_connected = (d.get("connectionStatus") == "CONNECTED")

                is_meter = (
                    dtype in ("BasicSmartMeter", "Meter", "SmartMeter")
                    or "meter" in dtype.lower()
                    or "smart_meter" in (addr or "").lower()
                )

                if is_meter:
                    meter_record = {
                        "device_sn": f"hilo_meter_{norm_id}_{clean_id}",
                        "name": f"Compteur HQ — {loc_title}",
                        "location_id": norm_id,
                        "location_name": loc_title,
                        "brand": "hilo",
                        "device_type": "smart_meter",
                        "power_w": power_val,
                        "online": is_connected,
                        "zigbee_channel": d.get("zigBeeChannel"),
                        "mac": addr,
                        "hilo_id": h_id,
                        "last_seen": int(now),
                    }
                    normalized_meters.append(meter_record)
                else:
                    temp_dict = d.get("ambientTemperature") or {}
                    temp_val = float(temp_dict.get("value")) if temp_dict.get("value") is not None else None
                    setpoint_dict = d.get("ambientTempSetpoint") or {}
                    setpoint_val = float(setpoint_dict.get("value")) if setpoint_dict.get("value") is not None else None

                    # Friendly device naming
                    if dtype in ("Hub", "Gateway"):
                        dev_name = f"Passerelle Hilo ({loc_title})"
                    elif dtype == "HeatingFloor":
                        dev_name = f"Plancher chauffant {addr} ({loc_title})" if addr else f"Plancher chauffant ({loc_title})"
                    elif dtype == "LowVoltageThermostat":
                        dev_name = f"Thermostat basse tension {addr} ({loc_title})" if addr else f"Thermostat basse tension ({loc_title})"
                    elif dtype in ("Tstat", "BasicThermostat", "Thermostat"):
                        dev_name = f"Thermostat {addr} ({loc_title})" if addr else f"Thermostat ({loc_title})"
                    elif dtype in ("Switch", "LightSwitch"):
                        dev_name = f"Interrupteur {addr} ({loc_title})" if addr else f"Interrupteur Hilo ({loc_title})"
                    elif dtype == "Dimmer":
                        dev_name = f"Gradateur {addr} ({loc_title})" if addr else f"Gradateur Hilo ({loc_title})"
                    elif dtype in ("SmartPlug", "Outlet"):
                        dev_name = f"Prise Hilo {addr} ({loc_title})" if addr else f"Prise Hilo ({loc_title})"
                    elif dtype == "WaterHeater":
                        dev_name = f"Chauffe-eau Hilo {addr} ({loc_title})" if addr else f"Chauffe-eau Hilo ({loc_title})"
                    else:
                        dev_name = f"{dtype} ({loc_title})"

                    dev_record = {
                        "device_sn": f"hilo_{norm_id}_{clean_id}",
                        "name": dev_name,
                        "location_id": norm_id,
                        "location_name": loc_title,
                        "brand": "hilo",
                        "device_type": dtype.lower(),
                        "power_w": power_val,
                        "online": is_connected,
                        "temp_c": temp_val,
                        "setpoint_c": setpoint_val,
                        "mode": d.get("mode") or d.get("state"),
                        "mac": addr,
                        "hilo_id": h_id,
                        "last_seen": int(now),
                    }
                    normalized_devices.append(dev_record)

            loc_plan_id = str((loc_cfg or {}).get("plan_id") or "").lower()
            normalized_challenges: list[dict[str, Any]] = []
            norm_windows: list[tuple[float, float]] = []
            for ev in raw_challenges:
                phases = ev.get("phases") or {}
                params = ev.get("parameters") or {}
                consumption = ev.get("consumption") or {}
                has_baseline = "baselineWh" in consumption and consumption.get("baselineWh") is not None
                has_current = "currentWh" in consumption and consumption.get("currentWh") is not None
                has_reward = "reward" in ev and ev.get("reward") is not None
                baseline_kwh = round(float(consumption["baselineWh"]) / 1000.0, 2) if has_baseline else None
                current_kwh = round(float(consumption["currentWh"]) / 1000.0, 2) if has_current else None
                reward_val = float(ev["reward"]) if has_reward else None

                period = (ev.get("period") or "").upper()
                red_start = phases.get("reductionStartDateUTC")
                red_end = phases.get("reductionEndDateUTC")
                pre_start = phases.get("preheatStartDateUTC")
                pre_end = phases.get("preheatEndDateUTC")
                rec_start = phases.get("recoveryStartDateUTC")
                rec_end = phases.get("recoveryEndDateUTC")

                # When events come from /rates/Flex/seasons/{season}/events, `phases` is absent
                # and `startDateUtc` is the anchor/preheat start. Derive exact local phase windows.
                raw_start_utc = ev.get("startDateUtc")
                if not red_start and raw_start_utc:
                    derived = _derive_flex_phases(raw_start_utc, period)
                    pre_start = pre_start or derived.get("preheat_start")
                    pre_end = pre_end or derived.get("preheat_end")
                    red_start = derived.get("reduction_start")
                    red_end = red_end or derived.get("reduction_end")
                    rec_start = rec_start or derived.get("recovery_start")
                    rec_end = rec_end or derived.get("recovery_end")

                p_s_ts = _parse_iso_ts(pre_start)
                r_s_ts = _parse_iso_ts(red_start)
                r_e_ts = _parse_iso_ts(red_end) or (r_s_ts + 4 * 3600 if r_s_ts is not None else None)
                rc_e_ts = _parse_iso_ts(rec_end)

                progress_val = ev.get("progress")
                if not progress_val and r_s_ts is not None:
                    if p_s_ts is not None and now < p_s_ts:
                        progress_val = "scheduled"
                    elif p_s_ts is not None and p_s_ts <= now < r_s_ts:
                        progress_val = "preheat"
                    elif now < r_s_ts:
                        progress_val = "scheduled"
                    elif r_e_ts is not None and now < r_e_ts:
                        progress_val = "inProgress"
                    elif rc_e_ts is not None and now < rc_e_ts:
                        progress_val = "recovery"
                    else:
                        progress_val = "completed"
                elif not progress_val:
                    progress_val = "unknown"

                is_part = bool(ev.get("isParticipating", True))
                if is_part and r_s_ts is not None and r_e_ts is not None and r_e_ts > r_s_ts:
                    norm_windows.append((r_s_ts, r_e_ts))

                rate_plan = (
                    ev.get("_rate_plan")
                    or ev.get("ratePlan")
                    or self._rate_plan_by_loc.get(norm_id)
                    or ("Flex" if loc_plan_id.startswith("hq-tarif-flex-d") else None)
                )

                ch_record = {
                    "location_id": norm_id,
                    "location_name": loc_title,
                    "event_id": ev.get("id"),
                    "period": period,
                    "progress": progress_val,
                    "is_participating": is_part,
                    "mode": params.get("mode", "standard"),
                    "rate_plan": rate_plan,
                    "season": ev.get("_season"),
                    "preheat_start": pre_start,
                    "preheat_end": pre_end,
                    "reduction_start": red_start,
                    "reduction_end": red_end,
                    "recovery_start": rec_start,
                    "recovery_end": rec_end,
                    "baseline_kwh": baseline_kwh,
                    "current_kwh": current_kwh,
                    "reward": reward_val,
                    "reduction_percent": ev.get("reductionPercent"),
                    "reduction_status": ev.get("reductionStatus"),
                }
                normalized_challenges.append(ch_record)

            if norm_windows:
                self._record_peak_windows(norm_id, norm_windows)

            self._cached_meters[norm_id] = normalized_meters
            self._cached_devices[norm_id] = normalized_devices
            self._cached_challenges[norm_id] = normalized_challenges
            self._last_poll_ts[norm_id] = now

            log.info(
                "Hilo poll for '%s': %d smart meters, %d devices, %d challenges",
                norm_id,
                len(normalized_meters),
                len(normalized_devices),
                len(normalized_challenges),
            )

            return {
                "location_id": norm_id,
                "meters": normalized_meters,
                "devices": normalized_devices,
                "challenges": normalized_challenges,
            }

    async def poll_all_locations(self, force: bool = False) -> dict[str, Any]:
        """Poll all locations with configured Hilo credentials."""
        configured = hilo_creds.configured_locations()
        if not configured:
            return {"meters": [], "devices": [], "challenges": []}

        all_meters: list[dict[str, Any]] = []
        all_devices: list[dict[str, Any]] = []
        all_challenges: list[dict[str, Any]] = []

        for loc_id in configured:
            try:
                res = await self.poll_location(loc_id, force=force)
                all_meters.extend(res.get("meters", []))
                all_devices.extend(res.get("devices", []))
                all_challenges.extend(res.get("challenges", []))
            except Exception as e:
                log.warning("Failed to poll Hilo location '%s': %s", loc_id, e)

        return {
            "meters": all_meters,
            "devices": all_devices,
            "challenges": all_challenges,
        }

    def get_cached_devices(self, location_id: str | None = None) -> list[dict[str, Any]]:
        """Return cached Hilo devices, optionally filtered by location_id."""
        if location_id:
            return list(self._cached_devices.get(location_id.strip().lower(), []))
        out: list[dict[str, Any]] = []
        for devs in self._cached_devices.values():
            out.extend(devs)
        return out

    def get_cached_meters(self, location_id: str | None = None) -> list[dict[str, Any]]:
        """Return cached Hilo smart meters, optionally filtered by location_id."""
        if location_id:
            return list(self._cached_meters.get(location_id.strip().lower(), []))
        out: list[dict[str, Any]] = []
        for meters in self._cached_meters.values():
            out.extend(meters)
        return out

    def get_cached_challenges(self, location_id: str | None = None) -> list[dict[str, Any]]:
        """Return cached Hilo challenge events, optionally filtered by location_id."""
        if location_id:
            return list(self._cached_challenges.get(location_id.strip().lower(), []))
        out: list[dict[str, Any]] = []
        for chs in self._cached_challenges.values():
            out.extend(chs)
        return out
