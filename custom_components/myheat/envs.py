"""Which Home Assistant entities an environment ("среда") gets.

MyHeat lists every value of a zone as an environment: room and circuit
temperatures with a goal, but also plain probes (boiler room, return pipe),
outdoor temperature, pressure and humidity. Only the controlled ones become
thermostats or hot water; the rest are sensors only.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .api import (
    ENV_TYPE_BOILER_TEMPERATURE,
    ENV_TYPE_DHW_TEMPERATURE,
    ENV_TYPE_OUTDOOR_TEMPERATURE,
    HUMIDITY_ENV_TYPES,
    PRESSURE_ENV_TYPES,
)
from .const import DOMAIN
from .coordinator import MhConfigEntry
from .entity import stable_device_key

_LOGGER = logging.getLogger(__package__)

PLATFORM_CLIMATE = "climate"
PLATFORM_WATER_HEATER = "water_heater"

WATER_HEATER_ENV_TYPES = (ENV_TYPE_BOILER_TEMPERATURE, ENV_TYPE_DHW_TEMPERATURE)
# Never a thermostat, whatever the controller says: a goal in bar or % makes
# no climate entity (vooon #239, #250).
VALUE_ONLY_ENV_TYPES = (
    *HUMIDITY_ENV_TYPES,
    *PRESSURE_ENV_TYPES,
    ENV_TYPE_OUTDOOR_TEMPERATURE,
)


def env_controlled(env: dict, local: dict | None) -> bool | None:
    """Whether the controller lets this environment be controlled.

    Only the controller knows (its web UI hides the goal of plain values);
    the cloud does not say. None = unknown: cloud only, or the controller
    did not answer yet.
    """
    if env.get("_readonly"):
        return False
    known = (local or {}).get("env_controlled") or {}
    return known.get(env.get("id"))


def env_platform(env: dict, local: dict | None) -> str | None:
    """"climate", "water_heater" or None (sensors only)."""
    if env_controlled(env, local) is False:
        return None
    env_type = env.get("type")
    if env_type in VALUE_ONLY_ENV_TYPES:
        return None
    if env_type in WATER_HEATER_ENV_TYPES:
        return PLATFORM_WATER_HEATER
    # Unknown controllability (cloud only) keeps the old behaviour: other
    # temperatures, common_temperature included, are thermostats.
    return PLATFORM_CLIMATE


def envs_for(data: dict | None, platform: str) -> list[dict[str, Any]]:
    data = data or {}
    local = data.get("_local")
    return [e for e in data.get("envs") or [] if env_platform(e, local) == platform]


@callback
def async_remove_value_only(
    hass: HomeAssistant, entry: MhConfigEntry, domain: str, data: dict | None
) -> None:
    """Drop thermostats / hot water entities older versions made for plain values.

    Only for environments that are known to be values now; an environment
    missing from this answer keeps its entity.
    """
    data = data or {}
    local = data.get("_local")
    registry = er.async_get(hass)
    base = stable_device_key(entry)
    for env in data.get("envs") or []:
        if env_platform(env, local) is not None:
            continue
        entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{base}env{env.get('id')}")
        if entity_id is None:
            continue
        _LOGGER.info(
            "Removing %s: «%s» is a plain value, it has a sensor instead",
            entity_id,
            env.get("name"),
        )
        registry.async_remove(entity_id)
