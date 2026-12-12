import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient

import auth
import crypto_util
import hilo_creds
import server


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(crypto_util, "KEY_PATH", str(tmp_path / ".key"))
    monkeypatch.setenv("JACKERY_HILO_CREDS_FILE", str(tmp_path / "hilo-creds.json"))
    monkeypatch.setattr(hilo_creds, "PATH", str(tmp_path / "hilo-creds.json"))
    monkeypatch.setattr(auth, "verify_session", lambda tok: {"u": "testuser"})

    server.state.hilo._cached_meters.clear()
    server.state.hilo._cached_devices.clear()
    server.state.hilo._cached_challenges.clear()
    server.state.hilo._sessions.clear()

    with TestClient(server.app) as c:
        c.cookies.set(auth.COOKIE_NAME, "valid_mock_token.sig")
        yield c


def test_hilo_credentials_routes(client):
    # 1. Initially no credentials saved
    res = client.get("/api/hilo/credentials")
    assert res.status_code == 200
    data = res.json()
    assert data["saved"] is False
    assert data["configured"] == []
    assert "maison" in data["locations"]
    assert data["locations"]["maison"]["saved"] is False

    # 2. Save credentials for Maison
    with patch.object(
        server.state.hilo,
        "test_credentials",
        new=AsyncMock(return_value={"ok": True, "locations": [{"id": 1}], "meter_count": 1}),
    ):
        with patch.object(
            server.state.hilo,
            "poll_location",
            new=AsyncMock(return_value={"meters": [], "devices": [], "challenges": []}),
        ):
            save_res = client.post(
                "/api/hilo/credentials",
                json={
                    "location_id": "maison",
                    "email": "maison@example.com",
                    "password": "secret_password",
                },
            )
            assert save_res.status_code == 200
            assert save_res.json()["ok"] is True
            assert save_res.json()["location_id"] == "maison"
            assert save_res.json()["email"] == "maison@example.com"

    # 3. Check credentials status
    status_res = client.get("/api/hilo/credentials")
    assert status_res.status_code == 200
    data2 = status_res.json()
    assert data2["saved"] is True
    assert "maison" in data2["configured"]
    assert data2["locations"]["maison"]["saved"] is True
    assert data2["locations"]["maison"]["email"] == "maison@example.com"

    # 4. Delete credentials for Maison
    del_res = client.delete("/api/hilo/credentials?location_id=maison")
    assert del_res.status_code == 200
    assert del_res.json()["ok"] is True

    status_res3 = client.get("/api/hilo/credentials")
    assert status_res3.json()["saved"] is False


def test_hilo_devices_and_poll_routes(client):
    # Seed cached smart meter
    server.state.hilo._cached_meters["maison"] = [
        {
            "device_sn": "hilo_meter_maison_001122334455",
            "name": "Compteur HQ — Maison",
            "location_id": "maison",
            "location_name": "Maison",
            "brand": "hilo",
            "device_type": "smart_meter",
            "power_w": 3200.0,
            "online": True,
            "zigbee_channel": 15,
            "mac": "00:11:22:33:44:55",
            "last_seen": 1728888888,
        }
    ]

    server.state.hilo._cached_challenges["maison"] = [
        {
            "location_id": "maison",
            "location_name": "Maison",
            "event_id": 99,
            "period": "PM",
            "progress": "scheduled",
            "is_participating": True,
            "baseline_kwh": 14.5,
            "current_kwh": 3.2,
            "reward": 6.75,
        }
    ]

    # 1. GET /api/hilo/devices
    res = client.get("/api/hilo/devices")
    assert res.status_code == 200
    data = res.json()
    assert len(data["meters"]) == 1
    assert data["meters"][0]["power_w"] == 3200.0
    assert len(data["challenges"]) == 1
    assert data["challenges"][0]["event_id"] == 99

    # 2. POST /api/hilo/poll
    mock_poll_res = {
        "meters": [
            {
                "device_sn": "hilo_meter_maison_001122334455",
                "name": "Compteur HQ — Maison",
                "location_id": "maison",
                "location_name": "Maison",
                "brand": "hilo",
                "device_type": "smart_meter",
                "power_w": 2850.0,
                "online": True,
            }
        ],
        "devices": [],
        "challenges": [],
    }

    with patch.object(server.state.hilo, "poll_location", new=AsyncMock(return_value=mock_poll_res)):
        poll_res = client.post("/api/hilo/poll?location_id=maison")
        assert poll_res.status_code == 200
        poll_data = poll_res.json()
        assert len(poll_data["meters"]) == 1
        assert poll_data["meters"][0]["power_w"] == 2850.0


def test_hilo_meter_history_route(client):
    sn = "hilo_meter_maison_test"
    # Record a test sample in energy DB
    server.state.energy.record_load(device_sn=sn, ts=1728880000, power_w=2500.0)

    res = client.get(f"/api/hilo/history/meter?device_sn={sn}&hours=24")
    assert res.status_code == 200
    data = res.json()
    assert data["device_sn"] == sn
    assert "history" in data


def test_hilo_challenge_enrichment_flex_d_and_chalet_fallback(client):
    import time
    from datetime import datetime, timezone

    now = int(time.time())
    win_start = now - 3600
    win_end = now + 3600

    # Record meter samples for Maison inside the peak window
    maison_meter_sn = "hilo_meter_maison_enrich"
    server.state.energy.upsert_device(
        device_sn=maison_meter_sn, name="Compteur Maison", brand="hilo", device_type="meter", location_id="maison"
    )
    server.state.energy.record_load(device_sn=maison_meter_sn, ts=win_start + 60, power_w=2000.0)
    server.state.energy.record_load(device_sn=maison_meter_sn, ts=win_start + 360, power_w=2000.0)
    server.state.energy.record_load(device_sn=maison_meter_sn, ts=win_start + 660, power_w=2000.0)

    server.state.hilo._cached_meters["maison"] = [{
        "device_sn": maison_meter_sn,
        "name": "Compteur HQ — Maison",
        "location_id": "maison",
        "location_name": "Maison",
        "brand": "hilo",
        "device_type": "smart_meter",
        "power_w": 2000.0,
        "online": True,
        "zigbee_channel": 19,
    }]
    server.state.hilo._cached_challenges["maison"] = [{
        "location_id": "maison",
        "location_name": "Maison",
        "event_id": "flex-active",
        "period": "AM",
        "progress": "inProgress",
        "rate_plan": "Flex",
        "is_participating": True,
        "reduction_start": datetime.fromtimestamp(win_start, tz=timezone.utc).isoformat(),
        "reduction_end": datetime.fromtimestamp(win_end, tz=timezone.utc).isoformat(),
        "baseline_kwh": None,
        "current_kwh": None,
        "reward": None,
    }]

    # Record Chalet load samples (Chalet Hilo meter is 0W out of range)
    chalet_sinope_sn = "sinope_chalet_enrich_test"
    server.state.energy.upsert_device(
        device_sn=chalet_sinope_sn, name="Plinthe Chalet", brand="sinope", device_type="thermostat", location_id="chalet"
    )
    server.state.energy.record_load(device_sn=chalet_sinope_sn, ts=win_start + 60, power_w=1500.0)
    server.state.energy.record_load(device_sn=chalet_sinope_sn, ts=win_start + 360, power_w=1500.0)
    server.state.energy.record_load(device_sn=chalet_sinope_sn, ts=win_start + 660, power_w=1500.0)

    server.state.hilo._cached_meters["chalet"] = [{
        "device_sn": "hilo_meter_chalet_enrich",
        "name": "Compteur HQ — Chalet",
        "location_id": "chalet",
        "location_name": "Chalet",
        "brand": "hilo",
        "device_type": "smart_meter",
        "power_w": 0.0,
        "online": True,
    }]
    server.state.hilo._cached_challenges["chalet"] = [{
        "location_id": "chalet",
        "location_name": "Chalet",
        "event_id": "flex-chalet",
        "period": "AM",
        "progress": "inProgress",
        "rate_plan": "Flex",
        "is_participating": True,
        "reduction_start": datetime.fromtimestamp(win_start, tz=timezone.utc).isoformat(),
        "reduction_end": datetime.fromtimestamp(win_end, tz=timezone.utc).isoformat(),
        "baseline_kwh": None,
        "current_kwh": None,
        "reward": None,
    }]

    res = client.get("/api/hilo/devices")
    assert res.status_code == 200
    data = res.json()

    m_maison = next(m for m in data["meters"] if m["location_id"] == "maison")
    assert m_maison["is_flex_d"] is True
    assert m_maison["current_rate_cad"] > 0
    assert m_maison["today_cost_cad"] is not None

    ch_maison = next(c for c in data["challenges"] if c["event_id"] == "flex-active")
    assert ch_maison["is_flex_d"] is True
    assert ch_maison["peak_rate_cad"] == 0.46463
    assert ch_maison["phase"] == "in_progress"
    assert ch_maison["measured_source"] == "meter"
    assert ch_maison["measured_kwh"] > 0
    assert ch_maison["estimated_peak_cost_cad"] > 0

    ch_chalet = next(c for c in data["challenges"] if c["event_id"] == "flex-chalet")
    assert ch_chalet["measured_source"] == "estimated"
    assert ch_chalet["measured_kwh"] > 0
    assert ch_chalet["estimated_peak_cost_cad"] > 0

    est_res = client.get("/api/hilo/history/estimated?location_id=chalet&hours=24")
    assert est_res.status_code == 200
    est_data = est_res.json()
    assert est_data["location_id"] == "chalet"
    assert len(est_data["history"]) >= 1
    assert est_data["history"][0]["power_w"] > 0

