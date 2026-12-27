"""A hold whose battery discharges did not take it (`not_obeyed:hold:discharging`): a mode the plant ignores, as an
EcoFlow "Native" hold on a firmware that drops it. Counted only once every write of the hold reads back and the monitor
has judged it (a hold ignored from its start is the monitor's `no_effect`), never under a peak cover or the expiry test's silence, and under a hold that is a floor at the SoC only once the SoC fell too."""

from __future__ import annotations

from datetime import timedelta

from custom_components.spotnav.battery.commands import GOODWE_CONTROL, control_for
from custom_components.spotnav.battery.executor import (
    HOLD_DISCHARGE_FLOOR_PP,
    HOLD_DISCHARGE_S,
    MANAGEMENT_BLOCK_S,
    Executor,
)
from tests.battery_control_fakes import SIGENERGY_STATES, T0, TICK, FakeBattery, events, run

PV_FIRST_CONTROL = control_for("sigenergy", "pv_first")


def _looks(seconds: float) -> int:
    return int(seconds / TICK.total_seconds()) + 1


def _held() -> tuple[Executor, FakeBattery, object]:
    assert PV_FIRST_CONTROL is not None
    executor = Executor(PV_FIRST_CONTROL)
    battery = FakeBattery(PV_FIRST_CONTROL, dict(SIGENERGY_STATES))
    # Entered on a battery standing still (as at a reserve), so the monitor can only call a later discharge partial:
    # taken, and still for a while under it.
    now, _ = run(executor, battery, T0, _looks(900), "hold", power_kw=0.0)
    assert executor.state.phase == "active" and executor.state.action == "hold"
    return executor, battery, now


def test_a_hold_whose_battery_discharges_for_five_minutes_is_handed_back_and_blocked() -> None:
    executor, battery, now = _held()
    now, results = run(executor, battery, now, _looks(HOLD_DISCHARGE_S) - 2, "hold", power_kw=-2.3)
    assert events(results, "hand_back") == []
    # The monitor's own verdict first (three readings a minute apart), then the discharge counts.
    _now, results = run(executor, battery, now, _looks(4 * 60) + 8, "hold", power_kw=-2.3)
    assert events(results, "hand_back")[0]["reason"] == "not_obeyed:hold:discharging"
    assert executor.state.blocked == "not_obeyed:hold:discharging"


def test_its_block_clears_by_itself() -> None:
    executor, battery, now = _held()
    now, _ = run(executor, battery, now, _looks(HOLD_DISCHARGE_S + 4 * 60) + 12, "hold", power_kw=-2.3)
    assert executor.state.phase == "blocked"
    _now, results = run(executor, battery, now + timedelta(seconds=MANAGEMENT_BLOCK_S), 1, "self_consume")
    assert events(results, "unblocked")[0]["reason"] == "not_obeyed:hold:discharging"


def test_a_short_or_small_discharge_under_a_hold_is_no_reason_to_hand_back() -> None:
    executor, battery, now = _held()
    now, _ = run(executor, battery, now, _looks(HOLD_DISCHARGE_S) - 5, "hold", power_kw=-2.0)
    now, _ = run(executor, battery, now, 2, "hold", power_kw=0.0)
    now, results = run(executor, battery, now, _looks(HOLD_DISCHARGE_S) - 5, "hold", power_kw=-2.0)
    assert events(results, "hand_back") == []
    _now, results = run(executor, battery, now, _looks(4 * HOLD_DISCHARGE_S), "hold", power_kw=-0.4)
    assert events(results, "hand_back") == [] and executor.state.phase == "active", "standby draw is no discharge"


def test_the_expiry_tests_fall_back_is_no_discharge_against_the_hold() -> None:
    executor, battery, now = _held()
    _now, results = run(
        executor, battery, now, _looks(2 * HOLD_DISCHARGE_S), "hold", power_kw=-2.3, expiry_probe=True
    )
    assert not any(str(e["reason"]).startswith("not_obeyed") for e in events(results, "hand_back"))


def test_under_a_floor_hold_the_soc_must_fall_as_well() -> None:
    assert GOODWE_CONTROL.hold_grid_guard
    executor = Executor(GOODWE_CONTROL)
    from tests.test_battery_goodwe_tesla import GOODWE_STATES, _Fake

    battery = _Fake(GOODWE_CONTROL, dict(GOODWE_STATES), soc_pct=42.7)
    now, _ = run(executor, battery, T0, _looks(900), "hold")
    assert executor.state.phase == "active"
    # Down to the floor: discharging long, the SoC barely moves.
    now, results = run(executor, battery, now, _looks(2 * HOLD_DISCHARGE_S), "hold", power_kw=-2.0)
    assert events(results, "hand_back") == []
    battery.soc_pct = 42.7 - HOLD_DISCHARGE_FLOOR_PP
    _now, results = run(executor, battery, now, 2, "hold", power_kw=-2.0)
    assert events(results, "hand_back")[0]["reason"] == "not_obeyed:hold:discharging"


def test_a_hold_ignored_from_its_start_is_left_to_the_monitor() -> None:
    assert PV_FIRST_CONTROL is not None
    executor = Executor(PV_FIRST_CONTROL)
    battery = FakeBattery(PV_FIRST_CONTROL, dict(SIGENERGY_STATES))
    _now, results = run(executor, battery, T0, _looks(2 * HOLD_DISCHARGE_S), "hold", power_kw=-2.3)
    reasons = [str(e["reason"]) for e in events(results, "hand_back")]
    assert "not_obeyed:hold:discharging" not in reasons
