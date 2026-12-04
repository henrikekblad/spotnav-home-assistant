"""A charger whose own current reading cannot be used while the site's own meter is live.

The rule: while the site's measurement shows an overload, such a charger whose charge runs or may run is lowered to
its minimum, and stopped as a refused lowering is if the overload does not end with that; an idle charger gets
nothing. With no overload nothing is written, and a Repairs notice names the sensor, once per charge, once it has
lasted a few minutes; gone when it reads again.

The real regulator, apply pass, charging controller and OCPP path; Home Assistant's states and services are the
fakes. The site's meter reports anew at every look (voltage and reactive power too), only the charger's reading is
disturbed.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import issue_registry as ir

from custom_components.spotnav.const import CHARGER_CURRENT_UNREAD_ISSUE, DOMAIN
from custom_components.spotnav.site.site_capacity_controller.unread import unread_issue_id
from custom_components.spotnav.site.step_guard import STILL_OVER_S

from .test_lb_start_credit import _halo, _Halo, _site_a
from .world import controller_of

LOOK_S = 15
UNREAD = "charger_unread_lowered_to_minimum_for_overload"
SENSORS = ("l1", "l2", "l3")
#: What each of the charger's three current sensors does: `ok` reports its value anew, `silent` reports nothing more,
#: `same` reports the very same value again (only `last_reported` moves).
FORMS: dict[str, tuple[str, str, str]] = {
    "unavailable": ("unavailable",) * 3,
    "unchanged_silent": ("silent",) * 3,
    "unchanged_reported": ("same",) * 3,
    "one_of_three_unavailable": ("ok", "unavailable", "ok"),
    "one_unavailable_the_others_silent": ("silent", "unavailable", "silent"),
}


def _charger_sensors(hass: HomeAssistant, prefix: str, form: str | None, amps: float, wobble: float = 0.0) -> None:
    for suffix, what in zip(SENSORS, FORMS[form] if form else ("ok",) * 3):
        entity_id, unit = f"sensor.{prefix}_{suffix}", {"unit_of_measurement": "A"}
        if what == "ok":
            hass.states.async_set(entity_id, str(amps + wobble), unit, force_update=True)
        elif what == "unavailable":
            hass.states.async_set(entity_id, what, unit)
        elif what == "same":
            hass.states.async_set(entity_id, str(amps), unit)


def _meter(hass: HomeAssistant, site: str, l1: float, l2: float, l3: float, wobble: float, *, steady: bool = False) -> None:
    """The site's derived meter, all of it live. `steady`: its power is written as it is, the same at every look."""
    power_wobble = 0.0 if steady else wobble
    _site_a(hass, site, l1 + power_wobble, l2 + power_wobble, l3 + power_wobble)
    for suffix in SENSORS:
        hass.states.async_set(f"sensor.{site}_voltage_{suffix}", str(230.0 + wobble), {"unit_of_measurement": "V"})
        hass.states.async_set(f"sensor.{site}_reactive_{suffix}", str(wobble), {"unit_of_measurement": "var"})


async def _look(
    hass: HomeAssistant, freezer: Any, halo: _Halo, look: int, *, form: str | None, car: float, house: float,
    reads: float | None = None, l2: float | None = None, steady: bool = False,
) -> None:
    """One look 15 s on: the car draws `car` A on every phase, the house `house` A on L3; the charger's sensors show
    `reads` (the car's draw unless given) in the way `form` says. `l2`: what the meter shows on L2 instead (negative:
    export). `steady`: the meter's power is the very same value at every look, reported again and never changed (its
    voltage still moves, as a live meter's does)."""
    freezer.tick(timedelta(seconds=LOOK_S))
    halo.advance(LOOK_S)
    wobble = 0.05 * (look % 2)
    _charger_sensors(hass, halo.prefix, form, car if reads is None else reads, wobble)
    _meter(hass, halo.site, 1.6 + car, 1.0 + car if l2 is None else l2, house + car, wobble, steady=steady)
    await halo.tick()
    assert halo.controller.result.state == "observing", "the site's own meter must be live throughout"


async def _charging_at_16(hass: HomeAssistant, monkeypatch: Any, freezer: Any, name: str) -> _Halo:
    """A 20 A fuse, 3 A of house on L3, the car at 16 A by its own reading and the meter's, for two and a half minutes."""
    halo = await _halo(hass, monkeypatch, name, l1=1.6, l2=1.0, l3=3.0)
    await halo.start()
    halo.switch("on")
    await hass.async_block_till_done()
    for look in range(10):
        await _look(hass, freezer, halo, look, form=None, car=16.0, house=3.0)
    assert halo.turn_off == [] and set(halo.written()) == {"1.16,2.10"}, (halo.written(), halo.log()[-1])
    halo.configure.clear()
    return halo


def _reason(halo: _Halo) -> str:
    return halo.controller.regulator_decisions[halo.charger.entry_id].reason


def _notice(hass: HomeAssistant, halo: _Halo) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, unread_issue_id(halo.charger.entry_id))


@pytest.mark.parametrize("form", list(FORMS))
async def test_a_car_that_keeps_drawing_is_lowered_to_its_minimum_and_then_stopped(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, form: str
) -> None:
    """28 A on L3 behind a 20 A fuse, and nothing says what the charger draws. It is written its minimum once, at the
    first look that shows the overload; the car goes on at 16 A, so a site reading taken 30 s after that still shows
    it, and the charge is stopped as a refused lowering is. Nothing more is sent after that."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, f"keeps_{form}")
    for look in range(10):  # the reading is disturbed for two and a half minutes before the house load comes on
        await _look(hass, freezer, halo, look, form=form, car=16.0, house=3.0)
    assert halo.written() == [] and halo.turn_off == [], "no overload yet: nothing is lowered or stopped"

    stopped_at = None
    for look in range(12):
        await _look(hass, freezer, halo, look, form=form, car=16.0, house=12.0)
        if look == 0:
            assert _reason(halo) == UNREAD
            assert halo.written() == ["1.6,2.10"] and halo.turn_off == [], "lowered to its minimum at once, not stopped"
        if halo.turn_off and stopped_at is None:
            stopped_at = look
            halo.switch("off")
            await hass.async_block_till_done()
    assert stopped_at is not None, f"28 A on a 20 A fuse for three minutes at its minimum and never stopped ({_reason(halo)})"
    assert stopped_at * LOOK_S >= STILL_OVER_S, "the site's reading is given its time to show the overload gone"
    assert stopped_at * LOOK_S <= STILL_OVER_S + LOOK_S
    assert halo.written() == ["1.6,2.10"] and len(halo.turn_off) == 1, "one lowering, one stop, nothing sent again"
    stop = next(entry for entry in halo.log() if (entry.get("detail") or "").startswith("safety_stop"))
    assert stop["detail"] == "safety_stop_unread_still_over" and stop["reason"] == UNREAD
    # As after any safety stop: the charge is held back for the regulator's resume.
    assert halo.cc.paused_by_balancing


@pytest.mark.parametrize("form", list(FORMS))
async def test_a_car_that_follows_the_minimum_is_not_stopped(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, form: str
) -> None:
    """The same overload, and the car follows what it is written: 6 A of car and 12 A of house fit the fuse, so the
    overload ends with the lowering. One write, no stop, for ten minutes."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, f"follows_{form}")
    for look in range(10):
        await _look(hass, freezer, halo, look, form=form, car=16.0, house=3.0)
    for look in range(40):
        car = 6.0 if halo.written() else 16.0
        await _look(hass, freezer, halo, look, form=form, car=car, house=12.0, reads=16.0)
    assert halo.written() == ["1.6,2.10"], halo.written()
    assert halo.turn_off == []


async def test_a_car_at_its_minimum_gets_the_wait_again_when_the_overload_comes_back(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The overload ended with the minimum; a new one minutes later starts its own wait, never an instant stop."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "again")
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=12.0)
    assert halo.written() == ["1.6,2.10"]
    for look in range(12):  # three minutes within the fuse at the minimum
        await _look(hass, freezer, halo, look, form="unavailable", car=6.0, house=12.0)
    assert halo.turn_off == []
    await _look(hass, freezer, halo, 0, form="unavailable", car=6.0, house=16.0)
    assert _reason(halo) == UNREAD and halo.turn_off == [], "the first look of a new overload stops nothing"
    await _look(hass, freezer, halo, 1, form="unavailable", car=6.0, house=16.0)
    assert halo.turn_off == []
    await _look(hass, freezer, halo, 2, form="unavailable", car=6.0, house=16.0)
    assert len(halo.turn_off) == 1 and halo.written() == ["1.6,2.10"]


@pytest.mark.parametrize("form", list(FORMS))
async def test_without_an_overload_nothing_is_written(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, form: str
) -> None:
    """The reading is gone for ten minutes and the site stays within its fuse: no write, no stop."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, f"quiet_{form}")
    for look in range(40):
        await _look(hass, freezer, halo, look, form=form, car=16.0, house=3.0)
        assert _reason(halo) != UNREAD
    assert halo.written() == [] and halo.turn_off == []


async def test_the_sensor_is_named_once_per_charge_after_five_minutes_and_the_notice_goes_when_it_reads_again(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    halo = await _charging_at_16(hass, monkeypatch, freezer, "told")
    for look in range(19):  # 4 min 45 s
        await _look(hass, freezer, halo, look, form="one_of_three_unavailable", car=16.0, house=3.0)
    assert _notice(hass, halo) is None, "a sensor away for a few minutes is not told"
    for look in range(2):
        await _look(hass, freezer, halo, look, form="one_of_three_unavailable", car=16.0, house=3.0)
    notice = _notice(hass, halo)
    assert notice is not None and notice.translation_key == CHARGER_CURRENT_UNREAD_ISSUE
    # The one sensor that is away, not every sensor of the charger.
    assert notice.translation_placeholders == {"charger": "HALO", "sensor": f"sensor.{halo.prefix}_l2"}
    assert notice.is_fixable is False and notice.severity is ir.IssueSeverity.WARNING

    await _look(hass, freezer, halo, 0, form=None, car=16.0, house=3.0)
    assert _notice(hass, halo) is None, "it reads again: the notice is gone"

    for look in range(40):  # away again for ten minutes in the same charge: told once, not again
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    assert _notice(hass, halo) is None
    assert halo.written() == [] and halo.turn_off == []


async def test_the_notice_goes_when_the_charge_ends_and_the_next_charge_may_be_told_again(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    halo = await _charging_at_16(hass, monkeypatch, freezer, "ends")
    for look in range(22):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    assert _notice(hass, halo) is not None
    await halo.cc.async_stop()
    halo.switch("off")
    await hass.async_block_till_done()
    await _look(hass, freezer, halo, 0, form="unavailable", car=0.0, house=3.0)
    assert _notice(hass, halo) is None, "an idle charge point sends no meter values: nothing to check"

    await halo.start()
    halo.switch("on")
    await hass.async_block_till_done()
    for look in range(22):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=1.0)
    assert _notice(hass, halo) is not None


async def test_a_steady_reading_the_sensor_still_reports_is_never_told(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """A car at a steady current on a coarse sensor reads the same value for long: no fault to look for."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "steady")
    for look in range(40):
        await _look(hass, freezer, halo, look, form="unchanged_reported", car=16.0, house=3.0)
    assert _notice(hass, halo) is None


async def test_a_reading_from_before_the_charge_does_not_make_the_charger_idle(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The charger read 0 A while it was off, and its sensors are away from the moment the charge starts. Past the
    start's own credit the car draws 16 A unseen: the 0 A from before the charge is no proof that it is idle, so
    the overload lowers it."""
    halo = await _halo(hass, monkeypatch, "before", l1=1.6, l2=1.0, l3=3.0)
    for look in range(4):
        await _look(hass, freezer, halo, look, form=None, car=0.0, house=3.0)
    _charger_sensors(hass, halo.prefix, "unavailable", 0.0)
    await halo.start()
    halo.switch("on")
    await hass.async_block_till_done()
    halo.configure.clear()
    for look in range(12):  # three minutes: past the start's credit
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    assert halo.written() == [] and halo.turn_off == []
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=12.0)
    assert _reason(halo) == UNREAD
    assert halo.written()[-1] == "1.6,2.10" and halo.turn_off == []


async def test_a_charger_that_read_nothing_well_into_its_charge_is_left_alone(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """On, the car taking nothing for five minutes, then the sensors go away: the house alone is over the fuse, and
    lowering or stopping the car cannot help. Nothing is sent. A start of ours on its way ends that: it may draw."""
    halo = await _halo(hass, monkeypatch, "idle", l1=1.6, l2=1.0, l3=3.0)
    await halo.start()
    halo.switch("on")
    await hass.async_block_till_done()
    for look in range(20):
        await _look(hass, freezer, halo, look, form=None, car=0.0, house=3.0)
    halo.configure.clear()
    stops = len(halo.turn_off)
    for look in range(20):
        await _look(hass, freezer, halo, look, form="unavailable", car=0.0, house=25.0)
    assert _reason(halo) == "charger_measurement_unusable"
    assert halo.written() == [] and len(halo.turn_off) == stops
    request = next(iter(halo.controller._build_requests(credit=False)))  # noqa: SLF001
    assert request.known_idle is True
    monkeypatch.setattr(type(halo.cc), "start_pending", property(lambda self: True))
    request = next(iter(halo.controller._build_requests(credit=False)))  # noqa: SLF001
    assert request.known_idle is False


async def test_after_a_restart_a_running_charge_that_cannot_be_read_is_taken_to_draw(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The site is loaded anew while the charge runs and the reading is away: nothing is remembered of what it drew,
    so it is not taken for idle. Within the fuse nothing is sent; an overload lowers it."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "restart")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    assert await hass.config_entries.async_reload(halo.site)
    await hass.async_block_till_done()
    halo.controller = controller_of(hass, halo.site)
    halo.controller._yield_now = halo.clock  # noqa: SLF001
    halo.configure.clear()
    for look in range(4):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    assert halo.written() == [] and halo.turn_off == [], "a restart alone sends nothing"
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=12.0)
    assert _reason(halo) == UNREAD
    assert halo.written() == ["1.6,2.10"] and halo.turn_off == []


async def test_a_lost_site_measurement_keeps_its_own_rule(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The site's own meter goes silent too: nothing shows an overload, so the charger is never stopped for it. It is
    stepped to its minimum after the grace, as any charger is on a lost site measurement."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "lost")
    since = len(halo.log())
    for look in range(24):  # the meter says nothing more for six minutes
        freezer.tick(timedelta(seconds=LOOK_S))
        halo.advance(LOOK_S)
        _charger_sensors(hass, halo.prefix, "unavailable", 16.0)
        await halo.tick()
    assert halo.controller.result.state != "observing"
    assert UNREAD not in {entry["reason"] for entry in halo.log()}
    assert halo.turn_off == []
    assert set(halo.written()) <= {"1.6,2.10"}
    assert {entry["reason"] for entry in halo.log()[since:] if entry["outcome"] == "wrote"} <= {
        "site_measurement_lost_held_at_minimum"
    }


# -- a charge this rule stopped: resumed on the site's readings alone, its notice kept


async def _stopped_by_the_rule(hass: HomeAssistant, monkeypatch: Any, freezer: Any, name: str, form: str) -> _Halo:
    """The car keeps drawing 16 A on a reading that is away: lowered to 6 A, then stopped, the switch seen off."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, name)
    for look in range(10):  # two and a half minutes within the fuse: too short for a notice
        await _look(hass, freezer, halo, look, form=form, car=16.0, house=3.0)
    assert _notice(hass, halo) is None
    for look in range(8):
        await _look(hass, freezer, halo, look, form=form, car=16.0, house=12.0)
        if look == 0:
            assert _notice(hass, halo) is not None, "told at once when the rule lowers, also in the first five minutes"
        if halo.turn_off:
            halo.switch("off")
            await hass.async_block_till_done()
            break
    assert len(halo.turn_off) == 1 and halo.cc.paused_by_balancing
    return halo


@pytest.mark.parametrize("form", ["unavailable", "unchanged_silent"])
async def test_a_charge_the_rule_stopped_is_resumed_with_room_for_its_whole_request_and_stopped_again_if_it_overloads(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, form: str
) -> None:
    """Stopped with its sensor away. No reading will ever say that the car draws nothing, and its window does not
    start a safety stop again: the regulator's resume gives it back on the site's own readings, once every phase
    has room for all 16 A it asks for (nothing says what it will draw). Room for its minimum is not enough. Resumed,
    it is still unread: the next overload lowers it and stops it again. The notice stands all the while."""
    halo = await _stopped_by_the_rule(hass, monkeypatch, freezer, f"resume_{form}", form)
    starts = len(halo.turn_on)

    for look in range(60):  # 15 minutes with room for 8 A but not for 16 A: 12 A of house on a 20 A fuse
        await _look(hass, freezer, halo, look, form=form, car=0.0, house=12.0, reads=16.0)
    assert len(halo.turn_on) == starts, "resumed without room for all it asks for"
    assert _notice(hass, halo) is not None, "the notice is kept while the rule holds the charge"

    halo.configure.clear()
    for look in range(80):  # the house load is off: 19 A of room on L3
        await _look(hass, freezer, halo, look, form=form, car=0.0, house=1.0, reads=16.0)
        if len(halo.turn_on) > starts:
            break
    assert len(halo.turn_on) == starts + 1, "never resumed: the charge is lost until the sensor reads again"
    assert halo.written() == ["1.16,2.10"]
    halo.switch("on")
    await hass.async_block_till_done()
    assert _notice(hass, halo) is not None

    halo.configure.clear()
    for look in range(6):  # it charges at 16 A within the fuse: left alone
        await _look(hass, freezer, halo, look, form=form, car=16.0, house=1.0)
    assert halo.written() == [] and len(halo.turn_off) == 1
    for look in range(8):  # the house load comes back: lowered, and stopped again
        await _look(hass, freezer, halo, look, form=form, car=16.0, house=12.0)
        if len(halo.turn_off) == 2:
            break
    assert halo.written() == ["1.6,2.10"] and len(halo.turn_off) == 2
    halo.switch("off")
    await hass.async_block_till_done()

    await _look(hass, freezer, halo, 0, form=None, car=0.0, house=12.0)
    assert _notice(hass, halo) is None, "the sensor reads again: the notice is gone"
    assert halo.controller._unread_held == set()  # noqa: SLF001


async def test_the_notice_of_a_stopped_charge_goes_when_the_car_is_unplugged(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    from custom_components.spotnav.execution.chargers.adapter import ChargerAdapter

    halo = await _stopped_by_the_rule(hass, monkeypatch, freezer, "unplug", "unavailable")
    for look in range(4):
        await _look(hass, freezer, halo, look, form="unavailable", car=0.0, house=12.0)
    assert _notice(hass, halo) is not None
    monkeypatch.setattr(ChargerAdapter, "vehicle_connected", lambda self: False)
    await _look(hass, freezer, halo, 0, form="unavailable", car=0.0, house=12.0)
    assert _notice(hass, halo) is None


async def test_a_pause_by_load_balancing_does_not_take_a_standing_notice_away(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """Told after five minutes within the fuse; then the charge is paused (a pause is not the charge's end, and a
    paused charge point sends no meter values): the notice stays, and no second one is counted up meanwhile."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "paused")
    for look in range(22):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    assert _notice(hass, halo) is not None
    await halo.cc.async_apply_regulated_current(0, must_lower=True)
    halo.switch("off")
    await hass.async_block_till_done()
    assert halo.cc.paused_by_balancing
    for look in range(4):
        await _look(hass, freezer, halo, look, form="unavailable", car=0.0, house=18.0)
    assert _notice(hass, halo) is not None


async def test_a_reading_or_two_within_the_limit_do_not_start_the_wait_at_the_minimum_anew(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """At its minimum and still over; one look in three the load dips under the fuse. The wait runs on: stopped at
    the first look that shows the overload 30 s or more after the lowering."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "dips")
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=12.0)
    assert halo.written() == ["1.6,2.10"]
    await _look(hass, freezer, halo, 1, form="unavailable", car=16.0, house=3.0)
    assert halo.turn_off == []
    await _look(hass, freezer, halo, 2, form="unavailable", car=16.0, house=12.0)
    assert len(halo.turn_off) == 1, "a dip every half minute would keep the stop away for good"


def test_the_fresh_reading_is_judged_as_the_decision_was() -> None:
    """Where the direction is not known, a phase over by |I| that is known now to export never counts; and a stop is
    held while a phase that nets to export has no room for what it takes off."""
    from custom_components.spotnav.site.regulator import PhaseDecisionBasis, RegulatorDecision
    from custom_components.spotnav.site.site_capacity_controller.decide.overload import (
        unread_fits_export,
        unread_over_phases,
    )

    def basis(direction: str | None) -> PhaseDecisionBasis:
        return PhaseDecisionBasis(None, None, None, None, 16.0, direction, None)  # type: ignore[arg-type]

    magnitude = RegulatorDecision(6.0, UNREAD, "L3", {"L1": basis(None), "L3": basis(None)})  # type: ignore[arg-type]
    margins = {"L1": -2.0, "L2": 5.0, "L3": -4.0}
    assert unread_over_phases(magnitude, margins, {"L1": "signed_current"}, {"L1": -4000.0}) == ["L3"]  # type: ignore[arg-type]
    assert unread_over_phases(magnitude, margins, {}, {}) == ["L1", "L3"]  # type: ignore[arg-type]
    known = RegulatorDecision(  # type: ignore[arg-type]
        6.0, UNREAD, "L3", {"L1": basis("net_export"), "L3": basis("net_import")}, overload=True
    )
    # The stop of a charger written its 6 A minimum takes 6 A off at most; the step from 16 A takes 10 A off.
    assert unread_fits_export(known, {"L1": 6.0, "L3": -4.0}, 6.0) is True  # type: ignore[arg-type]
    assert unread_fits_export(known, {"L1": 5.9, "L3": -4.0}, 6.0) is False  # type: ignore[arg-type]
    assert unread_fits_export(known, {"L1": 6.0, "L3": -4.0}, 10.0) is False  # type: ignore[arg-type]
    assert unread_fits_export(known, {"L3": -4.0}, 6.0) is False  # type: ignore[arg-type]


# -- the second review


async def test_a_meter_that_shows_the_very_same_value_still_ends_in_a_stop(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """A coarse meter at a steady load: 28 A on L3 at every look, reported again and never changed. The charger is at
    its minimum and the car draws on. No new value will ever come, so the reports themselves end the wait: stopped
    90 s after the lowering, not before (a value only reported again is given longer than a new one), and not never."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "steady_meter")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    stopped_at = None
    for look in range(12):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=12.0, steady=True)
        if look == 0:
            assert halo.written() == ["1.6,2.10"]
        if halo.turn_off:
            stopped_at = look
            break
    assert stopped_at is not None, "22 A and more on a 20 A fuse for three minutes at its minimum: never stopped"
    assert stopped_at * LOOK_S >= 90, stopped_at
    assert stopped_at * LOOK_S <= 90 + LOOK_S, stopped_at


async def _reloaded(hass: HomeAssistant, halo: _Halo, *, charger: bool) -> None:
    """The site loaded anew (a reload), and with `charger` the charger's entry too (a restart): the controllers are
    new, and only what is stored is remembered."""
    if charger:
        assert await hass.config_entries.async_reload(halo.charger.entry_id)
        await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(halo.site)
    await hass.async_block_till_done()
    halo.controller = controller_of(hass, halo.site)
    halo.cc = controller_of(hass, halo.charger.entry_id)
    halo.controller._yield_now = halo.clock  # noqa: SLF001


@pytest.mark.parametrize("what", ["site_reload", "restart"])
async def test_a_stopped_charge_is_still_resumed_and_told_after_a_reload_or_a_restart(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, what: str
) -> None:
    """Stopped by the rule, its sensor still showing no number, then the site is loaded anew (and the charger with
    it). Nothing in memory says the rule holds it; the reading itself does: told again, not resumed with room for
    8 A only, resumed once all 16 A fit."""
    halo = await _stopped_by_the_rule(hass, monkeypatch, freezer, f"again_{what}", "unavailable")
    await _reloaded(hass, halo, charger=what == "restart")
    assert halo.cc.paused_by_balancing, "the pause is stored with the charger"
    starts = len(halo.turn_on)

    await _look(hass, freezer, halo, 0, form="unavailable", car=0.0, house=12.0)
    assert _notice(hass, halo) is not None, "no notice after the reload, the sensor still away"
    for look in range(1, 60):
        await _look(hass, freezer, halo, look, form="unavailable", car=0.0, house=12.0)
    assert len(halo.turn_on) == starts, "resumed without room for all it asks for"

    for look in range(80):
        await _look(hass, freezer, halo, look, form="unavailable", car=0.0, house=1.0)
        if len(halo.turn_on) > starts:
            break
    assert len(halo.turn_on) == starts + 1, "never resumed after the reload"


@pytest.mark.parametrize(("export_a", "stopped"), [(13.0, True), (15.0, False)])
async def test_at_its_minimum_the_stop_asks_a_phase_that_exports_for_room_for_the_minimum_only(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, export_a: float, stopped: bool
) -> None:
    """L3 over on import, L2 exporting (single-phase solar). Lowered to 6 A while L2 has room for the step; the car
    draws on, and the export grows. The stop takes 6 A off L2 at most: with 7 A of room there it goes out, though
    that is less than the 10 A the step took. With 5 A it does not fit: the charger is kept at its minimum, the
    overload is still decided on at every look, and that is said once."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, f"export_{int(export_a)}")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0, l2=-8.0)
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=12.0, l2=-8.0)
    assert halo.written() == ["1.6,2.10"], "12 A of room on L2 for the 10 A the step takes off"
    since = len(halo.log())
    for look in range(1, 9):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=12.0, l2=-export_a)
        assert _reason(halo) == UNREAD, "the import overload on L3 is left with no decision"
    assert bool(halo.turn_off) is stopped
    held = [entry for entry in halo.log()[since:] if entry.get("detail") == "stop_no_room_on_export"]
    assert len(held) == (0 if stopped else 1)
    assert halo.written() == ["1.6,2.10"]


async def test_the_step_goes_as_far_as_a_phase_that_exports_has_room_for(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The reviewer's example on this 20 A fuse (25 A there: L1 importing 27 A, L2 exporting 20 A): L3 imports 22 A,
    L2 exports 15 A, so it has 5 A of room. 16 A is written; taking 10 A off would overload L2, so 5 A is taken off:
    11 A, at once, not nothing. With no room for an amp the step is held, said once."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "partial")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0, l2=-15.0)
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=6.0, l2=-15.0)
    assert _reason(halo) == UNREAD
    assert halo.written() == ["1.11,2.10"], "held whole, or written past the room on L2"
    assert halo.turn_off == [] and _notice(hass, halo) is not None

    halo.configure.clear()
    since = len(halo.log())
    for look in range(1, 5):  # the car at 11 A, the house up again, and L2 at the limit: no amp of room
        await _look(hass, freezer, halo, look, form="unavailable", car=11.0, house=12.0, l2=-19.8)
    assert halo.written() == [] and halo.turn_off == [] and _reason(halo) == UNREAD
    assert len([e for e in halo.log()[since:] if e.get("detail") == "step_no_room_on_export"]) == 1


async def test_a_sensor_that_comes_and_goes_is_told_each_time_the_rule_takes_hold(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The rule lowers the charger (told), the sensor reads again (the notice goes), then it is away again and the
    rule lowers again: the charger is held again, and that is never silent, whatever the charge was told before.
    While the notice stands nothing is raised again."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "flaps")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=12.0)
    notice = _notice(hass, halo)
    assert notice is not None and halo.written() == ["1.6,2.10"]
    # Only the sensors the charger draws on that cannot be used are named: here all three are away.
    assert notice.translation_placeholders["sensor"].count("sensor.") == 3
    for look in range(12):  # it reads again; the car at 6 A, raised again as the house load goes
        await _look(hass, freezer, halo, look, form=None, car=float(halo.written()[-1].split(",")[0].split(".")[1]), house=1.0)
    assert _notice(hass, halo) is None
    for look in range(10):
        await _look(hass, freezer, halo, look, form="one_of_three_unavailable", car=16.0, house=1.0)
    halo.configure.clear()
    await _look(hass, freezer, halo, 0, form="one_of_three_unavailable", car=16.0, house=12.0)
    assert halo.written() == ["1.6,2.10"], "the rule still acts"
    notice = _notice(hass, halo)
    assert notice is not None, "held again with no notice"
    assert notice.translation_placeholders["sensor"] == f"sensor.{halo.prefix}_l2"
    created = notice.created
    await _look(hass, freezer, halo, 1, form="one_of_three_unavailable", car=6.0, house=12.0)
    assert _notice(hass, halo).created == created  # type: ignore[union-attr]


@pytest.mark.parametrize("form", ["unavailable", "one_of_three_unavailable"])
async def test_a_paused_switch_only_charger_is_resumed_only_with_room_for_its_whole_current_on_every_phase(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, form: str
) -> None:
    """A charger that can only be switched, with current sensors of its own that go away. Paused whole in the
    overload, it is held by the rule. Room on L1 and L2 is not enough while L3 has none for its 16 A (the decision
    it gets while paused names only the phases before the first it could not read: the resume asks every phase it
    draws on); with room on all three it is resumed."""
    from .test_switch_only_balancing import _charging, _world

    world = await _world(hass, monkeypatch, f"sw_{form}", commandable=False)
    site, prefix = f"{world.name}_site", f"{world.name}_b"
    await _charging(world, "b", 16.0)

    async def look(index: int, sensors: str | None, car: float, l1: float, l2: float, l3: float) -> None:
        freezer.tick(timedelta(seconds=LOOK_S))
        world.advance(LOOK_S)
        _charger_sensors(hass, prefix, sensors, car, 0.05 * (index % 2))
        _meter(hass, site, l1, l2, l3, 0.05 * (index % 2))
        await world.tick()

    for index in range(4):
        await look(index, None, 16.0, 19.0, 19.0, 19.0)
    for index in range(10):
        await look(index, form, 16.0, 19.0, 19.0, 19.0)
    assert world.stops("b") == 0
    for index in range(4):
        await look(index, form, 16.0, 28.0, 28.0, 28.0)
        if world.stops("b"):
            break
    assert world.stops("b") == 1
    world.switch("b", "off")
    await hass.async_block_till_done()
    assert world.cc("b").paused_by_balancing
    starts = world.starts("b")

    for index in range(80):  # 20 minutes: 19 A of room on L1 and L2, 8 A on L3
        await look(index, form, 0.0, 0.5, 0.5, 12.0)
    assert world.starts("b") == starts, "resumed with no room for its 16 A on L3"
    for index in range(80):
        await look(index, form, 0.0, 0.5, 0.5, 0.5)
        if world.starts("b") > starts:
            break
    assert world.starts("b") == starts + 1, "never resumed"


# -- the third review


async def _nothing_on_record(hass: HomeAssistant, halo: _Halo) -> None:
    """The site loaded anew, as after a restart: nothing is on record of what it wrote to the charger."""
    assert await hass.config_entries.async_reload(halo.site)
    await hass.async_block_till_done()
    halo.controller = controller_of(hass, halo.site)
    halo.controller._yield_now = halo.clock  # noqa: SLF001
    halo.controller._damper_for(halo.charger.entry_id).forget_write(None)  # noqa: SLF001
    halo.configure.clear()


def _refuse_writes(hass: HomeAssistant) -> list[ServiceCall]:
    refused: list[ServiceCall] = []

    async def configure(call: ServiceCall) -> None:
        refused.append(call)
        raise TimeoutError

    hass.services.async_register("ocpp", "configure", configure)
    return refused


async def test_after_a_restart_a_charger_that_carries_its_minimum_is_still_stopped(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """Lowered to 6 A by the rule, then the site is loaded anew: nothing is on record of what was written, and the
    charge point takes no write. The car draws on and the site stays over. The charge point is read: it carries its
    6 A, so it is at its minimum, no lowering is asked of it, and the charge is stopped 30 s later."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "carries_min")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=12.0)
    assert halo.written() == ["1.6,2.10"]
    await _nothing_on_record(hass, halo)
    halo.cc.adapter.current.last_written_a = None
    refused = _refuse_writes(hass)
    for look in range(1, 12):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=12.0)
        if halo.turn_off:
            break
    assert len(halo.turn_off) == 1, "28 A on a 20 A fuse for nearly three minutes, never stopped"
    assert look <= 4 and refused == []


async def test_a_step_the_charger_refuses_because_it_carries_its_minimum_does_not_start_the_wait_anew(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The site has 16 A on record; the charge point was restarted, carries 6 A and takes no write. The step to the
    minimum is refused at every look and held (it carries no more already), which leaves the 16 A on record. The
    wait at the minimum must run on through that: stopped 30 s after it was first found there."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "refuses")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0)
    await hass.services.async_call(
        "ocpp", "configure", {"devid": halo.prefix, "ocpp_key": "AssignedCurrent", "value": "1.6,2.10"}, blocking=True
    )
    halo.configure.clear()
    halo.cc.adapter.current.last_written_a = None
    refused = _refuse_writes(hass)
    for look in range(12):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=12.0)
        if halo.turn_off:
            break
    assert refused, "the step was asked for"
    assert len(halo.turn_off) == 1, "28 A on a 20 A fuse for three minutes: the wait began anew at every look"
    assert look <= 3


async def test_after_a_restart_the_stop_of_a_charger_at_its_minimum_asks_an_exporting_phase_for_the_minimum_only(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """At its 6 A minimum, the site loaded anew, L2 exporting with 7 A of room. Reckoned from all it asks for, the
    step would need 10 A of room and be held for good; reckoned from the 6 A it carries, it is at its minimum, and
    the stop fits."""
    halo = await _charging_at_16(hass, monkeypatch, freezer, "at_min_export")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=3.0, l2=-8.0)
    await _look(hass, freezer, halo, 0, form="unavailable", car=16.0, house=12.0, l2=-8.0)
    assert halo.written() == ["1.6,2.10"]
    await _nothing_on_record(hass, halo)
    for look in range(1, 8):
        await _look(hass, freezer, halo, look, form="unavailable", car=16.0, house=12.0, l2=-13.0)
        if halo.turn_off:
            break
    assert len(halo.turn_off) == 1, halo.log()[-1].get("detail")


async def test_a_stopped_charge_is_resumed_with_room_for_exactly_its_whole_request(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """16 A asked for and 16.5 A of room: resumed. The site's own safety margin is in that room already; an amp on
    top would mean a 16 A request on a 16 A fuse is never resumed."""
    halo = await _stopped_by_the_rule(hass, monkeypatch, freezer, "exact", "unavailable")
    starts = len(halo.turn_on)
    for look in range(80):
        await _look(hass, freezer, halo, look, form="unavailable", car=0.0, house=3.5)
        if len(halo.turn_on) > starts:
            break
    assert len(halo.turn_on) == starts + 1, "never resumed with room for all it asks for"


async def test_after_a_reload_the_notice_of_a_paused_charge_names_only_the_sensor_with_no_number(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """Paused, the charge point's other sensors only show old values, as a paused charge point's do: the one to
    check is the one that shows no number."""
    halo = await _stopped_by_the_rule(hass, monkeypatch, freezer, "names", "one_unavailable_the_others_silent")
    for look in range(10):
        await _look(hass, freezer, halo, look, form="one_unavailable_the_others_silent", car=0.0, house=12.0)
    await _reloaded(hass, halo, charger=False)
    await _look(hass, freezer, halo, 0, form="one_unavailable_the_others_silent", car=0.0, house=12.0)
    notice = _notice(hass, halo)
    assert notice is not None
    assert notice.translation_placeholders["sensor"] == f"sensor.{halo.prefix}_l2"


async def test_a_switch_only_charger_that_cannot_be_paused_for_an_exporting_phase_says_so_once(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """It can only be paused whole, and L2 exports with less room than its current: no pause, and the log says why,
    once, instead of the plain `switch_only_kept`."""
    from .test_switch_only_balancing import _charging, _world

    world = await _world(hass, monkeypatch, "sw_export", commandable=False)
    site, prefix = f"{world.name}_site", f"{world.name}_b"
    await _charging(world, "b", 16.0)
    for index in range(14):
        freezer.tick(timedelta(seconds=LOOK_S))
        world.advance(LOOK_S)
        _charger_sensors(hass, prefix, None if index < 4 else "unavailable", 16.0, 0.05 * (index % 2))
        _meter(hass, site, 19.0, 19.0, 19.0, 0.05 * (index % 2))
        await world.tick()
    since = len(world.site.regulator_decision_log)
    for index in range(6):
        freezer.tick(timedelta(seconds=LOOK_S))
        world.advance(LOOK_S)
        _charger_sensors(hass, prefix, "unavailable", 16.0)
        _meter(hass, site, 28.0, -8.0, 28.0, 0.05 * (index % 2))
        await world.tick()
    assert world.stops("b") == 0
    details = [entry.get("detail") for entry in world.site.regulator_decision_log[since:]]
    assert details.count("pause_no_room_on_export") == 1, details


async def test_after_a_reload_load_balancing_answers_not_judged_until_its_first_decision(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """What the rule holds is not kept: after a reload its first answer to the safety notices is "not judged", never
    an empty one that would take the charger's notice off and tell it anew."""
    from homeassistant.util import dt as dt_util

    from custom_components.spotnav.site.site_capacity_controller.core import SiteCapacityController

    halo = await _stopped_by_the_rule(hass, monkeypatch, freezer, "not_judged", "unavailable")
    assert [case.code for case in halo.controller.unread_safety_cases(dt_util.utcnow())] == ["charger_unread"]
    # Loaded anew, and asked before load balancing has decided anything.
    recompute = SiteCapacityController._recompute  # noqa: SLF001
    monkeypatch.setattr(SiteCapacityController, "_recompute", lambda self, **_kw: None)
    await _reloaded(hass, halo, charger=False)
    assert halo.controller.unread_safety_cases(dt_util.utcnow()) is None
    monkeypatch.setattr(SiteCapacityController, "_recompute", recompute)
    await _look(hass, freezer, halo, 0, form="unavailable", car=0.0, house=12.0)
    assert [case.code for case in halo.controller.unread_safety_cases(dt_util.utcnow())] == ["charger_unread"]
