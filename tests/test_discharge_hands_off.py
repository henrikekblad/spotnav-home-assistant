"""Hands off while the car discharges through the charger (a bidirectional DC charger's V2H, started at the charger's
own integration): SpotNav has no discharge of its own, so it sends the charger nothing and decides nothing from what
it reports until the discharge ends (`ChargerAdapter.discharging`, `ChargingController.hands_off`).

Field report SN-3KPD (20 Dec 2026): a Sigenergy DC charger turned to `discharging`, which read as the charger off and
the car ending the person's charge; the re-arm of the plan installed then pressed Stop within a second, and load
balancing paused it later. Here a plain switch charger stands in, its adapter told when it discharges.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.spotnav.planning.auto_settings import MANUAL_START
from custom_components.spotnav.site.site_capacity_controller import SiteCapacityController
from custom_components.spotnav.site.site_capacity_controller import apply as apply_module

from .pause_world import later_window, pause_world, SWITCH, World
from .relay import FakeScheduler


def _discharging(world: World) -> dict[str, bool]:
    """Whether the charger discharges the car, as its adapter reads it from its status."""
    flag = {"on": False}
    world.controller.adapter.discharging = lambda: flag["on"]  # type: ignore[method-assign]
    return flag


async def _report(world: World, state: str) -> None:
    """The charger reports (a new report even with the same state)."""
    current = world.hass.states.get(SWITCH)
    attributes = dict(current.attributes) if current is not None else {}
    attributes["report"] = attributes.get("report", 0) + 1
    world.hass.states.async_set(SWITCH, state, attributes)
    await world.hass.async_block_till_done()


def _kinds_since(world: World, before: int) -> list[str]:
    return [record["event"]["kind"] for record in list(world.controller.session_runner.events)[before:]]


async def _look(hass: HomeAssistant, freezer: Any) -> None:
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_a_discharge_is_not_the_car_ending_a_persons_charge(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    """A person's Start, then the car discharges: no car ended, no stop, the person's Start still holds; once the
    discharge ends nothing is sent either, and the watch of the person's charge begins afresh."""
    world = await pause_world(hass, timers, plan=later_window())
    flag = _discharging(world)
    world.controller.car_drawing = lambda: False  # type: ignore[method-assign]
    await world.executor.async_manual_start()
    assert world.controller.charging
    await _look(hass, freezer)
    stops, before = len(world.stops), len(world.controller.session_runner.events)

    flag["on"] = True
    await _report(world, "off")
    await _look(hass, freezer)
    await _look(hass, freezer)
    await world.controller.async_rearm()
    await hass.async_block_till_done()

    kinds = _kinds_since(world, before)
    assert "car_ended" not in kinds and "charger_reported_off" not in kinds, kinds
    assert world.pause.manual and world.pause.action == MANUAL_START, "the person's Start still holds"
    assert len(world.stops) == stops

    flag["on"] = False
    await _report(world, "off")
    await _look(hass, freezer)
    await _look(hass, freezer)

    assert "car_ended" not in _kinds_since(world, before)
    assert world.pause.manual and world.pause.action == MANUAL_START
    assert len(world.stops) == stops, "the end of the discharge sends nothing"
    await world.shutdown()


async def test_nothing_stops_a_discharge_and_the_rules_hold_again_once_it_ends(
    hass: HomeAssistant, timers: FakeScheduler
) -> None:
    """Outside the plan's windows: neither the re-arm, load balancing's pause nor a start reaches a discharging charger,
    and load balancing holds nothing back for it. Once it charges again the hold stops it as any charge that began by
    itself outside a window."""
    world = await pause_world(hass, timers, plan=later_window())
    controller = world.controller
    flag = _discharging(world)
    flag["on"] = True
    await _report(world, "on")
    stops, starts = len(world.stops), len(world.starts)

    await controller.async_rearm()
    await controller._regulated_stop("pause")  # noqa: SLF001 - load balancing pauses the charge
    await controller.async_start()
    await hass.async_block_till_done()

    assert (len(world.stops), len(world.starts)) == (stops, starts)
    assert not controller.paused_by_balancing, "a discharge is nothing load balancing gives back"

    flag["on"] = False
    await _report(world, "on")

    assert len(world.stops) == stops + 1, "charging outside the windows: held as before"
    assert hass.states.get(SWITCH).state == "off"
    await world.shutdown()


async def test_load_balancing_leaves_a_discharging_charger_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The regulator's step for a charger that discharges takes no route at all: no write, no pause, no resume."""
    routes: list[str] = []
    site = SimpleNamespace(
        hass=None,
        entry_id="site_a",
        _active_control_allowed=lambda: True,
        _charger_route=lambda *args: routes.append("route"),
    )
    monkeypatch.setattr(apply_module, "controller_for", lambda _hass, _entry_id: SimpleNamespace(hands_off=True))

    done = await SiteCapacityController._async_apply_to_charger(site, "entry_a", None, None, 120.0, {})  # type: ignore[arg-type]

    assert done is True and routes == []
