"""A stored target car that is no longer a candidate is read as the car it resolves to (the only one at the charger),
as the planner and the dashboard read it: where the car ended a person's charge (`AutoExecutor`) and where the sun's
rules read the car's level and own limit (`SolarExecutionCoordinator`). A guest car stays a guest: no car is read."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.const import GUEST_VEHICLE_ID
from custom_components.spotnav.execution import solar_execution
from custom_components.spotnav.execution.auto_execution import resolved_target_vehicle_id
from custom_components.spotnav.execution.target_stop import SocReading
from custom_components.spotnav.planning.auto_settings import (
    DRIVER_TARGET_SOC,
    MANUAL_START,
    STRATEGY_SOLAR,
    AutoSettings,
    TargetSocIntent,
)
from custom_components.spotnav.runtime import charger_data

from .pause_world import ENTRY, pause_world
from .relay import FakeScheduler
from .world import solar_setup, vehicle_device

GONE = "a-car-since-removed"


def test_the_stored_car_resolves_to_the_only_candidate_and_a_guest_stays_a_guest(hass: HomeAssistant) -> None:
    car = vehicle_device(hass, unique_id="the_only_car", name="Car")["device_id"]
    stored = AutoSettings(target=TargetSocIntent(vehicle_id=GONE, target_percent=80.0))
    assert resolved_target_vehicle_id(hass, stored) == car
    chosen = AutoSettings(target=TargetSocIntent(vehicle_id=car, target_percent=80.0))
    assert resolved_target_vehicle_id(hass, chosen) == car
    guest = AutoSettings(target=TargetSocIntent(vehicle_id=GUEST_VEHICLE_ID, target_percent=None))
    assert resolved_target_vehicle_id(hass, guest) == GUEST_VEHICLE_ID


def test_with_nothing_to_resolve_to_the_stored_car_stands(hass: HomeAssistant) -> None:
    vehicle_device(hass, unique_id="car_a", name="Car A")
    vehicle_device(hass, unique_id="car_b", name="Car B")
    stored = AutoSettings(target=TargetSocIntent(vehicle_id=GONE, target_percent=80.0))
    assert resolved_target_vehicle_id(hass, stored) == GONE


async def test_the_car_ending_a_persons_charge_is_read_as_the_car_the_target_resolves_to(
    hass: HomeAssistant, timers: FakeScheduler, monkeypatch: pytest.MonkeyPatch
) -> None:
    car = vehicle_device(hass, unique_id="the_only_car", name="Car")["device_id"]
    world = await pause_world(hass, timers)
    await world.store.async_update(
        ENTRY,
        mutate=lambda s: replace(s, driver=DRIVER_TARGET_SOC, target=TargetSocIntent(vehicle_id=GONE, target_percent=80.0)),
    )
    await world.executor.async_manual_start()
    await hass.async_block_till_done()
    assert world.pause.action == MANUAL_START
    noted: list[str | None] = []

    async def note(vehicle_id: str | None = None) -> dict[str, Any]:
        noted.append(vehicle_id)
        return {"soc": None, "vehicle": vehicle_id}

    monkeypatch.setattr(world.controller, "async_note_car_ended", note)
    await world.executor._async_manual_charge_ended()  # noqa: SLF001 - the car ended the person's charge
    await hass.async_block_till_done()
    assert noted == [car], "the level read at the car's end is the resolved car's, not the stored one's"
    await world.shutdown()


async def test_the_suns_rules_read_the_level_and_limit_of_the_car_the_target_resolves_to(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    charger, _site_entry, controller, coordinator, _clock, _on, _off = await solar_setup(hass, strategy=STRATEGY_SOLAR)
    car = vehicle_device(hass, unique_id="the_only_car", name="Car")["device_id"]
    asked: list[tuple[str, str | None]] = []

    def own_limit(vehicle_id: str | None) -> float | None:
        asked.append(("limit", vehicle_id))
        return 90.0

    def peek(vehicle_id: str | None) -> SocReading:
        asked.append(("level", vehicle_id))
        return SocReading(80.0, "vehicle", "sensor.car_soc", vehicle_id, 30.0, estimated=False)

    controller._vehicle_limit_reader = own_limit  # noqa: SLF001
    data = charger_data(hass, charger.entry_id)
    assert data is not None
    monkeypatch.setattr(data.soc_reader, "peek", peek)
    await coordinator._store.async_update(  # noqa: SLF001
        charger.entry_id,
        mutate=lambda s: replace(
            s, strategy=STRATEGY_SOLAR, driver=DRIVER_TARGET_SOC, target=TargetSocIntent(vehicle_id=GONE, target_percent=80.0)
        ),
    )

    assert coordinator._sun_fill_limit() == 90.0  # noqa: SLF001 - filled on past the target to the car's own limit
    _plugged, soc, limit, target = coordinator._vehicle_context()  # noqa: SLF001
    assert (soc, limit, target) == (80.0, 90.0, 80.0)
    assert asked and {vehicle for _what, vehicle in asked} == {car}, asked


async def test_the_suns_rules_resolve_the_target_car_once_while_the_settings_stand(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolving the target's car scans the registries, and the sun's rules read it on nearly every evaluation: it is
    kept while the settings it resolved from stand, for `TARGET_VEHICLE_TTL_S` at most."""
    charger, _site_entry, _controller, coordinator, clock, _on, _off = await solar_setup(hass, strategy=STRATEGY_SOLAR)
    car = vehicle_device(hass, unique_id="the_only_car", name="Car")["device_id"]
    resolved: list[str | None] = []

    def resolve(hass_: HomeAssistant, settings: AutoSettings) -> str | None:
        vehicle_id = resolved_target_vehicle_id(hass_, settings)
        resolved.append(vehicle_id)
        return vehicle_id

    monkeypatch.setattr(solar_execution, "resolved_target_vehicle_id", resolve)
    await coordinator._store.async_update(  # noqa: SLF001
        charger.entry_id,
        mutate=lambda s: replace(
            s, strategy=STRATEGY_SOLAR, driver=DRIVER_TARGET_SOC, target=TargetSocIntent(vehicle_id=GONE, target_percent=80.0)
        ),
    )

    for _ in range(5):
        coordinator._sun_fill_limit()  # noqa: SLF001
        coordinator._vehicle_context()  # noqa: SLF001
    assert resolved == [car], "resolved once, then kept"

    await coordinator._store.async_update(  # noqa: SLF001
        charger.entry_id, mutate=lambda s: replace(s, target=replace(s.target, target_percent=90.0))
    )
    coordinator._vehicle_context()  # noqa: SLF001
    assert resolved == [car, car], "a changed setting resolves again at once"

    clock.value += solar_execution.TARGET_VEHICLE_TTL_S
    coordinator._vehicle_context()  # noqa: SLF001
    assert resolved == [car, car, car], "and so does the time running out"
