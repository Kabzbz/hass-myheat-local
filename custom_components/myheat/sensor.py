"""Sensor platform for MyHeat."""

from itertools import chain

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import PERCENTAGE, UnitOfPressure, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import ENV_TYPE_HUMIDITY, HUMIDITY_ENV_TYPES, PRESSURE_ENV_TYPES  # noqa: F401
from .burner import burner_counter_sensors
from .const import SOURCE_CLOUD, SOURCE_LOCAL, SOURCE_OFFLINE
from .curves import gas_degree_day_sensors, new_curve_sensors
from .local_api import device_flag_reasons
from .coordinator import MhConfigEntry, MhDataUpdateCoordinator
from .entity import MhEntity, MhHeaterEntity, MhEnvEntity, MhEngEntity, stable_device_key


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MhConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Setup sensor platform."""
    coordinator: MhDataUpdateCoordinator = entry.runtime_data
    added: set = set()  # env ids that have an MhAdditionalTempSensor
    with_curve: set = set()  # env ids that have the curve sensors

    extras: list = [MhActiveSourceSensor(coordinator, entry)]
    if coordinator.local_enabled:
        extras.extend(
            [
                MhSimBalanceSensor(coordinator, entry),
                MhGsmSignalSensor(coordinator, entry),
                MhWifiSsidSensor(coordinator, entry),
                MhCurrentModeSensor(coordinator, entry),
            ]
        )

    entities = chain(
        tuple(extras),
        (MhWeatherTempSensor(coordinator, entry),),
        (MhSeveritySensor(coordinator, entry),),
        chain.from_iterable(
            [
                MhHeaterFlowTempSensor(coordinator, entry, heater),
                MhHeaterReturnTempSensor(coordinator, entry, heater),
                MhHeaterTargetTempSensor(coordinator, entry, heater),
                MhHeaterPressureSensor(coordinator, entry, heater),
                MhHeaterModulationSensor(coordinator, entry, heater),
            ]
            for heater in coordinator.data.get("heaters", [])
        ),
        (
            MhEnvTempSensor(coordinator, entry, env)
            for env in coordinator.data.get("envs", [])
            if env.get("type") in ["room_temperature", "circuit_temperature", "boiler_temperature", "temperature"]
        ),
        (
            MhEngStateSensor(coordinator, entry, eng)
            for eng in coordinator.data.get("engs", [])
        ),
        _new_additional_sensors(coordinator, entry, added),
        # after the heater entities, so the boiler device already exists
        burner_counter_sensors(coordinator, entry, stable_device_key(entry)),
        gas_degree_day_sensors(coordinator, entry, stable_device_key(entry)),
        new_curve_sensors(coordinator, entry, with_curve),
    )

    async_add_entities(entities)

    @callback
    def _add_late_sensors() -> None:
        # A probe that was offline when HA started has no value then and got
        # no sensor; it appears as soon as the controller reports it again.
        # The same for the curves, which only the controller knows.
        late = _new_additional_sensors(coordinator, entry, added)
        late += new_curve_sensors(coordinator, entry, with_curve)
        if late:
            async_add_entities(late)

    entry.async_on_unload(coordinator.async_add_listener(_add_late_sensors))


MAIN_ENV_TYPES = ("room_temperature", "circuit_temperature", "boiler_temperature", "temperature")


def _new_additional_sensors(coordinator, entry, added: set) -> list:
    """Sensors for the other numeric envs (DHW, floor, probes, humidity,
    pressure...) not created yet.

    Selection and unique_id must stay exactly as before; an env without a
    value (DHW without a probe) gets none, or it would be «unknown» forever.
    """
    new = []
    for env in (coordinator.data or {}).get("envs", []):
        env_id = env.get("id")
        if (
            env_id in added
            or env.get("type") in MAIN_ENV_TYPES
            or isinstance(env.get("value"), bool)
            or not isinstance(env.get("value"), (int, float))
        ):
            continue
        added.add(env_id)
        new.append(MhAdditionalTempSensor(coordinator, entry, env))
    return new


class MhWeatherTempSensor(MhEntity, SensorEntity):
    """myheat weatherTemp Sensor class."""

    _attr_device_class = "temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:weather-cloudy"

    @property
    def name(self) -> str:
        return f"{self._mh_name} Уличная температура"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}weather_temp"

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.get("weatherTemp")

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "город": self.coordinator.data.get("city", ""),
            "актуальные_данные": self.coordinator.data.get("dataActual", False),
        }


class MhSeveritySensor(MhEntity, SensorEntity):
    """myheat severity Sensor class."""

    _attr_icon = "mdi:alert-circle-outline"

    @property
    def name(self) -> str:
        return f"{self._mh_name} Статус системы"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}system_severity"

    @property
    def native_value(self) -> str | None:
        # never an empty state: "" is not "unknown" for HA and clutters history
        return self.coordinator.data.get("severityDesc") or None

    def _reasons(self) -> list[str]:
        """What exactly is wrong: «Объект: причина» for every object not normal.

        Empty for a stale cloud snapshot: every object then only says how old
        the data is, and the status text already says that.
        """
        data = self.coordinator.data
        if not data.get("dataActual"):
            return []
        reasons = []
        for group in ("heaters", "envs", "engs", "alarms"):
            for obj in data.get(group) or []:
                if not isinstance(obj, dict) or (obj.get("severity") or 0) <= 1:
                    continue
                name = (obj.get("name") or "").strip()
                desc = (obj.get("severityDesc") or "").strip()
                reasons.append(f"{name}: {desc}" if name and desc else name or desc)
        return reasons + device_flag_reasons(self.coordinator.device_flags)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "код_статуса": self.coordinator.data.get("severity", 1),
            "причины": self._reasons(),
            "актуальные_данные": self.coordinator.data.get("dataActual", False),
            # triggered alarms, not every alarm object set up on the controller
            "количество_тревог": sum(
                1 for a in self.coordinator.data.get("alarms") or []
                if not isinstance(a, dict) or a.get("alarm")
            ),
        }


class MhHeaterSensor(MhHeaterEntity, SensorEntity):
    @property
    def native_value(self) -> float | None:
        """Return the state of the sensor."""
        return self.get_heater().get(self._key)


class MhHeaterFlowTempSensor(MhHeaterSensor):
    _key = "flowTemp"
    _attr_icon = "mdi:thermometer-chevron-up"
    _attr_device_class = "temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.heater_name} Подача"


class MhHeaterReturnTempSensor(MhHeaterSensor):
    _key = "returnTemp"
    _attr_icon = "mdi:thermometer-chevron-down"
    _attr_device_class = "temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.heater_name} Обратка"


class MhHeaterTargetTempSensor(MhHeaterSensor):
    """Boiler flow target. Only the cloud reports it (often empty or 0 while
    the boiler is idle), the local API never does — off by default."""

    _key = "targetTemp"
    _attr_icon = "mdi:thermometer-auto"
    _attr_device_class = "temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_entity_registry_enabled_default = False

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.heater_name} Целевая"


class MhHeaterPressureSensor(MhHeaterSensor):
    _key = "pressure"
    _attr_icon = "mdi:gauge"
    _attr_device_class = "pressure"
    _attr_native_unit_of_measurement = UnitOfPressure.BAR

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.heater_name} Давление"


class MhHeaterModulationSensor(MhHeaterSensor):
    _key = "modulation"
    _attr_icon = "mdi:fire"
    _attr_native_unit_of_measurement = "%"

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.heater_name} Модуляция"

    @property
    def extra_state_attributes(self):
        heater = self.get_heater()
        return {
            "горелка_отопление": heater.get("burnerHeating", False),
            "горелка_гвс": heater.get("burnerWater", False),
            "температура_подачи": heater.get("flowTemp"),
            "температура_обратки": heater.get("returnTemp"),
        }


class MhEnvTempSensor(MhEnvEntity, SensorEntity):
    """Environment temperature sensor"""
    
    _attr_device_class = "temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:thermometer"

    @property
    def name(self) -> str:
        env_type = self.get_env().get("type", "")
        type_map = {
            "room_temperature": "Помещение",
            "circuit_temperature": "Контур",
            "boiler_temperature": "Бойлер",
            "temperature": "Температура"
        }
        type_name = type_map.get(env_type, "Температура")
        return f"{self._mh_name} {self.env_name} {type_name}"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}env{self.env_id}_temp"

    @property
    def native_value(self) -> float | None:
        return self.get_env().get("value")

    @property
    def extra_state_attributes(self) -> dict:
        e = self.get_env()
        return {
            "целевая_температура": e.get("target"),
            "запрос_тепла": e.get("demand", False),
            "тип_среды": e.get("type", ""),
            "код_статуса": e.get("severity", 1),
            "статус": e.get("severityDesc", ""),
        }


class MhAdditionalTempSensor(MhEnvEntity, SensorEntity):
    """Additional temperature sensors that are not main environments"""
    
    _attr_device_class = "temperature"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:thermometer-lines"

    def __init__(
        self,
        coordinator: MhDataUpdateCoordinator,
        config_entry: MhConfigEntry,
        env: dict,
    ):
        super().__init__(coordinator, config_entry, env)
        self.env_type = env.get("type", "unknown")
        # Humidity and pressure envs used to be reported as °C.
        if self.env_type in HUMIDITY_ENV_TYPES:
            self._attr_device_class = SensorDeviceClass.HUMIDITY
            self._attr_native_unit_of_measurement = PERCENTAGE
            self._attr_icon = "mdi:water-percent"
        elif self.env_type in PRESSURE_ENV_TYPES:
            self._attr_device_class = SensorDeviceClass.PRESSURE
            self._attr_native_unit_of_measurement = UnitOfPressure.BAR
            self._attr_icon = "mdi:gauge"

    @property
    def name(self) -> str:
        type_map = {
            "outdoor_temperature": "Уличная",
            "water_temperature": "Вода",
            "floor_temperature": "Теплый пол",
            "return_temperature": "Обратка",
            "flow_temperature": "Подача",
            "humidity": "Влажность",
            "room_humidity": "Влажность",
            "circuit_pressure": "Давление",
            "pressure": "Давление",
            "unknown": "Датчик"
        }
        type_name = type_map.get(self.env_type, self.env_type.replace("_", " ").title())
        return f"{self._mh_name} {self.env_name} {type_name}"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}env{self.env_id}_additional_temp"

    @property
    def native_value(self) -> float | None:
        return self.get_env().get("value")

    @property
    def extra_state_attributes(self) -> dict:
        e = self.get_env()
        return {
            "тип_датчика": e.get("type", ""),
            "код_статуса": e.get("severity", 1),
            "статус": e.get("severityDesc", ""),
            "id_датчика": self.env_id,
        }


class MhEngStateSensor(MhEngEntity, SensorEntity):
    """Engineering component state sensor"""
    
    _attr_icon = "mdi:cog"

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.eng_name} Состояние"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}eng{self.eng_id}_state"

    @property
    def native_value(self) -> str | None:
        eng = self.get_eng()
        turned_on = eng.get("turnedOn", False)
        return "Включено" if turned_on else "Выключено"

    @property
    def extra_state_attributes(self) -> dict:
        e = self.get_eng()
        return {
            "тип_оборудования": e.get("type", ""),
            "код_статуса": e.get("severity", 1),
            "статус": e.get("severityDesc", ""),
            "включено": e.get("turnedOn", False),
        }


# --- Source / local-only diagnostics ---


class MhActiveSourceSensor(MhEntity, SensorEntity):
    """Shows which API is currently feeding data: cloud / local / offline.

    Uses translation_key so the state value itself is localised via
    translations/<lang>.json (entity.sensor.active_source.state.*).
    """

    _attr_icon = "mdi:cloud-sync"
    _attr_translation_key = "active_source"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [SOURCE_CLOUD, SOURCE_LOCAL, SOURCE_OFFLINE]

    @property
    def name(self) -> str:
        return f"{self._mh_name} Источник данных"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}active_source"

    @property
    def native_value(self) -> str:
        return getattr(self.coordinator, "active_source", SOURCE_OFFLINE)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "локальный_включен": getattr(self.coordinator, "local_enabled", False),
            "только_локально": getattr(self.coordinator, "local_only", False),
        }


class _LocalAttrSensor(MhEntity, SensorEntity):
    """Base for sensors that read fields from data['_local']."""

    _local_key: str = ""

    @property
    def _local(self) -> dict:
        return ((self.coordinator.data or {}).get("_local") or {})

    @property
    def native_value(self):
        return self._local.get(self._local_key)


class MhSimBalanceSensor(_LocalAttrSensor):
    _local_key = "gsmBalance"
    _attr_icon = "mdi:cash"
    _attr_native_unit_of_measurement = "RUB"

    @property
    def name(self) -> str:
        return f"{self._mh_name} Баланс SIM"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}sim_balance"


class MhGsmSignalSensor(_LocalAttrSensor):
    _local_key = "gsmRssi"
    _attr_icon = "mdi:signal"

    @property
    def name(self) -> str:
        return f"{self._mh_name} Сигнал GSM"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}gsm_signal"


class MhWifiSsidSensor(_LocalAttrSensor):
    _local_key = "wifiSsid"
    _attr_icon = "mdi:wifi"

    @property
    def name(self) -> str:
        return f"{self._mh_name} WiFi SSID"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}wifi_ssid"


class MhCurrentModeSensor(MhEntity, SensorEntity):
    """Currently active heating mode or schedule, by name.

    Reads from the local _local block. Shows mode name (e.g. "Дома", "Лето")
    when a manual mode is selected, or "📅 <schedule-name>" (e.g. "📅 день-ночь")
    when a schedule is active. Falls back to "Не выбран" when neither is set.

    Available only when local mode is enabled (cloud API does not expose this).
    """

    _attr_icon = "mdi:home-thermometer"

    @property
    def name(self) -> str:
        return f"{self._mh_name} Текущий режим"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}current_mode"

    @property
    def _local(self) -> dict:
        return ((self.coordinator.data or {}).get("_local") or {})

    @property
    def native_value(self) -> str | None:
        local = self._local
        h_mode = local.get("hMode")
        sched = local.get("sched")

        if h_mode:
            for m in local.get("hModes") or []:
                if m.get("i") == h_mode:
                    return m.get("n")
            return f"Режим #{h_mode}"
        if sched:
            for s in local.get("scheds") or []:
                if s.get("i") == sched:
                    return f"📅 {s.get('n')}"
            return f"Расписание #{sched}"
        return "Не выбран"

    @property
    def extra_state_attributes(self) -> dict:
        local = self._local
        return {
            "id_режима": local.get("hMode"),
            "id_расписания": local.get("sched"),
            "доступные_режимы": [
                m.get("n") for m in (local.get("hModes") or [])
            ],
            "доступные_расписания": [
                s.get("n") for s in (local.get("scheds") or [])
            ],
        }