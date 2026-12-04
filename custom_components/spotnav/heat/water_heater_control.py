"""SpotNav switching a plain water heater (plan `plans/v3_zones_water_heater.md` section 3, the owner's decisions of
2026-11-20): an immersion element on its own thermostat behind a `switch`. Owned by the site controller beside the
heat pump's control and the zones'; kept in the heat control's store (key `water_heater`). The rules are pure
(`heat/water_heater.py`, legionella first); this is the shell that reads and writes.

**Watched, then controlled.** The switch chosen alone is watched: full heat is looked for and the windows SpotNav would
allow are shown. "Control the water heater" (`water_heater.control`) lets SpotNav switch it. Nothing is written
without it.

**Each look** (`LOOK_S`, at once after a heat settings write), never raises:

1. **The fail-safe is on.** The switch unreadable: nothing written, and what SpotNav holds off is turned on at its
   first readable look. Held off at the last stop (a stop that could not turn it on): on before anything else. Every
   exit turns it on: the opt-in off, a pause, a block, the check failed, the give-up, unload and Home Assistant's stop.
2. **Every write is read back** within `READ_BACK`; an off not seen is followed by an on, an on not seen is written
   again every `RETRY_ON` while SpotNav may hold the switch off. A failed write pauses control to the next local day
   (`no_read_back`); during the check it fails the check.
3. **The person's on is never cut.** Turned on by anyone but SpotNav while it holds it off: left on, control paused to
   the next local day. Turned off by someone else while SpotNav allows it: left off (their choice), paused to the next
   day, then the plan (and the hard rules) resume. A change counts when it has read for `FOREIGN_CONFIRM`.
4. **Blocks**: an enabled automation whose actions reference the switch (`heat/automations.py`, one note).
5. **The meter** on the switch's device is trusted (metered mode, full heat seen on it) only once it followed one of
   SpotNav's own switchings (`_judge_meter`): an off takes it from the element's draw to under `CUT_W`, or an on
   raises it to the element's draw, within `CUT_WITHIN`. A later off it does not follow takes the trust back
   (unmetered: the hard night window again). A reading not reported for a while is none (`heat_zones.read_power_w`).
6. **The check**, once per switch (again after the opt-in is turned off and on): the first off and the following on
   read back; where the element drew when the off was written, the power must fall under `CUT_W` within `CUT_WITHIN`
   (else the switch does not cut the element: `check_failed`, on).
7. **Control**: `water_heater.Rules.want` on the windows (`water_heater.plan_windows`, made again every look from the
   prices with their fees and the heat plan's tight hours; a window that has begun is kept as it is). Without prices
   for the running hour the switch is on (`no_plan`).
8. **Which switch is held** is known by its registry id (`loads/entity_ref.py`). A renamed switch is the same one: what
   is kept goes on under its new id. Another one chosen, or another device under the old id, is taken up with rules of
   its own at once. The old one's on is owed (`owed`, kept): written when it reads off, once more after `READ_BACK` and
   then every `OWED_RETRY`, until it has read on or for `OWED_FOR`, whatever the opt-in says, never to another device.
   Chosen again, it is the control's again.
   **An off not seen** (on its way, given up, its call timed out; not one Home Assistant refused) may land for `LATE`
   (`loads/hold.py`: from when the switch reads, again after a restart), kept as `late_off`. The old "on" is no proof it
   is over: an owed on is then written whatever the switch reads, and ends only once the off has landed and been turned
   on, or that time is over. On the chosen switch an off that lands is SpotNav's and is turned on. The same holds for
   a switch held off that reads "on" at its first look after a start or a time unreadable: that may be an old
   reading, so an off that shows within `LATE` is SpotNav's own. An owed switch gets one on after each time
   unreadable, and once it has read on after such an on (`seen_on`, kept) no further time. A user's off in Home
   Assistant is theirs (an owed one once its on was seen); one at the switch, in its maker's app or by an automation
   cannot be told from a late off, and is turned on once.
9. **The ceiling** (`site/shed_order.py`): where the site's shed order pauses the water heater for the ceiling, a
   cheap window is paused until the period's end (`ceiling`), after every hard rule, and only where the window left
   after the pause still covers the heater's need (its energy at the element's power, less the time it was seen
   drawing in it: `_until_max`). What it could give is offered at each look (`shed_offer`): what its trusted meter
   reads it drawing (never a learnt figure; read again at every ask), whether the rules would take the pause now
   (`Rules.would_shed`, with the day's switchings and the longest off stretch) or hold it, and the latest it may last.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from ..util import error_text
from .. import time_zones
from ..core.parse import aware_instant, finite_number
from ..const import DOMAIN
from ..site.shed_order import LOAD_WATER_HEATER, Offer
from .automations import SteeringAutomation, steering_automations
from .config import HeatConfig
from ..loads.entity_ref import EntityRef
from ..loads.hold import LATE, Lapse
from ..loads.hold_part import shown_name
from ..notifications.safety import CASE_LEGIONELLA, CASE_WATER_HEATER_OFF, SafetyCase
from ..loads.short_cycle import CycleTrack
from .water_heater import (
    FULL_DRAW_W,
    FULL_EVERY,
    HISTORY_DAYS,
    SHED_FULL_WITHIN,
    MAX_OFF,
    MODE_UNMETERED,
    WINDOW_CHEAP,
    WANT_OFF,
    WANT_SHED,
    WATER_HEATER_CYCLE,
    Kept,
    Rules,
    Want,
    daily_kwh,
    element_kw,
    forecast_delta,
    mode_of,
    plan_windows,
    sizes,
)

if TYPE_CHECKING:
    from .control import HeatControl
    from .runtime import HeatShadow

_LOGGER = logging.getLogger(__name__)

LOOK_S: Final = 30.0
READ_BACK: Final = timedelta(seconds=90)
RETRY_ON: Final = timedelta(minutes=5)
#: How long an on is owed to a switch no longer chosen, and how often it is written while that reads off.
OWED_FOR: Final = timedelta(days=7)
OWED_RETRY: Final = timedelta(minutes=30)
FOREIGN_CONFIRM: Final = timedelta(seconds=60)
#: The check: an off that cuts the element brings its power under this within this long.
CUT_W: Final = 100.0
CUT_WITHIN: Final = timedelta(minutes=2)
CALL_TIMEOUT_S: Final = 10.0
SHUTDOWN_WAIT_S: Final = 5.0
LOG_SIZE: Final = 100
#: The history (daily kWh) is read again this often.
HISTORY_REFRESH: Final = timedelta(hours=6)
#: Readings kept for the element's power.
DRAW_SAMPLES: Final = 200

STATE_OFF: Final = "off"
STATE_VERIFYING: Final = "verifying"
STATE_RUNNING: Final = "running"
STATE_WAITING: Final = "waiting"

WAIT_UNAVAILABLE: Final = "unavailable"
WAIT_AUTOMATION: Final = "automation"
WAIT_FOREIGN_ON: Final = "foreign_on"
WAIT_FOREIGN_OFF: Final = "foreign_off"
WAIT_NO_READ_BACK: Final = "no_read_back"
WAIT_CHECK_FAILED: Final = "check_failed"
WAIT_NOT_FULL: Final = "not_full"

CHECK_PASSED: Final = "passed"
CHECK_FAILED: Final = "failed"

#: Ons in a row not seen, to a switch SpotNav holds off, before it is told as one SpotNav cannot turn on: the first
#: one and its retry.
ON_TRIES: Final = 2

#: How long after a switch that was left off works again a full heat may take: the give-up for want of full heat is
#: not told before (`WaterHeaterControl.safety_cases`; the rules' own allowance for a heat-up).
HEAT_UP: Final = FULL_EVERY - SHED_FULL_WITHIN

#: The note shown while control has stopped for want of full heat.
NOTE_NOT_FULL: Final = "water_heater_not_full"


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


@dataclass(slots=True)
class Owed:
    """A switch no longer chosen that SpotNav held off and has not seen on since."""

    ref: EntityRef
    lapse: Lapse
    #: An off that may still land (see the module).
    late_off: Lapse | None = None
    #: Memory only: when the next on may be written (`None`: none has been since the start or its last time
    #: unreadable).
    next_at: datetime | None = None
    #: It read on after an on written since it last could not be read (kept): from then on a time unreadable or a
    #: restart gives an off no further time to show.
    seen_on: bool = False
    #: The ons written to it and since when it has not read (memory only), and whether, once owed for the longest
    #: off stretch, it still read off after `ON_TRIES` of them or did not read for `RETRY_ON` (kept, until it reads
    #: on or is no longer owed; `WaterHeaterControl.safety_cases`).
    tries: int = 0
    unread_since: datetime | None = None
    left_off: bool = False


def _still_late(late: Lapse | None, read: bool | None, now: datetime, *, landed: bool) -> Lapse | None:
    """`late`, an off that may still land, after this look: `None` once it has [landed] or its time is over."""
    if late is None or landed:
        return None
    if read is None:
        return Lapse(now)
    late.look(now)
    return None if late.over(now, LATE, LATE) else late


class WaterHeaterControl:
    """The site's water heater (see the module). Never raises into the site."""

    def __init__(self, hass: HomeAssistant, shadow: HeatShadow, control: HeatControl) -> None:
        self.hass = hass
        self.shadow = shadow
        self.control = control
        self.site = shadow.site
        self.rules = Rules()
        # Kept.
        #: The switch SpotNav may hold, and whether it holds it off.
        self.entity: str | None = None
        self.registry_id: str | None = None
        self.held_off = False
        #: An off sent and not seen, which may still land (see the module).
        self.late_off: Lapse | None = None
        #: Since when SpotNav has held the switch off without a break (kept, `_judge`).
        self.off_lapse: Lapse | None = None
        #: Switches no longer chosen that are still to be turned on.
        self.owed: list[Owed] = []
        #: The check's verdict per switch: `{entity, result, at, why}`.
        self.check: dict[str, Any] | None = None
        self.paused_until: datetime | None = None
        self.paused_reason: str | None = None
        self.kw: float | None = None
        # Seen.
        #: The check under way: `{phase: off | on, drew, at}`.
        self.trial: dict[str, Any] | None = None
        self.pending: tuple[bool, datetime, bool] | None = None
        self._retry_on_at: datetime | None = None
        #: Ons in a row that were not seen while SpotNav holds the switch off, and since when the switch held off
        #: has not read (`_judge`).
        self._on_unseen = 0
        self._unread_since: datetime | None = None
        #: The switch has been off past the longest off stretch and SpotNav cannot turn it on (`_judge`, kept); when
        #: that last ended (kept, `HEAT_UP`); and whether a look has judged it since the start.
        self.left_off = False
        self.left_off_ended: datetime | None = None
        self._judged = False
        self._foreign: tuple[str, datetime] | None = None
        #: The switch read on while control ran (an off then is someone else's).
        self._seen_on = False
        self._restore_on = False
        self._was_enabled: bool | None = None
        self.state = STATE_OFF
        self.reason: str | None = None
        self.want: Want | None = None
        self.metered = False
        self.power_sensor: str | None = None
        #: The meter trusted as the element's, `{entity, sensor}`: one that followed SpotNav's own switching
        #: (`_judge_meter`). Until then (a meter on a contactor's coil, another channel, a frozen one) the water heater
        #: is no more metered than one without a meter: the unmetered night window holds.
        self.meter_seen: dict[str, str] | None = None
        #: A meter is there but has not yet followed one of SpotNav's own switchings (`_judge_meter`).
        self.meter_waiting = False
        #: SpotNav's last switching the meter is judged against, the reading at its write, and the last reading.
        self._meter_watch: dict[str, Any] | None = None
        self._power_at_write: float | None = None
        self._last_power: float | None = None
        self.daily: list[float] = []
        self._history_at: datetime | None = None
        self._draws: deque[float] = deque(maxlen=DRAW_SAMPLES)
        self.automation: SteeringAutomation | None = None
        self.log: deque[dict[str, Any]] = deque(maxlen=LOG_SIZE)
        self._closed = False
        self._started = False
        self._looking = False
        self._again = False
        self._task: asyncio.Task[None] | None = None
        self._timer_cancel: Callable[[], None] | None = None
        #: What a pause for the ceiling would give and whether the rules allow it, as of the last look.
        self.offer: Offer | None = None
        #: The look's mode and plan freshness (the offer asks the rules as the look would), and the element's time seen
        #: drawing per window (`_until_max`, memory only: a restart counts it from nothing, which only sheds less).
        self._look_mode: str | None = None
        self._look_fresh = False
        self._drawn_s: dict[str, float] = {}
        self._drawn_at: datetime | None = None
        #: The switch as read at each look, for the short-cycle guard (memory only: a restart holds nothing back).
        self._cycle = CycleTrack()
        control.parts["water_heater"] = self
        shadow.extra_deltas.append(self.forecast_delta)

    # ---- kept state

    def stored(self) -> dict[str, Any]:
        return {
            "entity": self.entity,
            "registry_id": self.registry_id,
            "held_off": self.held_off,
            "held_off_since": None if self.off_lapse is None else self.off_lapse.since.isoformat(),
            "left_off": self.left_off,
            "left_off_ended": _iso(self.left_off_ended),
            "late_off": self.late_off is not None,
            "owed": [
                {
                    "entity": item.ref.entity_id,
                    "registry_id": item.ref.registry_id,
                    "since": item.lapse.since.isoformat(),
                    "late_off": item.late_off is not None,
                    "seen_on": item.seen_on,
                    "left_off": item.left_off,
                }
                for item in self.owed
            ],
            "check": None if self.check is None else dict(self.check),
            "paused_until": _iso(self.paused_until),
            "paused_reason": self.paused_reason,
            "kw": self.kw,
            "meter_seen": None if self.meter_seen is None else dict(self.meter_seen),
            "rules": self.rules.kept.as_dict(),
        }

    def restore(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        self.entity = raw.get("entity") if isinstance(raw.get("entity"), str) else None
        self.registry_id = raw.get("registry_id") if isinstance(raw.get("registry_id"), str) else None
        self.held_off = raw.get("held_off") is True and self.entity is not None
        # Its time counts from the first reading, however long Home Assistant was down.
        late = dt_util.utcnow()
        self.late_off = Lapse(late) if raw.get("late_off") is True and self.entity is not None else None
        # (A record without it, 3.0.0b10's: held off from now on, so nothing is told sooner than it could be known.)
        self.off_lapse = Lapse(aware_instant(raw.get("held_off_since")) or late) if self.held_off else None
        self.left_off = raw.get("left_off") is True and self.held_off
        self.left_off_ended = aware_instant(raw.get("left_off_ended"))
        self.owed = []
        owed = raw.get("owed")
        for item in owed if isinstance(owed, list) else []:
            if not isinstance(item, dict):
                continue
            ref = EntityRef.from_stored(item.get("entity"), item.get("registry_id"))
            since = aware_instant(item.get("since"))
            if ref is not None and since is not None:
                # Its first reading may be an old one: an off may show after it. Once its on was seen, only an off
                # that was still on its way at the stop.
                seen = item.get("seen_on") is True
                waits = item.get("late_off") is True or not seen
                self.owed.append(
                    Owed(ref, Lapse(since), Lapse(late) if waits else None, seen_on=seen, left_off=item.get("left_off") is True)
                )
        self.check = raw.get("check") if isinstance(raw.get("check"), dict) else None
        self.paused_until = aware_instant(raw.get("paused_until"))
        self.paused_reason = raw.get("paused_reason") if isinstance(raw.get("paused_reason"), str) else None
        self.kw = finite_number(raw.get("kw"))
        seen = raw.get("meter_seen")
        self.meter_seen = (
            {"entity": seen["entity"], "sensor": seen["sensor"]}
            if isinstance(seen, dict) and isinstance(seen.get("entity"), str) and isinstance(seen.get("sensor"), str)
            else None
        )
        self.rules = Rules(Kept.from_dict(raw.get("rules")))
        if self.held_off:
            # Home Assistant stopped while SpotNav held the switch off: on before anything else.
            self._restore_on = True
            _LOGGER.info("SpotNav water heater: %s was held off at the last stop; turning it on", self.entity)

    # ---- life cycle

    async def async_start(self) -> None:
        self._started = True
        self._timer_cancel = async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=LOOK_S))
        self.request_look()

    @callback
    def halt(self) -> None:
        self._closed = True
        if self._timer_cancel is not None:
            self._timer_cancel()
            self._timer_cancel = None

    async def async_shutdown(self) -> None:
        """Turn on the switch SpotNav holds off (bounded) and those owed an on; one that does not take is turned on at
        the next start."""
        self.halt()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                async with asyncio.timeout(SHUTDOWN_WAIT_S):
                    await asyncio.wait({self._task})
            except TimeoutError:
                _LOGGER.warning("SpotNav water heater: a look did not end at the stop")
        if not self._started:
            return
        owed = [found for item in self.owed if (found := item.ref.where(self.hass)) and self._read(found) is not None]
        await asyncio.gather(self._async_stop_held(), *(self._async_call_safe(entity_id, True) for entity_id in owed))

    async def _async_stop_held(self) -> None:
        if not self.held_off or self.entity is None:
            return
        if not self._find_held():
            _LOGGER.warning("SpotNav water heater: %s, held off, is gone; kept for the next start", self.entity)
            return
        try:
            await self._async_call(self.entity, True)
            async with asyncio.timeout(SHUTDOWN_WAIT_S):
                while self._read(self.entity) is not True:
                    await asyncio.sleep(0.2)
            self.held_off = False
            self.rules.switched(dt_util.utcnow(), True, day=self._day(dt_util.utcnow()), planned=False)
        except Exception:  # noqa: BLE001 - kept: turned on at the next start
            _LOGGER.warning("SpotNav water heater: %s could not be turned on at the stop", self.entity, exc_info=True)

    @callback
    def _async_tick(self, _now: datetime) -> None:
        self.request_look()

    @callback
    def request_look(self) -> None:
        if self._closed or not self._started:
            return
        if self._looking:
            self._again = True
            return
        self._looking = True
        self._task = self.hass.async_create_background_task(self._async_looks(), f"{DOMAIN} water heater {self.site.entry_id}")

    async def _async_looks(self) -> None:
        try:
            while True:
                self._again = False
                await self.async_look(dt_util.utcnow())
                if not self._again or self._closed:
                    break
        finally:
            self._looking = False

    # ---- reads

    def _read(self, entity_id: str) -> bool | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state not in ("on", "off"):
            return None
        return state.state == "on"

    def _power(self, entity_id: str) -> tuple[str | None, float | None]:
        """The power sensor on the switch's device and its reading (W, `heat_zones.read_power_w`: its unit converted,
        none for one that has not reported for a while); `(None, None)` without one."""
        from ..site.heat_zones import device_sensors, pick_power_sensor, read_power_w  # noqa: PLC0415

        try:
            _device, sensors = device_sensors(self.hass, entity_id)
        except Exception:  # noqa: BLE001 - unmetered
            return None, None
        picked = pick_power_sensor(sensors)
        if picked is None:
            return None, None
        return picked, read_power_w(self.hass, picked)

    def _tank(self, sensor: str | None) -> float | None:
        if sensor is None:
            return None
        from .runtime import temperature_c  # noqa: PLC0415 - the runtime imports this module's peers

        return temperature_c(self.hass, sensor)

    def _prices(self, now: datetime) -> dict[datetime, float]:
        from .view import hour_prices_of  # noqa: PLC0415

        slots = self.site.battery_shadow.plan.buy_slots(now)
        return hour_prices_of(tuple((slot.start, slot.end, slot.buy) for slot in slots))

    # ---- the look

    async def async_look(self, now: datetime) -> None:
        """One look (see the module). Never raises."""
        try:
            await self._async_look(now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the next look tries again; the switch is turned on where it can be
            _LOGGER.warning("SpotNav water heater: a look failed", exc_info=True)
            self.state, self.reason = STATE_WAITING, "error"
            try:
                await self._async_release(now, "error")
            except Exception:  # noqa: BLE001 - tried again at the next look
                _LOGGER.warning("SpotNav water heater: the switch could not be turned on", exc_info=True)
        try:
            await self._async_history(now)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the windows' sizes as without history
            _LOGGER.debug("SpotNav water heater: the history could not be read", exc_info=True)
        self.rules.trim(now, self._day(now - timedelta(days=3)))
        try:
            self._judge(now)
        except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError):
            # Words only: never in the way of the look's own saving; what was judged last stands.
            _LOGGER.warning("SpotNav water heater: what cannot be verified could not be judged", exc_info=True)
        try:
            self.offer = self._offer(now)
        except Exception:  # noqa: BLE001 - nothing offered: the shed order skips the water heater
            _LOGGER.debug("SpotNav water heater: its offer to the shed order could not be made", exc_info=True)
            self.offer = None
        self.control.keep_soon()

    def _judge(self, now: datetime) -> None:
        """Whether the switch has been off past the longest off stretch (`water_heater.MAX_OFF`) with nothing SpotNav
        can do about it (`left_off`, kept, for the safety notices): held off that long without a break, and either
        `ON_TRIES` ons in a row were not seen or the switch has not read for `RETRY_ON`. By the rules it is on five
        minutes before that, so this is never one lost answer. Once so it stays so, whatever the switch reads and
        over a restart, until the switch reads on or SpotNav no longer holds it off (a person took it over, another
        switch was chosen): a switch that reads again and is still off is still off."""
        read = None if self.entity is None else self._read(self.entity)
        if not self.held_off or read is True:
            if self.left_off:
                self.left_off_ended = now
            self.off_lapse = None
            self._on_unseen, self._unread_since, self.left_off = 0, None, False
            self._judged = True
            return
        if self.off_lapse is None:
            self.off_lapse = Lapse(now)
        self.off_lapse.look(now)
        self._unread_since = (self._unread_since or now) if read is None else None
        unreadable = self._unread_since is not None and now - self._unread_since >= RETRY_ON
        if self.off_lapse.over(now, MAX_OFF, READ_BACK) and (self._on_unseen >= ON_TRIES or unreadable):
            self.left_off = True
        self._judged = True

    def safety_cases(self, now: datetime) -> list[SafetyCase] | None:
        """What the water heater's rules cannot verify, as of the last look (`notifications/safety_notice.py`); `None`
        until a look has judged it after the start (what was told before then stands).

        * The chosen switch left off past the longest off stretch (`_judge`), and a switch no longer chosen that stays
          off after its owed ons or does not answer (`_async_owed`). `unreachable` while the switch does not read:
          what it does is then not known.
        * Legionella: the give-up for want of full heat (`not_full`). Not while the switch is told as left off, nor
          for `HEAT_UP` after it worked again: that outage is why no full heat was seen, it was told as itself, and a
          full heat within the heat-up's time ends the give-up by itself. Still no full heat after that is told."""
        if not self._judged:
            return None
        out: list[SafetyCase] = []
        heater = self.shadow.config().water_heater
        recovering = self.left_off or (
            self.left_off_ended is not None and timedelta(0) <= now - self.left_off_ended < HEAT_UP
        )
        if heater is not None and self.not_full() and not recovering:
            out.append(SafetyCase(CASE_LEGIONELLA, shown_name(self.hass, heater.entity_id)))
        if self.left_off and self.entity is not None:
            out.append(
                SafetyCase(
                    CASE_WATER_HEATER_OFF, shown_name(self.hass, self.entity), key=self.entity,
                    unreachable=self._read(self.entity) is None,
                )
            )
        for item in self.owed:
            if item.left_off:
                entity_id = item.ref.where(self.hass)
                name = item.ref.entity_id if entity_id is None else entity_id
                out.append(
                    SafetyCase(
                        CASE_WATER_HEATER_OFF, shown_name(self.hass, name), key=name,
                        unreachable=entity_id is None or self._read(entity_id) is None,
                    )
                )
        return out

    async def _async_look(self, now: datetime) -> None:
        config = self.shadow.config()
        heater = config.water_heater
        switch = None if heater is None else heater.entity_id
        enabled = heater is not None and heater.control

        held = None if self.entity is None else EntityRef(self.entity, self.registry_id)
        chosen = None if switch is None else EntityRef.of(self.hass, switch)
        if held is not None:
            followed = None if switch is None else held.follow(self.hass, switch)
            if followed is None:
                # Another switch (or none): the old one's on is owed where SpotNav holds it off, or may yet.
                if self.held_off or self.late_off is not None:
                    self._log(now, "owed", entity=held.entity_id)
                    self.owed.append(Owed(held, Lapse(now), self.late_off))
                if self.check is not None and self.check.get("entity") == switch:
                    # Another device under the same id: checked itself.
                    self.check = None
                self._forget_switch()
            else:
                self._renamed(followed.entity_id)
                chosen = followed
        await self._async_owed(now, switch)
        if switch is None or chosen is None:
            self.state, self.reason, self.want = STATE_OFF, None, None
            return
        if self.entity is None:
            # Chosen again while its on is owed: held off, and turned on as after a stop.
            mine = [item for item in self.owed if item.ref.follow(self.hass, switch) is not None]
            self.owed = [item for item in self.owed if item not in mine]
            self.held_off = self._restore_on = bool(mine)
            self.late_off = next((item.late_off for item in mine if item.late_off is not None), None)
        self.entity, self.registry_id = chosen.entity_id, chosen.registry_id

        read = self._read(switch)
        off_by_user = read is False and self._by_user(switch)
        self.late_off = _still_late(
            self.late_off, read, now, landed=off_by_user or (self.held_off and read is False)
        )
        self._cycle.see(read, now)
        self.power_sensor, power = self._power(switch)
        if self.meter_seen is not None and (self.meter_seen["entity"] != switch or self.meter_seen["sensor"] != self.power_sensor):
            # Another meter: it has to follow SpotNav's own switching itself.
            self.meter_seen = None
            self._meter_watch = None
        self._judge_meter(now, switch, power)
        self._last_power = power
        self.metered = self.power_sensor is not None and self.meter_seen is not None
        self.meter_waiting = self.power_sensor is not None and not self.metered
        tank_sensor = None if heater is None else heater.tank_sensor
        tank_c = self._tank(tank_sensor)
        if self.metered and power is not None and power >= FULL_DRAW_W:
            self._draws.append(power)
            self.kw = element_kw(self._draws)
        if self.rules.observe(now, on=read, power_w=power, metered=self.metered, tank_c=tank_c, tank=tank_sensor is not None):
            self._log(now, "full_heat")
        mode = mode_of(self.metered, tank_sensor is not None)
        self._count_draw(now, read, power)

        if enabled and self._was_enabled is False:
            # Turned on again: a failed check, a pause and the give-up are tried afresh.
            if self.check is not None and self.check.get("result") == CHECK_FAILED:
                self.check = None
            self.paused_until = self.paused_reason = None
            self.rules.kept.stopped = False
            self.rules.kept.started = None
        self._was_enabled = enabled
        if self.paused_until is not None and now >= self.paused_until:
            self.paused_until = self.paused_reason = None

        # The windows, watched or controlled.
        prices = self._prices(now)
        current = now.replace(minute=0, second=0, microsecond=0)
        size = sizes(mode, self.daily, self.kw)
        windows = plan_windows(
            now,
            time_zones.require_zone(self.shadow.tz),
            prices,
            size,
            tight=self.shadow.tight,
            kept=[window for window in self.rules.kept.windows if window.start <= now],
            off_since=self.rules.kept.off_since,
        )
        self.rules.kept.windows = windows
        fresh = current in prices
        self._look_mode, self._look_fresh = mode, fresh

        # A write is read back first.
        if self.pending is not None:
            on, at, planned = self.pending
            if read is on:
                self._confirm(now, on, planned, power)
            elif now - at > READ_BACK:
                self.pending = None
                self._log(now, "not_read_back", on=on)
                if read is None:
                    # Not seen because the switch does not read: no pause; on at its first readable look.
                    self._restore_on = self.held_off
                    return
                await self._async_failed(now, on)
                return
            else:
                return

        if read is None:
            self.state, self.reason = (STATE_WAITING, WAIT_UNAVAILABLE) if enabled else (STATE_OFF, None)
            if self.held_off:
                self._restore_on = True
            return
        if self.late_off is not None and not self.held_off and read is False:
            # SpotNav's own off, landed late: turned on as one held at the stop.
            self._log(now, "late_off")
            self.late_off = None
            self.held_off = self._restore_on = True
        if self._restore_on:
            self._restore_on = False
            if self.held_off and read is False:
                await self._async_exit(now, "restart")
                return
            if self.held_off and self.late_off is None:
                # The first reading after a stop or a time away may be an old one: SpotNav's off may still show.
                self.late_off = Lapse(now)
            self.held_off = False

        if self.held_off and read is False and self._retry_on_at is not None and now >= self._retry_on_at:
            # An on that was not seen: tried again while SpotNav may hold the switch off.
            await self._async_write(True, now, planned=False, why="retry_on")
            return

        # Never against another writer.
        foreign = None
        if self.held_off and read is True:
            foreign = WAIT_FOREIGN_ON
        elif not self.held_off and read is False and self._seen_on:
            foreign = WAIT_FOREIGN_OFF
        if foreign is None:
            self._foreign = None
        elif self._foreign is None or self._foreign[0] != foreign:
            self._foreign = (foreign, now)
            self.state, self.reason = STATE_WAITING, foreign
            return
        elif now - self._foreign[1] < FOREIGN_CONFIRM:
            return
        else:
            self._foreign = None
            self._log(now, foreign)
            _LOGGER.info("SpotNav water heater: %s was switched by someone else; left as it is until tomorrow", switch)
            self.held_off = False
            self._seen_on = False
            self.rules.stop()
            self.trial = None
            self._pause(now, foreign)

        if not enabled:
            await self._async_exit(now, "off")
            self.rules.stop()
            self._seen_on = False
            self.state, self.reason = STATE_OFF, None
            self.want = None
            return
        if self.paused_until is not None:
            await self._async_exit(now, self.paused_reason or "paused")
            self.rules.stop()
            self._seen_on = False
            self.state, self.reason = STATE_WAITING, self.paused_reason
            return
        self.automation = next(iter(steering_automations(self.hass, [switch])), None)
        if self.automation is not None:
            await self._async_exit(now, WAIT_AUTOMATION)
            self.rules.stop()
            self._seen_on = False
            self.state, self.reason = STATE_WAITING, WAIT_AUTOMATION
            return
        if self.check is not None and self.check.get("entity") == switch and self.check.get("result") == CHECK_FAILED:
            await self._async_exit(now, WAIT_CHECK_FAILED)
            self.rules.stop()
            self._seen_on = False
            self.state, self.reason = STATE_WAITING, WAIT_CHECK_FAILED
            return
        self.rules.start(now)
        if self.rules.gave_up(now, mode):
            if self.reason != WAIT_NOT_FULL:
                self._log(now, "not_full")
                _LOGGER.warning("SpotNav water heater: %s has not reached its thermostat for two days; control stopped", switch)
            await self._async_exit(now, WAIT_NOT_FULL)
            self.state, self.reason = STATE_WAITING, WAIT_NOT_FULL
            return

        if self.trial is not None and self.trial.get("phase") == "cut":
            # The check's off read back while the element drew: its power must fall.
            if power is not None and power < CUT_W:
                self.trial = {"phase": "on"}
                self._log(now, "check_cut_seen")
            elif now - self.trial["at"] > CUT_WITHIN:
                self._fail_check(now, "no_cut")
                await self._async_exit(now, WAIT_CHECK_FAILED)
                self.state, self.reason = STATE_WAITING, WAIT_CHECK_FAILED
                return
            else:
                # Held off the check's two minutes at most, whatever comes: then judged, and on if it failed.
                self.state, self.reason = STATE_VERIFYING, "check"
                return

        # Seen on while control runs: an off from here on that SpotNav did not write is someone else's.
        self._seen_on = read is True and not self.held_off
        shed_until = self._shed_until(now)
        if shed_until is not None:
            # Only where the window left after the pause still covers the heater's need.
            latest = self._until_max(now)
            if latest is None or latest < shed_until:
                shed_until = None
        want = self.want = self.rules.want(
            now, mode=mode, windows=windows, plan_fresh=fresh, day=self._day(now), shed_until=shed_until
        )
        verifying = self.check is None or self.check.get("entity") != switch
        self.state, self.reason = (STATE_VERIFYING if verifying else STATE_RUNNING), want.reason
        if want.on == read:
            return
        planned = (not want.on) or want.reason == WINDOW_CHEAP
        # The short-cycle guard (`WATER_HEATER_CYCLE`): a switching of the plan's own waits out the minimum on and off
        # times; a hard rule's on, the check's switchings and the pause for the site's ceiling never wait.
        override = not planned or verifying or want.reason == WANT_SHED
        if self._cycle.held_back(want.on, now, WATER_HEATER_CYCLE, override=override) is not None:
            return
        await self._async_write(want.on, now, planned=planned, why=want.reason, power=power)

    # ---- which switch (`loads/entity_ref.py`)

    def _find_held(self) -> bool:
        """Whether the switch SpotNav holds is in Home Assistant, under its id now (a rename is followed). Never true
        for another device under its old id."""
        if self.entity is None:
            return False
        found = EntityRef(self.entity, self.registry_id).where(self.hass)
        if found is not None:
            self._renamed(found)
        return found is not None

    def _renamed(self, entity_id: str) -> None:
        """The switch's id now; what is kept of it goes on under that."""
        old = self.entity
        if old is None or entity_id == old:
            return
        _LOGGER.info("SpotNav water heater: %s is now %s", old, entity_id)
        self.entity = entity_id
        for kept in (self.check, self.meter_seen):
            if kept is not None and kept.get("entity") == old:
                kept["entity"] = entity_id

    def _forget_switch(self) -> None:
        """Nothing of the old switch counts for another one, its pause neither."""
        self.entity = self.registry_id = None
        self.pending, self.trial, self._foreign, self._seen_on = None, None, None, False
        self.held_off = self._restore_on = False
        self._retry_on_at = self.late_off = None
        self.meter_seen = self.kw = None
        self._draws.clear()
        self.paused_until = self.paused_reason = None
        self.rules = Rules(Kept(last_full=None))

    def _by_user(self, entity_id: str) -> bool:
        """Whether Home Assistant says a user's own action made the state (one at the switch itself never says)."""
        state = self.hass.states.get(entity_id)
        return state is not None and state.context.user_id is not None

    async def _async_owed(self, now: datetime, switch: str | None) -> None:
        """The ons owed to switches no longer chosen (see the module). One chosen again is left to the look."""
        for item in list(self.owed):
            if switch is not None and item.ref.follow(self.hass, switch) is not None:
                continue
            entity_id = item.ref.where(self.hass)
            read = None if entity_id is None else self._read(entity_id)
            item.lapse.look(now)
            over = item.lapse.over(now, OWED_FOR, OWED_RETRY)
            if item.next_at is not None and item.next_at - now > OWED_RETRY:
                item.next_at = now  # the clock stepped back
            by_user = item.seen_on and read is False and entity_id is not None and self._by_user(entity_id)
            item.seen_on = item.seen_on or (read is True and item.next_at is not None)
            if read is None:
                # Unreadable: one on when it reads again, and the reading it comes back with may be an old one. One
                # already seen on gets no further time for an off to show.
                item.next_at = None
                if not item.seen_on:
                    item.late_off = Lapse(now)
            else:
                item.late_off = _still_late(item.late_off, read, now, landed=read is False)
            due = item.next_at is None or (not over and read is False and now >= item.next_at)
            # Off after the owed ons, or not answering, for as long as the longest off stretch (`safety_cases`); it
            # stays so until it reads on.
            item.unread_since = (item.unread_since or now) if read is None else None
            gone = item.unread_since is not None and now - item.unread_since >= RETRY_ON
            if read is True:
                item.left_off = False
            elif ((read is False and item.tries >= ON_TRIES) or gone) and item.lapse.over(now, MAX_OFF, READ_BACK):
                item.left_off = True
            if by_user or (read is True and item.late_off is None):
                self.owed.remove(item)
                self._log(now, "owed_user_off" if by_user else "owed_on", entity=entity_id)
            elif entity_id is not None and read is not None and due:
                # The first one is tried again soon.
                item.next_at = now + (READ_BACK if item.next_at is None else OWED_RETRY)
                self._log(now, "write", on=True, why="owed", entity=entity_id)
                item.tries += 1
                await self._async_call_safe(entity_id, True)
            elif over:
                self.owed.remove(item)
                _LOGGER.warning(
                    "SpotNav water heater: %s was never seen on again; turn it on by hand", item.ref.entity_id
                )

    # ---- the shed order (`site/shed_order.py`)

    def _shed_until(self, now: datetime) -> datetime | None:
        order = getattr(self.site, "shed_order", None)
        return None if order is None else order.until(LOAD_WATER_HEATER, now)

    def _give_w(self, read: bool | None) -> float:
        """What a pause gives now (W): what a trusted meter reads the element drawing now; nothing while the switch
        reads off, without a trusted meter or without a reading (never a learnt figure: the hold counts it as freed)."""
        if read is not True or not self.metered or self.power_sensor is None:
            return 0.0
        from ..site.heat_zones import read_power_w  # noqa: PLC0415

        value = read_power_w(self.hass, self.power_sensor)
        return 0.0 if value is None else max(0.0, value)

    def _until_max(self, now: datetime) -> datetime | None:
        """The latest a pause may last and still leave the cheap window running now the time its remaining need takes
        (`shed_order.Offer.until_max`): the window's end less its energy at the element's power, less what the element
        was seen drawing in it. `now` (no pause) where that is not known (no window energy or power learnt yet)."""
        window = next((item for item in self.rules.kept.windows if item.covers(now)), None)
        if window is None or window.kwh is None or self.kw is None or self.kw <= 0:
            return now
        need_s = max(0.0, window.kwh / self.kw * 3600.0 - self._drawn_s.get(window.key, 0.0))
        return window.end - timedelta(seconds=need_s)

    def _count_draw(self, now: datetime, read: bool | None, power: float | None) -> None:
        """The time the element was seen drawing in the window running now (`_until_max`), since the last look."""
        last, self._drawn_at = self._drawn_at, now
        window = next((item for item in self.rules.kept.windows if item.covers(now)), None)
        keys = {item.key for item in self.rules.kept.windows}
        self._drawn_s = {key: seconds for key, seconds in self._drawn_s.items() if key in keys}
        if window is None or last is None or read is not True or power is None or power < FULL_DRAW_W:
            return
        self._drawn_s[window.key] = self._drawn_s.get(window.key, 0.0) + min(max(0.0, (now - last).total_seconds()), 2 * LOOK_S)

    def _offer(self, now: datetime) -> Offer | None:
        """The water heater's offer to the shed order (`shed_order.Offer`), `None` without a switch chosen. Controlled:
        ready while running in a cheap window (or already paused for the ceiling), its hard rules not holding it on.
        Watched: what it would give in a cheap window, `would` only."""
        heater = self.shadow.config().water_heater
        if heater is None or self.entity != heater.entity_id:
            return None
        read = self._read(heater.entity_id)
        give = self._give_w(read)
        if not heater.control:
            window = next((item for item in self.rules.kept.windows if item.covers(now)), None)
            ready = read is True and window is not None and window.reason == WINDOW_CHEAP
            return Offer(live=False, ready=ready, give_w=give, drawing=read is True)
        reason = None if self.want is None else self.want.reason
        running = self.state == STATE_RUNNING
        if not running:
            return Offer(live=True, ready=False, give_w=give, drawing=read is True, why=self.reason)
        held = self.held_off and reason == WANT_SHED and self.pending is None
        # Its off written for the ceiling, not read back yet.
        taking = reason == WANT_SHED and self.pending is not None and not self.pending[0]
        # The rules asked as the next look would (the write cap, the longest off stretch, every hard rule).
        ready = held or taking or (
            reason == WINDOW_CHEAP
            and self._look_mode is not None
            and self.rules.would_shed(
                now, mode=self._look_mode, windows=self.rules.kept.windows, plan_fresh=self._look_fresh, day=self._day(now)
            )
        )
        return Offer(
            live=True,
            ready=ready,
            give_w=give,
            drawing=read is True,
            why=None if ready else reason,
            held=held,
            until_max=self._until_max(now),
            pending=taking,
        )

    def shed_offer(self) -> Offer | None:
        """The offer as of the last look, with the switch and the meter read now (whether it still draws, and what)."""
        offer = self.offer
        if offer is None or self.entity is None:
            return offer
        read = self._read(self.entity)
        return replace(offer, drawing=read is True, give_w=self._give_w(read))

    # ---- writes

    async def _async_call(self, entity_id: str, on: bool) -> None:
        domain = entity_id.split(".", 1)[0]
        async with asyncio.timeout(CALL_TIMEOUT_S):
            await self.hass.services.async_call(domain, "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True)

    async def _async_write(self, on: bool, now: datetime, *, planned: bool, why: str, power: float | None = None) -> None:
        """Switch the water heater; an off is kept in the store before it is written (an exit must find it)."""
        if self.entity is None:
            return
        late_before = self.late_off
        if not on:
            self.held_off, self.late_off = True, Lapse(now)
            if not await self.control.async_keep():
                self.held_off, self.late_off = False, late_before
                return
            if self.check is None or self.check.get("entity") != self.entity:
                self.trial = {"phase": "off", "drew": power is not None and power >= FULL_DRAW_W}
        self.pending = (on, now, planned)
        self._power_at_write = self._last_power
        self._retry_on_at = None
        self._log(now, "write", on=on, why=why)
        if not await self._async_call_safe(self.entity, on) and not on:
            self.late_off = late_before

    async def _async_call_safe(self, entity_id: str, on: bool) -> bool:
        """`False` where Home Assistant refused the call before it was sent; any other failure (a timeout) may have
        gone out."""
        try:
            await self._async_call(entity_id, on)
        except ServiceValidationError as err:
            _LOGGER.warning("SpotNav water heater: switching %s was refused: %s", entity_id, error_text(err))
            return False
        except Exception as err:  # noqa: BLE001 - not read back: given up or tried again at a later look
            _LOGGER.warning("SpotNav water heater: switching %s %s failed: %s", entity_id, "on" if on else "off", error_text(err))
        return True

    def _judge_meter(self, now: datetime, switch: str, power: float | None) -> None:
        """Whether the meter on the switch's device is the element's (`meter_seen`, see `_watch_meter`): trusted once
        one of SpotNav's own offs takes its reading from the element's draw to under `CUT_W`, or an on raises it from
        there to the element's draw, within `CUT_WITHIN`; trust lost (unmetered again) where a later off does not cut
        it. One reading of 500 W proves nothing: another channel of the device, a meter of the whole circuit."""
        watch = self._meter_watch
        if watch is None or self.power_sensor is None or watch["sensor"] != self.power_sensor:
            self._meter_watch = None
            return
        before = watch["before"]
        late = now - watch["at"] > CUT_WITHIN
        if not watch["on"] and before is not None and before >= FULL_DRAW_W:
            if power is not None and power < CUT_W and not late:
                self._trust_meter(now, switch, "cut")
            elif late:
                if self.meter_seen is not None:
                    self._log(now, "meter_not_cut", sensor=self.power_sensor)
                    _LOGGER.info(
                        "SpotNav water heater: %s did not fall when %s was turned off; not trusted",
                        self.power_sensor, switch,
                    )
                self.meter_seen = None
                self._meter_watch = None
            return
        if watch["on"] and (before is None or before < CUT_W):
            if power is not None and power >= FULL_DRAW_W and not late:
                self._trust_meter(now, switch, "rise")
            elif late:
                # Its thermostat may not have called: nothing learnt either way.
                self._meter_watch = None
            return
        self._meter_watch = None

    def _trust_meter(self, now: datetime, switch: str, how: str) -> None:
        if self.meter_seen is None:
            self._log(now, "meter_trusted", sensor=self.power_sensor, how=how)
        self.meter_seen = {"entity": switch, "sensor": self.power_sensor}  # type: ignore[dict-item]
        self._meter_watch = None

    def _watch_meter(self, now: datetime, on: bool) -> None:
        """A switching of SpotNav's read back: the meter's next readings are judged against it (`_judge_meter`), from
        the reading before the write."""
        if self.power_sensor is None:
            self._meter_watch = None
            return
        self._meter_watch = {"on": on, "at": now, "before": self._power_at_write, "sensor": self.power_sensor}

    def _confirm(self, now: datetime, on: bool, planned: bool, power: float | None) -> None:
        self._watch_meter(now, on)
        self.pending = None
        self.rules.switched(now, on, day=self._day(now), planned=planned)
        self.held_off = not on
        if not on:
            self.late_off = None
        self._retry_on_at = None
        trial = self.trial
        if trial is None:
            return
        if not on and trial.get("phase") == "off":
            if trial.get("drew") and not (power is not None and power < CUT_W):
                self.trial = {"phase": "cut", "at": now}
            else:
                self.trial = {"phase": "on"}
        elif on and trial.get("phase") == "on":
            self.trial = None
            self.check = {"entity": self.entity, "result": CHECK_PASSED, "at": now.isoformat()}
            self._log(now, "check_passed")

    async def _async_failed(self, now: datetime, on: bool) -> None:
        """A write not read back: during the check, its failure; else a pause to the next day. An off is followed by an
        on (the fail-safe), an on is tried again while SpotNav may hold the switch off."""
        if self.check is None or self.check.get("entity") != self.entity:
            self._fail_check(now, "no_read_back")
        else:
            self._pause(now, WAIT_NO_READ_BACK)
        self.state, self.reason = STATE_WAITING, WAIT_CHECK_FAILED if self._check_failed() else WAIT_NO_READ_BACK
        if on:
            self._on_unseen += 1
            self._retry_on_at = now + RETRY_ON
        else:
            await self._async_write(True, now, planned=False, why="not_read_back")

    def _fail_check(self, now: datetime, why: str) -> None:
        self.trial = None
        self.check = {"entity": self.entity, "result": CHECK_FAILED, "at": now.isoformat(), "why": why}
        self._log(now, "check_failed", why=why)
        _LOGGER.info("SpotNav water heater: the check of %s failed (%s); control stopped", self.entity, why)

    def _check_failed(self) -> bool:
        return self.check is not None and self.check.get("result") == CHECK_FAILED

    async def _async_exit(self, now: datetime, why: str) -> None:
        """Turn on the switch SpotNav holds off (nothing otherwise). One that does not read is turned on at its first
        readable look."""
        self.trial = None
        if not self.held_off or self.entity is None or self.pending is not None:
            return
        read = self._read(self.entity)
        if read is None:
            self._restore_on = True
            return
        if read is True:
            self.held_off = False
            return
        if self._retry_on_at is not None and now < self._retry_on_at:
            # An on not seen: written again every `RETRY_ON`, here as at the look's own retry.
            return
        self._log(now, "exit", why=why)
        await self._async_write(True, now, planned=False, why=why)

    async def _async_release(self, now: datetime, why: str) -> None:
        """Turn on the switch SpotNav holds off where the look's own read-back does not run (a look failed): an on that
        has not shown within `READ_BACK` is written again, an off still awaited is overruled. One gone from Home
        Assistant is not written."""
        if not self.held_off or self.entity is None or not self._find_held():
            return
        if self._read(self.entity) is True:
            self.held_off, self.pending, self._restore_on = False, None, False
            return
        if self.pending is not None:
            on, at, _planned = self.pending
            if on and now - at <= READ_BACK:
                return
            self.pending = None
        await self._async_exit(now, why)

    def _pause(self, now: datetime, reason: str) -> None:
        if self.paused_until is not None:
            return
        tz = time_zones.require_zone(self.shadow.tz)
        tomorrow = now.astimezone(tz).date() + timedelta(days=1)
        self.paused_until = datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=tz).astimezone(now.tzinfo)
        self.paused_reason = reason

    # ---- the history and the forecast

    async def _async_history(self, now: datetime) -> None:
        """The last days' kWh of the switch's power sensor (hourly means), read every `HISTORY_REFRESH`."""
        if self.power_sensor is None:
            self.daily = []
            return
        if self._history_at is not None and now - self._history_at < HISTORY_REFRESH:
            return
        self._history_at = now
        if "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder import get_instance  # noqa: PLC0415 - only when loaded
        from homeassistant.components.recorder.statistics import statistics_during_period  # noqa: PLC0415

        sensor = self.power_sensor
        start = now - timedelta(days=HISTORY_DAYS + 1)

        def read() -> dict[str, list[Any]]:
            return dict(statistics_during_period(self.hass, start, now, {sensor}, "hour", {"power": "kW"}, {"mean"}))

        rows = await get_instance(self.hass).async_add_executor_job(read)
        hourly: dict[datetime, float] = {}
        for row in rows.get(sensor) or []:
            moment, mean = row.get("start"), row.get("mean")
            if isinstance(moment, (int, float)) and not isinstance(moment, bool):
                moment = datetime.fromtimestamp(float(moment), dt_util.UTC)
            if isinstance(moment, datetime) and isinstance(mean, (int, float)):
                hourly[moment] = float(mean)
        self.daily = daily_kwh(hourly, time_zones.require_zone(self.shadow.tz), now)

    def forecast_delta(self, now: datetime) -> dict[datetime, float]:
        """The windows' energy moved into them while control runs (`water_heater.forecast_delta`)."""
        if self.state != STATE_RUNNING:
            return {}
        return forecast_delta(self.rules.kept.windows, now, time_zones.require_zone(self.shadow.tz))

    # ---- helpers and what is shown

    def _day(self, now: datetime) -> str:
        return now.astimezone(time_zones.require_zone(self.shadow.tz)).date().isoformat()

    def _log(self, now: datetime, what: str, **extra: Any) -> None:
        self.log.append({"at": now.isoformat(), "what": what, **extra})

    def mode(self, config: HeatConfig) -> str:
        heater = config.water_heater
        return mode_of(self.metered, heater is not None and heater.tank_sensor is not None)

    def not_full(self) -> bool:
        """Control stopped for want of full heat (the note), while the opt-in is on."""
        config = self.shadow.config()
        return config.water_heater is not None and config.water_heater.control and self.rules.kept.stopped

    def status(self, config: HeatConfig | None = None) -> dict[str, Any] | None:
        """The card's `water_heater` block (see `heat/view.py`); `None` without a switch chosen."""
        config = config or self.shadow.config()
        heater = config.water_heater
        if heater is None:
            return None
        state = self.hass.states.get(heater.entity_id)
        now = dt_util.utcnow()
        live = heater.control and self.state in (STATE_RUNNING, STATE_VERIFYING)
        return {
            "entity_id": heater.entity_id,
            "name": heater.entity_id if state is None else state.name,
            "on": self._read(heater.entity_id),
            "metered": self.metered,
            "meter_waiting": self.meter_waiting,
            "mode": self.mode(config),
            "kw": None if self.kw is None else round(self.kw, 2),
            "state": self.state if heater.control else STATE_OFF,
            "reason": self.reason,
            "check": None if self.check is None or self.check.get("entity") != heater.entity_id else self.check.get("result"),
            "last_full": _iso(self.rules.kept.last_full),
            "until": None if self.want is None or self.want.until is None or not live else self.want.until.isoformat(),
            "windows": [
                {"start": window.start.isoformat(), "end": window.end.isoformat(), "reason": window.reason}
                for window in self.rules.kept.windows
                if window.end > now
            ],
            "live": live,
            "automation": None
            if self.automation is None or self.reason != WAIT_AUTOMATION
            else {"entity_id": self.automation.entity_id, "name": self.automation.name},
            "paused_until": _iso(self.paused_until),
        }

    def diagnostics(self) -> dict[str, Any]:
        config = self.shadow.config()
        mode = self.mode(config)
        size = sizes(mode, self.daily, self.kw)
        return {
            "kept": self.stored(),
            "mode": mode,
            "power_sensor": self.power_sensor,
            "meter_waiting": self.meter_waiting,
            "kw": self.kw,
            "need_kwh": None if mode == MODE_UNMETERED else (None if size.night_kwh is None else round((size.night_kwh or 0) + (size.day_kwh or 0), 3)),
            "daily_kwh": [round(kwh, 3) for kwh in self.daily],
            "sizes": {"night_hours": size.night_hours, "day_hours": size.day_hours, "night_end": size.night_end, "hard_night": size.hard_night},
            "state": self.state,
            "reason": self.reason,
            "want": None if self.want is None else {"on": self.want.on, "reason": self.want.reason, "until": _iso(self.want.until)},
            "hard_rule": None if self.want is None or self.want.reason in (WANT_OFF, WINDOW_CHEAP) else self.want.reason,
            "pending": None if self.pending is None else {"on": self.pending[0], "at": self.pending[1].isoformat()},
            "trial": self.trial,
            "log": list(self.log),
        }
