"""The controller driving a charger through its adapter: state, start, stop, current and the
regulator's single write, for chargers that are not OCPP.
"""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.execution.chargers.base import (
    ASSIGN_FLASH_GUARD,
    ASSIGN_NO_TARGET,
    ASSIGN_RATE_LIMITED,
    ASSIGN_READ_FAILED,
    ASSIGN_TARGET_UNAVAILABLE,
)
from custom_components.spotnav.execution.controller import (
    ChargingController,
    REGULATED_HELD,
    REGULATED_STOPPED,
    REGULATED_WROTE,
    RESTORE_FAILED,
    RESTORE_NOT_NEEDED,
    RESTORE_RESTORED,
)

from . import controller_patch
from .charger_helpers import Clock, detected_config, enable_easee_limit_sensor
from .charger_shapes import register_shape, SHAPES


async def _controller(
    hass: HomeAssistant, platform: str, *, clock: Clock | None = None, current_control: str | None = None
) -> ChargingController:
    ids = register_shape(hass, SHAPES[platform])
    found = detect_charger(hass, ids["device_id"])
    controller = ChargingController(hass, f"entry_{platform}", detected_config(found, current_control=current_control))
    if clock is not None:
        # The adapter's own clock: a test moves it by hand.
        controller.adapter.current._limiter._now = clock  # noqa: SLF001
    await controller.async_initialize()
    return controller


def _record(hass: HomeAssistant, calls: list[str], domain: str, service: str) -> None:
    async def handler(call: ServiceCall) -> None:
        calls.append(f"{domain}.{service}")

    hass.services.async_register(domain, service, handler)


async def test_a_charger_that_waits_for_the_car_is_not_charging_but_is_still_stopped(
    hass: HomeAssistant,
) -> None:
    """Wallbox's switch means "not paused". The status says what the charger does; a stop must still
    turn the enabled switch off, or the charger would start the moment the car asks.
    """
    controller = await _controller(hass, "wallbox")
    hass.states.async_set("sensor.wallbox_status_description", "Waiting for car demand")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    turn_on = async_mock_service(hass, "switch", "turn_on")

    assert controller.charging is False
    assert controller.charge_expected_now is True  # the control is on: a Start is in effect

    await controller.async_start()
    assert turn_on == []  # enabled already: no second Start

    await controller.async_stop()
    assert [call.data["entity_id"] for call in turn_off] == ["switch.wallbox_pause_resume"]
    await controller.async_shutdown()


async def test_a_disabled_charger_that_is_not_charging_is_not_stopped_again(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "wallbox")
    hass.states.async_set("switch.wallbox_pause_resume", "off")
    hass.states.async_set("sensor.wallbox_status_description", "Paused")
    turn_off = async_mock_service(hass, "switch", "turn_off")

    await controller.async_stop()

    assert turn_off == []
    await controller.async_shutdown()


async def test_an_inverted_switch_starts_by_turning_off(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "v2c")
    hass.states.async_set("switch.v2c_paused", "on")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    turn_on = async_mock_service(hass, "switch", "turn_on")

    assert controller.charging is False
    await controller.async_start()
    assert [call.data["entity_id"] for call in turn_off] == ["switch.v2c_paused"]

    hass.states.async_set("switch.v2c_paused", "off")
    assert controller.charging is True
    await controller.async_stop()
    assert [call.data["entity_id"] for call in turn_on] == ["switch.v2c_paused"]
    await controller.async_shutdown()


async def test_a_button_pair_is_started_and_always_stopped(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "lektrico")
    hass.states.async_set("sensor.lektrico_state", "available")
    presses = async_mock_service(hass, "button", "press")

    await controller.async_start()
    await controller.async_stop()

    assert [call.data["entity_id"] for call in presses] == [
        "button.lektrico_charge_start",
        "button.lektrico_charge_stop",
    ]
    await controller.async_shutdown()


async def test_a_session_start_writes_the_current_before_the_start(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "wallbox")
    hass.states.async_set("switch.wallbox_pause_resume", "off")
    hass.states.async_set("sensor.wallbox_status_description", "Paused")
    order: list[str] = []
    _record(hass, order, "number", "set_value")
    _record(hass, order, "switch", "turn_on")

    await controller.async_start(10)

    assert order == ["number.set_value", "switch.turn_on"]
    assert controller.requested_current_a == 10
    await controller.async_shutdown()


async def test_peblar_gets_its_current_before_it_is_switched_on(hass: HomeAssistant) -> None:
    """While paused a number write is only stored by the integration, so it is free and the charge
    never starts at the stale limit of the last session."""
    controller = await _controller(hass, "peblar")
    hass.states.async_set("switch.peblar_charge", "off")
    hass.states.async_set("sensor.peblar_cp_state", "no_ev_connected")
    order: list[str] = []

    async def turn_on(call: ServiceCall) -> None:
        order.append("switch.turn_on")
        hass.states.async_set("switch.peblar_charge", "on")

    hass.services.async_register("switch", "turn_on", turn_on)
    _record(hass, order, "number", "set_value")

    await controller.async_start(10)

    assert order == ["number.set_value", "switch.turn_on"]
    await controller.async_shutdown()


async def test_alfen_modbus_is_started_first_because_its_current_would_restart_a_stopped_charge(
    hass: HomeAssistant,
) -> None:
    controller = await _controller(hass, "alfen_modbus")
    hass.states.async_set("switch.alfen_modbus_charger_enabled", "off")
    hass.states.async_set("sensor.alfen_modbus_mode_3_state", "B1")
    order: list[str] = []

    async def turn_on(call: ServiceCall) -> None:
        order.append("switch.turn_on")
        hass.states.async_set("switch.alfen_modbus_charger_enabled", "on")

    hass.services.async_register("switch", "turn_on", turn_on)
    _record(hass, order, "number", "set_value")

    await controller.async_start(10)

    assert order == ["switch.turn_on", "number.set_value"]
    await controller.async_shutdown()


async def test_without_the_opt_in_a_start_records_the_current_and_writes_none(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "wallbox", current_control="")
    hass.states.async_set("switch.wallbox_pause_resume", "off")
    number = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_on")

    await controller.async_start(10)

    assert number == [] and controller.requested_current_a == 10
    assert controller.is_commandable is False
    await controller.async_shutdown()


async def test_a_charger_with_no_current_path_is_not_commandable(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "myenergi")

    assert controller.is_commandable is False
    assert controller.adapter.capabilities.set_current is False
    await controller.async_shutdown()


async def test_the_progress_check_reads_a_non_ocpp_chargers_status_and_current(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "nrgkick")
    hass.states.async_set("sensor.nrgkick_status", "charging")

    facts = controller.charge_progress_facts()
    assert facts.connector_status == "Charging"
    assert facts.current_import_a == pytest.approx(12.1)

    for phase in (1, 2, 3):
        hass.states.async_set(f"sensor.nrgkick_l{phase}_current", "0.0", {"unit_of_measurement": "A"})
    assert controller.charge_progress_facts().current_import_a == 0.0
    await controller.async_shutdown()


async def test_easee_is_told_its_limit_again_when_a_car_is_plugged_in(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "easee")
    enable_easee_limit_sensor(hass, "0")
    hass.states.async_set("sensor.easee_status", "disconnected")
    limits = async_mock_service(hass, "easee", "set_charger_dynamic_limit")
    async_mock_service(hass, "easee", "action_command")
    await controller.async_set_requested_current(12)
    await hass.async_block_till_done()
    assert limits == []

    hass.states.async_set("sensor.easee_status", "awaiting_start")
    await hass.async_block_till_done()

    assert [call.data["current"] for call in limits] == [11, 12]
    await controller.async_shutdown()


# --------------------------------------------------------------- the regulator's one write


async def test_a_regulated_write_goes_out_when_the_policy_allows(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "wallbox", clock=Clock())
    number = async_mock_service(hass, "number", "set_value")

    result = await controller.async_apply_regulated_current(10, must_lower=False)

    assert (result.outcome, result.written) == (REGULATED_WROTE, True)
    assert [call.data["value"] for call in number] == [10]
    await controller.async_shutdown()


async def test_a_refused_optional_reduction_holds_and_does_not_stop_the_charge(hass: HomeAssistant) -> None:
    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    number = async_mock_service(hass, "number", "set_value")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    await controller.async_apply_regulated_current(14, must_lower=False)
    clock.advance(20)

    result = await controller.async_apply_regulated_current(10, must_lower=False)

    assert (result.outcome, result.code, result.written) == (REGULATED_HELD, ASSIGN_RATE_LIMITED, False)
    assert len(number) == 1 and turn_off == []
    await controller.async_shutdown()


async def test_a_reduction_the_fuse_needs_that_cannot_be_written_in_time_stops_the_charge(
    hass: HomeAssistant,
) -> None:
    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    number = async_mock_service(hass, "number", "set_value")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    await controller.async_apply_regulated_current(14, must_lower=False)
    hass.states.async_set("number.wallbox_maximum_charging_current", "14", {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1})
    clock.advance(20)

    result = await controller.async_apply_regulated_current(10, must_lower=True)

    assert (result.outcome, result.code, result.written) == (REGULATED_STOPPED, "safety_stop", False)
    assert len(number) == 1  # nothing was written faster than the policy
    assert [call.data["entity_id"] for call in turn_off] == ["switch.wallbox_pause_resume"]
    await controller.async_shutdown()


async def test_a_refused_write_that_is_not_below_what_the_charger_has_does_not_stop_it(
    hass: HomeAssistant,
) -> None:
    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    async_mock_service(hass, "number", "set_value")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    await controller.async_apply_regulated_current(10, must_lower=False)
    hass.states.async_set("number.wallbox_maximum_charging_current", "10", {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1})
    clock.advance(20)

    result = await controller.async_apply_regulated_current(12, must_lower=True)

    assert result.outcome == REGULATED_HELD and turn_off == []
    await controller.async_shutdown()


async def test_a_refused_lowering_stops_when_the_charger_cannot_say_what_it_carries(hass: HomeAssistant) -> None:
    """SpotNav last wrote 10 A; the charger has gone back to 16 A on its own (a reboot) and its number is unavailable.
    What SpotNav last wrote is not what the charger carries: a refused lowering to 12 A must stop the charge."""
    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    async_mock_service(hass, "number", "set_value")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    await controller.async_apply_regulated_current(10, must_lower=False)
    hass.states.async_set("number.wallbox_maximum_charging_current", "unavailable", {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1})
    clock.advance(20)

    result = await controller.async_apply_regulated_current(12, must_lower=True)

    assert (result.outcome, result.code) == (REGULATED_STOPPED, "safety_stop")
    assert [call.data["entity_id"] for call in turn_off] == ["switch.wallbox_pause_resume"]
    await controller.async_shutdown()


async def test_a_refused_lowering_is_not_held_on_the_request_on_record(hass: HomeAssistant) -> None:
    """After a restart nothing is written yet and the request on record is 10 A; the charger runs on its own setting
    with its number unavailable. The request is what SpotNav asked for, not what the charger carries: stopped."""
    controller = await _controller(hass, "wallbox", clock=Clock())
    turn_off = async_mock_service(hass, "switch", "turn_off")
    controller._requested_current_a = 10  # noqa: SLF001 - the request restored from the record
    hass.states.async_set("number.wallbox_maximum_charging_current", "unavailable", {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1})

    result = await controller.async_apply_regulated_current(12, must_lower=True)

    assert (result.outcome, result.code) == (REGULATED_STOPPED, "safety_stop")
    assert len(turn_off) == 1
    await controller.async_shutdown()


async def test_a_refused_lowering_counts_the_last_write_the_charger_has_not_reported_yet(hass: HomeAssistant) -> None:
    """The charger's number still reports 10 A while SpotNav's accepted write of 14 A is on its way: a refused
    lowering to 12 A is below what the charger may carry, so it stops."""
    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    async_mock_service(hass, "number", "set_value")
    turn_off = async_mock_service(hass, "switch", "turn_off")
    await controller.async_apply_regulated_current(14, must_lower=False)
    hass.states.async_set("number.wallbox_maximum_charging_current", "10", {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1})
    clock.advance(20)

    result = await controller.async_apply_regulated_current(12, must_lower=True)

    assert (result.outcome, result.code) == (REGULATED_STOPPED, "safety_stop")
    assert len(turn_off) == 1
    await controller.async_shutdown()


async def test_a_pause_below_the_floor_stops_the_charge_instead_of_writing_zero(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "peblar")
    number = async_mock_service(hass, "number", "set_value")
    turn_off = async_mock_service(hass, "switch", "turn_off")

    result = await controller.async_apply_regulated_current(0, must_lower=False)

    assert (result.outcome, result.code) == (REGULATED_STOPPED, "pause")
    assert number == [] and len(turn_off) == 1
    await controller.async_shutdown()


async def test_a_flash_setting_is_never_written_by_the_regulator_and_the_fuse_stops_it(
    hass: HomeAssistant,
) -> None:
    ids = register_shape(hass, SHAPES["alfen_wallbox"])
    found = detect_charger(hass, ids["device_id"])
    hass.states.async_set("switch.alfen_enable", "on")
    found.charge_control = "switch.alfen_enable"
    found.control_path = {"kind": "switch", "entity_id": "switch.alfen_enable", "inverted": False}
    controller = ChargingController(hass, "alfen", detected_config(found))
    await controller.async_initialize()
    number = async_mock_service(hass, "number", "set_value")
    turn_off = async_mock_service(hass, "switch", "turn_off")

    assert controller.is_commandable is True
    assert controller.adapter.capabilities.regulated_current is False

    held = await controller.async_apply_regulated_current(12, must_lower=False)
    assert (held.outcome, held.code) == (REGULATED_HELD, ASSIGN_FLASH_GUARD)

    stopped = await controller.async_apply_regulated_current(10, must_lower=True)
    assert (stopped.outcome, stopped.code) == (REGULATED_STOPPED, "safety_stop")
    assert number == [] and len(turn_off) == 1
    await controller.async_shutdown()


async def test_a_failing_stop_is_reported_and_does_not_raise(hass: HomeAssistant) -> None:
    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    async_mock_service(hass, "number", "set_value")

    async def boom(call: ServiceCall) -> None:
        raise RuntimeError("cloud down")

    hass.services.async_register("switch", "turn_off", boom)
    await controller.async_apply_regulated_current(14, must_lower=False)
    clock.advance(1)

    result = await controller.async_apply_regulated_current(10, must_lower=True)

    assert (result.outcome, result.code) == (REGULATED_HELD, "stop_failed")
    await controller.async_shutdown()


# ------------------------------------------------------------------------------- the restore


async def test_the_restore_writes_a_lowered_current_back_and_confirms_it(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "wallbox", clock=Clock())
    await controller.async_set_requested_current(16)
    hass.states.async_set("number.wallbox_maximum_charging_current", "10", {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1})

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(
            call.data["entity_id"], str(call.data["value"]), {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1}
        )

    hass.services.async_register("number", "set_value", set_value)

    restore = await controller.async_restore_current(lowered_by_balancing=True)

    assert (restore.outcome, restore.from_a, restore.to_a) == (RESTORE_RESTORED, 10, 16)
    again = await controller.async_restore_current(lowered_by_balancing=True)
    assert again.outcome == RESTORE_NOT_NEEDED
    await controller.async_shutdown()


async def test_a_restore_the_policy_refuses_is_reported_as_failed_with_its_code(hass: HomeAssistant) -> None:
    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    async_mock_service(hass, "number", "set_value")
    await controller.async_set_requested_current(16)
    await controller.async_apply_regulated_current(10, must_lower=False)
    hass.states.async_set("number.wallbox_maximum_charging_current", "10", {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1})
    clock.advance(5)

    restore = await controller.async_restore_current(lowered_by_balancing=True)

    assert (restore.outcome, restore.code) == (RESTORE_FAILED, ASSIGN_RATE_LIMITED)
    await controller.async_shutdown()


async def _easee_commands(hass: HomeAssistant) -> list[str]:
    calls: list[str] = []

    async def handler(call: ServiceCall) -> None:
        calls.append(call.data["action_command"])

    hass.services.async_register("easee", "action_command", handler)
    return calls


@pytest.mark.parametrize("status", ["awaiting_start", "ready_to_charge"])
async def test_a_manual_start_on_easee_sends_resume_whatever_the_idle_status(
    hass: HomeAssistant, status: str
) -> None:
    """Manual Start -> `ChargingController.async_start(manual=True)` -> adapter -> `EaseeCommandPath`.

    Neither idle status is `charging`, a held status or an enabled switch (Easee reports none), so the
    controller does not skip the command, and the charge control being a sensor changes nothing: the
    Easee path calls its own service by device id and never looks at an entity's availability.
    """
    controller = await _controller(hass, "easee")
    hass.states.async_set("sensor.easee_status", status, {"config_authorizationRequired": False})
    commands = await _easee_commands(hass)

    assert controller.charging is False and controller.held_by_charger is False

    assert await controller.async_start(manual=True) is True

    # `awaiting_start` without a pause of ours may be a charger an earlier version deauthorized,
    # so the start authorizes first; `ready_to_charge` is authorized already.
    assert commands == (["start", "resume"] if status == "awaiting_start" else ["resume"])
    await controller.async_shutdown()


async def test_a_manual_start_on_easee_still_resumes_with_a_pause_flag_left_set_and_a_low_current(
    hass: HomeAssistant,
) -> None:
    controller = await _controller(hass, "easee")
    hass.states.async_set("sensor.easee_status", "awaiting_start", {"config_authorizationRequired": False})
    commands = await _easee_commands(hass)
    async_mock_service(hass, "easee", "set_charger_dynamic_limit")
    await controller.async_stop()
    assert commands == ["pause"] and controller.adapter.path.paused is True
    commands.clear()

    assert await controller.async_start(6, manual=True) is True

    assert commands == ["resume"]
    assert controller.adapter.path.paused is False
    await controller.async_shutdown()


async def test_a_manual_start_on_easee_authorizes_first_when_authorization_is_owed(hass: HomeAssistant) -> None:
    controller = await _controller(hass, "easee")
    hass.states.async_set("sensor.easee_status", "awaiting_start", {"config_authorizationRequired": True})
    commands = await _easee_commands(hass)

    assert await controller.async_start(manual=True) is True

    assert commands == ["start", "resume"]
    await controller.async_shutdown()


# --------------------------------------------------------------- the battery probe's two doors


def _reads_stopped(hass: HomeAssistant) -> None:
    """The wallbox says it is not charging (the mocked services change no state)."""
    hass.states.async_set("switch.wallbox_pause_resume", "off")
    hass.states.async_set("sensor.wallbox_status_description", "Paused")


async def test_only_the_regulators_pause_marks_a_charge_as_paused_by_balancing(
    hass: HomeAssistant,
) -> None:
    controller = await _controller(hass, "wallbox", clock=Clock())
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_off")
    assert controller.paused_by_balancing is False

    await controller.async_apply_regulated_current(0, must_lower=False)
    _reads_stopped(hass)
    assert controller.paused_by_balancing is True

    # A person's Stop, or any other stop, is not the regulator's pause.
    await controller.async_stop()
    assert controller.paused_by_balancing is False
    await controller.async_shutdown()


async def test_a_safety_stop_is_not_a_pause_to_resume(hass: HomeAssistant) -> None:
    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_off")
    await controller.async_apply_regulated_current(14, must_lower=False)
    hass.states.async_set("number.wallbox_maximum_charging_current", "14", {"unit_of_measurement": "A", "min": 6, "max": 32, "step": 1})
    clock.advance(20)

    result = await controller.async_apply_regulated_current(10, must_lower=True)

    assert result.code == "safety_stop"
    assert controller.paused_by_balancing is False
    await controller.async_shutdown()


async def test_the_probe_start_resumes_a_paused_charge_at_the_minimum_and_keeps_the_request(
    hass: HomeAssistant,
) -> None:
    controller = await _controller(hass, "wallbox", clock=Clock())
    number = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_off")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    await controller.async_set_requested_current(16)
    await controller.async_apply_regulated_current(0, must_lower=False)
    _reads_stopped(hass)
    assert controller.paused_by_balancing is True
    number.clear()

    assert await controller.async_battery_probe_start(6) is True

    assert len(turn_on) == 1
    assert [call.data["value"] for call in number] == [6]
    assert controller.requested_current_a == 16  # the plan's current is still what the car climbs to
    assert controller.paused_by_balancing is False
    await controller.async_shutdown()


async def test_the_probe_start_never_restarts_a_charge_that_was_not_paused_by_balancing(
    hass: HomeAssistant,
) -> None:
    controller = await _controller(hass, "wallbox", clock=Clock())
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_off")
    turn_on = async_mock_service(hass, "switch", "turn_on")
    await controller.async_set_requested_current(16)
    await controller.async_apply_regulated_current(0, must_lower=False)
    await controller.async_stop()  # a person stopped it after the pause

    assert await controller.async_battery_probe_start(6) is False
    assert turn_on == []
    await controller.async_shutdown()


async def test_the_regulators_write_does_not_wait_for_the_operation_lock(hass: HomeAssistant) -> None:
    """R1: a Start or Stop on its way (holding the operation lock) never delays the regulator's write."""
    import asyncio

    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    number = async_mock_service(hass, "number", "set_value")
    release = asyncio.Event()

    async def slow_command() -> None:
        async with controller._lock:  # noqa: SLF001
            await release.wait()

    holder = hass.async_create_task(slow_command())
    await asyncio.sleep(0)
    write = hass.async_create_task(controller.async_apply_regulated_current(10, must_lower=True))
    for _ in range(10):
        await asyncio.sleep(0)
    assert write.done() and len(number) == 1, "the write waited for the command's lock"
    release.set()
    await holder
    await controller.async_shutdown()


async def test_a_stop_that_begins_while_the_regulators_write_waits_is_not_lifted(hass: HomeAssistant) -> None:
    """R1: the write waits for the charger's write lock (a Start's write); a stop begins meanwhile. Right
    before the send the state is read again: nothing is sent and the write is held as a stop on its way."""
    import asyncio

    from custom_components.spotnav.execution.controller import REGULATED_STOPPING

    clock = Clock()
    controller = await _controller(hass, "wallbox", clock=clock)
    number = async_mock_service(hass, "number", "set_value")

    async with controller._assign_lock:  # noqa: SLF001 - a Start's write on its way
        write = hass.async_create_task(controller.async_apply_regulated_current(10, must_lower=True))
        for _ in range(5):
            await asyncio.sleep(0)
        controller._stop_in_flight = True  # noqa: SLF001 - a stop leaves now
    result = await write
    controller._stop_in_flight = False  # noqa: SLF001
    assert (result.outcome, result.code) == (REGULATED_HELD, REGULATED_STOPPING)
    assert number == []
    await controller.async_shutdown()


async def test_a_pause_asked_for_by_several_passes_at_once_is_logged_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Several passes of the regulator (and a failed battery probe's own stop) can each ask for the same pause
    before the charger is seen off: the field log of 14 October had the line two or three times per pause. A pause
    is load balancing at work, said once and not as a warning; a safety stop stays a warning."""
    import asyncio
    import logging

    controller = await _controller(hass, "wallbox", clock=Clock())
    async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "switch", "turn_off")
    caplog.set_level(logging.DEBUG, logger="custom_components.spotnav.execution.controller")

    results = await asyncio.gather(
        *(controller.async_apply_regulated_current(0, must_lower=True) for _ in range(3))
    )

    assert {(result.outcome, result.code) for result in results} == {(REGULATED_STOPPED, "pause")}
    said = [record for record in caplog.records if "pausing the charge" in record.getMessage()]
    assert len(said) == 1 and said[0].levelno == logging.INFO
    assert not [record for record in caplog.records if "cannot be lowered in time" in record.getMessage()]
    assert len([r for r in caplog.records if "already holds the charge paused" in r.getMessage()]) == 2
    await controller.async_shutdown()


@pytest.mark.parametrize("outcome", [ASSIGN_READ_FAILED, ASSIGN_NO_TARGET, ASSIGN_TARGET_UNAVAILABLE])
async def test_a_refused_lowering_that_already_says_the_charger_cannot_be_read_stops_without_another_read(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """The write's own answer says the charger cannot be read now: a stop at once, not one more read first (on OCPP a
    service call that may wait for the charge point's own timeout during the overload)."""
    controller = await _controller(hass, "wallbox", clock=Clock())
    turn_off = async_mock_service(hass, "switch", "turn_off")
    reads: list[int] = []

    async def refused(amps, *, reason, verify=False):
        return outcome

    async def present():
        reads.append(1)
        return 6.0  # would hold: the proposal is above it

    monkeypatch.setattr(controller, "_async_assign_current_outcome", refused)
    monkeypatch.setattr(controller.adapter.current, "async_present_a", present)

    result = await controller.async_apply_regulated_current(12, must_lower=True)

    assert (result.outcome, result.code) == (REGULATED_STOPPED, "safety_stop") and reads == []
    assert len(turn_off) == 1
    await controller.async_shutdown()


async def test_a_refused_lowering_whose_present_read_does_not_answer_in_time_stops(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await _controller(hass, "wallbox", clock=Clock())
    turn_off = async_mock_service(hass, "switch", "turn_off")
    controller_patch.patch(monkeypatch, "PRESENT_READ_TIMEOUT_S", 0.01)
    never = asyncio.Event()

    async def refused(amps, *, reason, verify=False):
        return ASSIGN_RATE_LIMITED

    async def present():
        await never.wait()
        return 6.0

    monkeypatch.setattr(controller, "_async_assign_current_outcome", refused)
    monkeypatch.setattr(controller.adapter.current, "async_present_a", present)

    result = await asyncio.wait_for(controller.async_apply_regulated_current(12, must_lower=True), 2.0)

    assert (result.outcome, result.code) == (REGULATED_STOPPED, "safety_stop")
    assert len(turn_off) == 1
    await controller.async_shutdown()
