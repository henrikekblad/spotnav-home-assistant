"""A lowering the fuse needs, on a charger whose limit cannot be read back (an Easee with its limit sensor off, an
OpenEVSE), that the charger never took: Easee's integration logs a refused request and returns as if it had worked.
What SpotNav remembers sending is then no evidence. Once the cloud has had its time it is sent again, and when it is
asked for yet again the charge is stopped."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.execution.chargers.base import LOWERING_REPEAT_FOR_S
from custom_components.spotnav.execution.controller import REGULATED_WROTE
from custom_components.spotnav.site.step_guard import STILL_OVER_S, charger_above_written

from .charger_helpers import enable_easee_limit_sensor
from .test_charger_controller_paths import _controller
from .test_lb_start_credit import _site_a
from .test_writes_through_site import _at_ten


async def _easee(hass: HomeAssistant) -> tuple[Any, list[Any], list[Any]]:
    controller = await _controller(hass, "easee")
    hass.states.async_set("sensor.easee_status", "charging")
    await hass.async_block_till_done()
    limits = async_mock_service(hass, "easee", "set_charger_dynamic_limit")
    return controller, limits, async_mock_service(hass, "easee", "action_command")


def _sent(limits: list[Any]) -> list[int]:
    return [call.data["current"] for call in limits]


async def test_a_lowering_that_never_took_is_sent_again_and_then_the_charge_is_stopped(hass: HomeAssistant, freezer) -> None:
    controller, limits, commands = await _easee(hass)
    await controller.async_apply_regulated_current(9.0, must_lower=True)
    assert _sent(limits) == [9]
    freezer.tick(timedelta(seconds=12))
    again = await controller.async_apply_regulated_current(9.0, must_lower=True)
    assert again.code == "unchanged" and _sent(limits) == [9], "the cloud has its time first"
    freezer.tick(timedelta(seconds=12))
    again = await controller.async_apply_regulated_current(9.0, must_lower=True)
    # One amp lower first, so Easee's own cache cannot skip it.
    assert again.outcome == REGULATED_WROTE and again.code == "assigned" and _sent(limits) == [9, 8, 9]
    assert not commands
    freezer.tick(timedelta(seconds=12))
    await controller.async_apply_regulated_current(9.0, must_lower=True)
    assert not commands, "the second has its time too"
    freezer.tick(timedelta(seconds=12))
    stopped = await controller.async_apply_regulated_current(9.0, must_lower=True)
    assert stopped.outcome != REGULATED_WROTE and commands, "neither took: the charge is stopped"
    await controller.async_shutdown()


async def test_the_site_s_own_overload_ends_in_a_stop_with_the_real_easee_path(hass: HomeAssistant, monkeypatch, freezer) -> None:
    """28 A behind a 20 A fuse, the car at 16 A whatever it is told: the real regulator over Easee's real path."""
    easee, limits, _commands = await _easee(hass)
    halo = await _at_ten(hass, monkeypatch, freezer, "easee_site")
    monkeypatch.setattr(halo.cc.adapter, "current", easee.adapter.current)
    for look in range(12):
        freezer.tick(timedelta(seconds=15))
        halo.advance(15)
        wobble = 0.1 * (look % 2)
        halo.reads(16.0 + wobble)
        _site_a(hass, halo.site, 17.6 + wobble, 16.9 + wobble, 28.0 + wobble)
        for state in hass.states.async_all("sensor"):  # a live meter reports every value again
            hass.states.async_set(state.entity_id, state.state, dict(state.attributes), force_update=True)
        await halo.tick()
        if halo.turn_off:
            break
    assert halo.turn_off, "never stopped"
    assert look <= 5 and len(limits) >= 2, "sent again first, and stopped within a minute and a half"
    await easee.async_shutdown()


async def test_a_limit_the_charger_reports_is_evidence_and_stops_nothing(hass: HomeAssistant, freezer) -> None:
    controller, limits, commands = await _easee(hass)
    enable_easee_limit_sensor(hass, "9")
    await hass.async_block_till_done()
    for _ in range(6):
        answer = await controller.async_apply_regulated_current(9.0, must_lower=True)
        assert answer.code == "unchanged"
        freezer.tick(timedelta(seconds=40))
    assert not limits and not commands
    await controller.async_shutdown()


async def test_only_a_lowering_the_fuse_needs_is_doubted(hass: HomeAssistant, freezer) -> None:
    controller, limits, commands = await _easee(hass)
    for _ in range(6):
        await controller.async_apply_regulated_current(9.0, must_lower=False)
        freezer.tick(timedelta(seconds=40))
    assert _sent(limits) == [9] and not commands
    await controller.async_shutdown()


@pytest.mark.parametrize("between", ["another_current", "a_long_time"])
async def test_a_later_overload_starts_afresh(hass: HomeAssistant, freezer, between: str) -> None:
    controller, limits, commands = await _easee(hass)
    for _ in range(2):
        await controller.async_apply_regulated_current(9.0, must_lower=True)
        freezer.tick(timedelta(seconds=40))
    assert _sent(limits) == [9, 8, 9]
    if between == "another_current":
        await controller.async_apply_regulated_current(12.0, must_lower=False)
        freezer.tick(timedelta(seconds=40))
        await controller.async_apply_regulated_current(9.0, must_lower=True)
    freezer.tick(timedelta(seconds=LOWERING_REPEAT_FOR_S if between == "a_long_time" else 40))
    sent = len(limits)
    await controller.async_apply_regulated_current(9.0, must_lower=True)
    assert len(limits) > sent and not commands, "sent again, not stopped at once"
    await controller.async_shutdown()


async def test_an_openevse_s_remembered_lowering_is_doubted_too(hass: HomeAssistant, freezer) -> None:
    controller = await _controller(hass, "openevse")
    path = controller.adapter.current
    assert path.policy.state_is_not_setpoint
    calls = async_mock_service(hass, "number", "set_value")
    outcomes = []
    stops: list[str] = []

    async def stop(code: str, cause: str | None = None) -> Any:
        stops.append(code)
        return None

    controller._regulated_stop = stop  # type: ignore[method-assign]  # noqa: SLF001
    for _ in range(3):
        outcomes.append(await controller.async_apply_regulated_current(9.0, must_lower=True))
        freezer.tick(timedelta(seconds=40))
    assert len(calls) == 2 and stops == ["safety_stop"], (outcomes, len(calls), stops)
    await controller.async_shutdown()


async def test_a_limit_sensor_that_shows_the_refusal_ends_in_a_stop_too(hass: HomeAssistant, freezer) -> None:
    """The sensor is on and goes on reading 16 A: every send "works", and none is taken."""
    controller, limits, commands = await _easee(hass)
    enable_easee_limit_sensor(hass, "16")
    await hass.async_block_till_done()
    for _look in range(8):
        await controller.async_apply_regulated_current(9.0, must_lower=True)
        if commands:
            break
        freezer.tick(timedelta(seconds=15))
    assert commands and _look <= 5, (_look, _sent(limits))
    await controller.async_shutdown()


async def test_a_car_at_a_steady_current_is_asked_about_again(hass: HomeAssistant, monkeypatch, freezer) -> None:
    """The charger's reading never changes (16.0 A), so it is never reported anew; the site's meter is live."""
    easee, limits, _commands = await _easee(hass)
    halo = await _at_ten(hass, monkeypatch, freezer, "easee_steady")
    monkeypatch.setattr(halo.cc.adapter, "current", easee.adapter.current)
    halo.reads(16.0)
    for look in range(16):
        freezer.tick(timedelta(seconds=15))
        halo.advance(15)
        wobble = 0.1 * (look % 2)
        _site_a(hass, halo.site, 17.6 + wobble, 16.9 + wobble, 28.0 + wobble)
        for state in hass.states.async_all("sensor"):
            if halo.site in state.entity_id:
                hass.states.async_set(state.entity_id, state.state, dict(state.attributes), force_update=True)
        await halo.tick()
        if halo.turn_off:
            break
    assert halo.turn_off, f"never stopped; sent {_sent(limits)}, last {halo.log()[-1].get('reason')} {halo.log()[-1].get('detail')}"
    await easee.async_shutdown()


async def test_a_charger_that_follows_the_second_send_is_left_alone(hass: HomeAssistant, monkeypatch, freezer) -> None:
    easee, limits, commands = await _easee(hass)
    halo = await _at_ten(hass, monkeypatch, freezer, "easee_follows")
    monkeypatch.setattr(halo.cc.adapter, "current", easee.adapter.current)
    for look in range(24):
        freezer.tick(timedelta(seconds=15))
        halo.advance(15)
        amps = 16.0 if len(limits) < 2 else float(_sent(limits)[-1])
        wobble = 0.1 * (look % 2)
        halo.reads(amps + wobble)
        _site_a(hass, halo.site, 1.6 + amps + wobble, 0.9 + amps + wobble, 12.0 + amps + wobble)
        for state in hass.states.async_all("sensor"):
            hass.states.async_set(state.entity_id, state.state, dict(state.attributes), force_update=True)
        await halo.tick()
    assert len(limits) >= 2 and not halo.turn_off and not commands, _sent(limits)
    await easee.async_shutdown()


@pytest.mark.parametrize("late_s", [15, 45, 60])
async def test_a_charger_that_followed_at_once_but_shows_it_late_is_not_stopped(
    hass: HomeAssistant, monkeypatch, freezer, late_s: int
) -> None:
    """The site's meter shows the lowering; only the charger's own reading is late. The overload is over."""
    easee, limits, commands = await _easee(hass)
    halo = await _at_ten(hass, monkeypatch, freezer, f"easee_late_{late_s}")
    monkeypatch.setattr(halo.cc.adapter, "current", easee.adapter.current)
    since = 0
    for look in range(12):
        freezer.tick(timedelta(seconds=15))
        halo.advance(15)
        amps = float(_sent(limits)[-1]) if limits else 16.0
        since = since + 15 if limits else 0
        wobble = 0.1 * (look % 2)
        if not limits or since > late_s:
            halo.reads(amps + wobble)
        _site_a(hass, halo.site, 1.6 + amps + wobble, 0.9 + amps + wobble, 11.0 + amps + wobble)
        for state in hass.states.async_all("sensor"):
            if halo.site in state.entity_id:
                hass.states.async_set(state.entity_id, state.state, dict(state.attributes), force_update=True)
        await halo.tick()
    assert limits and not halo.turn_off and not commands, _sent(limits)
    await easee.async_shutdown()


async def test_an_older_reading_counts_only_while_the_site_still_shows_the_overload() -> None:
    def above(site_read_at: float | None) -> float | None:
        return charger_above_written(
            written_a=8.0, measured_a=16.0, charger_read_at=95.0, written_at=100.0, site_read_at=site_read_at
        )

    assert above(None) is None and above(100.0 + STILL_OVER_S - 1) is None
    assert above(100.0 + STILL_OVER_S) == 16.0


async def test_a_new_charge_or_another_value_is_not_judged_by_an_old_wait(hass: HomeAssistant, freezer) -> None:
    """9 A was refused and the charge stopped. With the limit sensor on 16, the next start's 16 A is already there and
    sends nothing: the old refusal must not stop the new charge, at 12 A nor at 9 A."""
    controller, limits, commands = await _easee(hass)
    enable_easee_limit_sensor(hass, "16")
    await hass.async_block_till_done()
    for _look in range(8):
        await controller.async_apply_regulated_current(9.0, must_lower=True)
        if commands:
            break
        freezer.tick(timedelta(seconds=15))
    assert commands
    path = controller.adapter.current
    assert path.lowering_doubt(12) == "trust", "a value never sent is a new lowering"
    path.new_charge()
    sent = len(limits)
    freezer.tick(timedelta(seconds=60))
    assert path.lowering_doubt(9) == "again" and len(limits) == sent, "sent again, not stopped at once"
    await controller.async_shutdown()


async def test_a_session_start_begins_a_new_wait_whatever_it_sends(hass: HomeAssistant, freezer) -> None:
    controller, _limits, _commands = await _easee(hass)
    path = controller.adapter.current
    path._sent_at, path._sent_again, path._sent_amps = path._now(), True, 9  # noqa: SLF001
    enable_easee_limit_sensor(hass, "16")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=60))
    assert path.lowering_doubt(9) == "refused"
    outcome = await controller._async_assign_current_outcome(16)  # noqa: SLF001
    assert outcome == "unchanged" and path.lowering_doubt(9) != "refused"
    await controller.async_shutdown()


@pytest.mark.parametrize("shows", ["16", "9"])
async def test_a_number_that_shows_whether_it_was_taken(hass: HomeAssistant, freezer, shows: str) -> None:
    """An ordinary number: one that goes on showing 16 A is sent to again and then stopped; one that shows 9 A is in
    effect."""
    controller = await _controller(hass, "wallbox")
    path = controller.adapter.current
    assert not path.policy.state_is_not_setpoint
    state = hass.states.get(path.entity_id)
    assert state is not None
    calls = async_mock_service(hass, "number", "set_value")
    stops: list[str] = []

    async def stop(code: str, cause: str | None = None) -> Any:
        stops.append(code)
        return None

    controller._regulated_stop = stop  # type: ignore[method-assign]  # noqa: SLF001
    hass.states.async_set(path.entity_id, "16", dict(state.attributes))
    for look in range(5):
        await controller.async_apply_regulated_current(9.0, must_lower=True)
        if look == 0:
            hass.states.async_set(path.entity_id, shows, dict(state.attributes))
        if stops:
            break
        # Past its 90 s between writes: a lowering inside it is refused, which already stops the charge.
        freezer.tick(timedelta(seconds=100))
    assert (len(calls), stops) == ((2, ["safety_stop"]) if shows == "16" else (1, []))
    await controller.async_shutdown()


async def test_a_lowering_that_cannot_be_sent_again_stops_the_charge(hass: HomeAssistant, freezer, monkeypatch) -> None:
    """What was last sent is the same value, so it must not pass for what the charger carries."""
    controller, limits, commands = await _easee(hass)
    await controller.async_apply_regulated_current(9.0, must_lower=True)
    freezer.tick(timedelta(seconds=40))

    async def fails(device_id: str, amps: int) -> bool:
        return False

    monkeypatch.setattr(controller.adapter.current, "_send", fails)
    answer = await controller.async_apply_regulated_current(9.0, must_lower=True)
    assert answer.outcome != REGULATED_WROTE and commands and _sent(limits) == [9]
    await controller.async_shutdown()


@pytest.mark.parametrize("reason", ["solar", "setting"])
async def test_the_same_value_sent_for_another_reason_does_not_start_the_wait_again(
    hass: HomeAssistant, freezer, reason: str
) -> None:
    """The sun's or a setting's write, held to the same 9 A, between two lowerings the charger refuses unseen."""
    controller, limits, commands = await _easee(hass)
    enable_easee_limit_sensor(hass, "16")
    await hass.async_block_till_done()
    for _look in range(8):
        await controller.async_apply_regulated_current(9.0, must_lower=True)
        if commands:
            break
        freezer.tick(timedelta(seconds=11))
        await controller._async_assign_current_outcome(9, reason=reason)  # noqa: SLF001
        freezer.tick(timedelta(seconds=11))
    assert commands, _sent(limits)
    await controller.async_shutdown()
