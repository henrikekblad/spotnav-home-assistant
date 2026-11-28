"""Findings of taking the controllers' decisions out as pure functions ("Step 3" in `plans/refactor_findings_charger.md`
and `plans/refactor_findings_site.md`), each pinned at the shell by a test that failed before its fix."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util

from custom_components.spotnav.execution.charger_outcomes import ASSIGN_UNCHANGED
from custom_components.spotnav.execution.controller import (
    RESTORE_RESTORED,
    STOP_SETTLE_S,
    ChargingController,
    ChargingPlan,
)

from tests import site_patch
from tests.test_lb_start_credit import _halo
from tests.test_plan_car_ended import CONFIG, CURRENT, SWITCH, _later

# -- S3-1. an automatic stop answers a start of ours not answered yet


class _SlowHalo:
    """A switch charger that has not answered a start yet (its control still reads off); a stop it answers at once."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calls: list[str] = []
        hass.states.async_set(SWITCH, "off")
        hass.states.async_set(CURRENT, "0.0", {"unit_of_measurement": "A"})

        async def handle(call: ServiceCall) -> None:
            self.calls.append(call.service)
            if call.service == "turn_off":
                hass.states.async_set(SWITCH, "off")

        hass.services.async_register("switch", "turn_on", handle)
        hass.services.async_register("switch", "turn_off", handle)


def _short_plan(seconds: float) -> ChargingPlan:
    now = dt_util.utcnow()
    start, end = now - timedelta(minutes=5), now + timedelta(seconds=seconds)
    return ChargingPlan(
        start=start.isoformat(),
        end=end.isoformat(),
        amps=16,
        periods=[{"start": start.isoformat(), "end": end.isoformat()}],
        auto_identity="0123456789abcdef0123456789abcdef",
    )


async def test_a_windows_end_stops_a_start_of_ours_still_unanswered(hass: HomeAssistant, freezer: Any) -> None:
    """The window ends while the charger has not answered its start (the control still reads off): the stop goes out,
    so a start that lands late does not run past the window's end."""
    halo = _SlowHalo(hass)
    controller = ChargingController(hass, "halo", dict(CONFIG))
    await controller.async_initialize()
    await controller.async_install(_short_plan(15.0))
    await hass.async_block_till_done()
    assert halo.calls == ["turn_on"]
    assert controller.start_pending is True

    await _later(hass, freezer, 20.0, step=5.0)

    assert halo.calls == ["turn_on", "turn_off"]
    assert controller.start_pending is False
    await controller.async_shutdown()


# -- S3-2. a clock step backwards skips neither the stop's settle nor the safety gap


async def test_a_clock_step_back_after_a_stop_keeps_it_settling_for_its_settle_from_then(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The system clock steps back a minute right after a stop of ours went out: the stop still settles (another
    off decision is that stop's), for `STOP_SETTLE_S` counted from when the step was seen, not a minute longer."""
    halo = _SlowHalo(hass)
    controller = ChargingController(hass, "halo", dict(CONFIG))
    await controller.async_initialize()
    hass.states.async_set(SWITCH, "on")
    await hass.async_block_till_done()
    await controller.async_stop(urgent=False)
    assert halo.calls == ["turn_off"]
    assert controller.stop_settling is True

    freezer.tick(timedelta(seconds=-60))
    assert controller.stop_settling is True
    freezer.tick(timedelta(seconds=STOP_SETTLE_S - 1))
    assert controller.stop_settling is True
    freezer.tick(timedelta(seconds=2))
    assert controller.stop_settling is False
    await controller.async_shutdown()


# -- S3-3. an OCPP restore whose write answers `unchanged` is restored


async def test_an_ocpp_restore_whose_write_answers_unchanged_is_restored(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The OCPP path's write is told `unchanged` (its cache says the charger already carries the target): the charger
    carries what the restore asked, as an adapter's restore counts it, and the hand-back hears `restored`."""
    halo = await _halo(hass, monkeypatch)
    cc = halo.cc
    await cc.async_set_requested_current(16)
    outcomes: list[int] = []

    async def read() -> tuple[str, int, str]:
        return ("1.10", 1, "1.10")

    async def assign(amps: int, **_kwargs: Any) -> str:
        outcomes.append(amps)
        return ASSIGN_UNCHANGED

    monkeypatch.setattr(cc, "_async_read_assigned_current", read)
    monkeypatch.setattr(cc, "_async_assign_current_outcome", assign)

    restore = await cc.async_restore_current(lowered_by_balancing=True)

    assert outcomes == [16]
    assert (restore.outcome, restore.code, restore.to_a) == (RESTORE_RESTORED, None, 16)


# -- site: a numeric running minimum at or above 6 A does not shadow a DC charger's start floor below it


async def test_a_running_minimum_above_six_amps_leaves_a_dc_chargers_start_floor(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    halo = await _halo(hass, monkeypatch)
    dc = SimpleNamespace(running_min_current_a=8.0, min_current_a=3.77)
    site_patch.patch(monkeypatch, "controller_for", lambda _hass, _entry_id: dc)

    assert halo.controller._charger_floor_a("dc") == 3.77  # noqa: SLF001
