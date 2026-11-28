"""Findings of the charging controller's split into a package (`plans/refactor_findings_charger.md`), each pinned by a
test that failed before its fix."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.execution.controller import ChargingController, stored_plan

from tests.test_auto_execution import AUTO_METADATA, stored_record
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


_PERIOD = {"start": "2026-09-22T06:00:00+00:00", "end": "2026-09-22T07:00:00+00:00"}


@pytest.mark.parametrize(
    "changes",
    [
        # Periods that raised out of the strict reader instead of being discarded.
        {"periods": [{"start": "2026-09-22T06:00:00+00:00"}]},
        {"periods": ["2026-09-22T06:00:00+00:00"]},
        {"periods": [{"start": 6, "end": 7}]},
        {"periods": {"start": "2026-09-22T06:00:00+00:00"}},
        {"start": 6, "end": 7},
        # Fields the reader did not check at all, which failed later in a comparison.
        {"target_soc_percent": "80", "vehicle_id": "ev6"},
        {"target_soc_percent": True, "vehicle_id": "ev6"},
        {"target_soc_percent": 80.0, "vehicle_id": 6},
        {"departure": 1700000000},
        {"energy_kwh": "12"},
        {"power_kw": [11]},
        {"price_area": 4},
        {"unpriced": "no"},
        {"to_vehicle_limit": 1},
    ],
)
def test_a_stored_plan_with_a_malformed_field_is_discarded_not_raised(changes: dict[str, Any]) -> None:
    """The strict reader discards any record it cannot trust; a period or field of the wrong type raised out of it (and
    out of the restore, failing the charger's setup) or passed through to fail later."""
    assert stored_plan(stored_record(**{**AUTO_METADATA, "periods": [_PERIOD], **changes})) is None


def test_a_stored_plan_of_the_shape_auto_writes_is_still_read() -> None:
    record = stored_record(
        **AUTO_METADATA,
        periods=[_PERIOD],
        target_soc_percent=80,
        vehicle_id="ev6",
        departure="2026-09-22T07:30:00+00:00",
        energy_kwh=12,
        power_kw=11.0,
        price_area="SE4",
        unpriced=False,
        to_vehicle_limit=False,
    )
    assert stored_plan(record) is not None
