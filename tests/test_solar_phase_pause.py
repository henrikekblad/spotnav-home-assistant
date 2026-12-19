"""The pause around a phase switch (`execution/phase_switching.py`, `ChargingController._switch_phases_locked`): a
charger that switches under the car's current without interrupting the charge itself (Peblar) has the charge stopped,
the switch sent once it reads off, and the charge started again `PAUSE_S` after the switch. Its pause budget, a
person's Stop, load balancing and a restart in the middle of it.

The world is `tests.test_solar_phase_execution`'s: a solar site and a Peblar with the force-single-phase switch, whose
charge switch the charger obeys.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.spotnav.execution.chargers.base import STOP_HELD_AT_FLOOR
from custom_components.spotnav.execution.chargers.peblar import PAUSE_WINDOW_S, PauseBudgetSwitchPath
from custom_components.spotnav.execution.chargers.phase_switches import ForceSinglePhaseSwitch
from custom_components.spotnav.execution.phase_switching import (
    PAUSE_S,
    PAUSE_START_RETRY_S,
    PAUSE_STOP_WAIT_S,
    SETTLE_S,
)
from custom_components.spotnav.site.solar_surplus import MIN_BETWEEN_S

from .test_solar_phase_execution import (
    _charging_three_phases,
    _switched_down,
    _World,
    charge_starts,
    FORCE,
    SWITCH,
)
from .world import controller_of

pytestmark = pytest.mark.usefixtures("offline_relay", "chargers_not_switch_only")


async def _to_phase_down(w: _World) -> None:
    """3 kW of sun on the three-phase charge, up to the tick the switch to one phase is decided."""
    w.draw(6.0, sun_w=3000.0)
    start = w.t
    while "phase_down" not in w.reasons() and w.t < start + 330.0:
        await w.at(w.t + 10.0)
    assert w.reasons()[-1] == "phase_down"


async def test_a_switch_under_load_stops_the_charge_switches_and_starts_it_again_after_the_pause(
    hass: HomeAssistant, freezer: Any
) -> None:
    w = await _charging_three_phases(hass, freezer)
    starts = charge_starts(w)
    await _to_phase_down(w)
    decided_at = w.t
    # Stopped first: nothing switched while the charger still reads the charge.
    assert w.service_calls[-1] == ("turn_off", SWITCH)
    assert w.force_calls() == []
    assert w.controller.phase_pause_running and w.controller.phase_switch_settling
    assert w.controller.paused_by_balancing, "held back for its start again, as load balancing holds a charge"
    assert w.site.balancing_pause("solar_charger") is None, "the status says nothing of load balancing"
    facts = w.controller.phase_switching_facts()
    assert facts["pause_step"] == "stopping" and facts["pause_phases"] == 1
    assert facts["switches_this_plug_in"] == 1
    # The charger reads off: the switch goes out at the next look.
    while not w.force_calls() and w.t < decided_at + PAUSE_STOP_WAIT_S:
        await w.at(w.t + 1.0)
    switched_at = w.t
    assert w.force_calls() == ["1"]
    assert w.controller.phase_switching_facts()["pause_step"] == "pausing"
    await w.charger_takes(1)
    # Nothing starts it before the pause is over: not the sun, not load balancing, not a retry.
    await w.run(switched_at + PAUSE_S - 5.0, step=5.0)
    assert charge_starts(w) == starts
    assert "charger_stopped" not in w.reasons() and "car_stopped" not in w.reasons()
    await w.run(switched_at + PAUSE_S + 5.0, step=5.0)
    assert charge_starts(w) == starts + 1
    calls = [c for c in w.service_calls if c[1] in (SWITCH, FORCE)]
    assert calls[-3:] == [("turn_off", SWITCH), ("turn_on", FORCE), ("turn_on", SWITCH)]
    assert not w.controller.phase_pause_running
    assert not w.controller.paused_by_balancing
    # The start again settles like a switch: the car takes a moment to draw.
    assert w.controller.phase_switch_settling
    await w.run(w.t + SETTLE_S + 10.0)
    assert not w.controller.phase_switch_settling
    assert w.coordinator.state.state == "on"
    assert w.controller.switched_phases == 1
    assert w.controller.phase_switches_this_plug_in == 1, "one switch of the budget"
    assert w.coordinator._solar._phase_switches == 1  # noqa: SLF001
    assert w.charge_stops() == 1


async def test_a_charger_that_pauses_by_itself_is_switched_as_it_charges(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ForceSinglePhaseSwitch, "pauses_itself", True)
    w = await _charging_three_phases(hass, freezer)
    await _to_phase_down(w)
    assert w.force_calls() == ["1"]
    assert w.charge_stops() == 0, "no second pause on top of the charger's own"
    assert not w.controller.phase_pause_running


async def test_with_no_pause_left_in_the_budget_the_switch_waits_and_is_not_asked_again_at_every_tick(
    hass: HomeAssistant, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    w = await _charging_three_phases(hass, freezer)
    # Three pauses in the last ten minutes: the charger's relay-protection budget is spent (`pauses_left`).
    w.controller.adapter.path.pauses_left = lambda: 0  # type: ignore[method-assign]
    await _to_phase_down(w)
    deferred_at = w.t
    assert w.force_calls() == [] and w.charge_stops() == 0, "neither switched under load nor held at the floor"
    assert not w.controller.phase_pause_running
    assert w.controller.phase_switches_this_plug_in == 0
    assert w.coordinator._solar._phase_switches == 0, "the sun's budget is not spent on it"  # noqa: SLF001
    waits = [r for r in caplog.records if "allows no more pauses just now" in r.getMessage()]
    assert len(waits) == 1
    # Not asked again before the sun's spacing has run (longer than the budget's ten minutes).
    w.draw(6.0, sun_w=3000.0)
    while w.t < deferred_at + MIN_BETWEEN_S - 10.0 and w.charge_stops() == 0:
        await w.at(w.t + 10.0)
    waits = [r for r in caplog.records if "allows no more pauses just now" in r.getMessage()]
    assert len(waits) == 1
    assert w.force_calls() == []


async def test_a_stop_answered_at_the_floor_after_all_is_a_switch_that_waits(
    hass: HomeAssistant, freezer: Any
) -> None:
    w = await _charging_three_phases(hass, freezer)

    async def floored() -> str:
        return STOP_HELD_AT_FLOOR

    w.controller.adapter.path.async_stop = floored  # type: ignore[method-assign]
    await _to_phase_down(w)
    await w.run(w.t + PAUSE_STOP_WAIT_S, step=5.0)
    assert w.force_calls() == [], "never switched under the car's current"
    assert not w.controller.phase_pause_running
    assert w.controller.phase_switches_this_plug_in == 0
    assert w.coordinator._solar._phase_switches == 0  # noqa: SLF001


def test_the_peblar_budget_says_how_many_pauses_are_left(hass: HomeAssistant) -> None:
    clock = {"now": dt_util.utcnow()}
    path = PauseBudgetSwitchPath(hass, "switch.charge", budget=3, floor_entity_id=None, now=lambda: clock["now"])
    assert path.pauses_left() == 3
    path._pauses.extend([clock["now"], clock["now"]])  # noqa: SLF001
    assert path.pauses_left() == 1
    path._pauses.append(clock["now"])  # noqa: SLF001
    assert path.pauses_left() == 0
    clock["now"] += timedelta(seconds=PAUSE_WINDOW_S)
    assert path.pauses_left() == 3


async def test_a_persons_stop_during_the_pause_cancels_it_and_nothing_is_switched_or_started(
    hass: HomeAssistant, freezer: Any
) -> None:
    w = await _charging_three_phases(hass, freezer)
    # The charger is slow to report the stop: the person's Stop lands while it is waited for.
    w.obey = False
    await _to_phase_down(w)
    assert w.controller.phase_pause_running
    starts = charge_starts(w)
    await w.coordinator._executor.async_manual_stop()  # noqa: SLF001
    hass.states.async_set(SWITCH, "off")
    await hass.async_block_till_done()
    await w.run(w.t + PAUSE_STOP_WAIT_S + PAUSE_S + 20.0, step=5.0)
    assert w.force_calls() == [], "not switched for a charge the person stopped"
    assert charge_starts(w) == starts, "never started again"
    assert not w.controller.phase_pause_running


async def test_a_persons_stop_after_the_switch_is_not_undone_by_the_pauses_end(
    hass: HomeAssistant, freezer: Any
) -> None:
    w = await _switched_down(hass, freezer)
    switched_at = w.t
    starts = charge_starts(w)
    await w.coordinator._executor.async_manual_stop()  # noqa: SLF001
    await hass.async_block_till_done()
    await w.run(switched_at + PAUSE_S + SETTLE_S, step=5.0)
    assert charge_starts(w) == starts
    assert hass.states.get(SWITCH).state == "off"
    assert not w.controller.phase_pause_running


async def test_a_load_balancing_stop_during_the_pause_leaves_the_start_again_to_its_regulator(
    hass: HomeAssistant, freezer: Any
) -> None:
    w = await _switched_down(hass, freezer)
    switched_at = w.t
    starts = charge_starts(w)
    # The fuse needs the charge stopped: below the floor, the regulator's write is a stop.
    await w.controller.async_apply_regulated_current(0, must_lower=True)
    assert w.controller.paused_by_balancing
    await w.run(switched_at + PAUSE_S + 10.0, step=5.0)
    assert charge_starts(w) == starts, "the pause's end does not start what load balancing stopped"
    assert not w.controller.phase_pause_running
    assert w.controller.paused_by_balancing, "load balancing still holds it, to give it back with room"


async def test_a_restart_in_the_pause_starts_the_charge_again_at_its_end(hass: HomeAssistant, freezer: Any) -> None:
    w = await _switched_down(hass, freezer)
    switched_at = w.t
    await w.charger_takes(1)
    await w.run(switched_at + 20.0)
    await hass.config_entries.async_reload(w.charger.entry_id)
    await hass.async_block_till_done()
    controller = controller_of(hass, w.charger.entry_id)
    assert controller is not w.controller
    assert controller.phase_pause_running, "the pause was stored"
    assert controller.phase_switch_settling
    assert controller.phase_switches_this_plug_in == 1
    starts = charge_starts(w)
    freezer.move_to(w.base + timedelta(seconds=switched_at + PAUSE_S + 1.0))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert charge_starts(w) == starts + 1, "never left stopped"
    assert not controller.phase_pause_running
    assert controller.switched_phases == 1


async def test_a_restart_before_the_switch_went_out_starts_the_charge_again_unswitched(
    hass: HomeAssistant, freezer: Any
) -> None:
    w = await _charging_three_phases(hass, freezer)
    # The charger has not reported the stop yet when Home Assistant restarts.
    w.obey = False
    await _to_phase_down(w)
    assert w.controller.phase_switching_facts()["pause_step"] == "stopping"
    starts = charge_starts(w)
    hass.states.async_set(SWITCH, "off")
    await hass.config_entries.async_reload(w.charger.entry_id)
    await hass.async_block_till_done()
    controller = controller_of(hass, w.charger.entry_id)
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert w.force_calls() == [], "the switch is not sent after the restart: the sun decides again"
    assert charge_starts(w) == starts + 1
    assert not controller.phase_pause_running


def _failing_starts(w: _World, failures: int) -> list[str]:
    """The charger's start fails `failures` times, then works; returns each try's outcome."""
    adapter = w.controller.adapter
    start = adapter.async_start
    tries: list[str] = []

    async def flaky(amps: int | None) -> Any:
        if len(tries) < failures:
            tries.append("failed")
            return False
        tries.append("sent")
        return await start(amps)

    adapter.async_start = flaky  # type: ignore[method-assign]
    return tries


async def test_with_active_control_off_a_start_again_that_fails_is_tried_again_until_it_takes(
    hass: HomeAssistant, freezer: Any
) -> None:
    w = await _switched_down(hass, freezer)
    switched_at = w.t
    await w.site.async_disable_active_control()
    assert not w.site.active_control_enabled
    await w.charger_takes(1)
    tries = _failing_starts(w, 2)
    pauses_before = w.charge_stops()
    await w.run(switched_at + PAUSE_S + 5.0, step=5.0)
    assert tries == ["failed"]
    assert w.controller.phase_switching_facts()["pause_step"] == "starting"
    assert not w.controller.phase_pause_running, "waiting for a start is no pause: no settle, the status may say why"
    assert w.controller.paused_by_balancing, "still held back for its start"
    # Tried again every `PAUSE_START_RETRY_S`, nothing more often.
    await w.run(w.t + PAUSE_START_RETRY_S - 10.0, step=5.0)
    assert tries == ["failed"]
    await w.run(w.t + 10.0 + PAUSE_START_RETRY_S + 5.0, step=5.0)
    assert tries == ["failed", "failed", "sent"]
    assert hass.states.get(SWITCH).state == "on"
    assert w.controller.phase_switching_facts()["pause_step"] is None
    await w.run(w.t + 2 * PAUSE_START_RETRY_S, step=5.0)
    assert tries == ["failed", "failed", "sent"], "nothing more once it took"
    assert w.charge_stops() == pauses_before, "a start spends no pause"


async def test_a_persons_stop_ends_the_tries_of_the_start_again(hass: HomeAssistant, freezer: Any) -> None:
    w = await _switched_down(hass, freezer)
    switched_at = w.t
    await w.site.async_disable_active_control()
    tries = _failing_starts(w, 100)
    await w.run(switched_at + PAUSE_S + 5.0, step=5.0)
    assert tries == ["failed"]
    await w.coordinator._executor.async_manual_stop()  # noqa: SLF001
    await hass.async_block_till_done()
    await w.run(w.t + 3 * PAUSE_START_RETRY_S, step=5.0)
    assert len(tries) <= 2, tries
    assert w.controller.phase_switching_facts()["pause_step"] is None
    assert hass.states.get(SWITCH).state == "off"


async def test_a_restart_while_the_start_again_is_tried_again_tries_it_at_once(
    hass: HomeAssistant, freezer: Any
) -> None:
    w = await _switched_down(hass, freezer)
    switched_at = w.t
    await w.charger_takes(1)
    _failing_starts(w, 1)
    await w.run(switched_at + PAUSE_S + 5.0, step=5.0)
    assert w.controller.phase_switching_facts()["pause_step"] == "starting"
    starts = charge_starts(w)
    await hass.config_entries.async_reload(w.charger.entry_id)
    await hass.async_block_till_done()
    controller = controller_of(hass, w.charger.entry_id)
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert charge_starts(w) == starts + 1
    assert controller.phase_switching_facts()["pause_step"] is None
