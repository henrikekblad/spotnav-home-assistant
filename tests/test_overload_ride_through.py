"""An overload's lowering a charger's write interval refuses waits for its next write instead of stopping the charge,
only while every phase of the site stays within the main fuse's own rating (`decide.overload.ride_through_fits_a`).

From a field review of minute data (plans/write_margin_review_2026-12-19.md): a cloud charger takes a current only
once a minute, and a house step right after a write stopped the charge though the site stayed within its fuse's rating.
A gG main fuse carries 1.25 times its rating for an hour; the rating itself it carries for good, so a wait of one write
interval within it spends the user's safety margin and nothing more. Anything else stops at once, as before: a phase
over the rating, a phase not read fresh, a second charger on the site, a charger that cannot say what it carries, a
wait longer than `RIDE_THROUGH_MAX_WAIT_S`, and a second hold of the same overload past the first one's write.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.spotnav.execution.chargers.base import ASSIGN_RATE_LIMITED
from custom_components.spotnav.execution.controller.decide.balancing import refused_lowering
from custom_components.spotnav.site.regulator import (
    MAGNITUDE_LOWERING_REASON,
    PhaseDecisionBasis,
    RegulatorDecision,
    UNREAD_LOWERING_REASON,
)
from custom_components.spotnav.site.site_capacity_controller.decide.overload import (
    RIDE_THROUGH_MAX_WAIT_S,
    ride_through_fits_a,
)

from .test_field_safety_stop_23_november import _BATTERY_RISES, _BATTERY_STARTS, _the_night

PHASES = ("L1", "L2", "L3")
NOW = 1_000_000.0


def _basis(amps: float | None = 7.8, age: float | None = 2.0) -> PhaseDecisionBasis:
    return PhaseDecisionBasis(
        signed_active_power_w=None,
        signed_active_power_age_s=None,
        measured_current_a=amps,
        measured_current_age_s=age,
        requested_current_a=12.0,
        direction=None,
        confirmed_direction=None,
    )


def _overload(reason: str = "reducing_current_due_to_active_import_overload", **basis: Any) -> RegulatorDecision:
    return RegulatorDecision(
        6.0, reason, "L1", {phase: _basis(**basis) for phase in PHASES}, overload=reason.startswith("reducing")
    )


def _fits(decision: RegulatorDecision | None = None, **overrides: Any) -> float | None:
    """A 25 A fuse with a 3 A margin (a 22 A limit); L1 at 23 A (1 A over the limit, 2 A within the rating), the
    charger drawing 7.8 A of its 8 A, its next write allowed in 5 s."""
    kwargs: dict[str, Any] = {
        "decision": decision or _overload(),
        "sole_charger": True,
        "site_phases": PHASES,
        "margins_a": {"L1": -1.0, "L2": 13.0, "L3": 13.0},
        "phase_age_s": {"L1": 2.0, "L2": 2.0, "L3": 2.0},
        "max_age_s": 120.0,
        "safety_margin_a": 3.0,
        "wait_s": 5.0,
        "now": NOW,
        "held_until": None,
    }
    kwargs.update(overrides)
    return ride_through_fits_a(**kwargs)


def test_within_the_rating_the_charger_may_carry_up_to_the_rating() -> None:
    # 7.8 A drawn and 2 A to the rating on L1: up to 9.8 A carried keeps the site within it.
    assert _fits() == pytest.approx(9.8)
    assert _fits(decision=_overload(MAGNITUDE_LOWERING_REASON)) == pytest.approx(9.8)
    # At the rating itself, still: never above.
    assert _fits(margins_a={"L1": -3.0, "L2": 13.0, "L3": 13.0}) == pytest.approx(7.8)


def test_a_phase_over_the_rating_stops_at_once() -> None:
    assert _fits(margins_a={"L1": -3.01, "L2": 13.0, "L3": 13.0}) is None
    # Any phase of the site, not only the ones the charger draws on.
    assert _fits(margins_a={"L1": -1.0, "L2": 13.0, "L3": -3.5}) is None


@pytest.mark.parametrize(
    ("margins", "ages"),
    [
        ({"L1": -1.0, "L2": None, "L3": 13.0}, {"L1": 2.0, "L2": 2.0, "L3": 2.0}),  # unusable by the site's rules
        ({"L1": -1.0, "L2": 13.0, "L3": 13.0}, {"L1": 2.0, "L2": 121.0, "L3": 2.0}),  # older than the max age
        ({"L1": -1.0, "L2": 13.0, "L3": 13.0}, {"L1": None, "L2": 2.0, "L3": 2.0}),  # no age known
    ],
    ids=["unusable", "stale", "no_age"],
)
def test_a_phase_not_read_fresh_stops_at_once(margins: dict[str, float | None], ages: dict[str, float | None]) -> None:
    assert _fits(margins_a=margins, phase_age_s=ages) is None


def test_a_second_charger_on_the_site_stops_at_once() -> None:
    assert _fits(sole_charger=False) is None


def test_a_charger_that_cannot_say_what_it_carries_stops_at_once() -> None:
    # Its own reading unknown: no room to reckon, and a charger whose reading cannot be used is never held.
    assert _fits(decision=_overload(amps=None)) is None
    assert _fits(decision=_overload(UNREAD_LOWERING_REASON)) is None
    # What it carries, read from the charger itself, unknown: the charger's write path stops, whatever fits.
    assert refused_lowering(6, None, outcome=ASSIGN_RATE_LIMITED, power_control=False, fits_a=9.8).stop
    assert not refused_lowering(6, 8.0, outcome=ASSIGN_RATE_LIMITED, power_control=False, fits_a=9.8).stop
    assert refused_lowering(6, 10.0, outcome=ASSIGN_RATE_LIMITED, power_control=False, fits_a=9.8).stop


def test_a_wait_longer_than_one_cloud_interval_stops_at_once() -> None:
    assert RIDE_THROUGH_MAX_WAIT_S == 60.0
    assert _fits(wait_s=60.0) == pytest.approx(9.8)
    assert _fits(wait_s=60.5) is None
    assert _fits(wait_s=890.0) is None  # Zaptec's 15 minutes
    # No wait that ends at a known time (a refusal for another budget): a stop.
    assert _fits(wait_s=0.0) is None


def test_a_hold_never_chains_past_the_first_holds_write() -> None:
    # Within the first hold's wait (its end at NOW + 5): held again.
    assert _fits(now=NOW + 3.0, wait_s=2.0, held_until=NOW + 5.0) == pytest.approx(9.8)
    # A write went out at that end and the overload is still there: the next refusal stops.
    assert _fits(now=NOW + 6.0, wait_s=9.0, held_until=NOW + 5.0) is None


def test_only_an_overloads_lowering_rides_through() -> None:
    assert _fits(decision=RegulatorDecision(10.0, "decrease_confirmed_safe", "L1", {"L1": _basis()})) is None


# -- end to end: the night's site (a 25 A fuse, a 3 A margin, an Alfen that takes a write every 10 s) ---------------


async def test_the_held_lowering_goes_out_at_the_first_write_allowed(hass: HomeAssistant, monkeypatch, freezer) -> None:
    """Held, the lowering is not left to the next reading: a pass runs when the charger's interval ends."""
    night = await _the_night(hass, monkeypatch, freezer, "ridetimer")
    stops, writes = night.stops, len(night.writes)
    night.house = _BATTERY_STARTS
    await night.step()
    night.house = _BATTERY_RISES
    await night.step()
    assert night.writes[writes:] == [8] and night.stops == stops, f"{night.writes}\n{night.log()}"
    held_until = night.sc._ride_through_until[night.entry_id]  # noqa: SLF001
    assert held_until == pytest.approx(night.write_times[-1] + 10.0)
    # No reading comes; the time reaches the end of the charger's interval.
    freezer.move_to(dt_util.utc_from_timestamp(held_until) + timedelta(seconds=0.6))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert night.writes[writes:] == [8, 6], f"{night.writes}\n{night.log()}"
    assert night.write_times[-1] - held_until == pytest.approx(0.6, abs=0.01)
    assert night.stops == stops and night.on


async def test_a_second_refusal_after_the_held_lowering_went_out_stops(hass: HomeAssistant, monkeypatch, freezer) -> None:
    """The held lowering went out; still over the limit, the next lowering inside the new interval is no second hold."""
    night = await _the_night(hass, monkeypatch, freezer, "ridechain", amps=16)
    writes = len(night.writes)
    night.house = (7.5, 1.2, 1.0)
    await night.step()
    # L1 at some 24 A within the charger's 10 s: held, and the lowering goes out at its next write.
    night.house = (10.0, 1.2, 1.0)
    await night.step()
    await night.step()
    assert night.writes[writes:] == [13, 11], f"{night.writes}\n{night.log()}"
    assert night.entry_id in night.sc._ride_through_until  # noqa: SLF001
    # More within the new interval, L1 at some 23 A, still within the rating: a refusal, and this time the stop.
    await night.overloaded_until_stopped(((12.0, 1.2, 1.0),))
    assert night.cc.rate_limited_stop_at is not None
    assert night.writes[writes:] == [13, 11], f"{night.writes}\n{night.log()}"


async def test_a_pass_out_of_the_overload_ends_the_hold(hass: HomeAssistant, monkeypatch, freezer) -> None:
    night = await _the_night(hass, monkeypatch, freezer, "rideend")
    night.house = _BATTERY_STARTS
    await night.step()
    night.house = _BATTERY_RISES
    await night.step()
    assert night.entry_id in night.sc._ride_through_until  # noqa: SLF001
    night.house = (1.4, 1.2, 1.0)
    for _ in range(3):
        await night.step()
    assert night.entry_id not in night.sc._ride_through_until  # noqa: SLF001
