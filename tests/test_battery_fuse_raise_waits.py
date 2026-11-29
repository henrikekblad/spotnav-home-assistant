"""In a hand-back for the fuse, or one a near fuse hurries, a write that can raise the power (a number set to more
than it reads, or to follow its maximum) waits until every stop ahead of it in the hand-back's order has read back:
were the stop lost while the raise landed, the plant would charge at more than it did. A write that lowers or stops
is never held up. Every write goes to a fake plant; nothing reaches a device.

One form is left as it was, because its writes are recorded look by look (`fixtures/battery/golden/*`,
`fuse_charge`): a hand-back begun for the fuse whose stop is written, in that same look, over a value SpotNav had
read back. Its raise still goes out with the stop (`test_a_raise_in_the_batch_of_a_stop_whose_call_fails...`)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.spotnav.battery.commands import FOLLOWS_MAX, SOLAREDGE_CONTROL, SOLAX_CONTROL
from custom_components.spotnav.battery.executor import Executor
from tests.battery_control_fakes import SOLAREDGE_STATES, SOLAX_STATES, T0, FakeBattery, events, run, written
from tests.test_battery_fuse_hand_back import _awaiting, _fuse_look_after_write, _grid_chargers
from tests.test_battery_golden_traces import Rig

NEAR = {"headroom_a": 0.5}
SELF_USE = "Maximize Self Consumption"
RAISES = [("charge_limit", 5000.0), ("command_timeout", 3600.0)]


def _solaredge_charging(**kwargs: Any) -> tuple[Executor, FakeBattery, Any]:
    battery = FakeBattery(SOLAREDGE_CONTROL, dict(SOLAREDGE_STATES), **kwargs)
    executor = Executor(SOLAREDGE_CONTROL)
    now, _results = run(executor, battery, T0, 20, "grid_charge", 2.0)
    assert executor.state.phase == "active" and battery.states["charge_limit"] == "2000"
    return executor, battery, now


@pytest.mark.parametrize("how", ["drops", "shows_late"])
def test_solaredges_charge_limit_goes_up_only_after_the_mode_sent_over_the_awaited_one_has_read_back(how: str) -> None:
    executor, battery, now = _awaiting(SOLAREDGE_CONTROL, SOLAREDGE_STATES, "command_mode", **{how: {"command_mode"}})
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [("command_mode", SELF_USE)] and battery.took()["charge_limit"] == "2000"
    _now, results = run(executor, battery, now, 4, "self_consume")
    assert written(results) == RAISES and battery.states["charge_limit"] == "5000"
    assert executor.state.phase == "idle"


def test_a_hurried_hand_back_raises_solaredges_charge_limit_only_after_the_mode_has_read_back() -> None:
    """The plan ends the charge with the fuse near, and the mode that stops it is lost."""
    executor, battery, now = _solaredge_charging()
    battery.drops = {"command_mode"}
    now, results = run(executor, battery, now, 6, None, **NEAR)
    assert {role for role, _value in written(results)} == {"command_mode"} and len(written(results)) >= 2
    assert battery.states["charge_limit"] == "2000", "the plant still charges: its limit stays where the charge put it"
    battery.drops = set()
    _now, results = run(executor, battery, now, 6, None, **NEAR)
    assert written(results) == [("command_mode", SELF_USE), *RAISES] and len([r for r in results if r.ops]) == 2
    assert battery.states["charge_limit"] == "5000" and executor.state.phase == "idle"


@pytest.mark.xfail(strict=True, reason="recorded look by look (golden fuse_charge): the owner decides on the recordings")
def test_a_raise_in_the_batch_of_a_stop_whose_call_fails_is_not_sent() -> None:
    """A hand-back begun for the fuse, every value read back before: the mode's call fails in the batch that also
    raises the limit. Holding the raise back moves recorded writes to the next look (SolarEdge, Kostal, Fronius)."""
    executor, battery, now = _solaredge_charging()
    battery.raises = {"command_mode"}
    _now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    assert battery.states["charge_limit"] == "2000"


def test_a_write_that_lowers_or_stops_goes_out_with_the_stop() -> None:
    """SolaX: the power and the autorepeat go to 0 in the look that disables the remote control."""
    executor, battery, now = _awaiting(SOLAX_CONTROL, SOLAX_STATES, "power_control", drops={"power_control"})
    _now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [
        ("power_control", "Disabled"), ("trigger", True), ("active_power", 0.0), ("autorepeat", 0.0),
    ]


def _raises(value: Any, shown: str | None) -> bool:
    if value == FOLLOWS_MAX:
        return True
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        now = float(shown)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return True
    return now * float(value) >= 0 and abs(float(value)) > abs(now)


@pytest.mark.parametrize("rig", _grid_chargers(), ids=lambda rig: rig.name)
def test_no_recipe_raises_a_number_in_the_look_that_sends_the_stop_over_an_awaited_write(rig: Rig) -> None:
    """Kostal's charge rate back to its maximum waits as SolarEdge's limit does: its charge loop would send the
    higher rate if Charge Start off were lost. Victron's charge power back to -1 (no limit) and Fronius's negative
    discharge limit back to 100 % are no raise: Victron's grid setpoint drives the import and the limit only bounds
    what the battery takes of it, and Fronius's limit moved across 0 ends the forced charge by itself."""
    control = rig.control
    seen_stop = False
    for index in range(12):
        found = _fuse_look_after_write(rig, index)
        if found is None:
            break
        session, awaited, _wrote = found
        state = session.executor.state
        stops = [name for name in session.executor.control.peak_first.get("grid_charge", ()) if name in awaited]
        if not stops or state.retake:
            continue
        seen_stop = True
        ops = session.looks[-1]["ops"]
        roles = [op[0] for op in ops]
        after = ops[roles.index(stops[0]) + 1:] if stops[0] in roles else ops
        for op in after:
            if op[1] != "number" or op[0] in control.mode_limits:
                continue
            read = session.shown.get(op[0])
            assert not _raises(op[3], read), f"{rig.name}: {op[0]} raised to {op[3]} (reads {read}) with {stops[0]} not read back"
    assert seen_stop or not control.peak_first.get("grid_charge")
