"""Select platform for MyHeat: heating mode, equipment modes, heating curves."""

from __future__ import annotations

import time

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import MhConfigEntry, MhDataUpdateCoordinator
from .entity import MhEngEntity, MhEntity, MhEnvEntity
from .envs import PLATFORM_CLIMATE, env_platform
from .local_api import ENG_MODE_AUTO, ENG_MODE_OFF, ENG_MODE_ON
from .modes import NOT_SELECTED, async_switch_mode, current_mode, mode_table, positive_int

# After a command the old choice may still come back for a while (the cloud
# hears from the controller with a delay). The command is shown until a newer
# controller answer arrives, the reported value matches it, or this passes.
PENDING_SECONDS = 180
# The controller's own answer counts as current for this long (the burner
# poller refreshes it every few seconds); older, the cloud's value is used.
LOCAL_FRESH_SECONDS = 120

NO_CURVE = "Без кривой"

ENG_LABELS = {ENG_MODE_AUTO: "Авто", ENG_MODE_OFF: "Выкл", ENG_MODE_ON: "Вкл"}
# as the controller's web UI labels valves: АВТО / ЗАКР / ОТКР
VALVE_LABELS = {ENG_MODE_AUTO: "Авто", ENG_MODE_OFF: "Закрыт", ENG_MODE_ON: "Открыт"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MhConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Setup select platform."""
    coordinator: MhDataUpdateCoordinator = entry.runtime_data
    data = coordinator.data or {}
    entities: list[SelectEntity] = []
    if coordinator.local_enabled:
        # the mode list exists only on the controller
        entities.append(MhHeatingModeSelect(coordinator, entry))
    entities.extend(MhEngModeSelect(coordinator, entry, eng) for eng in data.get("engs", []))
    with_curve: set = set()
    entities.extend(_new_curve_selects(coordinator, entry, with_curve))
    async_add_entities(entities)

    if coordinator.local_enabled:

        @callback
        def _add_late() -> None:
            # the controller did not answer at startup: curves come later
            if late := _new_curve_selects(coordinator, entry, with_curve):
                async_add_entities(late)

        entry.async_on_unload(coordinator.async_add_listener(_add_late))


def _new_curve_selects(coordinator, entry, added: set) -> list[SelectEntity]:
    """Curve selects for heating zones the controller allows a curve for."""
    data = coordinator.data or {}
    local = data.get("_local") or {}
    supported = local.get("env_curves") or {}
    new: list[SelectEntity] = []
    for env in data.get("envs", []):
        env_id = env.get("id")
        if (
            env_id in added
            or env_id not in supported
            or env_platform(env, local) != PLATFORM_CLIMATE
        ):
            continue
        added.add(env_id)
        new.append(MhEnvCurveSelect(coordinator, entry, env))
    return new


class _PendingChoice:
    """Shows a command at once; the controller's newer answer wins."""

    _pending: str | None = None
    _pending_at: float = 0.0

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        burner = getattr(self.coordinator, "burner", None)
        if burner is not None:
            # the fast poller re-reads the controller every few seconds
            self.async_on_remove(burner.async_add_listener(self._handle_coordinator_update))

    def _chosen(self, reported: str | None, reported_at: float | None) -> str | None:
        """`reported_at`: time.monotonic() of a controller answer, None for the cloud."""
        if self._pending is not None:
            newer = reported_at is not None and reported_at > self._pending_at
            expired = time.monotonic() - self._pending_at > PENDING_SECONDS
            if newer or expired or reported == self._pending:
                self._pending = None
            else:
                return self._pending
        return reported

    async def _async_done(self, option: str) -> None:
        self._pending, self._pending_at = option, time.monotonic()
        self.async_write_ha_state()
        coordinator = self.coordinator
        if coordinator.local_enabled:
            coordinator.mark_local_stale()
            burner = getattr(coordinator, "burner", None)
            if burner is not None:
                await burner.async_request_refresh()
        await coordinator.async_request_refresh()


class MhHeatingModeSelect(_PendingChoice, MhEntity, SelectEntity):
    """The controller's heating mode or schedule; «Не выбран» resets it.

    The same choice as the presets of every thermostat, in one place (handy
    on a dashboard and for voice assistants).
    """

    _attr_icon = "mdi:home-clock-outline"

    @property
    def name(self) -> str:
        return f"{self._mh_name} Режим отопления"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}heating_mode"

    def _table(self):
        local, at = self.coordinator.freshest_local()
        return mode_table(local), local, at

    @property
    def available(self) -> bool:
        return super().available and self._table()[0] is not None

    @property
    def options(self) -> list[str]:
        table = self._table()[0] or {}
        return [NOT_SELECTED, *table]

    @property
    def current_option(self) -> str | None:
        table, local, at = self._table()
        if table is None:
            return None
        return self._chosen(current_mode(local, table) or NOT_SELECTED, at)

    async def async_select_option(self, option: str) -> None:
        table = self._table()[0]
        if table is None:
            raise ServiceValidationError(
                "Список режимов контроллера ещё не загружен, попробуйте позже"
            )
        if option == NOT_SELECTED:
            target = None
        elif (target := table.get(option)) is None:
            raise ServiceValidationError(f"Неизвестный режим: {option}")
        await async_switch_mode(self.coordinator.api, target)
        await self._async_done(option)


class MhEngModeSelect(_PendingChoice, MhEngEntity, SelectEntity):
    """Pump / valve / other equipment: automatic, forced off or forced on."""

    def __init__(
        self,
        coordinator: MhDataUpdateCoordinator,
        config_entry: MhConfigEntry,
        eng: dict,
    ) -> None:
        super().__init__(coordinator, config_entry, eng)
        local = (coordinator.data or {}).get("_local") or {}
        valve = eng.get("id") in (local.get("eng_valves") or []) or "valve" in str(
            eng.get("type") or ""
        )
        self._labels = VALVE_LABELS if valve else ENG_LABELS
        self._attr_options = list(self._labels.values())
        self._attr_icon = "mdi:valve" if valve else "mdi:pump"

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.eng_name} Режим"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}_mode"

    def _reported(self) -> tuple[int | None, float | None]:
        local, at = self.coordinator.freshest_local()
        local_mode = (local.get("eng_modes") or {}).get(self.eng_id)
        if local_mode is not None and at and time.monotonic() - at < LOCAL_FRESH_SECONDS:
            return local_mode, at
        cloud_mode = self.get_eng().get("mode")
        if cloud_mode is not None:
            return cloud_mode, None
        return local_mode, (at or None)

    @property
    def current_option(self) -> str | None:
        mode, at = self._reported()
        if mode is None:
            label = None
        else:
            try:
                number = float(mode)
            except (TypeError, ValueError):
                number = None
            if number is None:
                label = None
            elif number < 0:
                label = self._labels[ENG_MODE_AUTO]
            else:
                label = self._labels[ENG_MODE_ON if number > 0 else ENG_MODE_OFF]
        return self._chosen(label, at)

    async def async_select_option(self, option: str) -> None:
        for mode, label in self._labels.items():
            if label == option:
                break
        else:
            raise ServiceValidationError(f"Неизвестный режим: {option}")
        # changeMode=1: kept in the active mode/schedule, as for goals
        await self.coordinator.api.async_set_eng_goal(
            obj_id=self.eng_id, goal=mode, change_mode=True
        )
        await self._async_done(option)


class MhEnvCurveSelect(_PendingChoice, MhEnvEntity, SelectEntity):
    """Heating curve of a zone (weather compensation), from the controller's list."""

    _attr_icon = "mdi:chart-bell-curve-cumulative"

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.env_name} Кривая отопления"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}_curve"

    def _curves(self) -> tuple[dict[str, int], dict, float]:
        local, at = self.coordinator.freshest_local()
        names: dict[str, int] = {}
        for c in local.get("curves") or []:
            curve_id = positive_int(c.get("i"))
            if not curve_id:
                continue
            name = (c.get("n") or "").strip() or f"Кривая № {curve_id}"
            if name in names or name == NO_CURVE:
                name = f"{name} ({curve_id})"
            names[name] = curve_id
        return names, local, at

    @property
    def available(self) -> bool:
        return super().available and bool(self._curves()[0])

    @property
    def options(self) -> list[str]:
        return [NO_CURVE, *self._curves()[0]]

    @property
    def current_option(self) -> str | None:
        names, local, at = self._curves()
        if not names:
            return None
        active = (local.get("env_curves") or {}).get(self.env_id)
        label = next((n for n, i in names.items() if i == active), NO_CURVE)
        return self._chosen(label, at)

    async def async_select_option(self, option: str) -> None:
        if option == NO_CURVE:
            raise ServiceValidationError(
                "Кривую отключает постоянная цель: задайте температуру "
                f"в термостате «{self.env_name}»"
            )
        curve = self._curves()[0].get(option)
        if curve is None:
            raise ServiceValidationError(f"Неизвестная кривая: {option}")
        await self.coordinator.api.async_set_env_curve(
            obj_id=self.env_id, curve=curve, change_mode=True
        )
        await self._async_done(option)
