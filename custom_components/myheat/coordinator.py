from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import ENV_TYPE_OUTDOOR_TEMPERATURE, MhApiClient, RPCError
from .const import (  # noqa: F401
    CONF_LOCAL_ENABLED,
    CONF_LOCAL_ONLY,
    CONF_LOCAL_POLL_INTERVAL,
    DEFAULT_CLOUD_POLL_INTERVAL,
    DEFAULT_LOCAL_POLL_INTERVAL,
    DOMAIN,
    MISSES_BEFORE_ERROR,
    SOURCE_CLOUD,
    SOURCE_LOCAL,
    SOURCE_OFFLINE,
)
from .issues import CLOUD_DOWN, CLOUD_NO_DATA, MhIssues
from .local_api import (
    LocalApiError,
    MhLocalApiClient,
    as_number,
    describe_error,
    local_extras,
    translate_local_to_cloud,
)

_LOGGER = logging.getLogger(__package__)

SCAN_INTERVAL = timedelta(seconds=DEFAULT_CLOUD_POLL_INTERVAL)

# How often to background-refresh local /api/getState (Баланс SIM, Сигнал GSM,
# WiFi SSID, Контроллер: интернет) when the cloud is the active source.
LOCAL_STATE_REFRESH_SECONDS = 600  # 10 minutes

# The MyHeat API documents only err == 0 (success), no dedicated "bad key"
# code. A wrong key shows up as a proper JSON answer with err != 0, unlike
# network trouble; after this many such answers in a row (~5 min) HA asks
# the user to re-enter the key. Polling (and the local fallback) continue.
CLOUD_REFUSALS_BEFORE_REAUTH = 10

# Only the cloud knows the weather. The last value is good for a while after the
# source switches to the controller: it changes slowly.
OUTDOOR_KEEP_SECONDS = 3 * 3600

type MhConfigEntry = ConfigEntry[MhDataUpdateCoordinator]


class MhDataUpdateCoordinator(DataUpdateCoordinator[dict]):
    """Fetches data from the MyHeat cloud, with optional local fallback.

    Behaviour driven by entry.data:
      * local_enabled=False, local_only=False  -> cloud only (legacy)
      * local_enabled=True,  local_only=False  -> cloud first, fall back to
        local on cloud failure or when the cloud has no fresh controller
        data (dataActual=false); auto-recover when cloud is back
      * local_only=True                        -> local only (no cloud calls)

    Always exposes self.active_source ∈ {"cloud", "local", "offline"} so
    sensors can show what's currently feeding HA.
    """

    api: MhApiClient | None
    local_api: MhLocalApiClient | None
    active_source: str

    def __init__(
        self,
        hass: HomeAssistant,
        entry: MhConfigEntry,
        client: MhApiClient | None,
        local_client: MhLocalApiClient | None = None,
    ) -> None:
        self.api = client
        self.local_api = local_client
        self.active_source = SOURCE_OFFLINE
        self._local_only = bool(entry.data.get(CONF_LOCAL_ONLY))
        self._local_enabled = self._local_only or bool(
            entry.data.get(CONF_LOCAL_ENABLED)
        )
        # Cached _local block (Баланс SIM, GSM, WiFi, inet, serial) so that
        # local-only sensors keep working when the active source is cloud.
        self._local_cache: dict | None = None
        self._local_cache_at: float = 0.0
        # Fast local burner poller (burner.MhBurnerCoordinator), set in __init__.py
        self.burner = None
        # Discrete inputs (inputs.MhInputsCoordinator), set in __init__.py
        self.inputs = None
        self.issues = MhIssues(hass, entry, local_client)
        self._outdoor: float | None = None
        self._outdoor_at = 0.0
        self._force_local_read = False
        # consecutive cloud refusals (err != 0) -> ask the user for a new key
        self._cloud_refusals = 0
        self._reauth_started = False
        # the cloud is being used although it has no fresh controller data
        self._cloud_stale = False
        self._local_misses = 0  # failed local reads in a row
        self._cloud_interval = timedelta(seconds=DEFAULT_CLOUD_POLL_INTERVAL)
        self._local_interval = timedelta(
            seconds=int(
                entry.data.get(CONF_LOCAL_POLL_INTERVAL, DEFAULT_LOCAL_POLL_INTERVAL)
            )
        )
        initial_interval = (
            self._local_interval if self._local_only else self._cloud_interval
        )

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=initial_interval,
            always_update=True,
        )

    @property
    def local_enabled(self) -> bool:
        return self._local_enabled

    @property
    def local_only(self) -> bool:
        return self._local_only

    @property
    def device_flags(self) -> int:
        """Controller-wide flags (getObjState.deviceFlags), the freshest known.

        The burner poller reads them every few seconds; in cloud mode the
        main data has them only from the 10-minute local refresh.
        """
        obj = self.burner.fresh_obj_state() if self.burner is not None else None
        obj = obj or (self.data or {}).get("_local") or {}
        return int(obj.get("deviceFlags") or 0)

    @property
    def outdoor_temp(self) -> float | None:
        """Outdoor temperature, the last one known if it is not too old."""
        if time.monotonic() - self._outdoor_at > OUTDOOR_KEEP_SECONDS:
            return None
        return self._outdoor

    def _note_outdoor(self, data: dict) -> None:
        value: Any = data.get("weatherTemp")
        if value is None:
            value = next(
                (
                    e.get("value")
                    for e in data.get("envs") or []
                    if e.get("type") == ENV_TYPE_OUTDOOR_TEMPERATURE
                ),
                None,
            )
        outdoor = as_number(value)
        if outdoor is not None:
            self._outdoor, self._outdoor_at = outdoor, time.monotonic()

    @property
    def local_cache_at(self) -> float:
        """time.monotonic() of the data in data["_local"]; 0 = stale/never."""
        return self._local_cache_at

    def freshest_local(self) -> tuple[dict, float]:
        """The controller's own facts (modes, curves, equipment modes), the
        freshest known, with their time.monotonic().

        The burner poller re-reads getObjState every few seconds; without it
        (or while it fails) data["_local"] is used — in cloud mode that one
        is refreshed every 10 minutes and right after a write.
        """
        burner = self.burner
        obj = burner.fresh_obj_state() if burner is not None else None
        if obj is not None and burner.last_obj_at >= self._local_cache_at:
            return (
                {
                    "hMode": obj.get("hMode"),
                    "sched": obj.get("sched"),
                    "hModes": obj.get("hModes") or [],
                    "scheds": obj.get("scheds") or [],
                    **local_extras(obj),
                },
                burner.last_obj_at,
            )
        return ((self.data or {}).get("_local") or {}), self._local_cache_at

    async def _fetch_local(self) -> dict:
        """Read both /api/getState and /api/getObjState; return cloud-shaped dict.

        Also refreshes the local-state cache so cloud-mode polls reuse it.
        """
        if self.local_api is None:
            raise LocalApiError("local client is not configured")
        state = await self.local_api.async_get_state()
        obj_state = await self._get_obj_state()
        data = translate_local_to_cloud(state=state, obj_state=obj_state)
        self._local_cache = data["_local"]
        self._local_cache_at = time.monotonic()
        self._local_misses = 0
        return data

    def _keep_after_local_miss(self, err: LocalApiError) -> dict | None:
        """The previous local data, if this miss is still within a short streak.

        The controller often skips a single request; failing the whole update
        for it would log an error and blink every entity to "unavailable".
        """
        self._local_misses += 1
        if (
            self.active_source != SOURCE_LOCAL
            or self.data is None
            or self._local_misses >= MISSES_BEFORE_ERROR
        ):
            return None
        _LOGGER.debug(
            "controller missed an answer (%d in a row): %s",
            self._local_misses,
            describe_error(err),
        )
        return self.data

    async def _get_obj_state(self) -> dict:
        """getObjState, reusing the burner poller's fresh answer when possible.

        The burner poller already fetches the same data every few seconds;
        asking the (slow, flaky) controller twice is pointless. After a write
        (mark_local_stale) the controller is read directly once.
        """
        burner = self.burner
        if not self._force_local_read and burner is not None:
            cached = burner.fresh_obj_state()
            if cached is not None:
                return cached
        obj_state = await self.local_api.async_get_obj_state()
        self._force_local_read = False
        return obj_state

    def mark_local_stale(self) -> None:
        """Make the next update re-read the controller (e.g. after a write)."""
        self._local_cache_at = 0.0
        self._force_local_read = True

    async def _refresh_local_cache_if_due(self) -> None:
        """Background-poll the local controller if the cache is stale.

        Called from cloud-mode updates so that the local-only sensors
        (Баланс SIM / GSM / WiFi / Контроллер: интернет / Текущий режим)
        get fresh values without hammering the controller every 30 s.

        Fetches BOTH /api/getState (connectivity, SIM, WiFi) AND
        /api/getObjState (current mode/schedule + lookup tables), so the
        "Текущий режим" sensor stays accurate even in cloud mode.
        getObjState is small enough (~5 KB) to be fine once every 10 min.
        """
        if not self._local_enabled or self.local_api is None:
            return
        now = time.monotonic()
        if (
            self._local_cache is not None
            and (now - self._local_cache_at) < LOCAL_STATE_REFRESH_SECONDS
        ):
            return
        try:
            state = await self.local_api.async_get_state()
            obj_state = await self._get_obj_state()
        except LocalApiError as err:
            _LOGGER.debug("background local refresh failed: %s", describe_error(err))
            return
        translated = translate_local_to_cloud(state=state, obj_state=obj_state)
        self._local_cache = translated["_local"]
        self._local_cache_at = now

    def _apply_interval_for_source(self) -> None:
        """Adjust update_interval to match the currently active source."""
        target = (
            self._local_interval
            if self.active_source == SOURCE_LOCAL
            else self._cloud_interval
        )
        if self.update_interval != target:
            self.update_interval = target

    def _note_cloud_refusal(self, err: Exception) -> None:
        """Count err != 0 answers; start HA's re-auth flow after a streak."""
        if not isinstance(err, RPCError):
            self._cloud_refusals = 0  # network trouble is not a key problem
            return
        self._cloud_refusals += 1
        if (
            self._cloud_refusals >= CLOUD_REFUSALS_BEFORE_REAUTH
            and not self._reauth_started
            and self.config_entry is not None
        ):
            self._reauth_started = True
            _LOGGER.warning(
                "MyHeat cloud refused %d requests in a row — asking to re-enter the API key",
                self._cloud_refusals,
            )
            self.config_entry.async_start_reauth(self.hass)

    async def _use_cloud(self, data: dict, *, refresh_local: bool = True) -> dict:
        """Make the cloud answer the active source."""
        if self.active_source == SOURCE_LOCAL:
            _LOGGER.info("Switched back to CLOUD source")
        self.active_source = SOURCE_CLOUD
        self._apply_interval_for_source()
        # Once per streak, instead of a warning from every entity on every update
        stale = not data.get("dataActual")
        if stale and not self._cloud_stale:
            _LOGGER.warning(
                "MyHeat cloud has no fresh data from the controller (dataActual=false)"
            )
        elif not stale and self._cloud_stale:
            _LOGGER.info("MyHeat cloud has fresh controller data again")
        self._cloud_stale = stale
        # Even in cloud mode, refresh local-state cache every 10 min
        # so that Баланс SIM/GSM/WiFi/inet sensors keep showing values.
        if refresh_local:
            await self._refresh_local_cache_if_due()
        if self._local_cache is not None:
            # new dict: never modify the client's response in place
            data = {**data, "_local": self._local_cache}
        return data

    async def _async_update_data(self) -> dict:
        """One poll, then the lasting problems for HA's Repairs.

        Checked here and not in a listener: HA stops calling listeners after
        the first failure in a row, which is when the problems last.
        """
        try:
            data = await self._async_poll()
            self._note_outdoor(data)
            return data
        finally:
            local = self._local_cache or {}
            balance = local.get("gsmBalance")
            self.issues.check(self.device_flags, balance)

    async def _async_poll(self) -> dict:
        """Update via cloud first; fall back to local if enabled."""
        if self._local_only:
            try:
                data = await self._fetch_local()
                self.active_source = SOURCE_LOCAL
                self._apply_interval_for_source()
                return data
            except LocalApiError as err:
                if (kept := self._keep_after_local_miss(err)) is not None:
                    return kept
                self.active_source = SOURCE_OFFLINE
                raise UpdateFailed(f"local: {describe_error(err)}") from err

        can_use_local = self._local_enabled and self.local_api is not None
        # Try cloud
        cloud_err: Exception | None = None
        stale_cloud: dict | None = None
        if self.api is not None:
            try:
                data = await self.api.async_get_device_info(local_fallback=False)
            except Exception as err:  # noqa: BLE001 — cloud client raises many types
                cloud_err = err
                # the client has already warned (once per outage) with the reason
                _LOGGER.debug("cloud poll failed: %s", describe_error(err))
                self._note_cloud_refusal(err)
                # a refused key has its own dialog in HA (re-authentication)
                self.issues.note_cloud(None if isinstance(err, RPCError) else CLOUD_DOWN)
            else:
                self._cloud_refusals = 0
                self.issues.note_cloud(None if data.get("dataActual") else CLOUD_NO_DATA)
                if data.get("dataActual") or not can_use_local:
                    return await self._use_cloud(data)
                # The cloud answers but has heard nothing from the controller
                # for 20+ minutes; the controller may still be reachable here.
                stale_cloud = data

        if stale_cloud is not None:
            cloud_why = "no fresh data from the controller"
        else:
            cloud_why = describe_error(cloud_err) if cloud_err else "not configured"
        # Cloud failed or is stale; try local fallback if user enabled it
        if can_use_local:
            try:
                data = await self._fetch_local()
            except LocalApiError as err:
                if (kept := self._keep_after_local_miss(err)) is not None:
                    return kept  # recent controller data beats stale cloud
                if stale_cloud is not None:
                    # old cloud data is still better than none; the local
                    # cache was just tried, don't ask the controller again
                    _LOGGER.debug("local fallback failed: %s", describe_error(err))
                    return await self._use_cloud(stale_cloud, refresh_local=False)
                self.active_source = SOURCE_OFFLINE
                raise UpdateFailed(
                    f"both cloud and local failed (cloud: {cloud_why}; "
                    f"local: {describe_error(err)})"
                ) from err
            if self.active_source != SOURCE_LOCAL:
                _LOGGER.info("Switched to LOCAL source (cloud: %s)", cloud_why)
            self.active_source = SOURCE_LOCAL
            self._apply_interval_for_source()
            return data

        self.active_source = SOURCE_OFFLINE
        raise UpdateFailed(f"cloud: {cloud_why}")
