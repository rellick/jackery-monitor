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
    assert norm["has_native_long_term"] is True
    assert norm["radon_long_term_source"] == "native"
    assert norm["radon_status"] == "fair"
    assert norm["co2_ppm"] == 820.0
    assert norm["voc_ppb"] == 190.0
    assert norm["temp_c"] == 20.5
    assert norm["humidity_pct"] == 48.0


def test_airthings_normalize_device_without_native_long_term():
    client = AirthingsClient()
    dev_meta = {
        "id": "2989031509",
        "deviceType": "VIEW_RADON",
        "segment": {"name": "View Radon"},
        "location": {"name": "Mon domicile"},
        "sensors": ["radonShortTermAvg", "temp", "humidity"],
    }
    samples = {
        "data": {
            "radonShortTermAvg": 106.0,
            "temp": 19.3,
            "humidity": 49.0,
            "battery": 96,
            "time": 1797251095,
        }
    }
    norm = client._normalize_device(dev_meta, samples, "maison", {})
    assert norm["radon_short_term_bq"] == 106.0
    assert norm["radon_short_term_pci"] == 2.86
    assert norm["has_native_long_term"] is False
    assert norm["radon_long_term_bq"] is None
    assert norm["radon_long_term_pci"] is None
    assert norm["radon_long_term_source"] is None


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


def test_energy_db_airthings_long_term_radon_and_computed_history(tmp_path):
    db = EnergyDB(str(tmp_path / "test_lt_energy.db"))
    now = int(time.time())
    sn = "airthings_2989031509"

    def _make_sample(st_bq, lt_bq=None, has_native=False):
        return {
            "device_sn": sn,
            "name": "View Radon",
            "location_id": "maison",
            "radon_short_term_bq": st_bq,
            "radon_long_term_bq": lt_bq if lt_bq is not None else st_bq,
            "has_native_long_term": has_native,
            "radon_short_term_pci": bq_to_pci(st_bq),
            "radon_long_term_pci": bq_to_pci(lt_bq if lt_bq is not None else st_bq),
            "radon_status": radon_status_from_bq(st_bq),
            "temp_c": 19.5,
            "humidity_pct": 48.0,
            "battery_pct": 96,
        }

    # Out-of-window sample (>30 days ago) must be excluded from 30d rolling average
    db.record_airthings_sensor(sn, now - 35 * 86400, _make_sample(999.0))
    # In-window samples across 20 days (simulate legacy duplicated state_json);
    # reset _last between multi-day jumps because record() skips dt > MAX_GAP_S.
    db._last.pop(sn, None)
    db.record_airthings_sensor(sn, now - 20 * 86400, _make_sample(60.0))
    db._last.pop(sn, None)
    db.record_airthings_sensor(sn, now - 10 * 86400, _make_sample(80.0))
    db._last.pop(sn, None)
    db.record_airthings_sensor(sn, now - 60, _make_sample(120.0, lt_bq=120.0))

    lt = db.airthings_long_term_radon(sn)
    assert lt is not None
    assert lt["sample_count"] == 3
    assert lt["avg_bq"] == 86.7
    assert lt["avg_pci"] == 2.34
    assert lt["span_days"] == 20.0

    hist_computed = db.airthings_history(sn, hours=24, compute_long_term=True)
    assert len(hist_computed) == 1
    assert hist_computed[0]["radon_short_term_bq"] == 120.0
    assert hist_computed[0]["radon_long_term_bq"] == 86.7
    assert hist_computed[0]["radon_long_term_source"] == "computed"

    # Verify sliding 30-day window eviction across 30d history:
    # the point 20 days ago includes the 35-day-old sample, while the latest point evicts it.
    hist_30d = db.airthings_history(sn, hours=24 * 30, step_s=3600, compute_long_term=True)
    assert len(hist_30d) == 3
    assert hist_30d[0]["radon_long_term_bq"] == 529.5
    assert hist_30d[-1]["radon_long_term_bq"] == 86.7

    hist_auto = db.airthings_history(sn, hours=24)
    assert len(hist_auto) == 1
    assert hist_auto[0]["radon_long_term_bq"] == 86.7
    assert hist_auto[0]["radon_long_term_source"] == "computed"

    hist_native = db.airthings_history(sn, hours=24, compute_long_term=False)
    assert len(hist_native) == 1
    assert hist_native[0]["radon_long_term_bq"] == 120.0
    assert hist_native[0]["radon_long_term_source"] == "native"


def test_server_enrich_airthings_devices(monkeypatch, tmp_path):
    import server

    db = EnergyDB(str(tmp_path / "test_server_enrich.db"))
    monkeypatch.setattr(server.state, "energy", db)
    server._AIRTHINGS_LT_CACHE.clear()

    now = int(time.time())
    sn_non_native = "airthings_2989031509"
    # Outside 30-day rolling window -> must be excluded by _enrich_airthings_devices
    db.record_airthings_sensor(sn_non_native, now - 40 * 86400, {
        "radon_short_term_bq": 500.0,
        "radon_long_term_bq": None,
        "has_native_long_term": False,
        "radon_status": "high",
    })
    db._last.pop(sn_non_native, None)
    db.record_airthings_sensor(sn_non_native, now - 10 * 86400, {
        "radon_short_term_bq": 60.0,
        "radon_long_term_bq": None,
        "has_native_long_term": False,
        "radon_status": "good",
    })
    db._last.pop(sn_non_native, None)
    db.record_airthings_sensor(sn_non_native, now - 60, {
        "radon_short_term_bq": 106.0,
        "radon_long_term_bq": None,
        "has_native_long_term": False,
        "radon_status": "fair",
    })

    raw_non_native = {
        "id": "2989031509",
        "device_sn": sn_non_native,
        "radon_short_term_bq": 106.0,
        "radon_short_term_pci": 2.86,
        "radon_long_term_bq": None,
        "radon_long_term_pci": None,
        "has_native_long_term": False,
        "radon_long_term_source": None,
    }
    raw_native = {
        "id": "2930012345",
        "device_sn": "airthings_2930012345",
        "radon_short_term_bq": 185.0,
        "radon_short_term_pci": 5.0,
        "radon_long_term_bq": 95.0,
        "radon_long_term_pci": 2.57,
        "has_native_long_term": True,
        "radon_long_term_source": "native",
    }
    raw_empty_db = {
        "id": "2989999999",
        "device_sn": "airthings_2989999999",
        "radon_short_term_bq": 112.0,
        "radon_short_term_pci": 3.03,
        "radon_long_term_bq": None,
        "radon_long_term_pci": None,
        "has_native_long_term": False,
        "radon_long_term_source": None,
    }

    enriched = server._enrich_airthings_devices([raw_non_native, raw_native, raw_empty_db])
    assert len(enriched) == 3

    # Input dict must not be mutated
    assert raw_non_native["radon_long_term_bq"] is None
    assert raw_non_native["radon_long_term_source"] is None

    # 1) Non-native device with DB history gets computed cumulative mean
    assert enriched[0]["radon_long_term_bq"] == 83.0
    assert enriched[0]["radon_long_term_pci"] == 2.24
    assert enriched[0]["radon_long_term_source"] == "computed"
    assert enriched[0]["radon_long_term_days"] == 10.0

    # 2) Native device keeps native long-term value
    assert enriched[1]["radon_long_term_bq"] == 95.0
    assert enriched[1]["radon_long_term_source"] == "native"

    # 3) Non-native device with no DB history falls back cleanly with explicit flag
    assert enriched[2]["radon_long_term_bq"] == 112.0
    assert enriched[2]["radon_long_term_pci"] == 3.03
    assert enriched[2]["radon_long_term_source"] == "short_term_fallback"
    assert enriched[2]["radon_long_term_days"] == 0.0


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
