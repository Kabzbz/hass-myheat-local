"""Adds config flow for MyHeat."""

import logging
from typing import Any

from homeassistant.config_entries import (
    CONN_CLASS_CLOUD_POLL,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .api import MhApiClient
from .const import (
    CONF_API_KEY,
    CONF_BURNER_POLL_INTERVAL,
    CONF_CLOUD_TIMEOUT,
    CONF_GAS_RATE,
    CONF_GAS_RATE_MAX,
    CONF_GAS_RATE_MIN,
    CONF_DEVICE_ID,
    CONF_DEVICE_KEY,
    CONF_LOCAL_ENABLED,
    CONF_LOCAL_HOST,
    CONF_LOCAL_LOGIN,
    CONF_LOCAL_ONLY,
    CONF_LOCAL_PASSWORD,
    CONF_LOCAL_POLL_INTERVAL,
    CONF_LOCAL_PROTOCOL,
    CONF_LOCAL_TIMEOUT,
    CONF_NAME,
    CONF_USERNAME,
    DEFAULT_BURNER_POLL_INTERVAL,
    DEFAULT_CLOUD_TIMEOUT,
    DEFAULT_LOCAL_HOST,
    DEFAULT_LOCAL_LOGIN,
    DEFAULT_LOCAL_PASSWORD,
    DEFAULT_LOCAL_POLL_INTERVAL,
    DEFAULT_LOCAL_PROTOCOL,
    DEFAULT_LOCAL_TIMEOUT,
    DOMAIN,
    LOCAL_PROTOCOLS,
)
from .local_api import LocalApiError, MhLocalApiClient, describe_error

_LOGGER = logging.getLogger(__package__)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _units(hass: HomeAssistant) -> tuple[str, str]:
    """(seconds, m³/h) labels for the number boxes — HA doesn't translate them."""
    if (hass.config.language or "").startswith("ru"):
        return "с", "м³/ч"
    return "s", "m³/h"


def _seconds(minimum: int, maximum: int, unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum,
            max=maximum,
            step=1,
            mode=NumberSelectorMode.BOX,
            unit_of_measurement=unit,
        )
    )


def _gas_flow(unit: str) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=0, max=20, step=0.01, mode=NumberSelectorMode.BOX, unit_of_measurement=unit
        )
    )


def _suggested(value: Any) -> dict[str, Any]:
    """Pre-fill a gas box with the saved value; empty when it is not set."""
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    return {"suggested_value": number if number > 0 else None}


class MhFlowHandler(ConfigFlow, domain=DOMAIN):
    """Config flow for myheat."""

    VERSION = 2
    CONNECTION_CLASS = CONN_CLASS_CLOUD_POLL

    def __init__(self) -> None:
        super().__init__()
        self._auth: dict[str, Any] = {}
        self._local: dict[str, Any] = {}
        self._devices: list[dict[str, Any]] = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Expose the CONFIGURE button next to the integration."""
        return MhOptionsFlow()

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Started by the coordinator when the cloud keeps refusing the key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            username = (user_input.get(CONF_USERNAME) or "").strip()
            api_key = (user_input.get(CONF_API_KEY) or "").strip()
            devices = (
                await self._get_devices(username=username, api_key=api_key)
                if username and api_key
                else []
            )
            if not devices:
                errors["base"] = "invalid_auth"
            elif not any(d.get("id") == entry.data.get(CONF_DEVICE_ID) for d in devices):
                errors["base"] = "device_not_found"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data={**entry.data, CONF_USERNAME: username, CONF_API_KEY: api_key},
                )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME, default=entry.data.get(CONF_USERNAME, "")
                ): str,
                vol.Required(CONF_API_KEY): str,
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=schema, errors=errors
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: cloud auth + local-mode toggles.

        Cloud creds are validated HERE, before we move on. If the user picked
        "local only" we skip cloud validation entirely. Otherwise empty or
        wrong creds → error stays on this screen with the checkboxes/inputs
        preserved (instead of confusingly surfacing on the local step).
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            local_only = bool(user_input.get(CONF_LOCAL_ONLY))
            local_enabled = local_only or bool(user_input.get(CONF_LOCAL_ENABLED))

            self._local = {
                CONF_LOCAL_ENABLED: local_enabled,
                CONF_LOCAL_ONLY: local_only,
            }

            if local_only:
                # No cloud at all — skip cloud validation, go straight to local.
                self._auth = {CONF_USERNAME: "", CONF_API_KEY: ""}
                return await self.async_step_local()

            # Cloud is in use (cloud-only or hybrid) — validate cloud right now.
            username = (user_input.get(CONF_USERNAME) or "").strip()
            api_key = (user_input.get(CONF_API_KEY) or "").strip()

            if not username or not api_key:
                errors["base"] = "invalid_auth"
            else:
                devices = await self._get_devices(
                    username=username, api_key=api_key
                )
                if not devices:
                    errors["base"] = "invalid_auth"
                else:
                    self._auth = {
                        CONF_USERNAME: username,
                        CONF_API_KEY: api_key,
                    }
                    self._devices = devices
                    if local_enabled:
                        return await self.async_step_local()
                    return await self.async_step_device()

        return self._show_user_form(user_input, errors)

    def _show_user_form(
        self,
        user_input: dict[str, Any] | None,
        errors: dict[str, str],
    ) -> ConfigFlowResult:
        defaults = user_input or {}
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_USERNAME, default=defaults.get(CONF_USERNAME, "")
                ): str,
                vol.Optional(
                    CONF_API_KEY, default=defaults.get(CONF_API_KEY, "")
                ): str,
                vol.Optional(
                    CONF_LOCAL_ENABLED,
                    default=defaults.get(CONF_LOCAL_ENABLED, False),
                ): bool,
                vol.Optional(
                    CONF_LOCAL_ONLY, default=defaults.get(CONF_LOCAL_ONLY, False)
                ): bool,
            }
        )
        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2 (when local mode enabled): host + local creds, validate connectivity."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._local.update(
                {
                    CONF_LOCAL_HOST: user_input[CONF_LOCAL_HOST].strip(),
                    CONF_LOCAL_LOGIN: user_input[CONF_LOCAL_LOGIN],
                    CONF_LOCAL_PASSWORD: user_input[CONF_LOCAL_PASSWORD],
                    CONF_LOCAL_PROTOCOL: user_input.get(
                        CONF_LOCAL_PROTOCOL, DEFAULT_LOCAL_PROTOCOL
                    ),
                    CONF_LOCAL_POLL_INTERVAL: int(
                        user_input.get(
                            CONF_LOCAL_POLL_INTERVAL, DEFAULT_LOCAL_POLL_INTERVAL
                        )
                    ),
                    CONF_LOCAL_TIMEOUT: int(
                        user_input.get(CONF_LOCAL_TIMEOUT, DEFAULT_LOCAL_TIMEOUT)
                    ),
                    CONF_BURNER_POLL_INTERVAL: int(
                        user_input.get(
                            CONF_BURNER_POLL_INTERVAL, DEFAULT_BURNER_POLL_INTERVAL
                        )
                    ),
                }
            )

            ok = await self._probe_local(
                host=self._local[CONF_LOCAL_HOST],
                login=self._local[CONF_LOCAL_LOGIN],
                password=self._local[CONF_LOCAL_PASSWORD],
                protocol=self._local[CONF_LOCAL_PROTOCOL],
                timeout=self._local[CONF_LOCAL_TIMEOUT],
            )
            if not ok:
                errors["base"] = "cannot_connect_local"
            else:
                if self._local[CONF_LOCAL_ONLY]:
                    return await self._finish_local_only()
                # Cloud was already validated on step 1 — devices are in
                # self._devices, just proceed to device-pick step.
                return await self.async_step_device()

        sec, _flow = _units(self.hass)
        schema = vol.Schema(
            {
                vol.Required(CONF_LOCAL_HOST, default=DEFAULT_LOCAL_HOST): str,
                vol.Required(CONF_LOCAL_LOGIN, default=DEFAULT_LOCAL_LOGIN): str,
                vol.Required(
                    CONF_LOCAL_PASSWORD, default=DEFAULT_LOCAL_PASSWORD
                ): PASSWORD,
                vol.Optional(
                    CONF_LOCAL_PROTOCOL, default=DEFAULT_LOCAL_PROTOCOL
                ): vol.In(LOCAL_PROTOCOLS),
                vol.Optional(
                    CONF_LOCAL_POLL_INTERVAL, default=DEFAULT_LOCAL_POLL_INTERVAL
                ): _seconds(15, 600, sec),
                vol.Optional(
                    CONF_LOCAL_TIMEOUT, default=DEFAULT_LOCAL_TIMEOUT
                ): _seconds(10, 120, sec),
                vol.Optional(
                    CONF_BURNER_POLL_INTERVAL, default=DEFAULT_BURNER_POLL_INTERVAL
                ): _seconds(5, 300, sec),
            }
        )
        return self.async_show_form(
            step_id="local", data_schema=schema, errors=errors
        )

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 3 (cloud or hybrid): pick a cloud device."""
        if not user_input:
            devices = [f"{v['id']} - {v['name']} - {v['city']}" for v in self._devices]
            return self.async_show_form(
                step_id="device",
                data_schema=vol.Schema(
                    {
                        vol.Required(CONF_NAME): str,
                        vol.Required(CONF_DEVICE_ID): vol.In(devices),
                    }
                ),
            )

        device_id = int(user_input[CONF_DEVICE_ID].strip().split(" ")[0])
        unique_id = f"myheat{device_id}"

        data = {
            CONF_NAME: user_input[CONF_NAME],
            CONF_USERNAME: self._auth[CONF_USERNAME],
            CONF_API_KEY: self._auth[CONF_API_KEY],
            CONF_DEVICE_ID: device_id,
            CONF_DEVICE_KEY: str(device_id),
            **self._local,
        }
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=user_input[CONF_NAME], data=data)

    async def _finish_local_only(self) -> ConfigFlowResult:
        """Create entry without cloud account (local-only install).

        Fetches the controller serial via /api/getState so that the entry
        gets a stable CONF_DEVICE_KEY — entities will then survive a
        delete-and-recreate of the entry without renaming.
        """
        host = self._local[CONF_LOCAL_HOST]
        serial = await self._fetch_local_serial()
        device_key = f"local_{serial}" if serial else f"local_host_{host}"
        unique_id = f"myheat_{device_key}"
        data = {
            CONF_NAME: f"MyHeat ({host})",
            CONF_USERNAME: "",
            CONF_API_KEY: "",
            CONF_DEVICE_ID: 0,
            CONF_DEVICE_KEY: device_key,
            **self._local,
        }
        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=data[CONF_NAME], data=data)

    async def _fetch_local_serial(self) -> str | None:
        """Best-effort call to /api/getState to grab the controller serial."""
        try:
            session = async_create_clientsession(self.hass)
            client = MhLocalApiClient(
                host=self._local[CONF_LOCAL_HOST],
                login=self._local[CONF_LOCAL_LOGIN],
                password=self._local[CONF_LOCAL_PASSWORD],
                session=session,
                protocol=self._local.get(CONF_LOCAL_PROTOCOL, DEFAULT_LOCAL_PROTOCOL),
                timeout=int(
                    self._local.get(CONF_LOCAL_TIMEOUT, DEFAULT_LOCAL_TIMEOUT)
                ),
            )
            state = await client.async_get_state()
            serial = state.get("serial")
            return str(serial) if serial else None
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "failed to fetch local serial (%s); falling back to host-based key",
                describe_error(err),
            )
            return None

    async def _get_devices(self, username: str, api_key: str) -> list[Any]:
        """Validate cloud creds by fetching device list."""
        try:
            session = async_create_clientsession(self.hass)
            client = MhApiClient(
                username=username,
                api_key=api_key,
                device_id=None,
                session=session,
            )
            result = await client.async_get_devices()
            return result["devices"]
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "could not get the MyHeat device list: %s", describe_error(err)
            )
            return []

    async def _probe_local(
        self,
        *,
        host: str,
        login: str,
        password: str,
        protocol: str = DEFAULT_LOCAL_PROTOCOL,
        timeout: int = DEFAULT_LOCAL_TIMEOUT,
    ) -> bool:
        """Verify the controller is reachable and credentials are accepted."""
        try:
            session = async_create_clientsession(self.hass)
            client = MhLocalApiClient(
                host=host,
                login=login,
                password=password,
                session=session,
                protocol=protocol,
                timeout=timeout,
            )
            await client.async_login()
            return True
        except (LocalApiError, ValueError) as err:
            _LOGGER.warning("local controller probe failed: %s", describe_error(err))
            return False


class MhOptionsFlow(OptionsFlow):
    """CONFIGURE button: change local-API settings without re-creating the entry.

    Writes straight into entry.data (not entry.options) because the whole
    integration reads its config from entry.data — then reloads the entry
    so the coordinator picks up the new clients/intervals immediately.

    Cloud credentials (login / api key / device) are intentionally NOT
    editable here: changing them means a different account/device, which
    is a new integration, not an option.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        data = dict(entry.data)
        has_cloud = bool(data.get(CONF_USERNAME)) and bool(data.get(CONF_API_KEY))
        errors: dict[str, str] = {}

        if user_input is not None:
            local_only = bool(user_input.get(CONF_LOCAL_ONLY))
            local_enabled = local_only or bool(user_input.get(CONF_LOCAL_ENABLED))
            gas_min = float(user_input.get(CONF_GAS_RATE_MIN) or 0)
            gas_max = float(user_input.get(CONF_GAS_RATE_MAX) or 0)

            if local_only is False and not has_cloud:
                # Entry was created as local-only (no cloud creds) — can't
                # switch to cloud/hybrid from here.
                errors["base"] = "cloud_creds_required"
            elif (gas_min > 0) != (gas_max > 0) or gas_max < gas_min:
                errors["base"] = "gas_range_invalid"
            elif local_enabled:
                ok = await self._probe_local(user_input)
                if not ok:
                    errors["base"] = "cannot_connect_local"

            if not errors:
                data.update(
                    {
                        CONF_LOCAL_ENABLED: local_enabled,
                        CONF_LOCAL_ONLY: local_only,
                        CONF_LOCAL_HOST: (user_input.get(CONF_LOCAL_HOST) or "").strip(),
                        CONF_LOCAL_LOGIN: user_input.get(CONF_LOCAL_LOGIN, ""),
                        CONF_LOCAL_PASSWORD: user_input.get(CONF_LOCAL_PASSWORD, ""),
                        CONF_LOCAL_PROTOCOL: user_input.get(
                            CONF_LOCAL_PROTOCOL, DEFAULT_LOCAL_PROTOCOL
                        ),
                        CONF_LOCAL_POLL_INTERVAL: int(
                            user_input.get(
                                CONF_LOCAL_POLL_INTERVAL, DEFAULT_LOCAL_POLL_INTERVAL
                            )
                        ),
                        CONF_LOCAL_TIMEOUT: int(
                            user_input.get(CONF_LOCAL_TIMEOUT, DEFAULT_LOCAL_TIMEOUT)
                        ),
                        CONF_BURNER_POLL_INTERVAL: int(
                            user_input.get(
                                CONF_BURNER_POLL_INTERVAL, DEFAULT_BURNER_POLL_INTERVAL
                            )
                        ),
                        CONF_GAS_RATE: float(user_input.get(CONF_GAS_RATE) or 0),
                        CONF_GAS_RATE_MIN: gas_min,
                        CONF_GAS_RATE_MAX: gas_max,
                    }
                )
                if has_cloud:
                    data[CONF_CLOUD_TIMEOUT] = int(
                        user_input.get(CONF_CLOUD_TIMEOUT, DEFAULT_CLOUD_TIMEOUT)
                    )
                # async_update_entry fires the entry's update listener, which
                # reloads the integration — no explicit reload needed here.
                self.hass.config_entries.async_update_entry(entry, data=data)
                return self.async_create_entry(title="", data={})

        current = user_input or data
        sec, flow = _units(self.hass)
        fields = (
            {
                vol.Optional(
                    CONF_CLOUD_TIMEOUT,
                    default=int(current.get(CONF_CLOUD_TIMEOUT) or DEFAULT_CLOUD_TIMEOUT),
                ): _seconds(5, 60, sec),
            }
            if has_cloud
            else {}
        )
        schema = vol.Schema(
            {
                **fields,
                vol.Optional(
                    CONF_LOCAL_ENABLED,
                    default=bool(current.get(CONF_LOCAL_ENABLED, False)),
                ): bool,
                vol.Optional(
                    CONF_LOCAL_ONLY,
                    default=bool(current.get(CONF_LOCAL_ONLY, False)),
                ): bool,
                vol.Optional(
                    CONF_LOCAL_HOST,
                    default=current.get(CONF_LOCAL_HOST) or DEFAULT_LOCAL_HOST,
                ): str,
                vol.Optional(
                    CONF_LOCAL_LOGIN,
                    default=current.get(CONF_LOCAL_LOGIN) or DEFAULT_LOCAL_LOGIN,
                ): str,
                vol.Optional(
                    CONF_LOCAL_PASSWORD,
                    default=current.get(CONF_LOCAL_PASSWORD) or DEFAULT_LOCAL_PASSWORD,
                ): PASSWORD,
                vol.Optional(
                    CONF_LOCAL_PROTOCOL,
                    default=current.get(CONF_LOCAL_PROTOCOL) or DEFAULT_LOCAL_PROTOCOL,
                ): vol.In(LOCAL_PROTOCOLS),
                vol.Optional(
                    CONF_LOCAL_POLL_INTERVAL,
                    default=int(
                        current.get(CONF_LOCAL_POLL_INTERVAL) or DEFAULT_LOCAL_POLL_INTERVAL
                    ),
                ): _seconds(15, 600, sec),
                vol.Optional(
                    CONF_LOCAL_TIMEOUT,
                    default=int(current.get(CONF_LOCAL_TIMEOUT) or DEFAULT_LOCAL_TIMEOUT),
                ): _seconds(10, 120, sec),
                vol.Optional(
                    CONF_BURNER_POLL_INTERVAL,
                    default=int(
                        current.get(CONF_BURNER_POLL_INTERVAL)
                        or DEFAULT_BURNER_POLL_INTERVAL
                    ),
                ): _seconds(5, 300, sec),
                # suggested (not default) values: an emptied box means "not set"
                vol.Optional(
                    CONF_GAS_RATE, description=_suggested(current.get(CONF_GAS_RATE))
                ): _gas_flow(flow),
                vol.Optional(
                    CONF_GAS_RATE_MIN,
                    description=_suggested(current.get(CONF_GAS_RATE_MIN)),
                ): _gas_flow(flow),
                vol.Optional(
                    CONF_GAS_RATE_MAX,
                    description=_suggested(current.get(CONF_GAS_RATE_MAX)),
                ): _gas_flow(flow),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)

    async def _probe_local(self, user_input: dict[str, Any]) -> bool:
        try:
            session = async_create_clientsession(self.hass)
            client = MhLocalApiClient(
                host=(user_input.get(CONF_LOCAL_HOST) or "").strip(),
                login=user_input.get(CONF_LOCAL_LOGIN, ""),
                password=user_input.get(CONF_LOCAL_PASSWORD, ""),
                session=session,
                protocol=user_input.get(CONF_LOCAL_PROTOCOL, DEFAULT_LOCAL_PROTOCOL),
                timeout=int(user_input.get(CONF_LOCAL_TIMEOUT, DEFAULT_LOCAL_TIMEOUT)),
            )
            await client.async_login()
            return True
        except (LocalApiError, ValueError) as err:
            _LOGGER.warning(
                "local controller probe failed (options flow): %s", describe_error(err)
            )
            return False
