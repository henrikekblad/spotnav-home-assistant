"""A lowering into a rate-limited charger's write margin waits for its next write instead of stopping the charge, and
is logged as a lowering.

A beta site (2026-12-17 16:56 UTC): a Sigenergy DC charger, which takes a new limit only every 10 s, on a 20 A fuse
with yield stepping on. The charge started at 12 A with the room the write keeps free for a house step
(`regulator.rate_limit_margin_a`); two seconds later the house read 0.85 A more, the regulator's proposal fell to
11 A, and the yield stepper passed that reduction on as urgent. An urgent write went out as a must-lower; the charger's
interval refused it, and a refused must-lower stops the charge: the DC charger was stopped "to protect the fuse" with
the site at 7.5 A of 20, then restarted, over and over. The write margin is there for exactly such a step: a charger
set at no more than the fuse allows with its own margin kept (`RegulatorDecision.fuse_room_a`) stays under the fuse
until its next write, so that lowering is held and tried again. A lowering in the protection band still stops the
charge when the charger cannot take it in time; so does an overload, unless the site stays within the main fuse's own
rating until that next write (`decide.overload.ride_through_fits_a`).
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.const import CONF_YIELD_STEPPING_ENABLED
from custom_components.spotnav.execution.chargers.base import ASSIGN_RATE_LIMITED
from custom_components.spotnav.execution.controller.decide.balancing import refused_lowering
from custom_components.spotnav.site.regulator import RegulatorDecision
from custom_components.spotnav.site.site_capacity_controller.decide.overload import lowering_fits_a
from custom_components.spotnav.site.site_capacity_controller.decide.reasons import logged_reason

from .test_field_safety_stop_23_november import _the_night


# -- the rule at the charger ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("amps", "carried", "fits_a", "stop"),
    [
        (11, 12.0, None, True),  # as before: a refused lowering below what the charger carries stops
        (11, 12.0, 13.0, False),  # what it carries fits the fuse: held, tried again
        (11, 12.0, 12.0, False),
        (11, 12.0, 11.9, True),  # carries more than the fuse allows: the stop
        (11, None, 13.0, True),  # what it carries is not known: the stop, whatever fits
        (12, 12.0, None, False),  # already at the proposal
    ],
)
def test_a_refused_lowering_is_held_only_while_what_the_charger_carries_fits(
    amps: int, carried: float | None, fits_a: float | None, stop: bool
) -> None:
    refused = refused_lowering(amps, carried, outcome=ASSIGN_RATE_LIMITED, power_control=True, fits_a=fits_a)
    assert refused.stop is stop


def test_only_the_chargers_own_write_interval_holds_a_lowering_that_fits() -> None:
    # Refused for any other reason (the write failed, the charger is unreadable): no write margin, the stop.
    assert refused_lowering(11, 12.0, outcome="failed", power_control=True, fits_a=13.0).stop
    assert not refused_lowering(11, 12.0, outcome=ASSIGN_RATE_LIMITED, power_control=True, fits_a=13.0).stop


# -- the room the regulator gives ----------------------------------------------------------------------------------


def _decide(*, site_l1_a: float, measured_a: float, write_margin_a: float) -> RegulatorDecision:
    """One three-phase charger on a 20 A fuse with a 1 A margin (a 19 A limit), L2 and L3 at 3.7 A."""
    from dataclasses import replace

    from .test_regulator import _charger, _decide as decide, _site_result

    request = replace(_charger(18.0, measured_a, min_current_a=2.17), write_margin_a=write_margin_a)
    return decide(_site_result(site_l1_a * 230.0, 3.7 * 230.0, 3.7 * 230.0), request)


def test_the_room_is_known_on_an_increase_and_left_out_of_an_overload() -> None:
    """The reported pass: the DC charger reads 2.19 A of its 12 A, the house's L1 is at 7.5 A of a 19 A limit, and
    2.2 A is kept free for the charger's interval (that day's margin): 11 A is proposed, 13.69 A would still fit."""
    margin = 500.0 / 230.0
    decision = _decide(site_l1_a=7.5, measured_a=2.19, write_margin_a=margin)
    assert decision.reason == "increase_within_safe_uncredited_margin"
    assert decision.proposed_current_a == 11.0
    assert decision.fuse_room_a == pytest.approx(2.19 + 19.0 - 7.5)
    over = _decide(site_l1_a=20.5, measured_a=12.0, write_margin_a=margin)
    assert over.reason == "reducing_current_due_to_active_import_overload"
    assert over.fuse_room_a is None


def test_only_an_urgent_lowering_that_is_no_overload_may_wait_for_the_charger() -> None:
    room = RegulatorDecision(11.0, "increase_within_safe_uncredited_margin", "L1", fuse_room_a=13.7)
    assert lowering_fits_a(decision=room, damping_reason="urgent") == 13.7
    # The protection band (the site within an ampere of its limit) is a fuse matter: never held.
    assert lowering_fits_a(decision=room, damping_reason="protection") is None
    # Another charger on the site may be given the room of the lower proposal: no wait there.
    assert lowering_fits_a(decision=room, damping_reason="urgent", sole_charger=False) is None
    overload = RegulatorDecision(8.0, "reducing_current_due_to_active_import_overload", "L1", overload=True)
    assert lowering_fits_a(decision=overload, damping_reason="urgent") is None
    assert lowering_fits_a(decision=RegulatorDecision(10.0, "decrease_confirmed_safe", "L1"), damping_reason="urgent") is None


def test_a_raise_on_the_chargers_draw_that_gives_it_less_than_it_was_set_to_is_told_as_a_lowering() -> None:
    increase = "increase_within_safe_uncredited_margin"
    assert logged_reason(increase, 11.0, 12) == "lowering_within_safe_uncredited_margin"
    assert logged_reason(increase, 12.0, 12) == increase
    assert logged_reason(increase, 13.0, 12) == increase
    assert logged_reason(increase, 12.0, None) == increase  # the first write after a start
    assert logged_reason("decrease_confirmed_safe", 10.0, 12) == "decrease_confirmed_safe"


# -- end to end: a rate-limited charger with yield stepping on ------------------------------------------------------


async def _stepping_night(hass: HomeAssistant, monkeypatch, freezer, name: str):
    """The night's site (`test_field_safety_stop_23_november`): an Alfen over modbus that takes a write every 10 s,
    stopped for it a day before (so each write keeps 1.5 A free), the plan's charge at 16 A, with yield stepping on:
    every reduction the regulator proposes reaches the damper as urgent."""
    night = await _the_night(hass, monkeypatch, freezer, name, signed=True, amps=16, margin=True)
    night.cc._rate_limited_stop_at = dt_util.utcnow() - timedelta(days=1)  # noqa: SLF001
    monkeypatch.setattr(night.sc, "config", {**night.sc.config, CONF_YIELD_STEPPING_ENABLED: True})
    # The signed site's direction is confirmed by now: the charge is the regulator's, as one started after it is.
    night.sc._direction_at_charge_start[night.entry_id] = True  # noqa: SLF001
    await night.run(30.0)
    return night


async def test_a_lowering_into_the_write_margin_inside_the_interval_waits_for_the_next_write(
    hass: HomeAssistant, monkeypatch, freezer
) -> None:
    night = await _stepping_night(hass, monkeypatch, freezer, "noisewithin")
    # The house at 7.5 A on L1: the car is cut to 11 A. Then stopped and started again, as the DC charger was: the
    # regulator's first write after the start is its proposal, with 1.5 A of the 22 A limit kept free.
    night.house = (7.5, 1.2, 1.0)
    await night.run(20.0)
    await night.cc.async_stop()
    await night.run(15.0)
    assert await night.cc.async_start(amps=16, manual=True)
    for _ in range(6):
        await night.step()
        if any(entry["detail"] == "first_write" for entry in night.sc.regulator_decision_log[-2:]):
            break
    first = night.limit
    stops, writes = night.stops, len(night.writes)
    # The house up within the charger's 10 s, the site at 21 A of 22: 1 A is left, less than the 1.5 A the write
    # margin keeps free, so no raise; but what the car is set to still fits the fuse with its own margin (1 A more
    # would), so it is held at its setting, neither stopped nor lowered. The margin keeps a raise short; it never takes
    # current off a charge the fuse has room for. (This test once expected an ampere off here: the car's draw, a
    # little under its setting, rounded down. Repeated at every write that walked a cloud charger down an ampere a
    # minute, `test_write_margin_ratchet.py`.)
    night.house = (21.0 - first, 1.2, 1.0)
    await night.step()
    assert night.stops == stops and night.on, f"stopped for a lowering into the write margin\n{night.log()}"
    assert night.writes[writes:] == [], f"{night.writes}\n{night.log()}"
    # Nor lowered at the charger's next write.
    for _ in range(3):
        await night.step()
    assert night.stops == stops and night.on, night.log()
    assert night.writes[writes:] == [], f"{night.writes}\n{night.log()}"
    assert night.limit == first, night.log()
    # The start's first write told as the raise it is, and nothing written after it.
    wrote = [entry for entry in night.sc.regulator_decision_log if entry["outcome"] == "wrote"]
    assert (wrote[-1]["to_a"], wrote[-1]["reason"]) == (first, "increase_within_safe_uncredited_margin"), wrote[-1]


async def test_an_overload_inside_the_interval_over_the_rating_still_stops_the_charge(
    hass: HomeAssistant, monkeypatch, freezer
) -> None:
    night = await _stepping_night(hass, monkeypatch, freezer, "overwithin")
    writes = len(night.writes)
    # The cut to 12 A, then L1 at some 26.5 A within the charger's 10 s, over the 25 A rating: the stop.
    await night.overloaded_until_stopped(((7.5, 1.2, 1.0), (14.5, 1.2, 1.0)))
    assert night.writes[writes:] == [12], f"{night.writes}\n{night.log()}"


async def test_an_overload_inside_the_interval_within_the_rating_waits_for_the_next_write(
    hass: HomeAssistant, monkeypatch, freezer
) -> None:
    night = await _stepping_night(hass, monkeypatch, freezer, "overheld")
    stops, writes = night.stops, len(night.writes)
    night.house = (7.5, 1.2, 1.0)
    await night.step()
    # L1 at some 24 A within the charger's 10 s: over the 22 A limit, within the 25 A rating.
    night.house = (12.0, 1.2, 1.0)
    await night.step()
    assert night.stops == stops and night.on and night.writes[writes:] == [12], f"{night.writes}\n{night.log()}"
    await night.step()
    assert night.stops == stops and night.on, night.log()
    assert len(night.writes[writes:]) == 2 and night.writes[-1] < 12, f"{night.writes}\n{night.log()}"
