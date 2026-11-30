"""Unit and FastAPI route tests for the myQ Garage Door integration."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pytest

import auth
import crypto_util
import myq_client
import myq_creds
import myq_devices
import notifications
import server


def test_parse_myq_email_english_and_french():
    p1 = myq_client.parse_myq_email("Garage Door just opened")
    assert p1 is not None
    assert p1["door_name"] == "Garage Door"
    assert p1["state"] == "open"

    p2 = myq_client.parse_myq_email("Main Garage was closed at 3:14 PM")
    assert p2 is not None
    assert p2["door_name"] == "Main Garage"
    assert p2["state"] == "closed"

    p3 = myq_client.parse_myq_email("Double Garage remained open for 15 minutes")
    assert p3 is not None
    assert p3["door_name"] == "Double Garage"
    assert p3["state"] == "open"

    p4 = myq_client.parse_myq_email("Porte de garage gauche vient de s'ouvrir")
    assert p4 is not None
    assert p4["door_name"] == "Porte de garage gauche"
    assert p4["state"] == "open"

    p5 = myq_client.parse_myq_email("Fwd: [myQ] : Porte principale a été fermée")
    assert p5 is not None
    assert p5["door_name"] == "Porte principale"
    assert p5["state"] == "closed"

    p6 = myq_client.parse_myq_email(
        "myQ Notification",
        "<html><body><p>Porte Chalet s'est ouverte à 14:22.</p></body></html>",
    )
    assert p6 is not None
    assert p6["door_name"] == "Porte Chalet"
    assert p6["state"] == "open"

    assert myq_client.parse_myq_email("Your monthly Hydro-Québec statement is ready") is None


def test_myq_registry_matching_and_state_timestamps(tmp_path, monkeypatch):
    monkeypatch.setattr(myq_devices, "DEVICES_PATH", str(tmp_path / "myq_devices.json"))
    reg = myq_devices.MyQRegistry()

    d1 = reg.upsert(
        alias="Porte Côté",
        myq_name="Side Garage Door",
        location_id="maison",
        ifttt_close_event="close_side_garage",
        initial_state="closed",
    )
    d2 = reg.upsert(
        alias="Porte Double",
        myq_name="Double Garage Door",
        location_id="maison",
        initial_state="closed",
    )

    # Accent-insensitive and myq_name matching
    assert reg.match_door("Side Garage Door")["id"] == d1["id"]
    assert reg.match_door("Porte cote")["id"] == d1["id"]
    assert reg.match_door("Double Garage Door")["id"] == d2["id"]

    t0 = time.time() - 600
    updated, changed = reg.record_state_event(d1["id"], "open", event_ts=t0, source="imap")
    assert changed is True
    assert updated["door_state"] == "open"
    assert updated["last_changed_ts"] == pytest.approx(t0)

    # Duplicate "remained open" reminder must NOT reset last_changed_ts
    _, changed_dup = reg.record_state_event(d1["id"], "open", event_ts=t0 + 300, source="imap")
    assert changed_dup is False
    assert reg.get(d1["id"])["last_changed_ts"] == pytest.approx(t0)

    # Stale historical IMAP email older than last_changed_ts must be ignored
    _, changed_old = reg.record_state_event(d1["id"], "closed", event_ts=t0 - 120, source="imap")
    assert changed_old is False
    assert reg.get(d1["id"])["door_state"] == "open"


def test_myq_creds_encryption_and_gmail_reuse(isolated_data, monkeypatch):
    monkeypatch.setattr(crypto_util, "KEY_PATH", str(isolated_data / ".key"))
    monkeypatch.setattr(myq_creds, "PATH", str(isolated_data / "myq-creds.json"))
    monkeypatch.setattr(notifications, "PATH", str(isolated_data / "notifications.json"))

    notifications.save_config({
        "enabled": True,
        "smtp_host": "smtp.gmail.com",
        "username": "maison@gmail.com",
        "password": "abcd efgh ijkl mnop",
        "recipient": "maison@gmail.com",
    })

    ok = myq_creds.save_config({
        "imap_enabled": True,
        "use_notifications_gmail": True,
        "ifttt_webhook_key": "secret_maker_key_123",
    })
    assert ok is True

    pub = myq_creds.get_public_config()
    assert pub["has_ifttt_key"] is True
    assert pub["ifttt_webhook_key"] == "••••••••"
    assert pub["imap_ready"] is True
    assert pub["effective_imap_user"] == "maison@gmail.com"
    assert pub["effective_imap_source"] == "notifications"

    # Saving masked placeholder preserves secret key
    myq_creds.save_config({"ifttt_webhook_key": "••••••••"})
    assert myq_creds.load_config()["ifttt_webhook_key"] == "secret_maker_key_123"


@pytest.fixture()
def api_client(isolated_data, monkeypatch):
    monkeypatch.setattr(crypto_util, "KEY_PATH", str(isolated_data / ".key"))
    monkeypatch.setattr(myq_creds, "PATH", str(isolated_data / "myq-creds.json"))
    monkeypatch.setattr(myq_devices, "DEVICES_PATH", str(isolated_data / "myq_devices.json"))
    monkeypatch.setattr(notifications, "PATH", str(isolated_data / "notifications.json"))
    monkeypatch.setattr(auth, "verify_session", lambda tok: {"u": "testuser"})
    server.state.myq = myq_devices.MyQRegistry()
    with patch.object(myq_client, "poll_imap_events", new=AsyncMock(return_value={"polled": False, "changed_ids": []})):
        with TestClient(server.app) as c:
            c.cookies.set(auth.COOKIE_NAME, "valid_mock_token.sig")
            yield c


def test_myq_routes_and_ifttt_close_and_webhook(api_client):
    # 1. Save global config with IFTTT key
    cfg_res = api_client.post("/api/myq/config", json={
        "imap_enabled": False,
        "ifttt_webhook_key": "my_secret_ifttt_key",
    })
    assert cfg_res.status_code == 200
    tok = cfg_res.json()["config"]["webhook_token"]
    assert len(tok) >= 16

    # 2. Create a garage door
    add_res = api_client.post("/api/myq/saved", json={
        "alias": "Garage Principal",
        "myq_name": "Main Garage",
        "location_id": "maison",
        "initial_state": "open",
        "ifttt_close_event": "close_main_garage",
        "motor_watts": 400,
    })
    assert add_res.status_code == 200
    dev = add_res.json()["device"]
    door_id = dev["id"]
    assert dev["door_state"] == "open"
    assert dev["is_open"] is True
    assert dev["can_close"] is True

    # 3. Trigger IFTTT Close command
    with patch.object(
        myq_client,
        "fire_ifttt_event",
        new=AsyncMock(return_value={"ok": True, "event": "close_main_garage", "status_code": 200, "message": "Congratulations!"}),
    ) as mock_fire:
        close_res = api_client.post(f"/api/myq/device/{door_id}/close")
        assert close_res.status_code == 200
        assert close_res.json()["device"]["door_state"] == "closing"
        mock_fire.assert_awaited_once()

    # 4. Token-authenticated webhook updates state without session cookie
    anon_client = TestClient(server.app)
    bad_wh = anon_client.post("/api/myq/webhook/wrong_token", json={"door": "Main Garage", "state": "closed"})
    assert bad_wh.status_code == 403

    ok_wh = anon_client.post(f"/api/myq/webhook/{tok}", json={"door": "Main Garage", "state": "closed"})
    assert ok_wh.status_code == 200
    assert ok_wh.json()["device"]["door_state"] == "closed"
    assert ok_wh.json()["device"]["is_open"] is False

    # 5. History endpoint returns recorded SQLite samples
    hist_res = api_client.get(f"/api/myq/history/device?device_sn=myq_{door_id}&hours=24")
    assert hist_res.status_code == 200
    assert "history" in hist_res.json()

    # 6. Delete door
    del_res = api_client.delete(f"/api/myq/saved/{door_id}")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True
