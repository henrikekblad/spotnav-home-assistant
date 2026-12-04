"""Findings of the charging controller's split into a package (`plans/refactor_findings_charger.md`), each pinned by a
test that failed before its fix."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.spotnav.execution.controller import ChargingController, stored_plan
from custom_components.spotnav.execution.target_stop import ESTIMATE_CONFIRM_WAIT_S, EstimateCheck

from tests import controller_patch
from tests.test_auto_execution import AUTO_METADATA, stored_record
from tests.test_plan_car_ended import _later, _plan, CONFIG, Halo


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


async def _plain_controller(hass: HomeAssistant) -> ChargingController:
    Halo(hass)
    controller = ChargingController(hass, "halo", dict(CONFIG))
    await controller.async_initialize()
    return controller


async def test_the_stops_retry_does_nothing_once_home_assistant_stops(hass: HomeAssistant, freezer: Any) -> None:
    """Home Assistant's stop unloads no entry, and a timer armed with `async_call_later` is not cancelled by it (only an
    interval's job is, whatever `cancel_on_shutdown` says): the retry would re-arm the plan against half-unloaded
    integrations."""
    controller = await _plain_controller(hass)
    controller.plan = _plan(target=None)
    rearmed: list[bool] = []

    async def _reschedule() -> None:
        rearmed.append(True)

    controller._reschedule_locked = _reschedule  # noqa: SLF001 - what the retry would run
    controller._arm_stop_retry()  # noqa: SLF001
    hass.set_state(CoreState.stopping)
    await _later(hass, freezer, 60)

    assert rearmed == []
    hass.set_state(CoreState.running)
    controller.plan = None
    await controller.async_shutdown()


async def test_the_stops_retry_does_nothing_once_shut_down(hass: HomeAssistant) -> None:
    controller = await _plain_controller(hass)
    controller.plan = _plan(target=None)
    rearmed: list[bool] = []

    async def _reschedule() -> None:
        rearmed.append(True)

    controller._reschedule_locked = _reschedule  # noqa: SLF001
    controller._shut_down = True  # noqa: SLF001 - shut down while the retry was due

    await controller._async_retry_stop()  # noqa: SLF001

    assert rearmed == []


async def test_the_estimates_check_does_nothing_once_home_assistant_stops(hass: HomeAssistant, freezer: Any) -> None:
    controller = await _plain_controller(hass)
    controller.plan = _plan(target=85.0)
    controller._estimate_check = EstimateCheck("ev6", dt_util.utcnow(), 85.0, True)  # noqa: SLF001
    enforced: list[bool] = []

    async def _enforce() -> bool:
        enforced.append(True)
        return False

    controller._async_enforce_target = _enforce  # noqa: SLF001
    controller._arm_estimate_check_timer()  # noqa: SLF001
    hass.set_state(CoreState.stopping)
    await _later(hass, freezer, ESTIMATE_CONFIRM_WAIT_S + 60)

    assert enforced == []
    hass.set_state(CoreState.running)
    controller.plan = None
    await controller.async_shutdown()


async def test_a_spawned_save_that_fails_is_logged_with_the_charger_named(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A task made with a bare `hass.async_create_task` leaves only "Task exception was never retrieved"; spawned
    through `_async_spawn` its failure is logged with the charger named."""
    controller = await _plain_controller(hass)

    async def _boom() -> None:
        raise RuntimeError("store full")

    controller._async_save_memory = _boom  # noqa: SLF001
    controller._saved_memory = None  # noqa: SLF001 - something to save
    controller._save_memory_soon()  # noqa: SLF001
    await hass.async_block_till_done()

    assert any("halo" in record.getMessage() and "failed" in record.getMessage() for record in caplog.records)
    await controller.async_shutdown()


async def test_a_spawned_decision_that_fails_is_logged_with_its_reason(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """"The window's start failed: HomeAssistantError" was all a debug bundle showed of a refused cloud start."""
    controller = await _plain_controller(hass)
    caplog.set_level(logging.DEBUG, logger="custom_components.spotnav.execution.controller")

    async def _boom() -> None:
        raise HomeAssistantError("the cloud refused the start")

    controller._async_spawn(_boom(), "the window's start")  # noqa: SLF001
    await hass.async_block_till_done()

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING and "halo" in record.getMessage()]
    assert warnings and "the cloud refused the start" in warnings[0].getMessage()
    assert any(record.exc_info for record in caplog.records if record.levelno == logging.DEBUG)
    await controller.async_shutdown()


async def test_a_failed_save_is_logged_with_its_reason(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    controller = await _plain_controller(hass)

    async def _boom() -> None:
        raise OSError("disk full")

    controller._async_save = _boom  # noqa: SLF001
    await controller._async_save_quietly()  # noqa: SLF001

    assert any("disk full" in record.getMessage() for record in caplog.records if record.levelno == logging.WARNING)
    await controller.async_shutdown()


async def test_a_plan_whose_instants_cannot_be_read_arms_no_window_instead_of_raising(hass: HomeAssistant) -> None:
    """Every other reader of the plan's windows takes instants that cannot be parsed for no window; the re-arm raised."""
    controller = await _plain_controller(hass)
    plan = _plan(target=None)
    plan.periods = [{"start": "not an instant", "end": "nor this"}]
    controller.plan = plan

    async with controller._lock:  # noqa: SLF001
        await controller._reschedule_locked()  # noqa: SLF001

    assert controller._timer_cancels == []  # noqa: SLF001
    controller.plan = None
    await controller.async_shutdown()


async def test_a_failing_car_reader_leaves_a_debug_line_when_the_finished_level_is_read(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    Halo(hass)
    controller = ChargingController(hass, "halo", dict(CONFIG), soc_reader=_failing_reader)
    await controller.async_initialize()
    controller.plan = _plan(target=85.0)
    caplog.set_level(logging.DEBUG, logger="custom_components.spotnav.execution.controller")

    assert controller._finished_soc() is None  # noqa: SLF001
    assert any(record.exc_info and "halo" in record.getMessage() for record in caplog.records)
    controller.plan = None
    await controller.async_shutdown()


class _BrokenStore:
    def settings(self, entry_id: str) -> Any:
        raise RuntimeError("the settings store is not loaded")


class _OddStore:
    def __init__(self, amps: Any) -> None:
        self.amps = amps

    def settings(self, entry_id: str) -> Any:
        return self


async def test_the_switched_currents_snapshot_survives_a_settings_store_that_fails(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`switched_current` guards the setting's read ("the fuse's protection must not depend on reading a setting");
    the diagnostics' snapshot read it unguarded, so the whole download failed for a switch-only charger."""
    controller = await _plain_controller(hass)
    assert controller.is_switch_only
    controller_patch.patch(monkeypatch, "domain_data", lambda _hass: SimpleNamespace(auto_store=_BrokenStore()))

    assert controller.switched_current_snapshot() is not None
    await controller.async_shutdown()


async def test_both_readers_of_the_charging_current_setting_follow_one_rule(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_setting_amps` takes only a whole positive number; `configured_charging_current_a` took any value."""
    controller = await _plain_controller(hass)
    controller._requested_current_a = 10  # noqa: SLF001
    controller_patch.patch(monkeypatch, "domain_data", lambda _hass: SimpleNamespace(auto_store=_OddStore("16")))

    assert controller._setting_amps() is None  # noqa: SLF001
    assert controller.configured_charging_current_a() == 10.0
    await controller.async_shutdown()


async def test_a_boundary_whose_pause_cannot_be_read_is_told_not_hidden(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreadable pause is read as none, which drops a person's Stop from the restored session: said at warning,
    not only in a debug line."""

    class _Boundary:
        @property
        def pause_intent(self) -> Any:
            raise RuntimeError("the settings store is not loaded")

    controller = await _plain_controller(hass)
    controller._automatic_gate = _Boundary()  # noqa: SLF001

    controller._boundary_intent()  # noqa: SLF001

    assert any(record.levelno == logging.WARNING and "halo" in record.getMessage() for record in caplog.records)
    controller._automatic_gate = None  # noqa: SLF001
    await controller.async_shutdown()


@pytest.mark.parametrize(
    ("callback", "runs"),
    [
        # A window opens: its start.
        ("_async_start_callback", "_async_start_window"),
        # The start's retry: the start again.
        ("_async_start_retry_callback", "_async_retry_window_start"),
        # A charge of the plan found off with no pause on record: its start decided again.
        ("_async_unheld_check_callback", "_window_charge_unheld"),
        # A phase switch's confirmation: the read-back it goes on with.
        ("_phase_confirm_due", "_phases_read_back"),
        # A held-back current's write: a raise, perhaps.
        ("_setting_current_retry", "async_apply_setting_current"),
    ],
)
async def test_a_timer_that_can_start_or_raise_a_charge_does_nothing_once_home_assistant_stops(
    hass: HomeAssistant, callback: str, runs: str
) -> None:
    """Home Assistant 2026.9 cancels no timer armed with `async_call_later` or `async_track_point_in_utc_time` at its
    stop (only an interval's job), and the stop leaves the charger controllers running while the sites shut down:
    a start sent then would go out after load balancing has stopped. The stops' timers still run (a stop is safe)."""
    controller = await _plain_controller(hass)
    called: list[str] = []

    def _record(*_args: Any, **_kwargs: Any) -> Any:
        called.append(runs)
        if runs in ("_window_charge_unheld", "_phases_read_back"):
            return None  # read, not awaited: nothing found, nothing read back

        async def _nothing() -> None:
            return None

        return _nothing()

    setattr(controller, runs, _record)
    controller._setting_write_owed = True  # noqa: SLF001 - a write owed, for the setting's retry
    controller._phases.confirming = 1  # noqa: SLF001 - a switch to confirm, for the confirmation
    hass.set_state(CoreState.stopping)
    try:
        getattr(controller, callback)(dt_util.utcnow())
        await hass.async_block_till_done()
        assert called == []
    finally:
        hass.set_state(CoreState.running)
    getattr(controller, callback)(dt_util.utcnow())
    await hass.async_block_till_done()
    assert called, "running, the timer does its work"
    controller._phases.confirming = None  # noqa: SLF001
    await controller.async_shutdown()
