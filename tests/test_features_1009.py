"""v10.09: «Режим отопления» select, plain values are sensors (not thermostats),
0.5 °C step, a probe offline at startup still gets its sensor, equipment
modes (Авто / Выкл / Вкл), heating curves."""

import copy

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myheat.const import (
    CONF_DEVICE_KEY,
    CONF_LOCAL_ENABLED,
    CONF_LOCAL_ONLY,
    DOMAIN,
    VERSION,
)
from custom_components.myheat.envs import env_platform
from custom_components.myheat.local_api import (
    NO_VALUE_SENTINEL,
    local_extras,
    translate_local_to_cloud,
)
from tests.test_myheat import (
    BASE,
    CLOUD,
    CLOUD_INFO,
    JSON,
    LOCAL_OBJ,
    LOCAL_STATE,
    hybrid_data,
    local_data,
    set_obj_calls,
    states_by_name,
)

S = NO_VALUE_SENTINEL
LOCAL = "MyHeat (192.168.1.50)"


def real_obj():
    """LOCAL_OBJ with the settings a real controller sends: the "controlled"
    flags, a heating curve on the circuit, the valve's mode, the curve list."""
    obj = copy.deepcopy(LOCAL_OBJ)
    envs = {e["i"]: e for e in obj["envs"]}
    for env_id, flag in ((69, "0"), (70, "0"), (47, "1"), (48, "1"), (46, "1")):
        envs[env_id]["s"]["p3026"] = flag
    envs[46]["s"].update({"p3049": "1", "p3022": "3"})
    obj["engs"][0]["s"] = {"p3008": "-16777216"}
    obj["curves"] = [
        {"i": i, "n": f"Кривая № {i}", "d": [-30, 50 + i, 20, 20]} for i in (1, 2, 3)
    ]
    return obj


def mock_obj(aioclient_mock, obj, cloud=None):
    aioclient_mock.post(f"{BASE}/api/login", json={"status": True}, headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getState", json=LOCAL_STATE, headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getObjState", json=obj, headers=JSON)
    aioclient_mock.post(f"{BASE}/api/getSensors", json=[], headers=JSON)
    aioclient_mock.post(f"{BASE}/api/setObjState", json={"status": 1}, headers=JSON)
    if cloud is not None:
        aioclient_mock.post(CLOUD, json=cloud)


def cloud_with_probes(value70=21.0):
    info = copy.deepcopy(CLOUD_INFO)
    probe = {"type": "common_temperature", "target": None, "demand": False,
             "severity": 1, "severityDesc": "ok"}
    info["data"]["envs"] += [
        {**probe, "id": 69, "name": "Температура в бойлерной", "value": 18.9},
        {**probe, "id": 70, "name": "Температура батареи обратка "},
    ]
    if value70 is not None:
        info["data"]["envs"][-1]["value"] = value70
    return info


def cloud_only():
    data = hybrid_data()
    data.update({CONF_LOCAL_ENABLED: False, CONF_LOCAL_ONLY: False})
    return data


async def setup_with(hass, data, before=None):
    """Like tests.test_myheat.setup, with a hook to fill the registry first."""
    entry = MockConfigEntry(domain=DOMAIN, version=2, data=data,
                            unique_id=f"myheat_{data[CONF_DEVICE_KEY]}")
    entry.add_to_hass(hass)
    if before is not None:
        before(entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def cloud_calls(aioclient_mock, action):
    return [c[2] for c in aioclient_mock.mock_calls
            if isinstance(c[2], dict) and c[2].get("action") == action]


async def select(hass, entity_id, option):
    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id, "option": option}, blocking=True
    )
    await hass.async_block_till_done()


# --- the controller's facts in the local translation -----------------------------

def test_local_flags_curves_and_modes():
    data = translate_local_to_cloud(state=LOCAL_STATE, obj_state=real_obj())
    envs = {e["id"]: e for e in data["envs"]}
    assert envs[69]["_readonly"] and envs[70]["_readonly"]
    assert not envs[48]["_readonly"] and not envs[46]["_readonly"]
    assert envs[46]["curve"] == 3
    assert envs[48]["curve"] is None
    local = data["_local"]
    assert local["env_controlled"] == {69: False, 70: False, 47: True, 48: True, 46: True}
    assert local["env_curves"] == {46: 3}
    assert local["curves"] == [
        {"i": i, "n": f"Кривая № {i}", "d": [[-30, 50 + i], [20, 20]]} for i in (1, 2, 3)
    ]
    assert local["eng_modes"] == {71: -1}
    assert local["eng_valves"] == [71]
    assert data["engs"][0]["mode"] == -1


def test_eng_modes_from_settings():
    obj = real_obj()
    for goal, mode in (("0", 0), ("1", 1), ("-16777216", -1)):
        obj["engs"][0]["s"]["p3008"] = goal
        assert local_extras(obj)["eng_modes"] == {71: mode}
    obj["engs"][0]["s"] = {}
    assert local_extras(obj)["eng_modes"] == {}         # not said: unknown


def test_old_snapshot_without_flags_keeps_probes_readonly():
    data = translate_local_to_cloud(state=LOCAL_STATE, obj_state=LOCAL_OBJ)
    envs = {e["id"]: e for e in data["envs"]}
    assert envs[69]["_readonly"] and not envs[48]["_readonly"]
    assert data["_local"]["env_controlled"] == {69: False, 70: False}


def test_local_humidity_and_pressure_types():
    obj = copy.deepcopy(LOCAL_OBJ)
    obj["envs"] = [
        {"n": "Влажность", "i": 1, "t": 109, "st": {"p1": 45}, "s": {}},
        {"n": "Давление", "i": 2, "t": 113, "st": {"p1": 1.8}, "s": {}},
        {"n": "Влажность 2", "i": 3, "t": 101, "st": {"p1": 50}, "s": {"p3028": "humidity"}},
    ]
    types = [e["type"] for e in translate_local_to_cloud(state={}, obj_state=obj)["envs"]]
    assert types == ["room_humidity", "pressure", "room_humidity"]


def test_env_platform_rules():
    def env(env_type, **extra):
        return {"id": 5, "type": env_type, **extra}

    no_flags = {}
    assert env_platform(env("room_temperature"), no_flags) == "climate"
    assert env_platform(env("circuit_temperature"), no_flags) == "climate"
    # cloud only: nobody says it is a plain value, kept as before
    assert env_platform(env("common_temperature"), no_flags) == "climate"
    assert env_platform(env("common_temperature"), {"env_controlled": {5: True}}) == "climate"
    assert env_platform(env("common_temperature"), {"env_controlled": {5: False}}) is None
    assert env_platform(env("room_temperature", _readonly=True), no_flags) is None
    for value_only in ("room_humidity", "humidity", "circuit_pressure", "pressure",
                       "outdoor_temperature"):
        assert env_platform(env(value_only), {"env_controlled": {5: True}}) is None
    assert env_platform(env("dhw_temperature"), no_flags) == "water_heater"
    assert env_platform(env("boiler_temperature"), no_flags) == "water_heater"


# --- plain values are sensors, the old thermostats go away ------------------------

async def test_probes_are_sensors_and_old_thermostats_removed(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj(), cloud=cloud_with_probes())
    reg = er.async_get(hass)

    def old_thermostats(entry):
        for env_id in (69, 70):
            reg.async_get_or_create("climate", DOMAIN, f"12env{env_id}", config_entry=entry)

    await setup_with(hass, hybrid_data(), before=old_thermostats)
    assert reg.async_get_entity_id("climate", DOMAIN, "12env69") is None
    assert reg.async_get_entity_id("climate", DOMAIN, "12env70") is None
    climates = sorted(s.attributes["friendly_name"] for s in hass.states.async_all("climate"))
    assert climates == [
        "myheat Контур отопления", "myheat Температура помещения", "myheat Теплый пол",
    ]
    st = states_by_name(hass)
    assert float(st["myheat Температура в бойлерной Common Temperature"].state) == 18.9
    assert float(st["myheat Температура батареи обратка  Common Temperature"].state) == 21.0


async def test_cloud_humidity_pressure_outdoor_are_sensors(hass, aioclient_mock):
    info = copy.deepcopy(CLOUD_INFO)
    envs = info["data"]["envs"]
    envs[-1]["type"] = "room_humidity"            # the cloud's real name (vooon #239)
    base = {"target": None, "demand": False, "severity": 1, "severityDesc": "ok"}
    envs += [
        {**base, "id": 98, "type": "circuit_pressure", "name": "Давление контура", "value": 1.8},
        {**base, "id": 97, "type": "outdoor_temperature", "name": "Улица", "value": -5.0},
    ]
    aioclient_mock.post(CLOUD, json=info)
    await setup_with(hass, cloud_only())
    names = {s.attributes["friendly_name"] for s in hass.states.async_all("climate")}
    assert names == {"myheat Контур отопления", "myheat Температура помещения", "myheat Теплый пол"}
    st = states_by_name(hass)
    hum = st["myheat Влажность Влажность"]
    assert hum.attributes["unit_of_measurement"] == "%"
    assert hum.attributes["device_class"] == "humidity"
    press = st["myheat Давление контура Давление"]
    assert press.attributes["unit_of_measurement"] == "bar"
    assert press.attributes["device_class"] == "pressure"
    assert float(st["myheat Улица Уличная"].state) == -5.0


# --- half degrees --------------------------------------------------------------

async def test_half_degree_step_and_local_goal_payload(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj())
    await setup_with(hass, local_data())
    room = next(s for s in hass.states.async_all("climate") if "pomeshcheniia" in s.entity_id)
    assert room.attributes["target_temp_step"] == 0.5
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": room.entity_id, "temperature": 23.5},
        blocking=True,
    )
    # as the controller's web UI: a goal goes with "no curve"
    assert set_obj_calls(aioclient_mock)[-1] == {
        "id": 48, "target": "env", "value": 23.5, "curve": S,
    }


# --- a probe offline at startup gets its sensor later ------------------------------

async def test_sensor_created_when_value_comes_back(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj(), cloud=cloud_with_probes(value70=None))
    entry = await setup_with(hass, hybrid_data())
    name = "myheat Температура батареи обратка  Common Temperature"
    assert name not in states_by_name(hass)
    aioclient_mock.clear_requests()
    mock_obj(aioclient_mock, real_obj(), cloud=cloud_with_probes(value70=20.5))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    st = states_by_name(hass)[name]
    assert float(st.state) == 20.5
    reg = er.async_get(hass)
    assert reg.async_get(st.entity_id).unique_id == "12env70env70_additional_temp"


async def test_no_sensor_for_dhw_without_probe(hass, aioclient_mock):
    """No value ever (DHW without a probe): no «unknown forever» sensor."""
    mock_obj(aioclient_mock, real_obj())
    entry = await setup_with(hass, local_data())
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert not [n for n in states_by_name(hass) if n and n.startswith(f"{LOCAL} Контур ГВС Dhw")]


# --- «Режим отопления» -----------------------------------------------------------

async def test_heating_mode_select(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj())
    await setup_with(hass, local_data())
    st = states_by_name(hass)[f"{LOCAL} Режим отопления"]
    assert st.attributes["options"] == [
        "Не выбран", "Дома", "Лето", "На работе", "Ночь", "Отпуск", "📅 день-ночь",
    ]
    assert st.state == "📅 день-ночь"

    summer = real_obj()
    summer.update({"hMode": 2, "sched": None})
    aioclient_mock.clear_requests()
    mock_obj(aioclient_mock, summer)
    await select(hass, st.entity_id, "Лето")
    assert set_obj_calls(aioclient_mock) == [
        {"action": "setHeatingMode", "mode": 2, "schedule": -1},
    ]
    assert hass.states.get(st.entity_id).state == "Лето"
    room = next(s for s in hass.states.async_all("climate") if "pomeshcheniia" in s.entity_id)
    assert room.attributes["preset_mode"] == "Лето"          # presets follow

    await select(hass, st.entity_id, "Не выбран")
    assert set_obj_calls(aioclient_mock)[-1] == {
        "action": "setHeatingMode", "mode": -1, "schedule": -1,
    }


async def test_heating_mode_select_shows_command_until_controller_answers(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj())
    entry = await setup_with(hass, local_data())
    entity_id = states_by_name(hass)[f"{LOCAL} Режим отопления"].entity_id
    burner = entry.runtime_data.burner
    # the controller is slow: its next answers are still the old ones
    burner.async_request_refresh = _noop
    entry.runtime_data.async_request_refresh = _noop
    await select(hass, entity_id, "Ночь")
    assert hass.states.get(entity_id).state == "Ночь"


async def _noop():
    return None


async def test_no_heating_mode_select_cloud_only(hass, aioclient_mock):
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    await setup_with(hass, cloud_only())
    assert not [n for n in states_by_name(hass) if n and n.endswith("Режим отопления")]


# --- equipment: Авто / Выкл / Вкл -----------------------------------------------

async def test_eng_mode_select_cloud(hass, aioclient_mock):
    info = copy.deepcopy(CLOUD_INFO)
    info["data"]["engs"][0]["mode"] = 1
    aioclient_mock.post(CLOUD, json=info)
    await setup_with(hass, cloud_only())
    st = states_by_name(hass)["myheat Клапан Режим"]
    assert st.attributes["options"] == ["Авто", "Закрыт", "Открыт"]
    assert st.state == "Открыт"
    await select(hass, st.entity_id, "Авто")
    sent = cloud_calls(aioclient_mock, "setEngGoal")
    assert [(s["objId"], s["goal"], s["changeMode"]) for s in sent] == [(71, -1, 1)]
    assert hass.states.get(st.entity_id).state == "Авто"


async def test_eng_mode_select_pump_labels(hass, aioclient_mock):
    info = copy.deepcopy(CLOUD_INFO)
    info["data"]["engs"][0].update({"type": "pump", "name": "Насос", "mode": 0})
    aioclient_mock.post(CLOUD, json=info)
    await setup_with(hass, cloud_only())
    st = states_by_name(hass)["myheat Насос Режим"]
    assert st.attributes["options"] == ["Авто", "Выкл", "Вкл"]
    assert st.state == "Выкл"


async def test_eng_mode_select_local_auto_is_sentinel(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj())
    await setup_with(hass, local_data())
    st = states_by_name(hass)[f"{LOCAL} Клапан 3-ходовой Режим"]
    assert st.attributes["options"] == ["Авто", "Закрыт", "Открыт"]   # t=308: a valve
    assert st.state == "Авто"
    await select(hass, st.entity_id, "Открыт")
    await select(hass, st.entity_id, "Авто")
    assert set_obj_calls(aioclient_mock) == [
        {"id": 71, "target": "eng", "value": 1.0},
        {"id": 71, "target": "eng", "value": S},     # the web UI's "automatic"
    ]


async def test_set_eng_goal_service_auto_locally(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj())
    await setup_with(hass, local_data())
    client = next(iter(hass.config_entries.async_entries(DOMAIN))).runtime_data.local_api
    await client.async_set_eng_goal(obj_id=71, goal=-1)
    assert set_obj_calls(aioclient_mock)[-1] == {"id": 71, "target": "eng", "value": S}


# --- heating curves --------------------------------------------------------------

async def test_curve_select(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj())
    await setup_with(hass, local_data())
    st = states_by_name(hass)
    curve = st[f"{LOCAL} Контур отопления Кривая отопления"]
    assert curve.attributes["options"] == ["Без кривой", "Кривая № 1", "Кривая № 2", "Кривая № 3"]
    assert curve.state == "Кривая № 3"
    # the room has no curve support: no select for it
    assert f"{LOCAL} Температура помещения Кривая отопления" not in st

    await select(hass, curve.entity_id, "Кривая № 1")
    assert set_obj_calls(aioclient_mock) == [
        {"id": 46, "target": "env", "value": S, "curve": 1},
    ]
    with pytest.raises(ServiceValidationError):
        await select(hass, curve.entity_id, "Без кривой")


async def test_curve_select_cloud_routes_set_env_curve(hass, aioclient_mock):
    mock_obj(aioclient_mock, real_obj(), cloud=CLOUD_INFO)
    await setup_with(hass, hybrid_data())
    entity_id = states_by_name(hass)["myheat Контур отопления Кривая отопления"].entity_id
    await select(hass, entity_id, "Кривая № 2")
    sent = cloud_calls(aioclient_mock, "setEnvCurve")
    assert [(s["objId"], s["curve"], s["changeMode"]) for s in sent] == [(46, 2, 1)]


async def test_no_curve_select_cloud_only(hass, aioclient_mock):
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    await setup_with(hass, cloud_only())
    assert not [n for n in states_by_name(hass) if n and n.endswith("Кривая отопления")]


async def test_thermostat_on_while_heating_by_curve(hass, aioclient_mock):
    """No manual goal, a curve: the zone heats, it is not «off»."""
    mock_obj(aioclient_mock, real_obj())
    await setup_with(hass, local_data())
    circuit = next(s for s in hass.states.async_all("climate") if "kontur" in s.entity_id)
    assert circuit.state == "heat"
    assert circuit.attributes["temperature"] is None
    assert circuit.attributes["кривая"] == "Кривая № 3"


async def test_local_curve_payload_zero_is_no_curve():
    from custom_components.myheat.local_api import MhLocalApiClient

    sent = []

    class Client:
        async def _post_with_relogin(self, path, payload=None):
            sent.append(payload)

    await MhLocalApiClient.async_set_env_curve(Client(), obj_id=46, curve=0)
    assert sent == [{"id": 46, "target": "env", "value": S, "curve": S}]


# --- the controller's device exists before the platforms start -----------------

@pytest.mark.parametrize("data", [local_data, hybrid_data], ids=["local", "hybrid"])
async def test_controller_device_before_platforms(hass, aioclient_mock, monkeypatch, data):
    """The platforms start in parallel: a zone registered before the controller's
    own device lost its link to it (HA 2026.5 warned, CI caught it once)."""
    mock_obj(aioclient_mock, real_obj(), cloud=cloud_with_probes())
    reg = dr.async_get(hass)
    seen = []
    forward = hass.config_entries.async_forward_entry_setups

    async def check(entry, platforms):
        main_id = (DOMAIN, entry.data[CONF_DEVICE_KEY])
        seen.extend(d for d in dr.async_entries_for_config_entry(reg, entry.entry_id)
                    if main_id in d.identifiers)
        return await forward(entry, platforms)

    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", check)
    entry = await setup_with(hass, data())
    assert len(seen) == 1
    main = seen[0]
    devices = dr.async_entries_for_config_entry(reg, entry.entry_id)
    children = [d for d in devices if d.id != main.id]
    assert children
    assert [d.name for d in children if d.via_device_id != main.id] == []
    assert reg.async_get(main.id).model == VERSION
