"""v10.08: session cookie kept by the client (MyHeat Pro), probe reads data,
no deprecated Home Assistant API (HA 2026.11 warns, 2027.5/2027.11 remove it)."""

import logging
from types import SimpleNamespace

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.water_heater import WaterHeaterEntity

from custom_components.myheat import climate as climate_mod
from custom_components.myheat import config_flow
from custom_components.myheat import water_heater as water_heater_mod
from custom_components.myheat.const import (
    CONF_LOCAL_HOST,
    CONF_LOCAL_LOGIN,
    CONF_LOCAL_ONLY,
    CONF_LOCAL_PASSWORD,
)
from custom_components.myheat.local_api import SESSION_COOKIE, MhLocalApiClient
from tests.test_myheat import (
    BASE,
    CLOUD,
    CLOUD_INFO,
    HOST,
    JSON,
    LOCAL_OBJ,
    LOCAL_STATE,
    hybrid_data,
    local_data,
    mock_local,
    setup,
    states_by_name,
)


# --- 1. the session cookie (MyHeat Pro answers 403 without it) ------------------

class _Resp:
    def __init__(self, status, body=None, cookie=None):
        self.status = status
        self.headers = {"Content-Type": "text/json"}
        self._body = body
        self.cookies = {SESSION_COOKIE: SimpleNamespace(value=cookie)} if cookie else {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._body

    async def text(self):
        return ""


class ProController:
    """Like MyHeat Pro: every data request needs the cookie from the last login.

    `rotate` = the controller hands out a new cookie with the next data answer;
    `expire()` = it forgets the session, as after its own restart.
    """

    def __init__(self, rotate=False):
        self.logins = 0
        self.valid = None
        self.rotate = rotate
        self.sent = []          # (path, Cookie header) for every data request

    def expire(self):
        self.valid = None

    def post(self, url, json=None, timeout=None, headers=None):
        path = url.rsplit("/", 1)[-1]
        if path == "login":
            self.logins += 1
            self.valid = f"sid{self.logins}"
            return _Resp(200, {"status": True}, cookie=self.valid)
        cookie = (headers or {}).get("Cookie")
        self.sent.append((path, cookie))
        if cookie != f"{SESSION_COOKIE}={self.valid}" or self.valid is None:
            return _Resp(403)
        new = None
        if self.rotate:
            new = self.valid = self.valid + "x"
        return _Resp(200, {"ok": path}, cookie=new)


def pro_client(controller):
    return MhLocalApiClient(host=HOST, login="myheat", password="myheat", session=controller)


async def test_cookie_from_login_is_sent():
    controller = ProController()
    client = pro_client(controller)
    assert await client.async_get_state() == {"ok": "getState"}
    assert await client.async_get_obj_state() == {"ok": "getObjState"}
    assert controller.sent == [
        ("getState", f"{SESSION_COOKIE}=sid1"),
        ("getObjState", f"{SESSION_COOKIE}=sid1"),
    ]
    assert controller.logins == 1


async def test_new_cookie_after_relogin():
    controller = ProController()
    client = pro_client(controller)
    await client.async_get_state()
    controller.expire()                         # e.g. the controller restarted
    assert await client.async_get_state() == {"ok": "getState"}
    assert controller.logins == 2
    assert controller.sent[-1] == ("getState", f"{SESSION_COOKIE}=sid2")


async def test_rotated_cookie_is_followed():
    controller = ProController(rotate=True)
    client = pro_client(controller)
    await client.async_get_state()
    await client.async_get_state()
    assert controller.sent == [
        ("getState", f"{SESSION_COOKIE}=sid1"),
        ("getState", f"{SESSION_COOKIE}=sid1x"),
    ]
    assert controller.logins == 1


async def test_no_cookie_no_header():
    """Controllers without a session cookie (like the one this was built on)."""
    sent = []

    class Plain(ProController):
        def post(self, url, json=None, timeout=None, headers=None):
            if url.endswith("login"):
                return _Resp(200, {"status": True})
            sent.append(headers)
            return _Resp(200, {"ok": True})

    client = pro_client(Plain())
    await client.async_get_state()
    assert sent == [None]


async def test_cookie_reaches_the_controller_by_ip(hass, aioclient_mock):
    """With an IP address HA's shared cookie jar drops the cookie; the client sends it itself."""
    aioclient_mock.post(f"{BASE}/api/login", json={"status": True}, headers=JSON,
                        cookies={SESSION_COOKIE: "abc"})
    aioclient_mock.post(f"{BASE}/api/getState", json=LOCAL_STATE, headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getObjState", json=LOCAL_OBJ, headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getSensors", json=[], headers=JSON)
    await setup(hass, local_data())
    data_calls = [c for c in aioclient_mock.mock_calls if "/api/get" in str(c[1])]
    assert data_calls
    assert {(c[3] or {}).get("Cookie") for c in data_calls} == {f"{SESSION_COOKIE}=abc"}
    assert states_by_name(hass)[f"MyHeat ({HOST}) Источник данных"].state == "local"


# --- 2. saving settings checks that data comes, not only the login ------------

def pro_like_mock(aioclient_mock):
    """Login accepted, every data request refused — what MyHeat Pro did."""
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASE}/api/login", json={"status": True}, headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getState", status=403)


async def test_options_flow_reports_no_data(hass, aioclient_mock):
    mock_local(aioclient_mock)
    entry = await setup(hass, local_data())
    form = await hass.config_entries.options.async_init(entry.entry_id)
    pro_like_mock(aioclient_mock)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {CONF_LOCAL_ONLY: True, CONF_LOCAL_HOST: HOST,
         CONF_LOCAL_LOGIN: "myheat", CONF_LOCAL_PASSWORD: "myheat"},
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "local_no_data"}


async def test_options_flow_wrong_password_is_still_cannot_connect(hass, aioclient_mock):
    mock_local(aioclient_mock)
    entry = await setup(hass, local_data())
    form = await hass.config_entries.options.async_init(entry.entry_id)
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASE}/api/login", json={"status": False}, headers=JSON)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {CONF_LOCAL_ONLY: True, CONF_LOCAL_HOST: HOST,
         CONF_LOCAL_LOGIN: "myheat", CONF_LOCAL_PASSWORD: "wrong"},
    )
    assert result["errors"] == {"base": "cannot_connect_local"}


async def test_config_flow_reports_no_data(hass, aioclient_mock):
    pro_like_mock(aioclient_mock)
    result = await hass.config_entries.flow.async_init(
        "myheat", context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_LOCAL_ONLY: True}
    )
    assert result["step_id"] == "local"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_LOCAL_HOST: HOST, CONF_LOCAL_LOGIN: "myheat", CONF_LOCAL_PASSWORD: "myheat"},
    )
    assert result["type"] == "form"
    assert result["errors"] == {"base": "local_no_data"}


def test_error_texts_exist():
    import json
    from pathlib import Path

    base = Path(config_flow.__file__).parent
    for name in ("strings.json", "translations/ru.json", "translations/en.json"):
        texts = json.loads((base / name).read_text(encoding="utf-8"))
        for section in ("config", "options"):
            assert texts[section]["error"]["local_no_data"], (name, section)


# --- 3. no deprecated Home Assistant API --------------------------------------

def deprecation_warnings(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records
        if r.levelno >= logging.WARNING
        and "deprecated" in r.getMessage()
        and ("myheat" in r.getMessage() or r.name.startswith("custom_components.myheat"))
    ]


async def test_no_deprecated_api_in_use(hass, aioclient_mock, caplog):
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    entry = await setup(hass, hybrid_data())
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    st = states_by_name(hass)
    room = next(s for s in hass.states.async_all("climate") if "помещения" in s.attributes["friendly_name"])
    assert room.attributes["current_temperature"] == 22.5     # cloud fixture
    assert room.attributes["temperature"] == 22.5
    dhw = hass.states.async_all("water_heater")[0]
    assert dhw.attributes["temperature"] == 50
    assert st["myheat Источник данных"].state == "cloud"
    assert deprecation_warnings(caplog) == []


def test_matching_temperature_members():
    """The new native_* members where HA has them, the old ones otherwise.

    Checked on the classes: the "provides the deprecated _attr_temperature_unit"
    warning is logged once, at import, which may happen before this test.
    """
    for module, base, cls in (
        (climate_mod, ClimateEntity, climate_mod.MhEnvClimate),
        (water_heater_mod, WaterHeaterEntity, water_heater_mod.MhEnvWaterHeater),
    ):
        native = hasattr(base, "native_target_temperature")
        assert module._NATIVE is native
        own = vars(cls)
        if native:
            assert "_attr_native_temperature_unit" in own
            assert "_attr_temperature_unit" not in own
        else:
            assert "_attr_temperature_unit" in own


def test_no_connection_class_constant():
    assert "CONNECTION_CLASS" not in vars(config_flow.MhFlowHandler)
    assert "CONN_CLASS_CLOUD_POLL" not in vars(config_flow)

