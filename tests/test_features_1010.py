"""v10.10: controllers that refuse /api/login, checking that a command was
applied, lasting problems in Repairs, curve temperature and advice, gas per
degree-day, discrete inputs."""

from datetime import datetime, timedelta, timezone
import copy
import hashlib
import re
from types import SimpleNamespace

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    mock_restore_cache_with_extra_data,
)

from custom_components.myheat import api as api_mod
from custom_components.myheat import coordinator as coordinator_mod
from custom_components.myheat import curves as curves_mod
from custom_components.myheat import inputs as inputs_mod
from custom_components.myheat import issues as issues_mod
from custom_components.myheat import local_api as local_api_mod
from custom_components.myheat import writes as writes_mod
from custom_components.myheat.const import (
    CONF_GAS_RATE,
    CONF_LOCAL_ENABLED,
    CONF_LOCAL_HOST,
    CONF_LOCAL_LOGIN,
    CONF_LOCAL_ONLY,
    CONF_LOCAL_PASSWORD,
    CONF_ROOM_TARGET,
    DOMAIN,
)
from custom_components.myheat.diagnostics import async_get_config_entry_diagnostics
from custom_components.myheat.local_api import (
    LocalApiError,
    LocalAuthError,
    MhLocalApiClient,
    curve_points,
    discrete_inputs,
)
from tests.test_features_1009 import (
    cloud_only,
    mock_obj,
    real_obj,
    select,
    setup_with,
)
from tests.test_myheat import (
    BASE,
    CLOUD,
    CLOUD_INFO,
    HOST,
    JSON,
    LOCAL_STATE,
    hybrid_data,
    local_data,
    states_by_name,
)

S = -16777216


# --- 1. controllers that answer 401 to /api/login ---------------------------------

class Controller:
    """A real HTTP server like the MyHeat Smart from the bug report.

    login: "digest" = 401 with a challenge, right credentials get in;
           "closed" = 401 with a challenge whatever is sent;
           "broken" = a challenge without a nonce (nobody can answer it).
    data_open: the data requests need no login at all.
    """

    REALM, NONCE = "asyncesp", "abcdef0123456789"

    def __init__(self, login="closed", data_open=True, password="secret"):
        self.login, self.data_open, self.password = login, data_open, password
        self.logins = self.reads = 0
        app = web.Application()
        app.router.add_post("/api/login", self.on_login)
        app.router.add_post("/api/getState", self.on_data)
        app.router.add_post("/api/getObjState", self.on_data)
        self.server = TestServer(app)

    def _challenge(self):
        nonce = "" if self.login == "broken" else f', nonce="{self.NONCE}"'
        return web.Response(status=401, headers={
            "WWW-Authenticate": f'Digest realm="{self.REALM}", qop="auth"{nonce}'})

    def _allowed(self, request):
        header = request.headers.get("Authorization", "")
        if self.login != "digest" or not header.startswith("Digest "):
            return False
        f = dict(re.findall(r'(\w+)="?([^",]+)"?', header))

        def md5(text):
            return hashlib.md5(text.encode()).hexdigest()
        ha1 = md5(f"{f['username']}:{self.REALM}:{self.password}")
        ha2 = md5(f"POST:{request.path}")
        return f["response"] == md5(
            f"{ha1}:{self.NONCE}:{f['nc']}:{f['cnonce']}:{f['qop']}:{ha2}")

    async def on_login(self, request):
        self.logins += 1
        return web.json_response({"status": True}) if self._allowed(request) else self._challenge()

    async def on_data(self, request):
        self.reads += 1
        if not self.data_open and not self._allowed(request):
            return self._challenge()
        return web.json_response({"ok": request.path})


async def _run(controller, password="secret"):
    await controller.server.start_server()
    session = aiohttp.ClientSession()
    client = MhLocalApiClient(host=f"127.0.0.1:{controller.server.port}", login="myheat",
                              password=password, session=session, timeout=5)

    async def close():
        await session.close()
        await controller.server.close()
    return client, close


async def test_login_refused_but_data_is_open(socket_enabled):
    controller = Controller("closed")
    client, close = await _run(controller)
    try:
        assert await client.async_get_state() == {"ok": "/api/getState"}
        assert await client.async_get_obj_state() == {"ok": "/api/getObjState"}
        assert client.login_accepted is False
        assert client.auth_failed_since is None
        before = controller.logins
        await client.async_get_state()
        assert controller.logins == before                 # not asked again every poll
    finally:
        await close()


async def test_digest_login_with_the_same_password(socket_enabled):
    controller = Controller("digest", data_open=False)
    client, close = await _run(controller)
    try:
        assert await client.async_get_state() == {"ok": "/api/getState"}
        assert await client.async_get_obj_state() == {"ok": "/api/getObjState"}
        assert client.login_accepted is True
    finally:
        await close()


async def test_broken_challenge_goes_on_without_login(socket_enabled):
    client, close = await _run(Controller("broken"))
    try:
        assert await client.async_get_state() == {"ok": "/api/getState"}
        assert client.login_accepted is False
    finally:
        await close()


async def test_wrong_password_with_closed_data_is_an_auth_error(socket_enabled):
    client, close = await _run(Controller("digest", data_open=False), password="wrong")
    try:
        with pytest.raises(LocalAuthError):
            await client.async_get_state()
        assert client.auth_failed_since is not None
        with pytest.raises(LocalAuthError):
            await client.async_get_state()
    finally:
        await close()


async def test_setup_wizard_accepts_a_controller_without_login(hass, aioclient_mock):
    aioclient_mock.post(f"{BASE}/api/login", status=401)
    aioclient_mock.post(f"{BASE}/api/getState", json=LOCAL_STATE, headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getObjState", json=real_obj(), headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getSensors", json=[], headers=JSON)
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_LOCAL_ONLY: True})
    local = {CONF_LOCAL_HOST: HOST, CONF_LOCAL_LOGIN: "myheat", CONF_LOCAL_PASSWORD: "x"}
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], local)
    assert flow["type"] == "create_entry"
    await hass.async_block_till_done()
    assert states_by_name(hass)[f"MyHeat ({HOST}) Источник данных"].state == "local"


async def test_setup_wizard_blames_the_password_when_data_is_closed(hass, aioclient_mock):
    aioclient_mock.post(f"{BASE}/api/login", status=401)
    aioclient_mock.post(f"{BASE}/api/getState", status=401)
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_LOCAL_ONLY: True})
    local = {CONF_LOCAL_HOST: HOST, CONF_LOCAL_LOGIN: "myheat", CONF_LOCAL_PASSWORD: "x"}
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], local)
    assert flow["errors"] == {"base": "cannot_connect_local"}


# --- 2. was the command applied? ----------------------------------------------------

class Clock:
    """time.monotonic() of our own modules; HA's clock is left alone."""

    def __init__(self, monkeypatch, *modules):
        self.t = 100_000.0
        for module in modules:
            monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: self.t))


@pytest.fixture
def write_check(hass):
    burner = SimpleNamespace(last_obj=None, last_obj_at=0.0)
    entry = SimpleNamespace(entry_id="e1", data={"name": "myheat"})
    return writes_mod.MhWriteCheck(hass, entry, burner), burner


def notifications(hass):
    return hass.data.get("persistent_notification", {})


def _poll(check, burner, obj, at):
    burner.last_obj, burner.last_obj_at = obj, at
    check.check()


async def test_command_not_applied_is_reported(hass, write_check, monkeypatch, caplog):
    check, burner = write_check
    clock = Clock(monkeypatch, writes_mod)
    check.expect(api_mod.WRITE_CURVE, 46, 2, True)
    _poll(check, burner, real_obj(), clock.t - 1)      # read before the command
    _poll(check, burner, real_obj(), clock.t + 100)    # still on its way
    assert not notifications(hass)
    _poll(check, burner, real_obj(), clock.t + 181)
    (note,) = notifications(hass).values()
    assert note["title"] == "myheat: команда не применилась"
    assert "Контур отопления: отправлено «Кривая № 2», а на контроллере «Кривая № 3»" in note["message"]
    assert "has not applied" in caplog.text
    _poll(check, burner, real_obj(), clock.t + 400)    # said once
    assert len(notifications(hass)) == 1

    # the repeated command works: the message goes away
    clock.t += 500
    check.expect(api_mod.WRITE_CURVE, 46, 2, True)
    done = real_obj()
    next(e for e in done["envs"] if e["i"] == 46)["s"]["p3022"] = "2"
    _poll(check, burner, done, clock.t + 5)
    assert not notifications(hass)


@pytest.mark.parametrize(("kind", "obj_id", "value", "change", "applied"), [
    (api_mod.WRITE_GOAL, 48, 22.5, {}, True),
    (api_mod.WRITE_GOAL, 48, 22.3, {}, True),                     # half degrees
    (api_mod.WRITE_GOAL, 48, 23.0, {}, False),
    (api_mod.WRITE_GOAL, 48, None, {}, False),
    (api_mod.WRITE_GOAL, 48, None, {48: {"p3008": str(S)}}, True),
    (api_mod.WRITE_GOAL, 46, None, {}, False),                    # still on a curve
    (api_mod.WRITE_GOAL, 46, 40, {}, False),
    (api_mod.WRITE_CURVE, 46, 3, {}, True),
    (api_mod.WRITE_CURVE, 46, 0, {}, False),
    (api_mod.WRITE_ENG, 71, -1, {}, True),
    (api_mod.WRITE_ENG, 71, 1, {}, False),
    (api_mod.WRITE_MODE, 0, (None, 1), {}, True),
    (api_mod.WRITE_MODE, 0, (2, None), {}, False),
    (api_mod.WRITE_MODE, 0, (0, None), {}, False),
])
async def test_what_counts_as_applied(
    hass, write_check, monkeypatch, kind, obj_id, value, change, applied
):
    check, burner = write_check
    clock = Clock(monkeypatch, writes_mod)
    obj = real_obj()
    for env in obj["envs"]:
        env["s"].update(change.get(env["i"], {}))
    check.expect(kind, obj_id, value, True)
    _poll(check, burner, obj, clock.t + 200)
    assert bool(notifications(hass)) is not applied
    assert not check._pending


async def test_no_false_report(hass, write_check, monkeypatch):
    check, burner = write_check
    clock = Clock(monkeypatch, writes_mod)
    # a mode replaces the goals sent before it
    check.expect(api_mod.WRITE_GOAL, 48, 25, True)
    check.expect(api_mod.WRITE_MODE, 0, (None, 1), True)
    assert list(check._pending) == [("mode", 0)]
    # turning a zone off resets the mode
    check.expect(api_mod.WRITE_GOAL, 48, None, False)
    assert list(check._pending) == [("env", 48)]
    # the controller was silent for a long time: nothing can be said
    _poll(check, burner, real_obj(), clock.t + 1000)
    # an object the controller does not have, equipment without a known mode
    check.expect(api_mod.WRITE_GOAL, 777, 20, True)
    check.expect(api_mod.WRITE_ENG, 71, 1, True)
    obj = real_obj()
    obj["engs"][0]["s"] = {}
    _poll(check, burner, obj, clock.t + 200)
    assert not check._pending and not notifications(hass)


async def test_commands_reach_the_check(hass, aioclient_mock, monkeypatch):
    """Select → cloud accepts → the controller keeps the old curve → message."""
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    entry = await setup_with(hass, hybrid_data())
    burner = entry.runtime_data.burner
    await select(hass, "select.myheat_kontur_otopleniia_krivaia_otopleniia", "Кривая № 1")
    assert not notifications(hass)
    burner.last_obj_at += 200
    burner.async_update_listeners()
    (note,) = notifications(hass).values()
    assert "отправлено «Кривая № 1»" in note["message"]
    # another controller of the account cannot be checked here
    api = entry.runtime_data.api
    seen = []
    api.on_write = lambda *args: seen.append(args)
    await api.async_set_env_goal(obj_id=48, goal=20, device_id=99)
    assert seen == []
    await api.async_set_env_goal(obj_id=48, goal=20, device_id=12, change_mode=True)
    assert seen == [("goal", 48, 20, True)]


# --- 3. Repairs -----------------------------------------------------------------------

def open_issues(hass):
    return {i.translation_key: i for i in ir.async_get(hass).issues.values()
            if i.domain == DOMAIN and i.active}


async def test_silent_cloud_becomes_an_issue(hass, aioclient_mock, monkeypatch):
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    entry = await setup_with(hass, hybrid_data())
    coordinator = entry.runtime_data
    clock = Clock(monkeypatch, issues_mod)

    aioclient_mock.clear_requests()
    aioclient_mock.post(CLOUD, status=500, text="boom")
    mock_obj(aioclient_mock, real_obj())
    await coordinator.async_refresh()
    clock.t += 3000
    await coordinator.async_refresh()
    assert not open_issues(hass)                       # an ordinary outage
    clock.t += 700
    await coordinator.async_refresh()
    issue = open_issues(hass)["cloud_unreachable"]
    assert issue.translation_placeholders["name"] == "myheat"
    assert re.fullmatch(r"\d\d\.\d\d \d\d:\d\d", issue.translation_placeholders["since"])

    # it answers now, but has no data: the same outage goes on under another name
    stale = copy.deepcopy(CLOUD_INFO)
    stale["data"]["dataActual"] = False
    aioclient_mock.clear_requests()
    mock_obj(aioclient_mock, real_obj(), cloud=stale)
    await coordinator.async_refresh()
    assert set(open_issues(hass)) == {"cloud_no_data"}

    aioclient_mock.clear_requests()
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    await coordinator.async_refresh()
    assert not open_issues(hass)


async def test_cloud_only_issue_while_every_poll_fails(hass, aioclient_mock, monkeypatch):
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    entry = await setup_with(hass, cloud_only())
    clock = Clock(monkeypatch, issues_mod)
    aioclient_mock.clear_requests()
    aioclient_mock.post(CLOUD, status=500, text="boom")
    for _ in range(3):
        await entry.runtime_data.async_refresh()
        clock.t += 2000
    assert set(open_issues(hass)) == {"cloud_unreachable"}
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not open_issues(hass)


async def test_refused_key_is_not_a_silent_cloud(hass, aioclient_mock, monkeypatch):
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    entry = await setup_with(hass, hybrid_data())
    clock = Clock(monkeypatch, issues_mod)
    aioclient_mock.clear_requests()
    mock_obj(aioclient_mock, real_obj(), cloud={"err": 1})
    for _ in range(3):
        await entry.runtime_data.async_refresh()
        clock.t += 5000
    assert not open_issues(hass)


async def test_refused_local_login_and_sim_issue(hass, aioclient_mock, monkeypatch):
    low = real_obj()
    low["deviceFlags"] = 0x10
    mock_obj(aioclient_mock, low, cloud=CLOUD_INFO)
    entry = await setup_with(hass, hybrid_data())
    coordinator = entry.runtime_data
    await coordinator.async_refresh()
    issue = open_issues(hass)["sim_balance_low"]
    assert issue.translation_placeholders["balance"] == "-1.61"

    clock = Clock(monkeypatch, issues_mod, local_api_mod)
    aioclient_mock.clear_requests()
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    aioclient_mock.post(f"{BASE}/api/login", json={"status": False}, headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getObjState", status=403)
    await coordinator.burner.async_refresh()
    await coordinator.async_refresh()
    assert "local_login_refused" not in open_issues(hass)
    clock.t += 700
    await coordinator.burner.async_refresh()
    await coordinator.async_refresh()
    assert "local_login_refused" in open_issues(hass)

    aioclient_mock.clear_requests()
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    await coordinator.burner.async_refresh()
    await coordinator.async_refresh()
    assert not open_issues(hass)


def test_issue_texts_exist_in_every_language():
    import json
    from pathlib import Path
    folder = Path(issues_mod.__file__).parent
    keys = {issues_mod.CLOUD_DOWN, issues_mod.CLOUD_NO_DATA,
            issues_mod.LOGIN_REFUSED, issues_mod.SIM_LOW}
    for name in ("strings.json", "translations/ru.json", "translations/en.json"):
        data = json.loads((folder / name).read_text(encoding="utf-8"))
        assert set(data["issues"]) == keys, name
        states = data["entity"]["sensor"]["curve_advice"]["state"]
        assert set(states) == {"raise", "lower", "ok", "collecting", "no_curve",
                               "no_target"}, name
        init = data["options"]["step"]["init"]
        assert CONF_ROOM_TARGET in init["data"] and CONF_ROOM_TARGET in init["data_description"]


# --- 4. temperature by curve --------------------------------------------------------------

def test_curve_points_and_interpolation():
    # numbers of a real controller (curve 2), out of order and with rubbish
    points = curve_points([0, 38, -30, 53, 2, 37, 12, 30, S, 5, None, 1, "x", 2, 7])
    assert points == [[-30, 53], [0, 38], [2, 37], [12, 30]]
    assert curves_mod.curve_temp(points, -40) == 53
    assert curves_mod.curve_temp(points, 20) == 30
    assert curves_mod.curve_temp(points, 1) == 37.5
    assert curves_mod.curve_temp(points, 7) == 33.5
    assert curves_mod.curve_temp(points, None) is None
    assert curves_mod.curve_temp([], 1) is None
    assert curve_points(None) == [] and curve_points("abc") == []


def test_neighbour_curve_is_by_heat_not_by_number():
    curves = {1: ("А", [[-30, 60], [20, 20]]), 2: ("Б", [[-30, 50], [20, 20]]),
              3: ("В", [[-30, 40], [20, 20]]), 4: ("Г", [])}
    pick = curves_mod.neighbour_curve
    assert pick(curves, 2, -10, warmer=True) == "А"
    assert pick(curves, 2, -10, warmer=False) == "В"
    assert pick(curves, 1, -10, warmer=True) is None
    assert pick(curves, 4, -10, warmer=True) is None


CURVE = "sensor.myheat_kontur_otopleniia_temperatura_po_krivoi"
ADVICE = "sensor.myheat_kontur_otopleniia_sovet_po_krivoi"


async def test_curve_temperature_sensor(hass, aioclient_mock, monkeypatch):
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)          # +10.8 outside
    entry = await setup_with(hass, hybrid_data())
    st = hass.states.get(CURVE)
    # curve 3: 53 at -30, 20 at +20
    assert float(st.state) == round(53 - 33 * 40.8 / 50, 1)
    assert st.attributes["кривая"] == "Кривая № 3"
    assert st.attributes["на_улице"] == 10.8
    assert st.attributes["точки"] == [[-30, 53], [20, 20]]
    assert set(st.attributes["по_кривым"]) == {f"Кривая № {i}" for i in (1, 2, 3)}

    # the cloud is gone: the last weather is good for three hours, not longer
    aioclient_mock.clear_requests()
    aioclient_mock.post(CLOUD, status=500, text="boom")
    mock_obj(aioclient_mock, real_obj())
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.active_source == "local"
    assert hass.states.get(CURVE).state == st.state
    entry.runtime_data._outdoor_at -= coordinator_mod.OUTDOOR_KEEP_SECONDS + 1
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CURVE).state == "unknown"


async def test_curve_sensors_appear_when_the_controller_answers(hass, aioclient_mock):
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    aioclient_mock.post(f"{BASE}/api/login", status=500)
    entry = await setup_with(hass, hybrid_data())
    assert hass.states.get(CURVE) is None
    aioclient_mock.clear_requests()
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    entry.runtime_data.mark_local_stale()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(CURVE) is not None and hass.states.get(ADVICE) is not None


async def test_no_curve_sensors_without_the_local_api(hass, aioclient_mock):
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    await setup_with(hass, cloud_only())
    assert hass.states.get(CURVE) is None and hass.states.get(ADVICE) is None


# --- 5. curve advice ---------------------------------------------------------------------

class Wall:
    """Wall clock of curves.py."""

    def __init__(self, monkeypatch, start=datetime(2026, 12, 1, tzinfo=timezone.utc)):
        self.now = start
        monkeypatch.setattr(curves_mod, "dt_util", SimpleNamespace(
            utcnow=lambda: self.now, now=lambda: dt_util.as_local(self.now),
            as_local=dt_util.as_local, utc_from_timestamp=dt_util.utc_from_timestamp,
            start_of_local_day=dt_util.start_of_local_day,
        ))

    def tick(self, **kw):
        self.now += timedelta(**kw)


class FakeMain:
    """The parts of the coordinator the curve sensors read."""

    def __init__(self, room=20.0, target=None, curve=2, outdoor=-5.0):
        self.last_update_success = True
        self.outdoor_temp = outdoor
        self.local = {"env_curves": {46: curve}, "curves": [
            {"i": i, "n": f"Кривая № {i}", "d": [[-30, 45 + 4 * i], [10, 28 + 4 * i]]}
            for i in (1, 2, 3)]}
        self.room = {"id": 48, "type": "room_temperature", "name": "Дом",
                     "value": room, "target": target}
        self.data = {"dataActual": True, "envs": [
            self.room, {"id": 46, "type": "circuit_temperature", "name": "Контур"}]}

    def freshest_local(self):
        return self.local, 1.0


def advice_sensor(main, **data):
    entry = SimpleNamespace(data={"name": "myheat", "device_key": "12", **data}, entry_id="e1")
    return curves_mod.MhCurveAdviceSensor(main, entry, main.data["envs"][1])


def run_hours(sensor, wall, hours):
    for _ in range(hours * 2):
        sensor._sample()
        wall.tick(minutes=30)


@pytest.mark.parametrize(("room", "advice", "suggested"), [
    (20.0, "raise", "Кривая № 3"), (21.4, "ok", None), (22.6, "ok", None),
    (23.4, "lower", "Кривая № 1"),
])
async def test_curve_advice(monkeypatch, room, advice, suggested):
    wall = Wall(monkeypatch)
    sensor = advice_sensor(FakeMain(room=room), **{CONF_ROOM_TARGET: 22.0})
    assert sensor.native_value == "collecting"
    run_hours(sensor, wall, 19)
    assert sensor.native_value == "collecting"
    run_hours(sensor, wall, 3)
    assert sensor.native_value == advice
    attrs = sensor.extra_state_attributes
    assert attrs["советуемая_кривая"] == suggested
    assert attrs["отклонение_за_сутки"] == round(room - 22, 1)


async def test_advice_waits_after_a_curve_change(monkeypatch):
    wall = Wall(monkeypatch)
    main = FakeMain(room=20.0)
    sensor = advice_sensor(main, **{CONF_ROOM_TARGET: 22.0})
    run_hours(sensor, wall, 24)
    assert sensor.native_value == "raise"
    main.local["env_curves"][46] = 3
    sensor._sample()
    assert sensor.native_value == "collecting"
    assert sensor.extra_state_attributes["дом_привыкает_до"]
    run_hours(sensor, wall, 12)
    assert sensor.extra_state_attributes["собрано_часов"] == 0     # not counted
    main.room["value"] = 22.0
    run_hours(sensor, wall, 21)
    assert sensor.native_value == "ok"


async def test_advice_target_and_conditions(monkeypatch):
    wall = Wall(monkeypatch)
    main = FakeMain(room=20.0)
    sensor = advice_sensor(main)
    run_hours(sensor, wall, 24)
    assert sensor.native_value == "no_target"                      # nothing to compare with
    main.room["target"] = 22.0                                     # the thermostat's goal
    run_hours(sensor, wall, 24)
    assert sensor.native_value == "raise"
    main.local["env_curves"][46] = None
    assert sensor.native_value == "no_curve"
    main.local = {}
    assert sensor.native_value is None                             # controller not heard yet
    # a warm day says nothing about the curve
    warm = advice_sensor(FakeMain(room=26.0, outdoor=18.0), **{CONF_ROOM_TARGET: 22.0})
    run_hours(warm, wall, 24)
    assert warm.native_value == "collecting"
    # neither does stale data
    stale = FakeMain(room=20.0)
    stale.data["dataActual"] = False
    sensor = advice_sensor(stale, **{CONF_ROOM_TARGET: 22.0})
    run_hours(sensor, wall, 24)
    assert sensor.native_value == "collecting"


@pytest.mark.parametrize(("setting", "expected"), [(22.0, "raise"), (20.0, "collecting")])
async def test_advice_survives_a_restart(hass, aioclient_mock, setting, expected):
    hour = int(dt_util.utcnow().timestamp() // 3600)
    mock_restore_cache_with_extra_data(hass, [(State(ADVICE, "raise"), {
        "curve": 3, "setting": 22.0, "settle_until": 0,
        "hours": [[hour - i, 2, -4.0, 2, -10.0] for i in range(1, 23)],
    })])
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    await setup_with(hass, {**hybrid_data(), CONF_ROOM_TARGET: setting})
    # another wanted temperature: the old errors no longer mean anything
    assert hass.states.get(ADVICE).state == expected


async def test_room_target_in_the_options(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    entry = await setup_with(hass, hybrid_data())
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    values = {CONF_LOCAL_ENABLED: True, CONF_LOCAL_HOST: HOST, CONF_LOCAL_LOGIN: "myheat",
              CONF_LOCAL_PASSWORD: "myheat", CONF_ROOM_TARGET: 21.5}
    flow = await hass.config_entries.options.async_configure(flow["flow_id"], values)
    assert flow["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.data[CONF_ROOM_TARGET] == 21.5
    assert hass.states.get(ADVICE).attributes["желаемая_температура"] == 21.5


# --- 6. gas per degree-day ------------------------------------------------------------------

def gas_sensor(main):
    entry = SimpleNamespace(data={"name": "myheat"}, entry_id="e1")
    burner = SimpleNamespace(data={})
    return curves_mod.MhGasPerDegreeDaySensor(burner, entry, {"id": 45, "name": "Котел"}, "12", main)


def burn(sensor, wall, hours, gas_per_hour):
    for _ in range(hours * 4):
        sensor._sample({"step_seconds": 900, "gas_ch_m3": gas_per_hour / 4})
        wall.tick(minutes=15)


async def test_gas_per_degree_day(monkeypatch):
    wall = Wall(monkeypatch)
    main = FakeMain(curve=2, outdoor=-2.0)                 # 20 degree-days a day
    sensor = gas_sensor(main)
    burn(sensor, wall, 12, 1.0)
    assert sensor.native_value is None                     # half a day says little
    burn(sensor, wall, 12, 1.0)
    assert sensor.native_value == pytest.approx(24 / 20, abs=0.03)
    main.local["env_curves"][46] = 3
    main.outdoor_temp = -12.0                              # colder: more gas, same ratio
    burn(sensor, wall, 48, 1.5)
    by_curve = sensor.extra_state_attributes["по_кривым"]
    assert by_curve["Кривая № 2"] == {
        "м3_на_градусо_сутки": 1.2, "градусо_сутки": 20.0, "газ_м3": 24.0}
    assert by_curve["Кривая № 3"] == {
        "м3_на_градусо_сутки": 1.2, "градусо_сутки": 60.0, "газ_м3": 72.0}

    # gaps and unknown weather count neither gas nor degree-days
    before = copy.deepcopy(sensor._days)
    sensor._sample({"step_seconds": 0, "gas_ch_m3": 5})
    main.outdoor_temp = None
    sensor._sample({"step_seconds": 900, "gas_ch_m3": 5})
    assert sensor._days == before
    # too warm to tell anything
    main.outdoor_temp = 18.0
    burn(sensor, wall, 24, 0.0)
    assert sensor.native_value is None
    # old days are dropped
    wall.tick(days=curves_mod.KEEP_DAYS + 5)
    main.outdoor_temp = 0.0
    burn(sensor, wall, 1, 1.0)
    assert len(sensor._days) == 1


async def test_gas_sensor_counts_each_sample_once_and_restores(hass, aioclient_mock):
    name = "sensor.myheat_kotel_gaz_na_graduso_sutki"
    day = dt_util.now().date().isoformat()
    hour = int(dt_util.utcnow().timestamp() // 3600)
    mock_restore_cache_with_extra_data(hass, [(State(name, "1.5"), {
        "hours": [[hour - i, 1.0, 0.8, 3600] for i in range(1, 23)],
        "days": [[day, 3, 30.0, 20.0], [day, 0, 5.0, 4.0]],
    })])
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    entry = await setup_with(hass, {**hybrid_data(), CONF_GAS_RATE: 1.8})
    st = hass.states.get(name)
    assert float(st.state) == 1.25
    assert st.attributes["по_кривым"]["Кривая № 3"]["м3_на_градусо_сутки"] == 1.5
    assert st.attributes["по_кривым"]["Без кривой"]["газ_м3"] == 5.0
    burner = entry.runtime_data.burner
    entity = hass.data["entity_components"]["sensor"].get_entity(name)
    burner.data = {**burner.data, "seq": 99, "step_seconds": 15, "gas_ch_m3": 0.5}
    burner.async_update_listeners()
    burner.async_update_listeners()                        # a missed poll repeats the data
    assert entity._days[(day, 3)][0] == 30.5


async def test_no_gas_sensor_when_gas_is_not_configured(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    await setup_with(hass, hybrid_data())
    assert hass.states.get("sensor.myheat_kotel_gaz_na_graduso_sutki") is None


# --- 7. discrete inputs --------------------------------------------------------------------

SENSORS = [
    {"id": 21, "type": 205, "name": "DIO1", "hwId": "", "value": 0},
    {"id": 22, "type": 205, "name": " Протечка ", "hwId": "AA:BB", "value": "1"},
    {"id": 23, "type": 204, "name": "", "hwId": "", "value": S},
    {"id": 70, "type": 201, "name": "Обратка", "hwId": "28-0000", "value": 40.1},
    {"type": 205, "name": "no id", "value": 1},
]


def with_sensors(aioclient_mock, sensors, **kwargs):
    """mock_obj, but /api/getSensors answers this (the first match wins)."""
    aioclient_mock.clear_requests()
    if sensors is not None:
        kwargs = {"json": sensors, "headers": JSON}
    aioclient_mock.post(f"{BASE}/api/getSensors", **kwargs)
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)


def sensor_calls(aioclient_mock):
    return sum(1 for c in aioclient_mock.mock_calls if str(c[1]).endswith("/api/getSensors"))


def test_discrete_inputs_parsing():
    assert discrete_inputs(SENSORS) == {
        21: {"name": "DIO1", "type": 205, "on": False},
        22: {"name": "Протечка", "type": 205, "on": True},
        23: {"name": "", "type": 204, "on": None},
    }
    assert discrete_inputs(None) == {} and discrete_inputs({"status": 0}) == {}


async def test_inputs_are_binary_sensors(hass, aioclient_mock):
    with_sensors(aioclient_mock, SENSORS)
    entry = await setup_with(hass, hybrid_data())
    st = states_by_name(hass)
    assert st["myheat DIO1"].state == "off"
    assert st["myheat DIO1"].attributes["на_контроллере"] == "НОРМА"
    assert st["myheat Протечка"].state == "on"
    assert st["myheat Вход 23"].state == "unknown"
    reg = er.async_get(hass)
    assert reg.async_get(st["myheat DIO1"].entity_id).unique_id == "12input21"

    changed = copy.deepcopy(SENSORS)
    changed[0]["value"] = 1
    with_sensors(aioclient_mock, changed)
    await entry.runtime_data.inputs.async_refresh()
    assert states_by_name(hass)["myheat DIO1"].state == "on"
    # one missed answer keeps the state, a streak does not
    with_sensors(aioclient_mock, None, status=500)
    await entry.runtime_data.inputs.async_refresh()
    assert states_by_name(hass)["myheat DIO1"].state == "on"
    for _ in range(2):
        await entry.runtime_data.inputs.async_refresh()
    assert states_by_name(hass)["myheat DIO1"].state == "unavailable"


async def test_inputs_arrive_later(hass, aioclient_mock):
    with_sensors(aioclient_mock, None, status=500)
    entry = await setup_with(hass, hybrid_data())
    inputs = entry.runtime_data.inputs
    assert "myheat DIO1" not in states_by_name(hass)
    with_sensors(aioclient_mock, SENSORS)
    await inputs.async_refresh()
    await hass.async_block_till_done()
    assert states_by_name(hass)["myheat DIO1"].state == "off"
    await inputs.async_refresh()
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("answer", [{"json": [], "headers": JSON}, {"status": 404}])
async def test_no_inputs_no_polling(hass, aioclient_mock, answer, caplog):
    with_sensors(aioclient_mock, None, **answer)
    entry = await setup_with(hass, hybrid_data())
    inputs = entry.runtime_data.inputs
    assert sensor_calls(aioclient_mock) == 1
    assert inputs.last_update_success and inputs.data == {}
    assert not inputs._listeners                           # nothing polls it any more
    assert "Error fetching" not in caplog.text


async def test_diagnostics_has_no_hardware_ids(hass, aioclient_mock):
    with_sensors(aioclient_mock, SENSORS)
    entry = await setup_with(hass, hybrid_data())
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["inputs"][22]["on"] is True
    assert "AA:BB" not in str(diag) and "28-0000" not in str(diag)
    assert diag["local_login_accepted"] is True
    assert diag["outdoor_temp"] == 10.8
    assert diag["data"]["city"] == REDACTED


# --- everything new starts cleanly ------------------------------------------------------

@pytest.mark.parametrize("data", [hybrid_data(), local_data()], ids=["hybrid", "local"])
async def test_no_errors_or_deprecations(hass, aioclient_mock, caplog, data):
    with_sensors(aioclient_mock, SENSORS)
    entry = await setup_with(hass, {**data, CONF_GAS_RATE: 1.8, CONF_ROOM_TARGET: 22})
    for poller in (entry.runtime_data.burner, entry.runtime_data, entry.runtime_data.inputs):
        await poller.async_refresh()
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for bad in ("Traceback", "deprecated", "Error adding entit", "does not generate unique",
                "custom integration 'myheat'"):
        assert bad not in caplog.text


def test_error_keeps_the_http_status():
    assert LocalApiError("x", status=404).status == 404
    assert LocalApiError("x").status is None and str(LocalApiError("x")) == "x"
    assert inputs_mod.INPUTS_POLL_SECONDS == 60
