"""The regulator's inputs and the lost measurement as pure decisions (`site/site_capacity_controller/decide/
regulation.py`)."""

from __future__ import annotations

import pytest

from custom_components.spotnav.site.site_capacity import PhaseValue
from custom_components.spotnav.site.site_capacity_controller.decide import regulation as d

_CAUSES = ("import_target", "battery_shares_fuse", "house_consumption")


@pytest.mark.parametrize(
    ("running", "start", "floor"),
    [
        (None, None, 6.0),
        (None, 3.77, 3.77),  # a DC charger's start floor
        (2.5, 3.77, 2.5),  # its running minimum wins
        (True, 3.77, 3.77),  # a bool is no number
        (None, 6.0, 6.0),
        (None, 8.0, 6.0),  # never above 6 A
        (None, 0.0, 6.0),
        (None, -1.0, 6.0),
        ("4", None, 6.0),
        # A running minimum at or above 6 A does not shadow a DC charger's start floor below it (refactor finding,
        # step 3: `charger_floor_a`).
        (8.0, 3.77, 3.77),
        (6.0, 3.77, 3.77),
        (8.0, None, 6.0),
        (0.0, 3.77, 3.77),
    ],
)
def test_a_chargers_floor(running, start, floor) -> None:
    assert d.charger_floor_a(running, start) == floor


@pytest.mark.parametrize(
    ("minimum", "floor", "setpoint"),
    [
        (6.0, 6.0, 6),
        (5.0, 6.0, 6),  # never below 6 A on an AC charger
        (6.2, 6.0, 7),
        (7.0000000001, 6.0, 7),  # a float a hair above a whole amp is that amp
        (3.77, 3.77, 3.77),  # a DC floor as it is
        (3.0, 3.77, 3.77),
        (4.2, 3.77, 5),
    ],
)
def test_a_chargers_minimum_setpoint(minimum, floor, setpoint) -> None:
    assert d.minimum_setpoint(minimum, floor) == setpoint


@pytest.mark.parametrize(
    ("loaded", "charging", "pending", "balancing", "requested"),
    [
        (False, True, False, 16.0, 0.0),
        (True, False, False, 16.0, 0.0),
        (True, False, True, 16, 16.0),  # a start on its way asks for what it was given
        (True, True, False, None, None),
        (True, True, False, 10.0, 10.0),
    ],
)
def test_what_a_charger_asks_for(loaded, charging, pending, balancing, requested) -> None:
    got = d.requested_current_a(loaded=loaded, charging=charging, start_pending=pending, balancing_a=balancing)
    assert got == requested and (got is None or isinstance(got, float))


def test_the_tightest_margin() -> None:
    assert d.tightest_margin_a(("L1", "L2"), {"L1": 3.0, "L2": -1.0, "L3": -9.0}) == -1.0
    assert d.tightest_margin_a(("L1", "L2"), {"L1": None, "L2": 2.0}) == 2.0
    assert d.tightest_margin_a(("L1",), {"L1": None}) is None
    assert d.tightest_margin_a((), {"L1": 1.0}) is None


@pytest.mark.parametrize(
    ("written", "proposed", "kept"),
    [
        (10, 8.0, 10.0),  # the written current, never less
        (10.0, None, 10.0),
        (10.0, 12.0, 12.0),  # a proposal above it stands
        (None, 8.0, 8.0),
        (4.0, 8.0, 8.0),  # written below the minimum: the proposal
        (None, 0.0, None),  # no pause from a still phase
        (None, None, None),
        (True, 8.0, 8.0),  # a bool is not a current
        (6.0, 6.0, 6.0),
    ],
)
def test_a_still_phase_keeps_what_was_written(written, proposed, kept) -> None:
    assert d.held_still_proposal(written_a=written, min_current_a=6.0, proposed=proposed) == kept


@pytest.mark.parametrize(
    ("assigned", "target", "requested", "margins", "battery", "result"),
    [
        # The import target's held cap holds what was written.
        (8.0, d.TargetHold(True, 8.2), 16.0, [5.0], False, (8.0, "import_target")),
        (8.0, d.TargetHold(True, 7.5), 16.0, [5.0], False, (8.0, "import_target")),  # within half an amp
        (9.0, d.TargetHold(True, 8.0), 16.0, [5.0], False, (9.0, None)),  # above the cap: not the target's
        (5.0, d.TargetHold(True, 8.0), 16.0, [1.0], False, (5.0, "house_consumption")),  # below the minimum
        (8.0, d.TargetHold(False, 8.0), 16.0, [1.0], True, (8.0, "battery_shares_fuse")),  # not lowered by it
        # The fuse.
        (8.0, d.TargetHold(False, None), 16.0, [2.0], False, (8.0, "house_consumption")),
        (8.0, d.TargetHold(False, None), 16.0, [2.1], False, (8.0, None)),  # not at the fuse
        (8.0, d.TargetHold(False, None), 16.0, [None], False, (8.0, None)),
        (8.0, d.TargetHold(False, None), 16.0, [None, -1.0], True, (8.0, "battery_shares_fuse")),
        # Not held below the request.
        (15.6, d.TargetHold(False, None), 16.0, [0.0], False, (None, None)),
        (None, d.TargetHold(False, None), 16.0, [0.0], False, (None, None)),
        (8.0, d.TargetHold(False, None), None, [0.0], False, (None, None)),
    ],
)
def test_what_load_balancing_holds_a_charger_to_and_why(assigned, target, requested, margins, battery, result) -> None:
    assert (
        d.limit_cause(
            assigned_a=assigned,
            minimum_a=6.0,
            target=target,
            requested_a=requested,
            margins_a=margins,
            battery_charging=battery,
            at_fuse_margin_a=2.0,
            causes=_CAUSES,
        )
        == result
    )


def test_a_battery_charging_reading() -> None:
    assert d.battery_charging(PhaseValue(300.0, age_s=9999.0), 300.0)  # any age
    assert not d.battery_charging(PhaseValue(299.0), 300.0)
    assert not d.battery_charging(PhaseValue(None, problem="unavailable"), 300.0)
    assert not d.battery_charging(None, 300.0)


def test_the_lost_measurements_clock() -> None:
    assert not d.lost_long_enough(None, 100.0, 30.0)
    assert not d.lost_long_enough(80.0, 100.0, 30.0)
    assert d.lost_long_enough(70.0, 100.0, 30.0)
    assert d.unhealthy_since(unhealthy=True, since=None, now=5.0) == 5.0
    assert d.unhealthy_since(unhealthy=True, since=2.0, now=5.0) == 2.0
    assert d.unhealthy_since(unhealthy=False, since=2.0, now=5.0) is None


@pytest.mark.parametrize(
    ("charging", "pending", "paused", "settling", "written", "above"),
    [
        (False, False, False, False, 16.0, False),  # off
        (True, False, True, False, 16.0, False),  # paused
        (True, False, False, True, 16.0, False),  # our stop settles
        (True, False, False, False, 16.0, True),
        (False, True, False, False, 6.0, False),  # at its minimum
        (True, False, False, False, None, None),  # its reading decides
    ],
)
def test_a_charge_above_its_minimum_by_what_the_site_knows(charging, pending, paused, settling, written, above) -> None:
    assert (
        d.above_minimum_by_state(
            charging=charging,
            start_pending=pending,
            paused_by_balancing=paused,
            stop_settling=settling,
            minimum_a=6.0,
            written_a=written,
        )
        is above
    )


@pytest.mark.parametrize(
    ("readings", "above"),
    [
        ([], True),  # nothing fresh: taken as above
        ([PhaseValue(6.5, age_s=1.0)], False),  # a car at its minimum reads a little either side
        ([PhaseValue(7.0, age_s=1.0)], False),
        ([PhaseValue(7.1, age_s=1.0), PhaseValue(0.0, age_s=1.0)], True),
        ([PhaseValue(16.0, age_s=500.0)], True),  # stale: not a reading, so above
        ([PhaseValue(16.0, age_s=None)], True),
        ([None, PhaseValue(6.0, age_s=1.0)], False),
    ],
)
def test_a_charge_above_its_minimum_by_its_own_reading(readings, above) -> None:
    assert d.fresh_readings_above_minimum(readings, max_age_s=120.0, minimum_a=6.0, above_a=1.0) is above


@pytest.mark.parametrize(
    ("held", "warned_at", "now", "notice"),
    [
        (False, None, 100.0, "none"),  # not held at its minimum: nothing to tell
        (False, 0.0, 9000.0, "none"),
        (True, None, 100.0, "mark"),  # the step warned of it: the time is noted
        (True, 0.0, 3599.0, "none"),  # within the hour
        (True, 0.0, 3600.0, "warn"),  # an hour on: told again
        (True, 3600.0, 7199.0, "none"),
    ],
)
def test_lost_hold_notice(held: bool, warned_at: float | None, now: float, notice: str) -> None:
    assert d.lost_hold_notice(held=held, warned_at=warned_at, now=now, repeat_s=3600.0) == notice
