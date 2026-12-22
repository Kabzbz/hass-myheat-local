"""Lasting problems shown in Settings → System → Repairs.

Short outages are normal here (a slow controller, a cloud that hangs) and stay
in the log; only what lasts and needs the owner gets there. Each issue goes
away by itself once the cause is gone.

Not named repairs.py: Home Assistant looks for fix dialogs in a file with that
name, and there is nothing to fix with a button.
"""

from __future__ import annotations

import time

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import CONF_NAME, DEFAULT_NAME, DOMAIN
from .local_api import DEVICE_FLAG_SIM_LOW

CLOUD_DOWN = "cloud_unreachable"      # the cloud does not answer
CLOUD_NO_DATA = "cloud_no_data"       # it does, but hears nothing from the controller
LOGIN_REFUSED = "local_login_refused"
SIM_LOW = "sim_balance_low"

CLOUD_SILENT_SECONDS = 3600
LOGIN_REFUSED_SECONDS = 600


class MhIssues:
    """Opens and closes the integration's issues; checked after every poll."""

    def __init__(self, hass: HomeAssistant, entry, local_client) -> None:
        self._hass = hass
        self._entry = entry
        self._local = local_client
        self._open: set[str] = set()
        self._cloud_problem: str | None = None
        self._cloud_since = 0.0
        self._cloud_since_text = ""

    @callback
    def note_cloud(self, problem: str | None) -> None:
        """How the last cloud request went: None = fine, else CLOUD_*."""
        if problem is not None and self._cloud_problem is None:
            self._cloud_since = time.monotonic()
            self._cloud_since_text = dt_util.now().strftime("%d.%m %H:%M")
        self._cloud_problem = problem

    @callback
    def check(self, device_flags: int, balance: float | None) -> None:
        now = time.monotonic()
        silent = (
            self._cloud_problem is not None
            and now - self._cloud_since >= CLOUD_SILENT_SECONDS
        )
        for key in (CLOUD_DOWN, CLOUD_NO_DATA):
            self._set(key, silent and self._cloud_problem == key, since=self._cloud_since_text)
        refused_at = self._local.auth_failed_since if self._local is not None else None
        self._set(
            LOGIN_REFUSED,
            refused_at is not None and now - refused_at >= LOGIN_REFUSED_SECONDS,
        )
        # The controller's own opinion: the limit is set in MyHeat, and without
        # a SIM card the balance is not a number at all.
        self._set(
            SIM_LOW,
            bool(device_flags & DEVICE_FLAG_SIM_LOW),
            balance="—" if balance is None else f"{balance:g}",
        )

    @callback
    def clear(self) -> None:
        for key in list(self._open):
            self._set(key, False)

    def _set(self, key: str, active: bool, **placeholders: str) -> None:
        if active == (key in self._open):
            return
        issue_id = f"{key}_{self._entry.entry_id}"
        if not active:
            self._open.discard(key)
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return
        self._open.add(key)
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
            translation_placeholders={
                "name": self._entry.data.get(CONF_NAME, DEFAULT_NAME),
                **placeholders,
            },
        )
