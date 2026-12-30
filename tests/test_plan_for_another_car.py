"""A plan made for another car than the one the target is now planned for does not survive "already at target".

The case from the field: two cars, the target (60 %) stored for car B, which was plugged in. At a restart car B's
integration had not loaded yet, so the target resolved to the only car that read, car A (49 %), and the plan installed
named car A, 5 kWh for the night. A minute later car B read (64 %) and every answer since said "already at target" for
it, with the settings unchanged. The plan stayed: the need-met clearing asks the plan's own target stop, which reads car
A, below the target; the check for a plan made for another car (`asks_otherwise`) is consulted only after a settings
change. At the night window the plan started the charge and car B went from 64 % to 70 %.

Now: an answer that the need is met for the car the target resolves to clears a target plan made for another car,
before its window, whatever that car reads, and nothing of such a plan starts before that answer is reconciled. A plan
made for the car the answer is about is left to its own target stop, as ever.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.execution.controller import AUTOMATIC_START
from custom_components.spotnav.execution.target_stop import SocReading
from custom_components.spotnav.planning.auto_controller import LiveVehicleFacts
from custom_components.spotnav.planning.auto_settings import DRIVER_TARGET_SOC, TargetSocIntent

from .harness import Session
from .relay import Clock, FakeScheduler, StubTransport, serve

CAR_A = "car-a"
CAR_B = "car-b"
LEVELS = {CAR_A: 49.0, CAR_B: 64.0}


@pytest.fixture(autouse=True)
def frozen_real_clock(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    """Home Assistant's own clock at the harness instant (the controller's plan rules read it)."""
    now = clock()

    def frozen(*_args: Any, **_kwargs: Any) -> datetime:
        return now

    monkeypatch.setattr(dt_util, "utcnow", frozen)


async def test_already_at_target_for_the_target_car_clears_a_plan_made_for_another_car(
    hass: HomeAssistant, transport: StubTransport, clock: Clock, timers: FakeScheduler
) -> None:
    resolved = {"car": CAR_A}
    session = Session(hass, transport, clock, timers)
    session.vehicle_reader = lambda _stored: LiveVehicleFacts(
        vehicle_id=resolved["car"], soc_percent=LEVELS[resolved["car"]], reported_capacity_kwh=60.0
    )
    await session.start()
    assert session.controller is not None and session.executor is not None and session.preview is not None
    session.controller._soc_reader = lambda vehicle: SocReading(  # noqa: SLF001
        LEVELS[vehicle], "vehicle", f"sensor.{vehicle}_soc", None, 60.0, estimated=False
    )
    serve(transport)

    # After the restart only car A reads: the target stored for car B is planned for car A.
    snapshot = await session.set_auto(
        driver=DRIVER_TARGET_SOC, target=TargetSocIntent(vehicle_id=CAR_B, target_percent=60.0)
    )
    assert snapshot.state == "proposal_ready" and snapshot.vehicle_id == CAR_A
    plan = session.controller.plan
    assert plan is not None and plan.vehicle_id == CAR_A and plan.target_soc_percent == 60.0
    revision = session.settings().revision
    assert plan.auto_settings_revision == revision

    # Car B reads: the target car is past its target. The settings are unchanged.
    resolved["car"] = CAR_B
    snapshot = await session.preview.async_recalculate()
    await hass.async_block_till_done()
    assert (snapshot.state, snapshot.reason) == ("nothing_to_charge", "already_at_target")
    assert snapshot.vehicle_id == CAR_B
    assert session.settings().revision == revision

    assert session.controller.plan is None, "the plan made for car A must not charge car B past its target"
    assert session.timers.pending == [], "nor its window timers"


async def _plan_for_car_a(
    hass: HomeAssistant,
    transport: StubTransport,
    clock: Clock,
    timers: FakeScheduler,
    planner_levels: dict[str, float],
    stop_levels: dict[str, float],
    resolved: dict[str, str],
) -> Session:
    """A session with a target plan installed for car A (60 %): the planner reads `planner_levels`, the plan's own
    target stop `stop_levels`, and the target resolves to `resolved["car"]`."""
    session = Session(hass, transport, clock, timers)
    session.vehicle_reader = lambda _stored: LiveVehicleFacts(
        vehicle_id=resolved["car"], soc_percent=planner_levels[resolved["car"]], reported_capacity_kwh=60.0
    )
    await session.start()
    assert session.controller is not None and session.executor is not None and session.preview is not None
    session.controller._soc_reader = lambda vehicle: SocReading(  # noqa: SLF001
        stop_levels[vehicle], "vehicle", f"sensor.{vehicle}_soc", None, 60.0, estimated=False
    )
    serve(transport)
    snapshot = await session.set_auto(
        driver=DRIVER_TARGET_SOC, target=TargetSocIntent(vehicle_id=CAR_B, target_percent=60.0)
    )
    assert snapshot.state == "proposal_ready" and snapshot.vehicle_id == CAR_A
    plan = session.controller.plan
    assert plan is not None and plan.vehicle_id == CAR_A
    return session


async def test_already_at_target_for_the_plans_own_car_is_left_to_its_target_stop(
    hass: HomeAssistant, transport: StubTransport, clock: Clock, timers: FakeScheduler
) -> None:
    """The other side: the answer is about the plan's own car. The new rule does not clear it; the need-met clearing
    asks the plan's own target stop, which here still reads the car below the target, and keeps it."""
    planner_levels = {CAR_A: 49.0, CAR_B: 64.0}
    stop_levels = {CAR_A: 49.0, CAR_B: 64.0}
    session = await _plan_for_car_a(hass, transport, clock, timers, planner_levels, stop_levels, {"car": CAR_A})
    assert session.controller is not None and session.executor is not None and session.preview is not None
    plan = session.controller.plan

    # The planner reads car A past the target; the plan's own stop still reads it at 49 %.
    planner_levels[CAR_A] = 64.0
    snapshot = await session.preview.async_recalculate()
    await hass.async_block_till_done()
    assert (snapshot.state, snapshot.reason) == ("nothing_to_charge", "already_at_target")
    assert snapshot.vehicle_id == CAR_A, "the answer names the car it is about"

    assert session.controller.plan is plan, "a plan made for the car the answer is about is its own stop's to end"
    assert not session.executor.superseded_by_wait()


async def test_a_plan_made_for_another_car_starts_nothing_before_the_answer_is_reconciled(
    hass: HomeAssistant, transport: StubTransport, clock: Clock, timers: FakeScheduler
) -> None:
    """A restored plan's window asks `superseded_by_wait` before the first reconcile: an answer for the stored settings
    that the target is met for another car holds its start; one about the plan's own car does not."""
    levels = dict(LEVELS)
    session = await _plan_for_car_a(hass, transport, clock, timers, levels, levels, {"car": CAR_A})
    assert session.controller is not None and session.executor is not None and session.preview is not None
    executor = session.executor
    current = session.preview.snapshot()
    revision = session.settings().revision
    assert current.settings_revision == revision

    met = replace(current, state="nothing_to_charge", reason="already_at_target", proposal=None)
    answers = {"snapshot": replace(met, vehicle_id=CAR_B)}
    executor._live_snapshot = lambda: answers["snapshot"]  # noqa: SLF001

    assert executor.superseded_by_wait()
    assert not executor.automatic_allowed(AUTOMATIC_START)

    answers["snapshot"] = replace(met, vehicle_id=CAR_A)
    assert not executor.superseded_by_wait()
    assert executor.automatic_allowed(AUTOMATIC_START)

    answers["snapshot"] = replace(met, vehicle_id=CAR_B, settings_revision=revision - 1)
    assert not executor.superseded_by_wait(), "an answer for other settings says nothing"
