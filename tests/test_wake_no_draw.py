"""A plan's window the car drew nothing in, on a level read before it: the car is asked for its level, with a wake.

A Kia plugged in at 73 % (its last reading), full by its own charge limit: the plan's windows came, the charger said
completed, the car drew 0 kWh, and since its charge never started it never ended, so the wake at a charge's end
never came. The level stayed 73 % and a notice went out every morning although the car was full. Now the plan watch's
look (`planning/no_draw_wake.py`) asks the car for its level once per plug-in, with the wake when it is turned on,
plans again with the answer, and tells no stop or risk on the old level while it waits.

Through the real charger, Auto preview, plan watch, notifier and wake, with stand-in states for the car, the charger's
status sensor and the energy register.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, MockConfigEntry

from custom_components.spotnav.core.session import CarEnded
from custom_components.spotnav.planning.auto_controller import AutoPlannerController
from custom_components.spotnav.planning.auto_settings import DRIVER_MANUAL_KWH, DRIVER_TARGET_SOC, TargetSocIntent
from custom_components.spotnav.runtime import charger_data, domain_data, preview_for
from custom_components.spotnav.vehicles import vehicle_properties, vehicle_wake

from .relay import serve
from .test_dashboard_api import NOW
from .world import go_auto, REGISTER

pytestmark = pytest.mark.usefixtures("offline_relay")

SOC = "sensor.kia_uvo_battery_level"
STATUS = "sensor.wallbox_status"
ENERGY = {"unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing"}
LEVEL = {"device_class": "battery", "unit_of_measurement": "%"}
STEP = timedelta(minutes=1)
NOTICES = ("plan_stopped", "plan_at_risk")


def _kia(hass: HomeAssistant) -> str:
    """A Kia on kia_uvo: its battery level (73 %, read now) and range."""
    MockConfigEntry(domain="kia_uvo", entry_id="kia_uvo_entry").add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id="kia_uvo_entry", identifiers={("kia_uvo", "EV6")}, name="EV6"
    )
    registry = er.async_get(hass)
    for key, state, attrs in (
        ("battery_level", "73", LEVEL),
        ("range", "300", {"device_class": "distance", "unit_of_measurement": "km"}),
    ):
        entry = registry.async_get_or_create(
            "sensor", "kia_uvo", f"{device.id}-{key}", device_id=device.id, suggested_object_id=f"kia_uvo_{key}"
        )
        hass.states.async_set(entry.entity_id, state, attrs)
    return device.id


class _World:
    """The car's integration as stand-ins: a re-read answers from the cloud's copy (`cloud`), a wake makes the car
    report its real level (`real`), and every wake and notice is recorded."""

    def __init__(self, hass: HomeAssistant, *, real: str | None, awake: bool = False) -> None:
        self.hass = hass
        self.real = real
        #: The car is awake: its cloud answers a re-read with its real level, no wake needed.
        self.awake = awake
        self.rereads = 0
        self.wakes: list[ServiceCall] = []
        self.notices: list[tuple[str, dict[str, Any]]] = []
        self.woken = False
        #: Set to hold the wake's answer until the test releases it (a car answers in one to three minutes).
        self.gate: asyncio.Event | None = None
        hass.services.async_register("kia_uvo", "force_update", self._wake)
        hass.services.async_register("homeassistant", "update_entity", self._reread)

    async def _wake(self, call: ServiceCall) -> None:
        self.wakes.append(call)
        if self.gate is not None:
            await self.gate.wait()
        self.woken = True

    async def _reread(self, _call: ServiceCall) -> None:
        self.rereads += 1
        if (self.woken or self.awake) and self.real is not None:
            # The woken car's report: written again even when the level is the same, as a fresh reading.
            self.hass.states.async_set(SOC, self.real, LEVEL, force_update=True)
            self.woken = False


async def _plugged_in_full(
    hass: HomeAssistant,
    frozen: Any,
    *,
    wake_on: bool = True,
    real: str | None = "80",
    awake: bool = False,
    read_age: timedelta,
    kwh: float | None = None,
) -> tuple[Any, Any, _World, str]:
    """The car plugged in, its level read `read_age` before the plan's first window, the charger saying completed
    (connected, not charging). `kwh`: a plan of that many kWh instead of a target level."""
    car = _kia(hass)
    frozen.tick(read_age)
    hass.states.async_set("switch.wallbox", "off")
    hass.states.async_set(STATUS, "completed")
    from .helpers import make_entry

    charger = make_entry(
        hass, entry_id="soc_charger", charge_control="switch.wallbox", current_limit=None,
        webhook_id="webhook-soc", title="Wallbox",
    )
    assert await hass.config_entries.async_setup(charger.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(REGISTER, "1000.0", ENERGY)
    controller = charger_data(hass, charger.entry_id).controller
    controller.energy_register_entity_id = REGISTER
    adapter = controller.adapter
    adapter.status_entity_id = STATUS
    adapter._charging_values = ("charging",)  # noqa: SLF001 - the profile a status sensor brings
    adapter._idle_values = ("completed", "ready_to_charge")  # noqa: SLF001
    adapter._disconnected_values = ("disconnected",)  # noqa: SLF001 - the status says when no car is there
    controller._plugged_in_at = dt_util.utcnow() - read_age  # noqa: SLF001 - plugged in when the level was read
    await vehicle_properties.async_update_vehicle_properties(
        hass, domain_data(hass).decision_store, car,
        {vehicle_properties.KEY_CAPACITY: 77.0, vehicle_properties.KEY_WAKE: wake_on},
    )
    world = _World(hass, real=real, awake=awake)
    notifier = charger_data(hass, charger.entry_id).notifier
    send = notifier._maybe_send  # noqa: SLF001

    def recording(event: str, attributes: dict[str, Any], now: datetime) -> None:
        world.notices.append((event, dict(attributes)))
        send(event, attributes, now)

    notifier._maybe_send = recording  # noqa: SLF001
    need: dict[str, Any] = {"driver": DRIVER_TARGET_SOC}
    if kwh is not None:
        need = {"driver": DRIVER_MANUAL_KWH, "requested_kwh": kwh}
    await go_auto(
        hass, charger.entry_id, amps=16, phases=3, target=TargetSocIntent(vehicle_id=car, target_percent=80), **need
    )
    preview = preview_for(hass, charger.entry_id)
    plan = controller.plan
    assert plan is not None and plan.auto_owned, "the plan counts on the 73 % read before it"
    return controller, preview, world, car


async def _minutes(hass: HomeAssistant, frozen: Any, minutes: int) -> None:
    """`minutes` one-minute steps; the charger stays completed and the register posts the same count."""
    for _ in range(minutes):
        frozen.tick(STEP)
        hass.states.async_set(STATUS, "completed")
        hass.states.async_set(REGISTER, "1000.0", ENERGY, force_update=True)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()


def _told(world: _World) -> list[str]:
    return [event for event, _ in world.notices if event in NOTICES]


async def test_a_full_car_on_a_stale_level_is_woken_once_and_nothing_is_told(
    hass: HomeAssistant, transport: Any
) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        controller, preview, world, car = await _plugged_in_full(hass, frozen, read_age=timedelta(hours=2))
        world.gate = asyncio.Event()
        await _minutes(hass, frozen, 3)
        assert len(world.wakes) == 1 and preview.reading_awaited, "asked inside the window's first minutes"
        # The car takes its time to answer: past the stop notice's three minutes, nothing is told on the 73 %.
        await _minutes(hass, frozen, 3)
        assert _told(world) == [] and preview.reading_awaited
        world.gate.set()
        await hass.async_block_till_done()
        await _minutes(hass, frozen, 3)

        assert [call.data for call in world.wakes] == [{"device_id": car}], "woken once, with its device"
        record = vehicle_wake.last_wake(hass, car)
        assert record is not None and record["result"] == "ok"
        assert record["occasion"].startswith("no_draw:")
        assert hass.states.get(SOC).state == "80", "the woken car's level came in"
        assert controller.plan is None, "nothing left to charge: the plan is gone"
        assert preview.snapshot().state == "nothing_to_charge"
        assert not preview.reading_awaited
        await _minutes(hass, frozen, 60)
        assert _told(world) == [], "no stop and no risk was told on the 73 %"
        assert len(world.wakes) == 1


async def test_with_the_setting_off_the_car_is_only_read_again_never_woken(
    hass: HomeAssistant, transport: Any
) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        _controller, _preview, world, car = await _plugged_in_full(
            hass, frozen, wake_on=False, read_age=timedelta(hours=2)
        )
        await _minutes(hass, frozen, 90)
    assert world.rereads == 1, "the cheap re-read is asked once"
    assert world.wakes == []
    assert vehicle_wake.last_wake(hass, car) is None
    assert hass.states.get(SOC).state == "73"


async def test_a_fresh_reading_after_the_re_read_wakes_nothing(hass: HomeAssistant, transport: Any) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        # The car is awake: the re-read brings its level, fresh.
        controller, preview, world, _car = await _plugged_in_full(
            hass, frozen, awake=True, read_age=timedelta(hours=2)
        )
        await _minutes(hass, frozen, 10)
    assert world.rereads == 1
    assert world.wakes == []
    assert hass.states.get(SOC).state == "80"
    assert controller.plan is None and preview.snapshot().state == "nothing_to_charge"
    assert _told(world) == []


async def test_a_second_window_of_the_same_plug_in_wakes_no_more(hass: HomeAssistant, transport: Any) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        # The wake answers, but the car's report brings nothing new: the plan keeps its windows.
        controller, _preview, world, _car = await _plugged_in_full(
            hass, frozen, real=None, read_age=timedelta(hours=2)
        )
        first = controller.plan.windows[0]
        await _minutes(hass, frozen, 10)
        assert len(world.wakes) == 1
        # On through the first window's end, the plan made again, and the windows after it (past the 30 minutes
        # between wakes).
        await _minutes(hass, frozen, int((first[1] - dt_util.utcnow()).total_seconds() // 60) + 90)
        plan = controller.plan
        assert plan is not None and any(start >= first[1] for start, _ in plan.windows) or plan is None
        assert len(world.wakes) == 1, "once per plug-in, however many windows"


async def test_a_car_really_not_charging_is_still_told_once_its_level_is_in(
    hass: HomeAssistant, transport: Any
) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        # The woken car reports 73 % again: it really takes nothing, below its target.
        controller, preview, world, _car = await _plugged_in_full(
            hass, frozen, real="73", read_age=timedelta(hours=2)
        )
        await _minutes(hass, frozen, 15)
    assert len(world.wakes) == 1
    assert controller.plan is not None and not preview.reading_awaited
    assert "plan_stopped" in _told(world), "told as before, with the level read"


async def test_a_full_level_alone_clears_no_kwh_plan(hass: HomeAssistant, transport: Any) -> None:
    """No car ended a charge in this plug-in, so the full level may be the planned car's, elsewhere, while another car
    at this charger fails to start: the plan stays and the failure is told."""
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        controller, _preview, world, _car = await _plugged_in_full(
            hass, frozen, real="100", read_age=timedelta(hours=2), kwh=9.0
        )
        await _minutes(hass, frozen, 15)
        assert hass.states.get(SOC).state == "100" and controller.plan is not None
    assert "plan_stopped" in _told(world)


async def test_a_kwh_plan_for_a_car_with_room_is_still_told_as_not_started(
    hass: HomeAssistant, transport: Any
) -> None:
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        _controller, _preview, world, _car = await _plugged_in_full(
            hass, frozen, real="73", read_age=timedelta(hours=2), kwh=9.0
        )
        await _minutes(hass, frozen, 15)
    assert len(world.wakes) == 1
    assert "plan_stopped" in _told(world)


@pytest.mark.parametrize(("real", "charges"), [("100", False), ("40", True)])
async def test_a_car_that_ends_a_kwh_plan_is_woken_then_and_started_for_the_kwh_left_only_with_room(
    hass: HomeAssistant, transport: Any, real: str, charges: bool
) -> None:
    """1 December, whole: the car ends a kWh plan's charge on a stale level, the last window ends, and Auto plans the
    kWh left in a later window before the woken car has answered. Read full, that window is gone; with room, it is
    charged."""
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        controller, preview, world, car = await _plugged_in_full(
            hass, frozen, real=real, read_age=timedelta(hours=2), kwh=9.0
        )
        starts: list[datetime] = []

        async def turn_on(_call: ServiceCall) -> None:
            starts.append(dt_util.utcnow())

        hass.services.async_register("switch", "turn_on", turn_on)
        end = controller.plan.windows[-1][1]
        # A minute before the plan's end the car ends the charge itself, with no level to wait for.
        frozen.move_to(end - timedelta(minutes=1))
        hass.states.async_set(REGISTER, "1004.74", ENERGY)
        ended_at = dt_util.utcnow()
        runner = controller.session_runner
        runner.session = runner.session.with_changes(
            plugged=True, car_ended=CarEnded(at=ended_at, plan_done_until=ended_at + timedelta(hours=10))
        )
        controller._plug_in_seen = True  # noqa: SLF001 - the plug-in was seen
        assert controller.car_ended_wait is None and controller.car_ended_done is not None
        world.gate = asyncio.Event()
        controller._car_ended_observer(None, False)  # noqa: SLF001 - as the plan watch tells it
        for _ in range(50):
            await asyncio.sleep(0)
        assert [call.data for call in world.wakes] == [{"device_id": car}], "woken at that end"
        # The last window ends and clears the plan; the kWh left are planned in a window still ahead.
        frozen.move_to(end + timedelta(seconds=1))
        controller.plan = None
        await preview.async_recalculate()
        plan = controller.plan
        assert plan is not None and not runner.session.car_ended.plan_done
        ahead = [window for window in plan.windows if window[0] > dt_util.utcnow()]
        assert ahead, "a window that would start the car"
        # The car answers.
        starts.clear()
        world.gate.set()
        for _ in range(200):
            await asyncio.sleep(0)
        await hass.async_block_till_done()
        assert hass.states.get(SOC).state == real
        assert (preview.snapshot().state != "nothing_to_charge") is charges
        for _ in range(int((ahead[-1][1] - dt_util.utcnow()).total_seconds() // 60) + 2):
            frozen.tick(STEP)
            hass.states.async_set(STATUS, "completed")
            hass.states.async_set(REGISTER, "1004.74", ENERGY, force_update=True)
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
        assert bool(starts) is charges
        assert charges or _told(world) == []


async def test_a_kwh_plan_cleared_for_a_full_car_follows_every_rise_in_room(
    hass: HomeAssistant, transport: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleared plan must not leave the car short: each raised limit plans more (80, 85, then 100 %), also one that
    comes while the plan is being cleared."""
    serve(transport, rising=True)
    with freeze_time(NOW) as frozen:
        controller, preview, world, _car = await _plugged_in_full(
            hass, frozen, real="80", awake=True, read_age=timedelta(hours=2), kwh=10.0
        )
        data = charger_data(hass, "soc_charger")
        limit = [80.0]
        monkeypatch.setattr(data.soc_reader, "vehicle_max_percent", lambda _vehicle: limit[0])
        runner = controller.session_runner
        ended_at = dt_util.utcnow()
        runner.session = runner.session.with_changes(plugged=True, car_ended=CarEnded(at=ended_at))
        controller._plug_in_seen = True  # noqa: SLF001 - the plug-in was seen
        assert controller.plugged_in_since is not None and controller.plugged_in_since <= ended_at

        async def full_level() -> None:
            frozen.tick(timedelta(seconds=30))
            hass.states.async_set(SOC, "80", LEVEL, force_update=True)
            await hass.async_block_till_done()
            await preview.async_recalculate()
            await hass.async_block_till_done()

        def raised(to: float) -> None:
            limit[0] = to
            data.soc_reader._on_reading()  # noqa: SLF001 - as when the car's facts change

        await full_level()
        assert controller.plan is None and preview.snapshot().state == "nothing_to_charge"
        raised(85.0)
        await hass.async_block_till_done()
        first = preview.snapshot().proposal.requested_kwh
        assert controller.plan is not None and 0 < first < 10
        raised(100.0)
        await hass.async_block_till_done()
        assert controller.plan is not None and preview.snapshot().proposal.requested_kwh > first + 5

        # The limit is raised while the clearing waits: the plan is made again once it is done. The answer published
        # last is uncapped (the room is more than the 10 kWh), so it alone would not say to plan again.
        assert not preview.snapshot().room_limited
        limit[0] = 80.0
        clear = controller.async_end_plan_car_full
        cleared: list[bool] = []

        async def slow(read_at: datetime) -> bool:
            if not cleared:
                raised(100.0)
            cleared.append(await clear(read_at))
            return cleared[-1]

        monkeypatch.setattr(controller, "async_end_plan_car_full", slow)
        await full_level()
        assert cleared and cleared[0], "the plan was cleared"
        assert controller.plan is not None and preview.snapshot().state == "proposal_ready"
        assert world.wakes == []


async def test_the_planned_car_is_known_before_the_first_plan(
    hass: HomeAssistant, transport: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(transport, rising=True)
    known: list[str | None] = []
    start = AutoPlannerController.async_start

    async def starting(self: Any) -> None:
        resolver = charger_data(self._hass, self._entry_id).controller._planned_car  # noqa: SLF001
        known.append(None if resolver is None else resolver())
        await start(self)

    monkeypatch.setattr(AutoPlannerController, "async_start", starting)
    with freeze_time(NOW) as frozen:
        _controller, _preview, _world, car = await _plugged_in_full(
            hass, frozen, read_age=timedelta(hours=2), kwh=9.0
        )
    assert known == [car]
