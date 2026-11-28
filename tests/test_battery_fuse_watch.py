"""The fuse between the timer's looks (`battery/control/fuse_watch.py`, `executor.fuse_look_needed`): a reading of the
site's meter that leaves a running grid charge too little room lowers it at once, not at the next timer look."""

from __future__ import annotations

import asyncio
import math
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.battery.control import BatteryControl
from custom_components.spotnav.battery.control import fuse_watch
from custom_components.spotnav.battery.executor import (
    DAILY_WRITE_CAP,
    HEADROOM_MARGIN_A,
    PEAK_COVER_A,
    RATE_STEP_KW,
    RATE_UP_DWELL_S,
    RESTORE_HEADROOM_A,
    ExecInputs,
    ExecState,
    fuse_look_needed,
)
from custom_components.spotnav.battery.executor.const import RATE_TOLERANCE_KW
from custom_components.spotnav.battery.executor.fuse import grid_charge_cap_kw, phase_charge_kw
from custom_components.spotnav.battery.facts import BatteryFacts
from custom_components.spotnav.battery.plan_model import ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD

from .test_battery_control import CHARGE, _looks, _site, _started

T0 = datetime(2026, 11, 27, 2, 0, tzinfo=UTC)
PER_AMP = math.sqrt(3.0) * 400.0 / 1000.0


def _state(action: str, rate_kw: float = 0.0, **kwargs: Any) -> ExecState:
    return replace(ExecState(), phase="active", action=action, rate_kw=rate_kw, **kwargs)


def _inputs(headroom_a: float, **kwargs: Any) -> ExecInputs:
    values: dict[str, Any] = {
        "now": T0, "facts": BatteryFacts(power_kw=kwargs.pop("power_kw", 6.0)), "reads": {}, "headroom_a": headroom_a,
        "grid_import_kw": 8.0, "car_first": False, "volts_between_phases": 400.0,
    }
    values.update(kwargs)
    return ExecInputs(**values)


def test_a_grid_charge_whose_clamp_fell_under_its_rate_needs_a_look_and_one_with_room_none() -> None:
    state = _state(ACTION_GRID_CHARGE, 6.0)
    # The charge takes 6 kW of the import back: room for it while the headroom keeps the margin.
    assert fuse_look_needed(state, _inputs(HEADROOM_MARGIN_A + 0.5)) is None
    # Under a whole step (`FUSE_LOWER_KW`) the fine trim is the timer's; past it, a look at once.
    assert fuse_look_needed(state, _inputs(HEADROOM_MARGIN_A - 0.6)) is None
    assert fuse_look_needed(state, _inputs(HEADROOM_MARGIN_A - 0.8)) == "lower"
    # A charge that may land on one phase: `FUSE_LOWER_A` on that phase.
    one = {"charge_phases": 1, "facts": BatteryFacts(power_kw=1.5)}
    assert fuse_look_needed(_state(ACTION_GRID_CHARGE, 1.5), _inputs(HEADROOM_MARGIN_A - 0.6, **one)) is None
    assert fuse_look_needed(_state(ACTION_GRID_CHARGE, 1.5), _inputs(HEADROOM_MARGIN_A - 0.8, **one)) == "lower"
    # A larger charge margin asks sooner.
    assert fuse_look_needed(state, _inputs(HEADROOM_MARGIN_A + 0.5, charge_margin_a=4.0)) == "lower"
    assert fuse_look_needed(state, _inputs(RESTORE_HEADROOM_A - 0.1)) == "hand_back"


def test_a_hold_is_let_go_under_the_peak_cover_and_a_slow_recipe_only_hands_back() -> None:
    hold = _state(ACTION_HOLD)
    assert fuse_look_needed(hold, _inputs(PEAK_COVER_A + 0.1)) is None
    assert fuse_look_needed(hold, _inputs(PEAK_COVER_A - 0.1)) == "peak_cover"
    assert fuse_look_needed(replace(hold, covered_at=T0), _inputs(PEAK_COVER_A - 0.1)) is None
    charge = _state(ACTION_GRID_CHARGE, 6.0)
    assert fuse_look_needed(charge, _inputs(HEADROOM_MARGIN_A - 0.6), slow=True) is None
    assert fuse_look_needed(charge, _inputs(RESTORE_HEADROOM_A - 0.1), slow=True) == "hand_back"


def test_nothing_is_asked_of_a_command_that_does_not_import_or_without_the_measurement() -> None:
    assert fuse_look_needed(replace(ExecState(), phase="idle"), _inputs(0.0)) is None
    assert fuse_look_needed(_state(ACTION_GRID_CHARGE, 6.0), _inputs(0.0, measurement_ok=False)) is None
    # A sale is judged on the headroom of a phase that imports.
    sale = _state(ACTION_EXPORT_DISCHARGE, 3.0)
    assert fuse_look_needed(sale, _inputs(0.5, grid_import_kw=-2.0, site_phases=1)) is None
    assert fuse_look_needed(sale, _inputs(0.5, grid_import_kw=1.0, site_phases=1)) == "hand_back"


def test_a_charge_per_phase_is_lowered_where_a_phase_lost_its_room() -> None:
    common = {"phase_caps_kw": (3.0, 3.0, 3.0), "plant_phase_kw": (-1.0, -1.0, -1.0), "rate_kw": 3.0}
    commanded, _why = phase_charge_kw(_inputs(8.0, phase_headroom_a=(8.0, 8.0, 8.0), **common), (1.0, 1.0, 1.0))
    assert commanded is not None
    state = _state(ACTION_GRID_CHARGE, sum(commanded), phase_kw=commanded)
    assert fuse_look_needed(state, _inputs(8.0, phase_headroom_a=(8.0, 8.0, 8.0), **common)) is None
    # The targets per phase move in whole amps: a step down on a phase is past `FUSE_LOWER_A` at once.
    assert fuse_look_needed(state, _inputs(1.5, phase_headroom_a=(8.0, 1.5, 8.0), **common)) == "lower"


# ---- the shell --------------------------------------------------------------------------------------------------


async def _charging(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]):
    """The owner's plant grid-charging at 6 kW under SpotNav's control, its headroom set by the test."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    headroom = {"a": 20.0}
    inner = BatteryControl.inputs

    def inputs(self, now, control, **kwargs):
        return replace(inner(self, now, control, **kwargs), headroom_a=headroom["a"])

    monkeypatch.setattr(BatteryControl, "inputs", inputs)
    control = await _started(hass, site, controller, plan_source=lambda _now: (ACTION_GRID_CHARGE, 3.0, None))
    await _looks(control, dt_util.now(), 400)
    assert control.executor is not None and control.executor.state.action == ACTION_GRID_CHARGE
    assert float(hass.states.get(CHARGE).state) == pytest.approx(3.0)
    control._started = True
    control._start_fuse_watch()
    assert control._fuse_cancel is not None
    return control, controller, plant, headroom


async def _settle(control: BatteryControl) -> None:
    await asyncio.sleep(fuse_watch.FUSE_SETTLE_S + 0.05)
    task = control._look_task
    if task is not None:
        await task


async def test_a_reading_that_leaves_the_charge_too_little_room_lowers_it_before_the_next_look(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control, controller, plant, headroom = await _charging(hass, monkeypatch, hass_storage)
    calls = len(plant.calls)
    # A load starts: the headroom falls under the margin, not yet under the hand-back. The site's meter reads it.
    headroom["a"] = RESTORE_HEADROOM_A + 0.2
    battery = controller.battery_entity_ids()[0]
    hass.states.async_set(battery, "6001", {"unit_of_measurement": "W"})
    await _settle(control)
    assert control.fuse_looks == {"lower": 1}
    assert len(plant.calls) > calls
    assert float(hass.states.get(CHARGE).state) < 3.0
    control._stop_fuse_watch()


async def test_readings_with_room_write_nothing_and_many_readings_check_once_a_second(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control, controller, plant, _headroom = await _charging(hass, monkeypatch, hass_storage)
    calls = len(plant.calls)
    checks: list[float] = []
    original = BatteryControl._fuse_check

    def counted(self, now=None):
        checks.append(self.hass.loop.time())
        return original(self, now)

    monkeypatch.setattr(BatteryControl, "_fuse_check", counted)
    battery = controller.battery_entity_ids()[0]
    for value in range(5):
        hass.states.async_set(battery, str(6000 + value), {"unit_of_measurement": "W"})
    await _settle(control)
    assert len(checks) == 1
    hass.states.async_set(battery, "6100", {"unit_of_measurement": "W"})
    await asyncio.sleep(0.2)
    assert len(checks) == 1  # within the gap: the next check waits for it
    await asyncio.sleep(fuse_watch.FUSE_GAP_S)
    assert len(checks) == 2
    assert len(plant.calls) == calls and not control.fuse_looks
    control._stop_fuse_watch()


async def test_a_look_that_runs_already_is_left_to_itself(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control, _controller, _plant, headroom = await _charging(hass, monkeypatch, hass_storage)
    headroom["a"] = 0.0
    async with control._lock:
        assert control._fuse_check() is None
    assert control._fuse_check() == "hand_back"
    await control._look_task
    control._stop_fuse_watch()


async def test_the_rate_a_fuse_look_writes_is_timed_from_the_reading(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control, controller, _plant, headroom = await _charging(hass, monkeypatch, hass_storage)
    # A step down large enough to be timed (`reaction.MIN_STEP_KW`), still above the hand-back.
    headroom["a"] = RESTORE_HEADROOM_A + 0.05
    battery = controller.battery_entity_ids()[0]
    hass.states.async_set(battery, "6002", {"unit_of_measurement": "W"})
    reading = hass.states.get(battery).last_updated
    await _settle(control)
    pending = control.response.pending
    assert pending is not None and pending.at == reading
    assert control._fuse_trigger_at is None
    assert control.snapshot()["fuse_watch"]["looks"] == {"lower": 1}
    assert control.snapshot()["reaction"]["reason"] == "local_recipe_default"
    control._stop_fuse_watch()
    assert timedelta(0) <= dt_util.utcnow() - reading


async def test_a_fuse_look_that_changed_nothing_is_not_started_again_for_the_same_why(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control, _controller, _plant, headroom = await _charging(hass, monkeypatch, hass_storage)
    headroom["a"] = RESTORE_HEADROOM_A + 0.2
    looks: list[int] = []

    async def unchanged(self, now=None):
        looks.append(1)

    monkeypatch.setattr(BatteryControl, "async_look", unchanged)
    assert control._fuse_check() == "lower"
    await control._look_task
    # The look left the state as it was: the same reading starts no second one, a changed state does.
    assert control._fuse_check() is None and len(looks) == 1
    executor = control.executor
    executor.state = replace(executor.state, rate_kw=executor.state.rate_kw + 0.5)
    assert control._fuse_check() == "lower"
    await control._look_task
    assert len(looks) == 2 and control.fuse_looks == {"lower": 2}
    # Another why on the same state is asked for at once.
    headroom["a"] = 0.0
    assert control._fuse_check() == "hand_back"
    await control._look_task
    control._stop_fuse_watch()


async def test_a_running_trial_only_asks_the_fuse_watch_for_the_hand_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control, _controller, _plant, headroom = await _charging(hass, monkeypatch, hass_storage)
    headroom["a"] = RESTORE_HEADROOM_A + 0.2
    control.trial = object()  # type: ignore[assignment]
    assert control._fuse_check() is None
    headroom["a"] = 0.0
    assert control._fuse_check() == "hand_back"
    control.trial = None
    await control._look_task
    control._stop_fuse_watch()


def test_a_wobbling_house_under_a_clamped_night_charge_leaves_the_fine_trim_to_the_timer() -> None:
    """Eight hours of a grid charge clamped by a 16 A fuse, a heat pump cycling 2 kW every 20 minutes and meter
    noise: the timer's looks every 10 s and the watch's checks every second in between, each lowering a write. The
    watch adds a few lowerings where a load steps up, not one a second, and the night stays inside the day's cap."""
    rnd = random.Random(1)
    rate, changed, writes, fuse = 6.0, -1e9, 0, 0
    for second in range(8 * 3600):
        cycle = second % 2400
        heat_pump = 0.0 if cycle < 1200 else min((cycle - 1200) / 10, 1.0) * 2.0
        grid = 4.0 + heat_pump + rnd.uniform(-0.15, 0.15) + rate
        inputs = _inputs(16.0 - grid / PER_AMP, power_kw=rate, grid_import_kw=grid)
        state = _state(ACTION_GRID_CHARGE, rate)
        cap = grid_charge_cap_kw(inputs, rate, yield_now=False)
        assert cap is not None
        if second % 10 and fuse_look_needed(state, inputs) == "lower":
            rate, changed, writes, fuse = max(cap, 0.0), second, writes + 1, fuse + 1
        elif second % 10 == 0:
            if cap < rate - RATE_TOLERANCE_KW:
                rate, changed, writes = max(cap, 0.0), second, writes + 1
            elif cap >= rate + RATE_STEP_KW and second - changed >= RATE_UP_DWELL_S and rate < 6.0:
                rate, changed, writes = min(rate + RATE_STEP_KW, 6.0), second, writes + 1
    # Before (the timer's 0.1 kW at 1 Hz): 144 writes, 90 of them the watch's.
    assert fuse <= 24 and writes < DAILY_WRITE_CAP
