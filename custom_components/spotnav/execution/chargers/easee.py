"""Easee: its own `action_command` service starts and stops, `set_charger_dynamic_limit` sets the
current, and the charger's statuses, pause and plug-in behaviour need the handling below.

Both services address the charger by device id. That id is resolved when a command is sent
(`EaseeDevice`), from the registry entry of the charger's configured Easee entities (the charge control,
the status sensor), falling back to the id stored at setup: an Easee integration removed and added again
gives the charger a new device, and a call to the old id would reach no charger while Easee's service
only logs it. When no id resolves to an existing device the paths are not ready, so a command is owed,
never sent into nothing.

Phases (`EaseePhaseMode`, start-time only): `easee.set_charger_phase_mode` (`1_phase` / `3_phase`; `auto_phase` is never
written), read back from the disabled-by-default `phase_mode` sensor (`single` / `auto` / `three`) where it is enabled,
else from the status sensor's `config_phaseMode` attribute (1 / 2 / 3). Easee applies a phase mode only at a pause, and
the setting reaches every charger on the circuit, so it is set only before a solar start while the charger does not
charge (`PhaseSwitch.start_only`), and a charger has it only while it is the one Easee charger on its circuit (the
status sensors' `circuit_id`); when that cannot be told, it has none.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from datetime import datetime
from typing import Any, Final, Literal

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from ...const import CURRENT_CONTROL_EASEE, DEFAULT_MIN_CURRENT_A
from ..charger_profiles import entity_matches_keys, PATH_EASEE, WritePolicy
from .base import (
    _finite,
    _lower,
    ASSIGN_ASSIGNED,
    ASSIGN_BELOW_MINIMUM,
    ASSIGN_IGNORED_WHILE_PAUSED,
    ASSIGN_RATE_LIMITED,
    ASSIGN_TARGET_UNAVAILABLE,
    ASSIGN_UNCHANGED,
    ASSIGN_UNCONFIRMED,
    ASSIGN_WRITE_FAILED,
    call_service,
    current_description,
    CurrentPath,
    device_entities,
    path_description,
    PhaseSwitch,
    PhaseSwitchResult,
    PHASES_INVALID,
    PHASES_TARGET_UNAVAILABLE,
    PHASES_WHILE_CHARGING,
    StartStopPath,
    MODULATION_WRITES,
    WRITE_LOWER_AGAIN,
    LoweringDoubt,
    WRITE_RESEND,
    WRITE_SESSION_START,
    WriteRateLimiter,
)
from .registry import ChargerContext, register_current, register_phase_switch, register_start_stop

_ADAPTER_LOGGER = logging.getLogger(__name__)

_EASEE_DOMAIN: Final = "easee"
#: Easee's dynamic limit, sent with no expiry: if Home Assistant goes away the charger keeps the
#: last (lower) limit, the safe side for a fuse. The charger clears it on plug-in and reboot itself.
EASEE_TIME_TO_LIVE_MIN: Final = 0
#: How long to wait before reading an Easee limit back to confirm it (its push is asynchronous).
EASEE_READBACK_DELAY_S: Final = 2.0
#: A read-back that still disagrees after this long says the service silently did nothing.
EASEE_CONFIRM_AFTER_S: Final = 20.0
#: The Easee status in which no cable is connected, so a move out of it is a plug-in.
_EASEE_NO_CABLE: Final = frozenset({"disconnected"})
#: Statuses that say nothing about the cable: an offline charger, or a sensor blinking through unavailable
#: or unknown. A move out of one is a plug-in only when the last status that said something was no cable.
_EASEE_UNREADABLE: Final = frozenset({"offline", STATE_UNAVAILABLE, STATE_UNKNOWN, ""})
#: Easee statuses in which a `start` (authorize) is what the charger waits for.
_EASEE_AWAITING_AUTHORIZATION: Final = frozenset({"awaiting_authorization", "authenticating"})
#: The status in which an authorized charger that was not paused by us waits for a start, and in which
#: the status sensor's `config_authorizationRequired` attribute says a `start` is still owed.
_EASEE_AWAITING_START: Final = "awaiting_start"
_EASEE_AUTHORIZATION_ATTRIBUTE: Final = "config_authorizationrequired"
#: The disabled-by-default diagnostic sensor that carries the dynamic limit (easee_hass
#: `dynamic_charger_limit`); its state is the only read-back there is.
EASEE_LIMIT_SENSOR_KEY: Final = "dynamic_charger_limit"
#: The circuit's dynamic limit, on the circuit's master charger only and disabled by default (easee_hass
#: nordicopen/easee_hass `d05d7d41`, v2026.11.0, `const.py` `dynamic_circuit_limit`: `only_master`, attributes
#: `circuit_id` and `state_dynamicCircuitCurrentP1..P3`). pyeasee (nordicopen/pyeasee `840ab44a`, v0.8.23,
#: `const.py`) names it "Dynamically set circuit maximum current for phase N", beside `dynamicChargerCurrent`, "Max
#: current this charger is allowed to offer to car": a circuit limit below the charger's caps it (the circuit's
#: chargers share it), so a `set_charger_dynamic_limit` above it is taken and read back but not drawn. Read only,
#: for the diagnostics and the status (`charger_circuit_limited`); SpotNav never writes it (a circuit limit is the
#: whole circuit's, every charger on it, and Easee's Equalizer or the person's own automation may own it).
EASEE_CIRCUIT_LIMIT_SENSOR_KEY: Final = "dynamic_circuit_limit"
_EASEE_CIRCUIT_PHASE_ATTRIBUTES: Final = tuple(f"state_dynamiccircuitcurrentp{n}" for n in (1, 2, 3))
#: After a charge was started or re-sent at the floor, the regulator may not take it lower for this
#: long: a fast 7 A to 6 A drop aborts charges on slow cars (evcc#33963).
EASEE_START_HOLD_S: Final = 60.0
#: After a pause of ours, a `charging` status for this long is taken as the cloud not having reported
#: the pause yet, unless a status other than `charging` came first. The cloud usually reports it within
#: seconds; 90 s leaves room for a slow or missed push, and a person who resumes in the Easee app
#: meanwhile is recognised at the latest when it runs out (only a current write waits until then).
EASEE_PAUSE_LAG_S: Final = 90.0


class EaseeDevice:
    """The Easee charger's device id, resolved at call time.

    The configured entities (`entity_ids`: the charge control, the status sensor) are looked up in the entity
    registry; the first that belongs to the Easee integration and sits on a device that exists names the
    charger. Else the id stored at setup, while that device still exists. Else `None`: no command can reach
    the charger, and the paths built on this say they are not ready.
    """

    def __init__(self, hass: HomeAssistant, stored_id: str, entity_ids: tuple[str | None, ...] = ()) -> None:
        self.hass = hass
        self.stored_id = stored_id
        self._entity_ids = tuple(entity_id for entity_id in dict.fromkeys(entity_ids) if entity_id)
        self._noted: str | None = None

    def resolve(self) -> str | None:
        devices = dr.async_get(self.hass)
        entities = er.async_get(self.hass)
        for entity_id in self._entity_ids:
            entry = entities.async_get(entity_id)
            if (
                entry is not None
                and entry.platform == _EASEE_DOMAIN
                and entry.device_id
                and devices.async_get(entry.device_id) is not None
            ):
                self._note(entry.device_id)
                return entry.device_id
        if self.stored_id and devices.async_get(self.stored_id) is not None:
            return self.stored_id
        return None

    def _note(self, device_id: str) -> None:
        """Say once that the charger has moved to another device (the Easee integration was added again)."""
        if device_id != self.stored_id and device_id != self._noted:
            self._noted = device_id
            _ADAPTER_LOGGER.info(
                "The Easee charger is now another device than when it was set up; commands go to the new one"
            )


def _easee_device(hass: HomeAssistant, device: EaseeDevice | str) -> EaseeDevice:
    return device if isinstance(device, EaseeDevice) else EaseeDevice(hass, device)


def _no_device() -> bool:
    _ADAPTER_LOGGER.warning(
        "The Easee charger's device cannot be found (its integration has not loaded, or it was removed), so the "
        "command was not sent"
    )
    return False


class EaseeCommandPath(StartStopPath):
    """`easee.action_command`: `pause` and `resume` start and stop a charge, `start` only authorizes.

    Easee's own labels are "Authorize (start) charging" and "Deauthorize (stop) charging": they
    matter only while the charger waits for an authorization. On a charger that does not need one,
    `start` does nothing visible, which is why a Start sent that way was never acknowledged. What
    actually holds a charge is `pause_charging` (it keeps the authorization and limits the dynamic
    charger current to 0) and `resume_charging` (it lifts that again). Easee's `is_enabled` switch is
    a stored charger setting and is never written.

    The path remembers that it has paused the charger (`paused`): the status alone cannot say, a
    paused charger reports `awaiting_start` exactly as one that was never started does. A dynamic
    limit written meanwhile would raise the paused charger's current and resume it behind our back.
    After a restart the memory is gone: a dynamic limit that reads back as 0 A (when the limit sensor
    is enabled) is a pause all the same.

    The device a command goes to is resolved when it is sent (`EaseeDevice`); with none, a command is
    not sent and answers `False`, and the path is not ready.
    """

    kind = PATH_EASEE
    writes_current = True

    def __init__(
        self,
        hass: HomeAssistant,
        device: EaseeDevice | str,
        *,
        limiter: WriteRateLimiter | None = None,
        status: Callable[[], str | None] = lambda: None,
        authorization_required: Callable[[], bool | None] = lambda: None,
        read_back: Callable[[], int | None] = lambda: None,
        now: Callable[[], datetime] = dt_util.utcnow,
    ) -> None:
        super().__init__(hass)
        self._now = now
        self.device = _easee_device(hass, device)
        self._limiter = limiter
        self._status = status
        self._authorization_required = authorization_required
        self._read_back = read_back
        #: `True` after a pause of ours, `False` after a resume, `None` when nothing is known (a
        #: restart, a plug-in).
        self.paused: bool | None = None
        #: `True` from a resume of ours until a pause of ours, an unplug or a plug-in (never kept across a restart):
        #: the charge control as SpotNav last set it, for a car that finishes the charge itself
        #: (`ChargingController._finished_with_control_on`). `paused` false is not that: a plug-in or a restart
        #: also leave it false or unknown without any resume of ours.
        self.resumed = False
        # A pause command on its way: the status still says `charging` until the charger has paused, and a
        # dynamic limit written meanwhile would lift the pause the moment it lands.
        self._pausing = False
        # How many pauses of ours have left so far: a dynamic-limit write that sees this change between its
        # two sends had a pause land under it (`EaseeDynamicLimit.async_set`).
        self.pauses_sent = 0
        # When our last pause was sent, until a status other than `charging` (or `EASEE_PAUSE_LAG_S`)
        # says the charger has taken it: a `charging` status before then is the old one, not a resume.
        self._pause_sent_at: datetime | None = None

    @property
    def device_id(self) -> str:
        """The device id stored at setup (`device.resolve()` is the one a command goes to)."""
        return self.device.stored_id

    def pause_count(self) -> int:
        return self.pauses_sent

    def is_paused(self) -> bool:
        """Whether a dynamic limit must not be written now: the charger was paused by us and
        nothing since has said otherwise. Unknown counts as not paused, except that a limit the
        charger reads back as 0 A is a pause (after a restart, before the first `resume`): after a
        plug-in the charger sits in `awaiting_start` and is owed its limit
        (`EaseeDynamicLimit.needs_resend`).
        """
        if self._pausing:
            return True
        status = self._status()
        if status is not None:
            if status in _EASEE_NO_CABLE:
                self.paused = None  # unplugged: the plug-in clears Easee's dynamic limit and with it the pause
                self.resumed = False
                return False
            if status == "charging":
                if not self._pause_lagging():
                    self.paused = False  # someone resumed it; what the charger does is the truth
            else:
                self.note_status(status)
            # A status that says nothing (unavailable, unknown, offline) changes nothing we know.
        if self.paused is None and self._read_back() == 0:
            return True
        return bool(self.paused)

    def _pause_lagging(self) -> bool:
        """Whether a `charging` status may still be the one from before our pause: the pause was sent
        less than `EASEE_PAUSE_LAG_S` ago and no other status has been seen since."""
        sent = self._pause_sent_at
        if self.paused is not True or sent is None:
            return False
        if (self._now() - sent).total_seconds() < EASEE_PAUSE_LAG_S:
            return True
        self._pause_sent_at = None
        return False

    def note_status(self, status: str | None) -> None:
        """A status the charger reported: one that says something and is not `charging` shows the pause
        has landed, so a `charging` after it is a resume (by a person, in the Easee app)."""
        if status and status != "charging" and status not in _EASEE_UNREADABLE:
            self._pause_sent_at = None

    def memory(self) -> dict[str, Any]:
        """A pause of ours, so a restart does not take a paused charger for one a limit may be written to
        (the read-back of 0 A says so only while the limit sensor is enabled)."""
        return {} if self.paused is None else {"paused": self.paused}

    def restore_memory(self, memory: dict[str, Any]) -> None:
        paused = memory.get("paused")
        if isinstance(paused, bool) and self.paused is None:
            self.paused = paused

    def forget_pause(self) -> None:
        """A plug-in cleared the charger's limit and our pause with it: nothing is paused now, whatever
        a stale read-back of the old limit still says.
        """
        self.paused = False
        self.resumed = False
        self._pause_sent_at = None

    def resumed_by_us(self) -> bool:
        """Whether SpotNav's last command to this charger was a resume, not followed by a pause of ours, an unplug or
        a plug-in (`resumed`)."""
        return self.resumed and self.paused is not True

    def _start_owed(self) -> bool:
        """Whether a `start` (authorize) must precede the `resume`: the charger says it waits for an
        authorization, or it sits in `awaiting_start` without a pause of ours to explain it.

        The second case does not ask the `config_authorizationRequired` attribute: a charger an
        earlier version deauthorized with `stop` also reads `awaiting_start`, whatever that setting
        says, and a `start` on a charger that needs no authorization does nothing (Easee's own
        label: "Authorize (start) charging"). Sending it costs one command; leaving it out leaves
        such a charger unable to start.
        """
        status = self._status()
        if status in _EASEE_AWAITING_AUTHORIZATION:
            return True
        return status == _EASEE_AWAITING_START and self.paused is not True

    async def _command(self, device_id: str, action: str) -> None:
        # Counted against the settings budget, never refused by it: a stop is a safety action.
        if self._limiter is not None:
            self._limiter.record()
        await call_service(
            self.hass,
            _EASEE_DOMAIN,
            "action_command",
            {"device_id": device_id, "action_command": action},
            blocking=True,
        )

    async def async_start(self, amps: int | None = None) -> bool:
        device_id = self.device.resolve()
        if device_id is None:
            return _no_device()
        if self._start_owed():
            await self._command(device_id, "start")
        await self._command(device_id, "resume")
        self.paused = False
        self.resumed = True
        self._pause_sent_at = None
        return True

    async def async_stop(self) -> bool:
        # Never `stop`: deauthorizing would make the next Start wait for an authorization again. Paused from
        # the moment the command leaves: a limit written while it is on its way would resume the charge.
        device_id = self.device.resolve()
        if device_id is None:
            return _no_device()
        self._pausing = True
        self.pauses_sent += 1
        self._pause_sent_at = self._now()
        try:
            await self._command(device_id, "pause")
        finally:
            self._pausing = False
        self.paused = True
        self.resumed = False
        return True

    def enabled_state(self) -> None:
        return None

    def ready(self) -> bool:
        return self.hass.services.has_service(_EASEE_DOMAIN, "action_command") and self.device.resolve() is not None

    def entity_ids(self) -> tuple[str, ...]:
        return ()

    def describe(self) -> dict[str, Any]:
        return path_description(self.kind)

    def describe_state(self) -> dict[str, Any]:
        """Why a Start may do nothing: our own pause memory, what the status sensor says about
        authorization, and whether the next Start would send `start` before `resume`.
        """
        return {
            "paused": self.paused,
            "authorization_required": self._authorization_required(),
            "start_owed": self._start_owed(),
            "limit_read_back_a": self._read_back(),
        }


def _easee_authorization_required(hass: HomeAssistant, status_entity_id: str | None) -> bool | None:
    """The status sensor's `config.authorizationRequired` attribute, or `None` when it has none."""
    state = hass.states.get(status_entity_id) if status_entity_id else None
    if state is None:
        return None
    for key, value in state.attributes.items():
        if str(key).lower() == _EASEE_AUTHORIZATION_ATTRIBUTE and isinstance(value, bool):
            return value
    return None


class EaseeDynamicLimit(CurrentPath):
    """`easee.set_charger_dynamic_limit`, re-sent after plug-in and reboot, never the max-limit
    services (those are flash).

    Easee's services log and return instead of raising, and skip a call whose value equals the one
    they cached, so a write is read back from the state of the charger's `dynamic_charger_limit`
    sensor (diagnostic, disabled by default; the status sensor has no such attribute): a value that
    still disagrees after `EASEE_CONFIRM_AFTER_S` marks the cache suspect, and the next write first
    sends one amp lower (the safe direction, never below the start minimum) so the service cannot
    skip it. Without that sensor nothing can be read back: a write is then unverifiable, never
    failed, and the regulator loop does not send the same value again and again.

    A charge starts, and a limit is re-sent after a plug-in, at `min_start_a` or more (7 A; the
    firmware delays a 6 A start by about five minutes). The regulator may still go down to 6 A, but
    not within `EASEE_START_HOLD_S` of such a write.
    """

    kind = "service"
    can_set = True

    def __init__(
        self,
        hass: HomeAssistant,
        device: EaseeDevice | str,
        policy: WritePolicy,
        *,
        status_entity_id: str | None,
        limiter: WriteRateLimiter,
        now: Callable[[], datetime] = dt_util.utcnow,
        paused: Callable[[], bool] = lambda: False,
        pause_count: Callable[[], int] = lambda: 0,
        on_plug_in: Callable[[], None] = lambda: None,
        on_status: Callable[[str], None] = lambda _status: None,
        min_start_a: float = DEFAULT_MIN_CURRENT_A,
    ) -> None:
        super().__init__(policy)
        self._min_start_a = max(DEFAULT_MIN_CURRENT_A, min_start_a)
        self._floor_written_at: datetime | None = None
        self._paused = paused
        self._pause_count = pause_count
        self._on_plug_in = on_plug_in
        self._on_status = on_status
        self.hass = hass
        self.device = _easee_device(hass, device)
        self.status_entity_id = status_entity_id
        self._limiter = limiter
        self._now = now
        self._written_at: datetime | None = None
        self._suspect = False
        # The last status that said something about the cable (`needs_resend`): a blip through unavailable
        # is judged against it, never against the blip.
        self._last_known_status: str | None = None

    def limit_entity_id(self) -> str | None:
        """The charger's enabled `dynamic_charger_limit` sensor, or `None` when it has none (it is
        disabled by default). Found on the charger's device by translation key or unique-id suffix.
        """
        device_id = self.device.resolve()
        if device_id is None:
            return None
        registry = er.async_get(self.hass)
        for entry in er.async_entries_for_device(registry, device_id):
            if entry.domain != "sensor" or entry.platform != _EASEE_DOMAIN:
                continue
            if (entry.translation_key or "").lower() == EASEE_LIMIT_SENSOR_KEY or str(
                entry.unique_id
            ).lower().endswith(f"_{EASEE_LIMIT_SENSOR_KEY}"):
                return entry.entity_id
        return None

    def read_back_a(self) -> int | None:
        """The dynamic limit the charger reports, from the state of its limit sensor; `None` when
        there is no enabled sensor or it reads nothing (unavailable, unknown).
        """
        entity_id = self.limit_entity_id()
        if entity_id is None:
            return None
        state = self.hass.states.get(entity_id)
        number = _finite(state.state) if state is not None else None
        return None if number is None else int(math.floor(number + 1e-9))

    def setpoint_a(self) -> int | None:
        read = self.read_back_a()
        return read if read is not None else self.last_written_a

    def wait_s(self) -> float:
        return self._limiter.wait_s()

    def _disagrees_after_wait(self) -> bool | None:
        """Whether an old write is still not what the charger reports: `None` when there is nothing to
        compare (no write yet, or no readable limit sensor), `False` within `EASEE_CONFIRM_AFTER_S` of
        the write, which the cloud needs to report the new limit back.
        """
        if self.last_written_a is None or self._written_at is None:
            return None
        read = self.read_back_a()
        if read is None:
            return None
        old = (self._now() - self._written_at).total_seconds() >= EASEE_CONFIRM_AFTER_S
        return old and read != self.last_written_a

    def _note_confirmation(self) -> None:
        """Mark the cache suspect when an old write is still not what the charger reports."""
        disagrees = self._disagrees_after_wait()
        if disagrees is not None:
            self._suspect = disagrees

    def cache_suspect(self) -> bool:
        """The suspect flag as of now: the disagreement is judged when asked, not only at the next
        write, so a diagnostics snapshot taken after the wait shows it."""
        disagrees = self._disagrees_after_wait()
        return self._suspect if disagrees is None else disagrees

    async def _send(self, device_id: str, amps: int) -> bool:
        self._limiter.record()
        try:
            await call_service(
                self.hass,
                _EASEE_DOMAIN,
                "set_charger_dynamic_limit",
                {
                    "device_id": device_id,
                    "current": amps,
                    "time_to_live": EASEE_TIME_TO_LIVE_MIN,
                },
                blocking=True,
            )
        except Exception:
            _ADAPTER_LOGGER.warning(
                "Could not set the charger's current through Easee; "
                "the request is recorded but not applied"
            )
            return False
        return True

    async def async_set(self, amps: int, *, reason: str, verify: bool = False) -> str:
        if amps < DEFAULT_MIN_CURRENT_A:
            return ASSIGN_BELOW_MINIMUM
        if self._paused():
            # A limit above 0 would lift the pause; the Start that follows sends it again.
            return ASSIGN_IGNORED_WHILE_PAUSED
        pauses_before = self._pause_count()
        floor = math.ceil(self._min_start_a - 1e-9)
        if reason in (WRITE_SESSION_START, WRITE_RESEND):
            amps = max(amps, floor)  # never below the start minimum; never lowered either
        elif reason in MODULATION_WRITES and amps < floor and self._holding_start_floor():
            # Held, not applied: the next pass asks again. A fuse that cannot wait is a stop.
            return ASSIGN_RATE_LIMITED
        self._note_confirmation()
        read = self.read_back_a()
        if reason != WRITE_RESEND and read == amps:
            # Only what the charger itself reports counts: a remembered write may have been cleared
            # by a plug-in or a reboot since.
            return ASSIGN_UNCHANGED
        if (
            read is None
            and reason in MODULATION_WRITES
            and reason != WRITE_LOWER_AGAIN
            and self.last_written_a == amps
        ):
            # Nothing can be read back, so the regulator loop must not spend the write budget on
            # the same value every pass; a start, a restore or a plug-in resend still sends it.
            return ASSIGN_UNCHANGED
        # Two calls in one write when the cache is suspect, so the budget must cover both. The amp
        # lower is never below the start minimum: a 6 A write first would bring the delay back.
        needed = (
            2
            if (self._suspect or reason in (WRITE_RESEND, WRITE_LOWER_AGAIN)) and amps - 1 >= max(DEFAULT_MIN_CURRENT_A, floor)
            else 1
        )
        if self._limiter.wait_s() > 0 or not self._budget_allows(needed):
            return ASSIGN_RATE_LIMITED
        device_id = self.device.resolve()
        if device_id is None:
            # No charger to address: nothing is sent into nothing (`ready` says so too).
            return ASSIGN_TARGET_UNAVAILABLE
        if needed == 2 and not await self._send(device_id, amps - 1):
            return ASSIGN_WRITE_FAILED
        if needed == 2 and (self._paused() or self._pause_count() != pauses_before):
            # A pause landed between the two sends (on its way, or already out): the second would lift it.
            return ASSIGN_IGNORED_WHILE_PAUSED
        if not await self._send(device_id, amps):
            return ASSIGN_WRITE_FAILED
        self.last_written_a = amps
        self._written_at = self._now()
        self._note_sent(self._written_at, reason)
        self._suspect = False
        if reason in (WRITE_SESSION_START, WRITE_RESEND) and amps <= floor:
            self._floor_written_at = self._written_at
        if verify and self.limit_entity_id() is not None:
            await asyncio.sleep(EASEE_READBACK_DELAY_S)
            read = self.read_back_a()
            # A sensor that reads nothing cannot confirm and cannot deny: unverifiable is not failed.
            if read is not None and read != amps:
                return ASSIGN_UNCONFIRMED
        return ASSIGN_ASSIGNED

    def lowering_doubt(self) -> LoweringDoubt:
        return "trust" if self.read_back_a() is not None else self._remembered_doubt(self._now())

    def _holding_start_floor(self) -> bool:
        written = self._floor_written_at
        return written is not None and (self._now() - written).total_seconds() < EASEE_START_HOLD_S

    def _budget_allows(self, count: int) -> bool:
        limit = self.policy.max_writes_per_minute
        if limit is None:
            return True
        window = self._limiter._window  # noqa: SLF001 - the limiter is this path's own collaborator
        now = self._now()
        recent = sum(1 for moment in window if (now - moment).total_seconds() < 60.0)
        return recent + count <= limit

    def needs_resend(self, old_status: str | None, new_status: str | None) -> bool:
        """Whether a status change is a plug-in or a reboot, after which the limit is gone.

        A plug-in is a move to a cable status from no cable, judged against the last status that said
        something: `awaiting_start` -> `unavailable` -> `awaiting_start` is a blip, not a plug-in. Coming
        back from a blip or a reboot the limit may be gone too, so it is sent again, but never over a pause
        of ours: that limit would resume the charge behind the pause.
        """
        old = (old_status or "").strip().lower()
        new = (new_status or "").strip().lower()
        self._on_status(new)  # every change, so a pause that lands between two polls is not missed
        if not self.policy.resend_after_plug_in:
            return False
        if new in _EASEE_UNREADABLE:
            return False
        before = self._last_known_status if old in _EASEE_UNREADABLE else old
        self._last_known_status = new
        if new in _EASEE_NO_CABLE:
            return False
        if before in _EASEE_NO_CABLE:
            self._on_plug_in()  # the charger cleared its limit, and our pause with it
            return True
        if old in _EASEE_UNREADABLE:
            return not self._paused()
        return False

    def ready(self) -> bool:
        return (
            self.hass.services.has_service(_EASEE_DOMAIN, "set_charger_dynamic_limit")
            and self.device.resolve() is not None
        )

    def describe(self) -> dict[str, Any]:
        return current_description(self.kind, service=f"{_EASEE_DOMAIN}.set_charger_dynamic_limit")

    def circuit_limit_a(self) -> float | None:
        """The circuit's dynamic limit (A), the lowest of its phases above 0, where its sensor is enabled; `None`
        otherwise. A phase at 0 is one the circuit does not use (a one-phase install reads 16/0/0), and a circuit at 0
        on every phase is read as no limit: it is no reading SpotNav can tell apart from an unset one."""
        found = easee_circuit_limit(self.hass, self.status_entity_id)
        used = [] if found is None else [value for value in found[1] if value > 0]
        return min(used) if used else None

    def describe_state(self) -> dict[str, Any]:
        circuit = easee_circuit_limit(self.hass, self.status_entity_id)
        return {
            "last_written_a": self.last_written_a,
            "read_back_a": self.read_back_a(),
            # Read only: a circuit limit below the charger's caps it (`EASEE_CIRCUIT_LIMIT_SENSOR_KEY`).
            "circuit_limit": None if circuit is None else {"entity_id": circuit[0], "phases_a": list(circuit[1])},
            "limit_sensor_enabled": self.limit_entity_id() is not None,
            "cache_suspect": self.cache_suspect(),
            "holding_start_floor": self._holding_start_floor(),
        }


def _easee_path(context: ChargerContext) -> StartStopPath | None:
    device_id = context.raw_path.get("device_id")
    if not device_id:
        return None
    hass = context.hass
    return EaseeCommandPath(
        hass,
        EaseeDevice(hass, str(device_id), (context.charge_control, context.status_entity_id)),
        limiter=context.limiter,
        status=context.status,
        authorization_required=lambda: _easee_authorization_required(hass, context.status_entity_id),
        read_back=context.read_back,
        now=context.now,
    )


def _easee_current(context: ChargerContext) -> CurrentPath | None:
    path = context.path
    if not isinstance(path, EaseeCommandPath):
        return None
    return EaseeDynamicLimit(
        context.hass,
        path.device,
        context.policy,
        status_entity_id=context.status_entity_id,
        limiter=context.limiter,
        now=context.now,
        paused=path.is_paused,
        pause_count=path.pause_count,
        on_plug_in=path.forget_pause,
        on_status=path.note_status,
        min_start_a=(context.profile.min_start_current_a if context.profile is not None else None)
        or DEFAULT_MIN_CURRENT_A,
    )


#: The status sensor (`<id>_status`, translation key `easee_status`), the read-back sensor and their attributes.
_EASEE_STATUS_KEYS: Final = ("status", "easee_status")
_EASEE_PHASE_MODE_KEYS: Final = ("phase_mode",)
_EASEE_CIRCUIT_ATTRIBUTE: Final = "circuit_id"
_EASEE_PHASE_MODE_ATTRIBUTE: Final = "config_phasemode"
#: What `set_charger_phase_mode` takes, and what the read-back says (sensor words, attribute codes); auto is unknown.
_EASEE_PHASE_MODE_OPTIONS: Final = {1: "1_phase", 3: "3_phase"}
_EASEE_PHASE_MODE_WORDS: Final = {"single": 1, "three": 3}
_EASEE_PHASE_MODE_CODES: Final = {1: 1, 3: 3}
_EASEE_CHARGING: Final = "charging"


def _attribute(hass: HomeAssistant, entity_id: str, name: str) -> Any:
    """A state attribute by its name, whatever its case (`config_phaseMode`), or `None`."""
    state = hass.states.get(entity_id)
    if state is None:
        return None
    for key, value in state.attributes.items():
        if key.lower() == name:
            return value
    return None


def _circuit_of(hass: HomeAssistant, status_entity_id: str) -> str | None:
    value = _attribute(hass, status_entity_id, _EASEE_CIRCUIT_ATTRIBUTE)
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return None
    return str(value).strip()


def easee_circuit_limit(hass: HomeAssistant, status_entity_id: str | None) -> tuple[str, tuple[float, ...]] | None:
    """The circuit's dynamic limit per phase (A) and the sensor read, from the enabled `dynamic_circuit_limit` sensor
    of whichever Easee charger is master of this charger's circuit (by `circuit_id`); `None` when there is none or it
    reads nothing. Read only (`EASEE_CIRCUIT_LIMIT_SENSOR_KEY`)."""
    if not status_entity_id:
        return None
    circuit = _circuit_of(hass, status_entity_id)
    if circuit is None:
        return None
    registry = er.async_get(hass)
    for entry in list(registry.entities.values()):
        if (
            entry.platform != _EASEE_DOMAIN
            or entry.domain != "sensor"
            or entry.disabled_by is not None
            or not entity_matches_keys(
                translation_key=entry.translation_key, unique_id=entry.unique_id, keys=(EASEE_CIRCUIT_LIMIT_SENSOR_KEY,)
            )
            or _circuit_of(hass, entry.entity_id) != circuit
        ):
            continue
        phases = tuple(
            value for name in _EASEE_CIRCUIT_PHASE_ATTRIBUTES
            if (value := _finite(_attribute(hass, entry.entity_id, name))) is not None and value >= 0
        )
        if not phases:
            state = hass.states.get(entry.entity_id)
            total = _finite(state.state) if state is not None else None
            phases = () if total is None or total < 0 else (total,)
        return (entry.entity_id, phases) if phases else None
    return None


def easee_alone_on_circuit(hass: HomeAssistant, status_entity_id: str) -> bool:
    """Whether this Easee charger is the only one on its circuit, by the `circuit_id` of every Easee charger's status
    sensor. `False` when that cannot be told: no circuit of its own, or another Easee charger whose circuit cannot be
    read (its status sensor disabled or without the attribute)."""
    registry = er.async_get(hass)
    own = registry.async_get(status_entity_id)
    if own is None or own.platform != _EASEE_DOMAIN:
        return False
    circuit = _circuit_of(hass, status_entity_id)
    if circuit is None:
        return False
    for entry in list(registry.entities.values()):
        if (
            entry.platform != _EASEE_DOMAIN
            or entry.domain != "sensor"
            or entry.entity_id == status_entity_id
            or (own.device_id is not None and entry.device_id == own.device_id)
            or not entity_matches_keys(
                translation_key=entry.translation_key, unique_id=entry.unique_id, keys=_EASEE_STATUS_KEYS
            )
        ):
            continue
        other = None if entry.disabled_by is not None else _circuit_of(hass, entry.entity_id)
        if other is None or other == circuit:
            return False
    return True


class EaseePhaseMode(PhaseSwitch):
    """Easee's charger phase mode, set before a solar start only (module docstring)."""

    start_only = True

    def __init__(
        self, hass: HomeAssistant, device: EaseeDevice, status_entity_id: str, phase_mode_entity_id: str | None
    ) -> None:
        super().__init__(hass, phase_mode_entity_id or status_entity_id)
        self.device = device
        self.status_entity_id = status_entity_id
        self.phase_mode_entity_id = phase_mode_entity_id

    async def async_set_phases(self, phases: Literal[1, 3]) -> PhaseSwitchResult:
        if phases not in (1, 3):
            return PhaseSwitchResult(False, PHASES_INVALID)
        if _lower(self.hass.states.get(self.status_entity_id)) == _EASEE_CHARGING:
            # Never mid-charge: Easee would apply it only at the next pause.
            return PhaseSwitchResult(False, PHASES_WHILE_CHARGING)
        device_id = self.device.resolve()
        if device_id is None:
            _no_device()
            return PhaseSwitchResult(False, PHASES_TARGET_UNAVAILABLE)
        await call_service(
            self.hass,
            _EASEE_DOMAIN,
            "set_charger_phase_mode",
            {"device_id": device_id, "phase_mode": _EASEE_PHASE_MODE_OPTIONS[phases]},
            blocking=True,
        )
        return PhaseSwitchResult(True)

    def phases_now(self) -> int | None:
        if self.phase_mode_entity_id is not None:
            word = _lower(self.hass.states.get(self.phase_mode_entity_id))
            if word is not None:
                return _EASEE_PHASE_MODE_WORDS.get(word)
        code = _finite(_attribute(self.hass, self.status_entity_id, _EASEE_PHASE_MODE_ATTRIBUTE))
        return None if code is None else _EASEE_PHASE_MODE_CODES.get(int(code))


def _easee_phase_mode(context: ChargerContext) -> PhaseSwitch | None:
    device_id = context.raw_path.get("device_id")
    status_entity_id = context.status_entity_id
    if not device_id or not status_entity_id:
        return None
    hass = context.hass
    if not easee_alone_on_circuit(hass, status_entity_id):
        return None
    phase_mode = device_entities(hass, _EASEE_DOMAIN, "sensor", _EASEE_PHASE_MODE_KEYS, status_entity_id)
    return EaseePhaseMode(
        hass,
        EaseeDevice(hass, str(device_id), (context.charge_control, status_entity_id)),
        status_entity_id,
        phase_mode[0] if phase_mode else None,
    )


register_start_stop(PATH_EASEE, _easee_path)
register_current(CURRENT_CONTROL_EASEE, _easee_current)
register_phase_switch(_EASEE_DOMAIN, _easee_phase_mode)
