"""A plan made for another car than the one the target is now planned for does not survive "already at target".

The case from the field: two cars, the target (60 %) stored for car B, which was plugged in. At a restart car B's
integration had not loaded yet, so the target resolved to the only car that read, car A (49 %), and the plan installed
named car A, 5 kWh for the night. A minute later car B read (64 %) and every answer since said "already at target" for
it, with the settings unchanged. The plan stayed: the need-met clearing asks the plan's own target stop, which reads car
A, below the target; the check for a plan made for another car (`asks_otherwise`) is consulted only after a settings
change. At the night window the plan started the charge and car B went from 64 % to 70 %.

Now: an answer that the need is met for the car the target resolves to clears a target plan made for another car,
before its window, whatever that car reads.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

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


@pytest.mark.xfail(
    strict=True,
    reason="a target plan made for another car is kept when the target car reads already at target",
)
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
    assert session.settings().revision == revision

    assert session.controller.plan is None, "the plan made for car A must not charge car B past its target"
    assert session.timers.pending == [], "nor its window timers"
