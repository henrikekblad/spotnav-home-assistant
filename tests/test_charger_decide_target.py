"""The target's and the car's end's pure decisions (`execution/controller/decide/target.py`, `car_ended.py`), table by
table: a stop record standing for a new plan, an ask of the car answered and its wait, the stop's record and
completion, and the car ending the plan's charge (whether it is decided, what it waits for, its status, what it
holds)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.spotnav.core.ownership import CarFacts
from custom_components.spotnav.core.session import CarEnded, CarEndedWait
from custom_components.spotnav.execution.controller.decide import car_ended
from custom_components.spotnav.execution.controller.decide import target as decide
from custom_components.spotnav.execution.target_stop import EstimateCheck, SocReading

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


def reading(soc: float | None = 80.0, *, age_s: float | None = 60.0, estimated: bool = False, vehicle: str = "car") -> SocReading:
    return SocReading(soc_percent=soc, source="vehicle", entity_id="sensor.soc", vehicle_id=vehicle, age_s=age_s, estimated=estimated)


@pytest.mark.parametrize(
    ("target", "to_limit", "level", "stands"),
    [
        (80.0, False, reading(80.0), True),
        (80.0, False, reading(85.0, estimated=True), True),
        (80.0, False, reading(79.9), False),
        (80.0, True, reading(90.0), False),
        (None, False, reading(90.0), False),
        (80.0, False, None, False),
        (80.0, False, reading(None), False),
    ],
)
def test_stop_may_stand(target: float | None, to_limit: bool, level: SocReading | None, stands: bool) -> None:
    assert decide.stop_may_stand(plan_target=target, to_vehicle_limit=to_limit, reading=level) is stands


CHECK = EstimateCheck(vehicle_id="car", asked_at=T0 - timedelta(seconds=120), estimate_percent=80.0, refreshable=True)


@pytest.mark.parametrize(
    ("check", "level", "answered"),
    [
        # Read 60 s ago, asked 120 s ago, below the target: answered.
        (CHECK, reading(75.0, age_s=60.0), True),
        (CHECK, reading(75.0, age_s=120.0), True),
        (CHECK, reading(75.0, age_s=121.0), False),
        (CHECK, reading(80.0, age_s=10.0), False),
        (CHECK, reading(75.0, age_s=10.0, estimated=True), False),
        (CHECK, reading(75.0, age_s=None), False),
        (CHECK, reading(None, age_s=10.0), False),
        (CHECK, reading(75.0, age_s=10.0, vehicle="other"), False),
        (replace(CHECK, answered=True), reading(75.0, age_s=10.0), False),
        (None, reading(75.0, age_s=10.0), False),
        (CHECK, None, False),
    ],
)
def test_estimate_answered(check: EstimateCheck | None, level: SocReading | None, answered: bool) -> None:
    assert decide.estimate_answered(check, level, target=80.0, now=T0) is answered


@pytest.mark.parametrize(
    ("check", "shut_down", "left"),
    [
        (CHECK, False, 180.0),
        (replace(CHECK, asked_at=T0 - timedelta(seconds=300)), False, 0.0),
        (replace(CHECK, asked_at=T0 - timedelta(seconds=301)), False, None),
        (replace(CHECK, refreshable=False), False, None),
        (replace(CHECK, answered=True), False, None),
        (CHECK, True, None),
        (None, False, None),
    ],
)
def test_estimate_wait_left_s(check: EstimateCheck | None, shut_down: bool, left: float | None) -> None:
    assert decide.estimate_wait_left_s(check, now=T0, wait_s=300.0, shut_down=shut_down) == left


def test_target_stop_record_names_its_evidence() -> None:
    assert decide.target_stop_record(reading(80.0, age_s=30.0), target=80.0, car_ended=False, now=T0) == {
        "at": T0.isoformat(),
        "soc_percent": 80.0,
        "target_soc_percent": 80.0,
        "source": "vehicle",
        "vehicle_id": "car",
        "reading_age_s": 30.0,
        "estimated": False,
        "basis": "reading",
        "car_ended": False,
    }
    estimated = decide.target_stop_record(reading(83.0, estimated=True), target=80.0, car_ended=True, now=T0)
    assert (estimated["estimated"], estimated["basis"], estimated["car_ended"]) == (True, "estimate", True)
    nothing = decide.target_stop_record(None, target=None, car_ended=False, now=T0)
    assert nothing["soc_percent"] is None and nothing["basis"] == "reading" and nothing["estimated"] is False


@pytest.mark.parametrize(
    ("ended", "to_limit", "completion"),
    [(True, True, "vehicle_full"), (True, False, "target"), (False, True, "target"), (False, False, "target")],
)
def test_target_completion(ended: bool, to_limit: bool, completion: str) -> None:
    assert decide.target_completion(car_ended=ended, to_vehicle_limit=to_limit) == completion


END = car_ended.PlanChargeEnd(
    allowed=True,
    plan=True,
    by_probe=False,
    plan_charge_running=True,
    balancing_holds_plan_charge=False,
    top_off=False,
    target_stopping=False,
    window_open=True,
)


@pytest.mark.parametrize(
    ("end", "decided"),
    [
        (END, True),
        (replace(END, allowed=False), False),
        (replace(END, plan=False), False),
        (replace(END, plan_charge_running=False), False),
        (replace(END, target_stopping=True), False),
        (replace(END, window_open=False), False),
        # The battery probe's: the charge balancing holds back must be the plan's, with no top-off.
        (replace(END, by_probe=True, plan_charge_running=False, balancing_holds_plan_charge=True), True),
        (replace(END, by_probe=True, balancing_holds_plan_charge=False), False),
        (replace(END, by_probe=True, balancing_holds_plan_charge=True, top_off=True), False),
    ],
)
def test_plan_charge_end_decided(end: car_ended.PlanChargeEnd, decided: bool) -> None:
    assert car_ended.plan_charge_end_decided(end) is decided


@pytest.mark.parametrize(
    ("full", "target", "level", "wait"),
    [
        (True, 80.0, reading(70.0, estimated=True), None),
        (False, None, reading(70.0, estimated=True), None),
        (False, 80.0, None, None),
        (False, 80.0, reading(None), None),
        # A fresh reading below the target: a later window charges it as planned.
        (False, 80.0, reading(70.0, age_s=60.0), None),
        (False, 80.0, reading(70.0, age_s=901.0), {"target": 80.0, "level": 70.0, "estimated": False}),
        (False, 80.0, reading(70.0, age_s=None), {"target": 80.0, "level": 70.0, "estimated": False}),
        (False, 80.0, reading(70.0, estimated=True), {"target": 80.0, "level": 70.0, "estimated": True}),
    ],
)
def test_car_ended_wait_for(full: bool, target: float | None, level: SocReading | None, wait: dict[str, Any] | None) -> None:
    assert car_ended.car_ended_wait_for(full=full, target=target, reading=level, fresh_max_age_s=900.0) == wait


WAIT = {"target": 80.0, "level": 70.0, "estimated": True}


@pytest.mark.parametrize(
    ("wait", "at", "ended_vehicle", "target", "vehicle", "waits"),
    [
        (WAIT, T0, "car", 80.0, "car", True),
        (WAIT, T0, "car", 75.0, "car", True),
        (WAIT, T0, "car", 81.0, "car", False),
        (WAIT, T0, "car", 80.0, "other", False),
        (WAIT, T0, None, 80.0, "other", True),
        (WAIT, T0, "car", 80.0, None, True),
        (WAIT, None, "car", 80.0, "car", False),
        (None, T0, "car", 80.0, "car", False),
        (WAIT, T0, "car", None, "car", False),
    ],
)
def test_car_ended_waits_for(
    wait: dict[str, Any] | None,
    at: datetime | None,
    ended_vehicle: str | None,
    target: float | None,
    vehicle: str | None,
    waits: bool,
) -> None:
    assert (
        car_ended.car_ended_waits_for(
            wait, ended_at=at, ended_vehicle=ended_vehicle, target_percent=target, vehicle_id=vehicle
        )
        is waits
    )


@pytest.mark.parametrize(
    ("wait", "at", "full", "drawing", "status"),
    [
        (WAIT, T0, None, False, {"soc_percent": 70.0, "estimated": True, "target_percent": 80.0}),
        (WAIT, T0, True, False, {"soc_percent": 70.0, "estimated": True, "target_percent": 80.0}),
        (WAIT, T0, False, False, None),
        (WAIT, T0, None, True, None),
        (WAIT, None, None, False, None),
        (None, T0, None, False, None),
    ],
)
def test_car_ended_wait_status(
    wait: dict[str, Any] | None, at: datetime | None, full: bool | None, drawing: bool, status: dict[str, Any] | None
) -> None:
    assert car_ended.car_ended_wait_status(wait, ended_at=at, level_full=full, drawing=drawing) == status


def test_car_ended_holds_charge() -> None:
    waiting = CarEnded(at=T0, soc=None, vehicle="car", wait=CarEndedWait(target=80.0, level=70.0, estimated=True))
    facts = CarFacts(plan_target=80.0, plan_vehicle="car", plan_full_at=80.0)
    # Nothing holds: nothing to keep.
    assert car_ended.car_ended_holds_charge(False, waiting, facts) is False
    assert car_ended.car_ended_holds_charge(True, None, None) is True
    assert car_ended.car_ended_holds_charge(True, replace(waiting, wait=None), facts) is True
    # Still waiting for the car's level: held.
    assert car_ended.car_ended_holds_charge(True, waiting, facts) is True
    # A level read below the target since the end: the wait is over, nothing more is held.
    below = replace(facts, car_level=60.0, car_level_at=T0 + timedelta(minutes=5), car_level_full=False)
    assert car_ended.car_ended_holds_charge(True, waiting, below) is False
    # A raised target ends the wait too.
    assert car_ended.car_ended_holds_charge(True, waiting, replace(facts, plan_target=90.0, plan_full_at=90.0)) is False


@pytest.mark.parametrize(
    ("full", "wait", "level", "done"),
    [
        (False, None, None, True),  # no level to read (27 November: five windows, 0 kWh)
        (False, None, reading(60.0, age_s=6 * 3600.0), True),  # a level from before the end shows nothing now
        (False, None, reading(60.0, estimated=True), True),  # an estimate is no level read
        (False, None, reading(60.0, age_s=30.0), False),  # read just now with room: the old rule
        (False, None, reading(None), True),
        (True, None, None, False),  # full: the plan ends instead
        (False, {"target": 91.0, "level": 86.0, "estimated": True}, None, False),  # the wait for the level decides
    ],
)
def test_plan_done_for_session(full: bool, wait: dict[str, Any] | None, level: SocReading | None, done: bool) -> None:
    assert car_ended.plan_done_for_session(full=full, wait=wait, reading=level, fresh_max_age_s=180.0, drew=True) is done
    # A car that refused before it drew (its own timer or departure schedule), or refused battery probes: never done
    # for the plug-in, only the window open then is skipped (final review, finding 2).
    assert car_ended.plan_done_for_session(full=full, wait=wait, reading=level, fresh_max_age_s=180.0, drew=False) is False


def test_a_plan_done_lasts_until_the_next_local_midnight() -> None:
    zone = ZoneInfo("Europe/Stockholm")
    assert car_ended.plan_done_until(datetime(2026, 11, 27, 20, 5, tzinfo=zone)) == datetime(2026, 11, 28, tzinfo=zone)
    assert car_ended.plan_done_until(datetime(2026, 11, 27, 0, 0, tzinfo=zone)) == datetime(2026, 11, 28, tzinfo=zone)
    # Across the autumn's clock change, still the local midnight.
    bound = car_ended.plan_done_until(datetime(2026, 10, 24, 23, 30, tzinfo=zone))
    assert bound == datetime(2026, 10, 25, tzinfo=zone) and bound.utcoffset() == timedelta(hours=2)


def test_a_plan_for_another_need_or_departure_is_not_the_one_done() -> None:
    from custom_components.spotnav.execution.controller.plan_record import ChargingPlan

    base = ChargingPlan(
        start="2026-11-27T20:00:00+00:00", end="2026-11-28T06:00:00+00:00", amps=16, energy_kwh=10.0,
        departure="2026-11-28T07:00:00+00:00", auto_settings_revision=3,
    )
    assert car_ended.plan_need_changed(None, base)
    # A replan for new prices (other windows, the energy left): the same need.
    assert not car_ended.plan_need_changed(base, replace(base, start="2026-11-27T22:00:00+00:00", energy_kwh=7.5))
    assert car_ended.plan_need_changed(base, replace(base, departure="2026-11-29T07:00:00+00:00"))
    assert car_ended.plan_need_changed(base, replace(base, auto_settings_revision=4))
    assert car_ended.plan_need_changed(base, replace(base, target_soc_percent=80.0))
    # Auto caps the energy left at the battery's room, or no longer does: the same need.
    assert not car_ended.plan_need_changed(base, replace(base, to_vehicle_limit=True, energy_kwh=4.26))
    manual = replace(base, auto_settings_revision=None)
    assert car_ended.plan_need_changed(manual, replace(manual, energy_kwh=12.0))
    assert car_ended.plan_need_changed(manual, replace(manual, to_vehicle_limit=True))
    assert not car_ended.plan_need_changed(manual, replace(manual, start="2026-11-27T22:00:00+00:00"))
    # With the need the car ended known, an Auto plan is compared with that one, whatever was in force since.
    ended = car_ended.auto_need(base)
    assert car_ended.stored_need(ended) == ended and car_ended.auto_need(manual) is None
    assert not car_ended.plan_need_changed(None, replace(base, to_vehicle_limit=True, energy_kwh=4.26), ended)
    assert car_ended.plan_need_changed(None, replace(base, auto_settings_revision=4), ended)
    assert car_ended.plan_need_changed(base, replace(base, departure="2026-11-29T07:00:00+00:00"), ended)
    assert car_ended.plan_need_changed(None, manual, ended), "a person's own plan is a new one"


@pytest.mark.parametrize(
    "raw", [None, {}, [], [None, None], ["80", None, 1], [True, None, 1], [None, 7, 1], [None, None, None], [None, None, True]]
)
def test_a_stored_need_of_another_shape_is_dropped(raw: Any) -> None:
    assert car_ended.stored_need(raw) is None
