"""What the water heater's rules cannot verify (`WaterHeaterControl.safety_cases`), for the safety notices: full heat
not seen for two days (legionella), the switch left off past the longest off stretch after its ons were not seen or
while it does not read, and an old switch that stays off after its owed ons. Never for one on that was lost. Every
write goes to a fake switch; nothing reaches a device."""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.heat.water_heater import MAX_OFF
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.heat.water_heater_control import HEAT_UP, ON_TRIES, RETRY_ON, WaterHeaterControl
from custom_components.spotnav.notifications.safety import CASE_LEGIONELLA, CASE_WATER_HEATER_OFF, CLEAR_AFTER
from custom_components.spotnav.notifications.safety_notice import SafetyNotice

from .test_heat_water_heater_control import H, HEATER, MIN
from .test_heat_water_heater_left_off import Run, S, _restarted, _start
from .test_heat_water_heater_moved import NEW, _choose, _held_off

pytestmark = pytest.mark.usefixtures("offline_relay")


def _codes(heater: WaterHeaterControl, run: Run | None = None) -> list[str]:
    return [case.code for case in heater.safety_cases(heater.rules.kept.last_full if run is None else run.at) or ()]  # type: ignore[arg-type]


async def _off(hass: HomeAssistant, freezer: Any) -> Run:
    """Held off by SpotNav and read back."""
    _site_entry, run = await _start(hass, freezer)
    await run.until_written()
    await run.go(2 * MIN)
    assert run.plug.real == "off" and run.heater.held_off
    return run


async def test_an_on_lost_once_at_the_longest_off_stretch_is_never_told(hass: HomeAssistant, freezer: Any) -> None:
    run = await _off(hass, freezer)
    plug = run.plug
    # Every window is gone: only the longest off stretch turns it on.
    run.heater.rules.kept.windows = []
    while plug.calls.count("on") == 0 and run.at < run.heater.off_lapse.since + 9 * H:  # type: ignore[union-attr]
        plug.lost = run.at >= run.heater.off_lapse.since + MAX_OFF - 10 * MIN  # type: ignore[union-attr]
        await run.go(30 * (MIN / 60))
        assert _codes(run.heater, run) == []
    # The first on was lost; its retry takes.
    plug.lost = False
    for _ in range(40):
        await run.go(30 * (MIN / 60))
        assert _codes(run.heater, run) == [], "one lost answer is no case"
    assert plug.real == "on" and not run.heater.held_off and run.heater.off_lapse is None


async def test_a_switch_off_past_the_longest_off_stretch_is_told_after_its_ons_failed_and_cleared_when_it_is_on(
    hass: HomeAssistant, freezer: Any
) -> None:
    run = await _off(hass, freezer)
    plug, heater = run.plug, run.heater
    since = heater.off_lapse.since  # type: ignore[union-attr]
    plug.lost = True
    while run.at < since + MAX_OFF - MIN:
        await run.go(MIN)
        assert _codes(heater, run) == [], "not before the longest off stretch, however many ons were lost"
    await run.go(RETRY_ON + 4 * MIN)
    assert plug.calls.count("on") >= 2
    (case,) = heater.safety_cases(run.at)
    assert case.code == CASE_WATER_HEATER_OFF and case.name == "varmvatten" and case.key == HEATER
    await run.go(H)
    assert _codes(heater, run) == [CASE_WATER_HEATER_OFF], "while it lasts"
    # What is kept says since when; an earlier release reads past it.
    kept = json.loads(json.dumps(heater.stored()))
    assert kept["held_off_since"] == since.isoformat() and kept["held_off"] is True
    plug.lost = False
    await run.go(RETRY_ON + 2 * MIN)
    assert plug.real == "on" and _codes(heater, run) == []
    assert heater.stored()["held_off_since"] is None


async def test_a_switch_held_off_that_does_not_read_past_the_longest_off_stretch_is_told(hass: HomeAssistant, freezer: Any) -> None:
    run = await _off(hass, freezer)
    heater = run.heater
    since = heater.off_lapse.since  # type: ignore[union-attr]
    await run.go(H)
    hass.states.async_set(HEATER, "unavailable")
    while run.at < since + MAX_OFF - 5 * MIN:
        await run.go(5 * MIN)
        assert _codes(heater, run) == []
    await run.go(RETRY_ON + MIN)
    assert _codes(heater, run) == [CASE_WATER_HEATER_OFF]
    (case,) = heater.safety_cases(run.at)
    assert case.unreachable, "what the switch does is not known: its own words"
    # Back and turned on at its first readable look; a planned off after that is a new off stretch.
    run.plug.report()
    await run.go(3 * MIN)
    assert run.plug.calls[:2] == ["off", "on"] and _codes(heater, run) == []
    assert heater.off_lapse is None or heater.off_lapse.since > since + MAX_OFF


async def test_a_record_of_3_0_0b10_counts_the_off_from_the_start(hass: HomeAssistant, freezer: Any) -> None:
    run = await _off(hass, freezer)
    kept = json.loads(json.dumps(run.heater.stored()))
    kept.pop("held_off_since")
    freezer.move_to(run.at + 9 * H)
    run.at += 9 * H
    fresh = _restarted(run)
    fresh.restore(kept)
    assert fresh.held_off and fresh.off_lapse is not None and fresh.off_lapse.since == run.at
    assert fresh.safety_cases(run.at) is None, "not judged before its first look"
    assert not fresh.left_off


async def test_full_heat_not_seen_for_two_days_is_the_legionella_case_until_it_is_seen(hass: HomeAssistant, freezer: Any) -> None:
    _site_entry, run = await _start(hass, freezer)
    heater = run.heater
    assert _codes(heater, run) == []
    heater.rules.kept.stopped = True  # `Rules.gave_up`: no full heat for `GIVE_UP_AFTER` while control ran
    (case,) = heater.safety_cases(run.at)
    assert case.code == CASE_LEGIONELLA and case.name == "varmvatten"
    heater.rules.kept.stopped = False  # full heat seen (`Rules.observe`)
    assert _codes(heater, run) == []


async def test_an_old_switch_that_stays_off_after_its_owed_ons_is_told_once_it_has_been_off_that_long(
    hass: HomeAssistant, freezer: Any
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.add(NEW, "off")
    devices.ignore.add(HEATER)
    _choose(hass, site, NEW)
    moment = at + MIN
    while moment < at + MAX_OFF:
        await heater.async_look(moment)
        assert heater.safety_cases(moment) == [], "its ons are still being tried"
        moment += 10 * MIN
    await heater.async_look(moment + 10 * MIN)
    await heater.async_look(moment + 12 * MIN)
    (case,) = heater.safety_cases(moment)
    assert case.code == CASE_WATER_HEATER_OFF and case.key == HEATER
    # It takes an on: over.
    devices.ignore.discard(HEATER)
    for minutes in range(15, 120, 10):
        await heater.async_look(moment + minutes * MIN)
    assert devices.state(HEATER) == "on" and heater.safety_cases(moment) == []


# ------------------------------------------------------------------- the review's findings, on the real notice


async def _notice(hass: HomeAssistant, heater_of: Any) -> tuple[SafetyNotice, list[Any]]:
    from custom_components.spotnav import texts
    from custom_components.spotnav.notifications.phone_store import PhoneStore
    from custom_components.spotnav.notifications.phones import Phone
    from custom_components.spotnav.runtime import domain_data

    await texts.async_load(hass)
    store = PhoneStore(hass)
    store._phones = (Phone(id="ph_000000000001", name="Pixel", notify="mobile_app_pixel", on=True, events=("safety",)),)  # noqa: SLF001
    domain_data(hass).phones = store
    calls = async_mock_service(hass, "notify", "mobile_app_pixel")
    return SafetyNotice(hass, "site_wh", {"water heater": lambda now: heater_of().safety_cases(now)}), calls


def _mine(calls: list[Any]) -> list[str]:
    """This test's notice's messages (the site's own notice tells the same phone under its own tag)."""
    return [call.data["message"] for call in calls if "_site_wh_" in call.data["data"]["tag"]]


def _pushes(calls: list[Any]) -> list[str]:
    return [message for message in _mine(calls) if message != "clear_notification"]


async def test_a_switch_that_reads_again_and_is_still_off_is_still_told_until_it_is_on(hass: HomeAssistant, freezer: Any) -> None:
    """F2: unreachable past the longest off stretch, then readable and off, its ons dropped."""
    run = await _off(hass, freezer)
    heater, plug = run.heater, run.plug
    since = heater.off_lapse.since  # type: ignore[union-attr]
    await run.go(H)
    hass.states.async_set(HEATER, "unavailable")
    await run.go(since + MAX_OFF + RETRY_ON + MIN - run.at, 5 * MIN)
    assert [(case.code, case.unreachable) for case in heater.safety_cases(run.at)] == [(CASE_WATER_HEATER_OFF, True)]
    plug.lost = True
    plug.report()
    for _ in range(12):
        await run.go(30 * S)
        assert [(case.code, case.unreachable) for case in heater.safety_cases(run.at)] == [(CASE_WATER_HEATER_OFF, False)]
    plug.lost = False
    await run.go(RETRY_ON + 2 * MIN)
    assert plug.calls.count("on") >= 1 and _codes(heater, run) == []


async def test_a_restart_keeps_the_water_heaters_case_without_a_new_push(hass: HomeAssistant, freezer: Any) -> None:
    """F1: the control needs minutes to judge again; the notice stands meanwhile and is neither cleared nor sent anew."""
    run = await _off(hass, freezer)
    notice, calls = await _notice(hass, lambda: run.heater)
    since = run.heater.off_lapse.since  # type: ignore[union-attr]
    run.plug.lost = True
    await run.go(since + MAX_OFF + RETRY_ON + 4 * MIN - run.at, MIN)
    notice.update(run.at)
    await hass.async_block_till_done()
    assert len(_pushes(calls)) == 1 and "has been off for more than 8 hours" in _pushes(calls)[0]
    # Home Assistant restarts; nothing has looked yet.
    kept = json.loads(json.dumps(run.heater.stored()))
    assert kept["left_off"] is True
    await notice._store.async_save({"rows": [row.stored() for row in notice._rows.values()]})  # noqa: SLF001
    notice.async_shutdown()
    fresh = _restarted(run)
    notice, _calls = await _notice(hass, lambda: run.heater)
    calls = _calls
    await notice.async_load()
    for _ in range(8):
        run.at += MIN
        freezer.move_to(run.at)
        notice.update(run.at)
    await hass.async_block_till_done()
    assert not _mine(calls) and [item["case"] for item in notice.view()] == ["water_heater_off"], "not judged yet: it stands"
    # The control looks again: the same case from its first look, for as long as the switch stays off.
    for _ in range(30):
        await run.go(MIN)
        notice.update(run.at)
        assert [case.code for case in fresh.safety_cases(run.at)] == [CASE_WATER_HEATER_OFF]
    await hass.async_block_till_done()
    assert not _mine(calls), "no new push and nothing taken off"
    run.plug.lost = False
    await run.go(RETRY_ON + 2 * MIN)
    notice.update(run.at)
    notice.update(run.at + CLEAR_AFTER)
    await hass.async_block_till_done()
    assert _mine(calls) == ["clear_notification"]


async def test_the_legionella_case_is_not_a_second_message_about_the_same_outage(hass: HomeAssistant, freezer: Any) -> None:
    """F6: the switch was left off (told); the give-up for want of full heat that follows from it is told only if
    full heat is still not seen a heat-up's time after the switch works again."""
    run = await _off(hass, freezer)
    heater, plug = run.heater, run.plug
    since = heater.off_lapse.since  # type: ignore[union-attr]
    plug.lost = True
    await run.go(since + MAX_OFF + RETRY_ON + 4 * MIN - run.at, MIN)
    heater.rules.kept.stopped = True  # two days without full heat: the rule gives control up, as before
    assert heater.not_full() and _codes(heater, run) == [CASE_WATER_HEATER_OFF], "one message about the outage"
    plug.lost = False
    await run.go(RETRY_ON + 2 * MIN)
    assert plug.real == "on" and heater.left_off_ended is not None
    heater.rules.kept.stopped = True
    assert _codes(heater, run) == [], "the heater heats again: not told while a heat-up may take"
    # Full heat 50 minutes later ends the give-up: never told.
    ended = heater.left_off_ended
    heater.rules.kept.stopped = False
    run.at = ended + HEAT_UP + MIN
    assert _codes(heater, run) == []
    # Without it, still no full heat after the heat-up's time is told.
    heater.rules.kept.stopped = True
    run.at = ended + HEAT_UP - MIN
    assert _codes(heater, run) == []
    run.at = ended + HEAT_UP
    assert _codes(heater, run) == [CASE_LEGIONELLA]
    # What is kept says so over a restart.
    assert json.loads(json.dumps(heater.stored()))["left_off_ended"] == ended.isoformat()


async def test_a_failure_in_the_judging_never_stops_the_look_or_its_saving(hass: HomeAssistant, freezer: Any, caplog: Any) -> None:
    """F8."""
    run = await _off(hass, freezer)
    kept: list[int] = []
    run.heater.control.keep_soon = lambda: kept.append(1)  # type: ignore[method-assign]

    def broken(_now: Any) -> None:
        raise ValueError("a reading of a kind nobody expected")

    run.heater._judge = broken  # type: ignore[method-assign]  # noqa: SLF001
    await run.go(MIN)
    assert kept and "could not be judged" in caplog.text


def test_the_ons_it_takes_are_the_first_and_its_retry() -> None:
    """The docs and the words say "two ons": a change of the constant must change them too."""
    assert ON_TRIES == 2
