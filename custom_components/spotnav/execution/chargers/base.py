"""What every charger path shares: the outcome codes, the rate limiter, the two path interfaces
(`StartStopPath`, `CurrentPath`), the optional `PhaseSwitch` capability, `AdapterCapabilities` and the small
helpers the paths read states and find the charger's own entities with.

Nothing here knows a vendor. A vendor's behaviour lives in its own module beside this one and
registers itself in `registry.py`.
"""

from __future__ import annotations

import asyncio
import logging
import math
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..charger_profiles import entity_matches_keys, WritePolicy

_ADAPTER_LOGGER = logging.getLogger(__name__)

# Why a write was not made, or what became of it: stable codes, never prose.
ASSIGN_ASSIGNED: Final = "assigned"
ASSIGN_BELOW_MINIMUM: Final = "below_minimum"
ASSIGN_NO_TARGET: Final = "no_connector_target"
ASSIGN_READ_FAILED: Final = "assigned_current_unreadable"
ASSIGN_WRITE_FAILED: Final = "write_failed"
ASSIGN_UNCONFIRMED: Final = "unconfirmed"
#: The charger already carries the value; nothing was sent.
ASSIGN_UNCHANGED: Final = "unchanged"
#: The write policy's minimum interval (or per-minute budget) has not elapsed.
ASSIGN_RATE_LIMITED: Final = "rate_limited"
#: The setting is stored in flash: never written from the regulator loop.
ASSIGN_FLASH_GUARD: Final = "flash_guard"
#: A write while paused would only be stored (Peblar), so none is made.
ASSIGN_IGNORED_WHILE_PAUSED: Final = "ignored_while_paused"
#: The number caps every charger of an installation that has more than one.
ASSIGN_INSTALLATION_SHARED: Final = "installation_shared"
#: Another system writes the same installation-wide limit (Perific balancing a Zaptec installation),
#: so SpotNav starts and stops only.
ASSIGN_EXTERNAL_BALANCER: Final = "external_balancer"
#: This charger has no way to take a current.
ASSIGN_UNSUPPORTED: Final = "unsupported"
#: The number's unit is neither A nor mA, so its value is never assumed to be amperes.
ASSIGN_UNIT_UNKNOWN: Final = "unit_unknown"
#: The entity is unavailable or gone.
ASSIGN_TARGET_UNAVAILABLE: Final = "target_unavailable"
#: The charge point stored the value but needs a reboot before it applies it.
ASSIGN_REBOOT_REQUIRED: Final = "reboot_required"

#: A stop that did not pause the charge: the charger (a Peblar out of its relay-protection pauses) lowered it to the
#: 6 A floor instead, so the charge runs on at that current. Truthy, but never a stop.
STOP_HELD_AT_FLOOR: Final = "held_at_floor"

#: Outcomes in which the charger now carries the requested current.
IN_EFFECT_OUTCOMES: Final = frozenset({ASSIGN_ASSIGNED, ASSIGN_UNCONFIRMED, ASSIGN_UNCHANGED})
#: Outcomes in which a write was refused by policy or capability, before anything was sent.
REFUSED_OUTCOMES: Final = frozenset(
    {
        ASSIGN_RATE_LIMITED,
        ASSIGN_FLASH_GUARD,
        ASSIGN_IGNORED_WHILE_PAUSED,
        ASSIGN_INSTALLATION_SHARED,
        ASSIGN_EXTERNAL_BALANCER,
        ASSIGN_UNSUPPORTED,
        ASSIGN_UNIT_UNKNOWN,
        ASSIGN_TARGET_UNAVAILABLE,
        ASSIGN_BELOW_MINIMUM,
    }
)

# Why a current is being written: a session start (or a manual one), the regulator loop, the
# restore after active control is turned off, a re-send after the charger forgot its limit, the sun's own
# modulation on a site where the regulator does not write it, or a change of the current the person set, written to
# the charge that runs.
WRITE_SESSION_START: Final = "session_start"
WRITE_REGULATOR: Final = "regulator"
WRITE_RESTORE: Final = "restore"
WRITE_RESEND: Final = "resend"
WRITE_SOLAR: Final = "solar"
WRITE_SETTING: Final = "setting"
#: The one write that gives a charger back the current it had before SpotNav when its SpotNav entry is deleted for
#: good (`execution/charger_handback.py`): written once, so a flash-stored setting takes it too.
WRITE_HANDBACK: Final = "handback"
#: The regulator's lowering for the fuse, sent again as nothing shows that the charger took it
#: (`CurrentPath.lowering_doubt`): what was sent before does not stop it.
WRITE_LOWER_AGAIN: Final = "lower_again"
#: The writes that modulate a running charge, again and again: each obeys a charger's policy for repeated writes
#: (no flash-stored setting, the Easee's start floor held, the same value not sent twice) and never lands while a
#: stop is on its way.
MODULATION_WRITES: Final = frozenset({WRITE_REGULATOR, WRITE_LOWER_AGAIN, WRITE_SOLAR, WRITE_SETTING})

#: A lowering the fuse needs, asked for again on a charger whose limit cannot be read back (`lowering_doubt`): how long
#: the last send has to take (a cloud's own time), and how long after it a send already repeated counts as refused;
#: later it is a new overload.
LOWERING_TAKES_S: Final = 20.0
LOWERING_REPEAT_FOR_S: Final = 300.0
LoweringDoubt = Literal["trust", "again", "refused"]

_AMPERE_UNITS: Final = {"a": 1.0, "amp": 1.0, "amps": 1.0, "ampere": 1.0, "amperes": 1.0, "ma": 1000.0}


#: Data keys never recorded in the command log, whatever service carries them.
_SECRET_KEYS: Final = frozenset(
    {"token", "access_token", "refresh_token", "api_key", "password", "secret", "webhook_id", "devid", "charge_point_id"}
)

#: The calls a running command makes, collected by `call_service` for the adapter's command log. `None`
#: outside a command (a read, a restore), where nothing is recorded.
_CALL_TAP: ContextVar[list[dict[str, Any]] | None] = ContextVar("spotnav_charger_call_tap", default=None)


#: How long a charger service call may take when no command says otherwise.
DEFAULT_CALL_TIMEOUT_S: Final = 30.0
_CALL_TIMEOUT: ContextVar[float] = ContextVar("spotnav_charger_call_timeout", default=DEFAULT_CALL_TIMEOUT_S)


def start_call_tap(timeout_s: float = DEFAULT_CALL_TIMEOUT_S) -> tuple[list[dict[str, Any]], Any]:
    """Begin collecting the service calls of one command, each given up on after `timeout_s`;
    returns the list and the reset token.
    """
    calls: list[dict[str, Any]] = []
    return calls, (_CALL_TAP.set(calls), _CALL_TIMEOUT.set(timeout_s))


def end_call_tap(token: Any) -> None:
    tap_token, timeout_token = token
    _CALL_TIMEOUT.reset(timeout_token)
    _CALL_TAP.reset(tap_token)


def loggable_data(data: Mapping[str, Any] | None) -> dict[str, Any]:
    """A service call's data for the log: entity and device ids and plain values stay, secrets and the
    OCPP charge point id (`devid`) are replaced.
    """
    return {
        str(key): ("**REDACTED**" if str(key).lower() in _SECRET_KEYS else value)
        for key, value in (data or {}).items()
    }


async def call_service(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: Mapping[str, Any] | None = None,
    *,
    blocking: bool = True,
    return_response: bool = False,
) -> Any:
    """`hass.services.async_call`, noted in the running command's call list (see `CommandLog`).

    Given up on after the command's timeout (30 s, 45 s for a known cloud integration): a call that
    never answers raises `TimeoutError`, which the command log records as an error, so it can never
    hold a controller's lock for good.
    """
    tap = _CALL_TAP.get()
    if tap is not None:
        tap.append({"service": f"{domain}.{service}", "data": loggable_data(data)})
    async with asyncio.timeout(_CALL_TIMEOUT.get()):
        if return_response:
            return await hass.services.async_call(
                domain, service, data, blocking=blocking, return_response=True
            )
        return await hass.services.async_call(domain, service, data, blocking=blocking)


def _lower(state: State | None) -> str | None:
    """A state's text lower-cased, or `None` for missing, unavailable or unknown."""
    if state is None or not isinstance(state.state, str):
        return None
    if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, ""):
        return None
    return state.state.strip().lower()


def _entity_unavailable(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether a service call on this entity would be skipped: Home Assistant drops an unavailable
    (or missing) target and only logs it, so a command to it would be reported done though nothing
    was sent.
    """
    state = hass.states.get(entity_id)
    return state is None or state.state == STATE_UNAVAILABLE


def _entity_ready(hass: HomeAssistant, entity_id: str, *, unknown_ok: bool = False) -> bool:
    """Whether the entity exists and says something: not missing, not `unavailable`, and not `unknown`
    unless that is a state it may rest in (a button that was never pressed). An entity whose integration
    has not loaded yet (right after a restart) is not ready.
    """
    state = hass.states.get(entity_id)
    if state is None or state.state == STATE_UNAVAILABLE:
        return False
    return unknown_ok or state.state != STATE_UNKNOWN


def _not_executed(entity_id: str) -> bool:
    _ADAPTER_LOGGER.warning(
        "The charger's %s is unavailable, so the command was not sent", entity_id.split(".", 1)[0]
    )
    return False


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def device_entities(
    hass: HomeAssistant, platform: str, domain: str, keys: tuple[str, ...], *entity_ids: str | None
) -> list[str]:
    """The enabled `domain` entities of `platform` that are one of `keys`, on the device of the first of `entity_ids`
    that is an entity of `platform` on a device (the charger's own device). Empty when there is none."""
    registry = er.async_get(hass)
    for entity_id in entity_ids:
        own = registry.async_get(entity_id) if entity_id else None
        if own is None or own.platform != platform or own.device_id is None:
            continue
        return [
            entry.entity_id
            for entry in er.async_entries_for_device(registry, own.device_id)
            if entry.domain == domain
            and entry.platform == platform
            and entity_matches_keys(translation_key=entry.translation_key, unique_id=entry.unique_id, keys=keys)
        ]
    return []


def _amps_factor(state: State | None) -> float | None:
    """How many of the entity's own units make one ampere (1 for A, 1000 for mA), or `None`."""
    if state is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if not unit:
        return None
    return _AMPERE_UNITS.get(str(unit).strip().lower())


class WriteRateLimiter:
    """The policy's time budget for current writes: a minimum interval and a per-minute window.

    Never sleeps: `wait_s()` says how long until a write is allowed, `record()` notes one sent. The
    controller refuses a write that would come early, so the charger is never written faster than its
    policy, whatever asks.
    """

    def __init__(self, policy: WritePolicy, now: Callable[[], datetime] = dt_util.utcnow) -> None:
        self._policy = policy
        self._now = now
        self._last: datetime | None = None
        self._window: deque[datetime] = deque()

    def wait_s(self) -> float:
        now = self._now()
        wait = 0.0
        if self._last is not None and self._policy.min_interval_s > 0:
            wait = max(wait, self._policy.min_interval_s - (now - self._last).total_seconds())
        limit = self._policy.max_writes_per_minute
        if limit is not None:
            while self._window and (now - self._window[0]).total_seconds() >= 60.0:
                self._window.popleft()
            if len(self._window) >= limit:
                wait = max(wait, 60.0 - (now - self._window[0]).total_seconds())
        return max(0.0, wait)

    def record(self) -> None:
        now = self._now()
        self._last = now
        if self._policy.max_writes_per_minute is not None:
            self._window.append(now)

    @property
    def last_write_at(self) -> datetime | None:
        return self._last


# --- start/stop paths ----------------------------------------------------------------------------


def path_description(
    kind: str,
    *,
    entity_ids: tuple[str, ...] = (),
    inverted: bool = False,
    start_option: str | None = None,
    stop_option: str | None = None,
) -> dict[str, Any]:
    """A start/stop path as the entity configuration reports it: the same keys for every kind."""
    return {
        "kind": kind,
        "entity_ids": list(entity_ids),
        "inverted": inverted,
        "start_option": start_option,
        "stop_option": stop_option,
    }


def current_description(kind: str, *, entity_id: str | None = None, service: str | None = None) -> dict[str, Any]:
    """A current path as the entity configuration reports it: the same keys for every kind."""
    return {"kind": kind, "entity_id": entity_id, "service": service}


class StartStopPath(ABC):
    """How a charge is started and stopped, and whether the charger is enabled as commanded."""

    kind: str
    #: The entity that says whether the charge is enabled when that is not the charge control (ABB: the charge
    #: control is the start button, which reads `unknown` until it is first pressed, while the limit says it).
    control_entity_id: str | None = None
    #: A start or a stop through this path may change what the current path reads (ABB's pause by 0 A, Easee's
    #: pause by its dynamic limit, Peblar's hold at the floor): the current the charger had before SpotNav is read
    #: before such a command too (`ChargerAdapter.pre_current`).
    writes_current: bool = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    @abstractmethod
    async def async_start(self, amps: int | None = None) -> bool:
        """Send the start; `False` when it was not executed (the entity is unavailable and Home
        Assistant would have skipped the call), so nothing may claim a start that never happened.

        `amps` is the current the charge is requested at, when known: a path whose start is itself
        a current write (ABB's pause by 0 A) needs it; every other ignores it.
        """

    @abstractmethod
    async def async_stop(self) -> bool | str:
        """Send the stop; `False` when it was not executed, as for `async_start`, and `STOP_HELD_AT_FLOOR`
        when the charger took a lower current instead of a pause, so the charge still runs.
        """

    @abstractmethod
    def enabled_state(self) -> bool | None:
        """Whether the charger is enabled as commanded: `True` (started), `False` (stopped) or
        `None` when this path cannot tell (a button, a neutral select). Never a guess.
        """

    @abstractmethod
    def entity_ids(self) -> tuple[str, ...]:
        """The entities whose reports change `enabled_state`."""

    def ready(self) -> bool:
        """Whether a command through this path can reach the charger now: every entity it commands exists and
        says something, and every service it calls is registered. Right after a restart a charger integration
        that loads after SpotNav is not ready, and a command then would be dropped by Home Assistant (or raise
        `ServiceNotFound`) without reaching the charger.
        """
        return all(_entity_ready(self.hass, entity_id) for entity_id in self.entity_ids())

    def memory(self) -> dict[str, Any]:
        """What this path remembers that a restart must not forget (plain JSON values); none by default."""
        return {}

    def restore_memory(self, memory: dict[str, Any]) -> None:
        """Take back what `memory` gave, after a restart. Storage is untrusted: a wrong kind reads as absent."""
        del memory  # a path that remembers nothing takes nothing back

    @abstractmethod
    def describe(self) -> dict[str, Any]: ...

    def describe_state(self) -> dict[str, Any]:
        """What the path itself remembers or reads that decides what a start does (diagnostics only;
        never an entity id or a secret). `{}` for a path with no state of its own.
        """
        return {}


# --- current paths -------------------------------------------------------------------------------


class CurrentPath(ABC):
    """How a current is set, if it can be."""

    kind: str = "none"
    can_set: bool = False
    #: The write's own answer cannot tell an accepted value from a rejected one (OCPP's `configure`), so the
    #: regulator asks for a read-back (`verify`) of a lowering the fuse needs and stops the charge when the
    #: value is not confirmed (`ChargingController.async_apply_regulated_current`).
    confirms_must_lower: bool = False

    def __init__(self, policy: WritePolicy) -> None:
        self.policy = policy
        self.last_written_a: int | None = None
        # When a current was last sent, the value asked for, and whether that was a lowering sent again
        # (`lowering_doubt`).
        self._sent_at: datetime | None = None
        self._sent_amps: int | None = None
        self._sent_again = False

    def _note_sent(self, now: datetime, amps: int, reason: str) -> None:
        """A current was sent, asked for as `amps`. The same value sent again to the running charge (by
        the regulator, the sun or a changed setting) as the charger reads another is the same wait: the time it has
        had counts from the first (`_remembered_doubt`)."""
        if (
            reason in MODULATION_WRITES
            and reason != WRITE_LOWER_AGAIN
            and amps == self._sent_amps
            and self._sent_at is not None
            and 0.0 <= (now - self._sent_at).total_seconds() < LOWERING_REPEAT_FOR_S
        ):
            return
        self._sent_at, self._sent_amps, self._sent_again = now, amps, reason == WRITE_LOWER_AGAIN

    def new_charge(self) -> None:
        """A charge starts: what came of a lowering in the one before says nothing about this one."""
        self._sent_again = False

    def _reported_a(self) -> float | None:
        """The limit the charger itself reports, `None` when it reports none."""
        return self.read_back_a()

    def lowering_doubt(self, amps: int) -> LoweringDoubt:
        """Asked before a lowering to `amps` the fuse needs is written: whether an earlier one can be trusted to have
        been taken. A path whose call can fail unseen answers with `_doubt`; one that reads its writes back itself
        (OCPP) always trusts them."""
        return "trust"

    def _doubt(self, amps: int, now: datetime) -> LoweringDoubt:
        """`lowering_doubt` by what was sent and what the charger reports: another value than the one sent last is a new
        lowering, and a limit the charger itself reports at or below `amps` is in effect. Otherwise (it reports none,
        or a higher one) see `_remembered_doubt`."""
        if amps != self._sent_amps:
            return "trust"
        read = self._reported_a()
        return "trust" if read is not None and read <= amps + 1e-9 else self._remembered_doubt(now)

    def _remembered_doubt(self, now: datetime) -> LoweringDoubt:
        """What was sent is no evidence that it was taken (a refused call can return as if it had worked), and the site
        asks for the same lowering again only when the charger reads above it. Within `LOWERING_TAKES_S` it is
        trusted, as it may be on its way; then it is sent `again`, and asked for yet again after that, it counts as
        `refused` (the charge is stopped). `LOWERING_REPEAT_FOR_S` after the last send it is a new overload: `again`."""
        if self._sent_at is None:
            return "again"
        age = (now - self._sent_at).total_seconds()
        if 0.0 <= age < LOWERING_TAKES_S:
            return "trust"
        return "refused" if self._sent_again and 0.0 <= age < LOWERING_REPEAT_FOR_S else "again"

    @abstractmethod
    async def async_set(self, amps: int, *, reason: str, verify: bool = False) -> str:
        """Write `amps` if the policy allows and return the outcome code. Called with the
        controller's `_assign_lock` held.
        """

    def setpoint_a(self) -> int | None:
        """What the charger is set to, as far as it can be known."""
        return self.last_written_a

    def read_back_a(self) -> int | None:
        """The limit the charger itself reports, when it can be read back; `None` otherwise."""
        return None

    async def async_present_a(self) -> int | None:
        """What the charger carries now on this path, read the way this path reads it back, whole amperes; `None`
        when it cannot be read or cannot be trusted to be what the charger applies. Read before SpotNav's first
        write, so the value can be given back when the charger is removed (`execution/charger_handback.py`).
        Never writes, and reads nothing a write would not.
        """
        return self.read_back_a()

    def available(self) -> str | None:
        """`None` while this path can write, else the code saying why it cannot right now."""
        return None

    def ready(self) -> bool:
        """Whether a write could reach the charger now: its entity exists, its service is registered. `False`
        only while the charger's integration has not loaded (right after a restart); a policy refusal is
        `available`'s, not this.
        """
        return True

    def wait_s(self) -> float:
        return 0.0

    def retry_entity_ids(self) -> tuple[str, ...]:
        """Entities whose coming back is a reason to write a current that found its target
        unavailable at the session start (a number that exists only while a session runs).
        """
        return ()

    def describe(self) -> dict[str, Any]:
        return current_description(self.kind)

    def describe_state(self) -> dict[str, Any]:
        """What this path remembers or reads that decides what a write does (diagnostics only)."""
        return {}


# --- phase switching -----------------------------------------------------------------------------

#: Why a phase change was not sent: stable codes, never prose.
PHASES_TARGET_UNAVAILABLE: Final = ASSIGN_TARGET_UNAVAILABLE
#: Neither one nor three phases was asked for.
PHASES_INVALID: Final = "invalid_phases"
#: This charger has no way to change its phases.
PHASES_UNSUPPORTED: Final = ASSIGN_UNSUPPORTED
#: The service call raised: nothing may be taken as sent.
PHASES_WRITE_FAILED: Final = ASSIGN_WRITE_FAILED
#: A switch that is made only before a charge (`PhaseSwitch.start_only`) was asked for while the charger charges.
PHASES_WHILE_CHARGING: Final = "charging"


@dataclass(frozen=True, slots=True)
class PhaseSwitchResult:
    """What a phase change came to: sent, or not executed and why (`PHASES_*`)."""

    sent: bool
    reason: str | None = None


def phase_switch_facts(switch: PhaseSwitch | None) -> dict[str, Any]:
    """The capability as diagnostics report it, the same keys whether or not the charger has it."""
    if switch is None:
        return {"supported": False, "entity": None, "phases_now": None}
    return {"supported": True, "entity": switch.entity_id, "phases_now": switch.phases_now()}


class PhaseSwitch(ABC):
    """An optional capability: the charger can be told to charge on one phase or on three.

    A charger whose integration offers no such control has no `PhaseSwitch`, and nothing else about it changes.
    Each vendor's module registers how its capability is found (`registry.register_phase_switch`), always through
    the entity registry, never by a default entity id.
    """

    #: Set only before a charge starts, never while the charger charges (Easee: a change takes effect at a pause, and
    #: the charger may keep the session on its phases; NRGkick and Wattpilot: a switch under load may fault the car or
    #: leave the charge paused). A charge on such a charger follows the rules without switching.
    start_only: bool = False

    def __init__(
        self,
        hass: HomeAssistant,
        entity_id: str,
        *,
        switching_entity_ids: tuple[str, ...] = (),
        switching_values: frozenset[str] = frozenset(),
    ) -> None:
        self.hass = hass
        self.entity_id = entity_id
        #: Status sensors that say, with one of `switching_values` (lower case), that the charger is switching now.
        self.switching_entity_ids = switching_entity_ids
        self.switching_values = switching_values

    @abstractmethod
    async def async_set_phases(self, phases: Literal[1, 3]) -> PhaseSwitchResult:
        """Ask for `phases`; not executed (with its reason) when the entity is unavailable, so nothing may claim
        a change that was never sent. Whether the charger took it is `phases_now`'s to say.
        """

    @abstractmethod
    def phases_now(self) -> int | None:
        """The phases the charger reports it is set to (1 or 3), or `None` when unknown or unavailable."""

    def switching(self) -> bool:
        """Whether the charger reports that it is switching its phases right now (it interrupts the charge for it):
        counted as a settle, like the time after a switch of ours (`ChargingController.phase_switch_settling`)."""
        return any(
            _lower(self.hass.states.get(entity_id)) in self.switching_values for entity_id in self.switching_entity_ids
        )


@dataclass(frozen=True, slots=True)
class AdapterCapabilities:
    """What this adapter supports, now. The plan and the regulator read these, never assume."""

    start_stop: bool
    #: A current can be written at all (a session start, at least).
    set_current: bool
    #: The regulator loop may write the current during a session.
    regulated_current: bool
    reads_charging_state: bool
    reads_measured_current: bool
    reads_energy_register: bool

    def as_dict(self) -> dict[str, bool]:
        return {
            "start_stop": self.start_stop,
            "set_current": self.set_current,
            "regulated_current": self.regulated_current,
            "reads_charging_state": self.reads_charging_state,
            "reads_measured_current": self.reads_measured_current,
            "reads_energy_register": self.reads_energy_register,
        }
