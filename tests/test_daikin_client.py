import os
import tempfile
import pytest
from unittest.mock import AsyncMock, patch

from daikin_client import (
    DaikinClient,
    DaikinConfigError,
    DaikinTransientError,
)
import daikin_client
import daikin_creds
import crypto_util
from pathlib import Path


@pytest.fixture(autouse=True)
def temp_creds(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        kp = os.path.join(td, ".key")
        cp = os.path.join(td, "daikin-creds.json")
        acp = os.path.join(td, "daikin-airclean.json")
        monkeypatch.setattr(crypto_util, "KEY_PATH", kp)
        monkeypatch.setattr(daikin_creds, "PATH", cp)
        monkeypatch.setattr(daikin_client, "AIRCLEAN_PATH", Path(acp))
        yield


def test_daikin_format_device():
    client = DaikinClient()
    raw_meta = {
        "id": "dev-daikin-01",
        "name": "Main Thermostat",
        "model": "ONEPLUS",
        "firmwareVersion": "2.3.5",
    }
    raw_attrs = {
        "equipmentStatus": 3,  # heating
        "mode": 1,             # heat
        "modeLimit": 1,
        "modeEmHeatAvailable": 0,
        "fan": 0,
        "fanCirculate": 1,
        "fanCirculateSpeed": 1,
        "heatSetpoint": 21.0,
        "coolSetpoint": 24.0,
        "setpointDelta": 2.0,
        "setpointMinimum": 10.0,
        "setpointMaximum": 32.0,
        "tempIndoor": 20.8,
        "humIndoor": 45.0,
        "tempOutdoor": -5.0,
        "humOutdoor": 75.0,
        "scheduleEnabled": False,
        "geofencingEnabled": False,
    }
    res = client._format_device(raw_meta, raw_attrs, "Maison")
    assert res["id"] == "dev-daikin-01"
    assert res["device_sn"] == "daikin_dev-daikin-01"
    assert res["name"] == "Main Thermostat"
    assert res["brand"] == "daikin"
    assert res["device_type"] == "thermostat"
    assert res["model"] == "ONEPLUS"
    assert res["location_id"] == "maison"
    assert res["temp_indoor_c"] == 20.8
    assert res["temp_outdoor_c"] == -5.0
    assert res["hum_indoor"] == 45.0
    assert res["hum_outdoor"] == 75.0
    assert res["equipment_status"] == 3
    assert res["equipment_status_desc"] == "Heating"
    assert res["mode"] == 1
    assert res["mode_desc"] == "heat"
    assert res["heat_setpoint_c"] == 21.0
    assert res["cool_setpoint_c"] == 24.0
    assert res["power_w"] == 1200.0
    assert res["is_online"] is True
    assert res["schedule_enabled"] is False


@pytest.mark.asyncio
async def test_daikin_token_acquisition(monkeypatch):
    daikin_creds.save("user@example.com", "token_123", "key_abc")
    client = DaikinClient()

    class MockResponse:
        def __init__(self, status_code, json_data):
            self.status_code = status_code
            self._json = json_data
            self.text = "OK"

        def json(self):
            return self._json

    async def mock_post(*args, **kwargs):
        return MockResponse(200, {
            "accessToken": "bearer-token-999",
            "accessTokenExpiresIn": 900,
            "tokenType": "Bearer",
        })

    with patch("httpx.AsyncClient.post", side_effect=mock_post):
        tok, key = await client.get_valid_token()
        assert tok == "bearer-token-999"
        assert key == "key_abc"

        # Subsequent call uses cache without network call
        with patch("httpx.AsyncClient.post", side_effect=Exception("Should not be called")):
            tok2, _ = await client.get_valid_token()
            assert tok2 == "bearer-token-999"


@pytest.mark.asyncio
async def test_daikin_poll_all_devices():
    daikin_creds.save("user@example.com", "tok", "key")
    client = DaikinClient()

    class MockResponse:
        def __init__(self, status_code, json_data):
            self.status_code = status_code
            self._json = json_data
            self.text = "OK"

        def json(self):
            return self._json

    async def mock_post(*args, **kwargs):
        return MockResponse(200, {"accessToken": "tok123", "accessTokenExpiresIn": 900})

    async def mock_request(method, url, **kwargs):
        if url.endswith("/devices"):
            return MockResponse(200, [
                {
                    "locationName": "Maison",
                    "devices": [
                        {
                            "id": "12345",
                            "name": "Salon",
                            "model": "ONEPLUS",
                            "firmwareVersion": "2.3.5",
                        }
                    ],
                }
            ])
        elif "/devices/12345" in url:
            return MockResponse(200, {
                "equipmentStatus": 1,  # cooling
                "mode": 2,             # cool
                "heatSetpoint": 20.0,
                "coolSetpoint": 22.0,
                "tempIndoor": 23.5,
                "tempOutdoor": 28.0,
                "humIndoor": 55.0,
                "humOutdoor": 60.0,
                "scheduleEnabled": True,
            })
        return MockResponse(404, {})

    with patch("httpx.AsyncClient.post", side_effect=mock_post):
        with patch.object(client, "_request", side_effect=mock_request):
            devs = await client.poll_all_devices(force=True)
            assert len(devs) == 1
            d = devs[0]
            assert d["id"] == "12345"
            assert d["device_sn"] == "daikin_12345"
            assert d["equipment_status"] == 1
            assert d["equipment_status_desc"] == "Cooling"
            assert d["temp_indoor_c"] == 23.5
            assert d["schedule_enabled"] is True


@pytest.mark.asyncio
async def test_daikin_set_msp_controls():
    daikin_creds.save("user@example.com", "tok", "key")
    client = DaikinClient()
    client._cached_devices["dev1"] = {
        "id": "dev1",
        "setpoint_delta": 2.0,
        "setpoint_min": 10.0,
        "setpoint_max": 32.0,
    }

    class MockResponse:
        status_code = 200
        text = "OK"
        def json(self): return {"message": "success"}

    captured_payload = {}
    async def mock_request(method, url, json_data=None, **kwargs):
        nonlocal captured_payload
        captured_payload = json_data
        return MockResponse()

    with patch.object(client, "_request", side_effect=mock_request):
        res = await client.set_msp("dev1", mode=1, heat_setpoint=21.5, cool_setpoint=22.0)
        assert res["ok"] is True
        # Since heat_setpoint 21.5 > cool_setpoint 22.0 - delta(2.0), cool_setpoint should be auto-adjusted to 23.5
        assert captured_payload["heatSetpoint"] == 21.5
        assert captured_payload["coolSetpoint"] == 23.5
        assert captured_payload["mode"] == 1


@pytest.mark.asyncio
async def test_daikin_set_schedule_and_fan():
    daikin_creds.save("user@example.com", "tok", "key")
    client = DaikinClient()
    client._cached_devices["dev1"] = {"id": "dev1"}

    class MockResponse:
        status_code = 200
        text = "OK"
        def json(self): return {"message": "success"}

    async def mock_request(method, url, json_data=None, **kwargs):
        return MockResponse()

    with patch.object(client, "_request", side_effect=mock_request):
        sched_res = await client.set_schedule("dev1", schedule_enabled=True)
        assert sched_res["ok"] is True
        assert client._cached_devices["dev1"]["schedule_enabled"] is True

        fan_res = await client.set_fan("dev1", fan_circulate=1, fan_circulate_speed=2)
        assert fan_res["ok"] is True
        assert client._cached_devices["dev1"]["fan_circulate"] == 1
        assert client._cached_devices["dev1"]["fan_circulate_speed"] == 2
        assert client._cached_devices["dev1"]["fan_circulate_duration_min"] == 60

        # Test hourly circulation interval (e.g. 30 min/h -> code 3, fanCirculate=2) + schedule window
        fan_res2 = await client.set_fan(
            "dev1",
            fan_circulate=2,
            fan_circulate_speed=1,
            fan_circulate_duration_min=30,
            fan_circulate_start="07:00",
            fan_circulate_stop="22:00",
        )
        assert fan_res2["ok"] is True
        assert client._cached_devices["dev1"]["fan_circulate"] == 2
        assert client._cached_devices["dev1"]["fan_circulate_duration"] == 3
        assert client._cached_devices["dev1"]["fan_circulate_duration_min"] == 30
        assert client._cached_devices["dev1"]["fan_circulate_start_slot"] == 28
        assert client._cached_devices["dev1"]["fan_circulate_stop_slot"] == 88
        assert client._cached_devices["dev1"]["fan_circulate_start_time"] == "07:00"
        assert client._cached_devices["dev1"]["fan_circulate_stop_time"] == "22:00"


@pytest.mark.asyncio
async def test_daikin_air_clean_start_and_stop():
    import time
    client = DaikinClient()
    client._cached_devices["dev1"] = {
        "id": "dev1",
        "fan_circulate": 0,
        "fan_circulate_speed": 0,
    }

    set_fan_mock = AsyncMock(return_value={"ok": True})
    with patch.object(client, "set_fan", new=set_fan_mock):
        # 1. Start Air Clean
        res = await client.start_air_clean("dev1", duration_s=10800)
        assert res["active"] is True
        assert res["previous_fan_circulate"] == 0
        assert res["previous_fan_circulate_speed"] == 0
        assert res["remaining_s"] > 10700

        # Verify fan set to continuous (1) medium (1)
        set_fan_mock.assert_called_with("dev1", fan_circulate=1, fan_circulate_speed=1)

        # 2. Query state
        st = client.get_air_clean_state("dev1")
        assert st["active"] is True
        assert st["duration_s"] == 10800

        # 3. Stop Air Clean and verify fan reverted to previous settings (0, 0)
        set_fan_mock.reset_mock()
        stop_res = await client.stop_air_clean("dev1", revert_fan=True)
        assert stop_res["active"] is False
        set_fan_mock.assert_called_with("dev1", 0, 0, fan_circulate_duration=0)

        # 4. State is now inactive
        st2 = client.get_air_clean_state("dev1")
        assert st2["active"] is False


@pytest.mark.asyncio
async def test_daikin_air_clean_persistence_and_init():
    import time
    client1 = DaikinClient()
    client1._cached_devices["dev1"] = {
        "id": "dev1",
        "fan_circulate": 2,
        "fan_circulate_speed": 1,
        "fan_circulate_duration": 3,
    }

    with patch.object(client1, "set_fan", new=AsyncMock(return_value={"ok": True})):
        await client1.start_air_clean("dev1", duration_s=10800)

    # Instantiate client2 and call init_air_clean
    client2 = DaikinClient()
    assert client2.get_air_clean_state("dev1")["active"] is False

    await client2.init_air_clean()
    st = client2.get_air_clean_state("dev1")
    assert st["active"] is True
    assert st["previous_fan_circulate"] == 2
    assert st["previous_fan_circulate_speed"] == 1
    assert st["previous_fan_circulate_duration"] == 3

    # Now simulate expiration while offline
    client2._air_clean_jobs["dev1"]["expires_at"] = time.time() - 10
    client2._save_air_clean_jobs()

    client3 = DaikinClient()
    revert_mock = AsyncMock(return_value={"ok": True})
    with patch.object(client3, "set_fan", new=revert_mock):
        await client3.init_air_clean()
        # Verify it reverted the expired job
        revert_mock.assert_called_with("dev1", 2, 1, fan_circulate_duration=3)
        assert client3.get_air_clean_state("dev1")["active"] is False


@pytest.mark.asyncio
async def test_daikin_air_clean_cancel_without_revert():
    client = DaikinClient()
    client._cached_devices["dev1"] = {
        "id": "dev1",
        "fan_circulate": 0,
        "fan_circulate_speed": 0,
    }

    with patch.object(client, "set_fan", new=AsyncMock(return_value={"ok": True})):
        await client.start_air_clean("dev1", duration_s=10800)

    set_fan_mock = AsyncMock(return_value={"ok": True})
    with patch.object(client, "set_fan", new=set_fan_mock):
        client.cancel_air_clean("dev1")
        set_fan_mock.assert_not_called()
        assert client.get_air_clean_state("dev1")["active"] is False


@pytest.mark.asyncio
async def test_daikin_air_clean_timer_expiration():
    import asyncio
    client = DaikinClient()
    client._cached_devices["dev1"] = {
        "id": "dev1",
        "fan_circulate": 0,
        "fan_circulate_speed": 2,
    }

    set_fan_mock = AsyncMock(return_value={"ok": True})
    with patch.object(client, "set_fan", new=set_fan_mock):
        # Start with very short duration (50ms)
        await client.start_air_clean("dev1", duration_s=0.05)
        set_fan_mock.assert_called_with("dev1", fan_circulate=1, fan_circulate_speed=1)
        set_fan_mock.reset_mock()

        # Wait for timer worker to fire and revert
        await asyncio.sleep(0.12)
        assert client.get_air_clean_state("dev1")["active"] is False
        set_fan_mock.assert_called_with("dev1", 0, 2, fan_circulate_duration=0)


def test_daikin_format_mobile_device_heat_kit_and_inverter_calibration():
    client = DaikinClient()
    meta = {
        "id": "dev-mobile-1",
        "name": "Main Room",
        "model": "ONEPLUS",
        "firmwareVersion": "4.1.6",
    }
    base_attrs = {
        "tempIndoor": 19.5,
        "tempOutdoor": -2.0,
        "equipmentStatus": 3,
        "mode": 1,
        "hspActive": 20.0,
        "cspActive": 22.0,
        "ctHeatingRatedPower": 295,
        "ctCoolingRatedPower": 380,
        "ctAHElectricHeatKitWattage": 5,  # 0-based index -> Option6 (15 kW)
        "ctAHElectricHeatKitSize": 10,    # Stage 1 = 10 kW, Stage 2 = +5 kW
        "ctAHHeaterKitOption1": 0,
        "ctAHHeaterKitOption2": 5,
        "ctAHHeaterKitOption3": 6,
        "ctAHHeaterKitOption4": 8,
        "ctAHHeaterKitOption5": 10,
        "ctAHHeaterKitOption6": 15,
        "ctAHHeaterKitOption7": 19,
        "ctOutdoorHeatRequestedDemand": 200,  # 100%
        "ctOutdoorCoolRequestedDemand": 0,
        "ctAHFanCurrentDemandStatus": 160,
        "ctAHCurrentIndoorAirflow": 1228,
        "ctAHHeatRequestedDemand": 0,
    }

    # 1. Aux 0% -> 15 kW kit detected, 0 W aux
    res0 = client._format_mobile_device(meta, base_attrs, "Maison")
    assert res0["aux_heat_demand_pct"] == 0.0
    assert res0["state_details"]["aux_heat_kit_kw"] == 15.0
    assert res0["state_details"]["aux_power_w"] == 0.0

    # 2. Asymmetric 15 kW 2-stage kit at 50% (Stage 1: 10 kW * 0.95 = 9500 W)
    attrs_50 = dict(base_attrs, ctAHHeatRequestedDemand=100)
    res50 = client._format_mobile_device(meta, attrs_50, "Maison")
    assert res50["aux_heat_demand_pct"] == 50.0
    assert res50["state_details"]["aux_power_w"] == 9500.0
    expected_blower_1228 = 20.0 + 380.0 * ((1228.0 / 1450.0) ** 2.2)
    assert res50["power_w"] == pytest.approx(2950.0 + expected_blower_1228 + 9500.0, abs=0.2)

    # 3. Asymmetric 15 kW 2-stage kit at 100% (Stage 1+2: 15 kW * 0.95 = 14250 W)
    attrs_100 = dict(base_attrs, ctAHHeatRequestedDemand=200)
    res100 = client._format_mobile_device(meta, attrs_100, "Maison")
    assert res100["aux_heat_demand_pct"] == 100.0
    assert res100["state_details"]["aux_power_w"] == 14250.0
    assert res100["power_w"] == pytest.approx(2950.0 + expected_blower_1228 + 14250.0, abs=0.2)

    # 4. Symmetric 10 kW kit (Option5=10, Size=10)
    sym_attrs = dict(base_attrs, ctAHElectricHeatKitWattage=4, ctAHHeatRequestedDemand=100)
    res_sym_50 = client._format_mobile_device(meta, sym_attrs, "Maison")
    assert res_sym_50["state_details"]["aux_heat_kit_kw"] == 10.0
    assert res_sym_50["state_details"]["aux_power_w"] == 4750.0
    res_sym_100 = client._format_mobile_device(
        meta, dict(sym_attrs, ctAHHeatRequestedDemand=200), "Maison"
    )
    assert res_sym_100["state_details"]["aux_power_w"] == 9500.0

    # 5. Fallback without option table
    assert daikin_client._resolve_electric_heat_kit_kw({"ctAHElectricHeatKitSize": 10}) == (10.0, None)

    # 6. Convex inverter heating curve at 25%, 50%, 100%
    blower_877 = 20.0 + 380.0 * ((877.0 / 1450.0) ** 2.2)
    res_hp25 = client._format_mobile_device(
        meta,
        dict(base_attrs, ctOutdoorHeatRequestedDemand=50, ctAHCurrentIndoorAirflow=877),
        "Maison",
    )
    assert res_hp25["power_w"] == pytest.approx(450.0 + 2500.0 * (0.25 ** 1.75) + blower_877, abs=0.2)

    res_hp50 = client._format_mobile_device(
        meta,
        dict(base_attrs, ctOutdoorHeatRequestedDemand=100, ctAHCurrentIndoorAirflow=877),
        "Maison",
    )
    assert res_hp50["power_w"] == pytest.approx(450.0 + 2500.0 * (0.50 ** 1.75) + blower_877, abs=0.2)

    blower_1131 = 20.0 + 380.0 * ((1131.0 / 1450.0) ** 2.2)
    res_hp100 = client._format_mobile_device(
        meta,
        dict(base_attrs, ctOutdoorHeatRequestedDemand=200, ctAHCurrentIndoorAirflow=1131),
        "Maison",
    )
    assert res_hp100["power_w"] == pytest.approx(2950.0 + blower_1131, abs=0.2)


def test_daikin_format_mobile_device_sentinel_rejection():
    client = DaikinClient()
    meta = {
        "id": "dev-mobile-sentinel",
        "name": "Main Room",
        "model": "ONEPLUS",
        "firmwareVersion": "4.1.6",
    }
    sentinel_attrs = {
        "tempIndoor": 21.0,
        "tempOutdoor": 5.0,
        "equipmentStatus": 3,
        "mode": 1,
        "ctOutdoorHeatRequestedDemand": 255,
        "ctOutdoorCoolRequestedDemand": 255,
        "ctAHFanCurrentDemandStatus": 255,
        "ctAHHeatRequestedDemand": 255,
        "ctAHElectricHeatKitWattage": 255,
        "ctHeatingRatedPower": 65535,
        "ctCoolingRatedPower": 65535,
        "ctAHCurrentIndoorAirflow": 65535,
        "ctIFCIndoorBlowerAirflow": 65535,
    }
    res = client._format_mobile_device(meta, sentinel_attrs, "Maison")
    assert res["heatpump_demand_pct"] is None
    assert res["cooling_demand_pct"] is None
    assert res["fan_demand_pct"] is None
    assert res["aux_heat_demand_pct"] is None
    assert res["fan_cfm"] is None
    assert res["state_details"]["aux_heat_kit_kw"] == 10.0
    assert res["state_details"]["aux_power_w"] == 0.0
    assert res["power_w"] == 1250.0

    # Idle with sentinels drops cleanly to standby_w (35.0 W)
    res_idle = client._format_mobile_device(meta, dict(sentinel_attrs, equipmentStatus=5), "Maison")
    assert res_idle["power_w"] == 35.0
