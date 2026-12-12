import os
import tempfile
import pytest

import locations


@pytest.fixture(autouse=True)
def temp_locations(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "locations.json")
        monkeypatch.setattr(locations, "LOCATIONS_PATH", lp)
        yield


def test_locations_defaults_and_get():
    locs = locations.list_locations()
    assert len(locs) >= 2
    ids = [l["id"] for l in locs]
    assert "maison" in ids
    assert "chalet" in ids

    maison = locations.get_location("maison")
    assert maison is not None
    assert maison["name"] == "Maison"
    assert maison["plan_id"] == "hq-tarif-flex-d"

    chalet = locations.get_location("CHALET")  # case-insensitive
    assert chalet is not None
    assert chalet["plan_id"] == "hq-tarif-flex-d"


def test_locations_upsert_and_save():
    new_loc = {
        "id": "studio",
        "name": "Studio",
        "neviweb_name": "Studio",
        "plan_id": "flat-default",
        "is_default": False,
        "assigned_jackerys": [],
    }
    locations.upsert_location(new_loc)
    assert locations.get_location("studio") is not None

    # Update
    new_loc["name"] = "Studio Paris"
    locations.upsert_location(new_loc)
    assert locations.get_location("studio")["name"] == "Studio Paris"


def test_assign_jackery_to_location():
    sn = "J1000P12345"
    assert locations.assign_jackery_to_location(sn, "maison") is True
    assert locations.location_for_jackery(sn)["id"] == "maison"

    # Re-assign to chalet
    assert locations.assign_jackery_to_location(sn, "chalet") is True
    assert locations.location_for_jackery(sn)["id"] == "chalet"
    assert sn not in (locations.get_location("maison").get("assigned_jackerys") or [])


def test_plan_for_location():
    plan_maison = locations.plan_for_location("maison")
    assert plan_maison.get("currency") == "CAD"
    assert plan_maison.get("type") == "tou"
    assert plan_maison.get("dynamic_peak") is True
    assert plan_maison.get("peak_rate") == 0.46463

    plan_chalet = locations.plan_for_location("chalet")
    assert plan_chalet.get("currency") == "CAD"
    assert plan_chalet.get("peak_rate") == 0.46463
    assert any(s.get("rate") == 0.09103 for s in plan_chalet.get("tou_rates", []))


def test_occupancy_mode_home_and_away():
    maison = locations.get_location("maison")
    assert maison["occupancy_mode"] == "home"
    assert maison["away_setpoint_c"] == 16.0

    updated = locations.set_occupancy_mode(
        "chalet",
        "away",
        away_setpoint_c=11.5,
        saved_home_setpoints={"101": 21.0, "102": 19.5},
    )
    assert updated is not None
    assert updated["occupancy_mode"] == "away"
    assert updated["away_setpoint_c"] == 11.5
    assert updated["saved_home_setpoints"] == {"101": 21.0, "102": 19.5}

    restored = locations.set_occupancy_mode("chalet", "home")
    assert restored["occupancy_mode"] == "home"
    assert restored["sinope_occupancy_mode"] == "home"
    assert restored["saved_home_setpoints"] == {"101": 21.0, "102": 19.5}


def test_independent_sinope_and_daikin_occupancy_modes():
    # Sync Neviweb location mode ('away') for Chalet
    synced = locations.sync_neviweb_location_state("Chalet", 26284, "away")
    assert synced is not None
    assert synced["neviweb_id"] == 26284
    assert synced["sinope_occupancy_mode"] == "away"
    assert synced["occupancy_mode"] == "away"
    assert synced["daikin_occupancy_mode"] == "home"

    # Toggle Daikin mode on Maison independently of Sinopé
    locations.sync_neviweb_location_state("Maison", 54185, "away")
    m_after_daikin = locations.set_occupancy_mode(
        "maison",
        "home",
        system="daikin",
        saved_daikin_home={"d1": {"heat_setpoint_c": 20.0}},
    )
    assert m_after_daikin["daikin_occupancy_mode"] == "home"
    assert m_after_daikin["sinope_occupancy_mode"] == "away"

    m_daikin_away = locations.set_occupancy_mode("maison", "away", system="daikin")
    assert m_daikin_away["daikin_occupancy_mode"] == "away"
    assert m_daikin_away["sinope_occupancy_mode"] == "away"


def test_sync_daikin_location_mode():
    # Maison initially home
    m = locations.get_location("maison")
    assert m["daikin_occupancy_mode"] == "home"

    # Thermostat reports away -> syncs location
    synced = locations.sync_daikin_location_mode("maison", "away")
    assert synced is not None
    assert synced["daikin_occupancy_mode"] == "away"
    # Sinopé should remain untouched
    assert synced["sinope_occupancy_mode"] == "home"

    # Thermostat reports home -> syncs back
    synced_home = locations.sync_daikin_location_mode("maison", "home")
    assert synced_home["daikin_occupancy_mode"] == "home"



