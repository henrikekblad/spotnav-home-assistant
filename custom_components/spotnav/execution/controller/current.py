"""The charging current: the one the person set, the request on record, every write to the charger
(`_assign_current_locked`, under `_assign_lock`), the range it can be asked for and a switch-only charger's switched
current."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from ...vehicles.ocpp_identity import discover_controls, OcppCurrentControls
from ..chargers.base import (
    ASSIGN_RATE_LIMITED,
    IN_EFFECT_OUTCOMES,
    MODULATION_WRITES,
    WRITE_REGULATOR,
    WRITE_RESEND,
    WRITE_SESSION_START,
    WRITE_SETTING,
)
from ..switched_current import SwitchedCurrent, SwitchedCurrentValue
from .const import ABSOLUTE_MAX_AMPS, ABSOLUTE_MIN_AMPS, REGULATED_SHUT_DOWN, REGULATED_STOPPING
from .values import _safe_float, _validate_current_limit_state, charger_current_range, power_range

_LOGGER = logging.getLogger(__name__)


class Current:
    """A mixin of `ChargingController`, on its state (see the module)."""

    def _setting_amps(self) -> int | None:
        """The charging current the person set for this charger ("Laddström", the settings' `amps`), or `None` when
        none is set or the settings cannot be read. Every start that names no current starts at it."""
        from ...runtime import domain_data  # imported here: `runtime` reaches this module

        try:
            store = domain_data(self.hass).auto_store
            amps = None if store is None else store.settings(self.entry_id).amps
        except Exception:  # noqa: BLE001 - a start must not fail on reading a setting; the plan's current stands
            _LOGGER.debug("SpotNav charger %s: the charging current could not be read", self.entry_id, exc_info=True)
            return None
        return amps if isinstance(amps, int) and amps > 0 else None

    async def async_apply_setting_current(self) -> None:
        """The person changed the charging current: the charge SpotNav runs takes it now, not at the next plan
        (`_apply_setting_current_locked`). Under the operation lock, so it never lands inside a Start, a Stop or a
        plan replacement."""
        async with self._lock:
            await self._apply_setting_current_locked()

    async def _apply_setting_current_locked(self) -> None:
        """Record the current the person set as the charge's request and write it to the charger, when a charge of
        SpotNav's that is not the sun's runs (a plan's, a top-off's, a person's, a Charge-now one, the car's minimum
        level). The sun writes its own current, under the setting as its ceiling: its charges are left alone, as is a
        charge nobody of ours began.

        * The write is capped by what load balancing allows now (`_site_capped_amps`) and goes through the charger's
          policy for repeated writes (`WRITE_SETTING` is one of `MODULATION_WRITES`): its least interval and rate
          limit, a flash-stored setting never rewritten (it takes the new current at the next start), a paused charge
          not lifted. A write the rate limit holds back is owed and goes out once the policy allows, as the setting
          stands then (`_setting_current_retry`).
        * A charge load balancing holds paused, or a charger whose current SpotNav does not set, only records it:
          the regulator's resume and the site's reckoning read the request.
        * The plan's energy estimate may be off after a change; the check of a charge behind its plan plans again.
        """
        self._setting_write_owed = False
        self._cancel_setting_retry()
        if self._shut_down:
            return
        amps = self._setting_amps()
        origin = self._owner_origin
        if amps is None or origin is None or origin == "solar":
            return
        try:
            self._validate_amps(amps)
        except ValueError:
            _LOGGER.debug("SpotNav charger %s: the charging current %s A is out of range", self.entry_id, amps)
            return
        if amps != self._requested_current_a:
            self._requested_current_a = amps
            await self._async_save()
        if (
            self.is_commandable
            and not self.is_switch_only
            and self._control_on
            and not self._balancing.paused
            and not self._stop_in_flight
        ):
            outcome = await self._async_assign_current_outcome(amps, reason=WRITE_SETTING, capped=True)
            if outcome == ASSIGN_RATE_LIMITED:
                self._arm_setting_retry()
        self._notify()

    def _arm_setting_retry(self) -> None:
        """Owe the held-back write, and take it up once the charger's policy allows one."""
        self._setting_write_owed = True
        wait_s = max(1.0, self.adapter.current.wait_s() + 1.0)
        self._setting_retry_cancel = async_track_point_in_utc_time(
            self.hass, self._setting_current_retry, dt_util.utcnow() + timedelta(seconds=wait_s)
        )

    @callback
    def _setting_current_retry(self, _now: datetime | None = None) -> None:
        self._setting_retry_cancel = None
        if not self._setting_write_owed or self._shut_down or self.hass.is_stopping:
            # Home Assistant's stop cancels no point-in-time timer: no raise after load balancing shut down.
            return
        self._async_spawn(self.async_apply_setting_current(), "the changed charging current's write")

    def _cancel_setting_retry(self) -> None:
        cancel = self._setting_retry_cancel
        self._setting_retry_cancel = None
        if cancel is not None:
            cancel()

    async def async_set_requested_current(self, amps: int) -> None:
        """Record a new requested current. Writes nothing to the charger, ever.

        The modulation path for solar: solar decides how much the car should want, never how much it gets
        now. Where active control writes this charger, site capacity's damped, yield-stepped write reads
        `requested_current_a` on its next pass and applies it, capped by the fuse; anywhere else solar writes it
        itself, rate-limited and capped (`async_write_solar_current`). `async_start` would write at once and undamped, bypassing every
        deadband, dwell and yield-stepping protection. It never toggles the charge control switch.

        Takes the operation lock: a modulation must not land mid plan-replacement or stop.
        """
        async with self._lock:
            await self._set_requested_current_locked(amps)

    async def _set_requested_current_locked(self, amps: int) -> None:
        """The record itself. Runs with the operation lock held."""
        self._validate_amps(amps)
        self._requested_current_a = amps
        await self._async_save()
        self._notify()

    async def _async_assign_current(self, amps: int) -> None:
        """Assign this current to the charger, best-effort, discarding the outcome.

        The site regulator's and `async_start`'s entry point; see `_async_assign_current_outcome`.
        """
        await self._async_assign_current_outcome(amps)

    async def _async_assign_current_outcome(
        self, amps: int, *, verify: bool = False, reason: str = WRITE_SESSION_START, capped: bool = False
    ) -> str:
        """Ask the charger's adapter to assign this current, or say why not.

        Returns `ASSIGN_ASSIGNED` when the write was sent (with `verify`, read back and found to carry
        `amps`), else a stable code naming what stopped it. This is the one place a charger's assigned
        current is written by regular control. It holds `_assign_lock` for the whole read-modify-write, so
        the regulator's writes, a Start's and the active-control restore never interleave.

        `ChangeConfiguration` on `AssignedCurrent` modulates a running charge with no charging profile and
        no reboot; it runs only for a charger that opted in, and there is no fallback to
        `number.set_value`. Best effort: the request is recorded by the caller either way, and every way
        this cannot proceed logs one warning naming no entity and writes nothing.

        `capped` holds the write to what the site allows now, read under `_assign_lock` (`_site_capped_amps`).
        Every write that is not the regulator's own is told to the site once it is in effect (`_tell_site`).
        """
        if reason in MODULATION_WRITES and self._stop_in_flight:
            # A stop holds `_assign_lock` while its command is on its way: the regulator's write never waits
            # for it, it is simply not sent (`_assign_current_locked` checks again once the lock is held).
            return REGULATED_STOPPING
        async with self._assign_lock:
            return await self._assign_current_locked(amps, verify=verify, reason=reason, capped=capped)

    async def _assign_current_locked(
        self, amps: int, *, verify: bool, reason: str, capped: bool = False
    ) -> str:
        """The write itself. Runs with `_assign_lock` held."""
        if reason in MODULATION_WRITES and self._shut_down:
            return REGULATED_SHUT_DOWN
        if reason in MODULATION_WRITES and self._stop_in_flight:
            # The regulator writes without the operation lock: a stop on its way (or one that began while this
            # write waited for `_assign_lock`) is not lifted by a current sent under it.
            return REGULATED_STOPPING
        if capped:
            amps = self._site_capped_amps(amps)
        # Everything below is the adapter's: for an OCPP charger the very same read, rewrite and
        # write of `AssignedCurrent` it has always been (`OcppAssignedCurrent`); for any other, a
        # write under the platform's policy.
        outcome = await self.adapter.async_set_current(amps, reason=reason, verify=verify)
        if reason in (WRITE_SESSION_START, WRITE_RESEND):
            if outcome in IN_EFFECT_OUTCOMES:
                self._owed_current = False
            elif not self.adapter.current_ready() and not self.adapter.policy.session_bound:
                # The charger's integration has not loaded its current service or entity: the session's current is
                # owed, and written once it has (a session-bound number has its own wait, `_start_write_pending`).
                self._owe("the charge's current", current=True)
        if reason != WRITE_REGULATOR and outcome in IN_EFFECT_OUTCOMES:
            # The regulator knows its own writes; every other one the site must be told.
            self._tell_site(self._written_amps(amps, outcome), reason)
        return outcome

    def _current_limit_entity_value(self) -> int | None:
        """The charger's live current setpoint, fully validated; read only, never written back.

        The single call site for reading this entity, so `setpoint_current_a` and `resolve_current` agree
        on validity. Two entities can answer, in order: the configured current-limit entity, then the OCPP
        session limit of this charger's target. The second is a diagnostic reading, not an actuator, and is
        often `unavailable` outside a transaction (unknown, not zero). A charger given a power (a DC charger) answers
        with its power limit as the current per phase it is written from (`PowerCurrent.read_back_a`).
        """
        if power_range(self.adapter.current) is not None:
            amps = self.adapter.current.read_back_a()
            return amps if amps is not None and ABSOLUTE_MIN_AMPS <= amps <= ABSOLUTE_MAX_AMPS else None
        if self.current_limit:
            value = _validate_current_limit_state(self.hass.states.get(self.current_limit))
            if value is not None:
                return value
        controls = self.ocpp_controls
        if self.current_limit_none or controls is None or controls.session_limit_entity is None:
            return None
        return _validate_current_limit_state(
            self.hass.states.get(controls.session_limit_entity)
        )

    def current_range(self) -> dict[str, Any]:
        """The current this charger can be asked for, `{min_a, max_a, source}`.

        The ceiling is the lowest `max` stated by the configured current-limit number, the OCPP connector's
        session limit and the OCPP station maximum: each is a ceiling, so the smallest binds. `source` names
        the entity that supplied it. If none states one, the everyday 32 A; never above `ABSOLUTE_MAX_AMPS`.

        A charger given a power (`CURRENT_CONTROL_POWER`, a DC charger) states its ceiling as its rating turned into
        the current per phase it is (`PowerCurrent.max_a`), and adds `kw_per_a` (the kW one ampere per phase is
        written as), so the card shows the power. The key is there for such a charger only.
        """
        power = power_range(self.adapter.current) if self.adapter.current_enabled else None
        if power is not None:
            return power
        return charger_current_range(
            self.hass, self.current_limit, self.ocpp_controls, current_limit_none=self.current_limit_none
        )

    @property
    def ocpp_controls(self) -> OcppCurrentControls | None:
        """The OCPP roles around this charger's target, or `None` when it has no unique target.

        Discovered from the registry on each read rather than copied into the config entry. Side-effect
        free; it also finds a session limit whose state is `unavailable`.
        """
        if self.ocpp_target is None:
            return None
        return discover_controls(self.hass, self.ocpp_target)

    @property
    def switched_current_learner(self) -> SwitchedCurrent:
        """The learner the site feeds this charger's readings to (`site/site_capacity_controller/`)."""
        return self._switched

    @property
    def last_switch_command(self) -> tuple[str, datetime] | None:
        """The last start (`on`) or stop (`off`) sent to the charge control, and when."""
        return self._last_switch_command

    def configured_charging_current_a(self) -> float | None:
        """The charging current the person set for this charger: the current Auto plans with ("Laddström"), else
        the plan's, else the last one asked for; `None` when none is set. The setting is read as every start reads
        it (`_setting_amps`): a whole positive number, and a store that cannot be read is no setting."""
        amps: int | None = self._setting_amps()
        if amps is None and self.plan is not None:
            amps = self.plan.amps
        if amps is None:
            amps = self._requested_current_a
        return None if amps is None or amps <= 0 else float(amps)

    def switched_current(self) -> SwitchedCurrentValue:
        """The current this switch-only charger is reckoned at, and its source (`SwitchedCurrent.value`). Never
        raises: load balancing reads it on every pass, and an unreadable setting falls back to the default."""
        try:
            configured = self.configured_charging_current_a()
        except Exception:  # noqa: BLE001 - the fuse's protection must not depend on reading a setting
            _LOGGER.debug("SpotNav charger %s: the charging current could not be read", self.entry_id, exc_info=True)
            configured = None
        return self._switched.value(configured)

    def switched_current_observed(self) -> None:
        """The site fed the learner: save soon when what it learned moved enough to keep."""
        self._save_memory_soon()

    def validate_amps(self, amps: int) -> None:
        """Refuse a current outside the supported range and the charger's own limit (`ValueError`), changing nothing."""
        self._validate_amps(amps)

    def _validate_amps(self, amps: int) -> None:
        if amps < ABSOLUTE_MIN_AMPS or amps > ABSOLUTE_MAX_AMPS:
            raise ValueError("Charging current is outside the supported range")
        if not self.current_limit:
            return
        state = self.hass.states.get(self.current_limit)
        if state is None:
            return
        # A non-numeric min/max attribute is ignored; the absolute bounds still apply.
        minimum = _safe_float(state.attributes.get("min"))
        maximum = _safe_float(state.attributes.get("max"))
        if minimum is not None and amps < minimum:
            raise ValueError(f"Charging current must be at least {minimum:g} A")
        if maximum is not None and amps > maximum:
            raise ValueError(f"Charging current must be at most {maximum:g} A")
