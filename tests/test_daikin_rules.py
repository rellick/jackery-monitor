from datetime import datetime
from zoneinfo import ZoneInfo
import pytest
from unittest.mock import AsyncMock

import daikin_rules


@pytest.fixture(autouse=True)
def isolated_rules_file(tmp_path, monkeypatch):
    monkeypatch.setattr(daikin_rules, "RULES_FILE", str(tmp_path / "daikin-rules.json"))
    daikin_rules._runtime_status.clear()


class FakeDaikinClient:
    def __init__(self, dev):
        self.dev = dev
        self.set_fan = AsyncMock(return_value={"ok": True})

    def get_cached_devices(self):
        return [self.dev]

    def get_air_clean_state(self, device_id):
        return self.dev.get("air_clean") or {"active": False}


def _sample_device(**overrides):
    base = {
        "id": "dev-1",
        "device_sn": "daikin_dev-1",
        "name": "Thermostat Principal",
        "temp_outdoor_c": 5.0,
        "temp_indoor_c": 21.0,
        "hum_indoor": 42.0,
        "hum_outdoor": 65.0,
        "mode": 1,  # Heat
        "equipment_status": 5,  # Idle
        "geofencing_away": False,
        "fan_circulate": 0,
        "fan_circulate_speed": 0,
        "fan_circulate_duration": 0,
        "fan_circulate_duration_min": 0,
        "fan_circulate_start_slot": 0,
        "fan_circulate_stop_slot": 95,
        "air_clean": {"active": False},
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_outdoor_temperature_operators():
    dev_cold = _sample_device(temp_outdoor_c=-10.0)
    dev_mild = _sample_device(temp_outdoor_c=8.0)
    dev_hot = _sample_device(temp_outdoor_c=27.0)

    daikin_rules.set_rules(
        "dev-1",
        {
            "rules_enabled": True,
            "rules": [
                {
                    "id": "r_cold",
                    "name": "Cold < -5",
                    "enabled": True,
                    "conditions": {"temp_outdoor_op": "<", "temp_outdoor_val": -5},
                    "action": {"duration_min": 15, "fan_circulate_speed": 0},
                },
                {
                    "id": "r_mild",
                    "name": "Mild between -5 and 18",
                    "enabled": True,
                    "conditions": {
                        "temp_outdoor_op": "between",
                        "temp_outdoor_val": -5,
                        "temp_outdoor_max": 18,
                    },
                    "action": {"duration_min": 30, "fan_circulate_speed": 0},
                },
                {
                    "id": "r_hot",
                    "name": "Hot > 24",
                    "enabled": True,
                    "conditions": {"temp_outdoor_op": ">", "temp_outdoor_val": 24},
                    "action": {"duration_min": 45, "fan_circulate_speed": 1},
                },
            ],
        },
    )

    ev_cold = await daikin_rules.evaluate_device_rules(FakeDaikinClient(dev_cold), dev_cold)
    assert ev_cold["active_rule_id"] == "r_cold"
    assert ev_cold["action"]["fan_circulate"] == 2
    assert ev_cold["action"]["duration_min"] == 15

    ev_mild = await daikin_rules.evaluate_device_rules(FakeDaikinClient(dev_mild), dev_mild)
    assert ev_mild["active_rule_id"] == "r_mild"
    assert ev_mild["action"]["duration_min"] == 30

    ev_hot = await daikin_rules.evaluate_device_rules(FakeDaikinClient(dev_hot), dev_hot)
    assert ev_hot["active_rule_id"] == "r_hot"
    assert ev_hot["action"]["duration_min"] == 45
    assert ev_hot["action"]["fan_circulate_speed"] == 1


def test_time_window_overnight_and_days_of_week():
    dev = _sample_device(temp_outdoor_c=5.0)
    cfg = daikin_rules.set_rules(
        "dev-1",
        {
            "rules_enabled": True,
            "timezone": "America/Toronto",
            "rules": [
                {
                    "id": "night_quiet",
                    "name": "Nuit calme (22:00-07:00)",
                    "enabled": True,
                    "conditions": {
                        "time_enabled": True,
                        "start_time": "22:00",
                        "end_time": "07:00",
                        "days": [1, 2, 3, 4, 5],  # Mon-Fri
                    },
                    "action": {"duration_min": 15, "fan_circulate_speed": 0},
                }
            ],
        },
    )
    rule = cfg["rules"][0]
    tz = ZoneInfo("America/Toronto")

    # Wednesday at 23:30 -> matches overnight window & weekday
    wed_night = datetime(2026, 1, 7, 23, 30, tzinfo=tz)
    assert daikin_rules._match_rule(rule, dev, wed_night) is True

    # Thursday at 05:15 (prev day Wednesday is in [1..5]) -> matches overnight window
    thu_early = datetime(2026, 1, 8, 5, 15, tzinfo=tz)
    assert daikin_rules._match_rule(rule, dev, thu_early) is True

    # Wednesday at 14:00 -> outside time window
    wed_noon = datetime(2026, 1, 7, 14, 0, tzinfo=tz)
    assert daikin_rules._match_rule(rule, dev, wed_noon) is False

    # Sunday at 23:30 -> outside days
    sun_night = datetime(2026, 1, 11, 23, 30, tzinfo=tz)
    assert daikin_rules._match_rule(rule, dev, sun_night) is False


@pytest.mark.asyncio
async def test_occupancy_and_hvac_mode_and_humidity_conditions():
    daikin_rules.set_rules(
        "dev-1",
        {
            "rules_enabled": True,
            "rules": [
                {
                    "id": "away_off",
                    "name": "Absent -> Off",
                    "enabled": True,
                    "conditions": {"occupancy": "away"},
                    "action": {"duration_min": 0, "fan_circulate_speed": 0},
                },
                {
                    "id": "humid_cool",
                    "name": "Clim humide",
                    "enabled": True,
                    "conditions": {
                        "occupancy": "home",
                        "hvac_mode": "cool",
                        "hum_indoor_op": ">=",
                        "hum_indoor_val": 55,
                    },
                    "action": {"duration_min": 60, "fan_circulate_speed": 1},
                },
            ],
        },
    )

    # Away device matches priority 1 rule
    dev_away = _sample_device(geofencing_away=True, mode=2, hum_indoor=60.0)
    ev_away = await daikin_rules.evaluate_device_rules(FakeDaikinClient(dev_away), dev_away)
    assert ev_away["active_rule_id"] == "away_off"
    assert ev_away["action"]["fan_circulate"] == 0

    # Home + Cool + Indoor hum 60% matches rule 2
    dev_humid = _sample_device(geofencing_away=False, mode=2, hum_indoor=60.0)
    ev_humid = await daikin_rules.evaluate_device_rules(FakeDaikinClient(dev_humid), dev_humid)
    assert ev_humid["active_rule_id"] == "humid_cool"
    assert ev_humid["action"]["fan_circulate"] == 1
    assert ev_humid["action"]["duration_min"] == 60


@pytest.mark.asyncio
async def test_check_and_execute_rules_idempotency_and_air_clean_guard():
    dev = _sample_device(temp_outdoor_c=-10.0, fan_circulate=0, fan_circulate_speed=0)
    fake_client = FakeDaikinClient(dev)

    daikin_rules.set_rules(
        "dev-1",
        {
            "rules_enabled": True,
            "rules": [
                {
                    "id": "r1",
                    "name": "Cold 15 min/h",
                    "enabled": True,
                    "conditions": {"temp_outdoor_op": "<", "temp_outdoor_val": 0},
                    "action": {"duration_min": 15, "fan_circulate_speed": 0},
                }
            ],
        },
    )

    # 1. First execution applies the rule
    res1 = await daikin_rules.check_and_execute_rules(fake_client)
    assert len(res1) == 1
    assert res1[0]["applied"] is True
    fake_client.set_fan.assert_called_once()

    # Update device to reflect applied state
    dev["fan_circulate"] = 2
    dev["fan_circulate_speed"] = 0
    dev["fan_circulate_duration"] = 2
    dev["fan_circulate_duration_min"] = 15
    dev["fan_circulate_start_slot"] = 0
    dev["fan_circulate_stop_slot"] = 95
    fake_client.set_fan.reset_mock()

    # 2. Second execution sees state already matches -> no redundant API call unless force_apply=True
    ev2 = await daikin_rules.evaluate_device_rules(fake_client, dev, force_apply=False)
    assert ev2["matched"] is True
    assert ev2["applied"] is False
    fake_client.set_fan.assert_not_called()

    # 3. While Air Clean is active, rules are paused
    dev["air_clean"] = {"active": True}
    dev["fan_circulate"] = 1
    dev["fan_circulate_speed"] = 1
    ev3 = await daikin_rules.evaluate_device_rules(fake_client, dev, force_apply=True)
    assert ev3["evaluated"] is False
    assert ev3["reason"] == "air_clean_active"
    fake_client.set_fan.assert_not_called()
