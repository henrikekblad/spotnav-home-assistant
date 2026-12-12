"""A fact beats a choice: the chosen car's own report that its plug went out (`identification.chosen_car_out`).

Seen on a zappi that two cars share. It is asked once a minute and does not always say that its plug went from one
car to the other. `missed_unplug.py` reads that from the session register, which says nothing while it stands at
zero: the charger idle, or only the short pulse after a plug-in. One morning:

| Time     | What happened                                                                              |
|----------|--------------------------------------------------------------------------------------------|
| 09:32:08 | The zappi reports a plug-in                                                                |
| 09:32:09 | The first car is chosen by its own plug sensor                                             |
| 09:33    | The plug goes to the second car; the zappi goes to "Waiting for EV", never "EV Disconnected" |
| 09:43:18 | The first car's own plug sensor goes off. Nothing happened: the first car stayed chosen    |

In eleven days the plug moved six times without the zappi saying so, three of them while it was not charging. Every
time the car that had been at the charger reported its plug out itself. A plug sensor also blipped off and on again
within seconds three times on a car that stayed plugged in, and one evening a car that was not at the charger
reported "in".
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.runtime import domain_data
from custom_components.spotnav.vehicles import vehicle_properties
from custom_components.spotnav.vehicles.identification import (
    ASK_AFTER_S,
    chosen_car_out,
    Evidence,
    LISTEN_FOR_S,
    METHOD_ANSWERED,
    METHOD_ASSUMED,
    METHOD_CAMERA,
    METHOD_LOCATION,
    METHOD_MANUAL,
    METHOD_ONLY_CANDIDATE,
    METHOD_PLUG_SENSOR,
    NEGATIVE_ELSEWHERE,
    OUT_HOLDS_S,
    OUT_READ,
    OUT_REOPEN,
    OUT_SWITCH,
    out_counts,
    STRONG,
    WEAK,
)
from custom_components.spotnav.vehicles.vehicle_refresh import limiter_for
from custom_components.spotnav.vehicles.vehicle_wake import WAKE_MIN_INTERVAL_S

from .test_fresh_read_at_plug_in import TESLA_CUSTOM, TeslaZappi
from .test_missed_unplug import MADE_UP, T_SWAP

pytestmark = pytest.mark.usefixtures("offline_relay")


# --------------------------------------------------------------------------------- the decision

DECIDED = datetime(2026, 12, 10, 9, 32, 9, tzinfo=timezone.utc)
OUT = datetime(2026, 12, 10, 9, 43, 18, tzinfo=timezone.utc)
READ = OUT + timedelta(seconds=1)
HELD = READ + timedelta(seconds=OUT_HOLDS_S)

SILENT = Evidence("second", None, None)
#: Its plug sensor changed to "in" at this plug-in: before the out or after it.
PLUGGED = Evidence("second", STRONG, None)
#: Its plug sensor has said "in" since before the plug-in, however often it was written again since.
OLD_IN = Evidence("second", WEAK, None)
ELSEWHERE = Evidence("second", STRONG, NEGATIVE_ELSEWHERE)
THIRD_PLUGGED = Evidence("third", STRONG, None)
THIRD_SILENT = Evidence("third", None, None)


def _out(**changes: Any) -> tuple[str | None, str | None]:
    """A car chosen by its own plug sensor in the automatic mode went out after it was chosen; the cars were read for
    it and the out has held."""
    facts: dict[str, Any] = {
        "automatic": True,
        "method": METHOD_PLUG_SENSOR,
        "decided_at": DECIDED,
        "out_at": OUT,
        "read_for": OUT,
        "read_at": READ,
        "now": HELD,
        "others": [PLUGGED],
    }
    facts.update(changes)
    return chosen_car_out(**facts)


@pytest.mark.parametrize(
    ("changes", "step"),
    [
        ({}, (OUT_SWITCH, "second")),
        # Only the chosen car's own out starts anything: while it says anything else, another car's "in" is nothing.
        ({"out_at": None}, (None, None)),
        ({"out_at": None, "read_for": None, "read_at": None, "others": [OLD_IN]}, (None, None)),
        # An out it had said before it was chosen was known then (a question swiped away keeps such a car).
        ({"out_at": DECIDED - timedelta(seconds=1), "read_for": None, "read_at": None}, (None, None)),
        ({"out_at": DECIDED, "read_for": None, "read_at": None}, (OUT_READ, None)),
        # Any choice no person made, and no other.
        ({"method": METHOD_LOCATION}, (OUT_SWITCH, "second")),
        ({"method": METHOD_CAMERA}, (OUT_SWITCH, "second")),
        ({"method": METHOD_ASSUMED}, (OUT_SWITCH, "second")),
        ({"method": METHOD_ANSWERED}, (None, None)),
        ({"method": METHOD_MANUAL}, (None, None)),
        ({"method": METHOD_ONLY_CANDIDATE}, (None, None)),
        ({"method": None}, (None, None)),
        # Always ask, a one-car charger, or no car connected.
        ({"automatic": False}, (None, None)),
        ({"automatic": False, "read_for": None, "read_at": None}, (None, None)),
        # First the cars are read, once for this out; then nothing until the out has held.
        ({"read_for": None, "read_at": None}, (OUT_READ, None)),
        ({"now": READ}, (None, None)),
        ({"now": HELD - timedelta(seconds=1)}, (None, None)),
        # A later out than the one the cars were read for (a blip came between) is read for again.
        ({"read_for": OUT - timedelta(hours=1), "read_at": OUT - timedelta(hours=1)}, (OUT_READ, None)),
        # Which car: one whose plug sensor changed to "in" at this plug-in. An "in" only written again is not it:
        # the fresh read writes it again for a car that is plugged in somewhere else.
        ({"others": [OLD_IN]}, (OUT_REOPEN, None)),
        ({"others": [OLD_IN, THIRD_PLUGGED]}, (OUT_SWITCH, "third")),
        ({"others": [SILENT]}, (OUT_REOPEN, None)),
        ({"others": []}, (OUT_REOPEN, None)),
        ({"others": [ELSEWHERE]}, (OUT_REOPEN, None)),
        ({"others": [PLUGGED, THIRD_SILENT]}, (OUT_SWITCH, "second")),
        ({"others": [ELSEWHERE, THIRD_PLUGGED]}, (OUT_SWITCH, "third")),
        ({"others": [SILENT, THIRD_SILENT]}, (OUT_REOPEN, None)),
        # Two cars that both say they are plugged in: the question decides.
        ({"others": [PLUGGED, THIRD_PLUGGED]}, (OUT_REOPEN, None)),
    ],
)
def test_the_chosen_cars_own_out_reads_the_cars_once_then_switches_or_reopens(
    changes: dict[str, Any], step: tuple[str | None, str | None]
) -> None:
    assert _out(**changes) == step


@pytest.mark.parametrize(
    ("changes", "counts"),
    [
        ({}, True),
        ({"out_at": DECIDED}, True),
        ({"out_at": DECIDED - timedelta(seconds=1)}, False),
        ({"out_at": None}, False),
        ({"decided_at": None}, False),
        ({"automatic": False}, False),
        ({"method": METHOD_ASSUMED}, True),
        ({"method": METHOD_ANSWERED}, False),
        ({"method": METHOD_MANUAL}, False),
        ({"method": METHOD_ONLY_CANDIDATE}, False),
    ],
)
def test_an_out_counts_only_against_a_car_no_person_chose_and_only_from_when_it_was_chosen(
    changes: dict[str, Any], counts: bool
) -> None:
    facts: dict[str, Any] = {"automatic": True, "method": METHOD_PLUG_SENSOR, "decided_at": DECIDED, "out_at": OUT}
    facts.update(changes)
    assert out_counts(**facts) is counts


# --------------------------------------------------------------------------------- a zappi and its cars


@pytest.fixture
async def zappi(hass: HomeAssistant, freezer: Any) -> TeslaZappi:
    """Two cars on the Tesla Custom Integration at a zappi; the first was plugged in an hour ago and chosen by its
    own plug sensor (`tests/test_fresh_read_at_plug_in.py`)."""
    return TeslaZappi(hass, freezer)


async def _says(zappi: TeslaZappi, name: str, plug: str) -> None:
    """One car's plug sensor as its integration writes it, and everything that starts: the reads too."""
    # The re-reads' limiter counts on a clock these tests do not move.
    limiter_for(zappi.hass).last_refresh_s.clear()
    zappi.car_reads(name, plug=plug)
    await zappi.hass.async_block_till_done(wait_background_tasks=True)


async def _held(zappi: TeslaZappi) -> None:
    await zappi.later(OUT_HOLDS_S)
    await zappi.hass.async_block_till_done(wait_background_tasks=True)


def _corrections(zappi: TeslaZappi) -> list[tuple[str, str]]:
    return [(item["vehicle_id"], item["method"]) for item in zappi.history()[-1]["corrections"]]


def _state(zappi: TeslaZappi) -> str:
    return zappi.identifier.dashboard()["state"]


# --------------------------------------------------------------------------------- the plug moved, unreported


async def test_the_chosen_car_saying_out_and_the_other_in_switches_with_no_question(zappi: TeslaZappi) -> None:
    """Four of the six moves: both cars say it within a second, the charger says nothing. Long after the half hour
    in which a decision by position or the camera is corrected."""
    await zappi.start()
    first, second = zappi.cars["First"], zappi.cars["Second"]
    assert zappi.car == first and zappi.identifier.method == METHOD_PLUG_SENSOR
    assert LISTEN_FOR_S < 3600, "an hour after the plug-in"
    rereads = len(zappi.rereads)
    await _says(zappi, "Second", "on")
    await zappi.later(120)
    assert zappi.car == first and _corrections(zappi) == [], "another car's in alone starts nothing"
    assert len(zappi.rereads) == rereads and zappi.presses == []

    await _says(zappi, "First", "off")
    assert len(zappi.rereads) > rereads, "the cars are re-read"
    assert zappi.car == first and _state(zappi) == "decided", "nothing until the out has held"
    await _held(zappi)

    assert zappi.car == second and zappi.identifier.method == METHOD_PLUG_SENSOR
    entry = zappi.history()[-1]
    assert (entry["vehicle_id"], entry["method"]) == (first, METHOD_PLUG_SENSOR), "the plug-in's first decision stays"
    assert _corrections(zappi) == [(second, METHOD_PLUG_SENSOR)]
    assert zappi.question() is None and len(zappi.history()) == 1
    assert zappi.identifier.confirms(second) and not zappi.identifier.claims(first)


async def test_the_case_from_the_hardware_switches_by_itself_a_minute_after_the_first_cars_out(
    zappi: TeslaZappi,
) -> None:
    """As it ran on a zappi and two cars: the first car chosen by its plug sensor eleven seconds after the plug-in,
    the plug moved within the minute, the second car's plug sensor changed to on 45 seconds after the plug-in, and
    the first car's went off at its next poll, eleven minutes after the plug-in."""
    await zappi.start(plugged=False)
    first, second = zappi.cars["First"], zappi.cars["Second"]
    await zappi.charger_says("EV Connected")
    await zappi.later(11)
    await _says(zappi, "First", "on")
    assert zappi.car == first and zappi.identifier.method == METHOD_PLUG_SENSOR
    await zappi.later(34)
    await _says(zappi, "Second", "on")
    await zappi.later(11 * 60 - 45)
    assert zappi.car == first and _corrections(zappi) == [], "the second car's in alone switches nothing"

    await _says(zappi, "First", "off")
    await zappi.later(OUT_HOLDS_S - 1)
    assert zappi.car == first and _state(zappi) == "decided"
    await zappi.later(1)
    await zappi.hass.async_block_till_done(wait_background_tasks=True)
    assert zappi.car == second and zappi.identifier.method == METHOD_PLUG_SENSOR
    assert _corrections(zappi) == [(second, METHOD_PLUG_SENSOR)]
    await zappi.later(ASK_AFTER_S + 60)
    assert zappi.question() is None and zappi.presses == []


async def test_the_other_cars_in_comes_only_from_the_fresh_read(zappi: TeslaZappi) -> None:
    """One of the six: the car that left said out nine minutes after the move, and the car at the charger said
    nothing until it was read. Both cars may be read here; the car that said out answers "out" again, and the other
    car's plug sensor changes to "in" by the read."""
    await zappi.start()
    await zappi.opt_in("First")
    await zappi.opt_in("Second")
    zappi.now["First"] = {"plug": "off"}
    zappi.now["Second"] = {"plug": "on"}
    await _says(zappi, "First", "off")
    assert sorted(zappi.presses) == sorted(zappi.buttons.values())
    record = zappi.last_read("Second")
    assert record is not None and record["integration"] == TESLA_CUSTOM and record["result"] == "ok"
    assert record["occasion"].startswith("plug_out:")
    assert zappi.car == zappi.cars["First"], "nothing until the out has held"
    await _held(zappi)
    assert zappi.car == zappi.cars["Second"] and _corrections(zappi) == [(zappi.cars["Second"], METHOD_PLUG_SENSOR)]
    assert zappi.question() is None and len(zappi.presses) == 2


async def test_the_plan_follows_the_new_car_with_its_own_target(zappi: TeslaZappi) -> None:
    """The switch is the settings write every decision makes: the plan is the new car's, to its own target."""
    await zappi.start()
    store = domain_data(zappi.hass).decision_store
    second = zappi.cars["Second"]
    await vehicle_properties.async_update_vehicle_properties(
        zappi.hass, store, second, {vehicle_properties.KEY_TARGET: 60.0}
    )
    settings = domain_data(zappi.hass).auto_store.settings(zappi.entry.entry_id)
    assert (settings.target.vehicle_id, settings.target.target_percent) == (zappi.cars["First"], 80.0)
    await _says(zappi, "Second", "on")
    await _says(zappi, "First", "off")
    await _held(zappi)
    settings = domain_data(zappi.hass).auto_store.settings(zappi.entry.entry_id)
    assert (settings.target.vehicle_id, settings.target.target_percent) == (second, 60.0)
    assert vehicle_properties.resolved_vehicle_id(zappi.hass, zappi.entry.entry_id) == second


async def test_the_chosen_car_is_not_confirmed_from_the_moment_its_out_is_seen_and_a_blip_brings_that_back(
    zappi: TeslaZappi,
) -> None:
    """A start in the car and a limit raise go only to the car `confirms` names (`vehicle_charge_start.car_here`).
    The chosen car is that car no longer once its out is seen, not only once the out has held a minute."""
    await zappi.start()
    first, second = zappi.cars["First"], zappi.cars["Second"]
    await _says(zappi, "Second", "on")
    assert zappi.identifier.confirms(first), "another car's in alone changes nothing"

    await _says(zappi, "First", "off")
    assert zappi.car == first and _state(zappi) == "decided", "nothing is switched or asked yet"
    assert not zappi.identifier.confirms(first), "at the out, before it has held"
    await zappi.later(5)
    await _says(zappi, "First", "on")
    assert zappi.identifier.confirms(first), "a blip: the car is confirmed again"
    await _held(zappi)
    assert zappi.car == first and zappi.identifier.confirms(first)

    await zappi.later(600)
    await _says(zappi, "First", "off")
    assert not zappi.identifier.confirms(first)
    await zappi.later(OUT_HOLDS_S - 1)
    assert zappi.car == first and not zappi.identifier.confirms(first) and not zappi.identifier.confirms(second)
    await zappi.later(1)
    await zappi.hass.async_block_till_done(wait_background_tasks=True)
    assert zappi.car == second and zappi.identifier.confirms(second) and not zappi.identifier.confirms(first)


# --------------------------------------------------------------------------------- a blip


async def test_a_plug_sensor_that_blips_off_and_on_costs_one_read_and_changes_nothing(zappi: TeslaZappi) -> None:
    """Three times in eleven days: a car that stayed plugged in said out and, seconds later, in again."""
    await zappi.start()
    await zappi.opt_in("First")
    first = zappi.cars["First"]
    await _says(zappi, "First", "off")
    assert zappi.presses == [zappi.buttons["First"]], "the other car reads asleep and did not opt in"
    await zappi.later(5)
    await _says(zappi, "First", "on")
    await _held(zappi)
    await zappi.later(ASK_AFTER_S + 60)
    assert zappi.car == first and zappi.identifier.method == METHOD_PLUG_SENSOR
    assert _state(zappi) == "decided" and _corrections(zappi) == [] and zappi.question() is None

    # Again ten minutes later: inside the half hour kept between a car's reads, so no read at all.
    await zappi.later(600)
    await _says(zappi, "First", "off")
    await zappi.later(5)
    await _says(zappi, "First", "on")
    await _held(zappi)
    assert zappi.presses == [zappi.buttons["First"]]
    assert zappi.car == first and _corrections(zappi) == [] and zappi.question() is None

    # And an out that holds after the blips is acted on.
    await zappi.later(WAKE_MIN_INTERVAL_S)
    await _says(zappi, "First", "off")
    assert zappi.presses == [zappi.buttons["First"]] * 2
    await _held(zappi)
    assert _state(zappi) == "waiting" and zappi.identifier.method == METHOD_ASSUMED


async def test_the_read_answering_in_ends_it(zappi: TeslaZappi) -> None:
    """The car's sensor says out and the car, read at once, says it is plugged in."""
    await zappi.start()
    await zappi.opt_in("First")
    zappi.now["First"] = {"plug": "on"}
    await _says(zappi, "First", "off")
    assert zappi.presses == [zappi.buttons["First"]]
    await _held(zappi)
    assert zappi.car == zappi.cars["First"] and _corrections(zappi) == [] and zappi.question() is None


# --------------------------------------------------------------------------------- no other car says in


async def test_with_two_cars_and_the_other_silent_the_question_comes_back_after_the_wait(zappi: TeslaZappi) -> None:
    """The chosen car is ruled out by its own report and one car is left, which said nothing. It is not taken, as
    `decide` would at a plug-in: a choice made on evidence is not overruled by a car with none, and an unplug the car
    reported late would move the plan to a car that is not there."""
    await zappi.start()
    first, second = zappi.cars["First"], zappi.cars["Second"]
    await _says(zappi, "First", "off")
    assert zappi.presses == [], "both read asleep and neither opted in"
    await _held(zappi)
    assert zappi.car == first and _state(zappi) == "waiting" and zappi.identifier.method == METHOD_ASSUMED
    assert _corrections(zappi) == [] and zappi.question() is None
    verdicts = {item["vehicle_id"]: item["verdict"] for item in zappi.history()[-1]["evidence"]}
    assert verdicts[first] == "not_plugged_in"
    await zappi.later(ASK_AFTER_S - 5)
    assert zappi.car == first and zappi.question() is None
    await zappi.later(10)
    assert _state(zappi) == "asking" and zappi.question() is not None
    assert zappi.car == first and _corrections(zappi) == [], "the question decides"

    # The car at the charger says so before anybody answers: its plug sensor changes to "in".
    await _says(zappi, "Second", "on")
    assert zappi.car == second and zappi.identifier.method == METHOD_PLUG_SENSOR
    assert _corrections(zappi) == [(second, METHOD_PLUG_SENSOR)] and _state(zappi) == "decided"


async def test_with_two_cars_an_in_the_fresh_read_only_writes_again_is_not_switched_to(zappi: TeslaZappi) -> None:
    """The second car has said "in" since before this plug-in: it is plugged in somewhere else (at work, at a second
    wallbox). The first car's out reads it afresh, which writes its "in" again. That is no car that came."""
    await zappi.start(plugged=False)
    await _says(zappi, "Second", "on")
    await zappi.later(3600)
    await zappi.plug_in("First")
    await zappi.later(3600)
    first = zappi.cars["First"]
    assert zappi.car == first and zappi.identifier.method == METHOD_PLUG_SENSOR
    await zappi.opt_in("Second")
    zappi.now["Second"] = {"plug": "on"}
    await _says(zappi, "First", "off")
    assert zappi.presses == [zappi.buttons["Second"]], "its in is written again after the out"
    await _held(zappi)
    assert zappi.car == first and _state(zappi) == "waiting" and _corrections(zappi) == []
    await zappi.later(ASK_AFTER_S + 5)
    assert _state(zappi) == "asking" and zappi.question() is not None
    assert zappi.car == first and _corrections(zappi) == []


async def test_with_three_cars_and_none_saying_in_the_question_comes_back_after_the_wait(zappi: TeslaZappi) -> None:
    await zappi.start(third=True)
    first, second = zappi.cars["First"], zappi.cars["Second"]
    await _says(zappi, "First", "off")
    await _held(zappi)
    assert _state(zappi) == "waiting" and zappi.identifier.method == METHOD_ASSUMED
    assert zappi.car == first, "the question decides; until then the car stays"
    assert not zappi.identifier.claims(first), "no other charger is told this car is here"
    assert zappi.question() is None
    await zappi.later(ASK_AFTER_S - 5)
    assert zappi.question() is None
    await zappi.later(10)
    assert _state(zappi) == "asking" and zappi.question() is not None
    order = [item["vehicle_id"] for item in zappi.identifier.dashboard()["candidates"]]
    assert order[-1] == first, "the car that said out is ruled out"

    # The car at the charger says so before anybody answers.
    await _says(zappi, "Second", "on")
    assert zappi.car == second and zappi.identifier.method == METHOD_PLUG_SENSOR
    assert _corrections(zappi) == [(second, METHOD_PLUG_SENSOR)] and _state(zappi) == "decided"


async def test_with_three_cars_an_in_written_again_after_the_out_brings_the_question(zappi: TeslaZappi) -> None:
    """The second car has said "in" since before this plug-in (it was at the charger before, or is plugged in
    somewhere else). Written again after the first car's out, by its own poll, it is still no change."""
    await zappi.start(plugged=False, third=True)
    await _says(zappi, "Second", "on")
    await zappi.later(3600)
    await zappi.plug_in("First")
    await zappi.later(3600)
    first = zappi.cars["First"]
    assert zappi.car == first and zappi.identifier.method == METHOD_PLUG_SENSOR
    await _says(zappi, "Second", "on")
    await zappi.later(60)
    await _says(zappi, "First", "off")
    await zappi.later(OUT_HOLDS_S - 10)
    await _says(zappi, "Second", "on")
    await zappi.later(10)
    assert zappi.car == first and _state(zappi) == "waiting" and _corrections(zappi) == []
    await zappi.later(ASK_AFTER_S + 5)
    assert _state(zappi) == "asking" and zappi.car == first and _corrections(zappi) == []


async def test_with_three_cars_an_in_said_only_before_the_out_brings_the_question(zappi: TeslaZappi) -> None:
    await zappi.start(plugged=False, third=True)
    await _says(zappi, "Second", "on")
    await zappi.later(3600)
    await zappi.plug_in("First")
    await zappi.later(3600)
    await _says(zappi, "Second", "on")
    await zappi.later(60)
    await _says(zappi, "First", "off")
    await _held(zappi)
    assert zappi.car == zappi.cars["First"] and _state(zappi) == "waiting"
    await zappi.later(ASK_AFTER_S + 5)
    assert _state(zappi) == "asking" and _corrections(zappi) == []


# --------------------------------------------------------------------------------- where nothing happens


async def test_a_persons_answer_is_never_overruled(zappi: TeslaZappi) -> None:
    await zappi.start()
    first = zappi.cars["First"]
    assert await zappi.identifier.async_answer(first)
    assert zappi.identifier.method == METHOD_ANSWERED
    await _says(zappi, "Second", "on")
    await _says(zappi, "First", "off")
    assert zappi.identifier.confirms(first), "a person's answer stays confirmed too"
    await _held(zappi)
    await zappi.later(ASK_AFTER_S + 60)
    assert zappi.car == first and zappi.identifier.method == METHOD_ANSWERED
    assert zappi.presses == [] and _state(zappi) == "decided"
    assert _corrections(zappi) == [(first, METHOD_ANSWERED)]


async def test_a_car_chosen_by_hand_in_the_settings_is_never_overruled(zappi: TeslaZappi) -> None:
    await zappi.start()
    second = zappi.cars["Second"]
    await domain_data(zappi.hass).auto_store.async_update(
        zappi.entry.entry_id, mutate=lambda settings: replace(settings, target=replace(settings.target, vehicle_id=second))
    )
    await zappi.hass.async_block_till_done()
    assert zappi.identifier.method == METHOD_MANUAL
    await _says(zappi, "Second", "on")
    await zappi.later(60)
    await _says(zappi, "Second", "off")
    await _held(zappi)
    assert zappi.car == second and zappi.identifier.method == METHOD_MANUAL and _state(zappi) == "decided"


async def test_under_always_ask_a_car_kept_by_a_swipe_stays(zappi: TeslaZappi) -> None:
    """Always ask never switches by itself."""
    await zappi.start(identify="ask")
    first = zappi.cars["First"]
    assert _state(zappi) == "asking"
    zappi.hass.bus.async_fire("mobile_app_notification_cleared", {"tag": zappi.identifier.tag})
    await zappi.hass.async_block_till_done()
    assert zappi.identifier.method == METHOD_ASSUMED and _state(zappi) == "decided"
    await _says(zappi, "Second", "on")
    await _says(zappi, "First", "off")
    await _held(zappi)
    assert zappi.car == first and _state(zappi) == "decided" and zappi.presses == []


async def test_a_car_kept_by_a_swipe_in_the_automatic_mode_is_overruled_by_its_own_out(zappi: TeslaZappi) -> None:
    """Nobody answered: the car was kept, not chosen by a person. An out it had said before the swipe is old."""
    await zappi.start(plugged=False, third=True)
    await zappi.charger_says("EV Connected")
    first, second = zappi.cars["First"], zappi.cars["Second"]
    await zappi.later(ASK_AFTER_S + 5)
    assert _state(zappi) == "asking"
    zappi.hass.bus.async_fire("mobile_app_notification_cleared", {"tag": zappi.identifier.tag})
    await zappi.hass.async_block_till_done()
    assert zappi.identifier.method == METHOD_ASSUMED and _state(zappi) == "decided" and zappi.car == first
    await zappi.later(3600)
    await _says(zappi, "Second", "on")
    await _says(zappi, "First", "on")
    await zappi.later(60)
    assert zappi.car == first, "two cars saying in start nothing"
    await _says(zappi, "First", "off")
    await _held(zappi)
    assert zappi.car == second and _corrections(zappi) == [(second, METHOD_PLUG_SENSOR)]


async def test_an_off_written_again_on_the_chosen_car_starts_nothing(zappi: TeslaZappi) -> None:
    """The first car said out, nobody answered the question that followed and it was swiped away: the car is kept.
    Its integration writes the same "off" again at every poll after that. Only a change is an out: an "off" written
    again reads no car, reopens nothing and asks nothing, poll after poll."""
    await zappi.start()
    first = zappi.cars["First"]
    await _says(zappi, "First", "off")
    await _held(zappi)
    await zappi.later(ASK_AFTER_S + 5)
    assert _state(zappi) == "asking"
    zappi.hass.bus.async_fire("mobile_app_notification_cleared", {"tag": zappi.identifier.tag})
    await zappi.hass.async_block_till_done()
    assert zappi.identifier.method == METHOD_ASSUMED and _state(zappi) == "decided" and zappi.car == first
    await zappi.opt_in("First")
    await zappi.opt_in("Second")
    await zappi.later(WAKE_MIN_INTERVAL_S)
    rereads = len(zappi.rereads)
    plug = zappi.hass.states.get(zappi.plugs["First"])
    changed, reported = plug.last_changed, plug.last_reported

    for _ in range(3):
        await zappi.later(660)
        await _says(zappi, "First", "off")
        plug = zappi.hass.states.get(zappi.plugs["First"])
        assert plug.last_reported > reported and plug.last_changed == changed, "written again, not changed"
        reported = plug.last_reported
        await _held(zappi)
        await zappi.later(ASK_AFTER_S + 5)
        assert len(zappi.rereads) == rereads and zappi.presses == [], "no car is read"
        assert _state(zappi) == "decided" and zappi.identifier.method == METHOD_ASSUMED and zappi.car == first
    assert _corrections(zappi) == [] and len(zappi.history()) == 1


async def test_nothing_while_the_charger_says_the_plug_is_out(zappi: TeslaZappi) -> None:
    """The charger reported the unplug itself: the short unplug's own rules hold, and the unplug ends the plug-in."""
    await zappi.start()
    await zappi.charger_says("EV Disconnected")
    await _says(zappi, "First", "off")
    assert zappi.presses == [] and zappi.car == zappi.cars["First"]
    await zappi.later(600)
    assert zappi.car == zappi.cars["First"] and zappi.identifier.dashboard() is None


async def test_an_out_said_before_the_session_register_falls_reads_the_cars_and_the_made_up_plug_in_decides(
    zappi: TeslaZappi,
) -> None:
    """The swap within the minute while the zappi had charged (`tests/test_missed_unplug_identification.py`), with
    three cars: the car that left says so half a minute before the register gives the swap away. Its out reads the
    two cars that may have come; the plug-in then made up for the unplug reads none, and finds the answer."""
    await zappi.start(third=True)
    await zappi.opt_in("Second")
    await zappi.opt_in("Third")
    zappi.now["Second"] = {"plug": "on"}
    zappi.freezer.move_to(T_SWAP - timedelta(seconds=60))
    await zappi.report("9.91")
    await zappi.later(29)
    await _says(zappi, "First", "off")
    assert sorted(zappi.presses) == sorted([zappi.buttons["Second"], zappi.buttons["Third"]])
    assert zappi.car == zappi.cars["First"]
    await zappi.later(31)
    await zappi.report("0")
    await zappi.settle()
    await zappi.hass.async_block_till_done(wait_background_tasks=True)
    assert zappi.connections()[-2:] == MADE_UP
    entry = zappi.history()[-1]
    assert entry["trigger"] == "replug" and entry["vehicle_id"] == zappi.cars["Second"]
    assert zappi.car == zappi.cars["Second"] and zappi.identifier.method == METHOD_PLUG_SENSOR
    await _held(zappi)
    assert len(zappi.presses) == 2 and zappi.question() is None and entry["corrections"] == []


# --------------------------------------------------------------------------------- a charger that reports its unplugs


def test_only_a_charger_that_can_miss_a_plug_move_is_flagged() -> None:
    """The zappi reports once a minute; the others report an unplug themselves, and an OCPP charger has no profile."""
    from custom_components.spotnav.execution.charger_profiles import _PROFILES, profile_for

    flagged = {profile.platform for profile in _PROFILES if profile.plug_moves_unreported}
    assert flagged == {"myenergi"}
    assert profile_for("ocpp") is None


async def test_a_car_saying_out_at_a_charger_that_reports_its_unplugs_is_not_asked_about(
    zappi: TeslaZappi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen on an OCPP charger: it read connected (Finishing) all evening while the chosen car's own plug sensor, a
    sleeping car's cloud reading, went from unknown to off for three minutes. The charger would have reported an
    unplug, so nothing is read, the car stays chosen and confirmed, and no question comes."""
    from custom_components.spotnav.execution import charger_profiles
    from custom_components.spotnav.vehicles import identification

    await zappi.start()
    profile = charger_profiles.profile_for(zappi.identifier._controller.adapter.platform)
    assert profile is not None and profile.plug_moves_unreported
    monkeypatch.setattr(identification, "profile_for", lambda _platform: replace(profile, plug_moves_unreported=False))
    first = zappi.cars["First"]
    await _says(zappi, "First", "off")
    assert zappi.presses == []
    await _held(zappi)
    await zappi.later(ASK_AFTER_S + 10)
    assert zappi.car == first and _state(zappi) == "decided" and zappi.question() is None
    assert _corrections(zappi) == [] and zappi.identifier.confirms(first)
