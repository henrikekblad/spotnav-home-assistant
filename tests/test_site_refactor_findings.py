"""The findings of the site controller's split into a package (`plans/refactor_findings_site.md` in the planning
repo), each pinned by the scenario that showed it."""

from __future__ import annotations

import logging
from collections import deque
from datetime import timedelta

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.execution.controller import RegulatedWrite
from custom_components.spotnav.site.regulator import RegulatorDecision
from custom_components.spotnav.site.regulator_damping import RegulatorDamper
from custom_components.spotnav.site.site_capacity_controller import START_CREDIT_S
from custom_components.spotnav.site.site_capacity_controller.const import (
    REASON_IMPORT_TARGET_PAUSED,
    TARGET_NOT_APPLIED_TRACKER_STALLED,
)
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
    resting = False

    def __init__(self) -> None:
        self.must_lower: list[bool] = []

    async def async_apply_regulated_current(
        self, amps: float, *, must_lower: bool, fits_a: float | None = None
    ) -> RegulatedWrite:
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


# -- 4. the hour tracker's feed failing is told once, and the import target says why it holds nothing


def _ours(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The site controller's own log records about the hour's measurement."""
    return [
        record
        for record in caplog.records
        if record.name.startswith("custom_components.spotnav.site") and "hour" in record.getMessage()
    ]


async def test_a_failing_hour_feed_warns_once_clears_itself_and_the_target_says_it_is_stalled(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from .test_import_target_hold import _HOUR, _charging, _world  # noqa: PLC0415 - its world, as it builds it

    with freeze_time(_HOUR + timedelta(seconds=5)) as frozen:
        world = await _world(hass, monkeypatch, frozen, "feed")
        await world.step()
        await _charging(world)
        await world.run(5)
        controller = world.halo.controller
        assert controller.import_target_snapshot()["not_applied"] is None

        def broken(*_args, **_kwargs) -> None:
            raise RuntimeError("a demand component broke")

        observe = controller.demand.observe
        monkeypatch.setattr(controller.demand, "observe", broken)
        caplog.clear()
        caplog.set_level(logging.DEBUG, logger="custom_components.spotnav")
        await world.run(70)

        warnings = [r for r in _ours(caplog) if r.levelno == logging.WARNING]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        assert controller.import_target_snapshot()["not_applied"] == TARGET_NOT_APPLIED_TRACKER_STALLED

        monkeypatch.setattr(controller.demand, "observe", observe)
        caplog.clear()
        await world.run(2)

        assert [r for r in _ours(caplog) if r.levelno == logging.INFO and "measured again" in r.getMessage()]
        assert not [r for r in _ours(caplog) if r.levelno >= logging.WARNING]
        assert controller.import_target_snapshot()["not_applied"] != TARGET_NOT_APPLIED_TRACKER_STALLED


# -- 5. the grid-sign step test counts a single-phase charger read on its own phase only


async def test_a_single_phase_charger_read_on_l1_only_is_measured_for_the_grid_sign_test(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.const import CONF_MEASURED_CURRENT_SOURCE, CONF_PHASE_WIRING  # noqa: PLC0415
    from custom_components.spotnav.site.measurement_source import (  # noqa: PLC0415
        PhaseMeasurementSource,
        source_from_dict,
        source_to_dict,
    )

    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    charger = halo.charger.entry_id
    stored = source_to_dict(
        PhaseMeasurementSource(kind="separate_entities", entity_ids={"L1": f"sensor.{halo.prefix}_l1"})
    )
    assert source_from_dict(stored) is not None, "an L1-only source is a valid one"
    controller.config[CONF_PHASE_WIRING][charger] = {
        "phases": 1,
        "phase": "L1",
        "min_current_a": 6.0,
        CONF_MEASURED_CURRENT_SOURCE: stored,
    }
    await halo.start()
    halo.switch("on")
    hass.states.async_set(f"sensor.{halo.prefix}_l1", "10.0", {"unit_of_measurement": "A"})
    await hass.async_block_till_done()

    reading = controller._grid_sign_charger(charger, dt_util.utcnow().timestamp(), 60.0)  # noqa: SLF001

    assert reading is not None
    assert reading.value == pytest.approx(10.0 * 230.0)


# -- 6. a plan's departure that cannot be read, or has no offset, is refused, never raised


@pytest.mark.parametrize("departure", ["not a time", "2026-13-40T10:00:00", "2099-01-01T10:00:00"])
async def test_a_departure_that_cannot_be_read_or_has_no_offset_is_refused(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, departure: str
) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.spotnav.site.site_capacity_controller.const import (  # noqa: PLC0415
        ERROR_NO_DEPARTURE,
        ERROR_STALE_DEPARTURE,
    )

    from . import site_patch  # noqa: PLC0415

    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    charger = halo.charger.entry_id
    stub = SimpleNamespace(plan=SimpleNamespace(departure=departure))
    site_patch.patch(monkeypatch, "controller_for", lambda _hass, _entry_id: stub)
    monkeypatch.setattr(controller, "_hold_set_kw", lambda: 6.0)

    assert controller._release_until(stub) is None  # noqa: SLF001
    assert controller.async_take_what_fits(charger) == ERROR_NO_DEPARTURE
    assert controller.async_release_import_target(charger, for_departure=4_070_000_000) == ERROR_STALE_DEPARTURE


# -- 7. a phase switch is never answered with the figures of the phases before it


async def test_a_phase_switch_calculates_the_site_again_within_the_reuse_window(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.execution.controller import ChargingController  # noqa: PLC0415

    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    with freeze_time(dt_util.utcnow()):
        first = controller._calculate()  # noqa: SLF001
        assert controller._calculate() is first, "unchanged readings reuse the calculation"  # noqa: SLF001
        monkeypatch.setattr(ChargingController, "switched_phases", property(lambda _self: 1))

        assert controller._calculate() is not first  # noqa: SLF001


# -- 8. an empty entity id among a derived site's entities is skipped, never tracked or sorted against a text


@pytest.mark.parametrize("empty", [None, ""])
async def test_an_empty_derived_entity_id_is_not_tracked(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, empty: str | None
) -> None:
    from custom_components.spotnav.const import CONF_DERIVED_ENTITIES  # noqa: PLC0415

    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    derived = controller.config[CONF_DERIVED_ENTITIES]
    phase = next(iter(derived))
    derived[phase] = {**derived[phase], "reactive_power": empty}

    tracked = controller._tracked_entity_ids()  # noqa: SLF001

    assert tracked and all(isinstance(entity_id, str) and entity_id for entity_id in tracked)


# -- 9. a read never creates a charger's damper


async def test_reads_of_what_was_written_leave_no_damper_behind(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.spotnav.const import CONF_MEASUREMENT_MODE, MEASUREMENT_MODE_DIRECT  # noqa: PLC0415

    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    charger = halo.charger.entry_id
    controller._dampers.clear()  # noqa: SLF001
    stub = SimpleNamespace(
        phase_switch_settling=True, charging=True, start_pending=False, paused_by_balancing=False, stop_settling=False
    )
    decision = RegulatorDecision(proposed_current_a=10.0, reason="increasing_current", limiting_phase="L1")

    controller._held_while_phases_settle(charger, stub, decision)  # noqa: SLF001
    controller._draws_above_minimum(charger, stub)  # noqa: SLF001
    # A direct site without a known direction reads what was last written for a start's allowance.
    monkeypatch.setitem(controller.config, CONF_MEASUREMENT_MODE, MEASUREMENT_MODE_DIRECT)
    monkeypatch.setattr(controller, "_calculate", lambda: SimpleNamespace(state="observing", measured_margin_a={}))
    controller.start_allowance_a(charger)

    assert controller._dampers == {}  # noqa: SLF001


# -- 11. the import target failing forgets what it did on its last decision


async def test_the_import_targets_error_path_forgets_its_decisions_per_charger(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    charger = halo.charger.entry_id
    controller._target_locked = {charger}  # noqa: SLF001
    controller._target_inert = {charger: "phase_cannot_be_judged"}  # noqa: SLF001
    controller._target_floor_limited = {charger}  # noqa: SLF001
    controller._target_write_wait = {charger: 30.0}  # noqa: SLF001

    def broken(*_args, **_kwargs):
        raise RuntimeError("the hold broke")

    monkeypatch.setattr(controller, "_hold_to_import_target", broken)
    controller._compute_regulator_decisions()  # noqa: SLF001

    assert controller._target_locked == set()  # noqa: SLF001
    assert controller._target_inert == {}  # noqa: SLF001
    assert controller._target_floor_limited == set()  # noqa: SLF001
    assert controller._target_write_wait == {}  # noqa: SLF001


# -- 14. a recompute's optional part that keeps failing logs its traceback once per episode


async def test_a_learning_that_fails_on_every_recompute_logs_its_traceback_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    halo = await _halo(hass, monkeypatch)
    controller = halo.controller

    def broken() -> None:
        raise RuntimeError("learning broke")

    def errors() -> list[logging.LogRecord]:
        return [
            record
            for record in caplog.records
            if record.levelno >= logging.ERROR and "switched current" in record.getMessage()
        ]

    learn = controller._learn_switched_currents  # noqa: SLF001
    monkeypatch.setattr(controller, "_learn_switched_currents", broken)
    caplog.clear()
    for _ in range(3):
        controller._recompute(schedule_apply=False)  # noqa: SLF001
    assert len(errors()) == 1

    monkeypatch.setattr(controller, "_learn_switched_currents", learn)
    controller._recompute(schedule_apply=False)  # noqa: SLF001
    monkeypatch.setattr(controller, "_learn_switched_currents", broken)
    controller._recompute(schedule_apply=False)  # noqa: SLF001
    assert len(errors()) == 2, "a new episode is told again"


# -- 15. the plan made again when a "Later departure" ends is logged if it fails


async def test_a_failed_replan_at_the_end_of_a_later_departure_is_logged(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from . import site_patch  # noqa: PLC0415

    halo = await _halo(hass, monkeypatch)
    controller = halo.controller
    charger = halo.charger.entry_id

    async def broken() -> None:
        raise RuntimeError("the plan broke")

    site_patch.patch(monkeypatch, "preview_for", lambda _hass, _entry_id: SimpleNamespace(async_recalculate=broken))
    now = dt_util.utcnow()
    # The later departure passed: it ends, and the plan is made again for the departure as set.
    controller._target_later[charger] = (now - timedelta(hours=2), now - timedelta(hours=1))  # noqa: SLF001
    caplog.clear()

    controller._prune_released(now)  # noqa: SLF001
    await hass.async_block_till_done()

    assert charger not in controller._target_later  # noqa: SLF001
    assert [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "could not be made again" in record.getMessage()
    ]


# -- review before b9: the site's reuse key reads a start on its way with a pure read


async def test_the_site_s_reuse_key_leaves_an_answered_start_for_its_deciding_readers(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_calculate` runs on every read of the site (status, diagnostics, price queues): its key reads `start_pending`,
    a pure read, so no read of the site moves the record (the charger's own observation forgets an answered start)."""
    from custom_components.spotnav.runtime import controller_for  # noqa: PLC0415

    halo = await _halo(hass, monkeypatch)
    charger = controller_for(hass, halo.charger.entry_id)
    sent = dt_util.utcnow()
    charger._start_sent_at = sent  # noqa: SLF001 - a start sent
    monkeypatch.setattr(charger.adapter, "held_by_charger", lambda: True)  # answered: the charger's scheduler holds it
    key = halo.controller._charger_key(halo.charger.entry_id)  # noqa: SLF001
    assert key[2] is False and charger._start_sent_at == sent  # noqa: SLF001
    assert charger.start_pending is False and charger._start_sent_at == sent  # noqa: SLF001
    charger._observe_start_answered()  # noqa: SLF001
    assert charger._start_sent_at is None  # noqa: SLF001
