"""Discrete inputs of the controller (DIO1…DIO4, wireless contacts) as sensors.

They come from /api/getSensors, a separate request to a slow controller, so
they are read once a minute, and not at all when there are none or every one
of these entities is disabled.
"""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import (
    CONF_NAME,
    DEFAULT_NAME,
    DOMAIN,
    MANUFACTURER,
    MISSES_BEFORE_ERROR,
    VERSION,
)
from .local_api import LocalApiError, MhLocalApiClient, describe_error, discrete_inputs

_LOGGER = logging.getLogger(__package__)

INPUTS_POLL_SECONDS = 60


class MhInputsCoordinator(DataUpdateCoordinator[dict[Any, dict[str, Any]]]):
    """Polls /api/getSensors; data = {sensor id: {"name", "type", "on"}}."""

    def __init__(self, hass: HomeAssistant, entry, local_client: MhLocalApiClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{entry.title} inputs",
            update_interval=timedelta(seconds=INPUTS_POLL_SECONDS),
        )
        self._local = local_client
        self._misses = 0

    async def _async_update_data(self) -> dict[Any, dict[str, Any]]:
        try:
            answer = await self._local.async_get_sensors()
        except LocalApiError as err:
            if err.status == 404:
                return {}  # firmware without this request: no inputs
            self._misses += 1
            if self.data is not None and self._misses < MISSES_BEFORE_ERROR:
                return self.data
            raise UpdateFailed(f"inputs: {describe_error(err)}") from err
        self._misses = 0
        return discrete_inputs(answer)


@callback
def async_setup_inputs(coordinator, entry, device_key: str, async_add_entities) -> None:
    """Add the inputs now, or when the controller answers for the first time."""
    inputs: MhInputsCoordinator | None = getattr(coordinator, "inputs", None)
    if inputs is None:
        return

    def _entities() -> list[MhInputBinarySensor]:
        return [
            MhInputBinarySensor(inputs, entry, input_id, info, device_key)
            for input_id, info in inputs.data.items()
        ]

    if inputs.data is not None:
        async_add_entities(_entities())
        return

    waiting: list = []

    @callback
    def _stop_waiting() -> None:
        # without this listener nothing polls a controller that has no inputs
        while waiting:
            waiting.pop()()

    @callback
    def _first_answer() -> None:
        if inputs.data is not None:
            _stop_waiting()
            async_add_entities(_entities())

    waiting.append(inputs.async_add_listener(_first_answer))
    entry.async_on_unload(_stop_waiting)


class MhInputBinarySensor(CoordinatorEntity[MhInputsCoordinator], BinarySensorEntity):
    """On = «СРАБОТКА» in the controller's web UI.

    No device class: only the owner knows whether a leak sensor, a door or a
    UPS relay is wired there (it can be chosen in the entity's settings).
    """

    _attr_icon = "mdi:electric-switch"

    def __init__(self, inputs, entry, input_id: Any, info: dict, device_key: str) -> None:
        super().__init__(inputs)
        self._input_id = input_id
        base = entry.data.get(CONF_NAME, DEFAULT_NAME)
        self._attr_name = f"{base} {info['name'] or f'Вход {input_id}'}"
        self._attr_unique_id = f"{device_key}input{input_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_key)},
            name=base,
            manufacturer=MANUFACTURER,
            model=VERSION,
        )

    @property
    def is_on(self) -> bool | None:
        return ((self.coordinator.data or {}).get(self._input_id) or {}).get("on")

    @property
    def extra_state_attributes(self) -> dict:
        on = self.is_on
        return {
            "номер_датчика": self._input_id,
            "на_контроллере": None if on is None else ("СРАБОТКА" if on else "НОРМА"),
        }
