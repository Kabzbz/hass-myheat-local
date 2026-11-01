"""v10.07: what exactly is wrong (local texts, «причины»), controller power, cloud timeout."""

import copy
import logging

import pytest

from custom_components.myheat.api import MhApiClient
from custom_components.myheat.const import (
    CONF_CLOUD_TIMEOUT,
    CONF_LOCAL_ENABLED,
    CONF_LOCAL_HOST,
    CONF_LOCAL_LOGIN,
    CONF_LOCAL_ONLY,
    CONF_LOCAL_PASSWORD,
    DEFAULT_CLOUD_TIMEOUT,
)
from custom_components.myheat.local_api import (
    KIND_ALARM,
    KIND_BOILER,
    KIND_ENV,
    device_severity_text,
    object_severity_text,
    translate_local_to_cloud,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from tests.test_features_1004 import mock_local_obj, ours
from tests.test_features_1006 import cloud_env, cloud_info
from tests.test_myheat import (
    CLOUD,
    CLOUD_INFO,
    HOST,
    LOCAL_OBJ,
    hybrid_data,
    local_data,
    mock_local,
    setup,
    states_by_name,
)

LOST = "Потеряна связь с датчиками."
RETURN_LOST = f"Температура батареи обратка: {LOST}"


def lost_return_sensor():
    """LOCAL_OBJ while the return-pipe probe is lost, as the controller reports it."""
    obj = copy.deepcopy(LOCAL_OBJ)
    env = next(e for e in obj["envs"] if e["i"] == 70)
    env.update(sev=64, f=8)
    obj["deviceSeverity"] = 64
    return obj


def status_sensor(hass):
    """The sensor «Статус системы»: a binary sensor has the same name, so
    states_by_name can return either of them."""
    return next(
        s for s in hass.states.async_all("sensor")
        if s.attributes.get("friendly_name", "").endswith("Статус системы")
    )


# --- 1. the controller's numbers in the words of its web UI (getSeverityDesc) --

@pytest.mark.parametrize(
    ("severity", "flags", "kind", "text"),
    [
        (1, 0, KIND_ENV, "Нормальное состояние."),
        (0, 0, KIND_ENV, "Состояние не было получено."),
        (-256, 0, KIND_ENV, "Состояние не было получено."),
        # environments
        (64, 0x08, KIND_ENV, LOST),
        (64, 0x04, KIND_ENV, "Потеряна связь с одним из датчиков."),
        (64, 0x01, KIND_ENV, "Критически низкая температура."),
        (64, 0x02, KIND_ENV, "Критически высокая температура."),
        (64, 0x02 | 0x08, KIND_ENV, f"Критически высокая температура. {LOST}"),
        (64, 0, KIND_ENV, "Критическое состояние."),
        (32, 0x04, KIND_ENV, "Потеряна связь с одним из датчиков."),
        (32, 0, KIND_ENV, "Есть предупреждения."),
        # the boiler: bit 0x20 = link is fine
        (64, 0, KIND_BOILER, "Нет связи с котлом."),
        (64, 0x02, KIND_BOILER, "Нет связи с котлом."),
        (64, 0x20 | 0x02, KIND_BOILER, "Ошибка на котле."),
        (64, 0x20, KIND_BOILER, "Критическое состояние."),
        (32, 0x0200, KIND_BOILER, "Котел не отвечает на запрос отопления."),
        (32, 0x0400, KIND_BOILER, "Низкое давление в контуре отопления."),
        (32, 0x0040, KIND_BOILER, "Предупреждение на экране котла."),
        # low pressure takes the place of the display warning, as in the web UI
        (32, 0x0400 | 0x0040, KIND_BOILER, "Низкое давление в контуре отопления."),
        (32, 0x0080, KIND_BOILER, "Требуется техническое обслуживание котла."),
        (32, 0x1000, KIND_BOILER,
         "Рекомендуется увеличить до максимума целевую температуру отопления на котле."),
        # alarm objects
        (64, 0x10, KIND_ALARM, "Сработала тревога."),
        (64, 0x08, KIND_ALARM, LOST),
        (64, 0x04 | 0x40, KIND_ALARM, "Потеряна связь с одним из датчиков. Сработала тревога."),
        # engineering objects have no special wording; env flags mean nothing here
        (64, 0x08, "", "Критическое состояние."),
        (32, 0x04, "", "Есть предупреждения."),
    ],
)
def test_object_severity_text(severity, flags, kind, text):
    assert object_severity_text(severity, flags, kind) == text


@pytest.mark.parametrize(
    ("severity", "flags", "text"),
    [
        (1, 0, "Система работает нормально."),
        (1, 0x6100, "Система работает нормально."),   # real flags with nothing wrong
        (0, 0, "Система работает нормально."),
        (64, 0, "Система работает с ошибками."),
        (64, 0x02, "Система работает с ошибками. Потеряно электропитание."),
        (32, 0x04, "Система работает с предупреждениями. Требуется замена аккумуляторной батареи."),
        (32, 0x10, "Система работает с предупреждениями. Низкий баланс SIM-карты."),
        (32, 0x02 | 0x10,
         "Система работает с предупреждениями. Потеряно электропитание. Низкий баланс SIM-карты."),
    ],
)
def test_device_severity_text(severity, flags, text):
    assert device_severity_text(severity, flags) == text


def test_translator_fills_every_text():
    data = translate_local_to_cloud(state={}, obj_state=lost_return_sensor())
    assert data["severityDesc"] == "Система работает с ошибками."
    by_id = {e["id"]: e for e in data["envs"]}
    assert by_id[70]["severity"] == 64 and by_id[70]["severityDesc"] == LOST
    assert by_id[48]["severityDesc"] == "Нормальное состояние."
    # the hot water circuit has no probe: the controller reports "no state"
    assert by_id[47]["severityDesc"] == "Состояние не было получено."
    assert data["engs"][0]["severityDesc"] == "Нормальное состояние."
    heater = data["heaters"][0]
    assert heater["severity"] == 1 and heater["severityDesc"] == "Нормальное состояние."


# --- 2. «Статус системы»: never blank, names the object -------------------------

async def test_local_status_names_the_lost_sensor(hass, aioclient_mock):
    mock_local_obj(aioclient_mock, lost_return_sensor())
    await setup(hass, local_data())
    st = states_by_name(hass)
    status = status_sensor(hass)
    assert status.state == "Система работает с ошибками."
    assert status.attributes["причины"] == [RETURN_LOST]
    assert status.attributes["код_статуса"] == 64
    env = st[f"MyHeat ({HOST}) Температура батареи обратка Статус"]
    assert env.state == "on"
    assert env.attributes["severity_desc"] == LOST


async def test_local_status_all_fine(hass, aioclient_mock):
    mock_local(aioclient_mock)
    await setup(hass, local_data())
    status = status_sensor(hass)
    assert status.state == "Система работает нормально."
    # the hot water circuit (severity 0, no probe) is not a problem
    assert status.attributes["причины"] == []


async def test_cloud_status_names_the_object(hass, aioclient_mock):
    mock_local(aioclient_mock)
    info = cloud_env(
        cloud_info(severity=64, severityDesc="Критическое состояние системы."),
        48, severity=64, severityDesc="Критически низкая температура.",
    )
    aioclient_mock.post(CLOUD, json=info)
    await setup(hass, hybrid_data())
    status = status_sensor(hass)
    assert status.state == "Критическое состояние системы."
    assert status.attributes["причины"] == ["Температура помещения: Критически низкая температура."]


async def test_triggered_alarm_is_a_reason(hass, aioclient_mock):
    obj = copy.deepcopy(LOCAL_OBJ)
    obj["alarms"] = [{"i": 80, "n": "Протечка ", "sev": 64, "f": 0x10}]
    mock_local_obj(aioclient_mock, obj)
    await setup(hass, local_data())
    status = status_sensor(hass)
    assert status.attributes["причины"] == ["Протечка: Сработала тревога."]


async def test_stale_cloud_gives_no_reasons(hass, aioclient_mock):
    """Every object only says how old the data is; that is no list of reasons."""
    old = "Данные от устройства были получены 20 минут назад."
    info = cloud_info(dataActual=False, severity=32, severityDesc=old)
    for env in info["data"]["envs"]:
        env.update(severity=32, severityDesc=old)
    aioclient_mock.post(CLOUD, json=info)
    data = hybrid_data()
    data[CONF_LOCAL_ENABLED] = False
    await setup(hass, data)
    status = status_sensor(hass)
    assert status.state == old
    assert status.attributes["причины"] == []


async def test_empty_status_is_unknown_not_blank(hass, aioclient_mock):
    aioclient_mock.post(CLOUD, json=cloud_info(severityDesc=""))
    data = hybrid_data()
    data[CONF_LOCAL_ENABLED] = False
    await setup(hass, data)
    assert status_sensor(hass).state == "unknown"


# --- 3. controller-wide flags ---------------------------------------------------

POWER = f"binary_sensor.myheat_{HOST.replace('.', '_')}_kontroller_net_pitaniia"
BATTERY = f"binary_sensor.myheat_{HOST.replace('.', '_')}_kontroller_zamena_akkumuliatora"


def with_device_flags(flags, severity=32):
    obj = copy.deepcopy(LOCAL_OBJ)
    obj["deviceFlags"] = flags
    obj["deviceSeverity"] = severity
    return obj


async def test_controller_flags_off(hass, aioclient_mock):
    mock_local(aioclient_mock)                      # fixture: 24833, nothing of ours set
    await setup(hass, local_data())
    assert hass.states.get(POWER).state == "off"
    assert hass.states.get(BATTERY).state == "off"


async def test_controller_lost_power(hass, aioclient_mock):
    mock_local_obj(aioclient_mock, with_device_flags(0x02))
    entry = await setup(hass, local_data())
    power = hass.states.get(POWER)
    assert power.state == "on"
    assert power.attributes["friendly_name"] == f"MyHeat ({HOST}) Контроллер: нет питания"
    assert power.attributes["device_class"] == "problem"
    assert hass.states.get(BATTERY).state == "off"

    status = status_sensor(hass)
    assert status.state == "Система работает с предупреждениями. Потеряно электропитание."
    assert status.attributes["причины"] == ["Потеряно электропитание."]

    # on the controller itself, not on the boiler
    reg = dr.async_get(hass)
    device = reg.async_get(er.async_get(hass).async_get(POWER).device_id)
    assert device.name == f"MyHeat ({HOST})"
    assert device.id == reg.async_get(
        er.async_get(hass).async_get(f"binary_sensor.myheat_{HOST.replace('.', '_')}_status_sistemy").device_id
    ).id

    # the power comes back: the fast poller notices it
    aioclient_mock.clear_requests()
    mock_local_obj(aioclient_mock, with_device_flags(0, severity=1))
    await entry.runtime_data.burner.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(POWER).state == "off"


async def test_controller_battery(hass, aioclient_mock):
    mock_local_obj(aioclient_mock, with_device_flags(0x04))
    await setup(hass, local_data())
    assert hass.states.get(BATTERY).state == "on"
    assert hass.states.get(BATTERY).attributes["device_class"] == "battery"


async def test_hybrid_flags_come_from_the_fast_poll(hass, aioclient_mock):
    """Cloud is the source and its local data is 10 minutes old: flags are still fresh."""
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    entry = await setup(hass, hybrid_data())
    assert status_sensor(hass).attributes["причины"] == []

    aioclient_mock.clear_requests()
    mock_local_obj(aioclient_mock, with_device_flags(0x02))
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    await entry.runtime_data.burner.async_refresh()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert status_sensor(hass).attributes["причины"] == [
        "Потеряно электропитание."
    ]


async def test_no_controller_flags_in_cloud_only(hass, aioclient_mock):
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    data = hybrid_data()
    data[CONF_LOCAL_ENABLED] = False
    await setup(hass, data)
    assert not [s for s in hass.states.async_all() if "kontroller_net" in s.entity_id]
    assert status_sensor(hass).attributes["причины"] == []


# --- 4. cloud timeout -----------------------------------------------------------

async def test_cloud_timeout_default_and_setting(hass, aioclient_mock, caplog):
    assert DEFAULT_CLOUD_TIMEOUT == 20
    client = MhApiClient(username="u", api_key="k", device_id=1,
                         session=async_get_clientsession(hass), timeout=7)
    aioclient_mock.post(CLOUD, exc=TimeoutError())
    with pytest.raises(TimeoutError):
        await client.rpc("getDeviceInfo", deviceId=None)
    assert [r.getMessage() for r in ours(caplog) if r.levelno == logging.WARNING] == [
        "MyHeat cloud: getDeviceInfo failed: no answer in 7 s"
    ]


async def test_cloud_timeout_reaches_the_client(hass, aioclient_mock):
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    data = hybrid_data()
    data.update({CONF_LOCAL_ENABLED: False, CONF_CLOUD_TIMEOUT: 45})
    entry = await setup(hass, data)
    assert entry.runtime_data.api._timeout == 45


async def test_old_entry_gets_the_default_timeout(hass, aioclient_mock):
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    data = hybrid_data()
    data[CONF_LOCAL_ENABLED] = False
    entry = await setup(hass, data)
    assert CONF_CLOUD_TIMEOUT not in entry.data
    assert entry.runtime_data.api._timeout == DEFAULT_CLOUD_TIMEOUT


async def test_options_flow_saves_cloud_timeout(hass, aioclient_mock):
    mock_local(aioclient_mock)
    aioclient_mock.post(CLOUD, json=CLOUD_INFO)
    entry = await setup(hass, hybrid_data())
    form = await hass.config_entries.options.async_init(entry.entry_id)
    field = next(k for k in form["data_schema"].schema if k == CONF_CLOUD_TIMEOUT)
    assert field.default() == DEFAULT_CLOUD_TIMEOUT
    config = form["data_schema"].schema[field].config
    assert (config["min"], config["max"]) == (5, 60)

    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            CONF_CLOUD_TIMEOUT: 30,
            CONF_LOCAL_ENABLED: True,
            CONF_LOCAL_HOST: HOST,
            CONF_LOCAL_LOGIN: "myheat",
            CONF_LOCAL_PASSWORD: "myheat",
        },
    )
    await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert entry.data[CONF_CLOUD_TIMEOUT] == 30
    assert entry.runtime_data.api._timeout == 30


async def test_no_cloud_timeout_field_for_local_only(hass, aioclient_mock):
    mock_local(aioclient_mock)
    entry = await setup(hass, local_data())
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert CONF_CLOUD_TIMEOUT not in [str(k) for k in form["data_schema"].schema]

    await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            CONF_LOCAL_ONLY: True,
            CONF_LOCAL_HOST: HOST,
            CONF_LOCAL_LOGIN: "myheat",
            CONF_LOCAL_PASSWORD: "myheat",
        },
    )
    await hass.async_block_till_done()
    assert CONF_CLOUD_TIMEOUT not in entry.data
