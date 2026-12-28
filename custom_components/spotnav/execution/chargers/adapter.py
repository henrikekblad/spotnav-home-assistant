"""The charger adapter: one small surface over every way SpotNav can drive a charger.

`ChargerAdapter` answers what the controller needs and nothing else: start, stop, set a current,
whether the charger is charging, what current it measures, its energy register, and what it supports
(`AdapterCapabilities`) under which write policy (`charger_profiles.WritePolicy`). It is built from
two interchangeable parts plus read-only facts:

* a **start/stop path**: a switch (optionally inverted), a select option, a button pair, or a
  vendor's own service (`generic.py`, `easee.py`);
* a **current path**: none, OCPP's `ChangeConfiguration` on `AssignedCurrent` (`ocpp.py`),
  `number.set_value` under the write policy, or a vendor's own service; each is built by the factory
  its module registered (`registry.py`);
* read-only facts: a status sensor and the values that mean charging, measured-current sensors (A or
  mA) and the energy register;
* optional capabilities, found by the charger's platform through the entity registry each time they are
  asked for: a `PhaseSwitch` (one or three phases) where the integration offers one.

The adapter also keeps, for its controller, what the charger carried on its current path before SpotNav first
wrote it (`PreSpotnavCurrent`): read once, through the current path's own read-back (`CurrentPath.async_present_a`),
just before the first command that writes a current goes out, and never again. The charger's hand-back gives that
value back when its SpotNav entry is deleted (`execution/charger_handback.py`).

The controller keeps its locks, deadband, dwell and yield stepping; this module only decides whether
one write may go out *now* and sends it. Nothing here waits for a rate limit: a write the policy does
not allow is refused with a stable code and the controller decides what that means for the fuse
(`ChargingController.async_apply_regulated_current`). Every write is reported as written only after
the service call returned.

**Hands off while the car discharges** (`discharging`): a charger whose status reads one of its profile's
`discharge_values` (Sigenergy's DC charger discharging the car into the house) is sent nothing at all, a start, a
stop, a current or a phase switch, until it reads something else: SpotNav has no discharge of its own, and a command
there would end the one the person started. The controller decides nothing for it meanwhile either; this is the last
guard. A charger that draws meanwhile (its measured current at least `DISCHARGE_DRAW_A`) is not discharging,
whatever its status says, so a status that lags a charge never hides it from load balancing.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from homeassistant.core import callback, CALLBACK_TYPE, HassJob, HomeAssistant
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ...util import error_text
from ...const import DEFAULT_MIN_CURRENT_A
from ...vehicles.ocpp_identity import connector_sensor_entity_id, OcppConnectorTarget, STATUS_CONNECTOR_KEY
from ...vehicles.soc_estimate import read_energy_register_kwh
from ..charge_progress import connector_status
from ..charger_connection import (
    CHARGING,
    CONNECTED,
    FINISHED,
    normalise_ocpp,
    no_vehicle_values,
    normalise_status,
    PAUSED,
    UNKNOWN,
)
from ..charger_profiles import OCPP_NUMBER_POLICY, OCPP_POLICY, profile_for, WritePolicy
from .base import (
    _amps_factor,
    _finite,
    _lower,
    AdapterCapabilities,
    ASSIGN_ASSIGNED,
    ASSIGN_IGNORED_WHILE_PAUSED,
    ASSIGN_REBOOT_REQUIRED,
    ASSIGN_UNCONFIRMED,
    ASSIGN_WRITE_FAILED,
    CurrentPath,
    end_call_tap,
    entities_offline,
    IN_EFFECT_OUTCOMES,
    MODE_OWN_SOLAR,
    MODE_START,
    phase_switch_facts,
    PhaseSwitch,
    PhaseSwitchResult,
    PHASES_TARGET_UNAVAILABLE,
    PHASES_UNSUPPORTED,
    PHASES_WRITE_FAILED,
    start_call_tap,
    StartStopPath,
    STOP_HELD_AT_FLOOR,
    WriteRateLimiter,
)
from .generic import NoCurrent
from .ocpp import OcppAssignedCurrent
from .registry import build_current, build_phase_switch, build_start_stop, ChargerContext

_LOGGER = logging.getLogger(__name__)

#: After a Start, how long a charger that has not yet reported itself enabled is still treated as
#: started for the one rule that depends on it (a current is not written while paused). Its report
#: lags the command; a start that really failed leaves the value stored, not lost.
START_GRACE_S: Final = 30.0

#: How many commands the adapter remembers for diagnostics, and how long after one the status is read
#: again (the charger's report lags the command).
COMMAND_LOG_SIZE: Final = 20

#: A charger whose status says it discharges the car but whose measured current is at least this (A per phase) draws:
#: it is not taken as discharging (`ChargerAdapter.discharging`).
DISCHARGE_DRAW_A: Final = 1.0
COMMAND_AFTER_S: Final = 5.0

COMMAND_START: Final = "start"
COMMAND_STOP: Final = "stop"
COMMAND_CURRENT: Final = "current"
COMMAND_PHASES: Final = "phases"
RESULT_SENT: Final = "sent"
RESULT_NOT_EXECUTED: Final = "not_executed"
RESULT_ERROR: Final = "error"

#: The status values the progress check reads, in OCPP's own spelling (`charge_progress.py`).
PROGRESS_CHARGING: Final = "Charging"
PROGRESS_SUSPENDED_EV: Final = "SuspendedEV"

#: OCPP's connector status with no vehicle at the connector (`Available`); every other status, a
#: faulted or unavailable one included, still says nothing about a cable, except that it is not this.
OCPP_NO_VEHICLE: Final = "available"

#: The connection states that say a vehicle is there (`charger_connection`).
_VEHICLE_STATES: Final = frozenset({CONNECTED, CHARGING, PAUSED, FINISHED})

#: Status values the connection table words as connected that do not prove a vehicle is there: a
#: Wallbox says `Ready` with or without a car.
_CONNECTION_UNSURE: Final = frozenset({("wallbox", "ready")})

#: The controller's store key for `PreSpotnavCurrent`, beside `adapter_memory`.
PRE_SPOTNAV_CURRENT_STORE_KEY: Final = "pre_spotnav_current"

#: Current outcomes after which a write may have reached the charger: the value it carried before is gone.
_SENT_OUTCOMES: Final = frozenset({ASSIGN_ASSIGNED, ASSIGN_UNCONFIRMED, ASSIGN_WRITE_FAILED, ASSIGN_REBOOT_REQUIRED})


@dataclass(frozen=True, slots=True)
class PreSpotnavCurrent:
    """The current a charger carried on its current path before SpotNav first wrote one, for its hand-back.

    `recorded` is `False` while SpotNav has written nothing yet, so the reading is still to be taken. Once taken it
    is `True` for good, with `amps` the whole amperes read, or `None` when the reading was unknown, unavailable, not a
    number or below the 6 A floor (no current a charge runs at): after SpotNav's first write the charger no longer
    shows what the person had, so an unknown is never filled in later.
    """

    recorded: bool = False
    amps: int | None = None

    def to_store(self) -> dict[str, Any]:
        return {"recorded": self.recorded, "amps": self.amps}

    @classmethod
    def from_store(cls, raw: Any, *, record_exists: bool) -> PreSpotnavCurrent:
        """The stored record. A charger record without one (or with one that cannot be read) is an installation
        SpotNav may already have written to before this was kept: recorded as unknown. No charger record at all is a
        new charger: nothing written yet, so the reading is still to be taken."""
        if isinstance(raw, dict) and isinstance(raw.get("recorded"), bool):
            amps = raw.get("amps")
            if amps is None or (
                isinstance(amps, int) and not isinstance(amps, bool) and DEFAULT_MIN_CURRENT_A <= amps <= 1000
            ):
                return cls(recorded=raw["recorded"], amps=amps if raw["recorded"] else None)
        return cls(recorded=True, amps=None) if record_exists else cls()


class ChargerAdapter:
    """One charger as the controller drives it. See the module docstring."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        platform: str | None,
        path: StartStopPath,
        current: CurrentPath,
        policy: WritePolicy,
        status_entity_id: str | None = None,
        charging_values: tuple[str, ...] = (),
        vehicle_idle_values: tuple[str, ...] = (),
        car_refuses_values: tuple[str, ...] = (),
        held_values: tuple[str, ...] = (),
        own_solar_waiting_values: tuple[str, ...] = (),
        disconnected_values: tuple[str, ...] = (),
        connector_status_entity: Callable[[], str | None] | None = None,
        min_start_current_a: float | None = None,
        current_entity_ids: tuple[str, ...] = (),
        energy_entity_id: str | None = None,
        current_enabled: bool = False,
        phase_switch: Callable[[], PhaseSwitch | None] | None = None,
        power_amps: Callable[[], float | None] | None = None,
        now: Callable[[], datetime] = dt_util.utcnow,
    ) -> None:
        self.hass = hass
        self._now = now
        self._started_at: datetime | None = None
        #: The person's explicit opt-in to writing a current (`CONF_CURRENT_CONTROL`); a path that
        #: could write is still never used without it.
        self.current_enabled = current_enabled
        self.platform = platform
        self.path = path
        self.current = current
        self.policy = policy
        self.status_entity_id = status_entity_id
        self._charging_values = tuple(value.lower() for value in charging_values)
        self._idle_values = tuple(value.lower() for value in vehicle_idle_values)
        self._car_refuses_values = tuple(value.lower() for value in car_refuses_values)
        self._held_values = tuple(value.lower() for value in held_values)
        self._own_solar_waiting_values = tuple(value.lower() for value in own_solar_waiting_values)
        #: The status values that say no vehicle is plugged in: the profile's, and those the platform's
        #: connection table (what the dashboard shows) words as disconnected, so both read one table.
        self._disconnected_values = tuple(
            dict.fromkeys((*(value.lower() for value in disconnected_values), *no_vehicle_values(platform)))
        )
        self._connector_status_entity = connector_status_entity
        #: Asked for the car's own plug reading while this charger's own says nothing, at a charger that otherwise
        #: says when a car is plugged in (`execution/car_plug_fallback.py`); `None`: nothing stands in.
        self.connection_fallback: Callable[[], bool | None] | None = None
        #: Raised by the controller for the one report in which it tells an unplug the charger never reported
        #: (`controller/connection.py`, `_tell_missed_unplug`): the status reads as its value for no car meanwhile
        #: (`_status`), so everything read from it says what a report of that unplug would have said.
        self.reads_no_car = False
        self._phase_switch = phase_switch
        self._profile_min_start_a = min_start_current_a or 0.0
        self.current_entity_ids = current_entity_ids
        #: A charger given a power (`CURRENT_CONTROL_POWER`): its output power as the current per phase it is, the
        #: same on all three (`sigenergy.py`), read where it has no current sensors of its own; `None` for any other.
        self._power_amps = power_amps
        self.energy_entity_id = energy_entity_id
        #: The last `COMMAND_LOG_SIZE` commands sent through this adapter, oldest first (memory only).
        self._commands: deque[dict[str, Any]] = deque(maxlen=COMMAND_LOG_SIZE)
        #: What the last current assignment came to, whether or not anything was sent.
        self._last_current: dict[str, Any] | None = None
        #: Who also keeps each command logged, as the same record (the debug bundle's plug-ins, `debug_day.py`).
        self.command_listener: Callable[[dict[str, Any]], None] | None = None
        self._after_reads: set[CALLBACK_TYPE] = set()
        #: What the charger carried before SpotNav first wrote it; `None` when this adapter keeps no such record
        #: (until its controller restores one, and in the hand-back's own adapter).
        self.pre_current: PreSpotnavCurrent | None = None
        #: Awaited once the reading is recorded, to save it (the controller's store).
        self.pre_current_recorded: Callable[[], Awaitable[None]] | None = None
        # A path whose floor depends on whether the charger charges (`sigenergy.PowerCurrent`) reads it from here: only
        # a status that says charging counts (`charging_observation`), so an unreadable one keeps the start floor.
        bind_charging = getattr(current, "bind_charging", None)
        if callable(bind_charging):
            bind_charging(self.observed_charging)

    @property
    def min_current_a(self) -> float:
        """The charger's floor, the lowest current it is written (`CurrentPath.min_a`): 6 A for an AC charger, the
        lowest power as a current per phase for a charger given a power (`sigenergy.PowerCurrent`)."""
        return self.current.min_a()

    @property
    def run_min_current_a(self) -> float:
        """The lowest current a charge that is already running is written (`CurrentPath.run_min_a`): the floor, except
        for a DC charger whose running minimum is recorded (`sigenergy.EVDC_RUN_MIN_CONFIRMED`)."""
        return self.current.run_min_a()

    @property
    def min_start_current_a(self) -> float:
        """The lowest current a charge is started at: the profile's, never below the charger's floor."""
        return max(self.min_current_a, self._profile_min_start_a)

    # -- what a restart must not forget

    def memory(self) -> dict[str, Any]:
        """What the start/stop path remembers (an Easee pause of ours), as plain JSON values."""
        return self.path.memory()

    def restore_memory(self, memory: Any) -> None:
        if isinstance(memory, dict):
            self.path.restore_memory(memory)

    # -- the current the charger had before SpotNav

    async def _pre_current_reading(self, writes_current: bool) -> tuple[bool, int | None]:
        """Before a command: whether the current before SpotNav is still to be recorded for it, and what the
        current path reads now (`None` when unknown or below the floor). Never raises."""
        pre = self.pre_current
        if pre is None or pre.recorded or not writes_current:
            return False, None
        try:
            amps = await self.current.async_present_a()
        except Exception:  # noqa: BLE001 - a reading that fails is an unknown one, never a failed command
            _LOGGER.debug("The charger's current could not be read before SpotNav's first write", exc_info=True)
            amps = None
        if amps is not None and amps < DEFAULT_MIN_CURRENT_A:
            amps = None
        return True, amps

    async def _record_pre_current(self, amps: int | None) -> None:
        """Record what the charger carried before SpotNav's first write, once, and have it saved. Never raises."""
        if self.pre_current is None or self.pre_current.recorded:
            return
        self.pre_current = PreSpotnavCurrent(recorded=True, amps=amps)
        _LOGGER.debug(
            "Before SpotNav first wrote its current, the charger carried %s",
            "an unknown current" if amps is None else f"{amps} A",
        )
        saved = self.pre_current_recorded
        if saved is None:
            return
        try:
            await saved()
        except Exception:  # noqa: BLE001 - kept in memory; the next save stores it
            _LOGGER.debug("Saving the charger's current before SpotNav failed", exc_info=True)

    # -- commands

    async def async_start(self, amps: int | None = None) -> bool:
        """Start the charge; `False` when the command was not executed (its entity is unavailable)."""
        return await self._async_start(lambda: self.path.async_start(amps))

    async def async_own_solar(self) -> bool:
        """The sun's start on a charger it is handed to (`delegates_solar`): select the charger's own solar
        regulation, with no current of ours; `False` when the command was not executed."""
        return await self._async_start(self.path.async_own_solar)

    async def _async_start(self, command: Callable[[], Awaitable[bool]]) -> bool:
        if self._hands_off(COMMAND_START):
            return False
        wanted, before = await self._pre_current_reading(self.path.writes_current)
        self._started_at = self._now()
        executed: bool = False
        try:
            executed = await self._logged(COMMAND_START, command)
        except BaseException:
            executed = True  # it may have reached the charger
            raise
        finally:
            if not executed:
                self._started_at = None
            if wanted and executed:
                await self._record_pre_current(before)
        return executed

    async def async_stop(self) -> bool | str:
        """Stop the charge; `False` when the command was not executed (its entity is unavailable), and
        `STOP_HELD_AT_FLOOR` when the charger held the charge at its floor instead of pausing it (a Peblar
        out of pauses): the charge still runs, so what was started stays started.
        """
        if self._hands_off(COMMAND_STOP):
            return False
        wanted, before = await self._pre_current_reading(self.path.writes_current)
        started_at, self._started_at = self._started_at, None
        result: bool | str = False
        try:
            result = await self._logged(COMMAND_STOP, lambda: self.path.async_stop())
        except BaseException:
            result = True  # it may have reached the charger
            raise
        finally:
            if wanted and result:
                await self._record_pre_current(before)
        if result == STOP_HELD_AT_FLOOR:
            self._started_at = started_at
        return result

    async def async_rest(self) -> bool:
        """Put the charger at rest in its own solar mode, in place of a stop (`StartStopPath.async_rest`): what was
        started is over, as after a stop, and the charger's own session stays open. `False` when the command was not
        executed (its entity is unavailable, or the path has no such mode)."""
        if self._hands_off(COMMAND_STOP):
            return False
        self._started_at = None
        return bool(await self._logged(COMMAND_STOP, lambda: self.path.async_rest()))

    @property
    def ends_boost(self) -> bool:
        """Whether a boost of the charger's own can be ended with its mode left as it is (`StartStopPath.ends_boost`)."""
        return self.path.ends_boost

    @property
    def missing_boost_stop(self) -> str | None:
        """The service that would end a boost of the charger's own, where the charger's integration as installed
        does not have it (`StartStopPath.missing_boost_stop`); `None` otherwise."""
        return self.path.missing_boost_stop

    async def async_end_boost(self) -> bool:
        """End a boost of the charger's own, for a stop of a charger at rest in its own solar mode
        (`StartStopPath.async_end_boost`): the mode stays, and with it the charger's own session. `False` when the
        command was not executed (its entity is unavailable, or the path has no way to end one)."""
        if self._hands_off(COMMAND_STOP):
            return False
        self._started_at = None
        return bool(await self._logged(COMMAND_STOP, lambda: self.path.async_end_boost()))

    async def async_set_current(self, amps: int, *, reason: str, verify: bool = False) -> str:
        if self._hands_off(COMMAND_CURRENT):
            # Nothing is sent and nothing is in effect: the next write after the discharge is a first one.
            return ASSIGN_IGNORED_WHILE_PAUSED
        outcome: str | None = None
        wanted, before = await self._pre_current_reading(True)

        async def run() -> str:
            nonlocal outcome
            outcome = await self.current.async_set(amps, reason=reason, verify=verify)
            return outcome

        try:
            return await self._logged(COMMAND_CURRENT, run, only_when_sent=True)
        finally:
            self._last_current = {
                "at": self._now().isoformat(),
                "amps": amps,
                "reason": reason,
                "outcome": outcome,
                "in_effect": None if outcome is None else outcome in IN_EFFECT_OUTCOMES,
            }
            # `None`: the write raised, and may have reached the charger all the same.
            if wanted and (outcome is None or outcome in _SENT_OUTCOMES):
                await self._record_pre_current(before)

    @property
    def phase_switch(self) -> PhaseSwitch | None:
        """The charger's `PhaseSwitch`, or `None` when it has none (now: its entity may come or go)."""
        return None if self._phase_switch is None else self._phase_switch()

    async def async_set_phases(self, phases: Literal[1, 3]) -> PhaseSwitchResult:
        """Ask the charger for one or three phases, noted in the command log like every command."""
        switch = self.phase_switch
        if switch is None:
            return PhaseSwitchResult(False, PHASES_UNSUPPORTED)
        if self._hands_off(COMMAND_PHASES):
            return PhaseSwitchResult(False, PHASES_TARGET_UNAVAILABLE)
        result = PhaseSwitchResult(False)

        async def run() -> bool | str:
            nonlocal result
            result = await switch.async_set_phases(phases)
            return True if result.sent else (result.reason or False)

        try:
            await self._logged(COMMAND_PHASES, run)
        except Exception as err:  # noqa: BLE001 - any failed call is a switch not sent, never a crash of the caller
            _LOGGER.warning("The charger's phase switch to %s phase(s) failed: %s", phases, error_text(err))
            return PhaseSwitchResult(False, PHASES_WRITE_FAILED)
        return result

    def _hands_off(self, kind: str) -> bool:
        """Whether a command of `kind` is not sent because the car discharges through the charger (`discharging`)."""
        if not self.discharging():
            return False
        _LOGGER.debug("SpotNav charger: %s not sent, the car discharges through the charger", kind)
        return True

    async def _logged(self, kind: str, run: Callable[[], Awaitable[Any]], *, only_when_sent: bool = False) -> Any:
        """Run one command and note it in the log: when, what was called, how it ended, and the status
        read before and (scheduled, never waited for) about `COMMAND_AFTER_S` later. A current write
        that sent nothing (unchanged, rate limited) is not a command and is left out.
        """
        calls, token = start_call_tap(self.policy.call_timeout_s)
        record: dict[str, Any] = {
            "at": self._now().isoformat(),
            "kind": kind,
            "calls": calls,
            "result": RESULT_NOT_EXECUTED,
            "error": None,
            "status_before": self._status_text(),
            "status_after": None,
        }
        try:
            value = await run()
        except Exception as err:
            record["result"] = RESULT_ERROR
            record["error"] = {"type": type(err).__name__, "message": str(err)[:200]}
            raise
        else:
            if isinstance(value, str):
                record["outcome"] = value
            sent = value is True or (isinstance(value, str) and bool(calls))
            record["result"] = RESULT_SENT if sent else RESULT_NOT_EXECUTED
            if value == ASSIGN_WRITE_FAILED:
                # The path caught the exception itself; only its outcome code is left.
                record["result"] = RESULT_ERROR
                record["error"] = {"type": None, "message": ASSIGN_WRITE_FAILED}
            return value
        finally:
            end_call_tap(token)
            if not only_when_sent or calls or record["result"] == RESULT_ERROR:
                self._commands.append(record)
                self._schedule_after_read(record)
                self._tell_command(record)

    def _tell_command(self, record: dict[str, Any]) -> None:
        listener = self.command_listener
        if listener is None:
            return
        try:
            listener(record)
        except Exception:  # noqa: BLE001 - a diagnostic listener must never fail a command
            _LOGGER.debug("The command listener failed", exc_info=True)

    def _schedule_after_read(self, record: dict[str, Any]) -> None:
        """Read the status again shortly: best effort, in the background, never awaited."""
        handles: list[CALLBACK_TYPE] = []

        @callback
        def read(_now: datetime) -> None:
            self._after_reads.discard(handles[0])
            record["status_after"] = self._status_text()

        handles.append(async_call_later(
                self.hass, timedelta(seconds=COMMAND_AFTER_S), HassJob(read, cancel_on_shutdown=True)
            ))
        self._after_reads.add(handles[0])

    def cancel_pending_reads(self) -> None:
        """Drop the scheduled status reads (the controller is shutting down)."""
        for cancel in tuple(self._after_reads):
            cancel()
        self._after_reads.clear()
        timing = getattr(self.current, "timing", None)
        if timing is not None:
            timing.cancel()

    def _status_text(self) -> str | None:
        """The status entity's raw state, or `None` with none configured or no state."""
        if not self.status_entity_id:
            return None
        state = self.hass.states.get(self.status_entity_id)
        return None if state is None else str(state.state)

    @property
    def last_current_a(self) -> int | None:
        """The amps of the last current assignment, whether or not anything was sent (`None`: none yet)."""
        return None if self._last_current is None else self._last_current.get("amps")

    @property
    def last_current_at(self) -> datetime | None:
        """When the last current assignment was made, whether or not anything was sent (`None`: none yet)."""
        at = None if self._last_current is None else self._last_current.get("at")
        return None if not isinstance(at, str) else datetime.fromisoformat(at)

    def command_log(self) -> list[dict[str, Any]]:
        """The remembered commands, oldest first, as plain data."""
        return [{**record, "calls": [dict(call) for call in record["calls"]]} for record in self._commands]

    def diagnostics(self, charge_control: str | None) -> dict[str, Any]:
        """Why a Start may have done nothing: the status and the charge control as they read now, the
        paths' own state, the last current outcome, whether the charger can switch phases (and to what it is set)
        and the command log. Ids and states only, no secrets.
        """
        control_id = charge_control or next(iter(self.path.entity_ids()), None)
        control = None if control_id is None else self.hass.states.get(control_id)
        return {
            "status": {"entity_id": self.status_entity_id, "state": self._status_text()},
            "charge_control": {
                "entity_id": control_id,
                "state": None if control is None else str(control.state),
            },
            "start_stop_state": self.path.describe_state(),
            "current_state": self.current.describe_state(),
            "last_current": None if self._last_current is None else dict(self._last_current),
            "phase_switch": phase_switch_facts(self.phase_switch),
            "commands": self.command_log(),
        }

    # -- reads

    def enabled_state(self) -> bool | None:
        return self.path.enabled_state()

    @property
    def delegates_solar(self) -> bool:
        """Whether the sun is handed to the charger's own solar regulation, where the path offers it."""
        return self.path.delegates_solar

    @property
    def rests(self) -> bool:
        """Whether the charger has learnt to rest in its own solar mode in place of a stop (`StartStopPath.rests`)."""
        return self.path.rests

    @property
    def own_solar_in_effect(self) -> bool:
        """Whether the charger's own solar mode is one of SpotNav's two starts in effect: the sun is handed to the
        charger, or the charger rests in that mode."""
        return self.delegates_solar or self.rests

    def on_own_solar(self) -> bool:
        """Whether the charger's control reads its own solar regulation now, where that mode is in effect
        (`own_solar_in_effect`): what it draws is then the surplus, not its switched current."""
        return self.own_solar_in_effect and self.path.mode() == MODE_OWN_SOLAR

    def in_other_start_mode(self, *, own_solar: bool) -> bool:
        """Whether a start in effect is in the other of the two modes a start can ask for (a plan window's start
        finds the charger on its own solar regulation, or the sun's start finds it on the start option), so the
        start must still be sent. So a plan window's or a person's start leaves the rest of a charger that rests
        in its own solar mode. Never for a path where that mode is not in effect (`own_solar_in_effect`), and never
        while the control cannot be read (nothing is sent on silence)."""
        if not self.own_solar_in_effect:
            return False
        mode = self.path.mode()
        return mode is not None and mode != (MODE_OWN_SOLAR if own_solar else MODE_START)

    def waits_in_own_solar(self) -> bool:
        """Whether the charger is on its own solar regulation and holds the car back (no surplus yet): the status
        reads one of the profile's `own_solar_waiting_values`."""
        if not self.on_own_solar():
            return False
        status = self._status()
        return status is not None and status in self._own_solar_waiting_values

    def enabled_for_writes(self) -> bool | None:
        """`enabled_state`, except that a charger just started counts as enabled for
        `START_GRACE_S` while it has not yet said so.
        """
        state = self.path.enabled_state()
        if state is False and self._started_at is not None:
            if (self._now() - self._started_at).total_seconds() < START_GRACE_S:
                return True
        return state

    def charging_state(self) -> bool:
        """Whether the charger is charging: the status sensor when one is configured and readable,
        otherwise the control (the switch is on, the option is the start one).
        """
        status = self._status()
        if status is not None:
            return status in self._charging_values
        return self.path.enabled_state() is True

    def observed_charging(self) -> bool:
        """Whether something readable says the charger is charging (`charging_observation` is `True`): an unreadable
        status is not charging here, never the charge control in its place."""
        return self.charging_observation() is True

    def charging_observation(self) -> bool | None:
        """Whether the charger is charging, or `None` when nothing readable says it: what the events and
        the session record read, so a charger integration that reloads (its entities unavailable or unknown for
        a while) is neither a charge that finished nor one that started.

        With a status sensor configured, that sensor alone says it (an unreadable one is no observation, never
        the charge control in its place); without one, the charge control, while any of its entities reads
        something.
        """
        if self.status_entity_id:
            status = self._status()
            return None if status is None else status in self._charging_values
        if not any(_lower(self.hass.states.get(entity_id)) is not None for entity_id in self.path.entity_ids()):
            return None
        return self.path.enabled_state() is True

    def _status(self) -> str | None:
        if not self.status_entity_id:
            return None
        if self.reads_no_car and self.status_says_no_car:
            # An unplug the charger never reported is being told: no car, so nothing charging either.
            return self._disconnected_values[0]
        return _lower(self.hass.states.get(self.status_entity_id))

    @property
    def status_says_no_car(self) -> bool:
        """Whether this charger's status sensor is what says no car is plugged in (a value of its profile or of its
        platform's connection table), and no OCPP connector says it instead: the charger an unplug it never reported
        can be told for (`reads_no_car`)."""
        if self._connector_status_entity is not None and self._connector_status_entity() is not None:
            return False
        return bool(self.status_entity_id and self._disconnected_values)

    def control_at_rest(self) -> bool:
        """Whether the charger's own status sensor reads, now, that there is nothing to start or stop: no car plugged
        in, or a car that takes no more (its profile's `vehicle_idle_values`). An integration that takes its charge
        control away while no command is valid (Zaptec's switch, unavailable with no car) has not lost the charger
        then. Never from a status that is missing, unavailable or unknown, nor from an unplug told for the charger
        (`reads_no_car`): only what the sensor itself reads."""
        if not self.status_entity_id:
            return False
        status = _lower(self.hass.states.get(self.status_entity_id))
        return status is not None and (status in self._disconnected_values or status in self._idle_values)

    def status_readable(self) -> bool:
        """Whether the status sensor is configured and says something (not unavailable or unknown)."""
        return self._status() is not None

    def circuit_limit_a(self) -> float | None:
        """A limit outside SpotNav's reach that caps the charger below what SpotNav set (Easee's circuit dynamic
        limit, `CurrentPath.circuit_limit_a`), `None` when none is read or it is not below the current set."""
        limit = self.current.circuit_limit_a()
        setpoint = self.current.setpoint_a()
        return limit if limit is not None and setpoint is not None and limit < setpoint else None

    def held_by_charger(self) -> bool:
        """Whether the charger's own scheduler or load balancer holds the charge (Easee's
        `awaiting_scheduled_start`, `awaiting_smart_start`, `awaiting_load_balancing`,
        `paused_due_to_equalizer`): a Start was taken, and sending it again releases nothing.
        """
        status = self._status()
        return status is not None and status in self._held_values

    def in_start_handshake(self) -> bool:
        """Whether the charger works through a start before it charges (its profile's `handshake_values`, Sigenergy's
        DC charger's `preparing_comm` and `preparing_insulation`): neither charging nor off."""
        profile = profile_for(self.platform)
        if profile is None or not profile.handshake_values:
            return False
        status = self._status()
        return status is not None and status in profile.handshake_values

    def discharging(self) -> bool:
        """Whether the charger discharges the car (its status reads one of its profile's `discharge_values`, a
        bidirectional DC charger's V2H): SpotNav keeps its hands off it meanwhile. Not while its measured current says
        it draws (`DISCHARGE_DRAW_A`), or while its current cannot be read: a status that lags a charge is never taken for a
        discharge."""
        profile = profile_for(self.platform)
        if profile is None or not profile.discharge_values:
            return False
        status = self._status()
        if status is None or status not in profile.discharge_values:
            return False
        drawn = self.measured_current_a()
        # Only a current read as idle: a charger whose current cannot be read is never left alone on its status.
        return drawn is not None and drawn < DISCHARGE_DRAW_A

    @property
    def reports_connection(self) -> bool:
        """Whether this charger can say if a vehicle is plugged in at all (an OCPP connector, or a
        status sensor with values that mean no vehicle, by its profile or its platform's connection table)."""
        if self._connector_status_entity is not None and self._connector_status_entity() is not None:
            return True
        return bool(self._disconnected_values)

    def vehicle_connected(self) -> bool | None:
        """Whether a vehicle is plugged in, or `None` when nothing can say: the charger's own reading
        (`charger_vehicle_connected`), and while it says nothing at a charger that otherwise does, what the
        car's own plug sensor stands in with (`connection_fallback`). The charger's own reading always wins."""
        own = self.charger_vehicle_connected()
        fallback = self.connection_fallback
        if own is not None or fallback is None or not self.reports_connection:
            return own
        return fallback()

    def charger_vehicle_connected(self) -> bool | None:
        """Whether the charger itself says a vehicle is plugged in, or `None` when it cannot say.

        An OCPP connector says it through its status (`Available` is no vehicle); another charger
        through its status sensor, read by the same table as the dashboard's connection
        (`charger_connection`), when that table or its profile names values that mean no vehicle. A
        plain switch says nothing. Only a status that says a vehicle is there counts as connected: an
        unreadable one, a fault, an offline or updating charger, `Unavailable` or `Reserved` say nothing
        about the vehicle, so a plug-in or an unplug is never read from them.
        """
        if self._connector_status_entity is not None:
            entity_id = self._connector_status_entity()
            if entity_id is not None:
                status = connector_status(self.hass.states.get(entity_id))
                if status is None:
                    return None
                if status.lower() == OCPP_NO_VEHICLE:
                    return False
                return True if normalise_ocpp(status) in _VEHICLE_STATES else None
        if not self._disconnected_values:
            return None
        status = self._status()
        if status is None:
            return None
        if status in self._disconnected_values:
            return False
        if (self.platform, status) in _CONNECTION_UNSURE:
            return None
        if normalise_status(self.platform, status) in _VEHICLE_STATES:
            return True
        if status in self._charging_values or status in self._idle_values or status in self._held_values:
            return True
        return None

    def connection(self) -> tuple[str, str | None]:
        """The charger's connection state (`charger_connection.CONNECTION_STATES`) and the entity it
        was read from, or `None` for the source.

        An OCPP connector says it through its status; another charger through its status sensor mapped
        by its platform's table, or by the charging values chosen for it. A charger with no readable
        status gives `charging` when its control says so, else `unknown`. An unmapped value is `unknown`.
        """
        if self._connector_status_entity is not None:
            entity_id = self._connector_status_entity()
            if entity_id is not None:
                status = connector_status(self.hass.states.get(entity_id))
                if status is not None:
                    return normalise_ocpp(status), entity_id
        if self.status_entity_id:
            status = self._status()
            if status is None:
                return UNKNOWN, self.status_entity_id
            state = normalise_status(self.platform, status)
            if state == UNKNOWN and status in self._charging_values:
                state = CHARGING
            return state, self.status_entity_id
        if self.path.enabled_state() is True:
            return CHARGING, None
        return UNKNOWN, None

    def car_refuses_offer(self) -> bool:
        """Whether the status sensor says the charger offers current and the car refuses it, by the profile's
        verified values only (`PlatformProfile.car_refuses_values`); `False` for a charger whose values are not
        verified, or with no readable status. OCPP's connector is read by the controller instead."""
        status = self._status()
        return status is not None and status in self._car_refuses_values

    def offered_current_a(self) -> float | None:
        """The current the charger offers now, as far as SpotNav can read it: its current path's offer
        (`CurrentPath.offered_a`), capped by a circuit limit outside SpotNav's reach when one is read; `None` when
        neither can be read (nothing known, which does not hold a start back; a value read too low does)."""
        offered = self.current.offered_a()
        circuit = self.current.circuit_limit_a()
        known = [float(value) for value in (offered, circuit) if value is not None]
        return min(known) if known else None

    def progress_status(self) -> str | None:
        """The status in the progress check's vocabulary: `Charging`, `SuspendedEV` (connected, the
        vehicle asks for no current) or the raw text; `None` with no readable status sensor.
        """
        status = self._status()
        if status is None:
            return None
        if status in self._charging_values:
            return PROGRESS_CHARGING
        if status in self._idle_values:
            return PROGRESS_SUSPENDED_EV
        return status

    def measured_current_a(self) -> float | None:
        """The highest phase current measured, in A, or `None` (none configured or unreadable). A charger given a power
        with no current sensors reads its output power as the current per phase it is."""
        if not self.current_entity_ids and self._power_amps is not None:
            return self._power_amps()
        values: list[float] = []
        for entity_id in self.current_entity_ids:
            state = self.hass.states.get(entity_id)
            value = _finite(state.state) if state is not None else None
            factor = _amps_factor(state)
            if value is None or factor is None:
                continue
            values.append(value / factor)
        return max(values) if values else None

    def measured_phase_currents_a(self) -> tuple[float | None, ...] | None:
        """The measured current of each phase, in A (`None` for one unreadable), when the charger has
        exactly one current entity per phase; `None` when it does not, so the phases cannot be told apart.
        """
        if not self.current_entity_ids and self._power_amps is not None:
            amps = self._power_amps()
            return None if amps is None else (amps, amps, amps)
        if len(self.current_entity_ids) != 3:
            return None
        values: list[float | None] = []
        for entity_id in self.current_entity_ids:
            state = self.hass.states.get(entity_id)
            value = _finite(state.state) if state is not None else None
            factor = _amps_factor(state)
            values.append(None if value is None or factor is None else value / factor)
        return tuple(values)

    def energy_register_kwh(self) -> float | None:
        return read_energy_register_kwh(self.hass, self.energy_entity_id)

    def state_entity_ids(self) -> tuple[str, ...]:
        entity_ids = list(self.path.entity_ids())
        if self.status_entity_id:
            entity_ids.append(self.status_entity_id)
        # A path may read the status sensor itself (NexBlue's assumed switch): each entity once.
        return tuple(dict.fromkeys(entity_ids))

    # -- what it supports

    def ready(self) -> bool:
        """Whether a start or a stop could reach the charger now (`StartStopPath.ready`): `False` while the
        charger's integration has not loaded its entities or services, as right after a restart."""
        return self.path.ready()

    def offline(self) -> bool:
        """Whether a command path's entity is unavailable although its integration has loaded it: the charger is
        offline (an OCPP charge point whose link is down), not still loading (`entities_offline`)."""
        return entities_offline(self.hass, self.path.entity_ids())

    def current_ready(self) -> bool:
        """Whether a current write could reach the charger now (`CurrentPath.ready`)."""
        return self.current.ready()

    @property
    def capabilities(self) -> AdapterCapabilities:
        can_set = self.current.can_set and self.current_enabled
        return AdapterCapabilities(
            start_stop=True,
            set_current=can_set and self.current.available() is None,
            regulated_current=(
                can_set and self.policy.regulator_writes and self.current.available() is None
            ),
            reads_charging_state=bool(self.status_entity_id),
            reads_measured_current=bool(self.current_entity_ids) or self._power_amps is not None,
            reads_energy_register=bool(self.energy_entity_id),
        )

    @property
    def is_ocpp(self) -> bool:
        return isinstance(self.current, OcppAssignedCurrent)

    def describe(self) -> dict[str, Any]:
        """The control path and its write policy, as the entity configuration reports them."""
        return {
            "platform": self.platform,
            "start_stop": self.path.describe(),
            "current": self.current.describe(),
            "charging_state": {
                "source": "status" if self.status_entity_id else "control",
                "entity_id": self.status_entity_id,
            },
            "policy": self.policy.as_dict(),
            "capabilities": self.capabilities.as_dict(),
        }


def _connector_status_entity_of(
    hass: HomeAssistant,
    ocpp_target: Callable[[], OcppConnectorTarget | None],
) -> Callable[[], str | None]:
    """The entity that reports the OCPP connector's status, once the connector is known."""

    def entity_id() -> str | None:
        target = ocpp_target()
        if target is None:
            return None
        return connector_sensor_entity_id(hass, target, STATUS_CONNECTOR_KEY)

    return entity_id


def build_adapter(
    hass: HomeAssistant,
    config: dict[str, Any],
    *,
    ocpp_target: Callable[[], OcppConnectorTarget | None],
    energy_entity_id: str | None,
    now: Callable[[], datetime] = dt_util.utcnow,
    delegates_solar: Callable[[], bool] | None = None,
) -> ChargerAdapter:
    """The adapter a charger's stored configuration describes.

    A charger without the detected-charger keys gets exactly what it always had: its charge-control
    switch as the start/stop path and the charging state, and (only when it opted in) OCPP's
    `ChangeConfiguration` for the current. `CONF_CURRENT_CONTROL` stays the explicit opt-in for every
    path that writes a current; the profile only says what such a write is allowed to do. The paths
    themselves come from the registry (`registry.py`).
    """
    from ...const import (
        CONF_CHARGE_CONTROL,
        CONF_CHARGER_CURRENT_ENTITIES,
        CONF_CHARGER_PLATFORM,
        CONF_CHARGING_STATE,
        CONF_CONTROL_PATH,
        CONF_CURRENT_CONTROL,
        CONF_CURRENT_LIMIT,
        CONF_CURRENT_LIMIT_NONE,
        CONF_MODE,
        CURRENT_CONTROL_CHANGE_CONFIGURATION,
        CURRENT_CONTROL_NUMBER,
        CURRENT_CONTROL_POWER,
        MODE_OCPP,
    )
    from ..charger_profiles import policy_for, profile_for
    from .sigenergy import charger_sensor, charger_voltage_v, kw_per_amp, power_kw

    platform = config.get(CONF_CHARGER_PLATFORM) or None
    charge_control: str = config[CONF_CHARGE_CONTROL]
    control = config.get(CONF_CURRENT_CONTROL) or ""
    current_limit = config.get(CONF_CURRENT_LIMIT) or None
    if config.get(CONF_CURRENT_LIMIT_NONE):
        # Chosen "None": start and stop only, whatever else is stored.
        control = ""
        current_limit = None
    raw_path = config.get(CONF_CONTROL_PATH)
    raw_path = raw_path if isinstance(raw_path, dict) else {}

    if control == CURRENT_CONTROL_NUMBER and config.get(CONF_MODE) == MODE_OCPP:
        policy = OCPP_NUMBER_POLICY
    elif control == CURRENT_CONTROL_CHANGE_CONFIGURATION or config.get(CONF_MODE) == MODE_OCPP:
        policy = OCPP_POLICY
    else:
        policy = policy_for(platform)
    limiter = WriteRateLimiter(policy, now)

    raw_state = config.get(CONF_CHARGING_STATE)
    raw_state = raw_state if isinstance(raw_state, dict) else {}
    status_entity_id = raw_state.get("entity_id") or None
    profile = profile_for(platform)
    charging_values = tuple(str(v) for v in (raw_state.get("charging_values") or ()))
    idle_values = tuple(profile.vehicle_idle_values) if profile is not None else ()
    car_refuses_values = tuple(profile.car_refuses_values) if profile is not None else ()
    held_values = tuple(profile.held_values) if profile is not None else ()
    own_solar_waiting_values = tuple(profile.own_solar_waiting_values) if profile is not None else ()
    min_start_a = profile.min_start_current_a if profile is not None else None

    holder: dict[str, ChargerAdapter] = {}
    context = ChargerContext(
        hass=hass,
        config=config,
        raw_path=raw_path,
        profile=profile,
        policy=policy,
        limiter=limiter,
        now=now,
        charge_control=charge_control,
        current_limit=current_limit,
        status_entity_id=status_entity_id,
        status=lambda: holder["adapter"]._status(),  # noqa: SLF001 - the adapter reads its own sensor
        read_back=lambda: holder["adapter"].current.read_back_a(),
        enabled_for_writes=lambda: holder["adapter"].enabled_for_writes(),
        ocpp_target=ocpp_target,
        delegates_solar=delegates_solar,
    )
    path = build_start_stop(context)

    current: CurrentPath | None = None
    if control == CURRENT_CONTROL_CHANGE_CONFIGURATION or (
        config.get(CONF_MODE) == MODE_OCPP and not control
    ):
        # An OCPP charger that has not opted in still has its path (callers gate on the opt-in).
        current = build_current(CURRENT_CONTROL_CHANGE_CONFIGURATION, context)
    else:
        current = build_current(control, replace(context, path=path))
    if current is None:
        current = NoCurrent()

    power_amps: Callable[[], float | None] | None = None
    if control == CURRENT_CONTROL_POWER and current_limit:

        def power_amps() -> float | None:
            output = charger_sensor(hass, current_limit, "output_power_keys")
            kw = power_kw(hass.states.get(output)) if output else None
            if kw is None:
                return None
            return max(0.0, kw) / kw_per_amp(charger_voltage_v(hass, charge_control))

    current_entities = config.get(CONF_CHARGER_CURRENT_ENTITIES)
    adapter = ChargerAdapter(
        hass,
        platform=platform,
        path=path,
        current=current,
        policy=policy,
        status_entity_id=status_entity_id,
        charging_values=charging_values,
        vehicle_idle_values=idle_values,
        car_refuses_values=car_refuses_values,
        held_values=held_values,
        own_solar_waiting_values=own_solar_waiting_values,
        min_start_current_a=min_start_a,
        current_entity_ids=tuple(current_entities) if isinstance(current_entities, (list, tuple)) else (),
        energy_entity_id=energy_entity_id,
        current_enabled=bool(control),
        now=now,
        disconnected_values=tuple(profile.disconnected_values) if profile is not None else (),
        connector_status_entity=_connector_status_entity_of(hass, ocpp_target),
        phase_switch=lambda: build_phase_switch(platform, context),
        power_amps=power_amps,
    )
    holder["adapter"] = adapter
    return adapter
