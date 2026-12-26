"""Unit tests for the automation rule engine.

Edge-trigger semantics, retry-on-failure, per-Jackery-device routing.
kasa_client.set_state is monkey-patched so no real network calls happen.
"""

from __future__ import annotations

import importlib

import pytest


@pytest.fixture()
def engine_with_fake_kasa(isolated_data, monkeypatch):
    """Reload the automation module against the isolated /data and
       patch kasa_client.set_state so we can introspect what would be called."""
    import automation
    import crypto_util
    import kasa_client
    importlib.reload(crypto_util)
    importlib.reload(kasa_client)
    importlib.reload(automation)

    calls: list[tuple[str, bool]] = []
    fail_next: list[Exception] = []

    async def fake_set_state(host: str, on: bool):
        if fail_next:
            raise fail_next.pop(0)
        calls.append((host, on))
        return {"host": host, "on": on}

    monkeypatch.setattr(kasa_client, "set_state", fake_set_state)
    return automation.AutomationEngine(), calls, fail_next


# ---------- _matches operator semantics ----------
def test_matches_lt():
    from automation import _matches
    assert _matches({"operator": "<", "value": 20}, 19.9) is True
    assert _matches({"operator": "<", "value": 20}, 20.0) is False
    assert _matches({"operator": "<", "value": 20}, 50) is False


def test_matches_lte():
    from automation import _matches
    assert _matches({"operator": "<=", "value": 20}, 20) is True
    assert _matches({"operator": "<=", "value": 20}, 21) is False


def test_matches_eq_with_tolerance():
    from automation import EQUALS_TOLERANCE, _matches
    assert _matches({"operator": "=", "value": 50}, 50.0) is True
    assert _matches({"operator": "=", "value": 50}, 50.0 + EQUALS_TOLERANCE) is True
    assert _matches({"operator": "=", "value": 50}, 50.0 + EQUALS_TOLERANCE + 0.01) is False


def test_matches_gte_and_gt():
    from automation import _matches
    assert _matches({"operator": ">=", "value": 80}, 80) is True
    assert _matches({"operator": ">=", "value": 80}, 79.99) is False
    assert _matches({"operator": ">",  "value": 80}, 80.01) is True
    assert _matches({"operator": ">",  "value": 80}, 80) is False


def test_matches_unknown_operator_returns_false():
    from automation import _matches
    assert _matches({"operator": "BAD", "value": 50}, 50) is False


# ---------- _validate ----------
def test_validate_rejects_bad_operator(isolated_data):
    import automation
    importlib.reload(automation)
    with pytest.raises(automation.AutomationError):
        automation._validate({
            "operator": "approximately",
            "value": 20,
            "action": "off",
            "kasa_host": "1.2.3.4",
        })


def test_validate_rejects_bad_action(isolated_data):
    import automation
    importlib.reload(automation)
    with pytest.raises(automation.AutomationError):
        automation._validate({
            "operator": "<",
            "value": 20,
            "action": "explode",
            "kasa_host": "1.2.3.4",
        })


def test_validate_rejects_missing_host(isolated_data):
    import automation
    importlib.reload(automation)
    with pytest.raises(automation.AutomationError):
        automation._validate({
            "operator": "<",
            "value": 20,
            "action": "off",
            "kasa_host": "",
        })


def test_validate_assigns_id_when_missing(isolated_data):
    import automation
    importlib.reload(automation)
    rule = automation._validate({
        "operator": "<", "value": 20, "action": "off",
        "kasa_host": "1.2.3.4",
    })
    assert "id" in rule and len(rule["id"]) == 8


# ---------- evaluate ----------
@pytest.mark.asyncio
async def test_evaluate_fires_on_edge_transition(engine_with_fake_kasa):
    eng, calls, _fail = engine_with_fake_kasa
    eng.upsert({
        "name": "low-batt off",
        "operator": "<", "value": 20, "action": "off",
        "kasa_host": "1.2.3.4",
        "jackery_device_sn": "A",
    })

    # SOC well above threshold → no edge, no fire.
    fired = await eng.evaluate({"A": 50}, active_sn="A")
    assert fired == [] and calls == []

    # Drop below threshold → edge transition → fires once.
    fired = await eng.evaluate({"A": 15}, active_sn="A")
    assert len(fired) == 1
    assert calls == [("1.2.3.4", False)]

    # Stay below → no re-fire.
    fired = await eng.evaluate({"A": 10}, active_sn="A")
    assert fired == []
    assert calls == [("1.2.3.4", False)]

    # Climb back above → state resets.
    await eng.evaluate({"A": 50}, active_sn="A")
    # Cross again → fires again.
    fired = await eng.evaluate({"A": 15}, active_sn="A")
    assert len(fired) == 1
    assert calls == [("1.2.3.4", False), ("1.2.3.4", False)]


@pytest.mark.asyncio
async def test_evaluate_retries_on_action_failure(engine_with_fake_kasa):
    """Failed action must NOT consume the edge — retry on next eval."""
    eng, calls, fail_next = engine_with_fake_kasa
    eng.upsert({
        "name": "test",
        "operator": "<", "value": 20, "action": "off",
        "kasa_host": "1.2.3.4",
        "jackery_device_sn": "A",
    })
    # Prime: prior reading high so SOC=15 is a transition.
    await eng.evaluate({"A": 50}, active_sn="A")

    # First eval at low SOC: action fails.
    fail_next.append(RuntimeError("device offline"))
    fired = await eng.evaluate({"A": 15}, active_sn="A")
    assert fired == []  # no successful fires
    assert calls == []  # action threw, nothing recorded

    # Second eval at low SOC: action succeeds → fires now.
    fired = await eng.evaluate({"A": 15}, active_sn="A")
    assert len(fired) == 1
    assert calls == [("1.2.3.4", False)]


@pytest.mark.asyncio
async def test_evaluate_routes_to_correct_device(engine_with_fake_kasa):
    eng, calls, _ = engine_with_fake_kasa
    eng.upsert({
        "name": "5K low",
        "operator": "<", "value": 20, "action": "off",
        "kasa_host": "1.2.3.4",
        "jackery_device_sn": "FIVE_K",
    })
    eng.upsert({
        "name": "HP3 high",
        "operator": ">=", "value": 80, "action": "on",
        "kasa_host": "5.6.7.8",
        "jackery_device_sn": "HP_3K",
    })

    # Prime both rules' edge state at non-matching values.
    await eng.evaluate({"FIVE_K": 50, "HP_3K": 50}, active_sn="FIVE_K")
    assert calls == []

    # 5K crosses low; HP3 still mid → only first rule fires.
    await eng.evaluate({"FIVE_K": 15, "HP_3K": 50}, active_sn="FIVE_K")
    assert calls == [("1.2.3.4", False)]

    # HP3 crosses high; 5K still low (no edge, already fired) → only HP3 fires.
    await eng.evaluate({"FIVE_K": 15, "HP_3K": 85}, active_sn="FIVE_K")
    assert calls == [("1.2.3.4", False), ("5.6.7.8", True)]


@pytest.mark.asyncio
async def test_evaluate_skips_disabled_rules(engine_with_fake_kasa):
    eng, calls, _ = engine_with_fake_kasa
    eng.upsert({
        "name": "test",
        "operator": "<", "value": 20, "action": "off",
        "kasa_host": "1.2.3.4",
        "jackery_device_sn": "A",
        "enabled": False,
    })
    await eng.evaluate({"A": 50}, active_sn="A")
    fired = await eng.evaluate({"A": 15}, active_sn="A")
    assert fired == [] and calls == []


@pytest.mark.asyncio
async def test_evaluate_handles_missing_device_data(engine_with_fake_kasa):
    """Rule for device 'A' shouldn't fire (or crash) when only 'B' has data."""
    eng, calls, _ = engine_with_fake_kasa
    eng.upsert({
        "name": "test",
        "operator": "<", "value": 20, "action": "off",
        "kasa_host": "1.2.3.4",
        "jackery_device_sn": "A",
    })
    fired = await eng.evaluate({"B": 5}, active_sn="B")
    assert fired == [] and calls == []


# ---------- CRUD ----------
def test_crud(isolated_data):
    import automation
    importlib.reload(automation)
    eng = automation.AutomationEngine()
    assert eng.list_rules() == []
    rule = eng.upsert({
        "name": "test",
        "operator": "<", "value": 20, "action": "off",
        "kasa_host": "1.2.3.4",
    })
    assert len(eng.list_rules()) == 1
    # Update by id
    eng.upsert({**rule, "name": "renamed"})
    assert eng.list_rules()[0]["name"] == "renamed"
    # Delete
    assert eng.delete(rule["id"]) is True
    assert eng.list_rules() == []
    # Delete nonexistent
    assert eng.delete("nope") is False


async def test_engine_calls_firing_recorder_on_successful_fire(
    isolated_data, monkeypatch,
):
    """The recorder callback is the persistence hook — wired in
    server.py to EnergyDB.record_automation_fire. A failed Kasa toggle
    must NOT invoke the recorder (no log row for a fire that didn't
    happen). A successful one must pass the rule + SOC context through.

    `async def` test (auto-collected by pytest-asyncio) so the
    AutomationEngine's asyncio.Lock() can attach to the running loop
    on Python 3.9 — calling asyncio.run() repeatedly closes the
    default loop and breaks downstream tests that build their own
    asyncio.Lock at module import."""
    import importlib

    import automation
    import crypto_util
    import kasa_client
    importlib.reload(crypto_util)
    importlib.reload(kasa_client)
    importlib.reload(automation)

    fail_next: list[Exception] = []

    async def fake_set_state(host: str, on: bool):
        if fail_next:
            raise fail_next.pop(0)
        return {"host": host, "on": on}

    monkeypatch.setattr(kasa_client, "set_state", fake_set_state)

    recorded: list[dict] = []

    def recorder(**kwargs):
        recorded.append(kwargs)

    eng = automation.AutomationEngine(firing_recorder=recorder)
    rule = eng.upsert({
        "name": "low-batt off",
        "operator": "<", "value": 20, "action": "off",
        "kasa_host": "PLUG", "jackery_device_sn": "SN-A",
    })

    # Successful fire — recorder gets called with the right context.
    await eng.evaluate({"SN-A": 15}, active_sn="SN-A")
    assert len(recorded) == 1
    r = recorded[0]
    assert r["rule_id"] == rule["id"]
    assert r["rule_name"] == "low-batt off"
    assert r["action"] == "off"
    assert r["kasa_host"] == "PLUG"
    assert r["jackery_sn"] == "SN-A"
    assert r["soc_at_fire"] == pytest.approx(15.0)
    assert r["operator"] == "<"
    assert r["threshold"] == pytest.approx(20.0)

    # Re-firing on the same edge state is a no-op (edge already consumed).
    await eng.evaluate({"SN-A": 14}, active_sn="SN-A")
    assert len(recorded) == 1

    # SOC goes back above threshold then below — fresh edge, fresh log row.
    await eng.evaluate({"SN-A": 50}, active_sn="SN-A")
    await eng.evaluate({"SN-A": 12}, active_sn="SN-A")
    assert len(recorded) == 2

    # Now make the Kasa call fail. The toggle didn't actually happen,
    # so the recorder MUST NOT be invoked.
    await eng.evaluate({"SN-A": 50}, active_sn="SN-A")  # reset edge
    fail_next.append(RuntimeError("boom"))
    await eng.evaluate({"SN-A": 10}, active_sn="SN-A")
    assert len(recorded) == 2  # unchanged — failed toggle isn't logged


# ---------- find_conflicting_rules ----------
def _rule(**overrides):
    base = {
        "id": "r1", "name": "rule", "enabled": True,
        "trigger": "battery_percent", "operator": "<", "value": 20,
        "action": "off", "kasa_host": "1.1.1.1", "kasa_alias": "plug",
        "jackery_device_sn": None,
    }
    base.update(overrides)
    return base


def test_find_conflicting_rules_matches_same_host():
    from automation import find_conflicting_rules
    rules = [
        _rule(id="a", kasa_host="1.1.1.1"),
        _rule(id="b", kasa_host="2.2.2.2"),  # different host — no conflict
    ]
    out = find_conflicting_rules(
        rules, smart_charge_kasa_host="1.1.1.1",
        smart_charge_device_sn="SN-A",
    )
    assert [r["id"] for r in out] == ["a"]


def test_find_conflicting_rules_skips_disabled():
    from automation import find_conflicting_rules
    rules = [
        _rule(id="a", kasa_host="1.1.1.1", enabled=False),
        _rule(id="b", kasa_host="1.1.1.1", enabled=True),
    ]
    out = find_conflicting_rules(
        rules, smart_charge_kasa_host="1.1.1.1",
        smart_charge_device_sn="SN-A",
    )
    assert [r["id"] for r in out] == ["b"]


def test_find_conflicting_rules_filters_by_device_sn():
    from automation import find_conflicting_rules
    rules = [
        _rule(id="a", kasa_host="1.1.1.1", jackery_device_sn="SN-A"),
        _rule(id="b", kasa_host="1.1.1.1", jackery_device_sn="SN-B"),
        # Null sn means "any active device" — counts as conflict.
        _rule(id="c", kasa_host="1.1.1.1", jackery_device_sn=None),
    ]
    out = find_conflicting_rules(
        rules, smart_charge_kasa_host="1.1.1.1",
        smart_charge_device_sn="SN-A",
    )
    assert sorted(r["id"] for r in out) == ["a", "c"]


def test_find_conflicting_rules_empty_when_host_unset():
    from automation import find_conflicting_rules
    rules = [_rule(kasa_host="1.1.1.1")]
    # No smart-charge plug configured → no possible conflict.
    assert find_conflicting_rules(
        rules, smart_charge_kasa_host=None, smart_charge_device_sn="SN-A",
    ) == []
    assert find_conflicting_rules(
        rules, smart_charge_kasa_host="", smart_charge_device_sn="SN-A",
    ) == []


def test_find_conflicting_rules_case_insensitive_host():
    from automation import find_conflicting_rules
    rules = [_rule(id="a", kasa_host="HostA")]
    out = find_conflicting_rules(
        rules, smart_charge_kasa_host="hosta",
        smart_charge_device_sn="SN-A",
    )
    assert [r["id"] for r in out] == ["a"]


# ---------- disable_many ----------
def test_disable_many_flips_enabled_and_resets_edge_state(isolated_data):
    import automation
    importlib.reload(automation)
    eng = automation.AutomationEngine()
    a = eng.upsert(_rule(id="a", kasa_host="1.1.1.1", enabled=True))
    b = eng.upsert(_rule(id="b", kasa_host="2.2.2.2", enabled=True))
    # Simulate a previous fire so last_state is set; disable_many must
    # reset it so a re-enable later doesn't suppress the next edge.
    eng.rules[0]["last_state"] = True

    disabled = eng.disable_many([a["id"], b["id"]])
    assert sorted(disabled) == sorted([a["id"], b["id"]])
    rules_by_id = {r["id"]: r for r in eng.list_rules()}
    assert rules_by_id[a["id"]]["enabled"] is False
    assert rules_by_id[a["id"]]["last_state"] is None
    assert rules_by_id[b["id"]]["enabled"] is False


def test_disable_many_skips_already_disabled_and_unknown(isolated_data):
    import automation
    importlib.reload(automation)
    eng = automation.AutomationEngine()
    a = eng.upsert(_rule(id="a", kasa_host="1.1.1.1", enabled=False))
    b = eng.upsert(_rule(id="b", kasa_host="2.2.2.2", enabled=True))

    # `a` is already disabled; "ghost" doesn't exist. Only `b` should
    # appear in the returned list.
    disabled = eng.disable_many([a["id"], "ghost", b["id"]])
    assert disabled == [b["id"]]


def test_disable_many_empty_input_returns_empty(isolated_data):
    import automation
    importlib.reload(automation)
    eng = automation.AutomationEngine()
    eng.upsert(_rule(id="a", kasa_host="1.1.1.1", enabled=True))
    assert eng.disable_many([]) == []
    assert eng.disable_many(None) == []  # type: ignore[arg-type]
    # And the rule remained enabled.
    assert eng.list_rules()[0]["enabled"] is True


# ---------- Time of day parsing & formatting ----------
def test_parse_time_of_day():
    from automation import AutomationError, _format_time_of_day, _parse_time_of_day

    assert _parse_time_of_day("20:00") == 1200
    assert _parse_time_of_day("20:30") == 1230
    assert _parse_time_of_day("08:15") == 495
    assert _parse_time_of_day("8:15") == 495
    assert _parse_time_of_day("20h00") == 1200
    assert _parse_time_of_day("20h") == 1200
    assert _parse_time_of_day("8h30") == 510
    assert _parse_time_of_day("8:30 PM") == 1230
    assert _parse_time_of_day("8:30pm") == 1230
    assert _parse_time_of_day("8pm") == 1200
    assert _parse_time_of_day("12:00 AM") == 0
    assert _parse_time_of_day("12:00 PM") == 720
    assert _parse_time_of_day("23:59") == 1439
    assert _parse_time_of_day("00:00") == 0
    assert _parse_time_of_day("20:00:00") == 1200
    assert _parse_time_of_day(1200) == 1200

    assert _format_time_of_day(1200) == "20:00"
    assert _format_time_of_day(0) == "00:00"
    assert _format_time_of_day(495) == "08:15"

    with pytest.raises(AutomationError):
        _parse_time_of_day("")
    with pytest.raises(AutomationError):
        _parse_time_of_day("bad:time")
    with pytest.raises(AutomationError):
        _parse_time_of_day("25:00")
    with pytest.raises(AutomationError):
        _parse_time_of_day("20:65")


# ---------- Compound & Time-of-day condition matching ----------
def test_matches_time_of_day():
    import time

    from automation import _matches

    # Fix UTC reference: 2026-06-01 20:00:00 UTC (hour 20, min 0)
    # 2026-06-01 20:00:00 UTC timestamp = 1780344000
    # Let's create an exact UTC timestamp for 20:00:
    # time.gmtime(ts) -> tm_hour=20, tm_min=0
    ref_gm = (2026, 6, 1, 20, 0, 0, 0, 0, 0)
    import calendar
    ts_2000 = calendar.timegm(ref_gm)  # exactly 20:00 at tz_offset=0

    # Test >= 20:00 at 20:00
    rule = {
        "conditions": [{"type": "time_of_day", "operator": ">=", "value": "20:00"}]
    }
    assert _matches(rule, soc=None, now_ts=ts_2000, tz_offset=0) is True

    # Test < 20:00 at 20:00 -> False
    rule_lt = {
        "conditions": [{"type": "time_of_day", "operator": "<", "value": "20:00"}]
    }
    assert _matches(rule_lt, soc=None, now_ts=ts_2000, tz_offset=0) is False

    # Test = 20:00 at 20:00 -> True
    rule_eq = {
        "conditions": [{"type": "time_of_day", "operator": "=", "value": "20:00"}]
    }
    assert _matches(rule_eq, soc=None, now_ts=ts_2000, tz_offset=0) is True

    # Test at 20:01 (ts + 60)
    assert _matches(rule_eq, soc=None, now_ts=ts_2000 + 60, tz_offset=0) is False
    assert _matches(rule, soc=None, now_ts=ts_2000 + 60, tz_offset=0) is True

    # Test timezone offset: with tz_offset = -14400 (-4h, EDT):
    # local time is 16:00, so >= 20:00 is False
    assert _matches(rule, soc=None, now_ts=ts_2000, tz_offset=-14400) is False
    # But >= 16:00 is True
    rule_16 = {
        "conditions": [{"type": "time_of_day", "operator": ">=", "value": "16:00"}]
    }
    assert _matches(rule_16, soc=None, now_ts=ts_2000, tz_offset=-14400) is True


def test_matches_compound_and_conditions():
    import calendar

    from automation import _matches

    rule = {
        "conditions": [
            {"type": "time_of_day", "operator": ">=", "value": "20:00"},
            {"type": "time_of_day", "operator": "<", "value": "23:00"},
            {"type": "battery_percent", "operator": ">=", "value": 30},
        ]
    }

    # Helper to generate timestamp for given hour and minute (UTC, tz_offset=0)
    def make_ts(hour: int, minute: int) -> float:
        return float(calendar.timegm((2026, 6, 1, hour, minute, 0, 0, 0, 0)))

    # 1. 20:30 and SOC=50 -> All match -> True
    assert _matches(rule, soc=50, now_ts=make_ts(20, 30), tz_offset=0) is True

    # 2. 19:59 and SOC=50 -> Time < 20:00 fails -> False
    assert _matches(rule, soc=50, now_ts=make_ts(19, 59), tz_offset=0) is False

    # 3. 23:00 and SOC=50 -> Time < 23:00 fails (curr_min=1380 not < 1380) -> False
    assert _matches(rule, soc=50, now_ts=make_ts(23, 0), tz_offset=0) is False

    # 4. 20:30 and SOC=29 -> Battery >= 30 fails -> False
    assert _matches(rule, soc=29, now_ts=make_ts(20, 30), tz_offset=0) is False

    # 5. 20:30 and SOC=30 -> True (boundary)
    assert _matches(rule, soc=30, now_ts=make_ts(20, 30), tz_offset=0) is True


# ---------- Validation of compound rules ----------
def test_validate_compound_conditions(isolated_data):
    import automation
    importlib.reload(automation)

    clean = automation._validate({
        "name": "Evening load",
        "action": "on",
        "kasa_host": "192.168.1.100",
        "conditions": [
            {"type": "time_of_day", "operator": ">=", "value": "20h00"},
            {"type": "time_of_day", "operator": "<", "value": "23:00"},
            {"type": "battery_percent", "operator": ">=", "value": "30"},
        ],
    })

    assert len(clean["conditions"]) == 3
    assert clean["conditions"][0] == {"type": "time_of_day", "operator": ">=", "value": "20:00"}
    assert clean["conditions"][1] == {"type": "time_of_day", "operator": "<", "value": "23:00"}
    assert clean["conditions"][2] == {"type": "battery_percent", "operator": ">=", "value": 30.0}
    # Top-level mirrors the battery condition for backward compatibility
    assert clean["trigger"] == "battery_percent"
    assert clean["operator"] == ">="
    assert clean["value"] == 30.0


def test_validate_rejects_empty_conditions(isolated_data):
    import automation
    importlib.reload(automation)

    with pytest.raises(automation.AutomationError):
        automation._validate({
            "name": "Bad",
            "action": "on",
            "kasa_host": "1.2.3.4",
            "conditions": [],
        })


def test_validate_rejects_invalid_condition_type(isolated_data):
    import automation
    importlib.reload(automation)

    with pytest.raises(automation.AutomationError):
        automation._validate({
            "name": "Bad",
            "action": "on",
            "kasa_host": "1.2.3.4",
            "conditions": [
                {"type": "wind_speed", "operator": ">", "value": 10},
            ],
        })


# ---------- Edge-triggered evaluation of compound rules ----------
@pytest.mark.asyncio
async def test_evaluate_compound_rule_edge_trigger(engine_with_fake_kasa):
    import calendar
    eng, calls, _ = engine_with_fake_kasa

    eng.upsert({
        "name": "Evening heating",
        "action": "on",
        "kasa_host": "1.2.3.4",
        "jackery_device_sn": "DEV_1",
        "conditions": [
            {"type": "time_of_day", "operator": ">=", "value": "20:00"},
            {"type": "time_of_day", "operator": "<", "value": "23:00"},
            {"type": "battery_percent", "operator": ">=", "value": 30},
        ],
    })

    def make_ts(hour: int, minute: int, day: int = 1) -> float:
        return float(calendar.timegm((2026, 6, day, hour, minute, 0, 0, 0, 0)))

    # 1. At 19:59 with SOC 50 -> Condition False, no fire
    fired = await eng.evaluate({"DEV_1": 50}, active_sn="DEV_1", now_ts=make_ts(19, 59), tz_offset=0)
    assert fired == [] and calls == []

    # 2. At 20:00 with SOC 50 -> Transition False -> True -> FIRES ONCE!
    fired = await eng.evaluate({"DEV_1": 50}, active_sn="DEV_1", now_ts=make_ts(20, 0), tz_offset=0)
    assert len(fired) == 1
    assert calls == [("1.2.3.4", True)]

    # 3. At 20:15 with SOC 48 -> Still True -> No re-fire
    fired = await eng.evaluate({"DEV_1": 48}, active_sn="DEV_1", now_ts=make_ts(20, 15), tz_offset=0)
    assert fired == []
    assert len(calls) == 1

    # 4. At 21:00 battery drops to 25% -> Condition becomes False!
    fired = await eng.evaluate({"DEV_1": 25}, active_sn="DEV_1", now_ts=make_ts(21, 0), tz_offset=0)
    assert fired == []
    assert len(calls) == 1

    # 5. At 21:30 battery recharges back to 35% -> Condition becomes True -> FIRES AGAIN!
    fired = await eng.evaluate({"DEV_1": 35}, active_sn="DEV_1", now_ts=make_ts(21, 30), tz_offset=0)
    assert len(fired) == 1
    assert calls == [("1.2.3.4", True), ("1.2.3.4", True)]

    # 6. At 23:00 window ends -> Condition becomes False
    fired = await eng.evaluate({"DEV_1": 35}, active_sn="DEV_1", now_ts=make_ts(23, 0), tz_offset=0)
    assert fired == []

    # 7. Next day at 20:00 -> Transition False -> True -> FIRES AGAIN!
    fired = await eng.evaluate({"DEV_1": 40}, active_sn="DEV_1", now_ts=make_ts(20, 0, day=2), tz_offset=0)
    assert len(fired) == 1
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_evaluate_pure_time_rule_without_battery(engine_with_fake_kasa):
    import calendar
    eng, calls, _ = engine_with_fake_kasa

    eng.upsert({
        "name": "Night shutdown",
        "action": "off",
        "kasa_host": "1.2.3.4",
        "conditions": [
            {"type": "time_of_day", "operator": ">=", "value": "23:00"},
        ],
    })

    def make_ts(hour: int, minute: int) -> float:
        return float(calendar.timegm((2026, 6, 1, hour, minute, 0, 0, 0, 0)))

    # Empty soc_by_sn — pure time rule should still evaluate!
    await eng.evaluate({}, now_ts=make_ts(22, 59), tz_offset=0)
    assert calls == []

    fired = await eng.evaluate({}, now_ts=make_ts(23, 0), tz_offset=0)
    assert len(fired) == 1
    assert calls == [("1.2.3.4", False)]


# ---------- day_of_week condition tests ----------
def test_matches_day_of_week():
    import calendar
    from automation import _matches

    # 2026-06-01 is Monday (weekday)
    # 2026-06-05 is Friday (weekday)
    # 2026-06-06 is Saturday (weekend)
    # 2026-06-07 is Sunday (weekend)
    monday_ts = float(calendar.timegm((2026, 6, 1, 12, 0, 0, 0, 0, 0)))
    saturday_ts = float(calendar.timegm((2026, 6, 6, 12, 0, 0, 0, 0, 0)))
    sunday_ts = float(calendar.timegm((2026, 6, 7, 12, 0, 0, 0, 0, 0)))

    # Weekday check
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "weekday"}]}, None, now_ts=monday_ts, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "weekday"}]}, None, now_ts=saturday_ts, tz_offset=0) is False

    # Weekend check
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "weekend"}]}, None, now_ts=saturday_ts, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "weekend"}]}, None, now_ts=sunday_ts, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "weekend"}]}, None, now_ts=monday_ts, tz_offset=0) is False

    # Weekend or holiday
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "weekend_or_holiday"}]}, None, now_ts=saturday_ts, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "weekend_or_holiday"}]}, None, now_ts=monday_ts, tz_offset=0) is False

    # Specific day
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "monday"}]}, None, now_ts=monday_ts, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "=", "value": "saturday"}]}, None, now_ts=monday_ts, tz_offset=0) is False
    assert _matches({"conditions": [{"type": "day_of_week", "operator": "!=", "value": "saturday"}]}, None, now_ts=monday_ts, tz_offset=0) is True


# ---------- jackery_setting action tests ----------
def test_validate_jackery_setting_rule(isolated_data):
    import automation
    rule = automation._validate({
        "name": "Weekend Battery Saver",
        "action_type": "jackery_setting",
        "setting": "battery_saving",
        "action": "on",
        "jackery_device_sn": "DEV_123",
        "conditions": [
            {"type": "day_of_week", "operator": "=", "value": "weekend_or_holiday"},
        ],
    })
    assert rule["action_type"] == "jackery_setting"
    assert rule["setting"] == "battery_saving"
    assert rule["action"] == "on"
    assert rule["jackery_device_sn"] == "DEV_123"
    assert rule["kasa_host"] == ""


@pytest.mark.asyncio
async def test_evaluate_jackery_setting_automation(isolated_data):
    import calendar
    import automation

    setting_calls: list[tuple[str, int, str | None]] = []

    async def fake_setter(setting: str, val: int, *, device_sn: str | None = None):
        setting_calls.append((setting, val, device_sn))
        return {"ok": True}

    eng = automation.AutomationEngine(device_setting_setter=fake_setter)

    # Rule: On weekends, set battery_saving to ON (1)
    eng.upsert({
        "name": "Weekend Eco Mode",
        "action_type": "jackery_setting",
        "setting": "battery_saving",
        "action": "on",
        "jackery_device_sn": "JACKERY_1",
        "conditions": [
            {"type": "day_of_week", "operator": "=", "value": "weekend_or_holiday"},
        ],
    })

    # Friday (weekday) -> False, does not fire
    fri_ts = float(calendar.timegm((2026, 6, 5, 20, 0, 0, 0, 0, 0)))
    fired = await eng.evaluate({}, active_sn="JACKERY_1", now_ts=fri_ts, tz_offset=0)
    assert fired == []
    assert setting_calls == []

    # Saturday (weekend) -> True, fires once!
    sat_ts = float(calendar.timegm((2026, 6, 6, 8, 0, 0, 0, 0, 0)))
    fired = await eng.evaluate({}, active_sn="JACKERY_1", now_ts=sat_ts, tz_offset=0)
    assert len(fired) == 1
    assert setting_calls == [("battery_saving", 1, "JACKERY_1")]

    # Saturday afternoon -> Still True, does NOT refire (edge-triggered)
    sat_pm_ts = float(calendar.timegm((2026, 6, 6, 14, 0, 0, 0, 0, 0)))
    fired = await eng.evaluate({}, active_sn="JACKERY_1", now_ts=sat_pm_ts, tz_offset=0)
    assert fired == []
    assert len(setting_calls) == 1


# ---------- day_of_month condition tests ----------
def test_day_of_month_validation(isolated_data):
    import automation
    # Valid single day
    r1 = automation._validate_condition({"type": "day_of_month", "operator": "=", "value": 1})
    assert r1["value"] == "1"

    # Valid comma-separated
    r2 = automation._validate_condition({"type": "day_of_month", "operator": "in", "value": "1, 15, 30"})
    assert r2["value"] == "1, 15, 30"

    # Valid "last"
    r3 = automation._validate_condition({"type": "day_of_month", "operator": "=", "value": "last"})
    assert r3["value"] == "last"

    # Invalid empty or out of range
    with pytest.raises(automation.AutomationError):
        automation._validate_condition({"type": "day_of_month", "operator": "=", "value": ""})
    with pytest.raises(automation.AutomationError):
        automation._validate_condition({"type": "day_of_month", "operator": "=", "value": 32})
    with pytest.raises(automation.AutomationError):
        automation._validate_condition({"type": "day_of_month", "operator": "=", "value": 0})
    with pytest.raises(automation.AutomationError):
        automation._validate_condition({"type": "day_of_month", "operator": "=", "value": "foo"})


def test_day_of_month_matching(isolated_data):
    from automation import _matches
    import calendar

    # 2026-10-01 (1st of month)
    ts_oct_01 = float(calendar.timegm((2026, 10, 1, 12, 0, 0, 0, 0, 0)))
    # 2026-10-15 (15th of month)
    ts_oct_15 = float(calendar.timegm((2026, 10, 15, 12, 0, 0, 0, 0, 0)))
    # 2026-10-31 (last day of October)
    ts_oct_31 = float(calendar.timegm((2026, 10, 31, 12, 0, 0, 0, 0, 0)))

    # Exact match = 1
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "=", "value": 1}]}, None, now_ts=ts_oct_01, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "=", "value": 1}]}, None, now_ts=ts_oct_15, tz_offset=0) is False

    # In list "1, 15"
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "in", "value": "1, 15"}]}, None, now_ts=ts_oct_15, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "in", "value": "1, 15"}]}, None, now_ts=ts_oct_31, tz_offset=0) is False

    # Inequality <= 15
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "<=", "value": 15}]}, None, now_ts=ts_oct_01, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "<=", "value": 15}]}, None, now_ts=ts_oct_15, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "<=", "value": 15}]}, None, now_ts=ts_oct_31, tz_offset=0) is False

    # "last"
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "=", "value": "last"}]}, None, now_ts=ts_oct_31, tz_offset=0) is True
    assert _matches({"conditions": [{"type": "day_of_month", "operator": "=", "value": "last"}]}, None, now_ts=ts_oct_15, tz_offset=0) is False


def test_device_status_condition_validation():
    import automation

    # Valid values
    c1 = automation._validate_condition({"type": "device_status", "operator": "=", "value": "offline"})
    assert c1["value"] == "offline"
    c2 = automation._validate_condition({"type": "device_status", "operator": "=", "value": "online"})
    assert c2["value"] == "online"
    c3 = automation._validate_condition({"type": "device_online", "operator": "!=", "value": "0"})
    assert c3["type"] == "device_status"
    assert c3["value"] == "offline"

    # Invalid values
    with pytest.raises(automation.AutomationError):
        automation._validate_condition({"type": "device_status", "operator": "=", "value": "unknown"})
    with pytest.raises(automation.AutomationError):
        automation._validate_condition({"type": "device_status", "operator": "<", "value": "offline"})


def test_device_status_matching():
    from automation import _matches

    rule_offline = {"conditions": [{"type": "device_status", "operator": "=", "value": "offline"}]}
    assert _matches(rule_offline, None, is_online=False) is True
    assert _matches(rule_offline, None, is_online=True) is False
    assert _matches(rule_offline, None, is_online=None) is False

    rule_online = {"conditions": [{"type": "device_status", "operator": "=", "value": "online"}]}
    assert _matches(rule_online, None, is_online=True) is True
    assert _matches(rule_online, None, is_online=False) is False


@pytest.mark.asyncio
async def test_engine_fires_when_device_goes_offline(engine_with_fake_kasa):
    engine, calls, _ = engine_with_fake_kasa
    engine.upsert({
        "id": "offline-alert",
        "name": "Turn plug on when Jackery goes offline",
        "jackery_device_sn": "J1000",
        "kasa_host": "192.168.1.100",
        "action": "on",
        "conditions": [{"type": "device_status", "operator": "=", "value": "offline"}],
        "enabled": True,
    })

    # Device is online: does not fire
    fired = await engine.evaluate({}, active_sn="J1000", online_by_sn={"J1000": True})
    assert len(fired) == 0
    assert len(calls) == 0

    # Device transitions offline: fires and turns plug ON
    fired = await engine.evaluate({}, active_sn="J1000", online_by_sn={"J1000": False})
    assert len(fired) == 1
    assert len(calls) == 1
    assert calls[0] == ("192.168.1.100", True)

    # Still offline: edge trigger already consumed, does not re-fire
    fired = await engine.evaluate({}, active_sn="J1000", online_by_sn={"J1000": False})
    assert len(fired) == 0
    assert len(calls) == 1

    # Device comes back online: resets edge state
    fired = await engine.evaluate({}, active_sn="J1000", online_by_sn={"J1000": True})
    assert len(fired) == 0

    # Device goes offline again: fires again
    fired = await engine.evaluate({}, active_sn="J1000", online_by_sn={"J1000": False})
    assert len(fired) == 1
    assert len(calls) == 2


# ---------- Peak Event (Hilo / Hydro-Québec Flex D) tests ----------
def test_resolve_peak_event_phases_and_matching():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from automation import _matches, resolve_peak_event_phases

    tz = ZoneInfo("America/Toronto")
    # Challenge on 2026-01-15 PM:
    # preheat: 14:00 - 16:00 EST
    # reduction (active): 16:00 - 20:00 EST
    # recovery: 20:00 - 21:00 EST
    ch_pm = {
        "id": "ev_pm_1",
        "location_id": "maison",
        "period": "PM",
        "progress": "scheduled",
        "phases": {
            "preheat_start": datetime(2026, 1, 15, 14, 0, tzinfo=tz).isoformat(),
            "preheat_end": datetime(2026, 1, 15, 16, 0, tzinfo=tz).isoformat(),
            "reduction_start": datetime(2026, 1, 15, 16, 0, tzinfo=tz).isoformat(),
            "reduction_end": datetime(2026, 1, 15, 20, 0, tzinfo=tz).isoformat(),
            "recovery_start": datetime(2026, 1, 15, 20, 0, tzinfo=tz).isoformat(),
            "recovery_end": datetime(2026, 1, 15, 21, 0, tzinfo=tz).isoformat(),
        },
    }

    # 1. At 10:00 EST (4h before preheat, 6h before reduction) -> scheduled & upcoming
    ts_10h = datetime(2026, 1, 15, 10, 0, tzinfo=tz).timestamp()
    st_10h = resolve_peak_event_phases([ch_pm], now_ts=ts_10h)
    assert st_10h["scheduled"] is True
    assert st_10h["upcoming"] is True
    assert st_10h["preheat"] is False
    assert st_10h["active"] is False
    assert st_10h["none"] is False

    # 2. At 14:30 EST (inside preheat window) -> preheat=True, scheduled=True, none=False
    ts_14h30 = datetime(2026, 1, 15, 14, 30, tzinfo=tz).timestamp()
    st_14h30 = resolve_peak_event_phases([ch_pm], now_ts=ts_14h30)
    assert st_14h30["preheat"] is True
    assert st_14h30["active"] is False
    assert st_14h30["scheduled"] is True
    assert st_14h30["none"] is False

    # 3. At 17:00 EST (inside reduction window) -> active=True, preheat=False
    ts_17h = datetime(2026, 1, 15, 17, 0, tzinfo=tz).timestamp()
    st_17h = resolve_peak_event_phases([ch_pm], now_ts=ts_17h)
    assert st_17h["active"] is True
    assert st_17h["preheat"] is False
    assert st_17h["recovery"] is False
    assert st_17h["none"] is False

    # 4. At 20:15 EST (inside recovery window) -> recovery=True, active=False, scheduled=False
    ts_20h15 = datetime(2026, 1, 15, 20, 15, tzinfo=tz).timestamp()
    st_20h15 = resolve_peak_event_phases([ch_pm], now_ts=ts_20h15)
    assert st_20h15["recovery"] is True
    assert st_20h15["active"] is False
    assert st_20h15["scheduled"] is False
    assert st_20h15["none"] is True

    # 5. At 21:30 EST (after recovery) -> none=True
    ts_21h30 = datetime(2026, 1, 15, 21, 30, tzinfo=tz).timestamp()
    st_21h30 = resolve_peak_event_phases([ch_pm], now_ts=ts_21h30)
    assert st_21h30["none"] is True
    assert st_21h30["active"] is False
    assert st_21h30["scheduled"] is False

    # Verify _matches integration with peak_event condition
    rule_active = {"conditions": [{"type": "peak_event", "operator": "=", "value": "active"}]}
    assert _matches(rule_active, None, now_ts=ts_17h, hilo_challenges=[ch_pm]) is True
    assert _matches(rule_active, None, now_ts=ts_14h30, hilo_challenges=[ch_pm]) is False

    rule_not_scheduled = {"conditions": [{"type": "peak_event", "operator": "!=", "value": "scheduled"}]}
    assert _matches(rule_not_scheduled, None, now_ts=ts_10h, hilo_challenges=[ch_pm]) is False
    assert _matches(rule_not_scheduled, None, now_ts=ts_21h30, hilo_challenges=[ch_pm]) is True


@pytest.mark.asyncio
async def test_peak_event_full_lifecycle_actions(isolated_data, monkeypatch):
    """Verify the full lifecycle of peak event rules:
    - Scheduled -> Jackery 100% (battery_saving=0)
    - Preheat -> Daikin +2°C offset
    - Active -> Daikin -4°C offset, Dehumidifiers OFF, Kasa plug OFF
    - Recovery / End -> Daikin restore, Dehumidifiers restore, Jackery 85% (battery_saving=1)
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import automation
    import kasa_client

    tz = ZoneInfo("America/Toronto")
    kasa_calls: list[tuple[str, bool]] = []
    jackery_calls: list[tuple[str, int, str | None]] = []
    daikin_temp_calls: list[tuple[str, float, str | None]] = []
    midea_calls: list[tuple[str, str | None]] = []

    async def fake_kasa(host: str, on: bool):
        kasa_calls.append((host, on))
        return {"host": host, "on": on}

    async def fake_jackery(setting: str, val: int, *, device_sn: str | None = None):
        jackery_calls.append((setting, val, device_sn))
        return {"ok": True}

    async def fake_daikin_temp(rule: dict):
        mode = rule.get("daikin_temp_mode") or "offset"
        val = float(rule.get("daikin_temp_delta") or rule.get("daikin_temp_setpoint") or 0.0)
        daikin_temp_calls.append((mode, val, rule.get("daikin_device_id")))
        return {"ok": True}

    async def fake_midea(rule: dict):
        midea_calls.append((rule.get("action") or "off", rule.get("midea_device_id")))
        return {"ok": True}

    monkeypatch.setattr(kasa_client, "set_state", fake_kasa)

    eng = automation.AutomationEngine(
        device_setting_setter=fake_jackery,
        daikin_temp_setter=fake_daikin_temp,
        midea_setter=fake_midea,
    )

    # Register rules matching the user's scenarios
    eng.upsert({
        "id": "peak_jackery_100",
        "name": "Jackery 100% when scheduled",
        "action_type": "jackery_setting",
        "setting": "battery_saving",
        "action": "off",
        "jackery_device_sn": "all",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "scheduled"}],
    })
    eng.upsert({
        "id": "peak_jackery_85_during_peak",
        "name": "Jackery 85% during peak active",
        "action_type": "jackery_setting",
        "setting": "battery_saving",
        "action": "on",
        "jackery_device_sn": "all",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
    })
    eng.upsert({
        "id": "peak_jackery_85",
        "name": "Jackery 85% when not scheduled",
        "action_type": "jackery_setting",
        "setting": "battery_saving",
        "action": "on",
        "jackery_device_sn": "all",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "none"}],
    })
    eng.upsert({
        "id": "peak_daikin_preheat",
        "name": "Daikin +2C preheat",
        "action_type": "daikin_temp",
        "daikin_temp_mode": "offset",
        "daikin_temp_c": 2.0,
        "daikin_device_id": "all",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "preheat"}],
    })
    eng.upsert({
        "id": "peak_daikin_reduce",
        "name": "Daikin -4C active",
        "action_type": "daikin_temp",
        "daikin_temp_mode": "offset",
        "daikin_temp_c": -4.0,
        "daikin_device_id": "all",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
    })
    eng.upsert({
        "id": "peak_daikin_restore",
        "name": "Daikin restore on recovery",
        "action_type": "daikin_temp",
        "daikin_temp_mode": "restore",
        "daikin_temp_c": 0.0,
        "daikin_device_id": "all",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "recovery"}],
    })
    eng.upsert({
        "id": "peak_midea_off",
        "name": "Dehumidifiers off",
        "action_type": "midea_dehumidifier",
        "action": "off",
        "midea_device_id": "all",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
    })
    eng.upsert({
        "id": "peak_midea_restore",
        "name": "Dehumidifiers restore",
        "action_type": "midea_dehumidifier",
        "action": "restore",
        "midea_device_id": "all",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "recovery"}],
    })
    eng.upsert({
        "id": "peak_kasa_off",
        "name": "Kasa plug off",
        "action_type": "kasa_plug",
        "action": "off",
        "kasa_host": "192.168.86.58",
        "conditions": [{"type": "peak_event", "operator": "=", "value": "active"}],
    })

    ch_pm = {
        "id": "ev_pm_1",
        "location_id": "maison",
        "period": "PM",
        "progress": "scheduled",
        "phases": {
            "preheat_start": datetime(2026, 1, 15, 14, 0, tzinfo=tz).isoformat(),
            "preheat_end": datetime(2026, 1, 15, 16, 0, tzinfo=tz).isoformat(),
            "reduction_start": datetime(2026, 1, 15, 16, 0, tzinfo=tz).isoformat(),
            "reduction_end": datetime(2026, 1, 15, 20, 0, tzinfo=tz).isoformat(),
            "recovery_start": datetime(2026, 1, 15, 20, 0, tzinfo=tz).isoformat(),
            "recovery_end": datetime(2026, 1, 15, 21, 0, tzinfo=tz).isoformat(),
        },
    }

    # Step 1: 09:00 EST — event is scheduled -> Jackery 100% (battery_saving=0) fires
    ts_09h = datetime(2026, 1, 15, 9, 0, tzinfo=tz).timestamp()
    await eng.evaluate({}, now_ts=ts_09h, hilo_challenges=[ch_pm])
    assert jackery_calls == [("battery_saving", 0, "all")]
    assert daikin_temp_calls == []

    # Step 2: 14:05 EST — preheat starts -> Daikin +2°C fires
    ts_14h05 = datetime(2026, 1, 15, 14, 5, tzinfo=tz).timestamp()
    await eng.evaluate({}, now_ts=ts_14h05, hilo_challenges=[ch_pm])
    assert daikin_temp_calls == [("offset", 2.0, "all")]

    # Step 3: 16:01 EST — peak event active -> Daikin -4°C, Midea OFF, Kasa OFF, Jackery 85% fire!
    ts_16h01 = datetime(2026, 1, 15, 16, 1, tzinfo=tz).timestamp()
    await eng.evaluate({}, now_ts=ts_16h01, hilo_challenges=[ch_pm])
    assert daikin_temp_calls[-1] == ("offset", -4.0, "all")
    assert midea_calls == [("off", "all")]
    assert kasa_calls == [("192.168.86.58", False)]
    assert jackery_calls[-1] == ("battery_saving", 1, "all")

    # Step 4: 20:01 EST — recovery starts, no more events scheduled -> Daikin restore, Midea restore, Jackery stays 85%
    ts_20h01 = datetime(2026, 1, 15, 20, 1, tzinfo=tz).timestamp()
    await eng.evaluate({}, now_ts=ts_20h01, hilo_challenges=[ch_pm])
    assert daikin_temp_calls[-1] == ("restore", 0.0, "all")
    assert midea_calls[-1] == ("restore", "all")
    # Jackery already at 85% during active peak, so none rule does not need to duplicate unless edge transitions
    assert jackery_calls[-1] == ("battery_saving", 1, "all")

    # Step 5: If a new challenge is scheduled for tomorrow -> Jackery 100% fires again!
    ch_next_day = {
        "id": "ev_am_tomorrow",
        "location_id": "maison",
        "period": "AM",
        "progress": "scheduled",
        "phases": {
            "preheat_start": datetime(2026, 1, 16, 4, 0, tzinfo=tz).isoformat(),
            "preheat_end": datetime(2026, 1, 16, 6, 0, tzinfo=tz).isoformat(),
            "reduction_start": datetime(2026, 1, 16, 6, 0, tzinfo=tz).isoformat(),
            "reduction_end": datetime(2026, 1, 16, 10, 0, tzinfo=tz).isoformat(),
            "recovery_start": datetime(2026, 1, 16, 10, 0, tzinfo=tz).isoformat(),
            "recovery_end": datetime(2026, 1, 16, 11, 0, tzinfo=tz).isoformat(),
        },
    }
    ts_21h15 = datetime(2026, 1, 15, 21, 15, tzinfo=tz).timestamp()
    await eng.evaluate({}, now_ts=ts_21h15, hilo_challenges=[ch_next_day])
    assert jackery_calls[-1] == ("battery_saving", 0, "all")


# ---------- Outdoor Temperature & Sinopé Maison Hysteresis tests ----------
def test_sinope_mode_and_outdoor_temp_validation(isolated_data):
    import automation

    r_away = automation._validate({
        "id": "sinope_maison_away_10c",
        "name": "Douceur extérieure (>= 10 C)",
        "conditions": [{"type": "outdoor_temp", "operator": ">=", "value": 10, "location_id": "maison"}],
        "action_type": "sinope_mode",
        "sinope_location_id": "maison",
        "sinope_location_name": "Maison",
        "action": "away",
    })
    assert r_away["action_type"] == "sinope_mode"
    assert r_away["action"] == "away"
    assert r_away["sinope_location_id"] == "maison"
    assert r_away["conditions"][0]["type"] == "outdoor_temp"
    assert r_away["conditions"][0]["location_id"] == "maison"
    assert r_away["conditions"][0]["value"] == 10.0

    # Reject "all" so Chalet can never be targeted by wildcard
    with pytest.raises(automation.AutomationError):
        automation._validate({
            "name": "Bad wildcard",
            "conditions": [{"type": "outdoor_temp", "operator": ">=", "value": 10}],
            "action_type": "sinope_mode",
            "sinope_location_id": "all",
            "action": "away",
        })


@pytest.mark.asyncio
async def test_sinope_maison_outdoor_temp_hysteresis_excludes_chalet(isolated_data):
    """Verify:
    - Outdoor temp at Maison >= 10 °C -> Sinopé Maison switches to 'away'
    - Hysteresis band [5.0 °C, 10.0 °C): neither rule fires, mode stays unchanged
    - Outdoor temp at Maison < 5 °C -> Sinopé Maison switches to 'home'
    - Chalet is strictly excluded; Chalet outdoor temp never triggers Maison rules
    - Missing outdoor temp (cold boot) does NOT reset edge state or re-fire
    """
    import automation

    sinope_calls: list[tuple[str, str]] = []
    recorded: list[dict] = []

    async def fake_sinope_setter(rule: dict):
        sinope_calls.append((rule["sinope_location_id"], rule["action"]))
        return {"ok": True}

    eng = automation.AutomationEngine(
        firing_recorder=lambda **kw: recorded.append(kw),
        sinope_mode_setter=fake_sinope_setter,
    )

    eng.upsert({
        "id": "sinope_maison_away_10c",
        "name": "Douceur extérieure (≥ 10 °C) — Sinopé Maison en mode Absent",
        "conditions": [{"type": "outdoor_temp", "operator": ">=", "value": 10.0, "location_id": "maison"}],
        "action_type": "sinope_mode",
        "sinope_location_id": "maison",
        "sinope_location_name": "Maison",
        "action": "away",
    })
    eng.upsert({
        "id": "sinope_maison_home_5c",
        "name": "Froid extérieur (< 5 °C) — Sinopé Maison en mode Présent",
        "conditions": [{"type": "outdoor_temp", "operator": "<", "value": 5.0, "location_id": "maison"}],
        "action_type": "sinope_mode",
        "sinope_location_id": "maison",
        "sinope_location_name": "Maison",
        "action": "home",
    })

    # 1. Chalet has 15 °C, Maison has no reading yet -> nothing fires
    await eng.evaluate({}, outdoor_temps={"chalet": 15.0})
    assert sinope_calls == []

    # 2. Maison is at 10.0 °C (threshold >= 10 °C) -> Sinopé Maison goes 'away'
    await eng.evaluate({}, outdoor_temps={"maison": 10.0, "chalet": -10.0})
    assert sinope_calls == [("maison", "away")]
    assert recorded[-1]["kasa_host"] == "sinope_mode:maison:away"

    # 3. Cold boot / transient missing outdoor_temps -> must NOT reset last_state or re-fire at 11 °C
    await eng.evaluate({}, outdoor_temps={})
    await eng.evaluate({}, outdoor_temps={"maison": 11.5})
    assert sinope_calls == [("maison", "away")]

    # 4. Temperature cools into the 5 °C..10 °C hysteresis band (e.g. 8.0 °C, then exactly 5.0 °C) -> stays 'away', no fire
    await eng.evaluate({}, outdoor_temps={"maison": 8.0})
    await eng.evaluate({}, outdoor_temps={"maison": 5.0})
    assert sinope_calls == [("maison", "away")]

    # 5. Temperature drops strictly below 5 °C (4.9 °C) -> Sinopé Maison switches to 'home'
    await eng.evaluate({}, outdoor_temps={"maison": 4.9})
    assert sinope_calls == [("maison", "away"), ("maison", "home")]
    assert recorded[-1]["kasa_host"] == "sinope_mode:maison:home"

    # 6. Temperature warms back into the hysteresis band (5.0 °C, 7.5 °C, 9.9 °C) -> stays 'home', no fire
    await eng.evaluate({}, outdoor_temps={"maison": 5.0})
    await eng.evaluate({}, outdoor_temps={"maison": 7.5})
    await eng.evaluate({}, outdoor_temps={"maison": 9.9})
    assert sinope_calls == [("maison", "away"), ("maison", "home")]

    # 7. Temperature reaches 10.0 °C again -> Sinopé Maison switches back to 'away'
    await eng.evaluate({}, outdoor_temps={"maison": 10.0})
    assert sinope_calls == [("maison", "away"), ("maison", "home"), ("maison", "away")]


def test_occupancy_condition_validation():
    """Validate occupancy (Présent / Absent) condition aliases, defaults, and errors."""
    import automation

    r = automation._validate({
        "name": "Éteindre sapin si absent",
        "conditions": [
            {"type": "présence", "operator": "=", "value": "Absent", "location_id": "Maison", "occupancy_source": "thermopompe"},
        ],
        "action_type": "wemo",
        "wemo_host": "192.168.86.100",
        "action": "off",
    })
    c = r["conditions"][0]
    assert c["type"] == "occupancy"
    assert c["operator"] == "="
    assert c["value"] == "away"
    assert c["location_id"] == "maison"
    assert c["occupancy_source"] == "daikin"

    r_default = automation._validate({
        "name": "Présent par défaut",
        "conditions": [{"type": "occupancy", "operator": "!=", "value": "présent"}],
        "action_type": "kasa",
        "kasa_host": "192.168.86.50",
        "action": "off",
    })
    c2 = r_default["conditions"][0]
    assert c2["value"] == "home"
    assert c2["location_id"] == "maison"
    assert c2["occupancy_source"] == "auto"

    with pytest.raises(automation.AutomationError):
        automation._validate({
            "name": "Bad value",
            "conditions": [{"type": "occupancy", "operator": "=", "value": "vacation"}],
            "action_type": "kasa",
            "kasa_host": "192.168.86.50",
            "action": "off",
        })

    with pytest.raises(automation.AutomationError):
        automation._validate({
            "name": "Bad operator",
            "conditions": [{"type": "occupancy", "operator": ">=", "value": "home"}],
            "action_type": "kasa",
            "kasa_host": "192.168.86.50",
            "action": "off",
        })


@pytest.mark.asyncio
async def test_occupancy_condition_controls_devices_and_sources(isolated_data, monkeypatch):
    """Verify Présent/Absent condition controls devices, respects auto/daikin/sinope sources,
    combines with time_of_day, and preserves edge state when occupancy data is missing."""
    import automation
    import wemo_client

    wemo_calls: list[tuple[str, bool]] = []

    async def fake_wemo_set(host: str, on: bool):
        wemo_calls.append((host, on))
        return {"ok": True}

    monkeypatch.setattr(wemo_client, "set_state", fake_wemo_set)

    eng = automation.AutomationEngine()
    # Rule 1: Turn ON tree at >= 15:30 ONLY when Présent at Maison (auto -> Daikin)
    eng.upsert({
        "id": "tree_on_present",
        "name": "Allumer sapin si présent",
        "conditions": [
            {"type": "time_of_day", "operator": ">=", "value": "15:30"},
            {"type": "occupancy", "operator": "=", "value": "home", "location_id": "maison", "occupancy_source": "auto"},
        ],
        "action_type": "wemo",
        "wemo_host": "192.168.86.101",
        "wemo_alias": "Sapin",
        "action": "on",
    })
    # Rule 2: Turn OFF tree immediately when Absent at Maison (auto -> Daikin)
    eng.upsert({
        "id": "tree_off_absent",
        "name": "Éteindre sapin si absent",
        "conditions": [
            {"type": "occupancy", "operator": "=", "value": "away", "location_id": "maison", "occupancy_source": "auto"},
        ],
        "action_type": "wemo",
        "wemo_host": "192.168.86.101",
        "wemo_alias": "Sapin",
        "action": "off",
    })
    # Rule 3: Chalet plug controlled by Chalet occupancy (auto -> Sinopé since no Daikin)
    eng.upsert({
        "id": "chalet_lamp_off",
        "name": "Éteindre lampe chalet si absent",
        "conditions": [
            {"type": "occupancy", "operator": "=", "value": "away", "location_id": "chalet", "occupancy_source": "auto"},
        ],
        "action_type": "wemo",
        "wemo_host": "192.168.86.202",
        "wemo_alias": "Lampe Chalet",
        "action": "off",
    })

    # Timestamp at 16:00 UTC (tz_offset=0)
    ts_1600 = 16 * 3600

    # 1. User is HOME at Maison (Daikin=home), even though Sinopé is away (mild weather >=10°C)
    occ_home = {
        "maison": {"daikin": "home", "sinope": "away", "has_daikin": True, "auto": "home"},
        "chalet": {"daikin": "home", "sinope": "home", "has_daikin": False, "auto": "home"},
    }
    await eng.evaluate({}, now_ts=ts_1600, tz_offset=0, occupancy_by_loc=occ_home)
    assert wemo_calls == [("192.168.86.101", True)]

    # 2. Missing occupancy map (cold boot / empty) -> must NOT reset edge state or re-fire
    await eng.evaluate({}, now_ts=ts_1600, tz_offset=0, occupancy_by_loc={})
    await eng.evaluate({}, now_ts=ts_1600, tz_offset=0, occupancy_by_loc=occ_home)
    assert wemo_calls == [("192.168.86.101", True)]

    # 3. User leaves Maison (Daikin geofencing -> away) -> tree turns OFF immediately
    occ_away = {
        "maison": {"daikin": "away", "sinope": "away", "has_daikin": True, "auto": "away"},
        "chalet": {"daikin": "home", "sinope": "away", "has_daikin": False, "auto": "away"},
    }
    await eng.evaluate({}, now_ts=ts_1600, tz_offset=0, occupancy_by_loc=occ_away)
    assert wemo_calls == [
        ("192.168.86.101", True),
        ("192.168.86.101", False),
        ("192.168.86.202", False),
    ]

    # 4. User returns home at 16:30 -> tree turns back ON
    await eng.evaluate({}, now_ts=ts_1600 + 1800, tz_offset=0, occupancy_by_loc=occ_home)
    assert wemo_calls[-1] == ("192.168.86.101", True)

    # 5. Live Daikin geofencing_away=True overrides static daikin='home' for 'daikin' source
    eng.upsert({
        "id": "daikin_geofence_rule",
        "name": "Géorepérage Daikin absent",
        "conditions": [
            {"type": "occupancy", "operator": "=", "value": "away", "location_id": "maison", "occupancy_source": "daikin"},
        ],
        "action_type": "wemo",
        "wemo_host": "192.168.86.105",
        "action": "off",
    })
    await eng.evaluate(
        {},
        now_ts=ts_1600 + 1900,
        tz_offset=0,
        occupancy_by_loc=occ_home,
        daikin_devices=[{"id": "d1", "location_id": "maison", "geofencing_away": True}],
    )
    assert ("192.168.86.105", False) in wemo_calls







