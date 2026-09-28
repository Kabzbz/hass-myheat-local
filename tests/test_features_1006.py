"""v10.06: goals keep the active mode, DHW turn-on, alarms, sw_version, cycling."""

import copy

from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myheat.const import CONF_DEVICE_KEY, DOMAIN
from custom_components.myheat.local_api import translate_local_to_cloud
from tests.test_burner import OFF, ON, run
from tests.test_features_1004 import mock_local_obj
from tests.test_myheat import (
    CLOUD,
    CLOUD_INFO,
    LOCAL_OBJ,
    hybrid_data,
    local_data,
    mock_local,
    setup,
    states_by_name,
)


def goal_calls(aioclient_mock):
    return [
        c[2] for c in aioclient_mock.mock_calls
        if str(c[1]) == CLOUD and isinstance(c[2], dict) and c[2].get("action") == "setEnvGoal"
    ]


def cloud_info(**changes):
    info = copy.deepcopy(CLOUD_INFO)
    info["data"].update(changes)
    return info


def cloud_env(info, env_id, **changes):
    next(e for e in info["data"]["envs"] if e["id"] == env_id).update(changes)
    return info


def entity_by_name(hass, domain, part):
    return next(
        s.entity_id for s in hass.states.async_all(domain)
        if part in s.attributes.get("friendly_name", "")
    )


# --- 1. a new goal keeps the active mode / schedule ---------------------------

async def test_climate_goal_keeps_active_mode(hass, aioclient_mock):
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    await setup(hass, hybrid_data())
    room = entity_by_name(hass, "climate", "помещения")

    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": room, "temperature": 23}, blocking=True
    )
    await hass.services.async_call(
        "climate", "set_hvac_mode", {"entity_id": room, "hvac_mode": "off"}, blocking=True
    )
    sent = goal_calls(aioclient_mock)
    # changeMode=1 edits the running mode/schedule; turning off resets it
    assert [(c["objId"], c["goal"], c["changeMode"]) for c in sent] == [
        (48, 23, 1),
        (48, None, 0),
    ]


# --- 2. hot water: turning on never sends 0 °C ---------------------------------

async def test_dhw_off_on_restores_last_goal(hass, aioclient_mock):
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)            # DHW goal 50 °C
    entry = await setup(hass, hybrid_data())
    dhw = hass.states.async_all("water_heater")[0].entity_id

    await hass.services.async_call("water_heater", "turn_off", {"entity_id": dhw}, blocking=True)
    # the controller now reports hot water off: no goal
    aioclient_mock.clear_requests()
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=cloud_env(copy.deepcopy(CLOUD_INFO), 47, target=None))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(dhw).state == "off"
    assert hass.states.get(dhw).attributes["temperature"] is None   # not 0

    await hass.services.async_call("water_heater", "turn_on", {"entity_id": dhw}, blocking=True)
    assert [(c["goal"], c["changeMode"]) for c in goal_calls(aioclient_mock)] == [(50, 1)]


async def test_dhw_turn_on_without_known_goal(hass, aioclient_mock):
    obj = copy.deepcopy(LOCAL_OBJ)
    dhw_env = next(e for e in obj["envs"] if e["i"] == 47)
    dhw_env["s"]["p3012"] = "50"                          # controller allows 50–65 °C
    mock_local_obj(aioclient_mock, obj)
    aioclient_mock.post(CLOUD, json=cloud_env(copy.deepcopy(CLOUD_INFO), 47, target=None))
    await setup(hass, hybrid_data())
    dhw = hass.states.async_all("water_heater")[0].entity_id

    await hass.services.async_call("water_heater", "turn_on", {"entity_id": dhw}, blocking=True)
    # the default 45 °C is below the controller's minimum, so its minimum
    assert [(c["goal"], c["changeMode"]) for c in goal_calls(aioclient_mock)] == [(50, 1)]


# --- 3. «Тревоги»: only alarms that are triggered -----------------------------

LEAK = {"id": 80, "type": "water_leakage", "name": "Протечка", "severity": 1, "severityDesc": "ok"}


async def test_quiet_alarm_objects_are_not_an_alarm(hass, aioclient_mock):
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=cloud_info(alarms=[{**LEAK, "alarm": False}]))
    entry = await setup(hass, hybrid_data())
    alarms = states_by_name(hass)["myheat Тревоги"]
    assert alarms.state == "off"
    assert alarms.attributes["alarms_count"] == 1
    assert alarms.attributes["active_count"] == 0

    aioclient_mock.clear_requests()
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=cloud_info(alarms=[{**LEAK, "alarm": True}]))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert states_by_name(hass)["myheat Тревоги"].state == "on"


def test_local_alarm_flags():
    def alarm(sev, flags):
        obj = {"alarms": [{"i": 80, "n": "Протечка ", "alarmType": "water_leakage",
                           "sev": sev, "f": flags}]}
        return translate_local_to_cloud(state={}, obj_state=obj)["alarms"][0]

    quiet = alarm(1, 0)
    assert quiet["alarm"] is False and quiet["name"] == "Протечка" and quiet["id"] == 80
    assert alarm(64, 0x10)["alarm"] is True       # web UI: «Сработала тревога»
    assert alarm(64, 0x04)["alarm"] is False      # «Потеряна связь с одним из датчиков»
    assert alarm(32, 0x10)["alarm"] is False      # a warning, not critical


async def test_local_alarm_entity(hass, aioclient_mock):
    obj = copy.deepcopy(LOCAL_OBJ)
    obj["alarms"] = [{"i": 80, "n": "Протечка", "sev": 64, "f": 0x10}]
    mock_local_obj(aioclient_mock, obj)
    await setup(hass, local_data())
    assert states_by_name(hass)["MyHeat (192.168.1.50) Тревоги"].state == "on"


# --- 4. no "Severity: N" as the device's software version ---------------------

async def test_old_sw_version_is_cleared(hass, aioclient_mock):
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    data = hybrid_data()
    entry = MockConfigEntry(domain=DOMAIN, version=2, data=data,
                            unique_id=f"myheat_{data[CONF_DEVICE_KEY]}")
    entry.add_to_hass(hass)
    reg = dr.async_get(hass)
    # what older versions stored in the device registry
    reg.async_get_or_create(config_entry_id=entry.entry_id,
                            identifiers={(DOMAIN, "12")}, sw_version="Severity: 1")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    devices = dr.async_entries_for_config_entry(reg, entry.entry_id)
    assert devices and not [d.name for d in devices if d.sw_version]


# --- 5. «Розжигов за час» ------------------------------------------------------

async def test_ignitions_per_hour(hass, monkeypatch):
    data = await run(hass, monkeypatch, [
        (0, OFF), (15, ON), (30, OFF), (45, ON), (60, OFF),
        (3630, OFF),       # the first ignition (t=15) is now more than an hour old
        (3660, OFF),       # and the second one (t=45) too
    ])
    assert [d["ignitions_hour"] for d in data] == [0, 1, 1, 2, 2, 1, 0]
    assert data[0]["cycling_window"] == 0
    assert data[4]["cycling_window"] == 60
    assert data[-1]["cycling_window"] == 3600
    assert data[1]["last_ignition"] is not None


async def test_ignitions_per_hour_entity(hass, aioclient_mock):
    mock_local(aioclient_mock)
    await setup(hass, local_data())
    st = hass.states.get("sensor.myheat_192_168_1_50_kotel_rozzhigov_za_chas")
    assert st is not None
    assert st.attributes["friendly_name"] == "MyHeat (192.168.1.50) Котел Розжигов за час"
    assert st.attributes["unit_of_measurement"] == "раз/ч"
    assert st.attributes["state_class"] == "measurement"
    assert st.state == "0"
