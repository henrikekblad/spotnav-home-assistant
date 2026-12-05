"""Don't add's live guard (plan power_tariff_3_1_design §3.7): where no import target or power level holds the running
hour, the hold keeps it under the site's soft level (`SiteDemandCeiling.soft_level_kw`) through the same paths, and
tells, asks and sets aside nothing; the home battery's grid charge is held to what the period leaves
(`SiteCapacityController.soft_level_rate_kw`, `battery/control/exec_inputs.py`).

The import target's HALO world (`tests/test_import_target_hold.py`) with no target set and a soft level of 6 kW.
"""

from __future__ import annotations

from datetime import timedelta

from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.site.demand_ceiling import SiteDemandCeiling
from custom_components.spotnav.site.site_capacity_controller import (
    LIMIT_CAUSE_IMPORT_TARGET,
    REASON_IMPORT_TARGET_HELD,
)

from .test_import_target_hold import _charging, _HOUR, _plan, _world


def _soft(monkeypatch, kw: float | None) -> None:
    monkeypatch.setattr(SiteDemandCeiling, "soft_level_kw", lambda _self, _now: kw)


def _car_plan_counts(monkeypatch) -> None:
    """The car's plan in force counts on the soft level (not built in 3.1): only then is the car held for it."""
    from custom_components.spotnav.site.import_target_hold import ImportTargetHold

    monkeypatch.setattr(ImportTargetHold, "_car_plan_counts_on_soft", lambda _self, _charger: True)


async def test_the_soft_level_holds_no_car_while_its_plan_does_not_count_on_it(hass: HomeAssistant, monkeypatch) -> None:
    _soft(monkeypatch, 6.0)
    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "unheld", target_kw=None)
        await world.step()
        await _charging(world)
        await world.run(10)
        controller = world.halo.controller
        charger = world.halo.charger.entry_id
        # The car charges as the fuse lets it; the soft level applies (the battery and the water heater give way).
        assert world.car_a == 16.0 and world.turn_offs == 0
        assert controller.import_target_snapshot()["soft"] is True
        assert controller.import_target_status(charger) is None


async def test_the_soft_level_holds_the_car_and_says_nothing(hass: HomeAssistant, monkeypatch) -> None:
    _soft(monkeypatch, 6.0)
    _car_plan_counts(monkeypatch)
    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "soft", target_kw=None)
        await world.step()
        await _charging(world)
        await world.run(150)
        for hour in world.complete_hours():
            # Under the soft level less the hold's margin: 5.88 kW.
            assert world.hour_kw(hour) <= 5.88, f"{hour}: {world.hour_kw(hour):.2f} kW"
        controller = world.halo.controller
        charger = world.halo.charger.entry_id
        assert world.car_a == 7.0 and world.decision.reason == REASON_IMPORT_TARGET_HELD
        assert controller.load_balancing_limit(charger) == (7.0, LIMIT_CAUSE_IMPORT_TARGET)
        # No import target a person set: no status, no minute rows, no marks in the power view.
        assert controller.import_target_status(charger) is None
        assert controller.import_target_row()[0] is None and controller.import_target_charger_row(charger) == [None, None]
        assert all(not hour.held and not hour.paused for hour in controller.demand.tracker.hours)
        snapshot = controller.import_target_snapshot()
        assert snapshot["soft"] is True and snapshot["effective"]["kw"] == 6.0
        # The plan counts on the car's own power (the soft level is no target the plan is held to).
        assert controller.import_target_plan_kw(charger) is None


async def test_without_a_soft_level_nothing_is_held(hass: HomeAssistant, monkeypatch) -> None:
    _soft(monkeypatch, None)
    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "none", target_kw=None)
        await world.step()
        await _charging(world)
        await world.run(10)
        assert world.car_a == 16.0
        assert world.halo.controller.import_target_snapshot()["soft"] is False


async def test_a_target_set_wins_over_the_soft_level(hass: HomeAssistant, monkeypatch) -> None:
    _soft(monkeypatch, 9.0)
    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "target", target_kw=6.0)
        await world.step()
        await _charging(world)
        await world.run(10)
        # The 6 kW target holds as today (7 A); its status says it.
        assert world.car_a == 7.0
        controller = world.halo.controller
        assert controller.import_target_snapshot()["soft"] is False
        assert controller.import_target_status(world.halo.charger.entry_id) is not None


async def test_a_departure_the_soft_level_would_miss_wins_without_a_word(hass: HomeAssistant, monkeypatch) -> None:
    _soft(monkeypatch, 6.0)
    _car_plan_counts(monkeypatch)
    await hass.config.async_set_time_zone("Europe/Stockholm")
    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "tight", target_kw=None)
        calls = async_mock_service(hass, "notify", "mobile_app_pixel")
        await world.step()
        now = dt_util.utcnow()
        # 16.5 kWh in 90 minutes: held at 7 A it would miss the departure.
        departure = now + timedelta(hours=1, minutes=30)
        world.halo.cc.plan = _plan(now, departure, [(now, departure)])
        await _charging(world)
        await world.run(5)
        controller = world.halo.controller
        charger = world.halo.charger.entry_id
        assert world.car_a == 16.0
        assert controller.import_target_snapshot()["soft_released"] == {charger: departure.isoformat()}
        assert controller.import_target_status(charger) is None
        assert [call for call in calls if call.data.get("message") != "clear_notification"] == []
        assert any(entry["action"] == "soft_gives_way" for entry in controller.import_target_snapshot()["log"])


async def test_the_battery_charge_is_held_to_what_the_period_leaves(hass: HomeAssistant, monkeypatch) -> None:
    _soft(monkeypatch, 6.0)
    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "rate", target_kw=None)
        await world.run(30)
        controller = world.halo.controller
        now = dt_util.utcnow()
        rate = controller.soft_level_rate_kw(now)
        # Half an hour at about the house's 1 kW: the rest of the hour may average about 5.88 * 2 - 1 kW.
        assert rate is not None and 10.0 < rate < 11.0
        _soft(monkeypatch, None)
        assert controller.soft_level_rate_kw(now) is None


async def test_a_held_car_is_never_held_below_what_its_departure_needs_spread_over_its_windows(
    hass: HomeAssistant, monkeypatch
) -> None:
    from dataclasses import replace

    from custom_components.spotnav.site.import_target_hold import ImportTargetHold

    _soft(monkeypatch, 6.0)
    _car_plan_counts(monkeypatch)
    monkeypatch.setattr(ImportTargetHold, "_soft_release", lambda _self, _members, _budget, _now: {})
    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "floor", target_kw=None)
        await world.step()
        now = dt_util.utcnow()
        # 15.9 kWh over three hours of window: 5.3 kW, 8 A on three phases; the soft level alone would leave 7 A. (The
        # departure check is left out here: without a house forecast it counts later hours at the soft level too.)
        departure = now + timedelta(hours=3)
        world.halo.cc.plan = replace(_plan(now, departure, [(now, departure)]), energy_kwh=15.9)
        await _charging(world)
        await world.run(5)
        assert world.car_a == 8.0


async def test_the_soft_level_writes_no_import_target_state_to_the_change_log(hass: HomeAssistant, monkeypatch) -> None:
    """No import target is set: the soft level coming and going by the hour is no "applied" and "off" of a target in
    the site's change log."""
    _soft(monkeypatch, 6.0)
    _car_plan_counts(monkeypatch)
    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "soft_log", target_kw=None)
        await world.step()
        await _charging(world)
        await world.run(20)
        controller = world.halo.controller
        assert controller.import_target_snapshot()["soft"] is True
        states = [entry["action"] for entry in controller._history.target_log if entry.get("charger") is None]
        assert "applied" not in states and "not_applied" not in states
