"""The findings of the site controller's split into a package (`plans/refactor_findings_site.md` in the planning
repo), each pinned by the scenario that showed it."""

from __future__ import annotations

from collections import deque

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.execution.controller import RegulatedWrite
from custom_components.spotnav.site.regulator import RegulatorDecision
from custom_components.spotnav.site.regulator_damping import RegulatorDamper
from custom_components.spotnav.site.site_capacity_controller import START_CREDIT_S
from custom_components.spotnav.site.site_capacity_controller.const import REASON_IMPORT_TARGET_PAUSED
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

    assert controller.capability_snapshot is not None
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

    assert controller.capability_snapshot is not None

    assert _credit_state(controller) == before
    assert controller._raise_credits[charger].writes == ((now, 16.0),)  # noqa: SLF001


# -- 2. an import-target pause of a switch-only charger is no fuse matter


class _SwitchedCharger:
    """A switch-only charger in a charge whose every regulated write is recorded; the pause is refused."""

    charging = True
    start_pending = False
    stop_settling = False

    def __init__(self) -> None:
        self.must_lower: list[bool] = []

    async def async_apply_regulated_current(self, amps: float, *, must_lower: bool) -> RegulatedWrite:
        self.must_lower.append(must_lower)
        return RegulatedWrite("held", "refused", False)


@pytest.mark.parametrize(
    ("reason", "must_lower"),
    [(REASON_IMPORT_TARGET_PAUSED, False), ("reducing_current_due_to_active_import_overload", True)],
)
async def test_a_switch_only_chargers_pause_is_a_must_lower_for_the_fuse_only(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, reason: str, must_lower: bool
) -> None:
    halo = await _halo(hass, monkeypatch)
    charger = _SwitchedCharger()
    decision = RegulatorDecision(proposed_current_a=0.0, reason=reason, limiting_phase="L1")

    await halo.controller._async_pause_switch_only(  # noqa: SLF001
        halo.charger.entry_id, charger, decision, RegulatorDamper()
    )

    assert charger.must_lower == [must_lower]


# -- 3. turning active control off and on starts from clean state


async def test_turning_active_control_off_forgets_failed_pauses_writes_and_reservations(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    charger = halo.charger.entry_id
    now = dt_util.utcnow()
    controller._failed_switched_pauses.append((charger, frozenset({"L1"})))  # noqa: SLF001
    controller._written_at[charger] = now.timestamp()  # noqa: SLF001
    controller._regulated_writes[charger] = deque([(now, 10.0, 16.0)])  # noqa: SLF001
    for table in (
        controller._start_reservations,  # noqa: SLF001
        controller._solar_write_reservations,  # noqa: SLF001
        controller._regulator_write_reservations,  # noqa: SLF001
    ):
        table[charger] = (10.0, ("L1",), controller._yield_now() + 60.0)  # noqa: SLF001

    await controller.async_disable_active_control()

    assert controller._failed_switched_pauses == []  # noqa: SLF001
    assert controller._written_at == {}  # noqa: SLF001
    assert controller._regulated_writes == {}  # noqa: SLF001
    assert controller._start_reservations == {}  # noqa: SLF001
    assert controller._solar_write_reservations == {}  # noqa: SLF001
    assert controller._regulator_write_reservations == {}  # noqa: SLF001
