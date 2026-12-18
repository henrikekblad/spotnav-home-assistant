"""Which car was plugged in: one of the household's, or a guest car.

Runs when the mode (`identify_mode`) is not `off` and the charger reports a plug-in (a charger that cannot say
whether a car is connected never starts it). With two or more vehicles in the charger's vehicle list
(`AutoSettings.vehicle_ids`, every detected vehicle by default) it finds which; with one (**a one-car charger**) it
only looks whether that car is ruled out by its own strong - evidence (below), and asks "<car> or Guest car?" only
then (a car that says nothing is no question). Always ask is the automatic mode there.

**Evidence** (`judge`), read only from what Home Assistant already holds: identification re-reads the cars' plug
and tracker entities with `homeassistant.update_entity` at the plug-in and at the ask deadline, at most once a
minute per car (the refresh limiter `vehicle_refresh.py` keeps), and wakes no car that did not opt in.

**The fresh read** (`_read_afresh`, `vehicle_wake.async_fresh_read`): an integration that polls seldom answers that
re-read from what it has, so the plug sensor of the car just plugged in is minutes old. Where the integration has a
read of its own (`vehicle_wake.FRESH_READ_METHODS`), it is asked once per car at a plug-in the charger itself
reported (not one seen at a restart, nor one made up for an unplug the charger never reported), in the automatic
mode with two or more cars and nothing decided yet. That read wakes a sleeping car, so it goes under the car's
"Wake the car for a reading": a car that opted in is asked; one that did not, only while its asleep sensor reads
awake from a change seen since Home Assistant started. What the car then reports is evidence like any other.

* strong +: the car's own plug sensor went on from five minutes before the plug-in;
* weak +: it is on but went on earlier, or the tracker says home (a weak + only orders the question's buttons: it
  never decides, excludes, or holds the camera back);
* strong -: the car's plug sensor went to "not plugged" around or after the plug-in (one that only says it again
  says nothing: a cloud cache is re-written on every poll, and one that has said "off" since before the plug-in
  neither excludes nor supports the car), a position away from home reported after the plug-in
  or at most two minutes before it and not the echo of any of SpotNav's own re-reads at this plug-in (an older one
  may be the drive home; a slow cloud's echo stays an echo after a later re-read), or the car identified at another
  SpotNav charger that is connected (a car just decided there counts at once).

**Automatic** (`decide`): exactly one strong + is the car; else the only one not excluded is; two strong +
is a conflict and asks at once; otherwise it asks after `ASK_AFTER_S`, once the re-read made then has answered
(`REREAD_WAIT_S` at most; at once when the limiter skipped it), and keeps listening until
`LISTEN_FOR_S` after the plug-in, switching on decisive evidence unless a person answered. At most one
automatic decision per plug-in, but for a correction: a car decided by position (the others away) or by the camera is
corrected until `LISTEN_FOR_S` by a car's own report (`_correct`): another car's own plug sensor going on switches to
it, recorded as a correction, and the decided car reporting itself unplugged (or, after a position, away) with no
other car decided brings the question back. A position never overrides the camera's sure answer. A person's answer ends this.

**A fact beats a choice** (`chosen_car_out`, `_chosen_out`), at a charger whose profile says it can miss a plug moved
between two of its reports (`PlatformProfile.plug_moves_unreported`): a charger that reports seldom does not always say that
its plug went from one car to another (a zappi asked once a minute; `missed_unplug.py` reads it from the session
register, which says nothing while it is at zero). The car does: while the charger keeps the same plug-in, the car
that was chosen by anything but a person reporting its own plug out, in a change seen after it was chosen, cannot be
the car at the charger. The cars are then read once (the fresh read as at a plug-in, and the re-read), and
`OUT_HOLDS_S` later it is looked at again: a plug sensor that is back on by then was a blip and changes nothing.
Still out, the one other car whose plug sensor changed to "in" at this plug-in (so also after that out) is switched
to, recorded as a correction. An "in" that is only written again does not count: the fresh read writes the other
cars' states again, and a car plugged in somewhere else would read as here. With no such car, or two, the plug-in is
undecided again with the car that said out ruled out, and the question is asked after `ASK_AFTER_S`, also with two
cars: from then on only a plug sensor that changes to "in" decides without a person, never the one car left
(a choice made on evidence is not overruled by a car with none). Only the chosen car's own out starts this: another
car saying "in" alone starts nothing. From the moment the out is seen the chosen car is no longer confirmed
(`confirms`), so nothing is asked of it while the out is looked at; a blip brings that back. In the automatic mode
with two or more cars, for as long as the plug-in lasts, and never against a person's answer or choice.

**The camera** (optional, `camera_rule.py`, `camera_identification.py`): while nothing has decided and two or
more cars are left (one at a one-car charger), the charger's camera is asked once (one retry after an error) before
the question. Its answer decides alone only at high confidence, each car left with a reference picture and no other
car's own plug sensor just gone on: by day between cars that differ in colour, at night for a car with a night
reference picture (`camera_rule.camera_reason`); otherwise it puts the car it names first among the question's
buttons. Its answer "none of these
cars" (`camera_rule.ANSWER_OTHER`) never decides a guest: it puts "Guest car" first, and at high confidence it
counts as the cars with a reference picture ruled out (so a one-car charger asks). A query that takes longer than
`camera_rule.QUERY_TIMEOUT_S` is ignored. **Always ask** asks at the plug-in, the buttons ordered by evidence, and
never switches by itself. **Off** does nothing.

**The question** goes to the charger's notification phones (event `vehicle_identify`) with the cars and "Guest car"
(`buttons`, at most three: with one or two cars each car and "Guest car"; with more, the likeliest car, "Guest car"
and "Open SpotNav"); "Guest car" goes first when every car is ruled out or the camera saw none of them. The action
ids carry an unguessable nonce, and the first valid answer wins. A choice in the card or the app is an answer, and so is a person
changing the vehicle in the settings meanwhile. A person changing it in the settings while a car is plugged in and
nothing is being identified (identification off, a decision kept across a restart) is that plug-in's decision too
(`manual`), whatever was decided before. Once answered or decided the question is replaced on every
phone; unplugging for longer than `UNPLUG_DEBOUNCE_S` clears it (a shorter unplug is the same plug-in, so what
was decided or answered holds). Nobody answering, or the question dismissed, keeps the current car.

**The history** (`diagnostics()["history"]`): the last `HISTORY_SIZE` plug-ins, kept in memory and stored with
what was decided, for field reports: when, the candidates, each car's evidence, the camera (its answer, how sure,
whether it was used, how long it took, its error, the AI Task entity and its model, and why it did or did not decide
alone), a plug-in where nothing was identified and why (`skipped`), the question (when, to how many phones), the
answer, the car and how it was decided (`assumed` says why the current car was kept: `swiped`, `unanswered`,
`unplugged`), and later corrections. Ids and states only: no name, no picture, a position only home or away.

A switch is a normal settings write (`AutoSettings.with_target_vehicle`: the car's own target),
so the plan recalculates as after any other write. Nothing here starts, stops or owns a charge.
`method` is how the car was decided, for the session record (`METHODS`).

**A guest car** (`guest.py`) is only ever a person's answer (`GUEST_VEHICLE_ID`): the switch to it is the settings
write `guest.with_guest` (the guest amount by kWh, no vehicle), and what the settings were before is kept with the
plug-in's record, so a restart while it is plugged in keeps the guest. The unplug (after `UNPLUG_DEBOUNCE_S`), a new
plug-in, or a person choosing a household car brings them back (`guest.restored`). The amount changed during a guest
plan is remembered for the next guest.
"""

from __future__ import annotations

import asyncio
import copy
import hmac
import logging
import secrets
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from homeassistant.core import callback, CALLBACK_TYPE, Event, HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, GUEST_VEHICLE_ID
from ..execution.charger_profiles import profile_for
from ..notifications.messages import identify_text
from ..notifications.phone_store import phone_store
from ..planning.auto_settings import AutoSettings, AutoSettingsError, AutoSettingsStore, IDENTIFY_ASK, IDENTIFY_OFF
from ..runtime import entry_task
from ..texts import language_of
from .camera_rule import (
    ANSWER_OTHER,
    camera_reason,
    camera_verdict,
    CONFIDENCE_HIGH,
    may_query,
    QUERY_TIMEOUT_S,
    REASON_NONE_OF_THESE,
    Signature,
)
from .guest import async_set_guest_amount, guest_amount_kwh, GuestPrevious, is_guest, restored, valid_amount, with_guest
from .identification_changes import SourceChanges
from .identification_sources import (
    identification_sources,
    is_charging_state_source,
    location_reading,
    plug_reading,
    source_plug_reading,
)
from . import vehicle_properties
from .vehicle_discovery import resolve_target_vehicle
from .vehicle_refresh import limiter_for, REFRESH_SERVICE, REFRESH_SERVICE_DOMAIN
from .vehicle_wake import async_fresh_read, fresh_read_target, OCCASION_PLUG_IN, OCCASION_PLUG_OUT

_LOGGER = logging.getLogger(__name__)

#: Ask after this long without a decision (automatic mode).
ASK_AFTER_S: Final = 180.0
#: Keep listening for decisive evidence this long after the plug-in.
LISTEN_FOR_S: Final = 1800.0
#: An unanswered question is retired this long after the plug-in, if the car is still plugged in.
QUESTION_FOR_S: Final = 12 * 3600.0
#: A plug sensor that went on this long before the plug-in still counts as this plug-in.
PLUG_WINDOW_BEFORE_S: Final = 300.0
#: A position written this soon after SpotNav asked Home Assistant to re-read the car is the echo of that re-read
#: (a cloud cache written again), not a report from the car.
REFRESH_ECHO_S: Final = 120.0
#: The ask deadline decides once its re-read has answered, or failed, but waits no longer than this for it.
REREAD_WAIT_S: Final = 15.0
#: A position reported this long before the plug-in, or after it, is fresh. An older one may be the car's last
#: report on its way home (a cloud poll every half hour), so it excludes nothing and the question is asked.
POSITION_MARGIN_BEFORE_S: Final = 120.0
#: An unplug shorter than this is the same plug-in (a reseated cable, a flapping connector): what was decided,
#: or answered by a person, holds, and it still counts toward the one automatic switch.
UNPLUG_DEBOUNCE_S: Final = 120.0
#: A plug-in this close before the debounce's end counts as past it: a charger that reports once a minute puts an
#: unplug and the plug-in after it on its own grid, so one that lasted two reports reads a few milliseconds short
#: of 120 s (119.997 s was seen, for a plug that was out for about three minutes).
UNPLUG_DEBOUNCE_TOLERANCE_S: Final = 5.0
#: A person's answer that meets a revision conflict is written again this many times: it is the newest intent.
ANSWER_RETRIES: Final = 3
#: Looked at again this often while listening: a poll that rewrites an unchanged value fires no state change.
REEVALUATE_S: Final = 60.0
#: A person who chose the car this soon before the plug-in has answered already.
RECENT_CHOICE_S: Final = 600.0
#: The chosen car's plug sensor that said "out" must still say so this long after the cars were read for it: a
#: plug sensor was seen to blip off and on again within seconds on a car that stayed plugged in.
OUT_HOLDS_S: Final = 60.0
STRONG: Final = "strong"
WEAK: Final = "weak"

METHOD_MANUAL: Final = "manual"
METHOD_ANSWERED: Final = "answered"
METHOD_PLUG_SENSOR: Final = "plug_sensor"
METHOD_LOCATION: Final = "location"
#: A strong negative of its own (`Evidence.negative`): the car is identified at another SpotNav charger that is
#: connected. A hard fact, unlike a position: it corrects even a sure camera (`_correct`). A car decided because the
#: others are elsewhere is recorded as decided by `METHOD_LOCATION`.
NEGATIVE_ELSEWHERE: Final = "elsewhere"
#: The negatives that are facts of this plug-in, never a position that may be wrong.
_HARD_NEGATIVES: Final = frozenset({METHOD_PLUG_SENSOR, NEGATIVE_ELSEWHERE})
METHOD_ONLY_CANDIDATE: Final = "only_candidate"
#: Nobody answered and nothing decided it: the car that was already chosen is assumed.
METHOD_ASSUMED: Final = "assumed"
#: The charger's camera recognised the car (high confidence, among cars that differ in colour).
METHOD_CAMERA: Final = "camera"
METHODS: Final = (
    METHOD_MANUAL, METHOD_ANSWERED, METHOD_PLUG_SENSOR, METHOD_LOCATION, METHOD_ONLY_CANDIDATE, METHOD_ASSUMED,
    METHOD_CAMERA,
)
#: Automatic decisions a car's own report still corrects while the plug-in is listened to (`_correct`).
_CORRECTED: Final = (METHOD_LOCATION, METHOD_CAMERA)
#: Decisions no person made: the car's own report that its plug went out overrules them for as long as the plug-in
#: lasts (`chosen_car_out`). Not a one-car charger's only candidate: it has no other car to be.
_AUTOMATIC: Final = (METHOD_PLUG_SENSOR, METHOD_LOCATION, METHOD_CAMERA, METHOD_ASSUMED)
#: What the chosen car's own "out" asks for (`chosen_car_out`): the cars read once, a switch to the car that says it
#: is plugged in, or the plug-in undecided again.
OUT_READ: Final = "read"
OUT_SWITCH: Final = "switch"
OUT_REOPEN: Final = "reopen"
#: Methods that say which car it is, so another charger may exclude it.
_CONFIRMING: Final = (
    METHOD_MANUAL, METHOD_ANSWERED, METHOD_PLUG_SENSOR, METHOD_LOCATION, METHOD_ONLY_CANDIDATE, METHOD_CAMERA,
)

STATE_WAITING: Final = "waiting"
STATE_ASKING: Final = "asking"
STATE_DECIDED: Final = "decided"

#: Android shows at most this many buttons.
MAX_BUTTONS: Final = 3
ACTION_PREFIX: Final = "SPOTNAV_ID_"
EVENT_ACTION: Final = "mobile_app_notification_action"
EVENT_CLEARED: Final = "mobile_app_notification_cleared"
#: Why a person's choice cannot be taken (`answer_refusal`).
REFUSED_NOT_PLUGGED_IN: Final = "not_plugged_in"
REFUSED_NOT_HERE: Final = "not_here"
#: How many plug-ins the history keeps.
HISTORY_SIZE: Final = 10
#: What started a history entry: a plug-in, a plug-in seen at a restart, another car after a short unplug, or a
#: person's correction where nothing was being identified.
TRIGGER_PLUG_IN: Final = "plug_in"
TRIGGER_RESTART: Final = "restart"
TRIGGER_REPLUG: Final = "replug"
TRIGGER_CORRECTION: Final = "correction"
#: Why a plug-in identified nothing (`skipped`).
SKIPPED_OFF: Final = "off"
SKIPPED_ONLY_CANDIDATE: Final = "only_candidate"
SKIPPED_RECENT_CHOICE: Final = "recent_choice"
#: Why the current car was kept with nothing deciding (`assumed`).
ASSUMED_SWIPED: Final = "swiped"
ASSUMED_UNANSWERED: Final = "unanswered"
ASSUMED_UNPLUGGED: Final = "unplugged"
#: A camera answer that came after a person answered or the cars decided (`camera_reason`).
CAMERA_LATE: Final = "late"
#: How a person's answer came (`answered_by` in the history): a phone's button, or a choice in the card or the app.
ANSWERED_BY_NOTIFICATION: Final = "notification"
ANSWERED_BY_CHOICE: Final = "choice"
_STORE_VERSION: Final = 1
_STORE_KEY_PREFIX: Final = f"{DOMAIN}.identification"


# --------------------------------------------------------------------------- the judgement (pure)


@dataclass(frozen=True, slots=True)
class Candidate:
    """What Home Assistant holds about one candidate car now, and when its entities really changed or reported
    (`identification_changes`: a state written at Home Assistant's start, or re-created, is no report)."""

    vehicle_id: str
    plug: State | None = None
    location: State | None = None
    #: When the plug entity changed to what it says now (`None`: no change seen).
    plug_changed: datetime | None = None
    #: When the position changed to what it says now, and when it was last reported (`None`: not seen).
    location_changed: datetime | None = None
    location_reported: datetime | None = None
    #: The car is identified at another SpotNav charger that is connected.
    elsewhere: bool = False
    #: Every time SpotNav asked Home Assistant to re-read this car's entities at this plug-in (`REFRESH_ECHO_S`).
    refreshed_at: tuple[datetime, ...] = ()
    #: The plug entity is a charging-state enum, read by its own rule (`plug_reading`).
    plug_charging_state: bool = False


@dataclass(frozen=True, slots=True)
class Evidence:
    """One car's evidence: `positive` (`strong`, `weak` or `None`) and the method of a strong negative
    (`METHOD_PLUG_SENSOR`, `METHOD_LOCATION`, or `NEGATIVE_ELSEWHERE`)."""

    vehicle_id: str
    positive: str | None
    negative: str | None


def _fresh(candidate: Candidate, t0: datetime) -> bool:
    """The position was reported after the plug-in, or just before it (never a report from the drive home), and
    not as the echo of one of SpotNav's own re-reads: a cloud cache written again is reported without the car saying
    anything. Any re-read counts, not only the last: a slow cloud's echo stays an echo after a later re-read."""
    reported, changed = candidate.location_reported, candidate.location_changed
    if reported is None or reported < t0 - timedelta(seconds=POSITION_MARGIN_BEFORE_S):
        return False
    echo = any(at <= reported <= at + timedelta(seconds=REFRESH_ECHO_S) for at in candidate.refreshed_at)
    return not echo or (changed is not None and changed >= t0 - timedelta(seconds=POSITION_MARGIN_BEFORE_S))


def judge(candidate: Candidate, t0: datetime, now: datetime) -> Evidence:
    """One car's evidence at `now` for a plug-in at `t0`."""
    positive: str | None = None
    negative: str | None = NEGATIVE_ELSEWHERE if candidate.elsewhere else None
    plug = candidate.plug
    reading = plug_reading(plug, charging_state=candidate.plug_charging_state)
    changed = candidate.plug_changed
    if plug is not None and reading is True:
        recent = changed is not None and changed >= t0 - timedelta(seconds=PLUG_WINDOW_BEFORE_S)
        positive = STRONG if recent else WEAK
    elif plug is not None and reading is False and negative is None:
        # Only a car that went unplugged around or after the plug-in is not here. An "unplugged" that is only
        # written again says nothing: a cloud integration re-writes its cache (Kia's says "unplugged" for hours
        # after the car was plugged in), on its own poll or on SpotNav's re-read, and `last_reported` moves. Nor
        # does one written anew at Home Assistant's start, or re-created: only a change seen happen counts.
        if changed is not None and changed >= t0 - timedelta(seconds=POSITION_MARGIN_BEFORE_S):
            negative = METHOD_PLUG_SENSOR
    location = candidate.location
    at_home = location_reading(location)
    if location is not None and at_home is False and _fresh(candidate, t0):
        negative = negative or METHOD_LOCATION
    elif at_home is True and positive is None:
        positive = WEAK
    return Evidence(candidate.vehicle_id, positive, negative)


def decide(evidence: Sequence[Evidence]) -> tuple[str | None, str | None, bool]:
    """(the car, how it was told, whether two cars both say they are plugged in)."""
    remaining = [item for item in evidence if item.negative is None]
    strong = [item for item in remaining if item.positive == STRONG]
    if len(strong) == 1:
        return strong[0].vehicle_id, METHOD_PLUG_SENSOR, False
    if len(strong) > 1:
        return None, None, True
    if len(remaining) == 1 and len(evidence) > 1:
        excluded = {item.negative for item in evidence if item.negative is not None}
        method = METHOD_PLUG_SENSOR if excluded == {METHOD_PLUG_SENSOR} else METHOD_LOCATION
        return remaining[0].vehicle_id, method, False
    return None, None, False


def out_counts(
    *, automatic: bool, method: str | None, decided_at: datetime | None, out_at: datetime | None
) -> bool:
    """Whether the chosen car's own report that its plug went out counts against it (pure): from the moment it does
    the car is not confirmed to be the one at the charger (`VehicleIdentifier.confirms`), and `chosen_car_out` says
    what follows.

    * `automatic`: the automatic mode at a charger with two or more cars, a car still connected.
    * `method`: how the car was chosen. A person's answer or choice is never overruled (`_AUTOMATIC`).
    * `out_at`: when the chosen car's plug sensor went to "out", as seen happen; `None` while it says anything else,
      or says "out" from no change seen (an "out" that is only written again is no out). Only an out from
      `decided_at` on counts: an older one was known when the car was chosen (a question swiped away, or one nobody
      answered, keeps a car that had said out).
    """
    return automatic and method in _AUTOMATIC and decided_at is not None and out_at is not None and out_at >= decided_at


def chosen_car_out(
    *,
    automatic: bool,
    method: str | None,
    decided_at: datetime | None,
    out_at: datetime | None,
    read_for: datetime | None,
    read_at: datetime | None,
    now: datetime,
    others: Sequence[Evidence],
) -> tuple[str | None, str | None]:
    """What the chosen car's own report that its plug went out asks for at `now`: (`OUT_READ`, `OUT_SWITCH`,
    `OUT_REOPEN` or `None` for nothing, the car to switch to). Pure.

    * `automatic`, `method`, `decided_at`, `out_at`: whether there is an out that counts (`out_counts`).
    * First the cars are read, once for that out (`read_for`, at `read_at`). Nothing more until `OUT_HOLDS_S` after
      that read: a blip is back "in" by then, `out_at` is `None`, and nothing was switched or asked.
    * `others`: each other car's evidence at this plug-in (`judge`). One that is not ruled out and whose plug sensor
      changed to "in" at this plug-in (a strong +; a change after that out is one too) is the car: `OUT_SWITCH`. An
      "in" from before the plug-in, however often it is written again (a weak +), is not: the fresh read writes the
      other cars' states again, and a car plugged in somewhere else would read as here. None, or two: `OUT_REOPEN`.
    """
    if not out_counts(automatic=automatic, method=method, decided_at=decided_at, out_at=out_at):
        return None, None
    if read_for != out_at or read_at is None:
        return OUT_READ, None
    if now < read_at + timedelta(seconds=OUT_HOLDS_S):
        return None, None
    plugged = [item.vehicle_id for item in others if item.negative is None and item.positive == STRONG]
    return (OUT_SWITCH, plugged[0]) if len(plugged) == 1 else (OUT_REOPEN, None)


def unplug_outlasted_debounce(unplugged_for_s: float) -> bool:
    """Whether a car plugged in `unplugged_for_s` after the unplug comes after the debounce, so it is a new plug-in:
    `UNPLUG_DEBOUNCE_S`, less the jitter of a charger's reports (`UNPLUG_DEBOUNCE_TOLERANCE_S`)."""
    return unplugged_for_s >= UNPLUG_DEBOUNCE_S - UNPLUG_DEBOUNCE_TOLERANCE_S


def ordered(evidence: Sequence[Evidence], current: str | None, camera: str | None = None) -> list[str]:
    """The cars, likeliest first: by evidence (the car the camera names after a car whose own plug sensor says
    it was plugged in, before every other), then the current car, then as given."""

    def rank(pair: tuple[int, Evidence]) -> tuple[float, int, int]:
        index, item = pair
        kind: float
        if item.negative is not None:
            kind = 3
        elif item.vehicle_id == camera and item.positive != STRONG:
            kind = 0.5
        else:
            kind = {STRONG: 0, WEAK: 1}.get(item.positive or "", 2)
        return kind, 0 if item.vehicle_id == current else 1, index

    return [item.vehicle_id for _, item in sorted(enumerate(evidence), key=rank)]


def buttons(cars: Sequence[str], *, guest_first: bool = False) -> tuple[list[str], bool]:
    """The answers that get a button (the cars, likeliest first, and `GUEST_VEHICLE_ID`), and whether an "Open
    SpotNav" button is added (Android shows three): with one or two cars every car and "Guest car"; with more, the
    likeliest car, "Guest car" and "Open SpotNav". `guest_first`: every car is ruled out, or the camera saw none of
    them."""
    shown = list(cars) if len(cars) < MAX_BUTTONS else list(cars[: MAX_BUTTONS - 2])
    answers = [GUEST_VEHICLE_ID, *shown] if guest_first else [*shown, GUEST_VEHICLE_ID]
    return answers, len(cars) >= MAX_BUTTONS


def _evidence_record(candidate: Candidate, evidence: Evidence) -> dict[str, Any]:
    """One car's entities and what they said: the plug (state, when it changed and was last written), the position
    (home or away only), and the verdict: `plugged_in`, `likely`, `not_plugged_in`, `away`, `elsewhere` or `None`."""
    plug, location = candidate.plug, candidate.location
    if candidate.elsewhere:
        verdict: str | None = "elsewhere"
    elif evidence.negative == METHOD_PLUG_SENSOR:
        verdict = "not_plugged_in"
    elif evidence.negative == METHOD_LOCATION:
        verdict = "away"
    elif evidence.positive == STRONG:
        verdict = "plugged_in"
    elif evidence.positive == WEAK:
        verdict = "likely"
    else:
        verdict = None
    return {
        "vehicle_id": candidate.vehicle_id,
        "plug": None if plug is None else {
            "entity_id": plug.entity_id,
            "state": plug.state,
            "changed": plug.last_changed.isoformat(),
            "reported": plug.last_reported.isoformat(),
        },
        "location": None if location is None else {
            "entity_id": location.entity_id,
            "home": location_reading(location),
            "reported": location.last_reported.isoformat(),
        },
        "verdict": verdict,
    }


# --------------------------------------------------------------------------- the runtime


@dataclass(slots=True)
class _Session:
    """One plug-in's identification."""

    t0: datetime
    mode: str
    cars: tuple[str, ...]
    names: dict[str, str]
    order: list[str]
    likely: frozenset[str] = frozenset()
    state: str = STATE_WAITING
    listening: bool = True
    nonce: str | None = None
    shown: tuple[str, ...] = ()
    phones: tuple[str, ...] = ()
    unsubscribe: list[CALLBACK_TYPE] = field(default_factory=list)
    #: When the car was unplugged, while the debounce runs.
    unplugged_at: datetime | None = None
    #: For an unplug the charger never reported, told when its plug was already in another car
    #: (`ChargingController.missed_unplug_not_before`): the earliest it can have been, from which the replug after it
    #: looks at what the cars reported. `None` for an unplug the charger reported.
    unplug_not_before: datetime | None = None
    #: After a replug within the debounce: what is new since the unplug (`recheck_from`) is looked for until
    #: `recheck_until`; the replug's instant is `replugged_at`.
    recheck_from: datetime | None = None
    recheck_until: datetime | None = None
    replugged_at: datetime | None = None
    #: Whether that replug was the charger's own report (not made up for an unplug it never reported), so the cars
    #: may be read afresh if another car turns out to be here (`_read_afresh`).
    replug_reported: bool = True
    #: When the car that stands was decided, by the evidence, a person, or nobody answering (`chosen_car_out`).
    decided_at: datetime | None = None
    #: The chosen car's "out" the cars were read for (when its plug sensor went out), and when they were read.
    out_read_for: datetime | None = None
    out_read_at: datetime | None = None
    #: The plug-in was undecided again after the chosen car said out with no other car's plug sensor changed to
    #: "in" (`OUT_REOPEN`): from then on only such a change decides without a person, never the one car left.
    reopened: bool = False
    #: Each car's entities and what they said at the last evaluation (`_evidence_record`).
    evidence: list[dict[str, Any]] = field(default_factory=list)
    #: The camera's queries at this plug-in, whether the last one failed with an error, the one running, the car
    #: its answer puts first, and its evidence entry (`{"camera": {entity_id, answer, confidence, used}}`).
    camera_attempts: int = 0
    camera_failed: bool = False
    camera_task: asyncio.Task[None] | None = None
    camera_pick: str | None = None
    camera_record: dict[str, Any] | None = None
    #: This plug-in's entry in the history (`VehicleIdentifier._history`).
    entry: dict[str, Any] | None = None
    #: A one-car charger: it asks only when its car is ruled out (`ruled_out`), and never switches by itself.
    single: bool = False
    ruled_out: bool = False
    #: The camera saw none of the cars (`camera_rule.ANSWER_OTHER`): "Guest car" goes first; at high confidence the
    #: cars it had a reference picture of are ruled out (`camera_excludes`).
    camera_other: bool = False
    camera_excludes: frozenset[str] = frozenset()
    #: "Guest car" goes first among the buttons.
    guest_first: bool = False

    def all_evidence(self) -> list[dict[str, Any]]:
        return [*self.evidence, *([] if self.camera_record is None else [{"camera": self.camera_record}])]


class VehicleIdentifier:
    """One charger's vehicle identification (see the module docstring)."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        *,
        controller: Any,
        store: AutoSettingsStore,
        notifier: Any = None,
        camera: Any = None,
    ) -> None:
        self._hass = hass
        #: The charger's camera (`camera_identification.CameraIdentification`), `None` without one.
        self._camera = camera
        self._entry_id = entry_id
        self._controller = controller
        self._store = store
        self._notifier = notifier
        self._preview: Any = None
        self._connected: bool | None = None
        self._session: _Session | None = None
        self._method: str | None = None
        self._expected_vehicle: str | None = None
        self._manual_at: datetime | None = None
        self._unsubscribe: list[CALLBACK_TYPE] = []
        # The car last decided (by the evidence or a person), and the switches still being written: until they
        # land, that car is the one this charger has, for its own decisions and for the other chargers'.
        self._wanted: str | None = None
        self._switches = 0
        self._switch_lock = asyncio.Lock()
        self._unplug_cancel: CALLBACK_TYPE | None = None
        # When SpotNav asked Home Assistant to re-read each car at this plug-in (each one's echo is no report).
        self._refreshed_at: dict[str, list[datetime]] = {}
        # When the candidate cars' plug and position entities really changed or reported, seen live: a state
        # written at Home Assistant's start, or re-created, is no report (`identification_changes`).
        self._changes = SourceChanges(hass)
        # What was decided at this plug-in, kept across a restart (`_STORE_KEY_PREFIX`): a restart with the car
        # still plugged in is no new plug-in, and a decided car is not asked about again.
        self._memory: Store[dict[str, Any]] = Store(hass, _STORE_VERSION, f"{_STORE_KEY_PREFIX}.{entry_id}")
        self._remembered: dict[str, Any] | None = None
        self._memory_lock = asyncio.Lock()
        # What is stored: the plug-in's decision (`None`: nothing to keep) and the history of the last plug-ins.
        self._kept: str | None = None
        self._history: list[dict[str, Any]] = []
        # The history entry of the plug-in in progress (also one where nothing was identified), `None` between.
        self._entry: dict[str, Any] | None = None
        # While a guest car is planned for: the settings it found (`guest.GuestPrevious`), kept with the decision so
        # a restart keeps the guest; `_guest` says one is planned for (its previous settings may be lost).
        self._guest = False
        self._guest_previous: GuestPrevious | None = None
        # The writes that bring the settings back after a guest, one at a time.
        self._guest_lock = asyncio.Lock()

    async def async_load(self) -> None:
        """Read what was decided at the plug-in in progress before a restart, if anything, and the history."""
        raw = await self._memory.async_load()
        self._remembered = raw if isinstance(raw, dict) and raw.get("method") in METHODS else None
        self._kept = None if self._remembered is None else self._remembered["method"]
        guest = raw.get("guest") if isinstance(raw, dict) else None
        self._guest = isinstance(guest, dict)
        self._guest_previous = GuestPrevious.from_stored(guest.get("previous")) if isinstance(guest, dict) else None
        history = raw.get("history") if isinstance(raw, dict) else None
        self._history = [item for item in history if isinstance(item, dict)][-HISTORY_SIZE:] if isinstance(history, list) else []

    @staticmethod
    async def async_remove_stored(hass: HomeAssistant, entry_id: str) -> None:
        """The charger is gone for good: forget what was decided at it."""
        await Store(hass, _STORE_VERSION, f"{_STORE_KEY_PREFIX}.{entry_id}").async_remove()

    def _remember(self, method: str | None) -> None:
        """Keep (or, with `None`, forget) what was decided at this plug-in, in the order it was decided."""
        self._kept = method
        self._save()

    def _save(self) -> None:
        """Store the decision and the history as they are now; the writes land in the order they were made."""
        data: dict[str, Any] = {"method": self._kept, "history": copy.deepcopy(self._history)}
        if self._guest:
            # Additive: written only while a guest car is planned for.
            data["guest"] = {"previous": None if self._guest_previous is None else self._guest_previous.as_dict()}
        self._hass.async_create_task(self._async_save(data), eager_start=True)

    async def _async_save(self, data: dict[str, Any]) -> None:
        async with self._memory_lock:
            try:
                await self._memory.async_save(data)
            except Exception as err:  # noqa: BLE001 - losing it costs one question after a restart
                _LOGGER.debug("SpotNav could not keep the identification decision: %s", type(err).__name__)

    # ------------------------------------------------------------------ the history

    def _open_entry(
        self, now: datetime, trigger: str, mode: str, cars: Sequence[str], *, skipped: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Start the history entry of a plug-in (the oldest beyond `HISTORY_SIZE` goes)."""
        entry: dict[str, Any] = {
            "plugged_in_at": now.isoformat(),
            "trigger": trigger,
            "mode": mode,
            "candidates": list(cars),
            "evidence": [],
            "camera": None,
            "skipped": skipped,
            "question": None,
            "answered_at": None,
            "vehicle_id": None,
            "method": None,
            "decided_at": None,
            "assumed": None,
            "answered_by": None,
            "corrections": [],
        }
        if skipped is not None:
            entry["vehicle_id"] = self._current_vehicle()
            entry["method"] = None if skipped["reason"] == SKIPPED_OFF else self._method
            entry["decided_at"] = now.isoformat()
        self._history.append(entry)
        del self._history[:-HISTORY_SIZE]
        self._entry = entry
        self._save()
        return entry

    def _record_decision(
        self,
        entry: dict[str, Any] | None,
        car: str | None,
        method: str,
        *,
        assumed: str | None = None,
        answered_by: str | None = None,
    ) -> None:
        """The car a plug-in was decided as (a guest car is `GUEST_VEHICLE_ID`), or, once it was, a later correction;
        `answered_by` says how a person's answer came."""
        if entry is None:
            return
        now = dt_util.utcnow().isoformat()
        if entry["decided_at"] is not None:
            if assumed is None:
                correction: dict[str, Any] = {"at": now, "vehicle_id": car, "method": method}
                if answered_by is not None:
                    correction["answered_by"] = answered_by
                entry["corrections"].append(correction)
                self._save()
            return
        entry.update(vehicle_id=car, method=method, decided_at=now, assumed=assumed)
        if method in (METHOD_ANSWERED, METHOD_MANUAL):
            entry["answered_at"] = now
            entry["answered_by"] = answered_by
        self._save()

    # ------------------------------------------------------------------ lifecycle

    @callback
    def async_start(self, preview: Any = None) -> None:
        """Take the baseline (loading is not a plug-in) and start watching."""
        self._preview = preview
        self._connected = self._controller.adapter.vehicle_connected()
        self._expected_vehicle = self._settings().target.vehicle_id
        remembered, self._remembered = self._remembered, None
        self._unsubscribe.append(self._controller.add_listener(self._observe))
        # A person's choice of the car is seen when it is written, so "just before the plug-in" is measured
        # from then (a snapshot listener may not hear of it until the plug-in itself).
        self._unsubscribe.append(self._store.add_write_listener(self._on_settings_written))
        if preview is not None:
            self._unsubscribe.append(preview.add_listener(self._on_snapshot))
        self._unsubscribe.append(self._hass.bus.async_listen(EVENT_ACTION, self._on_action))
        self._unsubscribe.append(self._hass.bus.async_listen(EVENT_CLEARED, self._on_cleared))
        # The cars' entities are watched from now on; a car or an entity found later is watched within a minute.
        self._watch()
        self._unsubscribe.append(self._changes.stop)
        self._unsubscribe.append(
            async_track_time_interval(self._hass, self._on_watch_tick, timedelta(seconds=REEVALUATE_S))
        )
        if self._connected is True:
            if remembered is not None:
                # Decided before the restart, the same car still plugged in: nothing to identify again (a guest car
                # stays the guest).
                self._method = remembered["method"]
            else:
                # Plugged in across a restart with nothing decided: identify it as a plug-in seen late.
                self._plugged_in(dt_util.utcnow(), trigger=TRIGGER_RESTART)
        elif remembered is not None and self._connected is False:
            self._remember(None)
        elif remembered is not None:
            # Not known yet whether a car is plugged in: what was decided holds until the charger says.
            self._method = remembered["method"]
        if self._connected is False:
            # The guest left while Home Assistant was down.
            self._end_guest()

    @callback
    def async_shutdown(self) -> None:
        for remove in self._unsubscribe:
            remove()
        self._unsubscribe.clear()
        self._close()

    # ------------------------------------------------------------------ what others read

    @property
    def method(self) -> str | None:
        """How the car at this charger was decided for the latest plug-in (`METHODS`), or `None` before one."""
        return self._method

    @property
    def tag(self) -> str:
        """The notification tag that replaces or clears this charger's question on every phone."""
        return f"spotnav_{self._entry_id}_identify"

    def claims(self, vehicle_id: str) -> bool:
        """Whether this charger has a car plugged in that is known to be `vehicle_id` (a car just decided counts
        at once, while its switch is still being written). Never a guest car's."""
        return (
            self._connected is True
            and self._method in _CONFIRMING
            and vehicle_id != GUEST_VEHICLE_ID
            and self._planned_vehicle() == vehicle_id
        )

    def confirms(self, vehicle_id: str) -> bool:
        """Whether the car plugged in here is settled to be `vehicle_id` for this plug-in: it `claims` it (decided by a
        method that says which car it is, never assumed), no question is open, a decision a car's own report may still
        correct (by position or the camera) is no longer listened to, the car has not said itself that its plug went
        out since it was chosen (from the moment that is seen, not only once it has held: no start in the car and no
        limit raise goes to it meanwhile, and a blip brings it back; `out_counts`), no other connected charger claims
        it, and with identification off the charger has that one car only (two cars with nothing identifying them is
        a guess)."""
        if not self.claims(vehicle_id) or self._elsewhere(vehicle_id):
            return False
        session = self._session
        if session is None:
            settings = self._settings()
            return not (
                settings.identify_mode == IDENTIFY_OFF and len(self._candidates(settings)) >= 2
            )
        if session.single:
            return session.state != STATE_ASKING and not session.ruled_out
        if session.state != STATE_DECIDED or self._out_at(session) is not None:
            return False
        return not (session.listening and self._method in _CORRECTED)

    @property
    def guest(self) -> bool:
        """Whether this charger plans for a guest car (a person said so; `guest.py`)."""
        return self._guest or is_guest(self._settings())

    @property
    def guest_first(self) -> bool:
        """Whether "Guest car" goes first in the open question: every car is ruled out, or the camera saw none."""
        session = self._session
        return session is not None and session.state == STATE_ASKING and session.guest_first

    def dashboard(self) -> dict[str, Any] | None:
        """The dashboard's `identification` block: `None` unless a plugged-in car is being identified."""
        session = self._session
        if self._connected is not True:
            return None
        if session is None:
            # Nothing is being identified (identification off, a car chosen just before the plug-in, a decision
            # kept across a restart): with two or more cars at the charger the car can still be changed, so the
            # block says what stands.
            settings = self._settings()
            cars = self._candidates(settings)
            if len(cars) < 2:
                return None
            method = self._method or METHOD_MANUAL
            if settings.identify_mode == IDENTIFY_OFF and method == METHOD_MANUAL:
                # Identification off: nothing chose the car at this plug-in (no question, no detection), so the
                # block names no method; a person's correction still says it was answered, and a person's choice
                # in the settings while the car is plugged in that it was chosen (each makes a session).
                method = None
            return {
                "state": STATE_DECIDED,
                "method": method,
                "vehicle_id": self._planned_vehicle(),
                "since": None,
                "candidates": [{"vehicle_id": car, "name": name, "likely": False} for car, name in cars],
                "evidence": [],
            }
        return {
            # A one-car charger that has not asked identifies nothing anyone needs to see.
            "state": STATE_DECIDED if session.single and session.state == STATE_WAITING else session.state,
            "method": self._method,
            "vehicle_id": self._planned_vehicle(),
            "since": session.t0.isoformat(),
            "candidates": [
                {"vehicle_id": car, "name": session.names.get(car, car), "likely": car in session.likely}
                for car in session.order
            ],
            "evidence": session.all_evidence(),
        }

    def last_plug_in(self) -> dict[str, Any] | None:
        """The last plug-in's car as decided (`plugged_in_at`, `vehicle_id`, `method`; corrected by a later choice), for
        the debug bundle's plug-ins (`debug_day.py`); `None` before the first."""
        if not self._history:
            return None
        entry = self._history[-1]
        corrections = entry.get("corrections") or []
        last = corrections[-1] if corrections and isinstance(corrections[-1], dict) else entry
        return {"plugged_in_at": entry.get("plugged_in_at"), "vehicle_id": last.get("vehicle_id"), "method": last.get("method")}

    def diagnostics(self) -> dict[str, Any]:
        """Method, timings and the evidence the car was judged by: entity ids and states, never car names, plates,
        positions or zone names (a position says only home or away)."""
        session = self._session
        return {
            "method": self._method,
            "state": None if session is None else session.state,
            "since": None if session is None else session.t0.isoformat(),
            "candidates": 0 if session is None else len(session.cars),
            "asked_phones": 0 if session is None else len(session.phones),
            # When a person last chose the car (a choice shortly before a plug-in answers it, `RECENT_CHOICE_S`).
            "chosen_at": None if self._manual_at is None else self._manual_at.isoformat(),
            # The entities each car was judged by, their states and when they changed and were written: what a
            # field report needs. A position says only home or away, never where.
            "evidence": [] if session is None else session.all_evidence(),
            # The camera, its frame and which cars have reference pictures (never a picture).
            "camera": None if self._camera is None else self._camera.diagnostics(),
            # The last plug-ins, oldest first (see the module docstring).
            "history": copy.deepcopy(self._history),
        }

    # ------------------------------------------------------------------ observing

    def _settings(self) -> AutoSettings:
        return self._store.settings(self._entry_id)

    def _current_vehicle(self) -> str | None:
        settings = self._settings()
        if is_guest(settings):
            return GUEST_VEHICLE_ID
        return resolve_target_vehicle(self._hass, settings.target.vehicle_id, settings.vehicle_ids)[0]

    def _planned_vehicle(self) -> str | None:
        """The car decided last while its switch is still being written, else the one the settings name."""
        return self._wanted if self._switches > 0 else self._current_vehicle()

    @callback
    def _observe(self, *_: Any) -> None:
        connected = self._controller.adapter.vehicle_connected()
        before = self._connected
        if connected is not None:
            self._connected = connected
        self._check_person()
        if before is False and connected is True:
            self._plugged_in(dt_util.utcnow())
        elif before is True and connected is False:
            self._unplugged()
        elif before is None and connected is False and self._session is None:
            # The first connection known since a restart says no car: what was decided, and a guest, left meanwhile.
            if self._kept is not None:
                self._remember(None)
            self._end_guest()

    @callback
    def _on_snapshot(self, _snapshot: Any) -> None:
        self._check_person()

    @callback
    def _on_source(self, _event: Event) -> None:
        self._evaluate()

    @callback
    def _on_tick(self, _now: datetime) -> None:
        self._evaluate()

    @callback
    def _on_settings_written(self, entry_id: str, before: AutoSettings, after: AutoSettings) -> None:
        if entry_id != self._entry_id:
            return
        self._watch()
        if before.target.vehicle_id != after.target.vehicle_id:
            self._check_person()
        if is_guest(before) and is_guest(after) and after.requested_kwh != before.requested_kwh:
            # The guest's amount changed in the plan dialog: remembered for the next guest, and more than was asked
            # for lets the guest charge again.
            self._hass.async_create_task(
                self._async_guest_amount_changed(after.requested_kwh, raised=after.requested_kwh > before.requested_kwh),
                eager_start=True,
            )
        if is_guest(before) and not is_guest(after) and self._guest:
            # A person chose another car in the settings: the guest plan ends at once, with the car they chose.
            self._end_guest(keep_target=True)

    @callback
    def _check_person(self) -> None:
        """A change of the target vehicle that identification did not make is a person's choice, from now: this
        runs at the write (`_on_settings_written`), and finds nothing new when the charger reports later."""
        stored = self._settings().target.vehicle_id
        if stored == self._expected_vehicle:
            return
        self._expected_vehicle = stored
        self._manual_at = dt_util.utcnow()
        if self._session is None and self._connected is True and stored is not None:
            # Nothing is being identified (identification off, a car chosen just before the plug-in, a decision kept
            # across a restart) and a car is plugged in: the choice is that plug-in's decision from now, as a
            # correction in the card is (`async_answer`), so what was decided before no longer says how the car was
            # decided. With one car at the charger there is nothing to choose between, and with none plugged in
            # nothing is claimed: a choice just before a plug-in is that plug-in's answer (`_begin`).
            cars = [car for car, _ in self._candidates(self._settings())]
            if len(cars) >= 2 and stored in cars:
                self._open_choice()
        session = self._session
        if session is not None and stored is not None and stored in session.cars:
            self._settle(stored, METHOD_MANUAL, "chosen")

    def _open_choice(self) -> _Session:
        """Make the plug-in's session for a person's choice where nothing was being identified, or of a car that
        came after the question did: decided at once, on the plug-in's history entry (a new one, `TRIGGER_CORRECTION`,
        where the plug-in has none: after a restart). It closes the session there was."""
        settings = self._settings()
        cars = self._candidates(settings)
        entry = self._entry
        self._close()
        now = dt_util.utcnow()
        ids = tuple(car for car, _ in cars)
        session = _Session(
            t0=now, mode=settings.identify_mode, cars=ids,
            names=self._names(cars), order=[car for car, _ in cars], state=STATE_DECIDED, listening=False,
            entry=entry if entry is not None else self._open_entry(now, TRIGGER_CORRECTION, settings.identify_mode, ids),
        )
        self._session = session
        # It listens as a plug-in's session does: a short unplug after this is rechecked until `recheck_until`.
        self._listen(session)
        return session

    # ------------------------------------------------------------------ a plug-in

    def _candidates(self, settings: AutoSettings) -> list[tuple[str, str]]:
        """The cars that can charge here, as (id, name), by name."""
        _, choices = resolve_target_vehicle(self._hass, settings.target.vehicle_id, settings.vehicle_ids)
        return [(c.id, c.name) for c in choices]

    def _names(self, cars: Iterable[tuple[str, str]]) -> dict[str, str]:
        """Each answer's name on a button: the cars', and "Guest car" in Home Assistant's language."""
        return {**dict(cars), GUEST_VEHICLE_ID: identify_text(language_of(self._hass.config.language), "guest")}

    @callback
    def _plugged_in(self, now: datetime, *, trigger: str = TRIGGER_PLUG_IN) -> None:
        session = self._session
        # The charger itself reported this plug-in: it is not one seen at a restart, nor the one told after an unplug
        # the charger never reported (`ChargingController.missed_unplug_not_before` is set while those two are told).
        reported = trigger == TRIGGER_PLUG_IN and getattr(self._controller, "missed_unplug_not_before", None) is None
        if (
            self._unplug_cancel is not None
            and session is not None
            and session.unplugged_at is not None
            and unplug_outlasted_debounce((now - session.unplugged_at).total_seconds())
        ):
            # The debounce's end was a moment away (a charger's reports on a one-minute grid): the plug-in before the
            # unplug is over, as its timer would have said.
            self._unplug_cancel()
            self._unplug_settled(now)
            session = None
        if self._unplug_cancel is not None and session is not None:
            # Back within the debounce: the same plug-in unless what the cars report since the unplug says
            # another car is here now (`_recheck`).
            self._unplug_cancel()
            self._unplug_cancel = None
            session.recheck_from = session.unplug_not_before or session.unplugged_at
            session.unplug_not_before = None
            session.recheck_until = now + timedelta(seconds=LISTEN_FOR_S)
            session.replugged_at = now
            session.replug_reported = reported
            session.unplugged_at = None
            if session.state == STATE_DECIDED:
                self._recheck()
            elif session.state == STATE_WAITING and now >= session.t0 + timedelta(seconds=ASK_AFTER_S):
                # The ask deadline passed while the charger was empty.
                self._ask()
            return
        self._begin(now, trigger=trigger, reported=reported)

    def _begin(
        self, now: datetime, *, again: bool = False, trigger: str = TRIGGER_PLUG_IN, reported: bool = False
    ) -> None:
        """Identify the car plugged in at `now`. `again`: another car than the one decided is here after a short
        unplug, so what was decided or answered before no longer applies. `reported`: the charger itself reported
        the plug-in, so the cars may be read afresh (`_read_afresh`)."""
        if self._session is not None and self._session.state == STATE_ASKING and self._notifier is not None:
            # A question still open ends with this plug-in.
            self._notifier.vehicle_question_settled()
        self._close()
        # Another plug-in, or another car after a short unplug: a guest car planned for is gone.
        self._end_guest()
        self._remember(None)
        settings = self._settings()
        cars = self._candidates(settings)
        ids = tuple(car for car, _ in cars)
        if again:
            trigger = TRIGGER_REPLUG
        skipped: str | None = None
        if settings.identify_mode == IDENTIFY_OFF:
            self._method = METHOD_MANUAL
            skipped = SKIPPED_OFF
        elif not cars:
            self._method = METHOD_ONLY_CANDIDATE
            skipped = SKIPPED_ONLY_CANDIDATE
        elif not again and self._manual_at is not None and (now - self._manual_at).total_seconds() <= RECENT_CHOICE_S:
            # Chosen just before the car arrived: that is the answer.
            self._method = METHOD_MANUAL
            skipped = SKIPPED_RECENT_CHOICE
        if skipped is not None:
            chosen_at = None if skipped != SKIPPED_RECENT_CHOICE or self._manual_at is None else self._manual_at.isoformat()
            self._open_entry(now, trigger, settings.identify_mode, ids, skipped={"reason": skipped, "chosen_at": chosen_at})
            return
        current = self._current_vehicle()
        single = len(ids) == 1
        session = _Session(
            t0=now, mode=settings.identify_mode, cars=ids, names=self._names(cars),
            order=ordered([Evidence(car, None, None) for car in ids], current), single=single,
        )
        self._session = session
        # A one-car charger's car is the only candidate unless it is ruled out and a person says otherwise.
        self._method = METHOD_ONLY_CANDIDATE if single else METHOD_ASSUMED
        session.entry = self._open_entry(now, trigger, settings.identify_mode, ids)
        self._listen(session)
        session.unsubscribe.append(
            async_track_point_in_utc_time(self._hass, self._ask_deadline, now + timedelta(seconds=ASK_AFTER_S))
        )
        session.unsubscribe.append(
            async_track_point_in_utc_time(self._hass, self._listen_end, now + timedelta(seconds=LISTEN_FOR_S))
        )
        session.unsubscribe.append(
            async_track_point_in_utc_time(self._hass, self._question_end, now + timedelta(seconds=QUESTION_FOR_S))
        )
        # The re-reads of an earlier plug-in are forgotten, all but those of the last `REFRESH_ECHO_S`, whose echo may
        # still come after this one's start (the limiter may skip this plug-in's own re-read for it).
        since = now - timedelta(seconds=REFRESH_ECHO_S)
        self._refreshed_at = {
            car: kept for car, times in self._refreshed_at.items() if (kept := [at for at in times if at >= since])
        }
        self._refresh(ids)
        self._evaluate()
        if self._session is session:
            self._read_afresh(session, reported=reported)
        if session.mode == IDENTIFY_ASK and self._session is session and not single:
            self._ask()

    @callback
    def _unplugged(self) -> None:
        if self._session is None:
            self._entry = None
            self._remember(None)
            self._end_guest()
            return
        if self._unplug_cancel is not None:
            return
        self._session.unplugged_at = dt_util.utcnow()
        # A charger that reports seldom did not report this unplug: the plug went from one car to another between two
        # of its reports, some time before it is told here, and the cars may have said so already.
        self._session.unplug_not_before = getattr(self._controller, "missed_unplug_not_before", None)
        self._unplug_cancel = async_track_point_in_utc_time(
            self._hass, self._unplug_settled, dt_util.utcnow() + timedelta(seconds=UNPLUG_DEBOUNCE_S)
        )

    @callback
    def _unplug_settled(self, _now: datetime) -> None:
        """Unplugged for longer than a flap: the plug-in is over."""
        self._unplug_cancel = None
        session = self._session
        if session is not None and session.state == STATE_ASKING and self._notifier is not None:
            self._notifier.clear_vehicle_question(self.tag, session.phones)
            self._notifier.vehicle_question_settled()
        if session is not None and session.single and session.state == STATE_WAITING:
            # A one-car charger that asked nothing: its car was the only candidate.
            self._record_decision(session.entry, self._current_vehicle(), METHOD_ONLY_CANDIDATE)
        elif session is not None:
            # Unplugged with nothing decided: the current car was kept.
            self._record_decision(session.entry, self._current_vehicle(), METHOD_ASSUMED, assumed=ASSUMED_UNPLUGGED)
        self._entry = None
        self._close()
        self._remember(None)
        # The guest car left: the charger's own car and settings come back.
        self._end_guest()

    @callback
    def _recheck(self) -> None:
        """After a replug within the debounce: is it another car than the decided one?

        It is when the decided car reports, since the unplug, that it is not plugged in or away from home, or
        (unless a person decided) another car's plug sensor went on since the unplug. Then what was decided no
        longer applies: the new car is identified as a fresh plug-in (a switch or the question, and its own one
        automatic switch). Otherwise it was a flap and the decided car stays. For an unplug the charger never
        reported, "since the unplug" is since the earliest it can have been (`_Session.unplug_not_before`).
        """
        session = self._session
        if session is None or session.recheck_from is None or session.replugged_at is None:
            return
        since = session.recheck_from
        decided = self._planned_vehicle()
        person = self._method in (METHOD_ANSWERED, METHOD_MANUAL)
        for car in session.cars:
            plug_id, location_id = self._sources(car)
            plug = None if plug_id is None else self._hass.states.get(plug_id)
            location = None if location_id is None else self._hass.states.get(location_id)
            if car == decided:
                gone = (source_plug_reading(self._hass, plug) is False and _since(self._changes.changed(plug), since)) or (
                    location_reading(location) is False and _since(self._changes.reported(location), since)
                )
                if gone:
                    break
            elif not person and source_plug_reading(self._hass, plug) is True and _since(self._changes.changed(plug), since):
                break
        else:
            return
        self._begin(session.replugged_at, again=True, reported=session.replug_reported)

    def _close(self) -> None:
        if self._unplug_cancel is not None:
            self._unplug_cancel()
            self._unplug_cancel = None
        session = self._session
        self._session = None
        if session is not None:
            for remove in session.unsubscribe:
                remove()
            if session.camera_task is not None and not session.camera_task.done():
                session.camera_task.cancel()

    def _listen(self, session: _Session) -> None:
        """Watch the cars' entities and look at `session` again (`_evaluate`) at each change of one and once a
        minute, until it is closed (`_close`: the unplug, another plug-in, the unload). Every session listens so,
        one a plug-in began (`_begin`) and one a person's choice made with nothing being identified
        (`async_answer`): a car chosen by hand is rechecked after a short unplug until `recheck_until` like any
        other (`_recheck`)."""
        self._watch()
        watched = [entity for car in session.cars for entity in self._sources(car) if entity is not None]
        if watched:
            session.unsubscribe.append(
                async_track_state_change_event(self._hass, watched, self._on_source)
            )
        session.unsubscribe.append(
            async_track_time_interval(self._hass, self._on_tick, timedelta(seconds=REEVALUATE_S))
        )

    @callback
    def _on_watch_tick(self, _now: datetime) -> None:
        self._watch()

    @callback
    def _watch(self) -> None:
        """Watch the plug and position entities of the cars that can charge here, and the asleep sensor of a car
        whose integration has a fresh read: whether it reads awake from a change seen happen decides whether a car
        that did not opt in may be read afresh (`_read_afresh`)."""
        watched: list[str] = []
        for car, _ in self._candidates(self._settings()):
            plug, location = self._sources(car)
            target = fresh_read_target(self._hass, car, self._integration_of(plug))
            asleep = None if target is None else target.asleep
            watched.extend(entity for entity in (plug, location, asleep) if entity is not None)
        self._changes.watch(watched)

    def _sources(self, car: str) -> tuple[str | None, str | None]:
        plug, location = identification_sources(self._hass, car)
        return plug.entity_id, location.entity_id

    def _integration_of(self, entity_id: str | None) -> str | None:
        """The integration an entity comes from (a car's plug sensor: the one a fresh read is asked of)."""
        entry = None if entity_id is None else er.async_get(self._hass).async_get(entity_id)
        return None if entry is None else entry.platform

    def _read_afresh(self, session: _Session, *, reported: bool) -> None:
        """At a plug-in with nothing decided yet: ask each car's own integration to read the car now, where it has
        such a read and the car may be asked. `vehicle_wake.async_fresh_read` decides: only at a plug-in the
        charger `reported`; a car with "Wake the car for a reading" on, or one whose asleep sensor reads awake from
        a change seen since Home Assistant started; once per car per plug-in, inside the wakes' interval. The car's
        plug sensor then says what it says now, and is judged as any other report (`_on_source`). Not at a one-car
        charger (nothing to tell apart), nor under Always ask (the question is out already and nothing switches by
        itself), nor a car that is ruled out already (it said it left, or is at another charger). The read is the
        entry's own task: a reload or an unload ends one that waits for its car (up to
        `vehicle_wake.WAKE_TIMEOUT_S`), and what was stored before the call still counts against the interval."""
        if session.single or session.mode == IDENTIFY_ASK or session.state != STATE_WAITING:
            return
        ruled_out = {item.vehicle_id for item in self._evidence(session, dt_util.utcnow()) if item.negative is not None}
        self._fresh_reads(
            [car for car in session.cars if car not in ruled_out],
            f"{OCCASION_PLUG_IN}:{session.t0.isoformat()}",
            reported=reported,
        )

    def _fresh_reads(self, cars: Iterable[str], occasion: str, *, reported: bool) -> None:
        """Ask `async_fresh_read` for each of `cars` whose plug sensor comes from an integration, for `occasion`."""
        for car in cars:
            integration = self._integration_of(self._sources(car)[0])
            if integration is None:
                continue
            entry_task(
                self._hass,
                self._entry_id,
                async_fresh_read(
                    self._hass,
                    car,
                    occasion,
                    integration=integration,
                    reported=reported,
                    changed=self._changes.changed,
                ),
                f"spotnav fresh read {self._entry_id}",
            )

    def _refresh(self, cars: Iterable[str]) -> list[asyncio.Task[None]]:
        """Re-read the cars' plug and tracker entities (cheap, never a wake-up; a car's own fresh read is
        `_read_afresh`), at most once a minute each. Answers the re-reads started (none when the limiter skipped
        every car)."""
        limiter = limiter_for(self._hass)
        started: list[asyncio.Task[None]] = []
        for car in cars:
            entities = [entity for entity in self._sources(car) if entity is not None]
            if not entities or limiter.retry_after_s(car) is not None:
                continue
            limiter.note_refresh(car)
            self._refreshed_at.setdefault(car, []).append(dt_util.utcnow())
            started.append(self._hass.async_create_task(self._async_update(entities), eager_start=False))
        return started

    async def _async_update(self, entities: list[str]) -> None:
        try:
            await self._hass.services.async_call(
                REFRESH_SERVICE_DOMAIN, REFRESH_SERVICE, {"entity_id": entities}, blocking=True
            )
        except Exception as err:  # noqa: BLE001 - a car integration that cannot re-read is no evidence
            _LOGGER.debug("SpotNav could not re-read a car's identification entities: %s", type(err).__name__)

    # ------------------------------------------------------------------ deciding

    def _evidence(self, session: _Session, now: datetime) -> list[Evidence]:
        found = []
        record = []
        for car in session.cars:
            plug_id, location_id = self._sources(car)
            plug = None if plug_id is None else self._hass.states.get(plug_id)
            location = None if location_id is None else self._hass.states.get(location_id)
            candidate = Candidate(
                car,
                plug=plug,
                location=location,
                plug_changed=self._changes.changed(plug),
                location_changed=self._changes.changed(location),
                location_reported=self._changes.reported(location),
                elsewhere=self._elsewhere(car),
                refreshed_at=tuple(self._refreshed_at.get(car, ())),
                plug_charging_state=plug_id is not None and is_charging_state_source(self._hass, plug_id),
            )
            evidence = judge(candidate, session.t0, now)
            found.append(evidence)
            record.append(_evidence_record(candidate, evidence))
        # What a field report needs to see why a car was decided: each car's entities, what they said, and when.
        session.evidence = record
        if session.entry is not None:
            session.entry["evidence"] = record
        return found

    def _elsewhere(self, car: str) -> bool:
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            if entry.entry_id == self._entry_id:
                continue
            other = getattr(getattr(entry, "runtime_data", None), "identifier", None)
            if other is not None and other.claims(car):
                return True
        return False

    @callback
    def _evaluate(self) -> None:
        session = self._session
        if session is None or self._connected is False:
            return
        if (
            session.state == STATE_DECIDED
            and session.recheck_until is not None
            and dt_util.utcnow() < session.recheck_until
        ):
            self._recheck()
            return
        if session.state == STATE_DECIDED and session.listening and self._method in _CORRECTED:
            self._correct(session)
            return
        if session.state == STATE_DECIDED:
            # Nothing more is weighed for a car that stands, but its own report that its plug went out.
            self._chosen_out(session)
            return
        if not session.listening:
            return
        evidence = self._evidence(session, dt_util.utcnow())
        if session.single:
            self._evaluate_single(session, evidence)
            return
        if session.state == STATE_WAITING:
            session.order = ordered(evidence, self._current_vehicle(), session.camera_pick)
            # Every car ruled out (by its own reports, or the camera that saw none of them): "Guest car" goes first.
            session.guest_first = session.camera_other or all(
                item.negative is not None or item.vehicle_id in session.camera_excludes for item in evidence
            )
        session.likely = frozenset(item.vehicle_id for item in evidence if item.positive == STRONG and not item.negative)
        if session.mode == IDENTIFY_ASK:
            return
        car, method, conflict = decide(evidence)
        if session.reopened and car not in session.likely:
            # After the chosen car said out, the one car left is not taken: it said nothing, and the car that said
            # out was chosen on evidence. The question decides, or a plug sensor that changes to "in".
            car = None
        if car is not None and method is not None:
            self._settle(car, method, "recognised")
            if method == METHOD_LOCATION:
                # Only the other cars said anything: a car's own report still outranks this while the plug-in is
                # listened to (`_correct`).
                session.listening = True
        elif conflict:
            self._ask()
        else:
            self._maybe_ask_camera(session, evidence)

    def _evaluate_single(self, session: _Session, evidence: Sequence[Evidence]) -> None:
        """A one-car charger: its car is ruled out by its own strong - evidence (or the camera that saw none of the
        cars at high confidence) or not. Ruled out, it asks "<car> or Guest car?" once the ask deadline is past; else
        nothing (no question for a car that says nothing), and the camera may be asked. It never switches by itself. The
        car's button stays first (owner's choice), so "Guest car" is never put first here."""
        if session.state != STATE_WAITING:
            return
        session.ruled_out = any(item.negative is not None for item in evidence) or bool(session.camera_excludes)
        session.likely = frozenset(item.vehicle_id for item in evidence if item.positive == STRONG and not item.negative)
        if session.ruled_out:
            if dt_util.utcnow() >= session.t0 + timedelta(seconds=ASK_AFTER_S):
                self._ask()
            return
        self._maybe_ask_camera(session, evidence)

    def _plug(self, car: str) -> State | None:
        plug_id = self._sources(car)[0]
        return None if plug_id is None else self._hass.states.get(plug_id)

    def _plug_moves_unreported(self) -> bool:
        """Whether this charger can miss a plug moved from one car to another (its profile's
        `plug_moves_unreported`: a zappi). Only there does the chosen car's own "out" count against it: a charger that
        reports its unplugs itself would have read disconnected, so a car saying out while it reads connected is that
        car's own integration (a sleeping car's cloud reading), and asking about it only bothers a person."""
        profile = profile_for(getattr(self._controller.adapter, "platform", None))
        return profile is not None and profile.plug_moves_unreported

    def _out_at(self, session: _Session) -> datetime | None:
        """When the plug sensor of the car that stands at this plug-in went out, where that counts against the car
        (`out_counts`); else `None`."""
        chosen = self._planned_vehicle()
        if chosen is None or chosen not in session.cars:
            return None
        plug = self._plug(chosen)
        out_at = self._changes.changed(plug) if source_plug_reading(self._hass, plug) is False else None
        counts = out_counts(
            automatic=not session.single
            and session.mode != IDENTIFY_ASK
            and self._connected is True
            and self._plug_moves_unreported(),
            method=self._method,
            decided_at=session.decided_at,
            out_at=out_at,
        )
        return out_at if counts else None

    @callback
    def _chosen_out(self, session: _Session) -> None:
        """A fact beats a choice: carry out what `chosen_car_out` says for the car that stands at this plug-in.

        Its plug sensor going out is looked at on every change of a car's entities and once a minute, for as long as
        the plug-in lasts. `OUT_READ`: every car that may be here is read afresh as at a plug-in (the chosen car too:
        a blip is found by its own answer), the cars' entities are re-read, and it is looked at again `OUT_HOLDS_S`
        later. `OUT_SWITCH`: the switch every decision makes (`_settle`: a settings write, so the plan is the new
        car's with its own target), recorded as a correction by `METHOD_PLUG_SENSOR`. `OUT_REOPEN`: the plug-in is
        undecided again, the car that said out ruled out by `judge`: nothing says which car is here
        (`METHOD_ASSUMED`, so no other charger is told that car is at this one), and the question is asked after
        `ASK_AFTER_S`, also with two cars (`_Session.reopened`: the one car left is not taken). A plug sensor that
        changes to "in" meanwhile still decides."""
        out_at = self._out_at(session)
        if out_at is None:
            # The other cars are weighed only once there is something to do: the evidence of a plug-in that stands,
            # a person's too, is otherwise left as it was recorded.
            return
        chosen = self._planned_vehicle()
        now = dt_util.utcnow()
        others = [item for item in self._evidence(session, now) if item.vehicle_id != chosen]
        step, car = chosen_car_out(
            automatic=True,  # `_out_at` answers only an out that counts
            method=self._method,
            decided_at=session.decided_at,
            out_at=out_at,
            read_for=session.out_read_for,
            read_at=session.out_read_at,
            now=now,
            others=others,
        )
        if step == OUT_READ:
            session.out_read_for, session.out_read_at = out_at, now
            self._fresh_reads(
                [*([] if chosen is None else [chosen]), *(item.vehicle_id for item in others if item.negative is None)],
                f"{OCCASION_PLUG_OUT}:{out_at.isoformat()}",
                reported=True,
            )
            self._refresh(session.cars)
            session.unsubscribe.append(
                async_track_point_in_utc_time(self._hass, self._on_tick, now + timedelta(seconds=OUT_HOLDS_S))
            )
        elif step == OUT_SWITCH and car is not None:
            self._settle(car, METHOD_PLUG_SENSOR, "recognised")
        elif step == OUT_REOPEN:
            session.state = STATE_WAITING
            session.listening = True
            session.reopened = True
            self._method = METHOD_ASSUMED
            self._remember(None)
            session.unsubscribe.append(
                async_track_point_in_utc_time(self._hass, self._ask_deadline, now + timedelta(seconds=ASK_AFTER_S))
            )
            self._evaluate()

    # ------------------------------------------------------------------ the camera

    @callback
    def _correct(self, session: _Session) -> None:
        """After the camera or the position decided (`_CORRECTED`): a car's own decisive report corrects it (the same
        plug-in's switch, recorded by that report; after a position only another car's own plug sensor, since the
        cars' positions already had their say), and the decided car reporting itself unplugged or away with no other
        car decided brings the question back. A person's answer ends this: it outranks both.

        The camera decides only when sure (high confidence, `camera_rule`), and a position alone never overrides a
        sure camera: after the camera only a plug sensor that changed at this plug-in, or a car identified at another
        connected SpotNav charger (a fact: it cannot be here), corrects it or brings the question back (a position
        can be wrong: a field case had the car home and its tracker away). Those two correct a position's decision
        too."""
        evidence = self._evidence(session, dt_util.utcnow())
        car, method, conflict = decide(evidence)
        decided = self._planned_vehicle()
        after_camera = self._method == METHOD_CAMERA
        if car is not None and method is not None:
            if car == decided:
                return
            excluded = {item.negative for item in evidence if item.negative is not None}
            if method == METHOD_PLUG_SENSOR or (excluded and excluded <= _HARD_NEGATIVES):
                self._settle(car, method, "recognised")
                return
        if conflict or any(
            item.vehicle_id == decided
            and item.negative is not None
            and (not after_camera or item.negative in _HARD_NEGATIVES)
            for item in evidence
        ):
            session.state = STATE_WAITING
            session.order = ordered(evidence, self._current_vehicle())
            self._ask()

    def _maybe_ask_camera(self, session: _Session, evidence: Sequence[Evidence]) -> None:
        """Ask the camera, when it may be asked now (`camera_rule.may_query`) and has something to compare."""
        camera = self._camera
        if camera is None or (session.camera_task is not None and not session.camera_task.done()):
            return
        remaining = tuple(item.vehicle_id for item in evidence if item.negative is None)
        if not may_query(
            attempts=session.camera_attempts,
            failed=session.camera_failed,
            waiting=session.state == STATE_WAITING and session.listening,
            remaining=len(remaining),
            elapsed_s=(dt_util.utcnow() - session.t0).total_seconds(),
            window_s=ASK_AFTER_S,
            minimum=1 if session.single else 2,
        ):
            return
        if not camera.ready_for(remaining):
            return
        session.camera_attempts += 1
        session.camera_task = self._hass.async_create_background_task(
            self._async_ask_camera(session, remaining), f"spotnav camera identification {self._entry_id}"
        )

    async def _async_ask_camera(self, session: _Session, candidates: tuple[str, ...]) -> None:
        camera = self._camera
        settings = camera.settings()
        entity_id = None if settings is None else settings.camera_entity_id
        ai_task, model = camera.ai_task()
        started = dt_util.utcnow()
        # The history's camera entry: what a field report needs to see why the camera did or did not decide.
        history: dict[str, Any] = {
            "entity_id": entity_id,
            "ai_task_entity_id": ai_task,
            "model": model,
            "answer": None,
            "confidence": None,
            "used": False,
            "latency_s": None,
            "error": None,
            "camera_reason": None,
            "colour_distance": None,
            "attempts": session.camera_attempts,
        }
        try:
            async with asyncio.timeout(QUERY_TIMEOUT_S):
                answer = await camera.async_ask(candidates)
        except TimeoutError:
            _LOGGER.debug("SpotNav's camera query took too long; the question is asked as without one")
            session.camera_failed = False
            session.camera_record = {"entity_id": entity_id, "answer": None, "confidence": None, "used": False}
            self._camera_history(session, history, started, "timeout")
            return
        except Exception as err:  # noqa: BLE001 - a failing camera or model is no evidence
            _LOGGER.debug("SpotNav's camera query failed: %s", type(err).__name__)
            session.camera_failed = True
            session.camera_record = {"entity_id": entity_id, "answer": None, "confidence": None, "used": False}
            self._camera_history(session, history, started, _camera_error(err))
            if self._session is session:
                # Once more, if it still may (`camera_rule.QUERY_ATTEMPTS`).
                self._hass.loop.call_soon(self._evaluate)
            return
        session.camera_failed = False
        self._camera_history(session, history, started, None)
        self._apply_camera(session, entity_id, answer.vehicle_id, answer.confidence, answer.now)

    def _camera_history(self, session: _Session, history: dict[str, Any], started: datetime, error: str | None) -> None:
        history["latency_s"] = round((dt_util.utcnow() - started).total_seconds(), 2)
        history["error"] = error
        if session.entry is not None:
            session.entry["camera"] = history
            self._save()

    @callback
    def _apply_camera(
        self, session: _Session, entity_id: str | None, answer: str | None, confidence: str | None, now: Signature
    ) -> None:
        """The camera's answer, applied only while nothing has decided and no one has answered."""
        record = {"entity_id": entity_id, "answer": answer or "none", "confidence": confidence, "used": False}
        session.camera_record = record
        history = None if session.entry is None else session.entry["camera"]
        if history is not None:
            history.update(answer=record["answer"], confidence=confidence, camera_reason=CAMERA_LATE)
        if self._session is not session or session.state != STATE_WAITING or not session.listening:
            return
        if self._connected is False:
            return
        evidence = self._evidence(session, dt_util.utcnow())
        remaining = [item.vehicle_id for item in evidence if item.negative is None]
        references = self._camera.reference_signatures(remaining)
        if answer == ANSWER_OTHER:
            # None of the cars: never a guest by itself (a person confirms one). "Guest car" goes first, and at high
            # confidence the cars it has a reference picture of are ruled out, so a one-car charger asks.
            session.camera_other = True
            if confidence == CONFIDENCE_HIGH:
                session.camera_excludes = frozenset(car for car in remaining if references.get(car))
            record["used"] = True
            if history is not None:
                history.update(camera_reason=REASON_NONE_OF_THESE, used=True)
                self._save()
            self._evaluate()
            return
        # What else the camera's answer is weighed against: which cars have a night picture to be recognised by
        # in the dark, and which cars' own plug sensors went on at this plug-in (a reading that did not change
        # across the plug-in is neither for nor against a car).
        weigh = {
            "night": self._camera.night_references(remaining),
            "plugged": {item.vehicle_id for item in evidence if item.negative is None and item.positive == STRONG},
        }
        if session.single:
            # A one-car charger's car is the only candidate: the camera naming it decides nothing new.
            if history is not None:
                history.update(camera_reason=camera_reason(answer, confidence, remaining, references, now, **weigh)[0])
                self._save()
            return
        verdict = camera_verdict(answer, confidence, remaining, references, now, **weigh)
        if history is not None:
            reason, distance = camera_reason(answer, confidence, remaining, references, now, **weigh)
            history.update(camera_reason=reason, colour_distance=distance, used=verdict.prefers is not None)
            self._save()
        if verdict.prefers is None:
            return
        record["used"] = True
        if verdict.decides is not None:
            self._settle(verdict.decides, METHOD_CAMERA, "recognised")
            # A car's own report still outranks the camera while the plug-in is listened to (`_correct`).
            session.listening = True
            return
        session.camera_pick = verdict.prefers
        session.order = ordered(evidence, self._current_vehicle(), session.camera_pick)

    @callback
    def _ask_deadline(self, _now: datetime) -> None:
        """Re-read the cars, and decide or ask once they have answered (`REREAD_WAIT_S` at most): a cloud that answers
        a few seconds later is heard before the question. A re-read the limiter skipped decides at once."""
        session = self._session
        if session is None:
            return
        rereads = self._refresh(session.cars)
        if not rereads:
            self._deadline_decides(session)
            return
        waiting = self._hass.async_create_background_task(
            self._async_deadline_after(session, rereads), f"spotnav identification deadline {self._entry_id}"
        )

        @callback
        def cancel_waiting() -> None:
            waiting.cancel()

        session.unsubscribe.append(cancel_waiting)

    async def _async_deadline_after(self, session: _Session, rereads: list[asyncio.Task[None]]) -> None:
        await asyncio.wait(rereads, timeout=REREAD_WAIT_S)
        self._deadline_decides(session)

    @callback
    def _deadline_decides(self, session: _Session) -> None:
        # Only the plug-in that set the deadline, still undecided: an unplug, an answer or a new plug-in meanwhile
        # has its own course.
        if self._session is not session or session.state != STATE_WAITING:
            return
        self._evaluate()
        self._ask()

    @callback
    def _listen_end(self, _now: datetime) -> None:
        session = self._session
        if session is not None:
            session.listening = False
            if session.single and session.state == STATE_WAITING and not session.ruled_out:
                # A one-car charger whose car said nothing against it: it is the car, and nobody is asked.
                session.state = STATE_DECIDED
                self._record_decision(session.entry, self._current_vehicle(), METHOD_ONLY_CANDIDATE)
                self._remember(METHOD_ONLY_CANDIDATE)
                return
            self._ask()

    @callback
    def _question_end(self, _now: datetime) -> None:
        session = self._session
        if session is not None and session.state == STATE_ASKING and self._notifier is not None:
            self._notifier.clear_vehicle_question(self.tag, session.phones)
            self._notifier.vehicle_question_settled()
        if session is not None:
            if session.state != STATE_DECIDED:
                session.decided_at = dt_util.utcnow()
            session.state = STATE_DECIDED
            session.nonce = None
            self._record_decision(session.entry, self._current_vehicle(), METHOD_ASSUMED, assumed=ASSUMED_UNANSWERED)

    @callback
    def _ask(self) -> None:
        session = self._session
        if session is None or session.state != STATE_WAITING or self._connected is False:
            # No question for an empty charger: a replug within the debounce asks, if it still has to.
            return
        if session.single and not session.ruled_out:
            # A one-car charger asks only when its car is ruled out.
            return
        session.state = STATE_ASKING
        session.nonce = secrets.token_hex(16)
        shown, open_button = buttons(session.order, guest_first=session.guest_first)
        session.shown = tuple(shown)
        if self._notifier is not None:
            session.phones = self._notifier.ask_vehicle(
                self.tag,
                [
                    (f"{ACTION_PREFIX}{self._entry_id}_{session.nonce}_{index}", session.names[car])
                    for index, car in enumerate(shown)
                ],
                open_button=open_button,
            )
        if session.entry is not None and session.entry["question"] is None:
            session.entry["question"] = {"sent_at": dt_util.utcnow().isoformat(), "phones": len(session.phones)}
            self._save()

    @callback
    def _settle(
        self, car: str, method: str, wording: str, *, answered_by: str | None = None
    ) -> asyncio.Task[None] | None:
        """Decide the plug-in's car (a guest car only by a person's answer): switch to it when it is not the current
        one, retire the question. A household car decided while a guest car is planned for ends the guest plan.

        Answers the switch's task, if there is one.
        """
        session = self._session
        if session is None:
            return None
        was_asking = session.state == STATE_ASKING
        session.state = STATE_DECIDED
        session.decided_at = dt_util.utcnow()
        session.listening = False
        session.nonce = None
        self._method = method
        self._record_decision(session.entry, car, method, answered_by=answered_by)
        leaving = self._guest and car != GUEST_VEHICLE_ID
        previous = self._guest_previous if leaving else None
        if car == GUEST_VEHICLE_ID:
            # Kept with the decision from now on; the settings it finds are added at the switch.
            self._guest = True
        elif leaving:
            self._guest = False
            self._guest_previous = None
            self._guest_ended_while_plugged_in()
        self._remember(method)
        person = method in (METHOD_ANSWERED, METHOD_MANUAL)
        switch = None
        if car != self._planned_vehicle():
            self._wanted = car
            self._switches += 1
            switch = self._hass.async_create_task(
                self._async_switch(car, person=person, previous=previous, leaving=leaving), eager_start=True
            )
        elif leaving:
            # The car is already the one the settings name (a person chose it there): its driver and amount come back.
            self._hass.async_create_task(self._async_restore(previous, keep_target=True), eager_start=True)
        if was_asking and self._notifier is not None:
            self._notifier.retire_vehicle_question(self.tag, session.phones, wording, session.names.get(car, car))
            self._notifier.vehicle_question_settled()
        return switch

    async def _async_switch(
        self, car: str, *, person: bool, previous: GuestPrevious | None = None, leaving: bool = False
    ) -> None:
        """Plan for `car`: a settings write at the revision read now, one switch at a time. A guest car is the guest
        plan (`guest.with_guest`, the settings it finds kept); leaving one (`leaving`) brings back what it found
        (`previous`) with the car chosen.

        A switch a newer decision has replaced is not written. An automatic switch that meets a revision
        conflict yields to the write that came first; a person's answer is the newest intent and is written
        again on the record that now stands.
        """
        try:
            async with self._switch_lock:
                for _attempt in range(ANSWER_RETRIES + 1 if person else 1):
                    if self._wanted != car:
                        return
                    settings = self._settings()
                    if settings.target.vehicle_id == car and not (leaving and previous is not None):
                        return
                    self._expected_vehicle = car
                    mutate: Callable[[AutoSettings], AutoSettings]
                    if car == GUEST_VEHICLE_ID:
                        amount = guest_amount_kwh(self._hass)

                        def mutate(current: AutoSettings, amount: float = amount) -> AutoSettings:
                            if not is_guest(current):
                                self._guest_previous = GuestPrevious.of(current)
                            return with_guest(current, amount)

                    else:
                        remembered = vehicle_properties.stored_properties(self._hass, car).target_percent

                        def mutate(current: AutoSettings, remembered: float | None = remembered) -> AutoSettings:
                            base = restored(current, previous) if leaving and is_guest(current) else current
                            if leaving and previous is not None and not is_guest(current):
                                base = replace(restored(current, previous), target=current.target)
                            return base.with_target_vehicle(car, remembered)

                    try:
                        if self._preview is not None:
                            await self._preview.async_apply_settings(mutate=mutate, expected_revision=settings.revision)
                        else:
                            await self._store.async_update(
                                self._entry_id, mutate=mutate, expected_revision=settings.revision, confirm=True
                            )
                        if car == GUEST_VEHICLE_ID:
                            # The settings the guest found, kept with the decision.
                            self._save()
                        return
                    except AutoSettingsError as err:
                        if err.code != "revision_conflict":
                            raise
                        self._expected_vehicle = self._settings().target.vehicle_id
        except Exception as err:  # noqa: BLE001 - a refused switch keeps the car that stands
            _LOGGER.warning("SpotNav could not switch the charger's vehicle: %s", getattr(err, "code", type(err).__name__))
        finally:
            self._switches -= 1
            self._expected_vehicle = self._settings().target.vehicle_id

    # ------------------------------------------------------------------ the guest car

    @callback
    def _end_guest(self, *, keep_target: bool = False) -> None:
        """The guest car left (unplugged, another plug-in) or a person chose a household car in the settings
        (`keep_target`: the car they chose stays): the settings it found come back."""
        if not self._guest and not is_guest(self._settings()):
            return
        previous = self._guest_previous
        self._guest = False
        self._guest_previous = None
        self._save()
        if keep_target:
            self._guest_ended_while_plugged_in()
        self._hass.async_create_task(self._async_restore(previous, keep_target=keep_target), eager_start=True)

    async def _async_restore(self, previous: GuestPrevious | None, *, keep_target: bool) -> None:
        """Write back the settings a guest car found (`guest.restored`), at the revision read now; a revision conflict
        is written again on the record that now stands. Nothing when nothing of the guest is left to undo."""

        def mutate(current: AutoSettings) -> AutoSettings:
            if keep_target:
                if previous is None or is_guest(current):
                    return current
                return replace(restored(current, previous), target=current.target)
            return restored(current, previous) if is_guest(current) else current

        try:
            async with self._switch_lock:
                for _attempt in range(ANSWER_RETRIES + 1):
                    settings = self._settings()
                    wanted = mutate(settings)
                    if wanted == settings:
                        return
                    self._expected_vehicle = wanted.target.vehicle_id
                    try:
                        if self._preview is not None:
                            await self._preview.async_apply_settings(mutate=mutate, expected_revision=settings.revision)
                        else:
                            await self._store.async_update(
                                self._entry_id, mutate=mutate, expected_revision=settings.revision, confirm=True
                            )
                        return
                    except AutoSettingsError as err:
                        if err.code != "revision_conflict":
                            raise
        except Exception as err:  # noqa: BLE001 - the guest's settings stay until the next write or plug-in
            _LOGGER.warning(
                "SpotNav could not bring the charger's settings back after a guest car: %s",
                getattr(err, "code", type(err).__name__),
            )
        finally:
            self._expected_vehicle = self._settings().target.vehicle_id

    def _guest_ended_while_plugged_in(self) -> None:
        """The guest plan ended with the car still plugged in: the core no longer holds the charger for it."""
        if getattr(self._controller, "guest_met", False):
            self._hass.async_create_task(self._controller.async_guest_met(False), eager_start=True)

    async def _async_guest_amount_changed(self, kwh: float, *, raised: bool) -> None:
        """The amount changed during a guest plan: the next guest's (the last change wins), and an amount raised
        above what was delivered lets this guest charge again."""
        if valid_amount(kwh):
            try:
                await async_set_guest_amount(self._hass, kwh)
            except ValueError:
                pass
        baseline = self._store.energy_baseline(self._entry_id)
        delivered = None if baseline is None else baseline.delivered_kwh
        if raised and (delivered is None or kwh > delivered) and getattr(self._controller, "guest_met", False):
            await self._controller.async_guest_met(False)

    # ------------------------------------------------------------------ answers

    def answer_refusal(self, vehicle_id: Any) -> str | None:
        """Why a person's choice of `vehicle_id` cannot be taken now: `REFUSED_NOT_PLUGGED_IN` without a car
        plugged in, `REFUSED_NOT_HERE` for a car that cannot charge at this charger, else `None`."""
        if self._connected is not True:
            return REFUSED_NOT_PLUGGED_IN
        if vehicle_id == GUEST_VEHICLE_ID:
            # A guest car can be plugged in at any charger.
            return None
        cars = [car for car, _ in self._candidates(self._settings())]
        if not isinstance(vehicle_id, str) or vehicle_id not in cars:
            return REFUSED_NOT_HERE
        return None

    async def async_answer(self, vehicle_id: Any) -> bool:
        """A person's answer from a phone, the card or the app, or a correction of a car already decided: taken
        whenever a car is plugged in and it is one of this charger's cars or a guest car (`answer_refusal`), as
        `answered`, and it holds for the car's stay like an answer to the question. An open question is replaced
        silently."""
        if self.answer_refusal(vehicle_id) is not None:
            return False
        session = self._session
        retire_on: tuple[str, ...] = ()
        if session is None or (vehicle_id not in session.cars and vehicle_id != GUEST_VEHICLE_ID):
            # Nothing was being identified (identification off, one car known, decided before a restart), or the
            # car came after the question did: the correction is the plug-in's decision, kept as an answer would
            # be. An open question goes off the phones it was sent to, as for any answer.
            asking = session is not None and session.state == STATE_ASKING
            if asking:
                retire_on = session.phones
            chosen = self._open_choice()
            if retire_on and self._notifier is not None:
                name = chosen.names.get(vehicle_id, vehicle_id)
                self._notifier.retire_vehicle_question(self.tag, retire_on, "chosen", name)
            if asking and self._notifier is not None:
                self._notifier.vehicle_question_settled()
        switch = self._settle(vehicle_id, METHOD_ANSWERED, "chosen", answered_by=ANSWERED_BY_CHOICE)
        if switch is not None:
            await switch
        return True

    @callback
    def _on_action(self, event: Event) -> None:
        action = event.data.get("action")
        if not isinstance(action, str) or not action.startswith(ACTION_PREFIX):
            return
        parts = action[len(ACTION_PREFIX):].rsplit("_", 2)
        if len(parts) != 3 or parts[0] != self._entry_id or not parts[2].isdigit():
            return
        _, nonce, index = parts
        session = self._session
        if session is None or session.nonce is None or not hmac.compare_digest(nonce, session.nonce):
            # A button of a question that is gone (answered elsewhere, unplugged, a restart): take it off the
            # phones rather than leave a button that does nothing.
            if session is None or session.state != STATE_ASKING:
                self._clear_everywhere()
            return
        position = int(index)
        if position >= len(session.shown):
            return
        self._settle(session.shown[position], METHOD_ANSWERED, "chosen", answered_by=ANSWERED_BY_NOTIFICATION)

    def _clear_everywhere(self) -> None:
        if self._notifier is not None:
            phones = phone_store(self._hass)
            self._notifier.clear_vehicle_question(self.tag, () if phones is None else phones.companion_of(self._entry_id))

    @callback
    def _on_cleared(self, event: Event) -> None:
        session = self._session
        if session is None or session.state != STATE_ASKING or event.data.get("tag") != self.tag:
            return
        # Swiped away: no answer, so the current car stays, and nothing switches it later but that car saying itself
        # that its plug went out (`chosen_car_out`).
        current = self._current_vehicle()
        self._method = METHOD_ASSUMED
        self._record_decision(session.entry, current, METHOD_ASSUMED, assumed=ASSUMED_SWIPED)
        self._remember(METHOD_ASSUMED)
        session.state = STATE_DECIDED
        session.decided_at = dt_util.utcnow()
        session.listening = False
        session.nonce = None
        if self._notifier is not None:
            if current is not None:
                self._notifier.retire_vehicle_question(self.tag, session.phones, "kept", session.names.get(current, current))
            self._notifier.vehicle_question_settled()


def _since(moment: datetime | None, since: datetime) -> bool:
    return moment is not None and moment >= since


def _camera_error(err: BaseException) -> str:
    """What went wrong with a camera query, for the history: `no_snapshot` (no camera, or it gave no picture),
    `no_reference` (no candidate has a reference picture), else `ai_task_error`."""
    code = getattr(err, "code", None)
    if code in ("no_camera", "no_picture"):
        return "no_snapshot"
    if code == "no_reference":
        return "no_reference"
    return "ai_task_error"
