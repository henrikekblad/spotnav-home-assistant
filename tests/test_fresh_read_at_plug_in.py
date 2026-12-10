"""A fresh read of the car at a plug-in (issue #14, `vehicle_wake.async_fresh_read`, `VehicleIdentifier._read_afresh`).

Seen on a zappi with two cars on the Tesla Custom Integration (`tesla_custom`), which polls every 660 s and answers
`homeassistant.update_entity` from what it has inside that interval. The plug was out for four minutes, so the zappi
reported the unplug and the plug-in, and identification began:

| Time     | What happened                                                                             |
|----------|-------------------------------------------------------------------------------------------|
| 12:31:18 | The zappi reports the plug-in; both cars' plug sensors read what they read 7 minutes ago  |
| 12:34:18 | Nothing decisive: the question is sent                                                    |
| 12:34:27 | The arriving car's "Force data update" button is pressed by hand                          |
| 12:34:27 | Its plug sensor goes on 0.3 s later, and that car is decided by `plug_sensor`             |

Now that button is pressed at the plug-in. It wakes a sleeping car, so it goes under the car's "Wake the car for a
reading": a car that opted in is asked; one that did not, only while its asleep sensor reads awake from a change
seen since Home Assistant started. Once per car per plug-in, inside the 30 minutes kept between a car's wakes, and
only at a plug-in the charger itself reported.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.api import dashboard as dashboard_api
from custom_components.spotnav.planning.auto_settings import TargetSocIntent
from custom_components.spotnav.runtime import domain_data
from custom_components.spotnav.vehicles import vehicle_properties, vehicle_wake
from custom_components.spotnav.vehicles.identification import (
    ASK_AFTER_S,
    METHOD_PLUG_SENSOR,
    UNPLUG_DEBOUNCE_S,
)
from custom_components.spotnav.vehicles.vehicle_discovery import vehicle_soc_entity_id
from custom_components.spotnav.vehicles.vehicle_refresh import limiter_for
from custom_components.spotnav.vehicles.vehicle_wake import (
    fresh_read_skip,
    reads_awake,
    RESULT_OK,
    SKIP_BUSY,
    SKIP_NOT_AWAKE,
    SKIP_NOT_REPORTED,
    SKIP_OFF,
    SKIP_SAME_OCCASION,
    SKIP_STALE_AWAKE,
    SKIP_TOO_SOON,
    SKIP_UNSUPPORTED,
    WAKE_MIN_INTERVAL_S,
    WakeTarget,
)

from .test_missed_unplug import MADE_UP, T_SWAP, Zappi
from .world import add_car, vehicle_entity

pytestmark = pytest.mark.usefixtures("offline_relay")

TESLA_CUSTOM = "tesla_custom"


# --------------------------------------------------------------------------------- the decision


def _skip(**changes: Any) -> str | None:
    """A car that did not opt in, awake from a change seen, at a plug-in the charger reported: it may be read."""
    facts: dict[str, Any] = {
        "reported": True,
        "supported": True,
        "opted_in": False,
        "awake": True,
        "awake_seen": True,
        "busy": False,
        "same_occasion": False,
        "since_last_s": None,
    }
    facts.update(changes)
    return fresh_read_skip(**facts)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({}, None),
        # Only at a plug-in the charger itself reported, and only through an integration with a fresh read.
        ({"reported": False}, SKIP_NOT_REPORTED),
        ({"reported": False, "opted_in": True}, SKIP_NOT_REPORTED),
        ({"supported": False}, SKIP_UNSUPPORTED),
        ({"supported": False, "opted_in": True}, SKIP_UNSUPPORTED),
        # A car that did not opt in: only while it reads awake, from a change seen since Home Assistant started.
        ({"awake": False}, SKIP_NOT_AWAKE),
        ({"awake": False, "awake_seen": False}, SKIP_NOT_AWAKE),
        ({"awake_seen": False}, SKIP_STALE_AWAKE),
        # A car that opted in is asked whatever it reads: the read may wake it, as its wakes do.
        ({"opted_in": True, "awake": False}, None),
        ({"opted_in": True, "awake": False, "awake_seen": False}, None),
        ({"opted_in": True, "awake_seen": False}, None),
        # Every car: one at a time, once per plug-in, and never within the wakes' interval of its last wake or read.
        ({"busy": True}, SKIP_BUSY),
        ({"same_occasion": True}, SKIP_SAME_OCCASION),
        ({"since_last_s": 0.0}, SKIP_TOO_SOON),
        ({"since_last_s": WAKE_MIN_INTERVAL_S - 1}, SKIP_TOO_SOON),
        ({"since_last_s": WAKE_MIN_INTERVAL_S}, None),
        ({"opted_in": True, "busy": True}, SKIP_BUSY),
        ({"opted_in": True, "same_occasion": True}, SKIP_SAME_OCCASION),
        ({"opted_in": True, "since_last_s": 600.0}, SKIP_TOO_SOON),
        ({"opted_in": True, "since_last_s": WAKE_MIN_INTERVAL_S + 1}, None),
        # A sleeping car that did not opt in is left alone before anything else is looked at.
        ({"awake": False, "since_last_s": 600.0}, SKIP_NOT_AWAKE),
    ],
)
def test_a_car_is_read_afresh_only_at_a_reported_plug_in_when_it_opted_in_or_is_seen_awake(
    changes: dict[str, Any], reason: str | None
) -> None:
    assert _skip(**changes) == reason


@pytest.mark.parametrize(
    ("asleep", "online", "has_online", "awake"),
    [
        ("off", "on", True, True),
        ("on", "off", True, False),  # asleep
        ("off", "off", True, False),  # out of reach: neither asleep nor online
        ("off", None, True, False),  # its online sensor is disabled: not known
        ("off", "unavailable", True, False),
        ("unavailable", "on", True, False),
        ("unknown", "on", True, False),
        (None, "on", True, False),  # no asleep sensor
        ("on", "on", True, False),
        ("off", None, False, True),  # an integration with an asleep sensor only
        ("on", None, False, False),
        (None, None, False, False),
    ],
)
def test_a_car_reads_awake_only_when_its_asleep_sensor_says_off_and_its_online_sensor_says_on(
    asleep: str | None, online: str | None, has_online: bool, awake: bool
) -> None:
    assert reads_awake(asleep, online, has_online=has_online) is awake


def test_only_the_tesla_custom_integration_has_a_fresh_read() -> None:
    assert set(vehicle_wake.FRESH_READ_METHODS) == {TESLA_CUSTOM}
    method = vehicle_wake.FRESH_READ_METHODS[TESLA_CUSTOM]
    assert (method.button_key, method.asleep_key, method.online_key) == ("force_data_update", "asleep", "online")
    assert vehicle_wake.WAKE_METHODS[TESLA_CUSTOM].button_key == method.button_key, "its wake is the same button"


# --------------------------------------------------------------------------------- two cars on tesla_custom


class TeslaZappi(Zappi):
    """The zappi of `tests/test_missed_unplug.py`, its two cars on the Tesla Custom Integration: each has a plug
    sensor, a battery level, an asleep and an online sensor and a "Force data update" button, named as that
    integration names them (unique id `<vin>_<type>`)."""

    async def start(  # type: ignore[override]
        self,
        *,
        plugged: bool = True,
        identify: str = "automatic",
        integration: str = TESLA_CUSTOM,
        asleep: str = "on",
        online: str = "off",
        third: bool = False,
    ) -> TeslaZappi:
        await super().start(plugged=False, identify=identify)
        hass = self.hass
        if third:
            self.cars["Third"] = add_car(hass, "Third")
            self.plugs["Third"] = vehicle_entity(
                hass, device_id=self.cars["Third"], domain="binary_sensor", object_id="third_plugged_in", state="off",
                attributes={"device_class": "plug"},
            )
        self.rereads = async_mock_service(hass, "homeassistant", "update_entity")
        self.presses: list[str] = []
        self.buttons: dict[str, str] = {}
        self.sleeps: dict[str, str] = {}
        self.onlines: dict[str, str] = {}
        #: What each car would report were it read now: the forced read writes it.
        self.now: dict[str, dict[str, str]] = {}
        self.press_fails = False
        registry = er.async_get(hass)
        for name, car in self.cars.items():
            # The plug sensor the world made belongs to no car integration: this one is `tesla_custom`'s.
            registry.async_remove(self.plugs[name])
            hass.states.async_remove(self.plugs[name])
            self.plugs[name] = self._entity(integration, car, name, "binary_sensor", "charger", "off", device_class="plug")
            # So does its level: the integration a car's level comes from is the one its wake is asked of.
            level = vehicle_soc_entity_id(hass, car)
            assert level is not None
            registry.async_remove(level)
            hass.states.async_remove(level)
            self._entity(
                integration, car, name, "sensor", "battery", "55", device_class="battery", unit_of_measurement="%"
            )
            assert vehicle_soc_entity_id(hass, car) == f"sensor.{name.lower()}_battery"
            self.sleeps[name] = self._entity(integration, car, name, "binary_sensor", "asleep", asleep)
            self.onlines[name] = self._entity(
                integration, car, name, "binary_sensor", "online", online, device_class="connectivity"
            )
            self.buttons[name] = self._entity(integration, car, name, "button", "force_data_update", "unknown")

        async def press(call: ServiceCall) -> None:
            entity_ids = call.data["entity_id"]
            for entity_id in [entity_ids] if isinstance(entity_ids, str) else entity_ids:
                self.presses.append(entity_id)
                if self.press_fails:
                    raise HomeAssistantError("the car did not answer")
                name = next(name for name, button in self.buttons.items() if button == entity_id)
                self.car_reads(name, **{"asleep": "off", "online": "on", **self.now.get(name, {})})

        hass.services.async_register("button", "press", press)
        await hass.async_block_till_done()
        # The identification finds a car's entities within a minute.
        await self.later(61)
        if plugged:
            await self.plug_in("First")
            await self.later(3600)
        return self

    def _entity(
        self, integration: str, car: str, name: str, domain: str, key: str, state: str, **attributes: Any
    ) -> str:
        entry = er.async_get(self.hass).async_get_or_create(
            domain, integration, f"vin{name.lower()}_{key}", device_id=car,
            suggested_object_id=f"{name.lower()}_{key}",
        )
        self.hass.states.async_set(entry.entity_id, state, attributes)
        return entry.entity_id

    def car_reads(self, name: str, *, plug: str | None = None, asleep: str | None = None, online: str | None = None) -> None:
        """What the integration writes for one car at a poll or a forced read."""
        if plug is not None:
            self.hass.states.async_set(self.plugs[name], plug, {"device_class": "plug"})
        if asleep is not None:
            self.hass.states.async_set(self.sleeps[name], asleep)
        if online is not None:
            self.hass.states.async_set(self.onlines[name], online, {"device_class": "connectivity"})

    async def wakes_up(self, name: str) -> None:
        """A poll finds the car awake: its asleep sensor goes off and its online sensor on, as SpotNav watches."""
        self.car_reads(name, asleep="off", online="on")
        await self.hass.async_block_till_done()

    async def opt_in(self, name: str) -> None:
        await vehicle_properties.async_update_vehicle_properties(
            self.hass, domain_data(self.hass).decision_store, self.cars[name], {vehicle_properties.KEY_WAKE: True}
        )

    async def charger_says(self, status: str) -> None:
        """One report of the zappi's plug status, and everything it starts, the fresh reads too."""
        self.status(status)
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def swap(self, *, out_for_s: float = 240.0) -> None:
        """The plug is taken out of the first car and put into the second, and the zappi reports both."""
        await self.charger_says("EV Disconnected")
        await self.later(out_for_s)
        await self.charger_says("EV Connected")

    async def charge_ends(self, name: str, occasion: str = "target:a charge's end") -> str:
        """A charge's end asks the car for its level and the cheap re-read brought nothing fresh: the wake is asked
        (`vehicle_refresh.async_ask_vehicle_update`). Answers its result, or why it was not made."""
        return await vehicle_wake.async_wake_vehicle(self.hass, self.cars[name], occasion)

    def last_read(self, name: str) -> dict[str, Any] | None:
        return vehicle_wake.last_wake(self.hass, self.cars[name])

    def question(self) -> dict[str, Any] | None:
        return self.history()[-1]["question"]


@pytest.fixture
async def zappi(hass: HomeAssistant, freezer: Any) -> TeslaZappi:
    return TeslaZappi(hass, freezer)


# --------------------------------------------------------------------------------- the case as it was seen


async def test_the_car_of_the_issue_is_read_afresh_at_the_plug_in_and_identified_with_no_question(
    zappi: TeslaZappi,
) -> None:
    """Both cars' sensors are seven minutes old at the plug-in. The arriving car was found awake by that poll (it was
    on its way home); the car that left still reads asleep and plugged in."""
    await zappi.start()
    assert zappi.car == zappi.cars["First"] and zappi.presses == []
    await zappi.wakes_up("Second")  # the poll seven minutes before the plug-in
    await zappi.later(180)
    zappi.now["Second"] = {"plug": "on"}
    zappi.now["First"] = {"plug": "off"}
    await zappi.charger_says("EV Disconnected")
    await zappi.later(240)
    # The re-reads' limiter counts on a clock this test does not move: the hour since the last plug-in has passed.
    limiter_for(zappi.hass).last_refresh_s.clear()
    before = len(zappi.rereads)
    await zappi.charger_says("EV Connected")

    assert len(zappi.rereads) > before, "the cheap re-read is asked as before, and brings nothing inside the interval"
    assert zappi.presses == [zappi.buttons["Second"]], "the car that reads asleep is left alone"
    assert zappi.car == zappi.cars["Second"] and zappi.identifier.method == METHOD_PLUG_SENSOR
    entry = zappi.history()[-1]
    assert entry["trigger"] == "plug_in" and entry["vehicle_id"] == zappi.cars["Second"]
    assert entry["plugged_in_at"] == entry["decided_at"], "in the second of the plug-in"
    await zappi.later(ASK_AFTER_S + 60)
    assert zappi.question() is None, "no question is sent"
    assert zappi.presses == [zappi.buttons["Second"]], "once"
    record = zappi.last_read("Second")
    assert record is not None and record["integration"] == TESLA_CUSTOM and record["result"] == "ok"
    assert record["occasion"] == f"plug_in:{entry['plugged_in_at']}"
    assert zappi.last_read("First") is None


# --------------------------------------------------------------------------------- a car that did not opt in


async def test_a_car_that_reads_asleep_is_left_alone_and_the_question_is_sent_as_before(zappi: TeslaZappi) -> None:
    await zappi.start()
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert zappi.presses == []
    await zappi.later(ASK_AFTER_S + 5)
    assert zappi.presses == [] and zappi.question() is not None
    assert zappi.identifier.dashboard()["state"] == "asking"


async def test_an_awake_that_was_there_when_home_assistant_started_wakes_no_car(zappi: TeslaZappi) -> None:
    """Both cars have read awake since the start: no change was seen, so either may have fallen asleep since."""
    await zappi.start(asleep="off", online="on")
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert zappi.presses == []
    await zappi.later(ASK_AFTER_S + 5)
    assert zappi.question() is not None


async def test_an_awake_written_anew_after_the_integration_was_gone_is_no_change(zappi: TeslaZappi) -> None:
    """The integration reloads: its sensors go unavailable and come back with what they said. The car said nothing."""
    await zappi.start(asleep="off", online="on")
    zappi.car_reads("Second", asleep="unavailable", online="unavailable")
    await zappi.later(60)
    zappi.car_reads("Second", asleep="off", online="on")
    await zappi.later(60)
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert zappi.presses == []


async def test_a_car_seen_to_fall_asleep_again_is_left_alone(zappi: TeslaZappi) -> None:
    await zappi.start()
    await zappi.wakes_up("Second")
    await zappi.later(660)
    zappi.car_reads("Second", asleep="on", online="off")
    await zappi.later(60)
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert zappi.presses == []


async def test_a_car_out_of_reach_reads_neither_asleep_nor_online_and_is_left_alone(zappi: TeslaZappi) -> None:
    """`tesla_custom` says "asleep" only for a car whose state is asleep: one that is offline reads off there, and
    its forced read would try to wake it."""
    await zappi.start()
    zappi.car_reads("Second", asleep="off", online="off")
    await zappi.later(60)
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert zappi.presses == []


async def test_a_car_whose_asleep_sensor_is_disabled_is_left_alone(zappi: TeslaZappi) -> None:
    await zappi.start()
    await zappi.wakes_up("Second")
    er.async_get(zappi.hass).async_update_entity(zappi.sleeps["Second"], disabled_by=er.RegistryEntryDisabler.USER)
    await zappi.later(61)
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert zappi.presses == []


# --------------------------------------------------------------------------------- a car that opted in


async def test_a_car_that_opted_in_is_read_afresh_though_it_reads_asleep(zappi: TeslaZappi) -> None:
    """Its setting says SpotNav may wake it for a reading: the forced read does, and the car says it is plugged in."""
    await zappi.start()
    await zappi.opt_in("Second")
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert zappi.presses == [zappi.buttons["Second"]], "the other car did not opt in and reads asleep"
    assert zappi.car == zappi.cars["Second"] and zappi.identifier.method == METHOD_PLUG_SENSOR
    assert zappi.question() is None


async def test_both_cars_that_may_be_read_are_read_and_the_one_that_left_says_so(zappi: TeslaZappi) -> None:
    await zappi.start()
    await zappi.opt_in("First")
    await zappi.wakes_up("Second")
    zappi.now["First"] = {"plug": "off"}
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert sorted(zappi.presses) == sorted(zappi.buttons.values())
    assert zappi.car == zappi.cars["Second"] and zappi.identifier.method == METHOD_PLUG_SENSOR
    verdicts = {item["vehicle_id"]: item["verdict"] for item in zappi.history()[-1]["evidence"]}
    assert verdicts[zappi.cars["First"]] == "not_plugged_in"


async def test_the_setting_is_offered_for_the_car_and_means_a_wake_at_a_charges_end_too(zappi: TeslaZappi) -> None:
    """The setting means for this car what it means for the others: the same button is its wake at a charge's end,
    and only for a car that opted in."""
    await zappi.start()
    second = zappi.cars["Second"]
    assert vehicle_wake.wake_supported(zappi.hass, second) is True
    payload = dashboard_api.serialize_dashboard(dashboard_api.capture_dashboard(zappi.hass, zappi.entry), can_act=True)
    assert next(row for row in payload["vehicles"] if row["id"] == second)["wake_for_reading"] is False
    assert await zappi.charge_ends("Second") == SKIP_OFF
    assert zappi.presses == []
    await zappi.opt_in("Second")
    assert vehicle_wake.wake_target(zappi.hass, second) == WakeTarget(
        TESLA_CUSTOM, "button", "press", {"entity_id": zappi.buttons["Second"]}
    )
    assert await zappi.charge_ends("Second") == RESULT_OK
    assert zappi.presses == [zappi.buttons["Second"]]
    record = zappi.last_read("Second")
    assert record is not None and record["integration"] == TESLA_CUSTOM
    assert record["occasion"] == "target:a charge's end"


async def test_the_setting_is_still_offered_for_a_car_with_a_fresh_read_and_no_wake(
    zappi: TeslaZappi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Were an integration to have a fresh read and no wake, its car can opt in for the read at a plug-in, and a
    charge's end wakes nothing through it."""
    monkeypatch.delitem(vehicle_wake.WAKE_METHODS, TESLA_CUSTOM)
    await zappi.start()
    second = zappi.cars["Second"]
    assert vehicle_wake.wake_supported(zappi.hass, second) is True
    await zappi.opt_in("Second")
    assert vehicle_wake.wake_target(zappi.hass, second) is None
    assert await zappi.charge_ends("Second") == SKIP_UNSUPPORTED
    assert zappi.presses == []
    await zappi.swap()
    assert zappi.presses == [zappi.buttons["Second"]]


# --------------------------------------------------------------------------------- once, and seldom


async def test_a_car_is_read_afresh_once_per_plug_in_whatever_follows(zappi: TeslaZappi) -> None:
    """The read brings nothing decisive (the car answers with what it said). Nothing asks it again: not the ask
    deadline, not the cars' later reports, not a plug reseated within the same plug-in, half an hour on."""
    await zappi.start()
    await zappi.opt_in("Second")
    await zappi.swap()
    assert zappi.presses == [zappi.buttons["Second"]]
    await zappi.later(ASK_AFTER_S + 5)
    assert zappi.question() is not None
    await zappi.later(WAKE_MIN_INTERVAL_S)
    zappi.car_reads("First", asleep="off", online="on")
    await zappi.later(60)
    await zappi.swap(out_for_s=UNPLUG_DEBOUNCE_S - 60)
    await zappi.later(300)
    assert len(zappi.history()) == 2, "a short unplug is the same plug-in"
    assert zappi.presses == [zappi.buttons["Second"]]


async def test_a_car_read_afresh_is_not_read_again_within_half_an_hour_and_is_after_it(zappi: TeslaZappi) -> None:
    await zappi.start()
    await zappi.opt_in("Second")
    await zappi.swap()
    assert len(zappi.presses) == 1
    await zappi.later(600)
    await zappi.swap()
    assert len(zappi.history()) == 3 and len(zappi.presses) == 1, "a new plug-in ten minutes later: too soon"
    await zappi.later(WAKE_MIN_INTERVAL_S)
    await zappi.swap()
    assert len(zappi.history()) == 4 and len(zappi.presses) == 2


async def test_a_wake_at_a_charges_end_holds_the_fresh_read_at_a_plug_in_back_for_half_an_hour(
    zappi: TeslaZappi,
) -> None:
    """One record and one button for both. The car is woken at a charge's end elsewhere; it is plugged in here ten
    minutes later and is not read, and at a plug-in after the half hour it is."""
    await zappi.start()
    await zappi.opt_in("Second")
    assert await zappi.charge_ends("Second", "target:before") == RESULT_OK
    assert zappi.presses == [zappi.buttons["Second"]]
    await zappi.later(360)
    await zappi.swap()
    assert len(zappi.history()) == 2 and len(zappi.presses) == 1, "ten minutes after the wake: too soon"
    assert zappi.last_read("Second")["occasion"] == "target:before"
    await zappi.later(900)
    await zappi.swap()
    assert len(zappi.history()) == 3 and len(zappi.presses) == 1, "a minute short of the half hour"
    await zappi.later(WAKE_MIN_INTERVAL_S)
    await zappi.swap()
    assert len(zappi.history()) == 4 and len(zappi.presses) == 2
    assert zappi.last_read("Second")["occasion"].startswith("plug_in:")


async def test_a_fresh_read_at_a_plug_in_holds_a_wake_at_a_charges_end_back_for_half_an_hour(
    zappi: TeslaZappi,
) -> None:
    """The other order: the car is read at the plug-in, and its charge ends within the half hour. The wake is not
    made; one after the half hour is."""
    await zappi.start()
    await zappi.opt_in("Second")
    await zappi.swap()
    assert zappi.presses == [zappi.buttons["Second"]]
    read = zappi.last_read("Second")
    await zappi.later(WAKE_MIN_INTERVAL_S - 300)
    assert await zappi.charge_ends("Second") == SKIP_TOO_SOON
    assert len(zappi.presses) == 1 and zappi.last_read("Second") == read
    await zappi.later(300)
    assert await zappi.charge_ends("Second") == RESULT_OK
    assert zappi.presses == [zappi.buttons["Second"]] * 2
    assert zappi.last_read("Second")["occasion"] == "target:a charge's end"


async def test_a_fresh_read_that_fails_is_noted_and_the_question_is_sent_as_before(zappi: TeslaZappi) -> None:
    await zappi.start()
    await zappi.opt_in("Second")
    zappi.press_fails = True
    await zappi.swap()
    assert len(zappi.presses) == 1 and zappi.last_read("Second")["result"] == "failed"
    await zappi.later(ASK_AFTER_S + 5)
    assert zappi.question() is not None and len(zappi.presses) == 1


async def test_a_reload_ends_a_fresh_read_that_still_waits_for_its_car(zappi: TeslaZappi) -> None:
    """The car does not answer and the read would wait its five minutes. The read is the entry's own task, so a
    reload ends it there; what was stored before the call still keeps the half hour."""
    await zappi.start()
    await zappi.opt_in("Second")
    never = asyncio.Event()
    waiting: list[asyncio.Task[Any] | None] = []

    async def press(call: ServiceCall) -> None:
        zappi.presses.append(call.data["entity_id"])
        waiting.append(asyncio.current_task())
        await never.wait()

    zappi.hass.services.async_register("button", "press", press)
    second = zappi.cars["Second"]
    await zappi.charger_says("EV Disconnected")
    await zappi.later(240)
    zappi.status("EV Connected")
    await zappi.hass.async_block_till_done()
    assert zappi.presses == [zappi.buttons["Second"]] and zappi.last_read("Second")["result"] == "asked"
    assert second in zappi.hass.data[vehicle_wake._IN_FLIGHT]
    (task,) = waiting
    assert task is not None and not task.done()

    assert await zappi.hass.config_entries.async_reload(zappi.entry.entry_id)
    await zappi.hass.async_block_till_done()
    assert task.cancelled(), "no task is left running after the reload"
    assert second not in zappi.hass.data[vehicle_wake._IN_FLIGHT]
    assert zappi.last_read("Second")["result"] == "asked"
    assert await zappi.charge_ends("Second") == SKIP_TOO_SOON


# --------------------------------------------------------------------------------- where nothing is read afresh


async def test_a_car_of_an_integration_with_no_fresh_read_is_untouched(zappi: TeslaZappi) -> None:
    """The same entities under another integration's name, the car opted in and awake: no button is pressed."""
    await zappi.start(integration="tesla_fleet")
    await zappi.opt_in("Second")
    await zappi.wakes_up("Second")
    zappi.now["Second"] = {"plug": "on"}
    await zappi.swap()
    assert zappi.presses == []
    assert vehicle_wake.fresh_read_target(zappi.hass, zappi.cars["Second"]) is None
    await zappi.later(ASK_AFTER_S + 5)
    assert zappi.question() is not None


async def test_a_car_whose_plug_sensor_is_another_integrations_is_not_read_afresh(zappi: TeslaZappi) -> None:
    """The read is asked for the plug sensor: a plug sensor chosen from elsewhere gains nothing by it."""
    await zappi.start()
    await zappi.opt_in("Second")
    registry = er.async_get(zappi.hass)
    registry.async_remove(zappi.plugs["Second"])
    zappi.hass.states.async_remove(zappi.plugs["Second"])
    zappi.plugs["Second"] = vehicle_entity(
        zappi.hass, device_id=zappi.cars["Second"], domain="binary_sensor", object_id="second_plugged_in",
        state="off", attributes={"device_class": "plug"},
    )
    await zappi.later(61)
    await zappi.swap()
    assert zappi.presses == []


async def test_a_car_plugged_in_across_a_restart_is_not_read_afresh(zappi: TeslaZappi) -> None:
    """Identification begins at the restart for a car nothing was decided for: no plug-in was reported then."""
    await zappi.start(plugged=False)
    await zappi.opt_in("Second")
    await zappi.charger_says("EV Connected")
    assert zappi.presses == [zappi.buttons["Second"]]
    await zappi.later(WAKE_MIN_INTERVAL_S + 60)
    assert zappi.identifier.dashboard()["state"] == "asking"
    assert await zappi.hass.config_entries.async_reload(zappi.entry.entry_id)
    await zappi.hass.async_block_till_done(wait_background_tasks=True)
    assert zappi.history()[-1]["trigger"] == "restart"
    assert len(zappi.presses) == 1


async def test_a_plug_in_made_up_for_an_unplug_the_charger_never_reported_reads_no_car_afresh(
    zappi: TeslaZappi,
) -> None:
    """The swap within the minute (`tests/test_missed_unplug_identification.py`), with three cars: the session
    register gave it away, the charger reported no plug-in. The car that left says so; which of the other two came
    is not read afresh, though both opted in. (They opt in after the first car said out: that report is an occasion
    of its own for a car that opted in by then, `tests/test_chosen_car_plug_out.py`.)"""
    await zappi.start(third=True)
    zappi.now["Second"] = {"plug": "on"}
    zappi.freezer.move_to(T_SWAP - timedelta(seconds=60))
    await zappi.report("9.91")
    await zappi.later(29)
    zappi.car_reads("First", plug="off")
    await zappi.later(1)
    await zappi.opt_in("Second")
    await zappi.opt_in("Third")
    await zappi.later(30)
    await zappi.report("0")
    await zappi.settle()
    await zappi.hass.async_block_till_done(wait_background_tasks=True)
    assert zappi.connections()[-2:] == MADE_UP
    entry = zappi.history()[-1]
    assert entry["trigger"] == "replug" and entry["decided_at"] is None, "identified anew, and nothing decides it"
    assert zappi.presses == []
    await zappi.later(ASK_AFTER_S + 5)
    assert zappi.question() is not None and zappi.presses == []


async def test_another_car_after_a_short_unplug_the_charger_reported_is_read_afresh(zappi: TeslaZappi) -> None:
    """The same swap with a charger that reported the unplug and the plug-in a minute apart: the plug-in is the
    charger's own, so the two cars that may have come are read. The car that said it left is ruled out already and
    is not read, though it opted in too."""
    await zappi.start(third=True)
    for name in ("First", "Second", "Third"):
        await zappi.opt_in(name)
    zappi.now["Second"] = {"plug": "on"}
    await zappi.charger_says("EV Disconnected")
    await zappi.later(30)
    zappi.car_reads("First", plug="off")
    await zappi.later(30)
    await zappi.charger_says("EV Connected")
    entry = zappi.history()[-1]
    assert entry["trigger"] == "replug" and entry["vehicle_id"] == zappi.cars["Second"]
    assert sorted(zappi.presses) == sorted([zappi.buttons["Second"], zappi.buttons["Third"]])
    assert zappi.car == zappi.cars["Second"] and zappi.identifier.method == METHOD_PLUG_SENSOR
    assert zappi.question() is None


async def test_always_ask_reads_no_car_afresh(zappi: TeslaZappi) -> None:
    """The question is sent at the plug-in and nothing switches by itself: a read would only cost."""
    await zappi.start(identify="ask")
    await zappi.opt_in("Second")
    await zappi.swap()
    assert zappi.question() is not None and zappi.presses == []


async def test_a_one_car_charger_reads_its_car_not_afresh(zappi: TeslaZappi) -> None:
    await zappi.start(plugged=False)
    await zappi.opt_in("Second")
    second = zappi.cars["Second"]
    await domain_data(zappi.hass).auto_store.async_update(
        zappi.entry.entry_id,
        mutate=lambda settings: replace(
            settings, vehicle_ids=(second,), target=TargetSocIntent(vehicle_id=second, target_percent=80.0)
        ),
    )
    await zappi.later(700)
    await zappi.charger_says("EV Connected")
    assert zappi.presses == []

