import os
import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient

import daikin_creds
import crypto_util
import auth
import server


@pytest.fixture
def client(tmp_path, monkeypatch):
    import daikin_client
    import daikin_rules
    monkeypatch.setattr(crypto_util, "KEY_PATH", str(tmp_path / ".key"))
    monkeypatch.setenv("JACKERY_DAIKIN_CREDS_FILE", str(tmp_path / "daikin-creds.json"))
    monkeypatch.setattr(daikin_creds, "PATH", str(tmp_path / "daikin-creds.json"))
    monkeypatch.setattr(daikin_client, "AIRCLEAN_PATH", tmp_path / "daikin-airclean.json")
    monkeypatch.setattr(daikin_rules, "RULES_FILE", str(tmp_path / "daikin-rules.json"))
    daikin_rules._runtime_status.clear()
    monkeypatch.setattr(auth, "verify_session", lambda tok: {"u": "testuser"})
    server.state.daikin._cached_devices.clear()
    server.state.daikin._air_clean_jobs.clear()
    server.state.daikin._air_clean_tasks.clear()
    with TestClient(server.app) as c:
        c.cookies.set(auth.COOKIE_NAME, "valid_mock_token.sig")
        yield c


def test_daikin_credentials_routes(client):
    # 1. Initially no creds
    res = client.get("/api/daikin/credentials")
    assert res.status_code == 200
    data = res.json()
    assert data["saved"] is False
    assert data["email"] is None

    # 2. Save creds (mock test_credentials)
    with patch.object(
        server.state.daikin,
        "test_credentials",
        new=AsyncMock(return_value={"ok": True, "locations": ["Maison"], "device_count": 1}),
    ):
        with patch.object(
            server.state.daikin,
            "poll_all_devices",
            new=AsyncMock(return_value=[]),
        ):
            save_res = client.post(
                "/api/daikin/credentials",
                json={
                    "email": "owner@example.com",
                    "integrator_token": "token123",
                    "api_key": "key456",
                },
            )
            assert save_res.status_code == 200
            assert save_res.json()["ok"] is True
            assert save_res.json()["email"] == "owner@example.com"

    # 3. Check credentials status
    status_res = client.get("/api/daikin/credentials")
    assert status_res.status_code == 200
    assert status_res.json()["saved"] is True
    assert status_res.json()["email"] == "owner@example.com"
    assert status_res.json()["has_api_key"] is True

    # 4. Delete credentials
    del_res = client.delete("/api/daikin/credentials")
    assert del_res.status_code == 200
    assert del_res.json()["ok"] is True

    status_res2 = client.get("/api/daikin/credentials")
    assert status_res2.json()["saved"] is False


def test_daikin_devices_and_control_routes(client):
    # Seed a cached device
    server.state.daikin._cached_devices["dev-100"] = {
        "id": "dev-100",
        "device_sn": "daikin_dev-100",
        "name": "Living Room",
        "brand": "daikin",
        "device_type": "thermostat",
        "model": "ONEPLUS",
        "location_id": "maison",
        "location_name": "Maison",
        "is_online": True,
        "temp_indoor_c": 21.0,
        "temp_outdoor_c": 10.0,
        "hum_indoor": 45.0,
        "hum_outdoor": 60.0,
        "equipment_status": 5,
        "equipment_status_desc": "Idle",
        "mode": 1,
        "mode_desc": "heat",
        "heat_setpoint_c": 21.0,
        "cool_setpoint_c": 24.0,
        "setpoint_delta": 2.0,
        "setpoint_min": 10.0,
        "setpoint_max": 32.0,
        "schedule_enabled": False,
        "fan_circulate": 0,
        "fan_circulate_speed": 0,
        "power_w": 0.0,
    }

    # 1. GET /api/daikin/devices
    res = client.get("/api/daikin/devices")
    assert res.status_code == 200
    devs = res.json()["devices"]
    assert len(devs) == 1
    assert devs[0]["id"] == "dev-100"

    # 2. PUT /api/daikin/device/{id}/msp
    with patch.object(
        server.state.daikin,
        "set_msp",
        new=AsyncMock(return_value={"ok": True, "payload": {"mode": 1, "heatSetpoint": 22.0, "coolSetpoint": 25.0}}),
    ):
        msp_res = client.put(
            "/api/daikin/device/dev-100/msp",
            json={"mode": 1, "heat_setpoint": 22.0, "cool_setpoint": 25.0},
        )
        assert msp_res.status_code == 200
        assert msp_res.json()["ok"] is True

    # 3. PUT /api/daikin/device/{id}/schedule
    with patch.object(
        server.state.daikin,
        "set_schedule",
        new=AsyncMock(return_value={"ok": True, "schedule_enabled": True}),
    ):
        sched_res = client.put(
            "/api/daikin/device/dev-100/schedule",
            json={"schedule_enabled": True},
        )
        assert sched_res.status_code == 200
        assert sched_res.json()["schedule_enabled"] is True

    # 4. PUT /api/daikin/device/{id}/fan
    with patch.object(
        server.state.daikin,
        "set_fan",
        new=AsyncMock(return_value={"ok": True, "payload": {"fanCirculate": 1, "fanCirculateSpeed": 1}}),
    ):
        fan_res = client.put(
            "/api/daikin/device/dev-100/fan",
            json={"fan_circulate": 1, "fan_circulate_speed": 1},
        )
        assert fan_res.status_code == 200
        assert fan_res.json()["ok"] is True


def test_daikin_air_clean_routes(client):
    server.state.daikin._cached_devices["dev-100"] = {
        "id": "dev-100",
        "device_sn": "daikin_dev-100",
        "name": "Living Room",
        "brand": "daikin",
        "device_type": "thermostat",
        "fan_circulate": 0,
        "fan_circulate_speed": 0,
    }

    # 1. Start Air Clean
    with patch.object(
        server.state.daikin,
        "set_fan",
        new=AsyncMock(return_value={"ok": True}),
    ):
        post_res = client.post(
            "/api/daikin/device/dev-100/air-clean",
            json={"duration_s": 10800},
        )
        assert post_res.status_code == 200
        data = post_res.json()
        assert data["ok"] is True
        assert data["air_clean"]["active"] is True
        assert data["air_clean"]["previous_fan_circulate"] == 0

        # 2. Check that GET /api/daikin/devices includes air_clean state
        get_res = client.get("/api/daikin/devices")
        assert get_res.status_code == 200
        devs = get_res.json()["devices"]
        assert len(devs) == 1
        assert devs[0]["air_clean"]["active"] is True

        # 3. Stop Air Clean
        del_res = client.delete("/api/daikin/device/dev-100/air-clean")
        assert del_res.status_code == 200
        assert del_res.json()["ok"] is True
        assert del_res.json()["air_clean"]["active"] is False


def test_daikin_fan_override_cancels_air_clean(client):
    server.state.daikin._cached_devices["dev-100"] = {
        "id": "dev-100",
        "device_sn": "daikin_dev-100",
        "name": "Living Room",
        "brand": "daikin",
        "device_type": "thermostat",
        "fan_circulate": 0,
        "fan_circulate_speed": 0,
    }

    with patch.object(
        server.state.daikin,
        "set_fan",
        new=AsyncMock(return_value={"ok": True}),
    ):
        # Start Air Clean
        client.post("/api/daikin/device/dev-100/air-clean", json={"duration_s": 10800})
        assert server.state.daikin.get_air_clean_state("dev-100")["active"] is True

        # User manually adjusts fan -> Air Clean should be cancelled
        fan_res = client.put(
            "/api/daikin/device/dev-100/fan",
            json={"fan_circulate": 2, "fan_circulate_speed": 0, "fan_circulate_duration_min": 15},
        )
        assert fan_res.status_code == 200
        assert server.state.daikin.get_air_clean_state("dev-100")["active"] is False


def test_daikin_rules_routes(client):
    server.state.daikin._cached_devices["dev-100"] = {
        "id": "dev-100",
        "device_sn": "daikin_dev-100",
        "name": "Living Room",
        "brand": "daikin",
        "device_type": "thermostat",
        "temp_indoor_c": 21.5,
        "temp_outdoor_c": -12.0,
        "hum_indoor": 40.0,
        "hum_outdoor": 55.0,
        "mode": 1,
        "equipment_status": 5,
        "geofencing_away": False,
        "fan_circulate": 0,
        "fan_circulate_speed": 0,
        "fan_circulate_duration": 0,
        "fan_circulate_duration_min": 0,
    }

    # 1. GET default rules config for device
    get_res = client.get("/api/daikin/device/dev-100/rules")
    assert get_res.status_code == 200
    data = get_res.json()
    assert data["device_id"] == "dev-100"
    assert data["rules_enabled"] is False
    assert data["rules"] == []

    # 2. PUT rules config and auto-evaluate
    set_fan_mock = AsyncMock(return_value={"ok": True})
    with patch.object(server.state.daikin, "set_fan", new=set_fan_mock):
        put_res = client.put(
            "/api/daikin/device/dev-100/rules",
            json={
                "rules_enabled": True,
                "timezone": "America/Toronto",
                "rules": [
                    {
                        "id": "cold_rule",
                        "name": "Grand froid (<-5°C)",
                        "enabled": True,
                        "conditions": {
                            "temp_outdoor_op": "<",
                            "temp_outdoor_val": -5.0,
                        },
                        "action": {
                            "duration_min": 15,
                            "fan_circulate_speed": 0,
                        },
                    }
                ],
                "fallback": {
                    "enabled": True,
                    "duration_min": 0,
                    "fan_circulate_speed": 0,
                },
            },
        )
        assert put_res.status_code == 200
        put_data = put_res.json()
        assert put_data["rules_enabled"] is True
        assert len(put_data["rules"]) == 1
        assert put_data["active_rule_id"] == "cold_rule"
        assert put_data["evaluation"]["applied"] is True
        set_fan_mock.assert_called_once_with(
            device_id="dev-100",
            fan_circulate=2,
            fan_circulate_speed=0,
            fan_circulate_duration=2,
            fan_circulate_start="00:00",
            fan_circulate_stop="23:45",
        )

    # 3. POST /api/daikin/device/{id}/rules/evaluate
    with patch.object(server.state.daikin, "set_fan", new=AsyncMock(return_value={"ok": True})):
        eval_res = client.post("/api/daikin/device/dev-100/rules/evaluate", json={"force": True})
        assert eval_res.status_code == 200
        assert eval_res.json()["evaluated"] is True
        assert eval_res.json()["active_rule_id"] == "cold_rule"


@pytest.mark.asyncio
async def test_daikin_peak_recovery_scenarios(tmp_path, monkeypatch):
    """Verify the two Daikin recovery scenarios after a peak event:
    1. If in Away mode before peak -> resumes in Away mode (set_away).
    2. If in any other setting before peak -> resumes programmed schedule (set_schedule).
    """
    import os
    import json
    import server

    baseline_file = str(tmp_path / "daikin-peak-baseline.json")
    monkeypatch.setenv("JACKERY_DAIKIN_PEAK_BASELINE_FILE", baseline_file)

    # Scenario 1: Device in Away mode
    server.state.daikin._cached_devices["dev-away"] = {
        "id": "dev-away",
        "device_sn": "daikin_dev-away",
        "name": "Chalet Away",
        "brand": "daikin",
        "device_type": "thermostat",
        "mode": 1,
        "heat_setpoint_c": 16.0,
        "cool_setpoint_c": 25.0,
        "geofencing_away": True,
        "schedule_enabled": False,
    }

    set_away_mock = AsyncMock(return_value={"ok": True})
    set_schedule_mock = AsyncMock(return_value={"ok": True})
    set_msp_mock = AsyncMock(return_value={"ok": True})

    with patch.object(server.state.daikin, "set_away", set_away_mock), \
         patch.object(server.state.daikin, "set_schedule", set_schedule_mock), \
         patch.object(server.state.daikin, "set_msp", set_msp_mock):

        # Offset before peak (e.g. preheat +2 or active -4)
        rule_offset = {
            "name": "Preheat",
            "action_type": "daikin_temp",
            "daikin_device_id": "dev-away",
            "daikin_temp_mode": "offset",
            "daikin_temp_delta": 2.0,
        }
        await server.state.automation._daikin_temp_setter(rule_offset)
        assert set_msp_mock.called

        # Recovery after peak -> must resume in Away mode!
        rule_restore = {
            "name": "Restore",
            "action_type": "daikin_temp",
            "daikin_device_id": "dev-away",
            "daikin_temp_mode": "restore",
        }
        await server.state.automation._daikin_temp_setter(rule_restore)
        set_away_mock.assert_called_once_with("dev-away", True)
        assert not set_schedule_mock.called

    # Scenario 2: Device in regular setting (e.g. manual hold or home)
    server.state.daikin._cached_devices["dev-home"] = {
        "id": "dev-home",
        "device_sn": "daikin_dev-home",
        "name": "Maison Home",
        "brand": "daikin",
        "device_type": "thermostat",
        "mode": 1,
        "heat_setpoint_c": 21.0,
        "cool_setpoint_c": 24.0,
        "geofencing_away": False,
        "schedule_enabled": False,  # manual hold
    }

    set_away_mock2 = AsyncMock(return_value={"ok": True})
    set_schedule_mock2 = AsyncMock(return_value={"ok": True})
    set_msp_mock2 = AsyncMock(return_value={"ok": True})

    with patch.object(server.state.daikin, "set_away", set_away_mock2), \
         patch.object(server.state.daikin, "set_schedule", set_schedule_mock2), \
         patch.object(server.state.daikin, "set_msp", set_msp_mock2):

        # Offset before peak
        rule_offset = {
            "name": "Preheat",
            "action_type": "daikin_temp",
            "daikin_device_id": "dev-home",
            "daikin_temp_mode": "offset",
            "daikin_temp_delta": 2.0,
        }
        await server.state.automation._daikin_temp_setter(rule_offset)

        # Recovery after peak -> must resume programmed schedule!
        rule_restore = {
            "name": "Restore",
            "action_type": "daikin_temp",
            "daikin_device_id": "dev-home",
            "daikin_temp_mode": "restore",
        }
        await server.state.automation._daikin_temp_setter(rule_restore)
        set_schedule_mock2.assert_called_once_with("dev-home", True)
        assert not set_away_mock2.called


def test_daikin_and_airthings_humidity_history(client, tmp_path, monkeypatch):
    """Verify Daikin indoor/outdoor humidity and co-located Airthings humidity are persisted and returned."""
    import time
    import server
    from energy_db import EnergyDB

    test_db = EnergyDB(str(tmp_path / "hum_history.db"))
    monkeypatch.setattr(server.state, "energy", test_db)

    now = time.time()
    daikin_dev = {
        "id": "dev-hum-1",
        "device_sn": "daikin_dev-hum-1",
        "name": "Main Room",
        "brand": "daikin",
        "device_type": "thermostat",
        "model": "Daikin One+",
        "location_id": "maison",
        "temp_indoor_c": 21.5,
        "temp_outdoor_c": 4.0,
        "hum_indoor": 43.0,
        "hum_outdoor": 68.0,
        "heat_setpoint_c": 21.0,
        "cool_setpoint_c": 24.0,
        "equipment_status": 3,
        "power_w": 1350.0,
        "state_details": {"backend": "mobile"},
    }
    server.state.daikin._cached_devices["dev-hum-1"] = daikin_dev

    # Record two Daikin samples and one co-located Airthings sample
    server._record_daikin_device_sample(daikin_dev, now - 120)
    server._record_daikin_device_sample({**daikin_dev, "hum_indoor": 45.0, "hum_outdoor": 70.0}, now - 60)

    test_db.upsert_device(
        device_sn="airthings_999",
        name="View Radon",
        model_name="Airthings View Radon",
        brand="airthings",
        device_type="iaq_sensor",
        location_id="maison",
    )
    test_db.record_airthings_sensor(
        "airthings_999",
        now - 60,
        {
            "device_sn": "airthings_999",
            "location_id": "maison",
            "radon_short_term_bq": 95.0,
            "radon_long_term_bq": 90.0,
            "temp_c": 19.5,
            "humidity_pct": 51.0,
            "battery_pct": 96,
        },
    )

    res = client.get("/api/daikin/history/device?device_sn=daikin_dev-hum-1&hours=6")
    assert res.status_code == 200
    payload = res.json()
    assert len(payload["history"]) >= 1
    latest = payload["history"][-1]
    assert latest["temp_c"] == 21.5
    assert latest["outdoor_temp_c"] == 4.0
    assert latest["hum_indoor"] in (43.0, 44.0, 45.0)
    assert latest["hum_outdoor"] in (68.0, 69.0, 70.0)

    assert len(payload["airthings_humidity"]) == 1
    at_entry = payload["airthings_humidity"][0]
    assert at_entry["name"] == "View Radon"
    assert at_entry["history"][-1]["humidity_pct"] == 51.0

    at_res = client.get("/api/airthings/history/device?device_sn=airthings_999&hours=24")
    assert at_res.status_code == 200
    at_json = at_res.json()
    assert len(at_json["history"]) == 1
    assert len(at_json["samples"]) == 1
    assert at_json["history"][0]["humidity_pct"] == 51.0


