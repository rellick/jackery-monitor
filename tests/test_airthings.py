import asyncio
import time
import pytest

from airthings_client import AirthingsClient, bq_to_pci, radon_status_from_bq
from energy_db import EnergyDB
from daikin_rules import evaluate_device_rules
from automation import AutomationEngine


def test_airthings_unit_conversions_and_thresholds():
    assert bq_to_pci(37) == 1.0
    assert bq_to_pci(185) == 5.0
    assert radon_status_from_bq(45) == "good"
    assert radon_status_from_bq(140) == "fair"
    assert radon_status_from_bq(210) == "high"


def test_airthings_normalize_device():
    client = AirthingsClient()
    dev_meta = {
        "id": "2930012345",
        "deviceType": "WAVE_PLUS",
        "segment": {"name": "Sous-sol"},
        "location": {"name": "Maison"},
    }
    samples = {
        "data": {
            "radonShortTermAvg": 185,
            "radonLongTermAvg": 95,
            "temp": 20.5,
            "humidity": 48.0,
            "co2": 820,
            "voc": 190,
            "pressure": 1012.5,
            "battery": 88,
            "time": 1700000000,
        }
    }
    norm = client._normalize_device(dev_meta, samples, "maison", {})
    assert norm["id"] == "2930012345"
    assert norm["device_sn"] == "airthings_2930012345"
    assert norm["name"] == "Sous-sol"
    assert norm["location_id"] == "maison"
    assert norm["radon_short_term_bq"] == 185.0
    assert norm["radon_short_term_pci"] == 5.0
    assert norm["radon_long_term_bq"] == 95.0
    assert norm["radon_status"] == "fair"
    assert norm["co2_ppm"] == 820.0
    assert norm["voc_ppb"] == 190.0
    assert norm["temp_c"] == 20.5
    assert norm["humidity_pct"] == 48.0


def test_energy_db_airthings_recording_and_history(tmp_path):
    db = EnergyDB(str(tmp_path / "test_energy.db"))
    now = int(time.time())
    sample = {
        "device_sn": "airthings_2930012345",
        "name": "Sous-sol",
        "location_id": "maison",
        "radon_short_term_bq": 215.0,
        "radon_long_term_bq": 130.0,
        "radon_short_term_pci": 5.81,
        "radon_long_term_pci": 3.51,
        "radon_status": "high",
        "temp_c": 19.8,
        "humidity_pct": 52.0,
        "co2_ppm": 940.0,
        "voc_ppb": 310.0,
        "pm25_ugm3": 4.0,
        "pressure_hpa": 1010.0,
        "battery_pct": 92,
    }
    db.record_airthings_sensor("airthings_2930012345", now - 60, sample)
    sample2 = {**sample, "humidity_pct": 56.0, "radon_long_term_bq": 134.0}
    db.record_airthings_sensor("airthings_2930012345", now, sample2)
    hist = db.airthings_history("airthings_2930012345", hours=24, step_s=300)
    assert len(hist) >= 1
    hist_1m = db.airthings_history("airthings_2930012345", hours=24)
    assert len(hist_1m) == 2
    row = hist_1m[0]
    assert row["radon_short_term_bq"] == 215.0
    assert row["radon_long_term_bq"] == 130.0
    assert row["co2_ppm"] == 940.0
    assert row["voc_ppb"] == 310.0
    assert row["temp_c"] == 19.8
    assert row["humidity_pct"] == 52.0
    assert hist_1m[1]["humidity_pct"] == 56.0


def test_daikin_rules_matches_airthings_radon(monkeypatch, tmp_path):
    import daikin_rules
    monkeypatch.setattr(daikin_rules, "RULES_FILE", str(tmp_path / "daikin-rules.json"))

    class FakeDaikinClient:
        def __init__(self):
            self.set_fan_calls = []

        def get_air_clean_state(self, dev_id):
            return {"active": False}

        async def set_fan(self, **kwargs):
            self.set_fan_calls.append(kwargs)
            return {"ok": True}

    fake_client = FakeDaikinClient()
    daikin_rules.set_rules("daikin_1", {
        "rules_enabled": True,
        "timezone": "America/Toronto",
        "rules": [
            {
                "id": "r_radon_crit",
                "name": "Radon critique",
                "enabled": True,
                "conditions": {
                    "radon_op": ">=",
                    "radon_val": 200,
                },
                "action": {
                    "duration_min": 60,
                    "fan_circulate": 1,
                    "fan_circulate_speed": 2,
                },
            },
            {
                "id": "r_radon_mod",
                "name": "Radon modéré",
                "enabled": True,
                "conditions": {
                    "radon_op": ">=",
                    "radon_val": 150,
                },
                "action": {
                    "duration_min": 45,
                    "fan_circulate": 2,
                    "fan_circulate_speed": 1,
                },
            },
        ],
    })
    daikin_dev = {
        "id": "daikin_1",
        "name": "Thermopompe Maison",
        "location_id": "maison",
        "temp_outdoor_c": 5.0,
        "temp_indoor_c": 21.0,
        "mode": 1,
    }
    airthings_low = [{"device_sn": "airthings_1", "location_id": "maison", "radon_short_term_bq": 80}]
    res_low = asyncio.run(evaluate_device_rules(fake_client, daikin_dev, airthings_devices=airthings_low))
    assert res_low["matched"] is False

    airthings_mod = [{"device_sn": "airthings_1", "location_id": "maison", "radon_short_term_bq": 165}]
    res_mod = asyncio.run(evaluate_device_rules(fake_client, daikin_dev, airthings_devices=airthings_mod))
    assert res_mod["matched"] is True
    assert res_mod["active_rule_id"] == "r_radon_mod"
    assert res_mod["action"]["duration_min"] == 45

    airthings_crit = [{"device_sn": "airthings_1", "location_id": "maison", "radon_short_term_bq": 230}]
    res_crit = asyncio.run(evaluate_device_rules(fake_client, daikin_dev, airthings_devices=airthings_crit))
    assert res_crit["matched"] is True
    assert res_crit["active_rule_id"] == "r_radon_crit"
    assert res_crit["action"]["duration_min"] == 60
    assert res_crit["action"]["fan_circulate_speed"] == 2


def test_automation_engine_airthings_radon_triggers_daikin_fan(monkeypatch, tmp_path):
    import automation
    monkeypatch.setattr(automation, "RULES_PATH", str(tmp_path / "auto.json"))
    calls = []

    async def fake_daikin_fan_setter(rule):
        calls.append(rule)
        return {"ok": True}

    engine = AutomationEngine(
        daikin_fan_setter=fake_daikin_fan_setter,
    )
    rule = engine.upsert({
        "name": "Ventilation Daikin si Radon >= 150 Bq/m³",
        "enabled": True,
        "action_type": "daikin_fan",
        "daikin_device_id": "daikin_maison",
        "daikin_device_name": "Thermopompe Maison",
        "daikin_fan_mode": "schedule",
        "daikin_duration_min": 45,
        "daikin_fan_speed": 1,
        "conditions": [
            {"type": "airthings_radon", "operator": ">=", "value": 150},
        ],
    })
    assert rule["action_type"] == "daikin_fan"

    # Below threshold -> should not fire
    fired = asyncio.run(engine.evaluate(
        {"sn1": 80},
        active_sn="sn1",
        airthings_devices=[{"device_sn": "airthings_1", "radon_short_term_bq": 90}],
    ))
    assert len(fired) == 0
    assert len(calls) == 0

    # Above threshold -> should fire and invoke daikin_fan_setter
    fired_high = asyncio.run(engine.evaluate(
        {"sn1": 80},
        active_sn="sn1",
        airthings_devices=[{"device_sn": "airthings_1", "radon_short_term_bq": 175}],
    ))
    assert len(fired_high) == 1
    assert len(calls) == 1
    assert calls[0]["daikin_duration_min"] == 45
    assert calls[0]["daikin_fan_speed"] == 1
