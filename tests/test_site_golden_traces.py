"""The site controller (`site/site_capacity_controller`), pinned before it is split: recorded scenarios that drive the
real controller through Home Assistant (`tests/site_golden.py`), one trace row per step with everything it holds and
shows (the readings key, the site's phases and the dead-phase hold, the regulator's decisions and allocations, the
limiting phase, the import target and the demand ceiling, the commands sent, the evaluation, the overload episodes,
the house now, the diagnostics), compared with `fixtures/site/golden/<scenario>.json`.

Regenerate only on purpose: `SPOTNAV_RECORD_GOLDEN=1 pytest tests/test_site_golden_traces.py`."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant

from custom_components.spotnav.const import (
    CHARGER_PRIORITY_FIRST,
    CHARGER_PRIORITY_LAST,
    SOLAR_PRIORITY_BATTERY_FIRST,
    SOLAR_PRIORITY_CAR_FIRST,
)

from .site_golden import Charger, build, wire

pytestmark = pytest.mark.usefixtures("offline_relay")

#: 2026-11-02 13:00:05 in Stockholm (CET, +01:00).
_START = datetime(2026, 11, 2, 12, 0, 5, tzinfo=timezone.utc)


async def test_three_phase_fuse_overload_and_recovery(hass: HomeAssistant, monkeypatch) -> None:
    """One OCPP car at 16 A behind 20 A: an oven on L1 lowers it, a second load pauses it, and it is resumed once the
    house falls back (after the dwell)."""
    with freeze_time(_START) as frozen:
        world = await build(hass, monkeypatch, frozen, "fuse", [Charger("a")])
        await world.start("a")
        await world.run(4, note="charging")
        world.house_a["L1"] = 8.0
        await world.run(6, note="an oven on L1")
        world.house_a["L1"] = 17.0
        await world.run(6, note="a second load on L1")
        world.house_a["L1"] = 2.0
        await world.run(14, note="the house falls back")
        world.check("three_phase_fuse_overload")


async def test_single_phase_site(hass: HomeAssistant, monkeypatch) -> None:
    """A site measured on L1 alone (a 35 A fuse): a three-phase charger is reckoned on L1, lowered and raised there."""
    with freeze_time(_START) as frozen:
        world = await build(
            hass, monkeypatch, frozen, "single", [Charger("a", phases=1, phase="L1")], fuse_a=35.0, margin_a=1.0,
            site_phases=("L1",), house_a=4.0,
        )
        await world.start("a")
        await world.run(4, note="charging")
        world.house_a["L1"] = 25.0
        await world.run(6, note="the house takes 25 A")
        world.house_a["L1"] = 6.0
        await world.run(10, note="the house falls back")
        world.check("single_phase_site")


async def test_dead_other_phases_are_held_and_released(hass: HomeAssistant, monkeypatch) -> None:
    """A three-phase derived site whose L2 and L3 read no supply: held as single-phase after the hold, an "Automatic"
    single-phase charger followed to L1, and watched on three phases again once L2 reads live."""
    with freeze_time(_START) as frozen:
        world = await build(
            hass, monkeypatch, frozen, "dead", [Charger("a", phases=1, phase=None, draws_on="L1")], fuse_a=25.0,
            house_a={"L1": 3.0, "L2": 0.0, "L3": 0.0}, voltage={"L2": 0.0, "L3": 0.0},
        )
        await world.run(4, 60.0, note="L2 and L3 dead")
        await world.start("a")
        await world.run(4, 60.0, note="charging on L1")
        world.house_a["L1"] = 20.0
        await world.run(3, 30.0, note="an overload on L1")
        world.house_a["L1"] = 3.0
        world.voltage["L2"] = 230.0
        world.house_a["L2"] = 1.0
        await world.run(4, 30.0, note="L2 reads live")
        world.check("dead_phases")


async def test_several_chargers_by_priority(hass: HomeAssistant, monkeypatch) -> None:
    """Three OCPP chargers, first, normal and last: an overload lowers the last one first, and the room comes back in
    the order of priority."""
    with freeze_time(_START) as frozen:
        world = await build(
            hass, monkeypatch, frozen, "prio",
            [Charger("a", priority=CHARGER_PRIORITY_FIRST), Charger("b"), Charger("c", priority=CHARGER_PRIORITY_LAST)],
            fuse_a=50.0, margin_a=1.0, house_a=2.0,
        )
        for key in ("a", "b", "c"):
            await world.start(key, 16)
        await world.run(4, note="three charging")
        world.house_a = {"L1": 20.0, "L2": 12.0, "L3": 6.0}
        await world.run(8, note="the house takes more")
        world.house_a = {"L1": 4.0, "L2": 2.0, "L3": 2.0}
        await world.run(12, note="the house falls back")
        world.check("several_chargers_priority")


async def test_start_and_raise_credits_while_the_chargers_reading_lags(hass: HomeAssistant, monkeypatch) -> None:
    """The car's own reading lags the site's meter by half a minute (OCPP meter values): its start is credited with
    the site's rise, a raise after a lowering with the step, and a house load that comes on with the raise lowers it
    rather than pausing it."""
    with freeze_time(_START) as frozen:
        world = await build(hass, monkeypatch, frozen, "credit", [Charger("a")], fuse_a=20.0, house_a=3.0)
        world.lag["a"] = 4
        await world.start("a")
        await world.run(6, 5.0, note="started, the charger reads nothing yet")
        world.house_a["L1"] = 9.0
        await world.run(4, 5.0, note="a load on L1")
        world.house_a["L1"] = 3.0
        await world.run(14, 5.0, note="the load ends")
        world.lag["a"] = 6
        world.house_a = {"L1": 3.0, "L2": 3.0, "L3": 3.0}
        await world.run(2, 5.0, note="raised, the reading lags")
        world.house_a["L1"] = 7.0
        await world.run(8, 5.0, note="a heater on L1 with the raise")
        world.check("start_and_raise_credit")


async def test_import_target_hold_and_pause(hass: HomeAssistant, monkeypatch) -> None:
    """A 6 kW import target from the top of an hour: the car is held under it, paused once the house leaves it no room
    until the next clock hour, and resumed in the next hour."""
    with freeze_time(datetime(2026, 11, 2, 12, 0, 5, tzinfo=timezone.utc)) as frozen:
        world = await build(
            hass, monkeypatch, frozen, "target", [Charger("a")], fuse_a=25.0, house_a=1000.0 / (3 * 230.0),
            import_target_kw=6.0,
        )
        await world.start("a")
        await world.run(15, 60.0, note="held under the target")
        world.house_a = dict.fromkeys(("L1", "L2", "L3"), 5000.0 / (3 * 230.0))
        await world.run(8, 60.0, note="the house takes 5 kW")
        world.house_a = dict.fromkeys(("L1", "L2", "L3"), 1000.0 / (3 * 230.0))
        await world.run(42, 60.0, note="the house falls back, into the next hour")
        world.check("import_target_hold")


async def test_switch_only_charger(hass: HomeAssistant, monkeypatch) -> None:
    """An OCPP charger beside a plain switch charger (10 A): an overload pauses the switch one, which is resumed whole
    once every phase has room for it."""
    with freeze_time(_START) as frozen:
        world = await build(
            hass, monkeypatch, frozen, "switched", [Charger("a"), Charger("b", kind="switch", switched_a=10.0)],
            fuse_a=25.0,
        )
        await world.start("a", 10)
        await world.start("b", 10)
        await world.run(4, note="both charging")
        world.house_a = {"L1": 12.0, "L2": 4.0, "L3": 4.0}
        await world.run(8, note="an overload on L1")
        world.house_a = dict.fromkeys(("L1", "L2", "L3"), 2.0)
        await world.run(14, note="room again")
        world.check("switch_only")


async def test_charger_unavailable_and_flapping(hass: HomeAssistant, monkeypatch) -> None:
    """A charger whose own current reads unavailable, idle and then charging, flapping; and a charger whose entry is
    unloaded and set up again."""
    with freeze_time(_START) as frozen:
        world = await build(hass, monkeypatch, frozen, "flap", [Charger("a"), Charger("b")], fuse_a=25.0)
        world.charger_unavailable.add("a")
        await world.run(3, note="idle, its reading unavailable")
        await world.start("a", 12)
        await world.run(3, note="charging, its reading unavailable")
        for index in range(6):
            if index % 2:
                world.charger_unavailable.add("a")
            else:
                world.charger_unavailable.discard("a")
            await world.step(note="flapping")
        world.charger_unavailable.discard("a")
        await world.start("b", 12)
        await world.run(2, note="both charging")
        assert await hass.config_entries.async_unload(world.entries["b"].entry_id)
        await hass.async_block_till_done()
        world.house_a["L1"] = 14.0
        await world.run(4, note="b unloaded, an overload")
        assert await hass.config_entries.async_setup(world.entries["b"].entry_id)
        await hass.async_block_till_done()
        world.house_a["L1"] = 2.0
        await world.run(4, note="b set up again")
        world.check("charger_unavailable")


async def test_measurement_lost_and_back(hass: HomeAssistant, monkeypatch) -> None:
    """The meter reads unavailable for two minutes: the car is held at its minimum after the grace, and regulated
    again once the meter is back."""
    with freeze_time(_START) as frozen:
        world = await build(hass, monkeypatch, frozen, "lost", [Charger("a")], fuse_a=25.0)
        await world.start("a")
        await world.run(3, note="charging")
        world.meter_unavailable = True
        await world.run(10, 15.0, note="the meter is lost")
        world.meter_unavailable = False
        await world.run(8, note="the meter is back")
        world.check("measurement_lost")


@pytest.mark.parametrize("priority", [SOLAR_PRIORITY_CAR_FIRST, SOLAR_PRIORITY_BATTERY_FIRST])
async def test_battery_on_the_fuse_and_solar_priority(hass: HomeAssistant, monkeypatch, priority: str) -> None:
    """A home battery charging from the grid at the fuse, yield stepping on: under `car_first` the band and the probe,
    under `battery_first` the car yields; then the battery gives way, then the sun (an export) leaves room."""
    with freeze_time(_START) as frozen:
        world = await build(
            hass, monkeypatch, frozen, f"batt_{priority}", [Charger("a")], fuse_a=25.0, house_a=2.0, battery_w=0.0,
            yield_stepping=True, solar_priority=priority,
        )
        await world.start("a")
        await world.run(4, note="charging")
        world.battery_w = 5000.0
        world.house_a = dict.fromkeys(("L1", "L2", "L3"), 2.0 + 5000.0 / (3 * 230.0))
        await world.run(10, note="the battery charges at 5 kW")
        world.battery_w = 1000.0
        world.house_a = dict.fromkeys(("L1", "L2", "L3"), 2.0 + 1000.0 / (3 * 230.0))
        await world.run(8, note="the battery gives way")
        world.battery_w = 0.0
        world.house_a = dict.fromkeys(("L1", "L2", "L3"), -6.0)
        await world.run(8, note="the sun exports")
        world.check(f"battery_{priority}")


async def test_restart_restores_what_was_kept(hass: HomeAssistant, monkeypatch) -> None:
    """A site set up on stores an earlier run left (a person's set-aside of the import target, a grid sign's tally),
    a charge already running; then the site entry reloaded mid-charge."""
    with freeze_time(_START) as frozen:
        hass.states.async_set("switch.restart_a", "on")
        world = await build(
            hass, monkeypatch, frozen, "restart", [Charger("a")], fuse_a=25.0, import_target_kw=6.0,
            stored={
                "import_target_release": {
                    "released": {"restart_a": "until_unplug/2026-11-02T11:00:00+00:00"},
                    "acknowledged": {"restart_a": {"departure": "2026-11-02T18:00:00+00:00", "choice": "takes_what_fits"}},
                    "later": {"restart_a": {"from": "2026-11-02T18:00:00+00:00", "to": "2026-11-02T20:00:00+00:00"}},
                },
            },
        )
        await world.run(2, note="running on what was kept")
        await world.start("a")
        await world.run(4, note="started")
        assert await hass.config_entries.async_reload(world.site_entry.entry_id)
        await hass.async_block_till_done()
        wire(world)
        await world.record("reloaded")
        world.house_a["L2"] = 15.0
        await world.run(8, note="an overload after the reload")
        world.check("restart_restore")


async def test_recompute_coalescing_on_the_sites_own_listeners(hass: HomeAssistant, monkeypatch) -> None:
    """The site driven by its own state listeners: the meter's phases written one at a time recompute once per turn
    of the event loop, and at once while the site is over its limit."""
    with freeze_time(_START) as frozen:
        world = await build(hass, monkeypatch, frozen, "coalesce", [Charger("a")], fuse_a=25.0, listeners=True)
        controller = world.controller
        counted: list[int] = [0]
        original = type(controller)._recompute

        def recompute(self, *args, **kwargs):
            counted[0] += 1
            return original(self, *args, **kwargs)

        monkeypatch.setattr(type(controller), "_recompute", recompute)
        await world.start("a")
        for note, house in (("charging", 2.0), ("an overload on L1", 14.0), ("room again", 2.0)):
            world.house_a["L1"] = house
            for _ in range(5):
                await world.step(note=note)
                world.trace[-1]["recomputes"] = counted[0]
                counted[0] = 0
        frozen.tick(timedelta(seconds=1))
        world.check("recompute_coalescing")


async def test_demand_ceiling_and_import_target_from_the_grid_meter(hass: HomeAssistant, freezer) -> None:
    """The pilot's site with a demand charge of two parts (`tests/test_demand_site.py`): the hour tracker, the import
    target and the demand ceiling as an hour and a half pass."""
    from custom_components.spotnav.diagnostics import entry_diagnostics

    from .site_golden import DIAGNOSTICS_KEYS, plain
    from .test_demand_site import pilot_site, run
    from .world import controller_of

    site = await pilot_site(hass, freezer, import_target_kw=6.0)
    trace = []
    for minutes, watts in ((30, 4000.0), (30, 7000.0), (30, 3000.0)):
        for _ in range(3):
            await run(hass, freezer, minutes // 3, watts)
            controller = controller_of(hass, site.entry_id)
            diagnostics = entry_diagnostics(hass, site)
            trace.append(
                plain(
                    {
                        "at": controller.demand.now(),
                        "result": controller.result,
                        "decisions": controller.regulator_decisions,
                        "import_target": controller.import_target_snapshot(),
                        "import_target_row": controller.import_target_row(),
                        "demand_ceiling": controller.demand_ceiling.as_dict(),
                        "evaluation": controller.evaluation,
                        "diagnostics": {key: diagnostics.get(key) for key in DIAGNOSTICS_KEYS},
                    }
                )
            )
    from .site_golden import World

    holder = World(hass=hass, name="pilot", frozen=freezer, chargers={}, site_phases=(), house_a={})
    holder.trace = trace
    holder.check("demand_ceiling")


async def test_solar_surplus_with_a_battery(hass: HomeAssistant, monkeypatch) -> None:
    """A charger on the sun (`solar_setup`) with a home battery on the site: a charge the charger began by itself on
    the battery is stopped, then exports and imports come and go with the battery charging and discharging; the site
    re-renders for each solar verdict (`notify_solar_surplus_changed`)."""
    from .site_golden import PHASES, World
    from .world import controller_of, solar_setup, tick_site

    with freeze_time(_START) as frozen:
        hass.states.async_set("sensor.solar_battery_power", "0", {"unit_of_measurement": "W"})
        _charger, site_entry, _charging, _coordinator, clock, turn_on, turn_off = await solar_setup(
            hass, battery_entity="sensor.solar_battery_power"
        )
        controller = controller_of(hass, site_entry.entry_id)
        world = World(hass=hass, name="solar", frozen=frozen, chargers={}, site_phases=PHASES, house_a={})
        world.site_entry = site_entry
        ons = offs = 0
        delivered = 15.7
        hass.states.async_set("switch.solar_charger", "on")
        for note, watts, battery_w, steps in (
            ("began by itself on the battery", 0.0, -8000.0, 4),
            ("an export", -2500.0, 0.0, 8),
            ("a large export, the battery charging", -4000.0, 2000.0, 8),
            ("the export falls", -300.0, 0.0, 6),
            ("an import", 900.0, -500.0, 6),
        ):
            for index in range(steps):
                frozen.tick(timedelta(seconds=30))
                clock.value += 30.0
                for phase in ("l1", "l2", "l3"):
                    for entity, value, unit in (("power", watts, "W"), ("reactive", 0.0, "var"), ("voltage", 230.0, "V")):
                        hass.states.async_set(
                            f"sensor.solar_site_{entity}_{phase}", str(value), {"unit_of_measurement": unit},
                            force_update=True,
                        )
                hass.states.async_set("sensor.solar_battery_power", str(battery_w), {"unit_of_measurement": "W"})
                for phase in ("l1", "l2", "l3"):
                    hass.states.async_set(
                        f"sensor.solar_charger_{phase}", str(delivered), {"unit_of_measurement": "A"},
                        force_update=True,
                    )
                await tick_site(hass, controller)
                if len(turn_on) > ons:
                    ons = len(turn_on)
                    world.calls.append(["switch.turn_on", len(turn_on)])
                    hass.states.async_set("switch.solar_charger", "on")
                    delivered = 6.0
                if len(turn_off) > offs:
                    offs = len(turn_off)
                    world.calls.append(["switch.turn_off", len(turn_off)])
                    hass.states.async_set("switch.solar_charger", "off")
                    delivered = 0.0
                await hass.async_block_till_done()
                await world.record(note if index == 0 else None)
        world.check("solar_surplus")
