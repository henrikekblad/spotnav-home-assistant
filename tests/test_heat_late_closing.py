"""A closing of SpotNav's that lands late on relay A or on SG Ready's contact B (`heat/control.py`, the module's rule
4): never taken for someone else's and left closed. The closing is kept for `LATE` while its contact reads, over a
restart and with control off, and so is a hold that ended on an "open" reading nobody answered for. A and B are never
closed together meanwhile. Every write goes to a fake switch service in the test; nothing reaches a device.

Nothing here imports what only the fixed control has, so each test runs on older code and shows what that does."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from custom_components.spotnav.const import CONF_HEAT
from custom_components.spotnav.heat.control import OPEN_TRIES, READ_BACK, HeatControl
from custom_components.spotnav.loads.hold import LATE

from .test_heat_control_sg_ready import A, B, Contacts, _plan, _running

pytestmark = pytest.mark.usefixtures("offline_relay")

SEC = timedelta(seconds=1)
MIN = timedelta(minutes=1)
H = timedelta(hours=1)
#: The control's own figures (`LATE_UNREAD`, `REOPEN_WITHIN`, `REOPEN_TRIES`), written out so that these tests run,
#: and show what happens, on a version that has none of them.
LATE_UNREAD = timedelta(days=1)
REOPEN_WITHIN = timedelta(minutes=5)
REOPEN_TRIES = 3

#: Each contact with the plan's action that closes it.
ROLES = pytest.mark.parametrize(("contact", "action"), [(A, "lower"), (B, "preheat")], ids=["A", "B"])


class Looks:
    """Looks every 30 s from `at`, the plan made anew at each: `action` in the running hour while `planned`."""

    def __init__(self, control: HeatControl, at: datetime, action: str, freezer: Any = None) -> None:
        self.control, self.at, self.action, self.planned = control, at, action, True
        #: Where given, Home Assistant's own clock follows the looks (the stop reads that one).
        self.freezer = freezer

    async def look(self) -> None:
        if self.freezer is not None:
            self.freezer.move_to(self.at)
        _plan(self.control, self.at, {0: self.action, 1: self.action} if self.planned else {})
        await self.control.async_look(self.at)

    async def go(self, for_: timedelta, step: timedelta = 30 * SEC) -> None:
        end = self.at + for_
        while self.at < end:
            self.at += step
            await self.look()

    def restart(self, kept: Any) -> None:
        """Home Assistant starts again with `kept` as the store held it."""
        self.control.halt()
        fresh = HeatControl(self.control.hass, self.control.shadow)
        fresh._restore(json.loads(json.dumps(kept)))  # noqa: SLF001
        fresh._loaded = True  # noqa: SLF001
        self.control = fresh


async def _unseen_closing(hass: HomeAssistant, freezer: Any, contact: str, action: str) -> tuple[Any, Looks, Contacts]:
    """The closing is written and never shows; SpotNav gives it up and its opening is not seen either (the contact
    reads open all along). The plan has no lowered or raised hour after that."""
    site, control, contacts, now = await _running(hass, freezer, {0: action, 1: action})
    looks = Looks(control, now, action)
    contacts.ignore.add(contact)
    await looks.look()
    assert contacts.calls == [(contact, "on")]
    await looks.go(READ_BACK + MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off")] and not control.held and not control.raised
    looks.planned = False
    contacts.ignore.clear()
    return site, looks, contacts


def _held(control: HeatControl, contact: str) -> bool:
    return control.held if contact == A else control.raised


@ROLES
@pytest.mark.parametrize("away", [8 * MIN, 30 * MIN])
async def test_a_closing_that_lands_long_after_it_was_given_up_is_opened(
    hass: HomeAssistant, freezer, contact: str, action: str, away: timedelta
) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, contact, action)
    await looks.go(away)
    hass.states.async_set(contact, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off"), (contact, "off")] and contacts.pair == (0, 0)
    assert not _held(looks.control, contact) and not contacts.both_on
    assert f"own_late_close{'' if contact == A else '_b'}" in [item["what"] for item in looks.control.log]


async def test_a_late_closing_is_opened_with_control_turned_off(hass: HomeAssistant, freezer) -> None:
    site, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    contacts.ignore.add(A)
    await looks.look()
    await looks.go(MIN)
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {**site.data[CONF_HEAT], "control_enabled": False}})
    await looks.go(2 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off")] and not control.held
    contacts.ignore.clear()
    hass.states.async_set(A, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.pair == (0, 0) and not control.held
    assert control.status()["state"] == "off"


@ROLES
async def test_a_late_closing_is_kept_over_the_stop_and_opened_after_the_start(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: action, 1: action})
    looks = Looks(control, now, action)
    contacts.ignore.add(contact)
    await looks.look()
    looks.at += MIN
    # The stop's opening is not seen either: the contact reads open, as it has all along.
    await control.async_shutdown()
    kept = control._data()  # noqa: SLF001
    assert kept["held" if contact == A else "raised"] is False and list(kept["late"]) == [contact]
    looks.restart(kept)
    looks.planned = False
    contacts.ignore.clear()
    await looks.go(2 * MIN)
    hass.states.async_set(contact, "on")
    await looks.go(2 * MIN)
    assert contacts.calls[-1] == (contact, "off") and contacts.pair == (0, 0) and not _held(looks.control, contact)
    looks.control.halt()


@ROLES
async def test_an_old_open_as_the_first_reading_after_a_crash_is_not_the_closings_end(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    # Home Assistant is killed right after the closing went out. At the start the contact first shows its old
    # "off", and the closing 45 s later.
    _site_, control, contacts, now = await _running(hass, freezer, {0: action, 1: action})
    looks = Looks(control, now, action)
    contacts.ignore.add(contact)
    await looks.look()
    kept = control._data()  # noqa: SLF001
    assert kept["held" if contact == A else "raised"] is True
    looks.restart(kept)
    looks.planned = False
    contacts.ignore.clear()
    looks.at += 2 * MIN
    await looks.look()
    # One opening is sent whatever it reads: that reading may be an old one.
    assert not _held(looks.control, contact) and contacts.calls == [(contact, "on"), (contact, "off")]
    await looks.go(30 * SEC)
    hass.states.async_set(contact, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off"), (contact, "off")] and contacts.pair == (0, 0)
    assert not _held(looks.control, contact)
    looks.control.halt()


@ROLES
async def test_an_old_open_after_the_contact_did_not_read_is_not_the_holds_end(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    # Held and read back; the contact is unavailable for five minutes and comes back with a stale "off" before it
    # shows what it is. No command of SpotNav's is lost.
    _site_, control, contacts, now = await _running(hass, freezer, {0: action, 1: action})
    looks = Looks(control, now, action)
    await looks.look()
    await looks.go(5 * MIN)
    assert _held(control, contact) and contacts.calls == [(contact, "on")]
    hass.states.async_set(contact, "unavailable")
    await looks.go(5 * MIN)
    hass.states.async_set(contact, "off")
    await looks.go(30 * SEC)
    # One opening is sent whatever it reads.
    assert not _held(control, contact) and contacts.calls == [(contact, "on"), (contact, "off")]
    looks.planned = False
    # A contact that dropped that opening too shows closed again: SpotNav's, in the minutes after it.
    hass.states.async_set(contact, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off"), (contact, "off")] and contacts.pair == (0, 0)
    assert not contacts.both_on


@ROLES
async def test_a_contact_closed_by_hand_long_after_such_a_return_is_someone_elses(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    # The same return with an "off" that is true; twenty minutes later someone closes the contact: theirs. (No hour
    # in which every closing is SpotNav's follows a return.)
    _site_, control, contacts, now = await _running(hass, freezer, {0: action, 1: action})
    looks = Looks(control, now, action)
    await looks.look()
    await looks.go(5 * MIN)
    hass.states.async_set(contact, "unavailable")
    await looks.go(5 * MIN)
    hass.states.async_set(contact, "off")
    looks.planned = False
    await looks.go(20 * MIN)
    hass.states.async_set(contact, "on")
    await looks.go(5 * MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off")] and contacts.state(contact) == "on"


async def test_the_other_contact_waits_minutes_not_an_hour_after_such_a_return(hass: HomeAssistant, freezer) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    await looks.look()
    await looks.go(5 * MIN)
    hass.states.async_set(A, "unavailable")
    await looks.go(5 * MIN)
    hass.states.async_set(A, "off")
    looks.action = "preheat"
    await looks.go(4 * MIN)
    assert (B, "on") not in contacts.calls
    await looks.go(3 * MIN)
    assert contacts.calls[-1] == (B, "on") and contacts.pair == (0, 1) and not contacts.both_on


@ROLES
async def test_a_late_closings_time_counts_only_while_the_contact_reads(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, contact, action)
    hass.states.async_set(contact, "unavailable")
    await looks.go(30 * MIN, 5 * MIN)
    kept = json.dumps(looks.control._data())  # noqa: SLF001
    await looks.go(LATE, 5 * MIN)
    # Nothing was stored anew at each look while it did not read.
    assert json.dumps(looks.control._data()) == kept  # noqa: SLF001
    hass.states.async_set(contact, "on")
    await looks.go(2 * MIN)
    assert contacts.calls[-1] == (contact, "off") and contacts.calls.count((contact, "off")) == 2 and contacts.pair == (0, 0)


@ROLES
async def test_a_late_closing_ends_on_a_contact_that_drops_out_every_twenty_minutes(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    # The contact reads for twenty minutes and is away for two, on and on: its readable time adds up to the hour.
    _site_, looks, contacts = await _unseen_closing(hass, freezer, contact, action)
    for _ in range(4):
        hass.states.async_set(contact, "off")
        await looks.go(20 * MIN)
        hass.states.async_set(contact, "unavailable")
        await looks.go(2 * MIN)
    hass.states.async_set(contact, "off")
    await looks.go(MIN)
    # Over: a closed contact now is someone else's, and the other contact may close again.
    hass.states.async_set(contact, "on")
    await looks.go(5 * MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off")] and contacts.state(contact) == "on"


async def test_the_day_a_late_closings_contact_has_not_read_is_kept_over_a_restart(hass: HomeAssistant, freezer) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    hass.states.async_set(A, "unavailable")
    await looks.go(20 * H, 10 * MIN)
    looks.restart(looks.control._data())  # noqa: SLF001
    await looks.go(5 * H, 10 * MIN)
    # A day in all: forgotten, so a closed contact after that is someone else's.
    hass.states.async_set(A, "on")
    await looks.go(5 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off")] and contacts.state(A) == "on"
    looks.control.halt()


@ROLES
async def test_a_late_closing_is_forgotten_after_its_time_and_after_a_day_unread(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, contact, action)
    await looks.go(LATE + MIN, MIN)
    assert looks.control.late == {}
    # A closed contact after that is someone else's, as it always was: never opened.
    hass.states.async_set(contact, "on")
    await looks.go(5 * MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off")] and contacts.state(contact) == "on"


async def test_a_late_closing_whose_contact_stays_away_for_a_day_is_forgotten(hass: HomeAssistant, freezer) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    hass.states.async_set(A, "unavailable")
    await looks.go(LATE_UNREAD - 10 * MIN, 10 * MIN)
    assert list(looks.control.late) == [A]
    await looks.go(20 * MIN, 10 * MIN)
    assert looks.control.late == {}


async def test_b_never_closes_while_a_closing_of_a_may_still_land(hass: HomeAssistant, freezer) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    # The plan raises now; raising waits, and A's closing lands under it.
    looks.action, looks.planned = "preheat", True
    await looks.go(10 * MIN)
    assert (B, "on") not in contacts.calls
    hass.states.async_set(A, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and not contacts.both_on


async def test_a_never_closes_while_a_closing_of_b_may_still_land(hass: HomeAssistant, freezer) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, B, "preheat")
    looks.action, looks.planned = "lower", True
    await looks.go(10 * MIN)
    assert (A, "on") not in contacts.calls
    hass.states.async_set(B, "on")
    await looks.go(2 * MIN)
    assert contacts.calls[:3] == [(B, "on"), (B, "off"), (B, "off")] and not contacts.both_on


async def test_the_opening_of_a_late_closing_is_tried_again_and_then_it_is_someone_elses(hass: HomeAssistant, freezer) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    await looks.go(8 * MIN)
    # It lands, and something holds it closed against every opening (an automation, a wall switch).
    contacts.ignore.add(A)
    hass.states.async_set(A, "on")
    await looks.go(40 * MIN)
    assert contacts.calls.count((A, "off")) == 1 + OPEN_TRIES and contacts.state(A) == "on"
    control = looks.control
    assert not control.held and control.paused_reason in ("no_read_back", "foreign_change")
    assert "foreign_close" in [item["what"] for item in control.log]


async def test_one_lost_opening_of_a_late_closing_does_not_leave_it_closed(hass: HomeAssistant, freezer) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    await looks.go(8 * MIN)
    contacts.ignore.add(A)
    hass.states.async_set(A, "on")
    await looks.go(MIN)
    contacts.ignore.clear()
    await looks.go(10 * MIN)
    assert contacts.pair == (0, 0) and not looks.control.held


async def test_a_closing_by_an_automation_after_the_late_one_was_opened_is_not_fought(hass: HomeAssistant, freezer) -> None:
    _site_, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "id": "own_relay",
                    "alias": "Eget relä efter pris",
                    "triggers": [{"trigger": "state", "entity_id": "binary_sensor.dyrt"}],
                    "actions": [{"action": "switch.turn_on", "target": {"entity_id": A}}],
                }
            ]
        },
    )
    await hass.async_block_till_done()
    hass.states.async_set(A, "on")
    await looks.go(2 * MIN)
    # SpotNav's own closing, late: opened, automation or not.
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.pair == (0, 0)
    # The automation's own closing, once the minutes after SpotNav's opening are over, is never touched.
    await looks.go(REOPEN_WITHIN + MIN)
    hass.states.async_set(A, "on")
    await looks.go(10 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.state(A) == "on"


async def test_a_checks_closing_that_lands_late_is_opened(hass: HomeAssistant, freezer) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {})
    looks = Looks(control, now, "lower")
    looks.planned = False
    # The check closes A by the same write as the plan does.
    contacts.ignore.add(A)
    await control._async_write(True, now, why="check")  # noqa: SLF001
    await looks.go(READ_BACK + MIN)
    assert contacts.calls == [(A, "on"), (A, "off")] and not control.held
    contacts.ignore.clear()
    await looks.go(8 * MIN)
    hass.states.async_set(A, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.pair == (0, 0)


async def test_a_closing_that_read_back_and_was_opened_keeps_nothing(hass: HomeAssistant, freezer) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: "lower"})
    looks = Looks(control, now, "lower")
    await looks.look()
    assert control.held and control.late == {} and control._data()["late"] == {}  # noqa: SLF001
    looks.at += 50 * MIN
    looks.planned = False
    await looks.look()
    assert contacts.calls == [(A, "on"), (A, "off")] and control.late == {}


# ------------------------------------------------------------------------------------------------ an opening lost
# A contact that shows the opening when it is sent and drops the command (the owner's choice of 2026-11-29).


async def _echoed_opening(hass: HomeAssistant, freezer: Any, contact: str, action: str) -> tuple[Any, Looks, Contacts]:
    """Held and read back; the plan ends and the opening "reads back" at once, though the contact stays closed."""
    site, control, contacts, now = await _running(hass, freezer, {0: action, 1: action})
    looks = Looks(control, now, action)
    await looks.look()
    await looks.go(50 * MIN, 5 * MIN)
    assert _held(control, contact) and contacts.calls == [(contact, "on")]
    looks.planned = False
    await looks.go(30 * SEC)
    assert contacts.calls == [(contact, "on"), (contact, "off")] and not _held(control, contact)
    return site, looks, contacts


@ROLES
async def test_a_closed_reading_minutes_after_the_opening_read_back_is_opened_again(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    _site_, looks, contacts = await _echoed_opening(hass, freezer, contact, action)
    await looks.go(30 * SEC)
    # Its next poll shows what it is: still closed.
    hass.states.async_set(contact, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off"), (contact, "off")] and contacts.pair == (0, 0)
    assert f"own_open_lost{'' if contact == A else '_b'}" in [item["what"] for item in looks.control.log]


@ROLES
async def test_a_closed_reading_after_those_minutes_is_someone_elses(
    hass: HomeAssistant, freezer, contact: str, action: str
) -> None:
    _site_, looks, contacts = await _echoed_opening(hass, freezer, contact, action)
    await looks.go(REOPEN_WITHIN + 30 * SEC)
    hass.states.async_set(contact, "on")
    await looks.go(5 * MIN)
    assert contacts.calls == [(contact, "on"), (contact, "off")] and contacts.state(contact) == "on"


async def test_b_that_closes_after_each_opening_is_opened_a_few_times_only(hass: HomeAssistant, freezer) -> None:
    _site_, looks, contacts = await _echoed_opening(hass, freezer, B, "preheat")
    for _ in range(40):
        if contacts.state(B) == "off":
            hass.states.async_set(B, "on")
        await looks.go(30 * SEC)
    assert contacts.calls == [(B, "on"), (B, "off")] + [(B, "off")] * REOPEN_TRIES and contacts.state(B) == "on"


@pytest.mark.parametrize("down", [2 * MIN, 30 * MIN, 6 * H], ids=["down_two_minutes", "down_half_an_hour", "down_six_hours"])
async def test_an_opening_lost_at_the_stop_is_opened_after_a_short_time_down_only(hass: HomeAssistant, freezer, down: timedelta) -> None:
    # Changed 2026-11-30 (the name is the old one): the stop's opening could not be watched, so its five minutes
    # count from the first look at which the relay reads after the next start, however long Home Assistant was down.
    # A relay that reads closed then is that opening, lost, and is opened. Before, half an hour down made it someone
    # else's.
    _site_, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower", freezer)
    await looks.look()
    await looks.go(5 * MIN)
    await control.async_shutdown()
    kept = control._data()  # noqa: SLF001
    assert contacts.calls == [(A, "on"), (A, "off")] and kept["held"] is False
    hass.states.async_set(A, "on")
    looks.restart(kept)
    looks.planned = False
    looks.at += down
    await looks.go(2 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.pair == (0, 0)
    # From then on the five minutes run as after any opening: closed by hand later, it is theirs.
    await looks.go(REOPEN_WITHIN + MIN)
    hass.states.async_set(A, "on")
    await looks.go(5 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.state(A) == "on"
    looks.control.halt()


async def test_a_relay_held_closed_by_someone_after_the_stop_is_opened_a_few_times_only(hass: HomeAssistant, freezer) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower", freezer)
    await looks.look()
    await looks.go(5 * MIN)
    await control.async_shutdown()
    hass.states.async_set(A, "on")
    contacts.ignore.add(A)
    looks.restart(control._data())  # noqa: SLF001
    looks.planned = False
    looks.at += H
    await looks.go(H)
    assert contacts.calls.count((A, "off")) <= 1 + REOPEN_TRIES + OPEN_TRIES and contacts.state(A) == "on"
    calls = len(contacts.calls)
    await looks.go(H)
    assert len(contacts.calls) == calls
    looks.control.halt()


async def test_an_opening_that_read_back_long_before_a_crash_is_not_taken_up_again_at_the_start(hass: HomeAssistant, freezer) -> None:
    # Not the stop's opening: this one read back while Home Assistant ran. Closed when it starts again half an hour
    # later, the relay is someone else's.
    _site_, looks, contacts = await _echoed_opening(hass, freezer, A, "lower")
    await looks.go(MIN)
    kept = looks.control._data()  # noqa: SLF001
    hass.states.async_set(A, "on")
    looks.restart(kept)
    looks.at += 30 * MIN
    await looks.go(5 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off")] and contacts.state(A) == "on"
    looks.control.halt()


async def test_an_opening_lost_when_control_is_turned_off_is_opened_again(hass: HomeAssistant, freezer) -> None:
    site, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    await looks.look()
    await looks.go(5 * MIN)
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {**site.data[CONF_HEAT], "control_enabled": False}})
    await looks.go(30 * SEC)
    assert contacts.calls == [(A, "on"), (A, "off")] and not control.held
    hass.states.async_set(A, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.pair == (0, 0)
    assert control.status()["state"] == "off"


# ------------------------------------------------------------------------------------------------ another contact chosen


def _choose(hass: HomeAssistant, site: Any, **heat: Any) -> None:
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {**site.data[CONF_HEAT], **heat}})


async def test_another_relay_chosen_after_an_unseen_closing_inherits_nothing(hass: HomeAssistant, freezer) -> None:
    site, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    # The person chooses another switch as the relay, which something else holds closed.
    hass.states.async_set(B, "on")
    _choose(hass, site, control_path="relay", control_entity=B, control_entity_b=None)
    await looks.go(10 * MIN)
    assert looks.control.relay == B and contacts.calls == [(A, "on"), (A, "off")] and contacts.state(B) == "on"


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_late_closing_of_a_relay_no_longer_chosen_is_opened(hass: HomeAssistant, freezer, enabled: bool) -> None:
    site, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    _choose(hass, site, control_path="relay", control_entity=B, control_entity_b=None, control_enabled=enabled)
    await looks.go(3 * MIN)
    assert looks.control.relay == B
    hass.states.async_set(A, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.pair == (0, 0)
    # Once: closed again after the minutes of a lost opening, it is someone else's.
    await looks.go(REOPEN_WITHIN + MIN)
    hass.states.async_set(A, "on")
    await looks.go(5 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")]


async def test_the_late_closing_of_a_relay_no_longer_chosen_is_opened_after_a_restart(hass: HomeAssistant, freezer) -> None:
    site, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    _choose(hass, site, control_path="relay", control_entity=B, control_entity_b=None)
    await looks.go(MIN)
    looks.restart(looks.control._data())  # noqa: SLF001
    await looks.go(MIN)
    hass.states.async_set(A, "on")
    await looks.go(2 * MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and contacts.pair == (0, 0)
    looks.control.halt()


async def test_an_old_relay_held_closed_by_someone_is_opened_a_few_times_only(hass: HomeAssistant, freezer) -> None:
    site, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    _choose(hass, site, control_path="relay", control_entity=B, control_entity_b=None)
    await looks.go(MIN)
    contacts.ignore.add(A)
    hass.states.async_set(A, "on")
    await looks.go(30 * MIN)
    assert contacts.calls.count((A, "off")) == 2 + REOPEN_TRIES and contacts.state(A) == "on"
    assert (B, "off") not in contacts.calls


# ------------------------------------------------------------------------------------------------ never both, old contacts


async def test_neither_contact_closes_while_a_closing_may_land_on_a_contact_no_longer_chosen(hass: HomeAssistant, freezer) -> None:
    site, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    contacts.ignore.add(A)
    await looks.look()
    assert contacts.calls == [(A, "on")]
    # Half a minute after A's closing went out, unseen, another switch is chosen as A; the old A's closing may
    # still land on the pump's input. (Control runs on: nothing has failed.)
    hass.states.async_set("switch.sg_c", "off")
    control.checks["switch.sg_c"] = control.checks[A]
    _choose(hass, site, control_entity="switch.sg_c")
    looks.action = "preheat"
    await looks.go(3 * MIN)
    contacts.ignore.clear()
    assert contacts.calls == [(A, "on"), (A, "off")] and control.paused_until is None
    await looks.go(10 * MIN)
    assert (B, "on") not in contacts.calls and looks.control.relay == "switch.sg_c"
    # It lands: opened before anything else, and B was never closed beside it.
    hass.states.async_set(A, "on")
    await looks.go(MIN)
    assert contacts.calls == [(A, "on"), (A, "off"), (A, "off")] and not contacts.both_on


async def test_an_old_contacts_opening_that_raises_does_not_stop_the_look(hass: HomeAssistant, freezer) -> None:
    site, looks, contacts = await _unseen_closing(hass, freezer, A, "lower")
    hass.states.async_set("switch.sg_c", "off")
    _choose(hass, site, control_entity="switch.sg_c")
    await looks.go(MIN)
    contacts.fail.add(A)
    hass.states.async_set(A, "on")
    await looks.go(MIN)
    # The look went on: the chosen contact has its state, and the old one was tried.
    assert (A, "off") in contacts.calls[2:] and looks.control.relay == "switch.sg_c" and looks.control.state != "off"


# ------------------------------------------------------------------------------------------------ B's opening tried again


async def test_bs_opening_is_tried_ever_more_seldom_and_not_counted_against_the_lowering(hass: HomeAssistant, freezer) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: "preheat", 1: "preheat"})
    looks = Looks(control, now, "preheat")
    await looks.look()
    assert contacts.pair == (0, 1)
    # Something holds B closed against every opening.
    contacts.ignore.add(B)
    looks.planned = False
    await looks.go(5 * H, MIN)
    offs = contacts.calls.count((B, "off"))
    # 5, 10, 20, 40, 80 and 160 minutes apart, not every five minutes.
    assert 4 <= offs <= 8, offs
    # The closing and the first opening are the day's writes; the tries after it are not A's to lose.
    assert sum(control.writes.values()) == 2


# ------------------------------------------------------------------------------------------------ a look never raises


async def test_a_follow_that_fails_writes_nothing_and_never_raises(hass: HomeAssistant, freezer) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    await looks.look()
    assert contacts.calls == [(A, "on")]

    def fails(_now: datetime) -> None:
        raise RuntimeError("the registry cannot be read")

    control._follow = fails  # type: ignore[method-assign]  # noqa: SLF001
    looks.planned = False
    await looks.go(2 * MIN)
    # Which entity is held is not known for sure: nothing is written under an id that may be another device's.
    assert contacts.calls == [(A, "on")] and control.held and control.status()["reason"] == "error"
    # At the stop the contact is opened all the same where its id still names the entity kept (here: one without a
    # registry entry, which nothing can have taken over).
    await control.async_shutdown()
    assert contacts.calls == [(A, "on"), (A, "off")] and control._data()["held"] is False  # noqa: SLF001
    del control._follow  # noqa: SLF001


async def test_a_follow_that_fails_at_the_stop_leaves_a_contact_whose_id_is_another_entity_s(hass: HomeAssistant, freezer) -> None:
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    _site_, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    await looks.look()
    assert contacts.calls == [(A, "on")]
    # The id now has a registry entry that is not the one kept: another entity's.
    hass.states.async_remove(A)
    assert er.async_get(hass).async_get_or_create("switch", "demo", "another", suggested_object_id="sg_a").entity_id == A
    hass.states.async_set(A, "on")
    control.refs = {A: "the-one-kept"}

    def fails(_now: datetime) -> None:
        raise RuntimeError("the registry cannot be read")

    control._follow = fails  # type: ignore[method-assign]  # noqa: SLF001
    await control.async_shutdown()
    assert contacts.calls == [(A, "on")] and control._data()["held"] is True  # noqa: SLF001
    del control._follow  # noqa: SLF001


@pytest.mark.parametrize("step", ["_late_look", "_forget"])
async def test_a_failing_count_of_the_late_closings_does_not_keep_the_relay_closed(hass: HomeAssistant, freezer, step: str) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    await looks.look()
    await looks.go(50 * MIN, 5 * MIN)

    def fails(_now: datetime) -> None:
        raise RuntimeError("a fault of SpotNav's own")

    setattr(control, step, fails)
    looks.planned = False
    await looks.go(MIN)
    assert contacts.calls == [(A, "on"), (A, "off")] and contacts.pair == (0, 0) and not control.held
    delattr(control, step)


async def test_a_restart_s_opening_that_fails_on_an_open_contact_pauses_nothing(hass: HomeAssistant, freezer) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    await looks.look()
    kept = control._data()  # noqa: SLF001
    # Killed while held; at the start the relay reads open and takes no call for a moment.
    hass.states.async_set(A, "off")
    contacts.fail.add(A)
    looks.restart(kept)
    looks.at += 2 * MIN
    await looks.look()
    contacts.fail.clear()
    fresh = looks.control
    assert contacts.calls == [(A, "on"), (A, "off")] and not fresh.held and fresh.paused_until is None
    # Control goes on: the plan's lowering is taken up again after the minutes of that opening.
    await looks.go(REOPEN_WITHIN + 2 * MIN)
    assert fresh.status()["state"] == "running"
    fresh.halt()


# ------------------------------------------------------------------------------------------------ B's opening, again


async def test_bs_opening_is_tried_ever_more_seldom_while_a_lowering_is_due(hass: HomeAssistant, freezer) -> None:
    # B is raised and something holds it closed; the plan turns to lowering, so A's look asks B to open at every
    # look. Not every two minutes all the same, and A never closes beside it.
    _site_, control, contacts, now = await _running(hass, freezer, {0: "preheat", 1: "preheat"})
    looks = Looks(control, now, "preheat")
    await looks.look()
    assert contacts.pair == (0, 1)
    contacts.ignore.add(B)
    looks.action = "lower"
    await looks.go(5 * H, MIN)
    offs = contacts.calls.count((B, "off"))
    assert 4 <= offs <= 8, offs
    assert (A, "on") not in contacts.calls and sum(control.writes.values()) == 2


async def test_bs_opening_is_tried_at_once_when_b_reads_again(hass: HomeAssistant, freezer) -> None:
    _site_, control, contacts, now = await _running(hass, freezer, {0: "preheat", 1: "preheat"})
    looks = Looks(control, now, "preheat")
    await looks.look()
    contacts.ignore.add(B)
    looks.planned = False
    # Its link is poor for an hour: the tries grow far apart.
    await looks.go(H, MIN)
    tries = contacts.calls.count((B, "off"))
    hass.states.async_set(B, "unavailable")
    await looks.go(2 * MIN)
    # It is back: opened at once, not hours later.
    contacts.ignore.clear()
    hass.states.async_set(B, "on")
    await looks.go(2 * MIN)
    assert contacts.calls.count((B, "off")) == tries + 1 and contacts.pair == (0, 0) and not control.raised


# ------------------------------------------------------------------------------------------------ an old contact that is away


async def test_an_old_contact_that_cannot_be_read_holds_the_others_back_for_an_hour_and_says_so(hass: HomeAssistant, freezer) -> None:
    site, control, contacts, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    looks = Looks(control, now, "lower")
    contacts.ignore.add(A)
    await looks.look()
    # Another switch is chosen as A half a minute after A's closing went out, unseen; the old A is then taken away.
    hass.states.async_set("switch.sg_c", "off")
    control.checks["switch.sg_c"] = control.checks[A]
    _choose(hass, site, control_entity="switch.sg_c")
    await looks.go(3 * MIN)
    assert control.relay == "switch.sg_c" and control.paused_until is None
    hass.states.async_remove(A)
    await looks.go(40 * MIN, MIN)
    status = control.status()
    assert (status["state"], status["reason"]) == ("waiting", "relay_unavailable") and not control.held
    closings = [item["at"] for item in control.log if item["what"] == "close"]
    assert len(closings) == 1
    # An hour after that closing went out it is waited for no more: the plan's lowering is written to the chosen
    # relay.
    await looks.go(25 * MIN, MIN)
    closings = [item["at"] for item in control.log if item["what"] == "close"]
    assert len(closings) == 2 and closings[1] >= (now + H).isoformat()
