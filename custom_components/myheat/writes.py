"""Did the controller really apply what Home Assistant sent?

The cloud answers "accepted" to a command even when it never reaches the
controller (no link, another limit, a schedule in the way). With the local API
the controller itself is read every few seconds, so a mode, curve, goal or
equipment mode that has not shown up there in time is reported.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import time
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback

from .api import WRITE_CURVE, WRITE_ENG, WRITE_MODE
from .const import CONF_NAME, DEFAULT_NAME, DOMAIN
from .local_api import (
    ENG_MODE_AUTO,
    ENG_MODE_OFF,
    ENG_MODE_ON,
    eng_mode,
    env_active_curve,
    env_goal,
)
from .modes import NOT_SELECTED, current_mode, mode_table, positive_int

_LOGGER = logging.getLogger(__package__)

# A command given through the cloud takes a while to reach the controller.
APPLY_SECONDS = 180
# The controller was silent for this long after the command: by then a schedule
# or a person may have changed the value, so nothing can be said about it.
FORGET_SECONDS = 900
# The controller keeps half degrees: 22.3 may come back as 22.5.
GOAL_TOLERANCE = 0.25

_ENG_TEXT = {ENG_MODE_AUTO: "авто", ENG_MODE_OFF: "выкл", ENG_MODE_ON: "вкл"}


@dataclass
class _Expected:
    kind: str
    obj_id: int
    value: Any
    at: float


def _eng_class(goal: Any) -> int:
    number = float(goal)
    if number < 0:
        return ENG_MODE_AUTO
    return ENG_MODE_ON if number > 0 else ENG_MODE_OFF


def _find(objects: Any, obj_id: Any) -> dict | None:
    return next((o for o in objects or [] if str(o.get("i")) == str(obj_id)), None)


def _name_of(objects: Any, obj_id: Any, default: str) -> str:
    return ((_find(objects, obj_id) or {}).get("n") or "").strip() or default


class MhWriteCheck:
    """Compares each command with the controller's later answers."""

    def __init__(self, hass: HomeAssistant, entry, burner) -> None:
        self._hass = hass
        self._entry = entry
        self._burner = burner
        self._pending: dict[tuple[str, int], _Expected] = {}

    @callback
    def expect(self, kind: str, obj_id: int, value: Any, change_mode: bool) -> None:
        """Remember an accepted command (MhApiClient.on_write)."""
        if kind == WRITE_MODE:
            # a mode brings its own goals: earlier ones are no longer expected
            self._pending.clear()
            key = (WRITE_MODE, 0)
        else:
            if not change_mode:
                # such a write resets the mode to «Не выбран»
                self._pending.pop((WRITE_MODE, 0), None)
            # a zone has either a goal or a curve: the last command wins
            key = ("eng" if kind == WRITE_ENG else "env", int(obj_id))
        self._pending[key] = _Expected(kind, obj_id, value, time.monotonic())

    @callback
    def check(self) -> None:
        """Called after every poll of the controller."""
        obj, read_at = self._burner.last_obj, self._burner.last_obj_at
        if not self._pending or obj is None:
            return
        for key, cmd in list(self._pending.items()):
            waited = read_at - cmd.at
            if waited <= 0:
                continue  # read before the command
            applied, now_is = self._compare(cmd, obj)
            if applied:
                persistent_notification.async_dismiss(self._hass, self._notification_id(key))
            elif waited < APPLY_SECONDS:
                continue
            elif applied is None or waited > FORGET_SECONDS:
                _LOGGER.debug("command %s could not be checked", key)
            else:
                self._report(key, cmd, obj, now_is)
            del self._pending[key]

    def _notification_id(self, key: tuple[str, int]) -> str:
        return f"{DOMAIN}_{self._entry.entry_id}_{key[0]}_{key[1]}"

    def _compare(self, cmd: _Expected, obj: dict) -> tuple[bool | None, str]:
        """(applied, what the controller has now); None = cannot be told."""
        if cmd.kind == WRITE_MODE:
            table = mode_table(obj)
            if table is None:
                return None, ""
            mode, schedule = (positive_int(v) for v in cmd.value)
            h_mode, sched = positive_int(obj.get("hMode")), positive_int(obj.get("sched"))
            if mode:
                applied = h_mode == mode
            elif schedule:
                applied = h_mode is None and sched == schedule
            else:
                applied = h_mode is None and sched is None
            return applied, current_mode(obj, table) or NOT_SELECTED

        if cmd.kind == WRITE_ENG:
            eng = _find(obj.get("engs"), cmd.obj_id)
            mode = eng_mode(eng) if eng else None
            if mode is None:
                return None, ""
            return mode == _eng_class(cmd.value), _ENG_TEXT[mode]

        env = _find(obj.get("envs"), cmd.obj_id)
        if env is None:
            return None, ""
        goal, curve = env_goal(env), env_active_curve(env)
        if cmd.kind == WRITE_CURVE:
            applied = curve == positive_int(cmd.value)
        elif cmd.value is None:
            applied = goal is None and curve is None
        else:
            applied = goal is not None and abs(goal - float(cmd.value)) <= GOAL_TOLERANCE
        if curve is not None:
            return applied, self._curve_text(obj, curve)
        return applied, self._goal_text(goal)

    @staticmethod
    def _goal_text(goal: Any) -> str:
        return "выключено" if goal is None else f"{float(goal):g} °C"

    @staticmethod
    def _curve_text(obj: dict, curve: Any) -> str:
        if positive_int(curve) is None:
            return "без кривой"
        return _name_of(obj.get("curves"), curve, f"Кривая № {curve}")

    def _sent(self, cmd: _Expected, obj: dict) -> tuple[str, str]:
        """(what was changed, the value sent)."""
        if cmd.kind == WRITE_MODE:
            mode, schedule = cmd.value
            if positive_int(mode):
                return "Режим отопления", _name_of(obj.get("hModes"), mode, f"№ {mode}")
            if positive_int(schedule):
                return "Режим отопления", _name_of(obj.get("scheds"), schedule, f"№ {schedule}")
            return "Режим отопления", NOT_SELECTED
        if cmd.kind == WRITE_ENG:
            name = _name_of(obj.get("engs"), cmd.obj_id, f"№ {cmd.obj_id}")
            return name, _ENG_TEXT[_eng_class(cmd.value)]
        name = _name_of(obj.get("envs"), cmd.obj_id, f"№ {cmd.obj_id}")
        if cmd.kind == WRITE_CURVE:
            return name, self._curve_text(obj, cmd.value)
        return name, self._goal_text(cmd.value)

    def _report(self, key: tuple[str, int], cmd: _Expected, obj: dict, now_is: str) -> None:
        what, sent = self._sent(cmd, obj)
        base = self._entry.data.get(CONF_NAME, DEFAULT_NAME)
        _LOGGER.warning(
            "the controller has not applied a command in %d s: %s, sent «%s», it has «%s»",
            APPLY_SECONDS, what, sent, now_is,
        )
        persistent_notification.async_create(
            self._hass,
            f"{what}: отправлено «{sent}», а на контроллере «{now_is}».\n\n"
            "Проверьте, что контроллер на связи, и повторите команду.",
            title=f"{base}: команда не применилась",
            notification_id=self._notification_id(key),
        )
