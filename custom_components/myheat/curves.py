"""Heating curves: what they ask for, whether one suits the house, gas per
degree-day. Read-only: nothing here switches a curve.

A curve is a list of points "outdoor °C → supply °C" kept on the controller.
Checked on a live one: the zone's target equals the straight line between the
points at the cloud's outdoor temperature, rounded to half a degree.
"""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import callback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.util import dt as dt_util

from .burner import _MhBurnerEntity, gas_configured
from .const import CONF_ROOM_TARGET
from .entity import MhEnvEntity
from .local_api import as_number
from .modes import positive_int

HOUR = 3600
WINDOW_HOURS = 24
# Hours with data needed out of the last 24 (HA restarts, a silent controller)
MIN_HOURS = 20

# --- advice ---
# After a curve change the house needs time to follow; those hours don't count.
SETTLE_HOURS = 12
# Neighbouring curves differ by 4 °C of supply, about 2 °C in the room: a
# smaller error than half of that would only swap "too cold" for "too hot".
ADVICE_DELTA = 1.0
# Warmer outside, the house is heated by the weather and not by the curve.
HEATING_LIMIT = 15.0

ADVICE_RAISE = "raise"
ADVICE_LOWER = "lower"
ADVICE_OK = "ok"
ADVICE_COLLECTING = "collecting"
ADVICE_NO_CURVE = "no_curve"
ADVICE_NO_TARGET = "no_target"

# --- gas per degree-day ---
# A fixed base, not the room temperature: a lower curve saves gas by keeping
# the house cooler, and that saving must stay visible.
DEGREE_DAY_BASE = 18.0
MIN_DEGREE_DAYS = 1.0  # fewer in a day = too warm to tell anything
KEEP_DAYS = 90
WRITE_EVERY_SECONDS = 300  # the numbers move slowly, don't fill the database
NO_CURVE_ID = 0


def curve_temp(points: list, outdoor: float | None) -> float | None:
    """Supply temperature of a curve; flat beyond its first and last points."""
    if not points or outdoor is None:
        return None
    if outdoor <= points[0][0]:
        return points[0][1]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        if outdoor <= x2:
            if x2 == x1:
                return y2
            return y1 + (y2 - y1) * (outdoor - x1) / (x2 - x1)
    return points[-1][1]


def curve_list(local: dict) -> dict[int, tuple[str, list]]:
    """{curve id: (name, points)} from the controller."""
    curves = {}
    for c in local.get("curves") or []:
        curve_id = positive_int(c.get("i"))
        if curve_id:
            curves[curve_id] = (c.get("n") or f"Кривая № {curve_id}", c.get("d") or [])
    return curves


def neighbour_curve(
    curves: dict[int, tuple[str, list]], active: int, outdoor: float, *, warmer: bool
) -> str | None:
    """Name of the next warmer / cooler curve at this outdoor temperature."""
    now = curve_temp(curves.get(active, ("", []))[1], outdoor)
    if now is None:
        return None
    others = []
    for name, points in curves.values():
        temp = curve_temp(points, outdoor)
        if temp is not None and (temp > now if warmer else temp < now):
            others.append((temp, name))
    if not others:
        return None
    return (min if warmer else max)(others)[1]


def _room_envs(data: dict | None) -> list[dict]:
    return [e for e in (data or {}).get("envs") or [] if e.get("type") == "room_temperature"]


def room_target(entry) -> float | None:
    """«Желаемая температура дома» from the options; None = not set."""
    value = as_number(entry.data.get(CONF_ROOM_TARGET))
    return value if value is not None and value > 0 else None


def new_curve_sensors(coordinator, entry, added: set) -> list[SensorEntity]:
    """Sensors of the zones that can follow a curve, not created yet."""
    data = coordinator.data or {}
    supported = (data.get("_local") or {}).get("env_curves") or {}
    new: list[SensorEntity] = []
    for env in data.get("envs") or []:
        env_id = env.get("id")
        if env_id in added or env_id not in supported:
            continue
        added.add(env_id)
        new.append(MhCurveTempSensor(coordinator, entry, env))
        if _room_envs(data):
            new.append(MhCurveAdviceSensor(coordinator, entry, env))
    return new


def gas_degree_day_sensors(coordinator, entry, device_key: str) -> list[SensorEntity]:
    burner = getattr(coordinator, "burner", None)
    heaters = (coordinator.data or {}).get("heaters") or []
    if burner is None or not heaters or not gas_configured(entry.data):
        return []
    return [MhGasPerDegreeDaySensor(burner, entry, heaters[0], device_key, coordinator)]


class _MhCurveEntity(MhEnvEntity, SensorEntity):
    def _curves(self) -> tuple[dict[int, tuple[str, list]], int | None, bool]:
        """(curves, active curve id, whether the controller has told us)."""
        local, _ = self.coordinator.freshest_local()
        supported = local.get("env_curves") or {}
        return curve_list(local), supported.get(self.env_id), self.env_id in supported


class MhCurveTempSensor(_MhCurveEntity):
    """Supply temperature the active curve asks for in the current weather."""

    _attr_icon = "mdi:chart-bell-curve-cumulative"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    # for cards and templates; no use in the history
    _unrecorded_attributes = frozenset({"точки", "по_кривым"})

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.env_name} Температура по кривой"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}_curve_temp"

    @property
    def native_value(self) -> float | None:
        curves, active, _ = self._curves()
        if active not in curves:
            return None
        temp = curve_temp(curves[active][1], self.coordinator.outdoor_temp)
        return None if temp is None else round(temp, 1)

    @property
    def extra_state_attributes(self) -> dict:
        curves, active, _ = self._curves()
        outdoor = self.coordinator.outdoor_temp
        by_curve = {}
        for name, points in curves.values():
            temp = curve_temp(points, outdoor)
            if temp is not None:
                by_curve[name] = round(temp, 1)
        return {
            "кривая": curves[active][0] if active in curves else None,
            "на_улице": None if outdoor is None else round(outdoor, 1),
            "по_кривым": by_curve,
            "точки": curves[active][1] if active in curves else [],
        }


class MhCurveAdviceSensor(_MhCurveEntity, RestoreEntity):
    """Is the curve right for the house? Room error averaged over 24 hours.

    Only advice: the curve is changed by the owner (or by an automation).
    """

    _attr_icon = "mdi:home-thermometer-outline"
    _attr_translation_key = "curve_advice"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        ADVICE_RAISE,
        ADVICE_LOWER,
        ADVICE_OK,
        ADVICE_COLLECTING,
        ADVICE_NO_CURVE,
        ADVICE_NO_TARGET,
    ]

    def __init__(self, coordinator, config_entry, env: dict) -> None:
        super().__init__(coordinator, config_entry, env)
        self._setting = room_target(config_entry)
        self._curve: int | None = None
        self._settle_until = 0.0
        # hour number -> [samples, sum of room error, samples, sum of outdoor]
        self._hours: dict[int, list[float]] = {}

    @property
    def name(self) -> str:
        return f"{self._mh_name} {self.env_name} Совет по кривой"

    @property
    def unique_id(self) -> str:
        return f"{super().unique_id}_curve_advice"

    # --- the collected hours survive a restart ---

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        return RestoredExtraData(
            {
                "curve": self._curve,
                "setting": self._setting,
                "settle_until": self._settle_until,
                "hours": [[hour, *values] for hour, values in self._hours.items()],
            }
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        saved = last.as_dict() if last is not None else {}
        try:
            curve = positive_int(saved.get("curve"))
            settle_until = float(saved.get("settle_until") or 0)
            hours = {
                int(h[0]): [float(v) for v in h[1:5]]
                for h in saved.get("hours") or []
                if len(h) == 5
            }
        except (TypeError, ValueError):
            return
        self._curve, self._settle_until = curve, settle_until
        # collected against another target: these errors mean nothing now
        if saved.get("setting") == self._setting:
            self._hours = hours

    # --- collecting ---

    def _room_errors(self) -> list[float]:
        """Room minus target, for every room that has both."""
        data = self.coordinator.data or {}
        if not self.coordinator.last_update_success or not data.get("dataActual"):
            return []
        errors = []
        for env in _room_envs(data):
            value = as_number(env.get("value"))
            target = self._setting or as_number(env.get("target"))
            if value is not None and target is not None:
                errors.append(value - target)
        return errors

    def _sample(self) -> None:
        now = dt_util.utcnow().timestamp()
        _curves, active, known = self._curves()
        if not known or active is None:
            return
        if active != self._curve:
            if self._curve is not None:
                self._settle_until = now + SETTLE_HOURS * HOUR
            self._curve = active
            self._hours = {}
        errors = self._room_errors()
        outdoor = self.coordinator.outdoor_temp
        if (
            not errors
            or now < self._settle_until
            or (outdoor is not None and outdoor >= HEATING_LIMIT)
        ):
            return
        hour = int(now // HOUR)
        bucket = self._hours.setdefault(hour, [0, 0.0, 0, 0.0])
        bucket[0] += 1
        bucket[1] += sum(errors) / len(errors)
        if outdoor is not None:
            bucket[2] += 1
            bucket[3] += outdoor
        self._hours = {h: v for h, v in self._hours.items() if h > hour - WINDOW_HOURS}

    @callback
    def _handle_coordinator_update(self) -> None:
        self._sample()
        super()._handle_coordinator_update()

    # --- the verdict ---

    def _window(self) -> list[list[float]]:
        first = int(dt_util.utcnow().timestamp() // HOUR) - WINDOW_HOURS
        return [v for h, v in self._hours.items() if h > first and v[0]]

    @staticmethod
    def _mean_error(hours: list[list[float]]) -> float | None:
        return sum(h[1] / h[0] for h in hours) / len(hours) if hours else None

    def _has_target(self) -> bool:
        return self._setting is not None or any(
            as_number(e.get("target")) is not None for e in _room_envs(self.coordinator.data)
        )

    @property
    def native_value(self) -> str | None:
        _curves, active, known = self._curves()
        if not known:
            return None
        if active is None:
            return ADVICE_NO_CURVE
        hours = self._window()
        if len(hours) < MIN_HOURS:
            return ADVICE_COLLECTING if self._has_target() else ADVICE_NO_TARGET
        error = self._mean_error(hours)
        if error <= -ADVICE_DELTA:
            return ADVICE_RAISE
        return ADVICE_LOWER if error >= ADVICE_DELTA else ADVICE_OK

    @property
    def extra_state_attributes(self) -> dict:
        curves, active, _ = self._curves()
        hours = self._window()
        error = self._mean_error(hours)
        advice = self.native_value
        suggested = None
        if advice in (ADVICE_RAISE, ADVICE_LOWER):
            samples = sum(h[2] for h in hours)
            outdoor = sum(h[3] for h in hours) / samples if samples else 0.0
            suggested = neighbour_curve(
                curves, active, outdoor, warmer=advice == ADVICE_RAISE
            )
        settling = self._settle_until > dt_util.utcnow().timestamp()
        return {
            "кривая": curves[active][0] if active in curves else None,
            # None with advice to change = there is no warmer / cooler curve
            "советуемая_кривая": suggested,
            "отклонение_за_сутки": None if error is None else round(error, 1),
            "желаемая_температура": self._setting,
            "собрано_часов": len(hours),
            "нужно_часов": MIN_HOURS,
            "дом_привыкает_до": dt_util.as_local(
                dt_util.utc_from_timestamp(self._settle_until)
            ).isoformat(timespec="minutes")
            if settling
            else None,
        }


class MhGasPerDegreeDaySensor(_MhBurnerEntity, RestoreEntity, SensorEntity):
    """Heating gas per degree-day over the last 24 hours, and per curve.

    Gas alone cannot compare two curves: a colder week burns more with either.
    Divided by degree-days (18 °C minus outdoor, times days) it can.
    """

    _key = "gas_per_degree_day"
    _label = "Газ на градусо-сутки"
    _attr_icon = "mdi:fire-circle"
    _attr_native_unit_of_measurement = "м³/(°C·сут)"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, burner, entry, heater: dict, device_key: str, main) -> None:
        super().__init__(burner, entry, heater, device_key)
        self._main = main
        self._last_seq: int | None = None
        # hour number -> [gas m³, degree-days, seconds]
        self._hours: dict[int, list[float]] = {}
        # (date, curve id) -> [gas m³, degree-days]
        self._days: dict[tuple[str, int], list[float]] = {}
        self._written_at = 0.0

    @property
    def available(self) -> bool:
        return True  # what is collected stays valid while the controller is silent

    @property
    def extra_restore_state_data(self) -> RestoredExtraData:
        return RestoredExtraData(
            {
                "hours": [[hour, *values] for hour, values in self._hours.items()],
                "days": [[day, curve, *v] for (day, curve), v in self._days.items()],
            }
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_extra_data()
        saved = last.as_dict() if last is not None else {}
        try:
            hours = {
                int(h[0]): [float(v) for v in h[1:4]]
                for h in saved.get("hours") or []
                if len(h) == 4
            }
            days = {
                (str(d[0]), int(d[1])): [float(v) for v in d[2:4]]
                for d in saved.get("days") or []
                if len(d) == 4
            }
        except (TypeError, ValueError):
            return
        self._hours, self._days = hours, days

    def _active_curve(self) -> int:
        local, _ = self._main.freshest_local()
        for curve in (local.get("env_curves") or {}).values():
            if curve:
                return curve
        return NO_CURVE_ID

    def _sample(self, data: dict) -> None:
        seconds = float(data.get("step_seconds") or 0)
        outdoor = self._main.outdoor_temp
        if seconds <= 0 or outdoor is None:
            return  # neither the gas nor the weather of this step is counted
        gas = float(data.get("gas_ch_m3") or 0)
        degree_days = max(0.0, DEGREE_DAY_BASE - outdoor) * seconds / 86400
        now = dt_util.now()
        hour = int(now.timestamp() // HOUR)
        bucket = self._hours.setdefault(hour, [0.0, 0.0, 0.0])
        for i, value in enumerate((gas, degree_days, seconds)):
            bucket[i] += value
        day = self._days.setdefault((now.date().isoformat(), self._active_curve()), [0.0, 0.0])
        day[0] += gas
        day[1] += degree_days
        self._hours = {h: v for h, v in self._hours.items() if h > hour - WINDOW_HOURS}
        first_day = dt_util.start_of_local_day(now).timestamp() - KEEP_DAYS * 86400
        oldest = dt_util.as_local(dt_util.utc_from_timestamp(first_day)).date().isoformat()
        self._days = {k: v for k, v in self._days.items() if k[0] >= oldest}

    @callback
    def _handle_coordinator_update(self) -> None:
        data = self.coordinator.data or {}
        seq = data.get("seq")
        if seq is None or seq == self._last_seq:
            return  # a missed poll repeats the previous, already counted sample
        self._last_seq = seq
        self._sample(data)
        now = dt_util.utcnow().timestamp()
        if now - self._written_at >= WRITE_EVERY_SECONDS:
            self._written_at = now
            self.async_write_ha_state()

    def _day_totals(self) -> tuple[float, float, float]:
        first = int(dt_util.utcnow().timestamp() // HOUR) - WINDOW_HOURS
        hours = [v for h, v in self._hours.items() if h > first]
        return tuple(sum(h[i] for h in hours) for i in range(3))

    @property
    def native_value(self) -> float | None:
        gas, degree_days, seconds = self._day_totals()
        if seconds < MIN_HOURS * HOUR or degree_days < MIN_DEGREE_DAYS:
            return None
        return round(gas / degree_days, 2)

    @property
    def extra_state_attributes(self) -> dict:
        gas, degree_days, seconds = self._day_totals()
        local, _ = self._main.freshest_local()
        names = {i: name for i, (name, _points) in curve_list(local).items()}
        names[NO_CURVE_ID] = "Без кривой"
        totals: dict[int, list[float]] = {}
        for (_day, curve), (day_gas, day_dd) in self._days.items():
            total = totals.setdefault(curve, [0.0, 0.0])
            total[0] += day_gas
            total[1] += day_dd
        return {
            "газ_за_сутки_м3": round(gas, 1),
            "градусо_сутки": round(degree_days, 1),
            "собрано_часов": round(seconds / HOUR),
            "по_кривым": {
                names.get(curve, f"Кривая № {curve}"): {
                    "м3_на_градусо_сутки": round(total[0] / total[1], 2),
                    "градусо_сутки": round(total[1], 1),
                    "газ_м3": round(total[0], 1),
                }
                for curve, total in sorted(totals.items())
                if total[1] >= MIN_DEGREE_DAYS
            },
            "база_градусо_суток": DEGREE_DAY_BASE,
        }
