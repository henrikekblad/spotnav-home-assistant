"""The car's plan under the site's soft demand ceiling, in shadow, end to end: a charger in Auto in the pilot's site
plans as before, and once more under the ceiling the site gives it (`SiteDemandCeiling.car_inputs`), kept in the
diagnostics' plan watch and written to the site's change log only when it changes."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.planning import auto_controller
from custom_components.spotnav.planning.auto_controller import DEMAND_SHADOW_MAX_AGE, DEMAND_SHADOW_MIN_AGE
from custom_components.spotnav.planning.car_demand import CarCeiling
from custom_components.spotnav.planning.demand_charge import hour_start
from custom_components.spotnav.planning.demand_cost import HourCeiling
from custom_components.spotnav.runtime import preview_for, site_controller_for
from custom_components.spotnav.site.demand_ceiling import SiteDemandCeiling

from .test_demand_site import pilot_site

pytestmark = pytest.mark.usefixtures("offline_relay")


def _ceiling(kw: float) -> Any:
    def inputs(_self: Any, _charger: str, now: Any) -> CarCeiling:
        first = hour_start(now, "Europe/Stockholm")
        hours = [first + timedelta(hours=offset) for offset in range(48)]
        return CarCeiling(
            ceilings={start: HourCeiling(kw, 8.0) for start in hours},
            house_kw={start: 1.0 for start in hours},
            others_kw={},
            tz="Europe/Stockholm",
        )

    return inputs


def _logged(controller: Any) -> list[dict[str, Any]]:
    return [entry for entry in controller._history.target_log if entry["action"] == "demand_car"]


async def test_the_plan_in_force_is_unchanged_and_the_shadow_is_kept_and_logged_once(
    hass: HomeAssistant, freezer, monkeypatch
) -> None:
    site = await pilot_site(hass, freezer)
    preview = preview_for(hass, "entry_a")
    controller = site_controller_for(hass, site.entry_id)
    assert preview is not None and controller is not None
    before = preview.snapshot()
    assert before.proposal is not None and before.proposal.has_plan
    # The pilot has no house forecast yet: no ceiling for the car, nothing kept.
    assert preview.plan_watch_facts()["demand_shadow"] is None

    monkeypatch.setattr(SiteDemandCeiling, "car_inputs", _ceiling(9.0))
    freezer.tick(DEMAND_SHADOW_MIN_AGE)
    await preview.async_recalculate()
    after = preview.snapshot()
    assert after.proposal is not None and after.proposal.periods == before.proposal.periods
    facts = preview.plan_watch_facts()["demand_shadow"]
    # 8 kW of room above the house: the car's own power fits, nothing raised, nothing over the ceiling.
    assert facts["fits"] and facts["raise_kw"] == 0.0 and facts["demand_cost"] == 0
    assert facts["periods"] == [[start.isoformat(), end.isoformat()] for start, end in before.proposal.periods]
    assert facts["in_force"]["demand_cost"] == 0
    assert len(_logged(controller)) == 1
    # The same plan again: not logged again.
    await preview.async_recalculate()
    assert len(_logged(controller)) == 1

    # 1 kW of room is below the charger's minimum: every hour paused. The pilot's car has no departure, so nothing is
    # raised and the plan under the ceiling waits; the plan in force is costed above the ceiling. A ceiling that moves
    # under the same plan in force is planned again once the last shadow is `DEMAND_SHADOW_MIN_AGE` old.
    monkeypatch.setattr(SiteDemandCeiling, "car_inputs", _ceiling(2.0))
    await preview.async_recalculate()
    assert preview.plan_watch_facts()["demand_shadow"]["fits"]
    freezer.tick(DEMAND_SHADOW_MIN_AGE)
    await preview.async_recalculate()
    assert preview.snapshot().proposal.periods == before.proposal.periods
    facts = preview.plan_watch_facts()["demand_shadow"]
    assert facts["reason"] == "insufficient_price_horizon" and facts["raise_kw"] == 0.0
    assert facts["in_force"]["demand_cost"] > 0
    assert len(_logged(controller)) == 2


async def test_the_shadow_is_not_planned_again_while_the_plan_in_force_and_its_ceiling_stay(
    hass: HomeAssistant, freezer, monkeypatch
) -> None:
    await pilot_site(hass, freezer)
    preview = preview_for(hass, "entry_a")
    assert preview is not None
    made: list[Any] = []
    real = auto_controller.plan_under_ceiling

    def counted(*args: Any) -> Any:
        made.append(args)
        return real(*args)

    monkeypatch.setattr(auto_controller, "plan_under_ceiling", counted)
    monkeypatch.setattr(SiteDemandCeiling, "car_inputs", _ceiling(9.0))
    freezer.tick(DEMAND_SHADOW_MIN_AGE)
    await preview.async_recalculate()
    assert len(made) == 1
    # The same plan in force on the same ceiling: kept, however often the car is planned.
    for _ in range(3):
        freezer.tick(DEMAND_SHADOW_MIN_AGE)
        await preview.async_recalculate()
    assert len(made) == 1 and preview.plan_watch_facts()["demand_shadow"]["fits"]
    # Kept no longer than an hour.
    freezer.tick(DEMAND_SHADOW_MAX_AGE)
    await preview.async_recalculate()
    assert len(made) == 2


async def test_where_dont_add_acts_the_plan_under_the_soft_level_is_in_force(
    hass: HomeAssistant, freezer, monkeypatch
) -> None:
    site = await pilot_site(hass, freezer)
    preview = preview_for(hass, "entry_a")
    assert preview is not None
    before = preview.snapshot().proposal
    assert before is not None and before.has_plan and not preview.planned_under_soft
    # 4.5 kW of room above the house in every hour: the car's 11 kW is held to it.
    monkeypatch.setattr(SiteDemandCeiling, "car_inputs", _ceiling(5.5))
    monkeypatch.setattr(SiteDemandCeiling, "_judge", lambda self, _now: setattr(self, "acting", True))
    controller = site_controller_for(hass, site.entry_id)
    controller.demand_ceiling.acting = True
    freezer.tick(DEMAND_SHADOW_MIN_AGE)
    await preview.async_recalculate()
    after = preview.snapshot().proposal
    assert after is not None and after.has_plan and preview.planned_under_soft
    facts = preview.plan_watch_facts()["demand_shadow"]
    assert facts["acting"] and facts["periods"] == [[s.isoformat(), e.isoformat()] for s, e in after.periods]
    # The unpriced plan is the shadow's `in_force` figures; the plan in force now spreads the charge thinner.
    assert after.periods != before.periods
    # Without don't add acting, the plan is the unpriced one again.
    monkeypatch.setattr(SiteDemandCeiling, "_judge", lambda self, _now: setattr(self, "acting", False))
    controller.demand_ceiling.acting = False
    await preview.async_recalculate()
    assert not preview.planned_under_soft and preview.snapshot().proposal.periods == before.periods


async def test_a_failure_after_the_plan_under_the_soft_level_falls_back_to_the_unpriced_plan(
    hass: HomeAssistant, freezer, monkeypatch, caplog
) -> None:
    """The tail of the plan under the soft level (its facts, the site's change log) failing never fails the car's
    plan run: the unpriced plan stands, and the failure is told once at WARNING, then only at DEBUG."""
    site = await pilot_site(hass, freezer)
    preview = preview_for(hass, "entry_a")
    assert preview is not None
    before = preview.snapshot().proposal
    assert before is not None and before.has_plan

    def broken(*_args: Any) -> Any:
        raise RuntimeError("a bug")

    monkeypatch.setattr(SiteDemandCeiling, "car_inputs", _ceiling(5.5))
    monkeypatch.setattr(SiteDemandCeiling, "_judge", lambda self, _now: setattr(self, "acting", True))
    monkeypatch.setattr(auto_controller, "shadow_facts", broken)
    controller = site_controller_for(hass, site.entry_id)
    controller.demand_ceiling.acting = True
    for _ in range(2):
        freezer.tick(DEMAND_SHADOW_MIN_AGE)
        await preview.async_recalculate()
        after = preview.snapshot().proposal
        assert after is not None and after.has_plan and after.periods == before.periods
        assert not preview.planned_under_soft
    told = [r for r in caplog.records if r.levelname == "WARNING" and "soft level" in r.getMessage()]
    assert len(told) == 1 and told[0].exc_info is not None
