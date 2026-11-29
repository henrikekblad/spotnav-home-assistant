"""A hand-back for the fuse while a write of the charge's start is still awaited: the write that stops the charge goes
out first, over the awaited one, and nothing that could raise the power is written before it. The write it replaced
may still land, and is then stopped again. Every write goes to a fake plant; nothing reaches a device."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from custom_components.spotnav.battery.commands import (
    FERROAMP_CONTROL,
    HUAWEI_CONTROL,
    SIGENERGY_CONTROL,
    SOLAREDGE_CONTROL,
    BrandControl,
)
from custom_components.spotnav.battery.executor import RESTORE_RETRY_S, Executor
from custom_components.spotnav.battery.executor.values import restore_order
from custom_components.spotnav.battery.ledger import READBACK_DEADLINE_S
from tests.battery_control_fakes import (
    FERROAMP_STATES,
    HUAWEI_STATES,
    SIGENERGY_STATES,
    SOLAREDGE_STATES,
    T0,
    TICK,
    FakeBattery,
    events,
    run,
    written,
)
from tests.test_battery_golden_traces import RIGS, Rig, Session

STOP = ("forcible", "stop")
NEAR = {"headroom_a": 0.5}
SELF_USE = "Maximize Self Consumption"
CHARGE_MODE = "Charge from Solar Power and Grid"


def _looks(seconds: float) -> int:
    return int(seconds / TICK.total_seconds())


# --- the stop goes out first, also over a write still awaited ----------------------------------------------------------


def _awaiting(control: BrandControl, states: dict[str, str], role: str, **kwargs: Any) -> tuple[Executor, FakeBattery, Any]:
    """A grid charge started as far as the write of `role`, which is not shown yet."""
    battery = FakeBattery(control, dict(states), **kwargs)
    executor = Executor(control)
    now = T0
    for _ in range(12):
        now, _results = run(executor, battery, now, 1, "grid_charge", 2.0, takeover=True)
        if executor.state.pending == role:
            return executor, battery, now
    raise AssertionError(f"{role} was never awaited")


@pytest.mark.parametrize("how", ["drops", "shows_late"])
def test_solaredge_sends_the_mode_that_stops_the_charge_before_it_raises_the_charge_limit(how: str) -> None:
    executor, battery, now = _awaiting(SOLAREDGE_CONTROL, SOLAREDGE_STATES, "command_mode", **{how: {"command_mode"}})
    assert battery.states["charge_limit"] == "2000" and battery.states["command_mode"] == SELF_USE
    assert executor.state.restore_values["charge_limit"] == 5000.0
    late = how == "shows_late"
    assert battery.took()["command_mode"] == (CHARGE_MODE if late else SELF_USE)
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    assert written(results) == [("command_mode", SELF_USE), ("charge_limit", 5000.0), ("command_timeout", 3600.0)]
    assert battery.took()["command_mode"] == SELF_USE, "the plant is out of its charge mode before the limit is up"
    now, results = run(executor, battery, now, 4, "self_consume")
    assert written(results) == [] and executor.state.phase == "idle"
    assert battery.states["command_mode"] == SELF_USE and battery.states["charge_limit"] == "5000"
    # The write for the charge never read back as SpotNav's own: it may land yet, so it is watched.
    assert [event["clean"] for event in events(results, "handed_back")] == [False]
    assert executor.state.late["command_mode"].wrote == CHARGE_MODE


@pytest.mark.parametrize("how", ["drops", "shows_late"])
def test_huawei_sends_the_stop_though_the_start_is_still_awaited(how: str) -> None:
    executor, battery, now = _awaiting(HUAWEI_CONTROL, HUAWEI_STATES, "forcible", **{how: {"forcible"}})
    assert battery.states["forcible"] == "Stopped"
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [STOP] and battery.took()["forcible"] == "Stopped"
    _now, results = run(executor, battery, now, 4, "self_consume")
    assert written(results) == [] and executor.state.phase == "idle" and battery.states["forcible"] == "Stopped"


def test_a_stop_sent_over_an_awaited_start_whose_own_call_fails_is_sent_again() -> None:
    """The role reads stopped all along (the start has not shown), so only the failed call tells that the stop is
    still owed."""
    executor, battery, now = _awaiting(HUAWEI_CONTROL, HUAWEI_STATES, "forcible", shows_late={"forcible"})
    battery.raises = {"forcible"}
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [STOP] and battery.took()["forcible"].startswith("Charging")
    battery.raises = set()
    _now, results = run(executor, battery, now, 6, "self_consume", failed=battery.failed)
    assert written(results) == [STOP] and [bool(result.ops) for result in results].index(True) == _looks(RESTORE_RETRY_S[0])
    assert battery.took()["forcible"] == "Stopped" and executor.state.phase == "idle"


def test_sigenergys_mode_is_sent_over_the_awaited_one_and_once_idle_is_not_sent_again() -> None:
    """Remote EMS off makes the mode select unavailable: the plant is out of its command modes, and the mode's
    write never reads back. It is not owed again."""
    executor, battery, now = _awaiting(SIGENERGY_CONTROL, SIGENERGY_STATES, "control_mode", drops={"control_mode"})
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [("control_mode", "Maximum Self Consumption"), ("remote_ems", False)]
    assert battery.states["remote_ems"] == "off"
    _now, results = run(executor, battery, now, _looks(READBACK_DEADLINE_S + sum(RESTORE_RETRY_S[:2])), "grid_charge", 2.0, **NEAR)
    assert {role for role, _value in written(results)} <= {"charge_limit", "discharge_limit"}
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot


def test_ferroamp_sends_auto_though_the_charge_request_is_still_awaited() -> None:
    executor, battery, now = _awaiting(FERROAMP_CONTROL, FERROAMP_STATES, "command", drops={"command"})
    _now, results = run(executor, battery, now, 1, "grid_charge", 2.0, takeover=True, **NEAR)
    assert written(results) == [("command", "auto")]


def _grid_chargers() -> list[Rig]:
    return [rig for rig in RIGS if rig.control.kind == "battery" and rig.control.supports("grid_charge")]


def _fuse_look_after_write(rig: Rig, index: int) -> tuple[Session, list[str], dict[str, Any]] | None:
    """A grid charge started on the recipe's own fake as far as its look `index` that writes, those writes taken by
    the plant but not shown yet, and then one look with the fuse near: the session, the roles awaited and the
    values the charge wrote to them. `None` when the start has no such look."""
    seen: dict[str, Any] = {}

    def look(executor: Executor, plant: Any, now: Any, action: str | None, rate: float, more: dict[str, Any]) -> Any:
        given = rig.look(executor, plant, now, action, rate, more)
        seen["reads"] = dict(given.reads)
        return given

    session = Session(replace(rig, look=look))
    more: dict[str, Any] = {"phase_caps_kw": (1.5, 1.5, 1.5)} if rig.phased else {}
    count = 0
    for _ in range(40):
        session.run(1, "grid_charge", 3.0, **more)
        ops = [op for op in session.looks[-1]["ops"] if op[1] != "button"]
        if session.executor.state.phase != "active":
            return None
        if not ops:
            continue
        if count < index:
            count += 1
            continue
        awaited = [op[0] for op in ops]
        session.mask = {name: seen["reads"][name].state for name in awaited}
        session.run(1, "grid_charge", 3.0, headroom_a=0.5, phase_headroom_a=(0.5, 10.0, 10.0), **more)
        return session, awaited, {op[0]: op[3] for op in ops}
    return None


@pytest.mark.parametrize("rig", _grid_chargers(), ids=lambda rig: rig.name)
def test_every_recipe_s_fuse_hand_back_sends_the_stop_first_whichever_write_of_the_start_is_awaited(rig: Rig) -> None:
    control = rig.control
    tried = 0
    for index in range(12):
        found = _fuse_look_after_write(rig, index)
        if found is None:
            break
        session, awaited, wrote = found
        state = session.executor.state
        where = f"{rig.name}, the start's write look {index} ({awaited})"
        assert state.phase == "restoring" and state.reason == "fuse_headroom", where
        tried += 1
        roles = [op[0] for op in session.looks[-1]["ops"]]
        order = list(restore_order(session.executor.control, "grid_charge"))
        if not state.retake:
            assert roles == [name for name in order if name in roles], f"{where}: written as {roles}"
        stops = session.executor.control.peak_first.get("grid_charge", ())
        for name in awaited:
            if name not in state.target or state.target[name] == wrote[name] or name in state.given_up:
                continue
            assert name not in state.in_flight or name in roles, f"{where}: {name} is left awaited with the charge's value"
            if name in stops:
                assert name in roles, f"{where}: the stop {name} is not sent; written {roles}"
                assert all(before in stops for before in roles[:roles.index(name)]), f"{where}: {roles}"
            elif name not in control.mode_limits:
                assert name in roles, f"{where}: {name} is not written back; written {roles}"
    assert tried, f"{rig.name}: no write of the start was tried"


def test_a_start_that_lands_after_the_stop_sent_over_it_is_stopped_again() -> None:
    executor, battery, now = _awaiting(HUAWEI_CONTROL, HUAWEI_STATES, "forcible", drops={"forcible"})
    start = next(op for op in battery.writes if op.role == "forcible")
    battery.drops = set()
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [STOP]
    now, results = run(executor, battery, now, 3, None)
    assert executor.state.phase == "idle" and [event["clean"] for event in events(results, "handed_back")] == [False]
    assert executor.state.late["forcible"].wrote == start.value
    battery.apply(start)  # the older write takes effect after the newer
    assert battery.states["forcible"].startswith("Charging")
    _now, results = run(executor, battery, now, 6, None)
    assert events(results, "late_write") and written(results) == [STOP] and battery.states["forcible"] == "Stopped"


def test_a_start_that_lands_after_its_stop_read_back_while_the_hand_back_still_runs_is_stopped_again() -> None:
    executor, battery, now = _awaiting(SOLAREDGE_CONTROL, SOLAREDGE_STATES, "command_mode", drops={"command_mode"})
    battery.drops = set()
    battery.raises = {"charge_limit"}  # keeps the hand-back from ending
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results)[0] == ("command_mode", SELF_USE)
    now, results = run(executor, battery, now, 2, "self_consume")
    assert "command_mode" in executor.state.confirmed and executor.state.phase == "restoring"
    battery.states["command_mode"] = CHARGE_MODE  # the older write lands
    now, results = run(executor, battery, now, 2, "self_consume")
    assert ("command_mode", SELF_USE) in written(results), "SpotNav's own write, landed late: not someone else's change"
    assert battery.states["command_mode"] == SELF_USE and "command_mode" not in executor.state.given_up
    assert [event["reason"] for event in events(results, "late_write")] == ["command_mode"]
