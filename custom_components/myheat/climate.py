"""Climate platform for MyHeat."""

from homeassistant.components.climate import (
    PRESET_AWAY,
    PRESET_ECO,
    PRESET_HOME,
    PRESET_NONE,
    PRESET_SLEEP,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MhConfigEntry, MhDataUpdateCoordinator
from .entity import MhEnvEntity
from .envs import (
    PLATFORM_CLIMATE,
    WATER_HEATER_ENV_TYPES,  # noqa: F401  (kept for old imports)
    async_remove_value_only,
    envs_for,
)
from .modes import (
    SCHEDULE_PREFIX,  # noqa: F401  (kept for old imports)
    async_switch_mode,
    current_mode,
    mode_table,
    positive_int,
)

# HA 2026.11 renamed the temperature members to native_* (the old names warn
# and stop working in 2027.11); older HA, still supported, has only the old ones.
_NATIVE = hasattr(ClimateEntity, "native_target_temperature")

# Cloud-only installs have no way to read the controller's mode list, so they
# keep the historical fixed mapping. Mode ids are user-configurable on the
# controller, so with the local API enabled the real list is used instead.
PRESET_TO_ID = {
    PRESET_AWAY: 3,
    PRESET_ECO: 2,
    PRESET_HOME: 1,
    PRESET_NONE: 0,
    PRESET_SLEEP: 4,
}

# The controller keeps half degrees (a goal of 22.5 °C set in the MyHeat app
# stays 22.5); its own web UI offers whole degrees only.
TARGET_STEP = 0.5


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MhConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Setup climate platform."""
    coordinator: MhDataUpdateCoordinator = entry.runtime_data
    async_remove_value_only(hass, entry, "climate", coordinator.data)
    async_add_entities(
        [
            MhEnvClimate(coordinator, entry, env)
            for env in envs_for(coordinator.data, PLATFORM_CLIMATE)
        ]
    )


def _temp_limits(env: dict) -> tuple[float, float]:
    """Min/max target temperature by environment type (and name as a hint)."""
    env_type = env.get("type", "")
    env_name = (env.get("name") or "").lower()
    if "бойлер" in env_name or "гвс" in env_name or env_type == "boiler_temperature":
        return 20, 60
    if "пол" in env_name or env_type == "floor_temperature":
        return 15, 45
    if "контур" in env_name or "отоплен" in env_name or env_type == "circuit_temperature":
        return 20, 85
    if "помещен" in env_name or "комнат" in env_name or env_type == "room_temperature":
        return 5, 30
    return 5, 85


_positive_int = positive_int  # kept for old imports


class MhEnvClimate(MhEnvEntity, ClimateEntity):
    """myheat Climate class."""

    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    )
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]
    _attr_target_temperature_step = TARGET_STEP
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
        self._attr_min_temp, self._attr_max_temp = _temp_limits(env)
        self._attr_preset_mode = PRESET_NONE
        self._attr_preset_modes = [PRESET_NONE]
        self._attr_hvac_mode = HVACMode.OFF
        self._attr_hvac_action = None
        self._target: float | None = None
        self._set_temperatures(None, None)
        # Fill state right away: otherwise after an HA restart the thermostat
        # shows "off" with no temperature until the next poll.
        self._update_from_data()

    @property
    def extra_state_attributes(self):
        """Return additional state attributes."""
        e = self.get_env()
        attrs = {
            "env_type": e.get("type", ""),
            "env_id": self.env_id,
            "demand": e.get("demand", False),
            "severity": e.get("severity", 1),
            "severity_desc": e.get("severityDesc", ""),
        }
        curve = self.active_curve_name()
        if curve:
            attrs["кривая"] = curve
        return attrs

    # --- presets = the controller's heating modes and schedules ---

    def _controller_presets(self) -> dict[str, tuple[str, int]] | None:
        """{preset name: ("mode"|"schedule", id)}, or None if not known."""
        return mode_table((self.coordinator.data or {}).get("_local"))

    def _update_presets(self) -> None:
        table = self._controller_presets()
        if table is not None:
            local = (self.coordinator.data or {}).get("_local")
            self._attr_preset_modes = [PRESET_NONE, *table]
            self._attr_preset_mode = current_mode(local, table) or PRESET_NONE
        elif self.coordinator.local_enabled:
            # Controller list not loaded yet: never offer the fixed mapping
            # here — its ids may point at a different mode on this controller.
            self._attr_preset_modes = [PRESET_NONE]
            self._attr_preset_mode = None
        else:
            self._attr_preset_modes = list(PRESET_TO_ID)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Switch the controller's heating mode / schedule."""
        table = self._controller_presets()
        api = self.coordinator.api
        if preset_mode == PRESET_NONE:
            await async_switch_mode(api, None)
        elif table is not None:
            target = table.get(preset_mode)
            if target is None:
                raise ServiceValidationError(f"Неизвестный режим: {preset_mode}")
            await async_switch_mode(api, target)
        elif not self.coordinator.local_enabled and preset_mode in PRESET_TO_ID:
            await api.async_set_heating_mode(mode_id=PRESET_TO_ID[preset_mode])
        else:
            raise ServiceValidationError(
                "Список режимов контроллера ещё не загружен, попробуйте позже"
            )
        self._attr_preset_mode = preset_mode
        self.async_write_ha_state()
        # The mode list/current mode comes from the local API; re-read it now
        # instead of waiting for the 10-minute background refresh.
        self.coordinator.mark_local_stale()
        await self.coordinator.async_request_refresh()

    # --- temperature / hvac ---

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target hvac mode."""
        if hvac_mode == HVACMode.OFF:
            goal = None
        else:
            goal = self._target
            if goal is None:
                goal = 24  # some reasonable value to turn the heater on
        # changeMode=1 writes the goal into the active mode/schedule;
        # 0 (turning off) resets it to «Режим не выбран», as the web UI does.
        await self.coordinator.api.async_set_env_goal(
            obj_id=self.env_id, goal=goal, change_mode=goal is not None
        )
        await self.coordinator.async_request_refresh()

    async def async_set_temperature(self, **kwargs) -> None:
        """Set new target temperature."""
        goal = kwargs.get("temperature", 0.0)
        await self.coordinator.api.async_set_env_goal(
            obj_id=self.env_id, goal=goal, change_mode=True
        )
        await self.coordinator.async_request_refresh()

    def _set_temperatures(self, current: float | None, target: float | None) -> None:
        self._target = target
        if _NATIVE:
            self._attr_native_current_temperature = current
            self._attr_native_target_temperature = target
        else:
            self._attr_current_temperature = current
            self._attr_target_temperature = target

    def _update_from_data(self) -> None:
        e = self.get_env()
        if e:
            # The controller's own goal range wins; type-based rules otherwise.
            self._attr_min_temp, self._attr_max_temp = (
                self.controller_goal_limits() or _temp_limits(e)
            )
            target = e.get("target")
            self._set_temperatures(e.get("value"), target)
            # Heating by a curve has no manual goal, but the zone is on.
            on = target is not None or self.active_curve() is not None
            self._attr_hvac_action = (
                (HVACAction.HEATING if e.get("demand", False) else HVACAction.IDLE)
                if on
                else HVACAction.OFF
            )
            self._attr_hvac_mode = HVACMode.HEAT if on else HVACMode.OFF
        self._update_presets()

    @callback
    def _handle_coordinator_update(self):
        """Get the latest state from the thermostat."""
        self._update_from_data()
        self.async_write_ha_state()
