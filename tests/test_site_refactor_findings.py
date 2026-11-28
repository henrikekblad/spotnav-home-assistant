"""The findings of the site controller's split into a package (`plans/refactor_findings_site.md` in the planning
repo), each pinned by the scenario that showed it."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.site.site_capacity_controller import START_CREDIT_S
from custom_components.spotnav.site.site_capacity_controller.state import RaiseCredit

from .test_lb_start_credit import _halo

# -- 1. a read of the site's state never moves a credit


def _credit_state(controller) -> tuple:
    return (
        dict(controller._start_credits),  # noqa: SLF001
        {key: dict(value) for key, value in controller._credited_a.items()},  # noqa: SLF001
        dict(controller._raise_credits),  # noqa: SLF001
        {key: dict(value) for key, value in controller._raise_credited_a.items()},  # noqa: SLF001
    )


async def test_reads_of_the_site_leave_a_start_credit_and_a_raise_credit_as_they_were(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    halo = await _halo(hass, monkeypatch)
    await halo.start()
    halo.switch("on")
    await hass.async_block_till_done()
    controller = halo.controller
    charger = halo.charger.entry_id
    assert charger in controller._start_credits  # noqa: SLF001
    # The start's credit is past its time: the next recompute ends it, a read must not.
    halo.advance(START_CREDIT_S + 1.0)
    before = _credit_state(controller)

    controller.capability_snapshot
    controller._most_restrictive_margin_by_charger(controller.result)  # noqa: SLF001
    controller._direction_known_for(charger)  # noqa: SLF001

    assert _credit_state(controller) == before


async def test_a_read_does_not_stamp_a_write_on_an_open_raise_credit(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    charger = halo.charger.entry_id
    for phase in ("l1", "l2", "l3"):
        hass.states.async_set(f"sensor.{halo.prefix}_{phase}", "10.0", {"unit_of_measurement": "A"})
    controller._recompute(schedule_apply=False)  # noqa: SLF001
    damper = controller._dampers[charger]  # noqa: SLF001
    damper.record_write(16.0)
    now = dt_util.utcnow().timestamp()
    controller._raise_credits[charger] = RaiseCredit(  # noqa: SLF001
        now, ((now, 16.0),), {"L1": 10.0, "L2": 10.0, "L3": 10.0}, {"L1": 10.0, "L2": 10.0, "L3": 10.0}, {}
    )
    # A lowering the damper holds that no recompute has seen yet.
    damper.record_write(12.0)
    before = _credit_state(controller)

    controller.capability_snapshot

    assert _credit_state(controller) == before
    assert controller._raise_credits[charger].writes == ((now, 16.0),)  # noqa: SLF001
