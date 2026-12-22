"""Unit and route tests for Belkin WeMo local UPnP integration."""
from __future__ import annotations

import importlib
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import auth
import automation
import energy_db
import server
import wemo_client
import wemo_devices

SAMPLE_SETUP_XML = """<?xml version="1.0"?>
<root xmlns="urn:Belkin:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <device>
    <deviceType>urn:Belkin:device:controllee:1</deviceType>
    <friendlyName>Frigo À Eau</friendlyName>
    <manufacturer>Belkin International Inc.</manufacturer>
    <modelDescription>Belkin Plugin Socket 1.0</modelDescription>
    <modelName>Socket</modelName>
    <modelNumber>1.0</modelNumber>
    <hwVersion>v3</hwVersion>
    <serialNumber>2299B1K010B87A</serialNumber>
    <UDN>uuid:Socket-1_0-2299B1K010B87A</UDN>
    <macAddress>302303F3BF78</macAddress>
    <hkSetupCode>586-26-971</hkSetupCode>
    <firmwareVersion>WeMo_WW_2.00.11565.PVT-OWRT-SNSV2</firmwareVersion>
    <binaryState>1</binaryState>
  </device>
</root>
"""

SAMPLE_GET_STATE_SOAP = """<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>
<u:GetBinaryStateResponse xmlns:u="urn:Belkin:service:basicevent:1">
<BinaryState>1</BinaryState>
</u:GetBinaryStateResponse>
</s:Body></s:Envelope>"""

SAMPLE_SET_STATE_SOAP = """<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>
<u:SetBinaryStateResponse xmlns:u="urn:Belkin:service:basicevent:1">
<BinaryState>0</BinaryState>
</u:SetBinaryStateResponse>
</s:Body></s:Envelope>"""


def test_parse_host_port():
    assert wemo_client.parse_host_port("192.168.86.39") == ("192.168.86.39", None)
    assert wemo_client.parse_host_port("192.168.86.39:49154") == ("192.168.86.39", 49154)
    assert wemo_client.parse_host_port("http://192.168.86.39:49153/setup.xml") == ("192.168.86.39", 49153)
    with pytest.raises(wemo_client.WemoConfigError):
        wemo_client.parse_host_port("")
    with pytest.raises(wemo_client.WemoConfigError):
        wemo_client.parse_host_port("192.168.86.39:99999")


def test_parse_setup_xml_f7c063():
    info = wemo_client._parse_setup_xml(SAMPLE_SETUP_XML, "192.168.86.39", 49153)
    assert info["host"] == "192.168.86.39"
    assert info["port"] == 49153
    assert info["alias"] == "Frigo À Eau"
    assert info["model"] == "F7C063 (Socket v3)"
    assert info["serial"] == "2299B1K010B87A"
    assert info["mac"] == "30:23:03:F3:BF:78"
    assert info["type"] == "Plug"
    assert info["is_on"] is True
    assert info["power_w"] is None


def test_parse_binary_and_insight():
    assert wemo_client._parse_binary_state_text("1") is True
    assert wemo_client._parse_binary_state_text("0") is False
    assert wemo_client._parse_binary_state_text("8|1700000000|10") is True
    on, pw = wemo_client._parse_insight_params("1|0|10|20|30|60|0|84500|0|0")
    assert on is True
    assert pw == 84.5


@pytest.mark.asyncio
async def test_wemo_status_and_port_fallback(monkeypatch):
    calls = []

    class FakeResponse:
        def __init__(self, text, status_code=200):
            self.text = text
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError("err", request=None, response=None)

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            calls.append(("GET", url))
            if ":49153/" in url:
                raise httpx.ConnectError("refused")
            return FakeResponse(SAMPLE_SETUP_XML)

        async def post(self, url, **kwargs):
            calls.append(("POST", url))
            return FakeResponse(SAMPLE_GET_STATE_SOAP)

    monkeypatch.setattr(wemo_client.httpx, "AsyncClient", FakeAsyncClient)
    res = await wemo_client.status("192.168.86.39")
    assert res["port"] == 49154
    assert res["alias"] == "Frigo À Eau"
    assert res["is_on"] is True
    assert any(":49153/" in u for _, u in calls)
    assert any(":49154/" in u for _, u in calls)


@pytest.mark.asyncio
async def test_wemo_set_state(monkeypatch):
    soap_bodies = []

    class FakeResponse:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            return FakeResponse(SAMPLE_SETUP_XML)

        async def post(self, url, content=b"", headers=None, **kwargs):
            body_str = content.decode("utf-8") if isinstance(content, bytes) else str(content)
            soap_bodies.append((headers.get("SOAPACTION"), body_str))
            if "SetBinaryState" in (headers.get("SOAPACTION") or ""):
                return FakeResponse(SAMPLE_SET_STATE_SOAP)
            return FakeResponse(SAMPLE_GET_STATE_SOAP.replace("<BinaryState>1", "<BinaryState>0"))

    monkeypatch.setattr(wemo_client.httpx, "AsyncClient", FakeAsyncClient)
    res = await wemo_client.set_state("192.168.86.39", False, port=49153)
    assert res["is_on"] is False
    assert any("SetBinaryState" in (sa or "") and "<BinaryState>0</BinaryState>" in b for sa, b in soap_bodies)


@pytest.fixture()
def wreg(tmp_path, monkeypatch):
    monkeypatch.setenv("JACKERY_WEMO_DEVICES_FILE", str(tmp_path / "wemo.json"))
    importlib.reload(wemo_devices)
    return wemo_devices.WemoRegistry()


def test_wemo_registry_lifecycle_and_dhcp_reconcile(wreg):
    d = wreg.upsert(
        "192.168.86.39",
        port=49153,
        alias="Frigo À Eau",
        model="F7C063 (Socket v3)",
        mac="30:23:03:F3:BF:78",
        serial="2299B1K010B87A",
        estimated_watts=85,
    )
    assert wreg.status_of(d) == "unknown"
    assert wreg.get_device_sn(d) == "wemo_302303f3bf78"

    # Probe success + estimated power
    wreg.update_probe("192.168.86.39", success=True, is_on=True, port=49153)
    d = wreg.get("192.168.86.39")
    assert wreg.is_online(d)
    assert wreg.effective_power(d) == (85.0, True)

    # DHCP moves plug to .44; upsert/update_probe matches by MAC and preserves alias/est_watts
    wreg.upsert("192.168.86.44", port=49154, mac="30:23:03:F3:BF:78", serial="2299B1K010B87A")
    assert len(wreg.list_devices()) == 1
    moved = wreg.get("192.168.86.44")
    assert moved["alias"] == "Frigo À Eau"
    assert moved["estimated_watts"] == 85.0
    assert moved["port"] == 49154

    # Failure tracking
    wreg.update_probe("192.168.86.44", success=False, error="timeout")
    assert wreg.offline_count() == 1
    assert wreg.delete("192.168.86.44") is True
    assert wreg.list_devices() == []


@pytest.mark.asyncio
async def test_automation_wemo_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "RULES_PATH", str(tmp_path / "rules.json"))
    eng = automation.AutomationEngine()
    rule = eng.upsert({
        "name": "Cut Frigo on low battery",
        "action_type": "wemo",
        "wemo_host": "192.168.86.39",
        "wemo_alias": "Frigo À Eau",
        "action": "off",
        "conditions": [{"type": "battery_percent", "operator": "<", "value": 20}],
    })
    assert rule["action_type"] == "wemo"
    assert rule["wemo_host"] == "192.168.86.39"

    mock_set = AsyncMock(return_value={"host": "192.168.86.39", "is_on": False})
    monkeypatch.setattr(wemo_client, "set_state", mock_set)
    fired = await eng.evaluate({"J5000": 15}, active_sn="J5000")
    assert len(fired) == 1
    mock_set.assert_awaited_once_with("192.168.86.39", False)


@pytest.fixture()
def api_client(tmp_path, monkeypatch):
    monkeypatch.setenv("JACKERY_WEMO_DEVICES_FILE", str(tmp_path / "wemo.json"))
    monkeypatch.setattr(wemo_devices, "DEVICES_PATH", str(tmp_path / "wemo.json"))
    monkeypatch.setattr(auth, "verify_session", lambda tok: {"u": "testuser"})
    server.state.wemo = wemo_devices.WemoRegistry()
    with patch.object(wemo_client, "discover", new=AsyncMock(return_value=[])):
        with TestClient(server.app) as c:
            c.cookies.set(auth.COOKIE_NAME, "valid_mock_token.sig")
            yield c


def test_wemo_routes_lifecycle(api_client):
    sample_dev = {
        "host": "192.168.86.39",
        "port": 49153,
        "alias": "Frigo À Eau",
        "model": "F7C063 (Socket v3)",
        "type": "Plug",
        "mac": "30:23:03:F3:BF:78",
        "serial": "2299B1K010B87A",
        "firmware": "WeMo_WW_2.00.11565.PVT-OWRT-SNSV2",
        "is_on": True,
        "power_w": None,
    }
    with patch.object(wemo_client, "discover", new=AsyncMock(return_value=[sample_dev])):
        poll_res = api_client.post("/api/wemo/poll")
        assert poll_res.status_code == 200
        devs = poll_res.json()["devices"]
        assert len(devs) == 1
        assert devs[0]["alias"] == "Frigo À Eau"
        assert devs[0]["is_on"] is True
        assert devs[0]["online"] is True

    # Update estimated_watts and location via POST /api/wemo/saved
    with patch.object(wemo_client, "status", new=AsyncMock(return_value=sample_dev)):
        save_res = api_client.post(
            "/api/wemo/saved",
            json={"host": "192.168.86.39", "estimated_watts": 90, "location_id": "maison"},
        )
        assert save_res.status_code == 200
        assert save_res.json()["device"]["power_w"] == 90.0
        assert save_res.json()["device"]["power_estimated"] is True

    # Toggle OFF
    with patch.object(wemo_client, "set_state", new=AsyncMock(return_value={**sample_dev, "is_on": False})):
        tog_res = api_client.post("/api/wemo/device/192.168.86.39/toggle", json={"on": False})
        assert tog_res.status_code == 200
        assert tog_res.json()["device"]["is_on"] is False
        assert tog_res.json()["device"]["power_w"] == 0.0

    # Delete
    del_res = api_client.delete("/api/wemo/saved/192.168.86.39")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True


@pytest.mark.asyncio
async def test_wemo_rename_soap_and_xml_escaping(monkeypatch):
    soap_calls = []

    class FakeResponse:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            return FakeResponse(
                SAMPLE_SETUP_XML.replace("Frigo À Eau", "Café &amp; Thé &lt;1&gt;")
            )

        async def post(self, url, content=b"", headers=None, **kwargs):
            body_str = content.decode("utf-8") if isinstance(content, bytes) else str(content)
            soap_calls.append((headers.get("SOAPACTION"), body_str))
            if "ChangeFriendlyName" in (headers.get("SOAPACTION") or ""):
                return FakeResponse(
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                    "<s:Body><u:ChangeFriendlyNameResponse xmlns:u=\"urn:Belkin:service:basicevent:1\">"
                    "<FriendlyName>Café &amp; Thé &lt;1&gt;</FriendlyName>"
                    "</u:ChangeFriendlyNameResponse></s:Body></s:Envelope>"
                )
            return FakeResponse(SAMPLE_GET_STATE_SOAP)

    monkeypatch.setattr(wemo_client.httpx, "AsyncClient", FakeAsyncClient)
    res = await wemo_client.rename("192.168.86.39", "Café & Thé <1>", port=49153)
    assert res["alias"] == "Café & Thé <1>"
    assert res["is_on"] is True
    rename_calls = [
        (sa, b) for sa, b in soap_calls if sa == '"urn:Belkin:service:basicevent:1#ChangeFriendlyName"'
    ]
    assert len(rename_calls) == 1
    assert "<FriendlyName>Café &amp; Thé &lt;1&gt;</FriendlyName>" in rename_calls[0][1]


@pytest.mark.asyncio
async def test_wemo_rename_validation_and_device_rejection(monkeypatch):
    assert wemo_client._validate_friendly_name("x" * 30) == "x" * 30
    assert wemo_client._validate_friendly_name("é" * 30) == "é" * 30
    with pytest.raises(wemo_client.WemoConfigError):
        await wemo_client.rename("192.168.86.39", "   ")
    with pytest.raises(wemo_client.WemoConfigError):
        await wemo_client.rename("192.168.86.39", "Bad\nName")
    with pytest.raises(wemo_client.WemoConfigError):
        await wemo_client.rename("192.168.86.39", "x" * 31)
    with pytest.raises(wemo_client.WemoConfigError):
        await wemo_client.rename("192.168.86.39", "🎄" * 16)

    attempts = 0

    class FakeResponse:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            pass

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, content=b"", headers=None, **kwargs):
            nonlocal attempts
            attempts += 1
            return FakeResponse(
                '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">'
                "<s:Body><u:ChangeFriendlyNameResponse xmlns:u=\"urn:Belkin:service:basicevent:1\">"
                "<FriendlyName>Error</FriendlyName>"
                "</u:ChangeFriendlyNameResponse></s:Body></s:Envelope>"
            )

    monkeypatch.setattr(wemo_client.httpx, "AsyncClient", FakeAsyncClient)
    with pytest.raises(wemo_client.WemoConfigError):
        await wemo_client.rename("192.168.86.39", "Test Name", port=49153)
    assert attempts == 1


def test_wemo_registry_rename(wreg):
    wreg.upsert("192.168.86.39", port=49153, alias="Old Name")
    renamed = wreg.rename("192.168.86.39", "  Nouveau Nom  ")
    assert renamed is not None
    assert renamed["alias"] == "Nouveau Nom"

    reloaded = wemo_devices.WemoRegistry()
    assert reloaded.get("192.168.86.39")["alias"] == "Nouveau Nom"

    assert wreg.rename("192.168.86.99", "Unknown") is None
    with pytest.raises(ValueError):
        wreg.rename("192.168.86.39", "   ")


def test_automation_update_wemo_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "RULES_PATH", str(tmp_path / "rules.json"))
    eng = automation.AutomationEngine()
    eng.upsert({
        "id": "rule-match",
        "name": "Match",
        "action_type": "wemo",
        "wemo_host": "192.168.86.39",
        "wemo_alias": "Old Name",
        "action": "off",
        "conditions": [{"type": "battery_percent", "operator": "<", "value": 20}],
    })
    eng.upsert({
        "id": "rule-other",
        "name": "Other",
        "action_type": "wemo",
        "wemo_host": "192.168.86.108",
        "wemo_alias": "La Veilleuse",
        "action": "on",
        "conditions": [{"type": "battery_percent", "operator": ">", "value": 80}],
    })

    count = eng.update_wemo_alias("192.168.86.39", "Frigo Cuisine")
    assert count == 1
    rules = {r["id"]: r for r in eng.list_rules()}
    assert rules["rule-match"]["wemo_alias"] == "Frigo Cuisine"
    assert rules["rule-other"]["wemo_alias"] == "La Veilleuse"


def test_wemo_rename_routes_and_sync(api_client, tmp_path, monkeypatch):
    monkeypatch.setattr(automation, "RULES_PATH", str(tmp_path / "rules.json"))
    eng = automation.AutomationEngine()
    eng.upsert({
        "id": "r-wemo-1",
        "name": "Turn off plug",
        "action_type": "wemo",
        "wemo_host": "192.168.86.39",
        "wemo_alias": "Frigo À Eau",
        "action": "off",
        "conditions": [{"type": "battery_percent", "operator": "<", "value": 15}],
    })
    monkeypatch.setattr(server.state, "automation", eng)
    edb = energy_db.EnergyDB(str(tmp_path / "energy.db"))
    monkeypatch.setattr(server.state, "energy", edb)

    sample_dev = {
        "host": "192.168.86.39",
        "port": 49153,
        "alias": "Frigo À Eau",
        "model": "F7C063 (Socket v3)",
        "type": "Plug",
        "mac": "30:23:03:F3:BF:78",
        "serial": "2299B1K010B87A",
        "firmware": "WeMo_WW_2.00.11565.PVT-OWRT-SNSV2",
        "is_on": True,
        "power_w": None,
    }
    with patch.object(wemo_client, "discover", new=AsyncMock(return_value=[sample_dev])):
        assert api_client.post("/api/wemo/poll").status_code == 200

    # 1) Online rename via /api/wemo/device/{host}/rename
    renamed_dev = {**sample_dev, "alias": "Fontaine Eau"}
    with patch.object(wemo_client, "rename", new=AsyncMock(return_value=renamed_dev)) as mock_ren:
        r = api_client.post(
            "/api/wemo/device/192.168.86.39/rename",
            json={"name": "Fontaine Eau", "sync_device": True},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["synced_to_device"] is True
        assert body["sync_warning"] is None
        assert body["device"]["alias"] == "Fontaine Eau"
        mock_ren.assert_awaited_once_with("192.168.86.39", "Fontaine Eau", port=49153)

    saved_list = api_client.get("/api/wemo/saved").json()["devices"]
    assert saved_list[0]["alias"] == "Fontaine Eau"
    assert eng.list_rules()[0]["wemo_alias"] == "Fontaine Eau"
    db_devs = {d["device_sn"]: d for d in edb.list_devices()}
    assert db_devs["wemo_302303f3bf78"]["name"] == "Fontaine Eau"

    # 2) Offline fallback -> 200 with synced_to_device=False & sync_warning
    with patch.object(
        wemo_client,
        "rename",
        new=AsyncMock(side_effect=wemo_client.WemoTransientError("timeout")),
    ):
        r_off = api_client.post(
            "/api/wemo/device/192.168.86.39/rename",
            json={"name": "Prise Hors Ligne", "sync_device": True},
        )
        assert r_off.status_code == 200
        off_body = r_off.json()
        assert off_body["synced_to_device"] is False
        assert "timeout" in (off_body["sync_warning"] or "")
        assert off_body["device"]["alias"] == "Prise Hors Ligne"
        assert eng.list_rules()[0]["wemo_alias"] == "Prise Hors Ligne"

    # 3) Empty or over-limit name rejected -> 400 without calling hardware
    r_bad = api_client.post(
        "/api/wemo/device/192.168.86.39/rename",
        json={"name": "   "},
    )
    assert r_bad.status_code == 400

    with patch.object(wemo_client, "rename", new=AsyncMock()) as mock_too_long:
        r_long = api_client.post(
            "/api/wemo/device/192.168.86.39/rename",
            json={"name": "x" * 31},
        )
        assert r_long.status_code == 400
        mock_too_long.assert_not_awaited()

    status_dev = {**sample_dev, "alias": "Fontaine Eau"}
    with patch.object(wemo_client, "status", new=AsyncMock(return_value=status_dev)), \
         patch.object(wemo_client, "rename", new=AsyncMock()) as mock_saved_too_long:
        r_saved_long = api_client.post(
            "/api/wemo/saved",
            json={"host": "192.168.86.39", "alias": "x" * 31, "location_id": "maison"},
        )
        assert r_saved_long.status_code == 400
        r_saved_long_nosync = api_client.post(
            "/api/wemo/saved",
            json={
                "host": "192.168.86.39",
                "alias": "x" * 31,
                "location_id": "maison",
                "sync_device": False,
            },
        )
        assert r_saved_long_nosync.status_code == 400
        mock_saved_too_long.assert_not_awaited()

    # 4) Settings upsert with changed alias invokes wemo_client.rename
    final_dev = {**sample_dev, "alias": "Frigo Salon"}
    with patch.object(wemo_client, "status", new=AsyncMock(return_value=status_dev)), \
         patch.object(wemo_client, "rename", new=AsyncMock(return_value=final_dev)) as mock_saved_ren:
        r_saved = api_client.post(
            "/api/wemo/saved",
            json={"host": "192.168.86.39", "alias": "Frigo Salon", "location_id": "maison"},
        )
        assert r_saved.status_code == 200
        s_body = r_saved.json()
        assert s_body["synced_to_device"] is True
        assert s_body["device"]["alias"] == "Frigo Salon"
        mock_saved_ren.assert_awaited_once_with("192.168.86.39", "Frigo Salon", port=49153)
        assert eng.list_rules()[0]["wemo_alias"] == "Frigo Salon"
