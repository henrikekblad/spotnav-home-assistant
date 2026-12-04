"""A start capped by the site whose current write does not take.

The site allows a start 8 A and the charger carries 16 A from before. The 8 A is refused by the charger's write
interval, the call fails, or the number is unavailable: the start went out all the same, on the 16 A, with 8 A of the
site's margin reserved for it. Now such a start is held back as a start with no room is, unless what the charger
carries is known to fit what the site allows, and load balancing's resume asks again.

The real charging controller and adapters; Home Assistant's states and services are the fakes.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from pytest_homeassistant_custom_component.common import async_mock_service

from .test_charger_controller_paths import _controller
from .test_lb_start_credit import _halo

PLATFORMS = {
    # platform: (the number, its switch, its status, the status when stopped)
    "wallbox": ("number.wallbox_maximum_charging_current", "switch.wallbox_pause_resume",
                "sensor.wallbox_status_description", "Paused"),
    "zaptec": ("number.zaptec_available_current", "switch.zaptec_charger_operation_mode",
               "sensor.zaptec_charger_operation_mode", "connected_requesting"),
    "peblar": ("number.peblar_charge_current_limit", "switch.peblar_charge", "sensor.peblar_cp_state", "no_ev_connected"),
}
FAULTS = ["written_just_before", "write_fails", "number_unavailable"]


class _Charger:
    """One charger of a platform, off, carrying `carries` A; `fault` is what its next current write meets."""

    def __init__(self, hass: HomeAssistant, platform: str) -> None:
        self.hass = hass
        self.number, self.switch, self.status, self.stopped = PLATFORMS[platform]
        self.fail = False
        self.sent: list[float] = []
        self.reserved: list[float | None] = []

    async def setup(self, platform: str, freezer: Any, *, fault: str | None, cap: float | None, carries: int = 16) -> Any:
        hass = self.hass
        self.controller = controller = await _controller(hass, platform)
        self.attributes = attributes = dict(hass.states.get(self.number).attributes)

        async def set_value(call: ServiceCall) -> None:
            self.sent.append(call.data["value"])
            if self.fail:
                raise TimeoutError
            hass.states.async_set(self.number, str(call.data["value"]), attributes)

        hass.services.async_register("number", "set_value", set_value)
        hass.states.async_set(self.number, "10", attributes)
        if fault == "written_just_before":
            # The regulator's own raise, seconds before: the charger takes no write again for its interval.
            assert (await controller.async_apply_regulated_current(carries, must_lower=False)).written
            self.sent.clear()
        else:
            hass.states.async_set(self.number, str(carries), attributes)
        hass.states.async_set(self.switch, "off")
        hass.states.async_set(self.status, self.stopped)
        await hass.async_block_till_done()
        self.starts = async_mock_service(hass, "switch", "turn_on")
        if cap is not None:
            controller.set_start_cap(lambda: cap, reserve=self.reserved.append)
        freezer.tick(timedelta(seconds=5))
        self.fail = fault == "write_fails"
        if fault == "number_unavailable":
            hass.states.async_set(self.number, "unavailable", attributes)
        return controller

    def carried(self) -> float:
        state = self.hass.states.get(self.number).state
        return float(state) if state != "unavailable" else float("nan")


@pytest.mark.parametrize("platform", list(PLATFORMS))
@pytest.mark.parametrize("fault", FAULTS)
async def test_a_capped_start_whose_current_did_not_take_is_held_back_and_goes_out_once_it_does(
    hass: HomeAssistant, freezer: Any, platform: str, fault: str
) -> None:
    charger = _Charger(hass, platform)
    controller = await charger.setup(platform, freezer, fault=fault, cap=8.0)

    assert await controller.async_start(16, cause="plan_window") is False
    assert charger.starts == [], "started on the 16 A it carries where the site allows 8 A"
    assert charger.reserved == [8, None], "the site's margin is given back"
    assert controller.start_held_by_balancing, "held back as a start with no room is: the regulator's resume asks again"
    assert controller.requested_current_a == 16, "the request stays on record"

    # The fault is over (the interval has passed, the call works, the number is back): the next start goes out at 8 A.
    charger.fail = False
    hass.states.async_set(charger.number, "16", charger.attributes)
    freezer.tick(timedelta(minutes=16))
    assert await controller.async_start(16, cause="plan_window") is True
    assert len(charger.starts) == 1 and charger.carried() == 8.0
    await controller.async_shutdown()


@pytest.mark.parametrize("platform", list(PLATFORMS))
async def test_a_capped_start_whose_current_takes_goes_out_as_before(
    hass: HomeAssistant, freezer: Any, platform: str
) -> None:
    charger = _Charger(hass, platform)
    controller = await charger.setup(platform, freezer, fault=None, cap=8.0)

    assert await controller.async_start(16, cause="plan_window") is True
    assert len(charger.starts) == 1 and charger.sent == [8] and charger.reserved == [8]
    assert not controller.start_held_by_balancing
    await controller.async_shutdown()


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_persons_start_goes_out_where_the_site_has_room_for_what_the_charger_carries(
    hass: HomeAssistant, freezer: Any, fault: str
) -> None:
    """The write of the 12 A asked for does not take, and the charger carries 16 A: the site allows 18 A, so it
    starts. With the number unavailable nothing says what it carries: held back."""
    charger = _Charger(hass, "wallbox")
    controller = await charger.setup("wallbox", freezer, fault=fault, cap=18.0)

    started = await controller.async_start(12, manual=True)

    if fault == "number_unavailable":
        assert started is False and charger.starts == [] and controller.start_held_by_balancing
    else:
        assert started is True and len(charger.starts) == 1
    await controller.async_shutdown()


async def test_a_persons_start_above_what_the_site_allows_is_held_back_too(hass: HomeAssistant, freezer: Any) -> None:
    charger = _Charger(hass, "wallbox")
    controller = await charger.setup("wallbox", freezer, fault="write_fails", cap=8.0)

    assert await controller.async_start(16, manual=True) is False
    assert charger.starts == [] and controller.start_held_by_balancing
    await controller.async_shutdown()


@pytest.mark.parametrize("fault", FAULTS)
async def test_a_start_with_no_site_cap_goes_out_whatever_became_of_its_current(
    hass: HomeAssistant, freezer: Any, fault: str
) -> None:
    """No load balancing governs the charger: the start is not held for a current that could not be written."""
    charger = _Charger(hass, "wallbox")
    controller = await charger.setup("wallbox", freezer, fault=fault, cap=None)

    assert await controller.async_start(16, cause="plan_window") is True
    assert len(charger.starts) == 1
    await controller.async_shutdown()


async def test_a_charge_that_already_runs_is_not_held(hass: HomeAssistant, freezer: Any) -> None:
    """The control is on already: no start goes out, and none is refused; its current is the regulator's to lower."""
    charger = _Charger(hass, "wallbox")
    controller = await charger.setup("wallbox", freezer, fault="write_fails", cap=8.0)
    hass.states.async_set(charger.switch, "on")
    await hass.async_block_till_done()

    assert await controller.async_start(16, cause="plan_window") is True
    assert charger.starts == [] and not controller.start_held_by_balancing
    await controller.async_shutdown()


# -- OCPP, on a real site that allows 8 A (12 A of house on L3, a 20 A fuse)


def _failing(hass: HomeAssistant, service: str) -> None:
    async def handler(call: ServiceCall) -> dict[str, Any]:
        raise TimeoutError

    response = SupportsResponse.ONLY if service == "get_configuration" else SupportsResponse.NONE
    hass.services.async_register("ocpp", service, handler, supports_response=response)


@pytest.mark.parametrize("fault", ["get_configuration", "configure"])
async def test_an_ocpp_start_whose_current_was_not_assigned_is_held_back(
    hass: HomeAssistant, monkeypatch: Any, fault: str
) -> None:
    """The charge point carries 16 A; the slot cannot be read, or the write fails. Not started, held for the resume."""
    halo = await _halo(hass, monkeypatch, f"ocpp_{fault}", l1=1.6, l2=0.9, l3=12.0)
    _failing(hass, fault)

    assert await halo.cc.async_start(16, cause="plan_window") is False
    assert halo.turn_on == [] and halo.written() == []
    assert halo.cc.start_held_by_balancing and halo.cc.paused_by_balancing
    assert halo.controller.start_allowance_a(halo.charger.entry_id) == pytest.approx(8.0), "nothing stays reserved"


async def test_an_ocpp_start_goes_out_when_the_charge_point_carries_no_more_than_the_site_allows(
    hass: HomeAssistant, monkeypatch: Any
) -> None:
    """The write fails, but the slot reads 6 A for the connector: within the 8 A allowed, so the start goes out."""
    halo = await _halo(hass, monkeypatch, "ocpp_fits", l1=1.6, l2=0.9, l3=12.0)

    async def get_configuration(call: ServiceCall) -> dict[str, Any]:
        return {"value": "1.6,2.10"}

    hass.services.async_register("ocpp", "get_configuration", get_configuration, supports_response=SupportsResponse.ONLY)
    _failing(hass, "configure")

    assert await halo.cc.async_start(16, cause="plan_window") is True
    assert len(halo.turn_on) == 1 and not halo.cc.start_held_by_balancing


async def test_an_ocpp_start_whose_current_is_assigned_goes_out_as_before(hass: HomeAssistant, monkeypatch: Any) -> None:
    halo = await _halo(hass, monkeypatch, "ocpp_control", l1=1.6, l2=0.9, l3=12.0)

    assert await halo.cc.async_start(16, cause="plan_window") is True
    assert len(halo.turn_on) == 1 and halo.written() == ["1.8,2.10"]


async def test_a_held_start_is_asked_again_no_more_often_than_a_resume_and_said_once(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The charge point takes no write for a quarter of an hour. Held back, the start is the regulator's to resume:
    it asks twice in ten minutes and then backs off, as for any resume, instead of a write at every pass; the log
    says it once. When the write works again the charge starts."""
    import logging

    from .test_unread_charger_overload import _look

    halo = await _halo(hass, monkeypatch, "backoff", l1=1.6, l2=0.9, l3=12.0)
    attempts: list[ServiceCall] = []
    works = False

    async def configure(call: ServiceCall) -> None:
        attempts.append(call)
        if not works:
            raise TimeoutError
        halo.configure.append(call)

    hass.services.async_register("ocpp", "configure", configure)
    caplog.set_level(logging.DEBUG, logger="custom_components.spotnav.execution.controller.start")
    assert await halo.cc.async_start(16, cause="plan_window") is False
    assert len(attempts) == 1

    for look in range(40):  # ten minutes with room for its minimum
        await _look(hass, freezer, halo, look, form=None, car=0.0, house=12.0)
    assert halo.turn_on == []
    assert len(attempts) <= 3, f"{len(attempts)} writes in ten minutes: asked again at every pass"
    said = [r for r in caplog.records if "its current could not be set" in r.getMessage()]
    assert [r.levelno for r in said].count(logging.INFO) == 1, "said once; a repeat is a debug line"

    works = True
    for look in range(80):  # the back-off ends within a quarter of an hour
        await _look(hass, freezer, halo, look, form=None, car=0.0, house=12.0)
        if halo.turn_on:
            break
    assert len(halo.turn_on) == 1 and halo.written()[-1] in ("1.7,2.10", "1.8,2.10")


async def test_a_held_start_is_said_again_at_the_next_plug_in(
    hass: HomeAssistant, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Said once while it lasts; a new plug-in is another charge, and is told of it anew."""
    import logging

    charger = _Charger(hass, "wallbox")
    controller = await charger.setup("wallbox", freezer, fault="write_fails", cap=8.0)
    caplog.set_level(logging.DEBUG, logger="custom_components.spotnav.execution.controller.start")

    def said() -> int:
        return sum(
            1 for r in caplog.records if r.levelno == logging.INFO and "its current could not be set" in r.getMessage()
        )

    for _ in range(3):
        assert await controller.async_start(16, cause="plan_window") is False
    assert said() == 1
    controller._connection_changed(True, False)  # noqa: SLF001 - the car is unplugged
    controller._connection_changed(False, True)  # noqa: SLF001 - and plugged in again
    assert await controller.async_start(16, cause="plan_window") is False
    assert said() == 2
    await controller.async_shutdown()
