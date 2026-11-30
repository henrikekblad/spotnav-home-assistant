"""What cannot be verified of a grid charge on a plant whose administrator accepted the HA-down risk
(`battery/control/status.Status.safety_cases`), for the safety notices: a hand-back whose writes are not taken (contact
lost) and one given up (SpotNav cannot stop the charge). Never for one write not taken, for another action, or where
the risk was not accepted. Nothing reaches a device."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.battery.control.const import RESTORE_TOLD_TRIES
from custom_components.spotnav.notifications.safety import CASE_BATTERY_CONTACT, CASE_BATTERY_STOP

from .test_battery_control import CHARGE, MODE, _accept_ha_down, _looks, _plant_silent, _site, _started

pytestmark = pytest.mark.usefixtures("offline_relay")


def _charge(_now: Any) -> tuple[str, float, None]:
    return ("grid_charge", 5.0, None)


async def _control(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], *, accept: bool = True) -> Any:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=_charge)
    if accept:
        _accept_ha_down(hass, site)
    return control


def _codes(control: Any) -> list[str]:
    return [case.code for case in control.safety_cases(dt_util.now())]


async def test_a_grid_charge_whose_hand_back_is_not_taken_is_told_as_contact_lost_only_after_a_retry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    control = await _control(hass, monkeypatch, hass_storage)
    executor = control._executor()  # noqa: SLF001
    assert executor is not None and control.options().accept_ha_down
    now = dt_util.now()
    assert _codes(control) == [], "nothing runs"
    executor.state = replace(executor.state, phase="active", action="grid_charge", rate_kw=5.0)
    assert _codes(control) == [], "a charge that runs and is watched"
    # Handed back for lost contact (`stale_data`); its first write not taken once.
    executor.state = replace(executor.state, phase="restoring", reason="stale_data", retries={"charge_limit": (1, now)})
    assert _codes(control) == [], "one write not taken is no case"
    executor.state = replace(executor.state, retries={"charge_limit": (RESTORE_TOLD_TRIES, now)})
    assert _codes(control) == [CASE_BATTERY_CONTACT]
    # Every attempt spent: the executor gives up and blocks.
    executor.state = replace(
        executor.state, phase="blocked", blocked="restore_failed:charge_limit", retries={},
        unrestored=("charge_limit",), entities={"control_mode": MODE, "charge_limit": CHARGE},
    )
    assert _codes(control) == [CASE_BATTERY_STOP]
    # Written again and read back (`executor.BLOCKED_RESTORE_S`), or set by hand: over.
    executor.state = replace(executor.state, phase="idle", blocked=None, unrestored=(), action=None)
    assert _codes(control) == []
    await control.async_stop()


async def test_nothing_is_told_where_the_risk_was_not_accepted_or_the_action_is_no_grid_charge(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=_charge)
    executor = control._executor()  # noqa: SLF001
    assert executor is not None
    now = dt_util.now()
    failing = replace(
        executor.state, phase="restoring", action="grid_charge", reason="stale_data", retries={"charge_limit": (4, now)}
    )
    given_up = replace(failing, phase="blocked", unrestored=("charge_limit",), retries={})
    for state in (failing, given_up):
        executor.state = state
        assert _codes(control) == [], "the charge is capped for the house: the fuse holds without Home Assistant"
    _accept_ha_down(hass, site)
    executor.state = replace(failing, action="hold")
    assert _codes(control) == [], "a hold charges nothing from the grid"
    executor.state = failing
    assert _codes(control) == [CASE_BATTERY_CONTACT]
    _accept_ha_down(hass, site, False)
    assert _codes(control) == [], "taken back: capped for the house again"
    await control.async_stop()


async def test_a_plant_that_goes_silent_in_a_grid_charge_is_told_through_the_executor_s_own_hand_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """The real path: every entity of the plant unavailable and no battery reading, so no write can show. The executor
    rides the silence out (`SILENCE_GRACE_S`), hands back, and its writes to the unavailable entities are not taken:
    told as contact lost after the first retry, as the charge not stopped once it gives up, and over when the plant
    answers and the hand-back reads back."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    _accept_ha_down(hass, site)
    now = await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active" and control.executor.state.action == "grid_charge"
    assert control.safety_cases(now) == []
    back = _plant_silent(hass, monkeypatch, plant)
    seen: list[tuple[int, str]] = []
    for look in range(1, 181):
        now = await _looks(control, now, 1)
        codes = [case.code for case in control.safety_cases(now)]
        if codes and (not seen or seen[-1][1] != codes[0]):
            seen.append((look * 10, codes[0]))
    assert [code for _at, code in seen] == [CASE_BATTERY_CONTACT, CASE_BATTERY_STOP]
    assert 240 <= seen[0][0] <= 420, "after the ride-out and one retry: minutes, never one lost answer"
    assert control.executor.state.phase == "blocked" and control.executor.state.unrestored
    # The plant answers again: the hand-back is written again and read back.
    back()
    for _ in range(120):
        now = await _looks(control, now, 1)
        if not control.safety_cases(now):
            break
    assert control.safety_cases(now) == []
    await control.async_stop()


async def test_a_plant_silent_for_a_minute_and_a_half_in_a_grid_charge_tells_nothing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    _accept_ha_down(hass, site)
    now = await _looks(control, dt_util.now(), 6)
    back = _plant_silent(hass, monkeypatch, plant)
    for look in range(60):
        if look == 9:
            back()
        now = await _looks(control, now, 1)
        assert control.safety_cases(now) == []
    await control.async_stop()
