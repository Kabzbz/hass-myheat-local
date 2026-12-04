"""The controller's heating modes and schedules.

Shared by the thermostat presets and the controller's «Режим отопления»
select. The list and the current mode come from the controller (local API):
mode numbers are the user's own, so a fixed table would switch the wrong mode.
"""

from __future__ import annotations

SCHEDULE_PREFIX = "📅 "
NOT_SELECTED = "Не выбран"

KIND_MODE = "mode"
KIND_SCHEDULE = "schedule"


def positive_int(value) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def mode_table(local: dict | None) -> dict[str, tuple[str, int]] | None:
    """{name: ("mode"|"schedule", id)}; schedules marked 📅. None = not known."""
    local = local or {}
    modes = local.get("hModes") or []
    schedules = local.get("scheds") or []
    if not modes and not schedules:
        return None
    table: dict[str, tuple[str, int]] = {}
    for m in modes:
        name, obj_id = (m.get("n") or "").strip(), positive_int(m.get("i"))
        if name and obj_id:
            table[name] = (KIND_MODE, obj_id)
    for s in schedules:
        name, obj_id = (s.get("n") or "").strip(), positive_int(s.get("i"))
        if name and obj_id:
            table[SCHEDULE_PREFIX + name] = (KIND_SCHEDULE, obj_id)
    return table


def current_mode(local: dict | None, table: dict[str, tuple[str, int]]) -> str | None:
    """Name of the active mode or schedule; None when none is selected."""
    local = local or {}
    h_mode = positive_int(local.get("hMode"))
    sched = positive_int(local.get("sched"))
    # Same precedence as the controller's web UI: a manual mode wins.
    for name, (kind, obj_id) in table.items():
        if kind == KIND_MODE and h_mode == obj_id:
            return name
    if h_mode is None:
        for name, (kind, obj_id) in table.items():
            if kind == KIND_SCHEDULE and sched == obj_id:
                return name
    return None


async def async_switch_mode(api, target: tuple[str, int] | None) -> None:
    """Make a mode or schedule active; None = «Режим не выбран»."""
    if target is None:
        await api.async_set_heating_mode(mode_id=0)
        return
    kind, obj_id = target
    if kind == KIND_MODE:
        await api.async_set_heating_mode(mode_id=obj_id)
    else:
        await api.async_set_heating_mode(schedule_id=obj_id)
