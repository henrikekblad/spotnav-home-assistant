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
from homeassistant.core import HomeAssistant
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


def _meter(hass: HomeAssistant, site: str, l1: float, l2: float, l3: float, wobble: float) -> None:
    """The site's derived meter, all of it live."""
    _site_a(hass, site, l1 + wobble, l2 + wobble, l3 + wobble)
    for suffix in SENSORS:
        hass.states.async_set(f"sensor.{site}_voltage_{suffix}", str(230.0 + wobble), {"unit_of_measurement": "V"})
        hass.states.async_set(f"sensor.{site}_reactive_{suffix}", str(wobble), {"unit_of_measurement": "var"})


async def _look(
    hass: HomeAssistant, freezer: Any, halo: _Halo, look: int, *, form: str | None, car: float, house: float,
    reads: float | None = None,
) -> None:
    """One look 15 s on: the car draws `car` A on every phase, the house `house` A on L3; the charger's sensors show
    `reads` (the car's draw unless given) in the way `form` says."""
    freezer.tick(timedelta(seconds=LOOK_S))
    halo.advance(LOOK_S)
    wobble = 0.05 * (look % 2)
    _charger_sensors(hass, halo.prefix, form, car if reads is None else reads, wobble)
    _meter(hass, halo.site, 1.6 + car, 1.0 + car, house + car, wobble)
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
    held while a phase that nets to export has no room for all the charger asks for."""
    from custom_components.spotnav.site.regulator import PhaseDecisionBasis, RegulatorDecision
    from custom_components.spotnav.site.site_capacity_controller.decide.overload import (
        unread_over_phases,
        unread_stop_fits,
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
    assert unread_stop_fits(known, {"L1": 16.0, "L3": -4.0}) is True  # type: ignore[arg-type]
    assert unread_stop_fits(known, {"L1": 15.9, "L3": -4.0}) is False  # type: ignore[arg-type]
    assert unread_stop_fits(known, {"L3": -4.0}) is False  # type: ignore[arg-type]
