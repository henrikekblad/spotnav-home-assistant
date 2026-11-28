"""Findings of the charging controller's split into a package (`plans/refactor_findings_charger.md`), each pinned by a
test that failed before its fix."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from custom_components.spotnav.execution.controller import ChargingController

from tests.test_plan_car_ended import _plan, CONFIG, Halo


def _failing_reader(vehicle_id: str | None) -> None:
    raise RuntimeError("the car's integration is reloading")


async def test_a_car_reader_that_raises_is_a_level_not_known_when_a_plan_with_a_target_is_installed(
    hass: HomeAssistant,
) -> None:
    """Every reader of the car's level takes an error for a level not known; the target's own reading did not, so the
    plan was refused (rolled back) and its window never started."""
    halo = Halo(hass)
    controller = ChargingController(hass, "halo", dict(CONFIG), soc_reader=_failing_reader)
    await controller.async_initialize()

    await controller.async_install(_plan(target=85.0, hours=3.0))
    await hass.async_block_till_done()

    assert controller.plan is not None
    assert controller.target_reading() is None
    assert halo.calls == ["turn_on"]
    await controller.async_shutdown()
