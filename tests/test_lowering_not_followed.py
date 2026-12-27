"""A lowering the fuse needs that the charger reports as taken while the car goes on drawing above it.

The charge point reads its lowered `AssignedCurrent` back (or a number shows the value), so the write counts as made,
and the overload was held as already lowered for as long as it lasted. A charge point that stores a limit without
applying it does that, and a car that ignores the pilot. Once the charger's own reading has stayed a step above what
was written for longer than a car needs to follow, the site still over, the charge is stopped as a refused lowering is.

The pure rule first (`decide.overload.drawn_above_written`), then the real regulator, apply pass and charging
controller over an OCPP charge point; only Home Assistant's states and services are fakes.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.spotnav.site.site_capacity_controller.decide.overload import DrawnAbove, drawn_above_written
from custom_components.spotnav.site.step_guard import CATCH_UP_S, IN_FLIGHT_S, STILL_OVER_S, UP_MARGIN_A

from .test_lb_start_credit import _Halo, _site_a
from .test_writes_through_site import _at_ten

LOOK_S = 15
T0 = 1_000_000.0


def _judge(seen: DrawnAbove | None, now: float, **given: Any) -> tuple[DrawnAbove | None, bool]:
    values: dict[str, Any] = {"written_a": 8.0, "measured_a": 16.0, "charger_read_at": now - 1.0, "site_read_at": now - 1.0}
    values.update(given)
    return drawn_above_written(
        seen=seen,
        now=now,
        step_a=UP_MARGIN_A,
        falling_a=0.5,
        catch_up_s=CATCH_UP_S,
        still_over_s=STILL_OVER_S,
        forget_s=IN_FLIGHT_S,
        **values,
    )


def test_a_charger_within_a_step_of_what_was_written_is_followed_and_nothing_is_remembered() -> None:
    seen, _ = _judge(None, T0)
    assert seen is not None
    for measured in (8.0, 8.9, 6.0, None):
        assert _judge(seen, T0 + 60.0, measured_a=measured) == (None, False)
    assert _judge(seen, T0 + 60.0, written_a=None) == (None, False)


def test_the_wait_runs_from_the_first_sight_and_ends_in_a_refusal() -> None:
    """Seen above at T0 (the lowering is written again there). Refused only on a charger reading taken 10 s or more
    after that, on a site reading taken 30 s or more after it."""
    seen, refused = _judge(None, T0)
    assert seen == DrawnAbove(T0, 16.0, T0 - 1.0, T0) and refused is False
    seen, refused = _judge(seen, T0 + 15.0)
    assert refused is False, "the site's reading is not 30 s after the wait began"
    seen, refused = _judge(seen, T0 + 31.0)
    assert refused is True
    assert seen is not None and seen.since == T0


def test_a_reading_from_before_the_wait_or_an_unknown_time_is_never_a_refusal() -> None:
    seen, _ = _judge(None, T0, charger_read_at=T0 - 20.0)
    for charger_read_at, site_read_at in (
        (T0 - 20.0, T0 + 59.0),  # the charger has not reported since: no proof that the car did not follow
        (T0 + 9.0, T0 + 59.0),  # within the time a car has to follow
        (None, T0 + 59.0),
        (T0 + 59.0, None),
        (T0 + 59.0, T0 + 29.0),  # the site's reading is from before the car had its time
    ):
        _, refused = _judge(seen, T0 + 60.0, charger_read_at=charger_read_at, site_read_at=site_read_at)
        assert refused is False, (charger_read_at, site_read_at)
    _, refused = _judge(seen, T0 + 60.0)
    assert refused is True


def test_a_car_on_its_way_down_starts_the_wait_anew() -> None:
    """16 A, then 13 A, then 10.5 A at each look: never refused. A flicker of the meter is not a fall."""
    seen, _ = _judge(None, T0)
    seen, refused = _judge(seen, T0 + 31.0, measured_a=13.0)
    assert refused is False and seen is not None and seen.since == T0 + 31.0 and seen.reading_a == 13.0
    seen, refused = _judge(seen, T0 + 62.0, measured_a=10.5)
    assert refused is False and seen is not None and seen.since == T0 + 62.0
    seen, refused = _judge(seen, T0 + 93.0, measured_a=10.4)
    assert refused is True, "it stopped coming down, a step and a half above what was written"
    # The same lower value read again from the reading the wait began on is no fall.
    seen, _ = _judge(None, T0, charger_read_at=T0 - 1.0)
    _, refused = _judge(seen, T0 + 31.0, measured_a=15.0, charger_read_at=T0 - 1.0)
    assert refused is False


def test_an_overload_long_after_the_last_one_is_a_new_wait() -> None:
    seen, _ = _judge(None, T0)
    seen, refused = _judge(seen, T0 + IN_FLIGHT_S + 1.0)
    assert refused is False and seen is not None and seen.since == T0 + IN_FLIGHT_S + 1.0


# -- the real path


async def _look(hass: HomeAssistant, freezer: Any, halo: _Halo, look: int, *, car: float, house: float = 12.0, reads: float | None = None, report: bool = True) -> None:
    """One look 15 s on: `car` A drawn on every phase, `house` A on L3, the whole meter live. The charger's own
    sensors show `reads` (the car's draw unless given); with `report` false they say nothing at this look."""
    freezer.tick(timedelta(seconds=LOOK_S))
    halo.advance(LOOK_S)
    wobble = 0.05 * (look % 2)
    if report:
        halo.reads((car if reads is None else reads) + wobble)
    _site_a(hass, halo.site, 1.6 + car + wobble, 0.9 + car + wobble, house + car + wobble)
    for state in hass.states.async_all("sensor"):
        if halo.site in state.entity_id:
            hass.states.async_set(state.entity_id, state.state, dict(state.attributes), force_update=True)
    await halo.tick()
    assert halo.controller.result.state == "observing"


def _amps(value: str) -> int:
    return int(value.split(",")[0].split(".")[1])


async def test_a_car_that_draws_16_a_whatever_it_is_told_is_stopped_after_the_time_a_car_needs(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """28 A on a 20 A fuse. Every lowering is read back as taken. The first look writes 8 A, the next (15 s) writes it
    again, the one after (30 s since the car was first seen above what was written) stops the charge. Once."""
    halo = await _at_ten(hass, monkeypatch, freezer, "ignores")
    stopped_at = None
    for look in range(12):
        await _look(hass, freezer, halo, look, car=16.0)
        if halo.turn_off and stopped_at is None:
            stopped_at = look
            halo.switch("off")
            await hass.async_block_till_done()
    assert stopped_at == 2, (stopped_at, halo.written())
    assert len(halo.turn_off) == 1 and [_amps(value) for value in halo.written()[-2:]] == [8, 8]
    stop = next(entry for entry in halo.log() if (entry.get("detail") or "").startswith("safety_stop"))
    assert stop["detail"] == "safety_stop_drawn_above_written"
    assert halo.cc.paused_by_balancing, "held back for the regulator's resume, as after any safety stop"


async def test_a_car_that_follows_is_never_stopped(hass: HomeAssistant, monkeypatch: Any, freezer: Any) -> None:
    halo = await _at_ten(hass, monkeypatch, freezer, "follows")
    for look in range(40):
        await _look(hass, freezer, halo, look, car=float(_amps(halo.written()[-1])))
    assert halo.turn_off == [] and _amps(halo.written()[-1]) <= 8


async def test_a_car_slow_to_follow_is_not_stopped_while_it_comes_down(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The car takes a minute to come down from 16 A to the 8 A written: 2 A at each look. Every reading is lower
    than the one before, so the wait begins anew each time; it ends at 8 A and nothing is stopped."""
    halo = await _at_ten(hass, monkeypatch, freezer, "slow")
    for look, car in enumerate((16.0, 14.0, 12.0, 10.0, 8.0, 8.0, 8.0, 8.0)):
        await _look(hass, freezer, halo, look, car=car)
        assert halo.turn_off == [], (look, car)
    assert _amps(halo.written()[-1]) == 8


async def test_a_charger_whose_reading_is_late_is_not_stopped_on_the_old_one(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The charge point sends its meter values once a minute. The car follows the 8 A at once, but for four looks the
    charger still shows the 16 A it sent before the lowering, and the house goes up again meanwhile, so the site
    stays over. The old reading is no proof: nothing is stopped, and the next value shows the car at 8 A."""
    halo = await _at_ten(hass, monkeypatch, freezer, "late")
    await _look(hass, freezer, halo, 0, car=16.0)
    assert _amps(halo.written()[-1]) == 8
    for look in range(1, 5):
        await _look(hass, freezer, halo, look, car=8.0, house=13.0, report=False)
        assert halo.turn_off == [], look
    for look in range(5, 12):
        await _look(hass, freezer, halo, look, car=float(_amps(halo.written()[-1])), house=13.0)
        assert halo.turn_off == [], look


async def test_within_the_fuse_a_car_above_what_was_written_is_never_stopped(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The car draws 16 A on the 10 A written, and the house is small: 17 A on a 20 A fuse, the last amps before
    it included. No overload, so no lowering is refused: nothing is stopped in ten minutes."""
    halo = await _at_ten(hass, monkeypatch, freezer, "within")
    for look in range(40):
        await _look(hass, freezer, halo, look, car=16.0, house=1.0 if look % 2 else 3.5)
    assert halo.turn_off == []


async def test_a_reloaded_site_gives_the_car_its_time_again(hass: HomeAssistant, monkeypatch: Any, freezer: Any) -> None:
    """The wait is not kept through a restart of the site: seen above what is written again, the car gets the whole
    time again before the charge is stopped."""
    halo = await _at_ten(hass, monkeypatch, freezer, "reload")
    await _look(hass, freezer, halo, 0, car=16.0)
    await _look(hass, freezer, halo, 1, car=16.0)
    assert halo.turn_off == []
    halo.controller._drawn_above.clear()  # noqa: SLF001 - what a new controller starts with
    await _look(hass, freezer, halo, 2, car=16.0)
    await _look(hass, freezer, halo, 3, car=16.0)
    assert halo.turn_off == [], "30 s have not passed since it was seen again"
    await _look(hass, freezer, halo, 4, car=16.0)
    assert len(halo.turn_off) == 1


async def test_a_look_within_the_limit_does_not_start_the_wait_anew(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """Seen above what was written; at the next look the load dips under the fuse, then it is over again. The car
    has ignored its limit for 30 s by then: stopped. One recompute without an overload does not give it its time
    again, or a load that dips more often than that would never be stopped."""
    halo = await _at_ten(hass, monkeypatch, freezer, "dip")
    await _look(hass, freezer, halo, 0, car=16.0)
    await _look(hass, freezer, halo, 1, car=16.0, house=3.9)
    assert halo.turn_off == [] and halo.controller._drawn_above != {}  # noqa: SLF001
    await _look(hass, freezer, halo, 2, car=16.0)
    assert len(halo.turn_off) == 1


async def test_an_overload_long_over_gives_the_car_its_whole_time_at_the_next_one(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """Seen above what was written in an overload that then ends for two minutes (longer than `IN_FLIGHT_S`). The
    next overload is another: the lowering is written again and the car has its time again."""
    halo = await _at_ten(hass, monkeypatch, freezer, "ended")
    await _look(hass, freezer, halo, 0, car=16.0)
    for look in range(1, 9):
        await _look(hass, freezer, halo, look, car=16.0, house=3.9)
    assert halo.controller._drawn_above == {}  # noqa: SLF001
    await _look(hass, freezer, halo, 9, car=16.0)
    await _look(hass, freezer, halo, 10, car=16.0)
    assert halo.turn_off == [], "30 s have not passed since this overload began"
    await _look(hass, freezer, halo, 11, car=16.0)
    assert len(halo.turn_off) == 1


async def test_a_value_only_reported_again_is_no_new_reading_of_the_car(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The charger's integration sends the very same 16.0 A again at every look (a cloud's cached value: only
    `last_reported` moves). That says nothing of the car since the lowering, so nothing is stopped on it."""
    halo = await _at_ten(hass, monkeypatch, freezer, "cached")
    halo.reads(16.0)
    for look in range(6):
        freezer.tick(timedelta(seconds=LOOK_S))
        halo.advance(LOOK_S)
        halo.reads(16.0)
        _site_a(hass, halo.site, 17.6, 16.9, 28.0 + 0.05 * (look % 2))
        for state in hass.states.async_all("sensor"):
            if halo.site in state.entity_id:
                hass.states.async_set(state.entity_id, state.state, dict(state.attributes), force_update=True)
        await halo.tick()
        assert halo.turn_off == [], look


async def test_the_stop_is_counted_for_the_charger_and_one_raises_no_repairs_issue(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    from homeassistant.helpers import issue_registry as ir

    from custom_components.spotnav.const import DOMAIN
    from custom_components.spotnav.site.assigned_current_follow import follow_diagnostics, follow_issue_id

    halo = await _at_ten(hass, monkeypatch, freezer, "ignores")
    for look in range(4):
        await _look(hass, freezer, halo, look, car=16.0)
        if halo.turn_off:
            break
    entry = hass.config_entries.async_get_entry(halo.cc.entry_id)
    assert entry is not None
    facts = follow_diagnostics(hass, entry)
    assert facts["not_followed_stops"] == 1 and facts["this_plug_in"] == 1
    assert ir.async_get(hass).async_get_issue(DOMAIN, follow_issue_id(entry.entry_id)) is None


async def test_the_write_line_says_when_previous_is_the_chargers_own_reading(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, caplog: Any
) -> None:
    import logging

    halo = await _at_ten(hass, monkeypatch, freezer, "ignores")
    caplog.set_level(logging.INFO, logger="custom_components.spotnav")
    await _look(hass, freezer, halo, 0, car=16.0)
    lines = [record.getMessage() for record in caplog.records if "active control: charger" in record.getMessage()]
    assert any("set to 8A (previous 16A read)" in line for line in lines), lines
