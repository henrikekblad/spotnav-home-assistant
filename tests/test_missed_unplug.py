"""An unplug a charger that reports once a minute never reported (issue #14).

Seen on a zappi with two cars: the plug was taken out of one car and put into the other within a minute, so the
charger's plug status never read EV Disconnected, and SpotNav went on with the first car's plug-in. The charger's
per-session energy register (`charge_added`) did fall back to zero:

| Time     | What reported                                         |
|----------|-------------------------------------------------------|
| 08:39:20 | The first car's plug sensor goes off                  |
| 08:39:51 | The zappi's session register falls from 9.91 kWh to 0 |
| 08:39:59 | The second car's plug sensor goes on                  |
| all along| The zappi's plug status reads EV Connected            |

Now that fall, while the charger reads connected, is told as an unplug followed at once by a plug-in
(`Connection._tell_missed_unplug`; the decision is `execution/controller/decide/missed_unplug.py`'s, tested in
`tests/test_charger_decide_missed_unplug.py`): for one report the charger's status reads as with no car. So what a
real unplug ends is ended by the paths it has, and the car is identified anew.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, MockConfigEntry

from custom_components.spotnav.const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_CHARGER
from custom_components.spotnav.diagnostics import async_get_config_entry_diagnostics
from custom_components.spotnav.event import ChargerEventsEntity
from custom_components.spotnav.execution.charger_entities import session_register_at_plug_in
from custom_components.spotnav.execution.controller.decide.missed_unplug import SETTLE_S, SIGNAL_SESSION_REGISTER
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.planning.auto_settings import TargetSocIntent
from custom_components.spotnav.runtime import charger_data, domain_data
from custom_components.spotnav.vehicles import vehicle_limit_raise
from custom_components.spotnav.vehicles.identification import RECENT_CHOICE_S

from .charger_helpers import detected_config
from .charger_shapes import ENERGY_KWH, register_shape, SHAPES
from .world import add_car, vehicle_entity

pytestmark = pytest.mark.usefixtures("offline_relay")

SELECT = "select.myenergi_charge_mode"
PLUG = "sensor.myenergi_plug_status"
REGISTER = "sensor.myenergi_charge_added"
OPTIONS = {"options": ["Fast", "Eco", "Eco+", "Stopped"]}
#: The morning of the swap, by the charger's one-minute grid.
T_SWAP = datetime(2026, 12, 9, 7, 39, 51, tzinfo=timezone.utc)


class Zappi:
    """A zappi as detected, set up as a charger entry, with two cars that have plug sensors."""

    def __init__(self, hass: HomeAssistant, freezer: Any) -> None:
        self.hass = hass
        self.freezer = freezer
        self.stamp = 0
        self.selected: list[str] = []

    async def start(self, *, plugged: bool = True, identify: str = "automatic") -> Zappi:
        hass = self.hass
        self.freezer.move_to(T_SWAP - timedelta(days=2))
        ids = register_shape(hass, SHAPES["myenergi"])
        found = detect_charger(hass, ids["device_id"])

        async def select_option(call: ServiceCall) -> None:
            self.selected.append(call.data["option"])
            hass.states.async_set(call.data["entity_id"], call.data["option"], OPTIONS)

        hass.services.async_register("select", "select_option", select_option)
        hass.states.async_set(SELECT, "Stopped", OPTIONS)
        hass.states.async_set(PLUG, "EV Disconnected")
        hass.states.async_set(REGISTER, "0", ENERGY_KWH)
        self.entry = MockConfigEntry(
            domain=DOMAIN,
            entry_id="zappi",
            title="zappi",
            data={CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER, "webhook_id": "hook-zappi", **detected_config(found)},
        )
        self.entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(self.entry.entry_id)
        await hass.async_block_till_done()
        self.cars: dict[str, str] = {}
        self.plugs: dict[str, str] = {}
        for name in ("First", "Second"):
            car = add_car(hass, name)
            self.cars[name] = car
            self.plugs[name] = vehicle_entity(
                hass, device_id=car, domain="binary_sensor", object_id=f"{name.lower()}_plugged_in", state="off",
                attributes={"device_class": "plug"},
            )
        first = self.cars["First"]
        await domain_data(hass).auto_store.async_update(
            self.entry.entry_id,
            mutate=lambda settings: replace(
                settings, identify_mode=identify, target=TargetSocIntent(vehicle_id=first, target_percent=80.0)
            ),
        )
        await hass.async_block_till_done()
        # Long enough after the car was chosen in the settings that the choice is no answer to the plug-in.
        await self.later(RECENT_CHOICE_S + 60)
        if plugged:
            await self.plug_in("First")
        return self

    # ------------------------------------------------------------------ what the charger and the cars report

    async def plug_in(self, car: str | None = None) -> None:
        """A plug-in the charger reports, and the car's own sensor going on half a minute later."""
        self.hass.states.async_set(PLUG, "EV Connected")
        await self.hass.async_block_till_done()
        if car is not None:
            await self.later(30)
            self.car_says(car, "on")
            await self.later(30)

    def status(self, value: str) -> None:
        """The plug status as the charger reports it: written again when it is the same (`last_reported` moves)."""
        self.stamp += 1
        self.hass.states.async_set(PLUG, value, {"stamp": self.stamp})

    def register(self, value: str) -> None:
        self.hass.states.async_set(REGISTER, value, ENERGY_KWH)

    async def report(self, register: str, status: str = "EV Connected", *, status_first: bool = True) -> None:
        """One report of the charger: its status and its register, written one after the other."""
        if status_first:
            self.status(status)
        self.register(register)
        if not status_first:
            self.status(status)
        await self.hass.async_block_till_done()

    async def charged(self, kwh: str = "9.91") -> None:
        """The car charged a while ago and the register has read the same every minute since."""
        await self.report(kwh)
        await self.later(60)
        await self.report(kwh)

    def car_says(self, car: str, value: str) -> None:
        self.hass.states.async_set(self.plugs[car], value, {"device_class": "plug"})

    async def later(self, seconds: float) -> None:
        self.freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(self.hass, dt_util.utcnow())
        await self.hass.async_block_till_done()

    async def settle(self) -> None:
        await self.later(SETTLE_S + 0.5)

    # ------------------------------------------------------------------ what SpotNav made of it

    @property
    def controller(self) -> Any:
        return charger_data(self.hass, self.entry.entry_id).controller

    @property
    def executor(self) -> Any:
        return charger_data(self.hass, self.entry.entry_id).executor

    @property
    def identifier(self) -> Any:
        return charger_data(self.hass, self.entry.entry_id).identifier

    @property
    def car(self) -> str | None:
        return domain_data(self.hass).auto_store.settings(self.entry.entry_id).target.vehicle_id

    def connections(self) -> list[tuple[str, str | None]]:
        """Each plug-in and unplug the core decided, with its source."""
        return [
            (record["event"]["kind"], record["event"].get("source"))
            for record in self.controller.session_runner.events
            if record["event"]["kind"] in ("plug_in", "unplug")
        ]

    def history(self) -> list[dict[str, Any]]:
        return self.identifier.diagnostics()["history"]


@pytest.fixture
async def zappi(hass: HomeAssistant, freezer: Any) -> Zappi:
    return Zappi(hass, freezer)


MADE_UP = [("unplug", SIGNAL_SESSION_REGISTER), ("plug_in", SIGNAL_SESSION_REGISTER)]


# --------------------------------------------------------------------------------- the swap as it was seen


async def test_the_registers_fall_while_connected_is_told_as_an_unplug_and_a_plug_in_and_logged_with_its_signal(
    zappi: Zappi, caplog: pytest.LogCaptureFixture
) -> None:
    await zappi.start()
    plugged_in_at = zappi.controller.plugged_in_at
    zappi.freezer.move_to(T_SWAP - timedelta(seconds=120))
    await zappi.report("9.91")
    await zappi.later(60)
    await zappi.report("9.91")  # 08:38:51, the last report before the swap
    before = len(zappi.connections())

    await zappi.later(60)
    with caplog.at_level(logging.WARNING, logger="custom_components.spotnav"):
        await zappi.report("0")  # 08:39:51: the register falls, the plug status still reads EV Connected
        assert zappi.connections()[before:] == [], "not before the report has settled"
        assert zappi.controller.adapter.vehicle_connected() is True
        await zappi.settle()
    assert zappi.connections()[before:] == MADE_UP
    told = [record for record in caplog.records if "reported no unplug" in record.getMessage()]
    assert len(told) == 1, "one line for each made-up unplug"
    assert told[0].levelno == logging.WARNING, "at a level a person sees"
    assert "signal session_register" in told[0].getMessage() and "fell back to zero" in told[0].getMessage()

    assert zappi.controller.known_connected is True, "the car that came is plugged in"
    assert zappi.controller.adapter.vehicle_connected() is True and not zappi.controller.adapter.reads_no_car
    assert zappi.controller.plugged_in_at == T_SWAP + timedelta(seconds=SETTLE_S + 0.5) != plugged_in_at
    assert zappi.controller.plugged_in_since == zappi.controller.plugged_in_at, "a plug-in this controller saw"

    facts = zappi.controller.missed_unplug_facts()
    assert facts["register_entity"] == REGISTER
    assert facts["last"]["signal"] == SIGNAL_SESSION_REGISTER
    assert facts["last"]["not_before"] == (T_SWAP - timedelta(seconds=60)).isoformat(), "the report before the fall"
    diagnostics = await async_get_config_entry_diagnostics(zappi.hass, zappi.entry)
    assert diagnostics["controller"]["missed_unplug"] == facts
    assert zappi.controller.missed_unplug_not_before is None, "read only while the two are told"


async def test_while_the_unplug_is_told_the_charger_reads_as_with_no_car_and_nothing_charging(zappi: Zappi) -> None:
    """What every reader of the charger sees in the one report of the made-up unplug, and in the one after it."""
    await zappi.start()
    await zappi.report("9.91", "Charging")
    await zappi.later(60)
    await zappi.report("9.91", "Charging")
    controller = zappi.controller
    seen: list[tuple[bool | None, bool, str, Any]] = []
    controller.add_listener(
        lambda: seen.append(
            (
                controller.adapter.vehicle_connected(),
                controller.charging,
                controller.connection()[0],
                controller.missed_unplug_not_before,
            )
        )
    )
    await zappi.later(60)
    await zappi.report("0", "Charging")
    await zappi.settle()
    not_before = dt_util.utcnow() - timedelta(seconds=60 + SETTLE_S + 0.5)
    assert (False, False, "disconnected", not_before) in seen
    assert seen[-1][:3] == (True, True, "charging")
    assert seen.index((False, False, "disconnected", not_before)) < len(seen) - 1


# --------------------------------------------------------------------------------- what a real unplug ends


async def _real_unplug_and_plug_in(zappi: Zappi) -> None:
    await zappi.report("9.91", "EV Disconnected")
    await zappi.report("0", "EV Connected")


async def _missed_unplug(zappi: Zappi) -> None:
    await zappi.report("0")
    await zappi.settle()


@pytest.mark.parametrize("swap", [_real_unplug_and_plug_in, _missed_unplug], ids=["reported", "made up"])
async def test_a_made_up_unplug_ends_a_persons_stop_as_a_reported_one_does(zappi: Zappi, swap: Any) -> None:
    await zappi.start()
    await zappi.charged()
    await zappi.executor.async_manual_stop()
    await zappi.hass.async_block_till_done()
    assert zappi.controller.held_off_by_person
    generation = zappi.controller._session_generation  # noqa: SLF001
    await swap(zappi)
    await zappi.hass.async_block_till_done()
    assert not zappi.controller.held_off_by_person, "the Stop was for the car that left"
    assert not zappi.executor.pause_intent.manual
    assert zappi.controller._session_generation == generation + 2  # noqa: SLF001 - an unplug and a plug-in


@pytest.mark.parametrize("swap", [_real_unplug_and_plug_in, _missed_unplug], ids=["reported", "made up"])
async def test_a_made_up_unplug_puts_a_raised_charge_limit_back_as_a_reported_one_does(
    zappi: Zappi, swap: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The put-back is asked for the plug-in that ended (its car's record names it), and as an unplug that was seen:
    written now, not left for the car's next plug-in."""
    await zappi.start()
    await zappi.charged()
    ended = zappi.controller.plugged_in_at.isoformat()
    put_back: list[tuple[str, str | None, bool]] = []

    async def async_put_back_at_unplug(_hass: HomeAssistant, entry_id: str, plug_in: str | None, *, seen: bool) -> None:
        put_back.append((entry_id, plug_in, seen))

    monkeypatch.setattr(vehicle_limit_raise, "async_put_back_at_unplug", async_put_back_at_unplug)
    await swap(zappi)
    await zappi.hass.async_block_till_done()
    assert put_back == [(zappi.entry.entry_id, ended, True)]
    assert zappi.controller.plugged_in_at.isoformat() != ended, "the car that came has a plug-in of its own"


@pytest.mark.parametrize("swap", [_real_unplug_and_plug_in, _missed_unplug], ids=["reported", "made up"])
async def test_a_made_up_unplug_tells_the_plan_and_the_boundary_as_a_reported_one_does(
    zappi: Zappi, swap: Any
) -> None:
    await zappi.start()
    await zappi.charged()
    heard: list[str] = []
    observed: list[tuple[bool | None, bool]] = []
    handler = zappi.controller._connection_handler  # noqa: SLF001
    observer = zappi.controller._connection_observer  # noqa: SLF001
    zappi.controller.set_connection_handler(lambda event: heard.append(event) or handler(event))
    zappi.controller.set_connection_observer(lambda before, now: observed.append((before, now)) or observer(before, now))
    await swap(zappi)
    assert heard == ["unplugged", "plugged_in"], "the plan is made again for the car that came"
    assert observed == [(True, False), (False, True)]


@pytest.mark.parametrize("swap", [_real_unplug_and_plug_in, _missed_unplug], ids=["reported", "made up"])
async def test_a_made_up_unplug_ends_the_charges_entry_in_the_history_and_fires_the_events(
    zappi: Zappi, swap: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second car charges at once (the zappi was left in Fast), so the status reads Charging before and after:
    the first car's charge still ends, and the second car's is an entry of its own."""
    hass = zappi.hass
    events: list[str] = []
    fire = ChargerEventsEntity._trigger_event  # noqa: SLF001

    def fired(entity: Any, event_type: str, attributes: dict[str, Any] | None = None) -> None:
        events.append(event_type)
        fire(entity, event_type, attributes)

    monkeypatch.setattr(ChargerEventsEntity, "_trigger_event", fired)
    await zappi.start()
    store = domain_data(hass).session_store
    hass.states.async_set(SELECT, "Fast", OPTIONS)
    await zappi.report("0.50", "Charging")
    await zappi.later(60)
    await zappi.report("9.91", "Charging")
    first = store.open_raw(zappi.entry.entry_id)
    assert first is not None and first.end is None
    del events[:]

    if swap is _missed_unplug:
        await zappi.report("0", "Charging")
        await zappi.settle()
    else:
        await zappi.report("9.91", "EV Disconnected")
        await zappi.report("0", "Charging")
    await zappi.later(60)
    await zappi.report("0.40", "Charging")
    second = store.open_raw(zappi.entry.entry_id)
    assert second is not None and second.id != first.id, "the car that came has its own entry"
    assert second.plugged_in_at == zappi.controller.plugged_in_at
    assert [kind for kind in events if not kind.startswith("plan_")] == [
        "unplugged", "charge_finished", "plugged_in", "charge_started"
    ], "what an automation hears"


# --------------------------------------------------------------------------------- what is no missed unplug


async def test_the_unplug_the_charger_reports_itself_is_not_made_up_too(zappi: Zappi) -> None:
    """The register may fall in the very report that says EV Disconnected, and be written before the status."""
    await zappi.start()
    await zappi.charged()
    before = len(zappi.connections())
    await zappi.report("0", "EV Disconnected", status_first=False)
    await zappi.settle()
    assert zappi.connections()[before:] == [("unplug", None)]
    await zappi.report("0", "EV Disconnected", status_first=True)
    await zappi.settle()
    assert zappi.connections()[before:] == [("unplug", None)]


@pytest.mark.parametrize("status_first", [True, False])
async def test_a_register_that_falls_with_the_plug_in_the_charger_reports_is_that_plug_in(
    zappi: Zappi, status_first: bool
) -> None:
    """Where the register keeps the last session's energy until the next car is plugged in, it falls in the report
    that says EV Connected, whichever of the two is written first."""
    await zappi.start()
    await zappi.charged()
    await zappi.report("9.91", "EV Disconnected")
    await zappi.later(180)
    before = len(zappi.connections())
    await zappi.report("0", "EV Connected", status_first=status_first)
    await zappi.settle()
    assert zappi.connections()[before:] == [("plug_in", None)]


async def test_a_register_that_comes_back_at_zero_after_being_unavailable_says_nothing(zappi: Zappi) -> None:
    """The charger or its integration restarted, or its cloud was away: what the register did meanwhile was not
    seen."""
    await zappi.start()
    await zappi.charged()
    before = len(zappi.connections())
    for gap in ("unavailable", "unknown"):
        await zappi.report("9.91")
        zappi.hass.states.async_set(REGISTER, gap, ENERGY_KWH)
        await zappi.later(60)
        await zappi.report("0")
        await zappi.settle()
    assert zappi.connections()[before:] == []


async def test_a_register_first_read_at_zero_after_a_restart_says_nothing(zappi: Zappi) -> None:
    await zappi.start()
    await zappi.charged()
    assert await zappi.hass.config_entries.async_unload(zappi.entry.entry_id)
    zappi.hass.states.async_remove(REGISTER)
    await zappi.hass.async_block_till_done()
    assert await zappi.hass.config_entries.async_setup(zappi.entry.entry_id)
    await zappi.hass.async_block_till_done()
    await zappi.later(60)
    await zappi.report("0")  # the integration's first state after the start: no reading before it
    await zappi.settle()
    assert [source for _kind, source in zappi.connections()] == [None] * len(zappi.connections())
    assert zappi.controller.missed_unplug_facts()["last"] is None


async def test_a_status_that_says_nothing_when_the_report_has_settled_proves_no_car(zappi: Zappi) -> None:
    await zappi.start()
    await zappi.charged()
    before = len(zappi.connections())
    for status in ("unavailable", "Fault"):
        await zappi.report("9.91")
        await zappi.later(60)
        await zappi.report("0", status)
        await zappi.settle()
        assert zappi.connections()[before:] == [], status


async def test_an_unplug_and_a_plug_in_the_charger_reports_while_the_fall_settles_are_enough(zappi: Zappi) -> None:
    await zappi.start()
    await zappi.charged()
    before = len(zappi.connections())
    await zappi.report("0")
    await zappi.later(1)
    zappi.status("EV Disconnected")
    await zappi.later(1)
    zappi.status("EV Connected")
    await zappi.settle()
    assert zappi.connections()[before:] == [("unplug", None), ("plug_in", None)]


async def test_a_register_that_had_counted_nothing_or_only_counts_on_says_nothing(zappi: Zappi) -> None:
    await zappi.start()
    before = len(zappi.connections())
    await zappi.report("0.04")
    await zappi.later(60)
    await zappi.report("0")  # next to nothing was charged: a swap with nothing charged is not seen by this signal
    await zappi.settle()
    await zappi.report("3.20")
    await zappi.later(60)
    await zappi.report("3.35")  # a new charge within the plug-in counts on
    await zappi.later(60)
    await zappi.report("3.30")  # a correction downward
    await zappi.settle()
    assert zappi.connections()[before:] == []


@pytest.mark.parametrize("back", ["9.91", "9.95", "0.20", "unavailable", "unknown"])
async def test_a_register_that_reads_zero_once_and_not_when_the_report_has_settled_is_no_unplug(
    zappi: Zappi, back: str
) -> None:
    """A read that returned zero once, with the energy (or nothing) at the next: read again when the fall is looked
    at, the register must still read zero, or a person's Stop would end for a car that never left."""
    await zappi.start()
    await zappi.charged()
    await zappi.executor.async_manual_stop()
    await zappi.hass.async_block_till_done()
    before = len(zappi.connections())
    await zappi.report("0")
    await zappi.later(2)
    await zappi.report(back)
    await zappi.settle()
    await zappi.settle()
    assert zappi.connections()[before:] == []
    assert zappi.controller.held_off_by_person, "the Stop holds"
    assert zappi.controller.missed_unplug_facts()["last"] is None


async def test_a_second_fall_while_one_settles_is_one_unplug(zappi: Zappi) -> None:
    await zappi.start()
    await zappi.charged()
    before = len(zappi.connections())
    await zappi.report("0")
    await zappi.later(1)
    await zappi.report("0.20")
    await zappi.later(1)
    await zappi.report("0")
    await zappi.settle()
    await zappi.settle()
    assert zappi.connections()[before:] == MADE_UP


async def test_nothing_is_watched_or_told_once_the_charger_is_unloaded(zappi: Zappi) -> None:
    await zappi.start()
    await zappi.charged()
    controller = zappi.controller
    before = len(zappi.connections())
    await zappi.report("0")
    assert await zappi.hass.config_entries.async_unload(zappi.entry.entry_id)
    await zappi.settle()
    await zappi.report("9.91")
    await zappi.report("0")
    await zappi.settle()
    assert [
        record["event"]["kind"]
        for record in controller.session_runner.events
        if record["event"]["kind"] in ("plug_in", "unplug")
    ][before:] == []


@pytest.mark.parametrize("key", sorted(key for key in SHAPES if key != "myenergi"))
def test_no_other_chargers_register_is_read_for_it(hass: HomeAssistant, key: str) -> None:
    """On for the zappi only: every other charger's register may fall back for reasons nobody has looked at."""
    ids = register_shape(hass, SHAPES[key])
    found = detect_charger(hass, ids["device_id"])
    if found.charge_control:
        assert session_register_at_plug_in(hass, found.charge_control, found.platform) is None


def test_the_zappis_register_is_found_from_its_charge_control_with_nothing_stored(hass: HomeAssistant) -> None:
    ids = register_shape(hass, SHAPES["myenergi"])
    found = detect_charger(hass, ids["device_id"])
    assert session_register_at_plug_in(hass, found.charge_control, found.platform) == REGISTER
    assert session_register_at_plug_in(hass, found.charge_control, None) is None, "a charger nobody described"
    assert session_register_at_plug_in(hass, "select.gone", found.platform) is None
