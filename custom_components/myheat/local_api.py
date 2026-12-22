"""Local HTTP API client for MyHeat controllers.

The controller exposes a tiny JSON RPC over HTTP (port 80, gzip+chunked):
    POST /api/login        {"login":"...","pswd":"..."}  -> {"status": true}, sets EspSessId cookie
    POST /api/getState     {}  -> connectivity / SIM state
    POST /api/getObjState  {}  -> sensors, heaters, modes, schedules
    POST /api/getSensors   {}  -> raw 1-Wire/discrete sensors
    POST /api/setObjState  {...}  -> control commands

The device is slow (multi-second stalls) and occasionally drops sessions, so:
- generous timeout (default 30 s)
- single in-flight request (asyncio.Lock)
- transparent re-login on auth failure or login-page response
- some controllers answer 401 to /api/login itself: HTTP Digest is tried with
  the same login and password, then the data is read without a login

A translator is provided to map the local JSON shape to the cloud
``getDeviceInfo`` shape so that the existing entities can consume it
without modification.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30
NO_VALUE_SENTINEL = -16777216

# Session cookie set by /api/login. Some controllers (MyHeat Pro) answer 403
# to every request without it; others don't check. HA's shared HTTP session
# has a strict cookie jar that drops cookies from IP-address hosts (RFC 2109),
# and the controller is usually set up by IP — so the client keeps it itself.
SESSION_COOKIE = "EspSessId"

# Local env "type" t-codes seen in the wild — used to disambiguate
# inside the heating_circuit subtype:
LOCAL_T_ROOM = 101            # room temperature
LOCAL_T_HEATING_CIRCUIT = 102 # heating circuit (supply)
LOCAL_T_DHW_CIRCUIT = 103     # DHW circuit
LOCAL_T_HUMIDITY = 109        # humidity env (web UI: envType "humidity")
LOCAL_T_PROBE = 112           # generic temperature probe (e.g. boiler-room sensor)
LOCAL_T_PRESSURE = 113        # pressure env (web UI: envType "pressure")
LOCAL_T_BOILER = 303          # heater: the boiler itself
# Engineering objects the web UI labels АВТО / ЗАКР / ОТКР instead of
# АВТО / ВЫКЛ / ВКЛ (308 = three-way valve on a real controller).
LOCAL_VALVE_TYPES = (305, 308, 309)

# Env settings ("s") read by the controller's web UI.
ENV_S_GOAL = "p3008"            # manual goal; sentinel = none (curve / schedule / off)
ENV_S_GOAL_MAX = "p3011"
ENV_S_GOAL_MIN = "p3012"
ENV_S_CURVE = "p3022"           # active heating curve id; sentinel = none
ENV_S_CONTROLLED = "p3026"      # "0" = a plain value, nothing to control
ENV_S_KIND = "p3028"            # "temperature" / "humidity" / "pressure" (often absent)
ENV_S_CURVE_SUPPORT = "p3049"   # > 0 = a heating curve can be chosen
ENG_S_GOAL = "p3008"            # sentinel = automatic, 0 = forced off, 1 = forced on

# The cloud's numbers for an engineering object's mode (setEngGoal goal).
ENG_MODE_AUTO = -1
ENG_MODE_OFF = 0
ENG_MODE_ON = 1

# Heater "f" bits. Verified on a real controller with 5 s sampling:
#   idle 0x920; hot-water tap open -> 0x935 (bits 0,2,4) while supply rose
#   31.5 -> 51 C; tap closed -> bits 0 and 4 gone within 5 s, bit 2 gone
#   20 s later (pump overrun). Heating snapshot: 0x92D (bits 0,2,3).
# Link/fault bits come from the controller's own web UI (getSeverityDesc).
HEATER_FLAG_FLAME = 0x0001
HEATER_FLAG_FAULT = 0x0002
HEATER_FLAG_PUMP = 0x0004
HEATER_FLAG_CH = 0x0008
HEATER_FLAG_DHW = 0x0010
HEATER_FLAG_LINK = 0x0020
HEATER_FLAG_LOW_PRESSURE = 0x0400  # web UI: "Низкое давление в контуре отопления"

# Object severity codes ("sev"), as in the controller's web UI.
LOCAL_SEV_NORMAL = 1
LOCAL_SEV_WARNING = 32
LOCAL_SEV_CRITICAL = 64

# Alarm object (leak, fire, security...): the web UI (getSeverityDesc) shows
# "Сработала тревога" for severity 64 with any of these "f" bits set.
ALARM_FLAGS_TRIGGERED = 0x01F0

# getObjState.deviceFlags, from the web UI's system state line.
DEVICE_FLAG_POWER_LOST = 0x02
DEVICE_FLAG_BATTERY = 0x04
DEVICE_FLAG_SIM_LOW = 0x10

# Discrete sensors of /api/getSensors (dry contact, leak, smoke, motion...): the
# controller's web UI shows "СРАБОТКА" for a value above 0 and "НОРМА" otherwise.
# 205 = the DIO inputs of a real controller.
DISCRETE_SENSOR_TYPES = (204, 205, 207, 210, 211, 212, 213)

KIND_BOILER = "boiler"
KIND_ENV = "env"
KIND_ALARM = "alarm"

_DEVICE_FLAG_TEXTS = (
    (DEVICE_FLAG_POWER_LOST, "Потеряно электропитание."),
    (DEVICE_FLAG_BATTERY, "Требуется замена аккумуляторной батареи."),
    (DEVICE_FLAG_SIM_LOW, "Низкий баланс SIM-карты."),
)
_LOST_SENSOR = "Потеряна связь с одним из датчиков."
_LOST_SENSORS = "Потеряна связь с датчиками."


def device_flag_reasons(flags: int) -> list[str]:
    """What the controller-wide flags say is wrong, in its web UI's words."""
    return [text for bit, text in _DEVICE_FLAG_TEXTS if flags & bit]


def device_severity_text(severity: int, flags: int) -> str:
    """The system state line of the controller's web UI."""
    reasons = " ".join(device_flag_reasons(flags))
    if severity == LOCAL_SEV_CRITICAL:
        return f"Система работает с ошибками. {reasons}".strip()
    if severity == LOCAL_SEV_WARNING:
        return f"Система работает с предупреждениями. {reasons}".strip()
    return "Система работает нормально."


def _warning_parts(kind: str, flags: int) -> list[str]:
    if kind == KIND_BOILER:
        parts = []
        if flags & 0x0200:
            parts.append("Котел не отвечает на запрос отопления.")
        if flags & HEATER_FLAG_LOW_PRESSURE:
            parts.append("Низкое давление в контуре отопления.")
        elif flags & 0x0040:
            parts.append("Предупреждение на экране котла.")
        if flags & 0x0080:
            parts.append("Требуется техническое обслуживание котла.")
        if flags & 0x1000:
            parts.append(
                "Рекомендуется увеличить до максимума целевую температуру отопления на котле."
            )
        return parts
    if kind in (KIND_ENV, KIND_ALARM) and flags & 0x04:
        return [_LOST_SENSOR]
    return []


def _critical_parts(kind: str, flags: int) -> list[str]:
    if kind == KIND_BOILER:
        if not flags & HEATER_FLAG_LINK:
            return ["Нет связи с котлом."]
        return ["Ошибка на котле."] if flags & HEATER_FLAG_FAULT else []
    parts = []
    if kind == KIND_ENV:
        if flags & 0x01:
            parts.append("Критически низкая температура.")
        if flags & 0x02:
            parts.append("Критически высокая температура.")
    if kind in (KIND_ENV, KIND_ALARM):
        if flags & 0x04:
            parts.append(_LOST_SENSOR)
        if flags & 0x08:
            parts.append(_LOST_SENSORS)
    if kind == KIND_ALARM and flags & ALARM_FLAGS_TRIGGERED:
        parts.append("Сработала тревога.")
    return parts


def object_severity_text(severity: int, flags: int, kind: str = "") -> str:
    """An object's state in the words of the web UI (getSeverityDesc).

    The local API gives only numbers, the cloud gives ready text; this makes
    both sources tell the same story.
    """
    if severity == LOCAL_SEV_NORMAL:
        return "Нормальное состояние."
    if severity == LOCAL_SEV_WARNING:
        return " ".join(_warning_parts(kind, flags)) or "Есть предупреждения."
    if severity == LOCAL_SEV_CRITICAL:
        return " ".join(_critical_parts(kind, flags)) or "Критическое состояние."
    return "Состояние не было получено."


def describe_error(err: BaseException) -> str:
    """One-line description for logs: str(TimeoutError()) is empty, so the
    class name is always included."""
    text = str(err).strip()
    name = type(err).__name__
    return f"{name}: {text}" if text else name


class LocalApiError(Exception):
    """Generic local-API failure (network/HTTP/parse)."""

    def __init__(self, *args, status: int | None = None) -> None:
        super().__init__(*args)
        self.status = status  # HTTP status of the answer, if there was one


class LocalAuthError(LocalApiError):
    """Login was rejected or session is unrecoverable."""


class LocalUnsupportedError(LocalApiError):
    """Operation is not supported by the local API."""

    def __init__(self) -> None:
        super().__init__("В локальном режиме не поддерживается")


class MhLocalApiClient:
    """Minimal async client for a single MyHeat controller's local web API."""

    def __init__(
        self,
        *,
        host: str,
        login: str,
        password: str,
        session: aiohttp.ClientSession,
        timeout: int = DEFAULT_TIMEOUT,
        protocol: str = "http",
    ) -> None:
        proto = (protocol or "http").lower()
        if proto not in ("http", "https"):
            raise ValueError(f"unsupported local protocol {protocol!r}")
        self._base = f"{proto}://{host.strip().rstrip('/')}"
        self._login = login
        self._password = password
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._lock = asyncio.Lock()
        self._authenticated = False
        self._sid: str | None = None  # value of SESSION_COOKIE
        self._digest = None  # aiohttp middleware, only if the controller wants it
        # False: /api/login is refused and the data is read without a login
        self.login_accepted = True
        self._no_login_logged = False
        # time.monotonic() since the controller keeps refusing us; None = it doesn't
        self.auth_failed_since: float | None = None

    @property
    def host(self) -> str:
        return self._base

    def _remember_sid(self, resp: aiohttp.ClientResponse) -> None:
        """Take the session cookie from an answer, whatever the cookie jar did."""
        morsel = resp.cookies.get(SESSION_COOKIE)
        if morsel is not None and morsel.value:
            self._sid = morsel.value

    def _headers(self) -> dict[str, str] | None:
        return {"Cookie": f"{SESSION_COOKIE}={self._sid}"} if self._sid else None

    def _extra(self) -> dict[str, Any]:
        """Request arguments needed only by controllers with HTTP Digest."""
        return {"middlewares": (self._digest,)} if self._digest is not None else {}

    async def _post_login(self) -> tuple[int, Any, str]:
        """(HTTP status, JSON answer, WWW-Authenticate) of one login request."""
        try:
            async with self._session.post(
                f"{self._base}/api/login",
                json={"login": self._login, "pswd": self._password},
                timeout=self._timeout,
                **self._extra(),
            ) as resp:
                if resp.status != 200:
                    return resp.status, None, resp.headers.get("WWW-Authenticate") or ""
                data = await resp.json(content_type=None)
                self._remember_sid(resp)
                return resp.status, data, ""
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            raise LocalApiError(f"login failed: {describe_error(err)}") from err

    async def _post_login_digest(self) -> tuple[int, Any]:
        """The same login over HTTP Digest; stays on for the data if it worked."""
        # aiohttp has it since 3.12; older HA goes on without it
        middleware = getattr(aiohttp, "DigestAuthMiddleware", None)
        if middleware is None:
            return 401, None
        self._digest = middleware(self._login, self._password)
        try:
            status, data, _ = await self._post_login()
        except LocalApiError as err:  # e.g. a challenge without a nonce
            _LOGGER.debug("digest login failed: %s", describe_error(err))
            status, data = 401, None
        if status != 200:
            self._digest = None
        return status, data

    async def async_login(self) -> None:
        self._sid = None
        self._digest = None
        self.login_accepted = True
        status, data, challenge = await self._post_login()
        if status == 401 and challenge.lower().startswith("digest"):
            status, data = await self._post_login_digest()
        if status == 401:
            # Seen on MyHeat Smart: /api/login refuses even the right password,
            # while the data requests are answered without any login. If they are
            # not, the request itself fails with 401 and says so.
            self.login_accepted = False
            self._authenticated = True
            if not self._no_login_logged:
                self._no_login_logged = True
                _LOGGER.info(
                    "MyHeat controller %s refuses /api/login (HTTP 401), "
                    "reading it without a login",
                    self._base,
                )
            return
        if status == 403:
            raise LocalAuthError("login HTTP 403", status=status)
        if status != 200:
            raise LocalApiError(f"login HTTP {status}", status=status)

        if not isinstance(data, dict) or not data.get("status"):
            raise LocalAuthError("controller rejected credentials")
        self._authenticated = True
        _LOGGER.debug(
            "MyHeat local login OK at %s (session cookie: %s)",
            self._base,
            "yes" if self._sid else "no",
        )

    async def _post(self, path: str, payload: dict | None = None) -> Any:
        url = f"{self._base}{path}"
        try:
            async with self._session.post(
                url,
                json=payload or {},
                timeout=self._timeout,
                headers=self._headers(),
                **self._extra(),
            ) as resp:
                self._remember_sid(resp)
                if resp.status in (401, 403):
                    raise LocalAuthError(
                        f"unauthorized HTTP {resp.status}", status=resp.status
                    )
                if resp.status != 200:
                    raise LocalApiError(f"{path} HTTP {resp.status}", status=resp.status)
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "json" not in ctype:
                    text = await resp.text()
                    if "<html" in text.lower() or "login" in text.lower()[:200]:
                        raise LocalAuthError("got login page — session expired")
                    raise LocalApiError(f"{path}: unexpected content-type {ctype}")
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            raise LocalApiError(f"{path}: {describe_error(err)}") from err

    async def _post_with_relogin(self, path: str, payload: dict | None = None) -> Any:
        async with self._lock:
            try:
                result = await self._post_or_relogin(path, payload)
            except LocalAuthError:
                if self.auth_failed_since is None:
                    self.auth_failed_since = time.monotonic()
                raise
            self.auth_failed_since = None
            return result

    async def _post_or_relogin(self, path: str, payload: dict | None) -> Any:
        if not self._authenticated:
            await self.async_login()
        try:
            return await self._post(path, payload)
        except LocalAuthError:
            _LOGGER.debug("Local session expired on %s — relogin", path)
            self._authenticated = False
            await self.async_login()
            try:
                return await self._post(path, payload)
            except LocalAuthError:
                self._authenticated = False  # a full login again next time
                raise

    # --- read methods ---

    async def async_get_state(self) -> dict[str, Any]:
        return await self._post_with_relogin("/api/getState")

    async def async_get_obj_state(self) -> dict[str, Any]:
        return await self._post_with_relogin("/api/getObjState")

    async def async_get_sensors(self) -> list[dict[str, Any]]:
        return await self._post_with_relogin("/api/getSensors")

    # --- write methods ---

    # The payloads below are the ones the controller's web UI sends: a goal and
    # a heating curve always go together, the unused one as the sentinel.

    async def async_set_env_goal(
        self, *, obj_id: int, goal: float | int | None
    ) -> None:
        # value=None means "reset/turn off" — local equivalent is sentinel.
        value = NO_VALUE_SENTINEL if goal is None else float(goal)
        await self._post_with_relogin(
            "/api/setObjState",
            {"id": int(obj_id), "target": "env", "value": value,
             "curve": NO_VALUE_SENTINEL},
        )

    async def async_set_env_curve(self, *, obj_id: int, curve: int) -> None:
        number = int(curve)
        await self._post_with_relogin(
            "/api/setObjState",
            {"id": int(obj_id), "target": "env", "value": NO_VALUE_SENTINEL,
             "curve": number if number > 0 else NO_VALUE_SENTINEL},
        )

    async def async_set_eng_goal(
        self, *, obj_id: int, goal: float | int
    ) -> None:
        # The cloud's "automatic" is -1; the controller takes the sentinel.
        value = NO_VALUE_SENTINEL if float(goal) < 0 else float(goal)
        await self._post_with_relogin(
            "/api/setObjState",
            {"id": int(obj_id), "target": "eng", "value": value},
        )

    async def async_set_heating_mode(
        self,
        *,
        mode_id: int | None = None,
        schedule_id: int | None = None,
    ) -> None:
        # Same payload as the controller's web UI: both keys are always sent,
        # the unused one is -1; both -1 means "Режим не выбран". The cloud
        # convention "0 = reset" is mapped to -1 as well.
        mode = int(mode_id) if mode_id and int(mode_id) > 0 else -1
        schedule = int(schedule_id) if schedule_id and int(schedule_id) > 0 else -1
        if mode > 0:
            schedule = -1
        result = await self._post_with_relogin(
            "/api/setObjState",
            {"action": "setHeatingMode", "mode": mode, "schedule": schedule},
        )
        # The web UI treats only status == 1 as success.
        if isinstance(result, dict) and "status" in result and result["status"] not in (1, True):
            raise LocalApiError(f"controller rejected setHeatingMode: {result}")

    async def async_set_security_mode(self, *, mode: bool) -> None:
        action = "armSecurity" if mode else "disarmSecurity"
        await self._post_with_relogin("/api/setObjState", {"action": action})


# --- translator: local JSON -> cloud-shaped getDeviceInfo dict ---

_LOCAL_TYPE_TO_CLOUD = {
    # (s.p3001, env.t) -> cloud env type string
    ("heating_circuit", LOCAL_T_ROOM): "room_temperature",
    ("heating_circuit", LOCAL_T_HEATING_CIRCUIT): "circuit_temperature",
    ("heating_circuit", LOCAL_T_PROBE): "boiler_temperature",
    ("dhw_circuit", LOCAL_T_DHW_CIRCUIT): "dhw_temperature",
    ("dhw_circuit", LOCAL_T_PROBE): "boiler_temperature",
}


def _safe_float(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f == NO_VALUE_SENTINEL:
        return None
    return f


def as_number(value: Any) -> float | None:
    """A finite number or None. The cloud sends some numbers as text
    ("weatherTemp": "10.8")."""
    if isinstance(value, bool):
        return None
    number = _safe_float(value)
    return number if number is not None and math.isfinite(number) else None


def _setting_int(settings: dict, key: str) -> int | None:
    value = _safe_float(settings.get(key))
    return None if value is None else int(value)


def _env_kind(env: dict) -> str:
    """"temperature" / "humidity" / "pressure", the way the web UI decides."""
    kind = (env.get("s") or {}).get(ENV_S_KIND)
    if kind:
        return str(kind)
    if env.get("t") == LOCAL_T_HUMIDITY:
        return "humidity"
    if env.get("t") == LOCAL_T_PRESSURE:
        return "pressure"
    return "temperature"


def _env_type(env: dict) -> str:
    kind = _env_kind(env)
    if kind == "humidity":
        return "room_humidity"  # the cloud's name for it
    if kind == "pressure":
        return "pressure"
    sub = (env.get("s") or {}).get("p3001") or ""
    t = env.get("t")
    return _LOCAL_TYPE_TO_CLOUD.get((sub, t), "temperature")


def env_controlled(env: dict) -> bool | None:
    """The web UI's "controlled": False for a plain value; None when not said."""
    flag = _setting_int(env.get("s") or {}, ENV_S_CONTROLLED)
    return None if flag is None else flag != 0


def _env_readonly(env: dict) -> bool:
    controlled = env_controlled(env)
    if controlled is not None:
        return not controlled
    # older snapshots without the flag: plain temperature probes
    return env.get("t") == LOCAL_T_PROBE


def env_active_curve(env: dict) -> int | None:
    curve = _setting_int(env.get("s") or {}, ENV_S_CURVE)
    return curve if curve is not None and curve > 0 else None


def env_curve_supported(env: dict) -> bool:
    support = _setting_int(env.get("s") or {}, ENV_S_CURVE_SUPPORT)
    return support is not None and support > 0


def eng_mode(eng: dict) -> int | None:
    """-1 automatic / 0 off / 1 on (the cloud's numbers); None when not known."""
    settings = eng.get("s") or {}
    if ENG_S_GOAL not in settings:
        return None
    goal = _safe_float(settings.get(ENG_S_GOAL))
    if goal is None or goal < 0:
        return ENG_MODE_AUTO
    return ENG_MODE_ON if goal > 0 else ENG_MODE_OFF


def env_goal(env: dict) -> float | None:
    """The manual goal; None = off, or heating by a curve."""
    return _safe_float((env.get("s") or {}).get(ENV_S_GOAL))


def curve_points(flat: Any) -> list[list[float]]:
    """[[outdoor °C, supply °C], ...] by outdoor temperature, from the
    controller's flat list "outdoor, supply, outdoor, supply, ..."."""
    if not isinstance(flat, (list, tuple)):
        return []
    points = []
    for x, y in zip(flat[::2], flat[1::2]):
        outdoor, supply = as_number(x), as_number(y)
        if outdoor is not None and supply is not None:
            points.append([outdoor, supply])
    return sorted(points)


def discrete_inputs(sensors: Any) -> dict[Any, dict[str, Any]]:
    """{id: {"name", "type", "on"}} of the discrete sensors in getSensors.

    The hardware id is left out on purpose: nothing needs it, and it would end
    up in diagnostics. "on" is None while the controller has no value.
    """
    found: dict[Any, dict[str, Any]] = {}
    for s in sensors if isinstance(sensors, list) else []:
        if not isinstance(s, dict) or s.get("type") not in DISCRETE_SENSOR_TYPES:
            continue
        if s.get("id") is None:
            continue
        value = _safe_float(s.get("value"))
        found[s["id"]] = {
            "name": str(s.get("name") or "").strip(),
            "type": s["type"],
            "on": None if value is None else value > 0,
        }
    return found


def local_extras(obj_state: dict | None) -> dict[str, Any]:
    """Facts only the controller knows, kept in data["_local"] for every source.

    Also used on the burner poller's fresh getObjState, so entities that read
    them (mode, curve and equipment selects) follow changes within seconds.
    """
    obj = obj_state or {}
    envs = obj.get("envs") or []
    controlled: dict[Any, bool] = {}
    curves: dict[Any, int | None] = {}
    for e in envs:
        flag = env_controlled(e)
        if flag is not None or e.get("t") == LOCAL_T_PROBE:
            controlled[e.get("i")] = not _env_readonly(e)
        if env_curve_supported(e):
            curves[e.get("i")] = env_active_curve(e)
    modes: dict[Any, int] = {}
    valves: list[Any] = []
    for g in obj.get("engs") or []:
        mode = eng_mode(g)
        if mode is not None:
            modes[g.get("i")] = mode
        if g.get("t") in LOCAL_VALVE_TYPES:
            valves.append(g.get("i"))
    return {
        "env_controlled": controlled,
        "env_curves": curves,
        "curves": [
            {
                "i": c.get("i"),
                "n": (c.get("n") or "").strip(),
                "d": curve_points(c.get("d")),
            }
            for c in obj.get("curves") or []
            if isinstance(c, dict)
        ],
        "eng_modes": modes,
        "eng_valves": valves,
    }


def translate_local_to_cloud(
    *,
    state: dict | None,
    obj_state: dict | None,
) -> dict[str, Any]:
    """Translate local /api/getState + /api/getObjState into cloud
    ``getDeviceInfo`` shape consumed by entity.py / sensor.py / climate.py.

    Missing-in-local fields are filled with reasonable defaults
    (modulation=0, weatherTemp=None, city='') so cloud-oriented
    entities don't crash.
    """
    state = state or {}
    obj = obj_state or {}

    # heaters
    heaters: list[dict[str, Any]] = []
    for h in obj.get("heaters", []) or []:
        st = h.get("st") or {}
        flags = int(h.get("f") or 0)
        # The controller's own web UI labels p100 "Подающая линия" and
        # p101 "Обратная линия"; the boiler target is not exposed locally.
        flow = _safe_float(st.get("p100"))
        ret = _safe_float(st.get("p101"))
        pressure = _safe_float(st.get("p109"))
        flame = bool(flags & HEATER_FLAG_FLAME)
        sev = int(h.get("sev") or 0)
        kind = KIND_BOILER if h.get("t", LOCAL_T_BOILER) == LOCAL_T_BOILER else ""
        heaters.append(
            {
                "id": h.get("i"),
                "name": h.get("n"),
                "disabled": False,
                "flowTemp": flow,
                "returnTemp": ret,
                "pressure": pressure,
                "targetTemp": None,
                "burnerHeating": flame and bool(flags & HEATER_FLAG_CH),
                "burnerWater": flame and bool(flags & HEATER_FLAG_DHW),
                "modulation": None,  # not exposed locally
                "severity": sev,
                "severityDesc": object_severity_text(sev, flags, kind),
                "_flags": flags,
            }
        )

    # envs
    envs: list[dict[str, Any]] = []
    for e in obj.get("envs", []) or []:
        st = e.get("st") or {}
        settings = e.get("s") or {}
        sev = int(e.get("sev") or 0)
        flags = int(e.get("f") or 0)
        envs.append(
            {
                "id": e.get("i"),
                "type": _env_type(e),
                "name": (e.get("n") or "").strip(),
                # None when the env has no sensor (e.g. DHW without a probe),
                # not 0 °C.
                "value": _safe_float(st.get("p1")),
                # The controller's web UI takes the goal from settings p3008
                # (sentinel = no manual goal, e.g. heating by curve). st.p4 is
                # a 0/1 flag, not a temperature.
                "target": _safe_float(settings.get(ENV_S_GOAL)),
                "demand": bool(flags & 0x80),
                "severity": sev,
                "severityDesc": object_severity_text(sev, flags, KIND_ENV),
                # heating by this curve (then there is no manual goal)
                "curve": env_active_curve(e),
                # Plain values (boiler room, return pipe probes) have nothing
                # to control: no climate / water_heater for them.
                "_readonly": _env_readonly(e),
            }
        )

    # engines
    engs: list[dict[str, Any]] = []
    for g in obj.get("engs", []) or []:
        flags = int(g.get("f") or 0)
        sev = int(g.get("sev") or 0)
        engs.append(
            {
                "id": g.get("i"),
                "type": "engine",
                "name": (g.get("n") or "").strip(),
                "turnedOn": bool(flags & 0x1),
                "mode": eng_mode(g),  # same numbers as the cloud's "mode"
                "severity": sev,
                "severityDesc": object_severity_text(sev, flags),
            }
        )

    # alarm objects in the cloud shape: "alarm" = triggered right now
    alarms: list[dict[str, Any]] = []
    for a in obj.get("alarms", []) or []:
        sev = int(a.get("sev") or 0)
        flags = int(a.get("f") or 0)
        alarms.append(
            {
                "id": a.get("i"),
                "type": a.get("alarmType") or "",
                "name": (a.get("n") or "").strip(),
                "alarm": sev == LOCAL_SEV_CRITICAL and bool(flags & ALARM_FLAGS_TRIGGERED),
                "severity": sev,
                "severityDesc": object_severity_text(sev, flags, KIND_ALARM),
            }
        )

    severity = int(obj.get("deviceSeverity") or 0)
    inet_up = str(state.get("inet") or "0") == "1"

    # Allowed goal range per env, exactly as the controller's web UI does:
    # goalMin = settings p3012, goalMax = settings p3011.
    env_limits: dict[Any, tuple[float, float]] = {}
    for e in obj.get("envs", []) or []:
        settings = e.get("s") or {}
        lo, hi = _safe_float(settings.get("p3012")), _safe_float(settings.get("p3011"))
        if lo is not None and hi is not None and lo < hi:
            env_limits[e.get("i")] = (lo, hi)

    return {
        "heaters": heaters,
        "envs": envs,
        "engs": engs,
        "alarms": alarms,
        "dataActual": True,
        "severity": severity,
        "severityDesc": device_severity_text(severity, int(obj.get("deviceFlags") or 0)),
        "weatherTemp": None,
        "city": "",
        # Local extras — non-cloud fields used by local-aware sensors
        "_local": {
            "inet": inet_up,
            "wifiSsid": state.get("wifiSsid") or "",
            "gsmRssi": _safe_float(state.get("gsmRssi")),
            "gsmBalance": _safe_float(state.get("gsmBalance")),
            "gsmCarrier": state.get("gsmCarrier") or "",
            "serial": state.get("serial") or "",
            "sched": obj.get("sched"),
            "hMode": obj.get("hMode"),
            "hModes": obj.get("hModes") or [],
            "scheds": obj.get("scheds") or [],
            "deviceFlags": obj.get("deviceFlags"),
            "simSignal": obj.get("simSignal"),
            "simBalance": obj.get("simBalance"),
            # true/false only when security is set up on the controller;
            # its web UI shows "Поставить на охрану" unless this is true
            "securityArmed": obj.get("securityArmed"),
            "env_limits": env_limits,
            **local_extras(obj),
        },
    }
