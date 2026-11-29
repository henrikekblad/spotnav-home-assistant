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
