"""The car refusing the current the charger offers (`execution/car_start.py`): the charge started in the car once per
plug-in, the status line and the notice told once."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ..plan_car_ended import SUSPENDED_EV as SUSPENDED_EV_STATUS
from ..car_start import (
    CAR_START_AFTER_S,
    CAR_START_CALL_GIVE_UP_S,
    CarStartMemory,
    counts_as_estimate,
    LINE_REFUSES,
    LINE_STARTED,
    level_allows_start,
    start_ceiling_percent,
)
from ..target_stop import SocReading
from ...runtime import entry_task
from ...vehicles import vehicle_charge_start as _charge_start
from .. import top_off
from .decide import car_refusal as decide
from .values import _optional_percent

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class CarRefusal(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    # ------------------------------------------------------------------ the car refusing the offered current

    def set_car_start_target(self, target: Callable[[], tuple[str | None, float | None]] | None) -> None:
        """Who names the car at this charger and its target where the plan does not (a person's Start, the sun's, a
        plan with no target): `(vehicle id, target percent)`, either `None` when not known (`_look_at_car_start`)."""
        self._car_start_target = target

    def _car_start_memory(self) -> CarStartMemory:
        """This plug-in's start in the car and notice: begun afresh at each plug-in and unplug, with a notice told
        before a restart in this plug-in brought back (`_restore_car_refuses`)."""
        memory = self._car_start
        if memory.generation != self._session_generation:
            if memory.generation is not None:
                # A plug-in ended (or began) here: a notice of the plug-in before is never brought back, and its line
                # is noted as gone, so a restart does not bring it back either.
                self._car_refuses_restore_pending = False
                if memory.line == LINE_REFUSES:
                    entry_task(
                        self.hass,
                        self.entry_id,
                        _charge_start.async_note_notice(self.hass, memory.vehicle_id, memory.plug_in, line=False),
                        "noting the car's notice",
                    )
            memory.begin(self._session_generation)
            self._car_refusal.reset()
        if self._car_refuses_restore_pending:
            self._restore_car_refuses(memory)
        return memory

    def _car_start_plug_in(self) -> str | None:
        """What names this plug-in for the stored start and notice: the plug-in instant, `None` when not known."""
        return None if self._plugged_in_at is None else self._plugged_in_at.isoformat()

    def _restore_car_refuses(self, memory: CarStartMemory) -> None:
        """A notice told before a restart in this plug-in: told, never again, and its status line back at once until
        the car draws (so neither this notifier nor an app's own check tells it twice, and the plain "the car takes no
        current" stays held back)."""
        connected = self.adapter.vehicle_connected()
        plug_in = None if connected is None else self._car_start_plug_in()
        vehicle_id = None if not connected or plug_in is None else self._car_start_subject()[0]
        look = decide.refuses_restore_look(connected=connected, plug_in=plug_in, vehicle_id=vehicle_id)
        if look == "later":
            # Not known yet whether the car is still there, or nothing names the car yet (the settings are wired after
            # the controller): looked for again later.
            return
        if look == "done":
            self._car_refuses_restore_pending = False
            return
        assert vehicle_id is not None and plug_in is not None
        self._car_refuses_restore_pending = False
        stored = _charge_start.stored_notice(self.hass, vehicle_id, plug_in)
        if stored is None:
            return
        memory.told = True
        memory.vehicle_id, memory.plug_in = vehicle_id, plug_in
        memory.since = stored["at"]
        if stored["line"]:
            memory.line = LINE_REFUSES
            memory.level_percent = _optional_percent(stored["soc_percent"])
            memory.target_percent = _optional_percent(stored["target"])

    @property
    def car_start_at(self) -> datetime | None:
        """When SpotNav's start of the charge in the car answered in this plug-in (when it was sent, while it is on
        its way), or `None` (`execution/car_start.py`): the car's end of a charge counts its idling from then."""
        memory = self._car_start_memory()
        return memory.answered_at or memory.started_at

    @property
    def car_start_status(self) -> dict[str, Any] | None:
        """The status line of the car refusing the offered current, or `None`: `{"state": "started"}` from the start
        in the car while the car still refuses, `{"state": "refuses", "soc_percent", "target", "since"}` once the
        person is told, until the car draws or is unplugged (the level and the target, capped by the car's own limit,
        it was told with, and when it was told, kept across a restart)."""
        memory = self._car_start_memory()
        if memory.line is None:
            return None
        return {
            "state": memory.line,
            "soc_percent": memory.level_percent,
            "target": memory.target_percent,
            "since": memory.since,
        }

    @property
    def car_refuses_notice(self) -> dict[str, Any] | None:
        """The "the car takes no current" notice of this plug-in, to be told once (`notifications/notifier.py`):
        `{"at", "soc_percent", "target"}`, or `None` (none, or told before a restart)."""
        memory = self._car_start_memory()
        if memory.told_at is None:
            return None
        return {"at": memory.told_at, "soc_percent": memory.level_percent, "target": memory.target_percent}

    @property
    def start_not_taken_since(self) -> datetime | None:
        """When a start the car did not take was asked (`execution/start_not_taken.py`), or `None`: also while another
        reason the car takes nothing is said or holds (the car refusing the offered current, load balancing's pause, a
        phase switch settling, the car ending the charge by itself, a discharge)."""
        if (
            self._car_start_memory().line is not None
            or self.paused_by_balancing
            or self.phase_switch_settling
            or self.hands_off
            or self._car_finished()
        ):
            return None
        return self._start_not_taken.since(
            dt_util.utcnow(), charging=self.charging, connected=self.adapter.vehicle_connected()
        )

    def _car_start_subject(self) -> tuple[str | None, float | None]:
        """The car at this charger and its target: the plan's, for the plan's charge, else what the settings name
        (`set_car_start_target`)."""
        settings: tuple[str | None, float | None] = (None, None)
        if self._car_start_target is not None:
            try:
                vehicle_id, target = self._car_start_target()
                settings = (vehicle_id, target)
            except Exception:  # noqa: BLE001 - an unreadable setting names no car
                _LOGGER.debug("car_start_subject: ignored failure (an unreadable setting names no car)", exc_info=True)
        plan = self.plan
        return decide.car_start_subject(
            settings,
            plan_charge=plan is not None and self._is_plan_charge,
            plan_vehicle=None if plan is None else plan.vehicle_id,
            plan_target=None if plan is None else plan.target_soc_percent,
        )

    def _car_start_level(self, vehicle_id: str | None) -> tuple[float | None, bool]:
        """The car's level read now, and whether it counts as an estimate (`car_start.counts_as_estimate`)."""
        reading: SocReading | None = None
        if self._soc_reader is not None:
            try:
                reading = self._soc_reader(vehicle_id)
            except Exception:  # noqa: BLE001 - an unreadable car is a level not known
                _LOGGER.debug("car_start_level: ignored failure (an unreadable car is a level not known)", exc_info=True)
        if reading is None or reading.soc_percent is None:
            return None, False
        return reading.soc_percent, counts_as_estimate(bool(reading.estimated), reading.age_s)

    def _car_start_allowed_level(self, memory: CarStartMemory) -> bool:
        """The car's level read again now still allows a start (or a notice): below the target and the car's own limit
        by the margin for what it is. The level and the target are kept for the status line."""
        vehicle_id, target = self._car_start_subject()
        level, estimated = self._car_start_level(vehicle_id)
        limit = self.vehicle_limit_percent(vehicle_id)
        if not level_allows_start(level, target, limit, estimated=estimated):
            return False
        memory.level_percent = level
        memory.target_percent = start_ceiling_percent(target, limit)
        return True

    def _car_refuses_offer(self, connector_status: str | None) -> bool:
        """Whether the charger's status says it offers current and the car refuses it: OCPP's `SuspendedEV` on the
        connector, else the profile's verified values (`ChargerAdapter.car_refuses_offer`)."""
        if self.ocpp_target is not None or self.adapter.is_ocpp:
            return decide.refuses_by_status(connector_status, SUSPENDED_EV_STATUS)
        return self.adapter.car_refuses_offer()

    @callback
    def _look_at_car_start(self) -> None:
        """One look at a charge SpotNav runs for the car refusing the offered current (`execution/car_start.py`): once
        per plug-in the charge is started in the car through its charge switch; a car that still refuses, or whose
        start cannot be made, is told once per plug-in. Only for a car with a known charge switch confirmed to be the
        car at this charger; never anything turned off."""
        if self._shut_down:
            return
        memory = self._car_start_memory()
        now = dt_util.utcnow()
        facts = self.charge_progress_facts()
        drawing = top_off.car_drawing(
            connector_status=facts.connector_status,
            current_a=facts.current_import_a,
            power_mode=facts.power_mode,
            power_w=facts.power_w,
            idle_power_w=facts.idle_power_w,
        )
        if drawing is True and memory.line is not None:
            _LOGGER.info("SpotNav charger %s: the car takes the charge", self.entry_id)
            if memory.line == LINE_REFUSES:
                entry_task(
                    self.hass,
                    self.entry_id,
                    _charge_start.async_note_notice(self.hass, memory.vehicle_id, memory.plug_in, line=False),
                    "noting the car's notice",
                )
            memory.line = None
            self._notify()
        refused_s = self._car_refusal.observe(
            now=now,
            owned=self._owner_origin is not None and not self._target_stopping,
            control_on=self._control_on,
            drawing=drawing,
            refuses_offer=self._car_refuses_offer(facts.connector_status),
            offered_a=self.adapter.offered_current_a(),
            held=self.adapter.held_by_charger(),
            balancing_paused=self._balancing.paused or self.balancing_stop_on_its_way,
            start_pending=self.start_pending,
            phase_switch_settling=self.phase_switch_settling,
        )
        call = decide.car_start_call(
            started_at=memory.started_at, answered_at=memory.answered_at, now=now, give_up_s=CAR_START_CALL_GIVE_UP_S
        )
        if call == "waiting":
            # The call in the car is on its way (it may wake the car first): nothing is decided until it answers.
            return
        if call == "timed_out":
            # A call that never answered (a store write that hangs, say) counts as timed out: the car has had its
            # time, and what follows is decided as after a timeout.
            _LOGGER.info("SpotNav charger %s: the start in the car did not answer; taken as timed out", self.entry_id)
            memory.answered_at = now
            self._car_refusal.reset()
            return
        if refused_s is None and memory.line == LINE_STARTED:
            # The start's moment is over (the charge ended, or the charger holds it): no line for it.
            memory.line = None
            self._notify()
        if not decide.refusal_acted_on(refused_s, after_s=CAR_START_AFTER_S, told=memory.told):
            return
        assert refused_s is not None
        vehicle_id, _target = self._car_start_subject()
        if not _charge_start.has_charge_switch(self.hass, vehicle_id) or not _charge_start.car_here(
            self.hass, self.entry_id, vehicle_id
        ):
            # Not a car SpotNav can start, or not confirmed to be the car here (any more): as before (the plain
            # notice, the car's end), with no line of a start.
            if memory.line == LINE_STARTED:
                memory.line = None
                self._notify()
            return
        plug_in = self._car_start_plug_in()
        if plug_in is None:
            # Nothing names this plug-in, so nothing keeps a restart from repeating a start: as before.
            return
        if not self._car_start_allowed_level(memory):
            # Full, at its own limit, a level not known, or an estimate too close to call: the car refuses rightly.
            if memory.line == LINE_STARTED:
                memory.line = None
                self._notify()
            return
        memory.vehicle_id, memory.plug_in = vehicle_id, plug_in
        if memory.line == LINE_STARTED:
            _LOGGER.info(
                "SpotNav charger %s: the car still takes no current %.0f s after the charge was started in it",
                self.entry_id,
                refused_s,
            )
            self._car_refuses(memory, now)
            return
        assert vehicle_id is not None
        reason = (
            _charge_start.SKIP_SAME_PLUG_IN
            if memory.started_at is not None
            else _charge_start.charge_start_skip_reason(self.hass, vehicle_id, plug_in)
        )
        if reason == _charge_start.SKIP_BUSY:
            # Another charger's start in this car is on its way: looked at again.
            return
        if reason is None:
            memory.started_at = now
            memory.answered_at = None
            memory.line = LINE_STARTED
            self._car_refusal.reset()
            _LOGGER.info(
                "SpotNav charger %s: the car took no current for %.0f s at %.0f %% (target %.0f %%); starting the "
                "charge in the car",
                self.entry_id,
                refused_s,
                memory.level_percent,
                memory.target_percent,
            )
            entry_task(
                self.hass,
                self.entry_id,
                self._async_logged(
                    self._async_car_start(memory, vehicle_id, plug_in, self._session_generation, now),
                    "the start of the charge in the car",
                ),
                "the start of the charge in the car",
            )
            self._notify()
            return
        _LOGGER.info(
            "SpotNav charger %s: the car took no current for %.0f s at %.0f %% (target %.0f %%); the charge is not "
            "started in the car (%s)",
            self.entry_id,
            refused_s,
            memory.level_percent,
            memory.target_percent,
            reason,
        )
        self._car_refuses(memory, now)

    async def _async_car_start(
        self, memory: CarStartMemory, vehicle_id: str, plug_in: str, generation: int, started_at: datetime
    ) -> None:
        """Make the start in the car and take its answer: the second wait counts from it; a start that failed (or
        could not be made after all) is told as the car refusing, its level read again first. An answer that comes
        after the plug-in ended, or after the look gave up on it (`CAR_START_CALL_GIVE_UP_S`), changes nothing."""
        result = await _charge_start.async_start_charge_in_car(self.hass, vehicle_id, plug_in)
        if (
            self._shut_down
            or generation != self._session_generation
            or memory.generation != generation
            or memory.started_at != started_at
            or memory.answered_at is not None
        ):
            return
        memory.answered_at = dt_util.utcnow()
        self._car_refusal.reset()
        if decide.start_answer_refuses(
            result,
            answered_ok=(_charge_start.RESULT_OK, _charge_start.RESULT_TIMEOUT),
            line_started=memory.line == LINE_STARTED,
        ):
            _LOGGER.info("SpotNav charger %s: the start in the car did not go out (%s)", self.entry_id, result)
            if self._car_start_allowed_level(memory):
                self._car_refuses(memory, memory.answered_at)
                return
            memory.line = None
        self._notify()

    def _car_refuses(self, memory: CarStartMemory, now: datetime) -> None:
        """The car refuses though SpotNav could not (or did not get it to) take the charge: the status line until it
        draws or is unplugged, and the notice once per plug-in, stored with its level and target so a restart neither
        tells it again nor loses the line. The level is read again by the caller (`_car_start_allowed_level`)."""
        memory.line = LINE_REFUSES
        memory.told = True
        stored = _charge_start.stored_notice(self.hass, memory.vehicle_id, memory.plug_in)
        if stored is None:
            memory.told_at = now
            memory.since = now
            entry_task(
                self.hass,
                self.entry_id,
                _charge_start.async_note_notice(
                    self.hass,
                    memory.vehicle_id,
                    memory.plug_in,
                    at=now,
                    soc_percent=memory.level_percent,
                    target=memory.target_percent,
                ),
                "noting the car's notice",
            )
        else:
            memory.since = stored["at"]
        self._notify()

