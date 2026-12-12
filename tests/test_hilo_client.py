import json
import pytest
from unittest.mock import AsyncMock, patch, MagicMock
import httpx

from hilo_client import (
    HiloClient,
    HiloConfigError,
    HiloTransientError,
    _get_code_challenge,
    _get_code_verifier,
)


def test_pkce_helpers():
    verifier = _get_code_verifier()
    assert len(verifier) >= 40
    challenge = _get_code_challenge(verifier)
    assert len(challenge) > 20
    assert "=" not in challenge


@pytest.mark.asyncio
async def test_hilo_login_success(monkeypatch, tmp_path):
    session_file = tmp_path / "hilo-session.json"
    monkeypatch.setattr("hilo_client.SESSION_PATH", session_file)

    client = HiloClient()

    # Mock authorize response with SETTINGS
    html_body = """
    <html>
    <script>
    var SETTINGS = {"transId": "tx-12345", "csrf": "csrf-secret-abc"};
    </script>
    </html>
    """

    auth_res = MagicMock()
    auth_res.status_code = 200
    auth_res.text = html_body
    auth_res.raise_for_status = MagicMock()

    sa_res = MagicMock()
    sa_res.status_code = 200
    sa_res.json.return_value = {"status": "200"}
    sa_res.raise_for_status = MagicMock()

    conf_res = MagicMock()
    conf_res.status_code = 302
    conf_res.headers = {
        "Location": "https://my.home-assistant.io/redirect/oauth?code=mock_auth_code_xyz"
    }

    token_res = MagicMock()
    token_res.status_code = 200
    token_res.json.return_value = {
        "access_token": "mock_access_token_111",
        "refresh_token": "mock_refresh_token_222",
        "expires_in": 3600,
    }
    token_res.raise_for_status = MagicMock()

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get, \
         patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_get.side_effect = [auth_res, conf_res]
        mock_post.side_effect = [sa_res, token_res]

        sess = await client.login("maison", "user@example.com", "mypassword")
        assert sess["access_token"] == "mock_access_token_111"
        assert sess["refresh_token"] == "mock_refresh_token_222"
        assert "maison" in client._sessions


@pytest.mark.asyncio
async def test_hilo_login_invalid_credentials(monkeypatch, tmp_path):
    session_file = tmp_path / "hilo-session.json"
    monkeypatch.setattr("hilo_client.SESSION_PATH", session_file)

    client = HiloClient()

    html_body = '<script>var SETTINGS = {"transId": "tx-1", "csrf": "csrf-1"};</script>'
    auth_res = MagicMock()
    auth_res.status_code = 200
    auth_res.text = html_body
    auth_res.raise_for_status = MagicMock()

    sa_res = MagicMock()
    sa_res.status_code = 200
    sa_res.json.return_value = {
        "status": "400",
        "errorCode": "AADB2C90053",
        "message": "Invalid email or password.",
    }
    sa_res.raise_for_status = MagicMock()

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get, \
         patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_get.return_value = auth_res
        mock_post.return_value = sa_res

        with pytest.raises(HiloConfigError) as exc_info:
            await client.login("maison", "user@example.com", "wrongpassword")
        assert "Invalid email or password" in str(exc_info.value)


@pytest.mark.asyncio
async def test_hilo_poll_location(monkeypatch, tmp_path):
    session_file = tmp_path / "hilo-session.json"
    monkeypatch.setattr("hilo_client.SESSION_PATH", session_file)

    client = HiloClient()
    # Pre-populate valid token
    client._sessions["maison"] = {
        "access_token": "valid_token",
        "refresh_token": "valid_refresh",
        "expires_at": 9999999999,
        "email": "user@example.com",
    }

    mock_locs = [
        {"id": 1001, "locationHiloId": "loc:hilo:1001", "name": "Maison"}
    ]

    mock_digital_twin_devices = [
        {
            "deviceType": "Gateway",
            "hiloId": "Gateway:00:11:22:33:44:55",
            "physicalAddress": "00:11:22:33:44:55",
            "connectionStatus": "CONNECTED",
            "controllerSoftwareVersion": "2.4.1",
        },
        {
            "deviceType": "BasicSmartMeter",
            "hiloId": "BasicSmartMeter:AA:BB:CC:DD:EE:FF",
            "physicalAddress": "AA:BB:CC:DD:EE:FF",
            "connectionStatus": "CONNECTED",
            "zigBeeChannel": 15,
            "power": {"value": 2450.0, "kind": "W"},
        },
        {
            "deviceType": "Meter",
            "hiloId": "Meter:00:22:33:44:55:66",
            "physicalAddress": "00:22:33:44:55:66",
            "connectionStatus": "CONNECTED",
            "zigBeeChannel": 19,
            "power": {"value": 1.45, "kind": "KILOWATT"},
        },
        {
            "deviceType": "LowVoltageThermostat",
            "hiloId": "LowVoltageThermostat:11:22:33:44:55:66",
            "physicalAddress": "11:22:33:44:55:66",
            "connectionStatus": "CONNECTED",
            "mode": "Heat",
            "ambientTemperature": {"value": 21.0, "kind": "C"},
            "ambientTempSetpoint": {"value": 22.0, "kind": "C"},
            "power": {"value": 1500.0, "kind": "W"},
        },
    ]

    mock_challenges = [
        {
            "id": 55,
            "period": "PM",
            "progress": "scheduled",
            "isParticipating": True,
            "reward": 4.50,
            "parameters": {"mode": "ambitious"},
            "consumption": {"baselineWh": 12000.0, "currentWh": 3000.0},
            "phases": {
                "preheatStartDateUTC": "2026-10-13T20:00:00Z",
                "preheatEndDateUTC": "2026-10-13T22:00:00Z",
                "reductionStartDateUTC": "2026-10-13T22:00:00Z",
                "reductionEndDateUTC": "2026-10-14T02:00:00Z",
                "recoveryStartDateUTC": "2026-10-14T02:00:00Z",
                "recoveryEndDateUTC": "2026-10-14T03:00:00Z",
            },
        }
    ]

    with patch.object(client, "get_locations", new_callable=AsyncMock) as mock_get_locs, \
         patch.object(client, "query_digital_twin", new_callable=AsyncMock) as mock_dt, \
         patch.object(client, "get_challenges", new_callable=AsyncMock) as mock_ch:
        mock_get_locs.return_value = mock_locs
        mock_dt.return_value = mock_digital_twin_devices
        mock_ch.return_value = mock_challenges

        res = await client.poll_location("maison", force=True)
        assert res["location_id"] == "maison"
        assert len(res["meters"]) == 2
        m1 = res["meters"][0]
        assert m1["device_type"] == "smart_meter"
        assert m1["power_w"] == 2450.0
        assert m1["online"] is True
        assert m1["mac"] == "AA:BB:CC:DD:EE:FF"

        m2 = res["meters"][1]
        assert m2["device_type"] == "smart_meter"
        assert m2["power_w"] == 1450.0  # 1.45 kW * 1000
        assert m2["online"] is True
        assert m2["zigbee_channel"] == 19

        assert len(res["devices"]) == 2  # Gateway + Thermostat
        assert len(res["challenges"]) == 1
        ch = res["challenges"][0]
        assert ch["event_id"] == 55
        assert ch["period"] == "PM"
        assert ch["reward"] == 4.50
        assert ch["baseline_kwh"] == 12.0
        assert ch["current_kwh"] == 3.0

        # Verify caching
        cached_meters = client.get_cached_meters("maison")
        assert len(cached_meters) == 2
        assert cached_meters[0]["power_w"] == 2450.0
        assert cached_meters[1]["power_w"] == 1450.0

        cached_ch = client.get_cached_challenges("maison")
        assert len(cached_ch) == 1


@pytest.mark.asyncio
async def test_hilo_get_challenges_filters_stale_seasons_and_tracks_peak_windows(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    session_file = tmp_path / "hilo-session.json"
    monkeypatch.setattr("hilo_client.SESSION_PATH", session_file)

    client = HiloClient()
    client._sessions["maison"] = {
        "access_token": "valid_token",
        "refresh_token": "valid_refresh",
        "expires_at": 9999999999,
        "email": "user@example.com",
    }

    now_dt = datetime.now(timezone.utc)
    # 1) Old event (> 9 months ago, e.g. 270 days ago)
    old_start = (now_dt - timedelta(days=270)).replace(hour=10, minute=0, second=0, microsecond=0).isoformat()
    # 2) Recent event ended ~4h ago (within 48h window) — build using yesterday AM local or start 8h ago
    recent_start_dt = now_dt - timedelta(hours=10)
    # 3) Future event tomorrow
    future_start_dt = now_dt + timedelta(hours=24)

    res_404 = MagicMock(status_code=404)
    res_summary = MagicMock(status_code=200)
    res_summary.json.return_value = [
        {"season": "2025", "ratePlan": "Flex", "periodId": "p25"},
        {"season": "2026", "ratePlan": "Flex", "periodId": "p26"},
    ]
    res_2026 = MagicMock(status_code=200)
    res_2026.json.return_value = {"events": []}
    res_2025 = MagicMock(status_code=200)
    res_2025.json.return_value = {
        "events": [
            {"id": "old-mar-18", "period": "AM", "startDateUtc": old_start, "isParticipating": True},
        ]
    }

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.side_effect = [res_404, res_summary, res_2026, res_2025]
        evs = await client.get_challenges("maison", 59998, loc_hilo_id="urn:hilo:loc:1")
        # Stale seasonal events > 48h old must NOT surface in active challenges list
        assert evs == []
        # Historical peak window IS retained for cost accounting
        assert len(client.get_peak_event_windows("maison")) == 1

    # Now test poll_location with a recent Flex event (<48h) + missing consumption/reward fields
    res_404_b = MagicMock(status_code=404)
    res_2026_recent = MagicMock(status_code=200)
    res_2026_recent.json.return_value = {
        "events": [
            {
                "id": "recent-1",
                "period": "AM",
                "startDateUtc": recent_start_dt.isoformat(),
                "isParticipating": True,
                "reductionPercent": 42,
            },
            {
                "id": "future-1",
                "period": "PM",
                "startDateUtc": future_start_dt.isoformat(),
                "isParticipating": True,
            },
            {
                "id": "too-old-60h",
                "period": "AM",
                "startDateUtc": (now_dt - timedelta(days=4)).isoformat(),
                "isParticipating": True,
            },
        ]
    }
    res_summary_b = MagicMock(status_code=200)
    res_summary_b.json.return_value = [
        {"season": "2026", "ratePlan": "Flex", "periodId": "p26"},
    ]

    with patch.object(client, "get_locations", new_callable=AsyncMock, return_value=[{"id": 59998, "locationHiloId": "urn:hilo:loc:1", "name": "Maison"}]), \
         patch.object(client, "query_digital_twin", new_callable=AsyncMock, return_value=[]), \
         patch("httpx.AsyncClient.get", new_callable=AsyncMock, side_effect=[res_404_b, res_summary_b, res_2026_recent]):
        poll_res = await client.poll_location("maison", force=True)
        # Only events within 48h or future are surfaced (too-old-60h excluded)
        ids = {c["event_id"] for c in poll_res["challenges"]}
        assert "too-old-60h" not in ids
        assert "future-1" in ids
        for c in poll_res["challenges"]:
            assert c["rate_plan"] == "Flex"
            assert c["reward"] is None
            assert c["baseline_kwh"] is None
            assert c["current_kwh"] is None

