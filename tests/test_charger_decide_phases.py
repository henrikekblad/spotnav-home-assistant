"""The car refusing the offered current and phase switching as pure decisions
(`execution/controller/decide/car_refusal.py`, `phases.py`), table by table."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.spotnav.execution.controller.decide import car_refusal
from custom_components.spotnav.execution.controller.decide import phases as decide

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("settings", "plan_charge", "plan_vehicle", "plan_target", "subject"),
    [
        (("set", 80.0), False, "plan", 90.0, ("set", 80.0)),
        (("set", 80.0), True, "plan", 90.0, ("plan", 90.0)),
        (("set", 80.0), True, None, None, ("set", None)),
        ((None, None), True, None, 70.0, (None, 70.0)),
    ],
)
def test_car_start_subject(
    settings: tuple[str | None, float | None],
    plan_charge: bool,
    plan_vehicle: str | None,
    plan_target: float | None,
    subject: tuple[str | None, float | None],
) -> None:
    assert (
        car_refusal.car_start_subject(
            settings, plan_charge=plan_charge, plan_vehicle=plan_vehicle, plan_target=plan_target
        )
        == subject
    )


@pytest.mark.parametrize(
    ("status", "refuses"), [("SuspendedEV", True), ("suspendedev", True), ("SuspendedEVSE", False), (None, False)]
)
def test_refuses_by_status(status: str | None, refuses: bool) -> None:
    assert car_refusal.refuses_by_status(status, "SuspendedEV") is refuses


@pytest.mark.parametrize(
    ("started", "answered", "step"),
    [
        (None, None, None),
        (T0 - timedelta(seconds=10), T0, None),
        (T0 - timedelta(seconds=10), None, "waiting"),
        (T0 - timedelta(seconds=119), None, "waiting"),
        (T0 - timedelta(seconds=120), None, "timed_out"),
    ],
)
def test_car_start_call(started: datetime | None, answered: datetime | None, step: str | None) -> None:
    assert car_refusal.car_start_call(started_at=started, answered_at=answered, now=T0, give_up_s=120.0) == step


@pytest.mark.parametrize(
    ("refused", "told", "acted"), [(None, False, False), (59.0, False, False), (60.0, False, True), (600.0, True, False)]
)
def test_refusal_acted_on(refused: float | None, told: bool, acted: bool) -> None:
    assert car_refusal.refusal_acted_on(refused, after_s=60.0, told=told) is acted


@pytest.mark.parametrize(
    ("result", "line_started", "refuses"),
    [("ok", True, False), ("timeout", True, False), ("failed", True, True), ("failed", False, False)],
)
def test_start_answer_refuses(result: str, line_started: bool, refuses: bool) -> None:
    assert car_refusal.start_answer_refuses(result, answered_ok=("ok", "timeout"), line_started=line_started) is refuses


@pytest.mark.parametrize(
    ("connected", "plug_in", "vehicle", "look"),
    [
        (None, "p", "car", "later"),
        (False, "p", "car", "done"),
        (True, None, "car", "done"),
        (True, "p", None, "later"),
        (True, "p", "car", "look"),
    ],
)
def test_refuses_restore_look(connected: bool | None, plug_in: str | None, vehicle: str | None, look: str) -> None:
    assert car_refusal.refuses_restore_look(connected=connected, plug_in=plug_in, vehicle_id=vehicle) == look


@pytest.mark.parametrize(
    ("option", "given_up", "has_switch", "wiring", "vehicle", "allowed"),
    [
        (True, False, True, 3, None, True),
        (True, False, True, 3, 3, True),
        (True, False, True, 3, 1, False),
        (True, False, True, 1, None, False),
        (True, False, True, None, None, False),
        (False, False, True, 3, None, False),
        (True, True, True, 3, None, False),
        (True, False, False, 3, None, False),
    ],
)
def test_the_sun_may_switch(
    option: bool, given_up: bool, has_switch: bool, wiring: int | None, vehicle: int | None, allowed: bool
) -> None:
    assert (
        decide.may_switch(option=option, given_up=given_up, has_switch=has_switch)
        and decide.wired_for_switching(wiring=wiring, vehicle=vehicle)
    ) is allowed


@pytest.mark.parametrize(
    ("option", "switched", "confirming", "kept"),
    [(False, None, None, False), (True, None, None, True), (False, 1, None, True), (False, None, 3, True)],
)
def test_switching_kept(option: bool, switched: int | None, confirming: int | None, kept: bool) -> None:
    assert decide.switching_kept(option=option, switched_phases=switched, confirming=confirming) is kept


@pytest.mark.parametrize(
    ("left", "switching", "settle"), [(0.0, False, 0.0), (42.0, False, 42.0), (0.0, True, 10.0), (42.0, True, 42.0)]
)
def test_settle_left_s(left: float, switching: bool, settle: float) -> None:
    assert decide.settle_left_s(left, charger_switching=switching, recheck_s=10.0) == settle


@pytest.mark.parametrize(
    ("minimum", "requested", "floor"),
    [
        (6.0, 16, decide.ThreePhaseFloor(6, 6)),
        (6.0, None, decide.ThreePhaseFloor(6, None)),
        (6.0, 6, decide.ThreePhaseFloor(6, 6)),
        (7.2, 10, decide.ThreePhaseFloor(8, 8)),
        (8.0000000001, 10, decide.ThreePhaseFloor(8, 8)),
        (4.0, 5, decide.ThreePhaseFloor(6, 5)),
    ],
)
def test_three_phase_floor(minimum: float, requested: int | None, floor: decide.ThreePhaseFloor) -> None:
    assert decide.three_phase_floor(minimum, floor_a=6.0, requested_a=requested) == floor


@pytest.mark.parametrize(
    ("switched", "confirming", "has_switch", "mid_charge", "given_up", "tried", "restore"),
    [
        (None, None, True, False, False, False, decide.ThreePhaseRestore("none")),
        (None, 3, True, False, False, False, decide.ThreePhaseRestore("none")),
        (1, None, False, False, False, False, decide.ThreePhaseRestore("none")),
        (1, None, True, True, False, False, decide.ThreePhaseRestore("later")),
        (1, None, True, False, False, False, decide.ThreePhaseRestore("switch")),
        (None, 1, True, False, False, True, decide.ThreePhaseRestore("switch")),
        (1, None, True, False, True, False, decide.ThreePhaseRestore("switch", tried=True)),
        (1, None, True, False, True, True, decide.ThreePhaseRestore("none")),
    ],
)
def test_three_phase_restore(
    switched: int | None,
    confirming: int | None,
    has_switch: bool,
    mid_charge: bool,
    given_up: bool,
    tried: bool,
    restore: decide.ThreePhaseRestore,
) -> None:
    assert (
        decide.three_phase_restore(
            switched_phases=switched,
            confirming=confirming,
            has_switch=has_switch,
            start_only_mid_charge=mid_charge,
            given_up=given_up,
            restore_tried=tried,
        )
        == restore
    )
