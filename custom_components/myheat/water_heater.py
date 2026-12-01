"""Water Heater platform for MyHeat."""

from typing import Any

from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
    STATE_ON,
    STATE_OFF,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import ENV_TYPE_BOILER_TEMPERATURE, ENV_TYPE_DHW_TEMPERATURE
from .coordinator import MhConfigEntry, MhDataUpdateCoordinator
from .entity import MhEnvEntity

WATER_HEATER_ENV_TYPES = (ENV_TYPE_BOILER_TEMPERATURE, ENV_TYPE_DHW_TEMPERATURE)

OPERATION_MODE_ON = STATE_ON
OPERATION_MODE_OFF = STATE_OFF

# HA 2026.11 renamed the temperature members to native_* (the old names warn
# and stop working in 2027.11); older HA, still supported, has only the old ones.
_NATIVE = hasattr(WaterHeaterEntity, "native_target_temperature")

# Goal for turning hot water on when no earlier goal is known (kept within the
# controller's limits, e.g. 40–65 °C).
DEFAULT_TURN_ON_GOAL = 45.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MhConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Setup water_heater platform."""
    coordinator: MhDataUpdateCoordinator = entry.runtime_data

    async_add_entities(
        [
            MhEnvWaterHeater(coordinator, entry, env)
            for env in coordinator.data.get("envs", [])
            if env.get("type") in WATER_HEATER_ENV_TYPES
            and not env.get("_readonly")
        ]
    )


class MhEnvWaterHeater(MhEnvEntity, WaterHeaterEntity):
    """myheat WaterHeater class."""

    # Translation key — values translated via translations/<lang>.json
    # under entity.water_heater.dhw.state.* (and ...state_attributes.operation.state.*)
    _attr_translation_key = "dhw"

    # No target_temperature_high/low: those describe a target *range*, and HA
    # then shows "7–85 °C" instead of the real setpoint. The allowed limits
    # are min_temp / max_temp.
    _attr_target_temperature_step = 0.5
    _attr_max_temp = 85.0
    _attr_min_temp = 7.0
    # _attr_precision: float

    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
        | WaterHeaterEntityFeature.ON_OFF
    )

    _attr_operation_list = [
        OPERATION_MODE_OFF,
        OPERATION_MODE_ON,
    ]

    if _NATIVE:
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    else:
        _attr_temperature_unit = UnitOfTemperature.CELSIUS

    def __init__(
        self,
        coordinator: MhDataUpdateCoordinator,
        config_entry: MhConfigEntry,
        env: dict,
    ):
        super().__init__(coordinator, config_entry, env)

        self._set_temperatures(None, None)
        # last goal seen while on: turning hot water back on restores it
        self._last_target: float | None = None
        # Fill state right away instead of showing "unknown" until the next poll.
        self._update_from_data()

    async def _async_set_goal(self, goal: float | None) -> None:
        # changeMode=1 writes the goal into the active mode/schedule;
        # 0 (turning off) resets it to «Режим не выбран», as the web UI does.
        await self.coordinator.api.async_set_env_goal(
            obj_id=self.env_id, goal=goal, change_mode=goal is not None
        )
        await self.coordinator.async_request_refresh()

    def _goal_for_turn_on(self) -> float:
        if self._last_target:
            return self._last_target
        return min(max(DEFAULT_TURN_ON_GOAL, self._attr_min_temp), self._attr_max_temp)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the water heater on."""
        await self._async_set_goal(self._goal_for_turn_on())

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the water heater off."""
        await self._async_set_goal(None)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        await self._async_set_goal(kwargs.get("temperature", 0.0))

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        """Set new target operation mode."""
        if operation_mode == OPERATION_MODE_OFF:
            await self._async_set_goal(None)
        elif operation_mode == OPERATION_MODE_ON:
            await self._async_set_goal(self._goal_for_turn_on())

    @property
    def extra_state_attributes(self) -> dict:
        e = self.get_env()
        return {
            "is_burning": e.get("demand", False),
        }

    def _set_temperatures(self, current: float | None, target: float | None) -> None:
        if _NATIVE:
            self._attr_native_current_temperature = current
            self._attr_native_target_temperature = target
        else:
            self._attr_current_temperature = current
            self._attr_target_temperature = target

    def _update_from_data(self) -> None:
        e = self.get_env()
        if not e:
            return
        limits = self.controller_goal_limits()
        if limits:
            # the controller's real range (e.g. 40–65 °C) instead of 7–85
            self._attr_min_temp, self._attr_max_temp = limits
        target = e.get("target")
        # None while off: a 0 here used to be sent back as a real goal by turn_on
        self._set_temperatures(e.get("value"), target)
        if target:
            self._last_target = target
        self._attr_current_operation = (
            OPERATION_MODE_ON if target is not None else OPERATION_MODE_OFF
        )

    @callback
    def _handle_coordinator_update(self):
        """Get the latest state from the thermostat."""
        self._update_from_data()
        self.async_write_ha_state()
