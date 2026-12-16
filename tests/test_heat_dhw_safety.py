"""The hot water's safety review fixes (`plans/review_dhw_2026-11-19.md`): each finding reproduced on the pilot's
site, then held."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.heat.adapters import CTC_BMS, MYUPLINK, NIBE_F
from custom_components.spotnav.heat.dhw_ledger import SOURCE_PLAN

from .test_heat_dhw_runtime import LUX, LUX_OPTIONS, Writes, _live_pick, _open_gate, _pump, _quick_read_back, _site, settle  # noqa: F401 - the autouse fixture

pytestmark = pytest.mark.usefixtures("offline_relay")

CTC = "number.ctc_extra_hot_water_1006"
CLOUD = "switch.f730_temporary_lux_50004"


def _fuse(monkeypatch: pytest.MonkeyPatch, hot_water: Any, state: str, measured: dict, estimated: dict | None = None) -> None:
    from types import SimpleNamespace

    phases = ("l1", "l2", "l3")
    result = SimpleNamespace(
        state=state,
        measured_margin_a={phase: measured.get(phase) for phase in phases},
        estimated_headroom_if_battery_yields_a={phase: (estimated or {}).get(phase) for phase in phases},
    )
    monkeypatch.setattr(hot_water, "_site_result", lambda: result)


async def _live(hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch, pump: Any, **heat: Any) -> tuple[Any, Any, datetime]:
    """A site steering its hot water live, a pick due now, the meter fresh and room on the fuse."""
    site, controller = await _site(hass, freezer, monkeypatch, pump, control_enabled=True, **heat)
    hot_water = controller.heat_shadow.hot_water
    monkeypatch.setattr(hot_water, "_meter_fresh", lambda _now: True)
    monkeypatch.setattr(hot_water, "_meter_found", lambda: True)
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    now = controller.demand.now()
    _open_gate(hot_water, now.astimezone(hot_water.zone).date())
    pick = _live_pick(hot_water, now, timedelta(0))
    hot_water.picks = [pick]
    return controller, hot_water, max(now, pick.start)


# ---- B1: a planned boost never writes over a boost already running


@pytest.mark.parametrize(
    ("adapter", "entity_id", "value", "attributes"),
    [
        (NIBE_F, LUX, "3 hrs", {"options": LUX_OPTIONS}),
        (CTC_BMS, CTC, "3", {}),
        (MYUPLINK, CLOUD, "on", {}),
    ],
)
async def test_b1_a_running_boost_is_never_written_over(
    hass: HomeAssistant, freezer, monkeypatch, adapter: Any, entity_id: str, value: str, attributes: dict[str, Any]
) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(adapter, entity_id))
    hass.states.async_set(entity_id, value, attributes)
    writes = Writes(hass)
    hot_water.tick(at)
    await settle(hass)
    assert writes.calls == []
    # The peak counts as filled: not tried again, no budget spent, not SpotNav's to shed.
    record = hot_water.days[hot_water.picks[0].peak.astimezone(hot_water.zone).date().isoformat()]
    assert record["filled"] == [hot_water.picks[0].peak.isoformat()] and record["live"] == []
    assert hot_water.ledger.used_on(at.astimezone(hot_water.zone).date(), hot_water.zone, SOURCE_PLAN) == 0
    assert hot_water.boost()["source"] == "user"
    hot_water.tick(at + timedelta(minutes=2))
    await settle(hass)
    assert writes.calls == []
    # Nor is it counted as SpotNav's in what the plans see.
    hot_water._delta_key = None  # noqa: SLF001
    assert hot_water.forecast_delta(at) == {}


async def test_b1_no_planned_boost_while_the_pump_makes_hot_water(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    monkeypatch.setattr(hot_water, "making_now", lambda: True)
    writes = Writes(hass)
    hot_water.tick(at)
    await settle(hass)
    assert writes.calls == []


# ---- B2: the safety reasons are computed at the start, on every path


OUTDOOR = "sensor.ute"
ROOM = "sensor.vardagsrum"


@pytest.mark.parametrize(
    ("outdoor", "room", "reason"),
    [("-18.0", "21.0", "too_cold"), ("4.0", "19.0", "room_cold"), ("4.0", "unavailable", "stale")],
)
async def test_b2_a_safety_reason_holds_a_boost_without_a_steered_contact(
    hass: HomeAssistant, freezer, monkeypatch, outdoor: str, room: str, reason: str
) -> None:
    """A cloud pump with no relay: the heat control never runs, so its cached safety stays empty; the boost's own
    check still finds the reason."""
    hass.states.async_set(OUTDOOR, outdoor, {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set(ROOM, room, {"unit_of_measurement": "°C", "device_class": "temperature"})
    controller, hot_water, at = await _live(
        hass, freezer, monkeypatch, _pump(MYUPLINK, CLOUD), outdoor_sensor=OUTDOOR, indoor_sensors=[ROOM]
    )
    hass.states.async_set(CLOUD, "off")
    writes = Writes(hass)
    assert controller.heat_shadow.control.safety is None
    assert controller.heat_shadow.control.safety_now(controller.heat_shadow.config(), at) == reason
    hot_water.tick(at)
    await settle(hass)
    assert writes.calls == []
    # Good readings: it starts.
    hass.states.async_set(OUTDOOR, "4.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set(ROOM, "21.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hot_water.tick(at + timedelta(minutes=1))
    await settle(hass)
    assert writes.calls == [("switch", "turn_on", {"entity_id": CLOUD})]


async def test_b2_an_old_cached_reason_does_not_hold_a_boost(hass: HomeAssistant, freezer, monkeypatch) -> None:
    hass.states.async_set(OUTDOOR, "4.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(MYUPLINK, CLOUD), outdoor_sensor=OUTDOOR)
    hass.states.async_set(CLOUD, "off")
    controller.heat_shadow.control.safety = "too_cold"
    writes = Writes(hass)
    hot_water.tick(at)
    await settle(hass)
    assert writes.calls == [("switch", "turn_on", {"entity_id": CLOUD})]


# ---- S7: a boost's owner is kept in the ledger, across a restart and a ticking timer


async def test_s7_ownership_survives_a_restart_and_a_counting_timer(hass: HomeAssistant, freezer, monkeypatch) -> None:
    import json

    from custom_components.spotnav.heat import dhw_runtime

    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(CTC_BMS, CTC))
    hass.states.async_set(CTC, "0")
    Writes(hass)
    hot_water.tick(at)
    await settle(hass)
    assert hot_water.boost()["source"] == "plan"
    # The timer counts down, long after the write: still SpotNav's.
    freezer.tick(timedelta(minutes=25))
    hass.states.async_set(CTC, "0.6")
    assert hot_water.boost()["source"] == "plan"
    # Home Assistant restarts: the kept ledger still says whose it is, and the picks are kept too.
    again = dhw_runtime.HotWater(hass, controller.heat_shadow)
    again.restore(json.loads(json.dumps(hot_water.stored())))
    monkeypatch.setattr(again, "_meter_fresh", lambda _now: True)
    monkeypatch.setattr(again, "_meter_found", lambda: True)
    assert again.picks == hot_water.picks
    controller.heat_shadow.hot_water = again
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set(CTC, "0.5")
    assert again.boost()["source"] == "plan"
    assert controller.heat_shadow.control._boost_source(controller.heat_shadow.config()) == "plan"  # noqa: SLF001
    # It ends; the household's next boost is theirs.
    hass.states.async_set(CTC, "0")
    again.tick(at + timedelta(minutes=40))
    hass.states.async_set(CTC, "2")
    assert again.boost()["source"] == "user"


# ---- S1: the button's pulse ends a held block at once, and keeps it from starting, for the run's length


async def test_s1_a_pulse_ends_a_held_block_until_the_run_is_over(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from custom_components.spotnav.heat import dhw_runtime

    from .test_heat_control import MIN, _running

    monkeypatch.setattr(dhw_runtime, "PULSE", timedelta(seconds=0))

    async def no_pause(_seconds: float) -> None:
        return None

    monkeypatch.setattr(dhw_runtime, "_pause", no_pause)
    _site_, control, relay, now = await _running(hass, freezer, 0, 1, hot_water_entity="switch.vv_puls")
    hot_water = control.shadow.hot_water
    monkeypatch.setattr(hot_water, "making_now", lambda: False)
    await control.async_look(now)
    assert relay.calls == ["on"] and control.held
    # The pulse is on for two seconds only: the control never sees the switch on.
    hass.states.async_set("switch.vv_puls", "off")
    error, _boost = await hot_water.async_press("start", now + MIN)
    await settle(hass)
    assert error is None
    # The ledger says a run was asked for: the block opens at the next look.
    await control.async_look(now + 2 * MIN)
    assert relay.calls == ["on", "off"] and control.boost_source == "user"
    # ...and no block starts while the run may still be coming or going.
    await control.async_look(now + 20 * MIN)
    assert relay.calls == ["on", "off"]
    # The meter shows the run, then its end: the block may come back.
    monkeypatch.setattr(hot_water, "making_now", lambda: True)
    hot_water.tick(now + 21 * MIN)
    monkeypatch.setattr(hot_water, "making_now", lambda: False)
    hot_water.tick(now + 40 * MIN)
    assert hot_water.pulse_owner(now + 40 * MIN) is None


# ---- S2: the live fuse check fails closed, counts what a battery would yield, and keeps the import target


async def _fuse_site(hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, datetime, Writes]:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    return controller, hot_water, at, Writes(hass)


@pytest.mark.parametrize(
    ("state", "measured", "estimated", "starts"),
    [
        ("observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0}, None, True),
        # Unknown phases: fail closed.
        ("observing", {"l1": 20.0, "l2": None, "l3": 20.0}, None, False),
        ("observing", {}, None, False),
        # A stale meter: the cars are in their failsafe; no boost either.
        ("stale_measurements", {"l1": 20.0, "l2": 20.0, "l3": 20.0}, None, False),
        # A battery charging in its own mode is no room: only SpotNav's own charge yields (`test_fuse_b1_*`).
        ("observing", {"l1": 0.5, "l2": 0.5, "l3": 0.5}, {"l1": 18.0, "l2": 18.0, "l3": 18.0}, False),
    ],
)
async def test_s2_the_fuse_check_fails_closed_and_counts_the_battery(
    hass: HomeAssistant, freezer, monkeypatch, state: str, measured: dict, estimated: dict | None, starts: bool
) -> None:
    controller, hot_water, at, writes = await _fuse_site(hass, freezer, monkeypatch)
    _fuse(monkeypatch, hot_water, state, measured, estimated)
    hot_water.tick(at)
    await settle(hass)
    assert bool(writes.calls) is starts


async def test_s2_a_stale_meter_holds_a_boost(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at, writes = await _fuse_site(hass, freezer, monkeypatch)
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    monkeypatch.setattr(hot_water, "_meter_fresh", lambda _now: False)
    monkeypatch.setattr(hot_water, "_meter_found", lambda: True)
    hot_water.tick(at)
    await settle(hass)
    assert writes.calls == []


async def test_s2_the_import_target_holds_a_boost(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at, writes = await _fuse_site(hass, freezer, monkeypatch)
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    site = controller
    monkeypatch.setattr(site, "_import_target_kw", lambda: 6.0)
    monkeypatch.setattr(site, "effective_import_target_kw", lambda set_kw: set_kw)
    monkeypatch.setattr(hot_water, "_grid_kw", lambda: 3.5)
    hot_water.tick(at)
    await settle(hass)
    assert writes.calls == []
    monkeypatch.setattr(hot_water, "_grid_kw", lambda: 1.0)
    hot_water.tick(at + timedelta(minutes=1))
    await settle(hass)
    assert len(writes.calls) == 1




# ---- S3: the button refuses only while a phase is already over the fuse


async def test_s3_the_button_refuses_only_over_the_fuse(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    writes = Writes(hass)
    _fuse(monkeypatch, hot_water, "observing", {"l1": -3.0, "l2": 10.0, "l3": 10.0})
    answer = (await press(hass, "start", site_id=site.entry_id))["result"]
    assert answer["error"] == "spotnav_no_headroom" and writes.calls == []
    # A refused press does not count toward the rate limit; a tight margin is still the household's to use.
    _fuse(monkeypatch, hot_water, "observing", {"l1": 1.0, "l2": 10.0, "l3": 10.0})
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    assert len(writes.calls) == 1


async def test_s3_unknown_margins_do_not_refuse_the_button(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    writes = Writes(hass)
    _fuse(monkeypatch, controller.heat_shadow.hot_water, "stale_measurements", {})
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    assert len(writes.calls) == 1


# ---- S4: a pulse is read back by the meter's run; a pulse relay left on is opened at the start

PULSE_SWITCH = "switch.larm_utgang_2"


async def test_s4_a_pulse_is_read_back_by_the_meters_run(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    Writes(hass)
    making = {"now": False}
    monkeypatch.setattr(hot_water, "making_now", lambda: making["now"])
    now = controller.demand.now()
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    entry = hot_water.ledger.last()
    assert entry.read_back is None and hot_water.boost(now)["state"] == "starting"
    # The meter shows the run: read back.
    making["now"] = True
    hot_water.tick(now + timedelta(minutes=2))
    assert hot_water.ledger.last().read_back is True
    assert hot_water.boost(now + timedelta(minutes=2))["state"] == "running"
    # A second press later that brings no run: not read back after ten minutes, and failed.
    making["now"] = False
    hot_water.tick(now + timedelta(minutes=30))
    freezer.tick(timedelta(minutes=31))
    later = controller.demand.now()
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    hot_water.tick(later + timedelta(minutes=11))
    assert hot_water.ledger.last().read_back is False
    assert hot_water.boost(later + timedelta(minutes=11))["state"] == "failed"


async def test_s4_a_planned_pulse_without_a_run_is_tried_once_more_then_ends_the_day(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, None, hot_water_entity=PULSE_SWITCH)
    hass.states.async_set(PULSE_SWITCH, "off")
    monkeypatch.setattr(hot_water, "making_now", lambda: False)
    monkeypatch.setattr(hot_water, "_data_fresh", lambda _now: True)
    writes = Writes(hass)
    hot_water.tick(at)
    await settle(hass)
    assert len(writes.calls) == 2  # on, off
    record = hot_water.days[hot_water.picks[0].peak.astimezone(hot_water.zone).date().isoformat()]
    assert record["live"] == []
    hot_water.tick(at + timedelta(minutes=11))
    await settle(hass)
    assert hot_water.ended_day is None and record["live"] == []
    # Tried once more (it is still within the pick's start window when the retry comes due).
    from dataclasses import replace

    first = hot_water.picks[0]
    hot_water.picks = [replace(first, start=at + timedelta(minutes=12), end=at + timedelta(minutes=42))]
    hot_water.tick(at + timedelta(minutes=16))
    await settle(hass)
    assert len(writes.calls) == 4
    hot_water.tick(at + timedelta(minutes=27))
    await settle(hass)
    assert hot_water.ended_day == at.astimezone(hot_water.zone).date().isoformat()


async def test_s4_a_pulse_relay_left_on_is_opened_at_the_start(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from custom_components.spotnav.heat.dhw_ledger import SOURCE_BUTTON, Entry

    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    hot_water = controller.heat_shadow.hot_water
    writes = Writes(hass)
    hot_water.ledger.add(Entry(PULSE_SWITCH, "turn_on", controller.demand.now(), SOURCE_BUTTON, found_off=True))
    hass.states.async_set(PULSE_SWITCH, "on")
    await hot_water.async_start()
    assert writes.calls == [("switch", "turn_off", {"entity_id": PULSE_SWITCH})]
    # A switch SpotNav never pulsed is left alone.
    hot_water.ledger.entries = []
    writes.calls.clear()
    hass.states.async_set(PULSE_SWITCH, "on")
    await hot_water.async_start()
    assert writes.calls == []


# ---- A pulse never leaves a load off that was on (field report 2026-11-22: a water heater's contactor, normally on,
# picked as the hot-water pulse input; one press switched it off for the night)

HEATER = "switch.shellypro3em_water_heater"


async def test_the_field_case_a_switch_found_on_is_never_pulsed_or_turned_off(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=HEATER)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(HEATER, "on")
    writes = Writes(hass)
    now = controller.demand.now()
    answer = await press(hass, "start", site_id=site.entry_id)
    assert answer["result"]["ok"] is True
    # Nothing written: the water heater stays on, and the press shows failed.
    assert writes.calls == [] and hass.states.get(HEATER).state == "on"
    entry = hot_water.ledger.last()
    assert (entry.value, entry.read_back, entry.found_off) == ("not_written", False, False)
    assert hot_water.boost(now)["state"] == "failed"
    # Hours of looks, and a restart: never turned off.
    for minutes in (2, 30, 90):
        freezer.tick(timedelta(minutes=minutes))
        hot_water.tick(controller.demand.now())
        await settle(hass)
    await hot_water.async_start()
    await settle(hass)
    assert writes.calls == [] and hass.states.get(HEATER).state == "on"


async def test_the_field_case_a_switch_turned_on_by_hand_after_an_old_pulse_stays_on(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from custom_components.spotnav.heat.dhw_ledger import Ledger

    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=HEATER)
    hot_water = controller.heat_shadow.hot_water
    now = controller.demand.now()
    # The pulse kept before the fix (no `found_off`): it switched the water heater off; turned on again by hand.
    hot_water.ledger = Ledger.from_stored(
        [{"entity_id": HEATER, "value": "turn_on", "at": now.isoformat(), "source": "button", "read_back": False, "ended": None}]
    )
    assert hot_water.ledger.last().found_off is False
    freezer.tick(timedelta(minutes=5))
    hass.states.async_set(HEATER, "on")
    writes = Writes(hass)
    freezer.tick(timedelta(minutes=2))
    hot_water.tick(controller.demand.now())
    await settle(hass)
    await hot_water.async_start()
    await settle(hass)
    assert writes.calls == [] and hass.states.get(HEATER).state == "on"


async def test_a_planned_pulse_on_a_switch_found_on_writes_nothing(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, None, hot_water_entity=HEATER)
    hass.states.async_set(HEATER, "on")
    monkeypatch.setattr(hot_water, "making_now", lambda: False)
    monkeypatch.setattr(hot_water, "_data_fresh", lambda _now: True)
    writes = Writes(hass)
    hot_water.tick(at)
    await settle(hass)
    assert writes.calls == [] and hass.states.get(HEATER).state == "on"
    assert hot_water.ledger.last().value == "not_written"


async def test_a_pulse_switch_turned_on_by_hand_after_the_pulse_is_left_on(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    writes = Writes(hass)
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    assert [service for _, service, _ in writes.calls] == ["turn_on", "turn_off"]
    assert hot_water.ledger.last().found_off is True
    # A look reads the switch off after the pulse: its off is no longer owed.
    freezer.tick(timedelta(minutes=1))
    hot_water.tick(controller.demand.now())
    await settle(hass)
    assert hot_water.pulse_owed == {}
    # Turned on by hand well after the pulse: not the pulse's own, left alone.
    freezer.tick(timedelta(minutes=30))
    hass.states.async_set(PULSE_SWITCH, "on")
    freezer.tick(timedelta(minutes=2))
    hot_water.tick(controller.demand.now())
    await settle(hass)
    assert len(writes.calls) == 2 and hass.states.get(PULSE_SWITCH).state == "on"


# ---- S5: a boost not verified to end by itself: the button only, with a backstop stop

HEISHA = "switch.aquarea_force_dhw"


async def test_s5_an_unverified_boost_is_the_buttons_only_and_is_stopped_after_its_run(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from custom_components.spotnav.heat.adapters import HEISHAMON

    from .test_heat_dhw_runtime import press

    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(HEISHAMON, HEISHA))
    hass.states.async_set(HEISHA, "off")
    writes = Writes(hass)
    assert hot_water.route().verified is False
    # No planned boost on it: not planned, not written.
    hot_water.tick(at)
    await settle(hass)
    assert writes.calls == []
    hot_water._plan(at)  # noqa: SLF001
    assert hot_water.picks == []
    assert hot_water.level(controller.heat_shadow.config(), hot_water.route()) is None
    # The button may start it; SpotNav stops it once its run should be over.
    site = hass.config_entries.async_entries("spotnav")
    entry_id = next(entry.entry_id for entry in site if entry.data.get("heat") is not None)
    assert (await press(hass, "start", site_id=entry_id))["result"]["ok"] is True
    assert writes.calls == [("switch", "turn_on", {"entity_id": HEISHA})]
    started = hot_water.ledger.last().at
    hot_water.run_len = timedelta(minutes=30)
    hot_water.tick(started + timedelta(minutes=40))
    await settle(hass)
    assert len(writes.calls) == 1
    hot_water.tick(started + timedelta(minutes=46))
    await settle(hass)
    assert writes.calls[-1] == ("switch", "turn_off", {"entity_id": HEISHA})
    # Once: it reads off and is the button's no more.
    hot_water.tick(started + timedelta(minutes=48))
    await settle(hass)
    assert len(writes.calls) == 2


# ---- S6: the gate stays open while steering; only misses close it


async def test_s6_the_gate_stays_open_through_live_weeks_and_closes_on_misses(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from datetime import date

    site, controller = await _site(hass, freezer, monkeypatch, _pump(NIBE_F, LUX), control_enabled=True)
    hot_water = controller.heat_shadow.hot_water
    now = controller.demand.now()
    today = now.astimezone(hot_water.zone).date()
    _open_gate(hot_water, today)
    await hot_water._async_review(now)  # noqa: SLF001 - latches the opening
    assert hot_water.gate_state()["open"] and hot_water.opened == today.isoformat()
    # Five weeks of steering later: the shadow days are trimmed away, the gate stays open.
    hot_water.days = {}
    for index in range(1, 36):
        day = today + timedelta(days=index)
        hot_water.days[day.isoformat()] = {
            "peaks": [], "picks": {}, "live": ["x"], "filled": [],
            "review": {"date": day.isoformat(), "mode": "live", "hits": 2, "peaks": 2, "saved": 5.0, "misses": 0},
        }
    later = now + timedelta(days=36)
    await hot_water._async_review(later)  # noqa: SLF001
    assert hot_water.gate_state()["open"] is True
    # Three misses in a week: back to shadow, once.
    for index in (33, 34, 35):
        hot_water.days[(today + timedelta(days=index)).isoformat()]["review"]["misses"] = 1
    await hot_water._async_review(later)  # noqa: SLF001
    state = hot_water.gate_state()
    assert state["open"] is False and state["backed_off"] == later.astimezone(hot_water.zone).date().isoformat()
    assert hot_water.opened is None
    assert isinstance(date.fromisoformat(hot_water.gate_since), date)


# ---- S8: the learned house profile already holds the live boosts: the change fades as it learns them


async def test_s8_the_forecast_change_fades_with_the_live_days_learned(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from custom_components.spotnav.heat.dhw_runtime import learned_live_share

    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hot_water.picks = [_live_pick(hot_water, at, timedelta(hours=2))]
    hot_water.boost_kw = 3.0
    hot_water.run_len = timedelta(minutes=30)
    start = hot_water.picks[0].start
    full = hot_water.forecast_delta(at)[start]
    assert full == pytest.approx(1.5)
    today = at.astimezone(hot_water.zone).date()
    for index in range(1, 15):
        day = (today - timedelta(days=index)).isoformat()
        hot_water.days.setdefault(day, {"peaks": [], "picks": {}, "live": [], "filled": [], "review": None})["live"] = ["x"]
    share = learned_live_share(hot_water.days, today)
    assert 0.4 < share < 0.6
    hot_water._delta_key = None  # noqa: SLF001
    assert hot_water.forecast_delta(at)[start] == pytest.approx(full * (1 - share))


async def test_s8_a_skipped_pick_leaves_the_forecast(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    pick = _live_pick(hot_water, at, timedelta(0))
    hot_water.picks = [pick]
    assert hot_water.forecast_delta(pick.start + timedelta(minutes=5))
    # Its start window passed without a write (the fuse, a safety reason): no longer counted.
    hot_water._delta_key = None  # noqa: SLF001
    assert hot_water.forecast_delta(pick.start + timedelta(minutes=11)) == {}


# ---- NITs: a failed press is no start, a failed shed is tried again, the pending write ends with the site


async def test_nit_a_failed_press_does_not_hold_the_next(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, _pump(CTC_BMS, CTC))
    hass.states.async_set(CTC, "0")
    writes = Writes(hass, seen=False)
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    assert controller.heat_shadow.hot_water.boost()["state"] == "failed"
    writes.seen = True
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    assert len(writes.calls) == 2


async def test_nit_a_failed_shed_is_tried_again(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    writes = Writes(hass)
    hot_water.tick(at)
    await settle(hass)
    assert len(writes.calls) == 1
    _fuse(monkeypatch, hot_water, "observing", {"l1": -2.0, "l2": 10.0, "l3": 10.0})
    writes.fail = True
    for minute in (1, 2):
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert hot_water.shed_day is None
    writes.fail = False
    for minute in (3, 4):
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert writes.calls[-1] == ("select", "select_option", {"entity_id": LUX, "option": "Off"})
    assert hot_water.shed_day is not None


async def test_nit_the_pending_write_ends_with_the_site(hass: HomeAssistant, freezer, monkeypatch) -> None:
    import asyncio

    site, controller = await _site(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hot_water = controller.heat_shadow.hot_water

    async def forever() -> None:
        await asyncio.Event().wait()

    hot_water._pending = hass.async_create_background_task(forever(), "test pending")  # noqa: SLF001
    await controller.heat_shadow.async_shutdown()
    await asyncio.sleep(0)
    assert hot_water._pending.cancelled() or hot_water._pending.done()  # noqa: SLF001


# ---- A hung pump integration: each write is given up on, so a later shed, backstop or press still runs
# (`pytest.ini`'s timeout ends a test whose call is never given up on).


class Hangs(Writes):
    """`Writes` whose calls never answer while `hang` is set (`True`, or the services that hang): a Modbus or cloud
    integration that hangs. The test's clock is frozen: a hung call moves it on past `CALL_TIMEOUT_S`, so the timeout
    is due."""

    def __init__(self, hass: HomeAssistant, freezer: Any) -> None:
        self.hang: bool | set[str] = False
        #: A hung call's write lands all the same (the integration applied it and never answered).
        self.lands = False
        self.freezer = freezer
        super().__init__(hass)
        for domain, service in (
            ("switch", "turn_on"), ("switch", "turn_off"), ("select", "select_option"), ("number", "set_value"),
        ):
            hass.services.async_register(domain, service, self._hung)

    async def _hung(self, call: Any) -> None:
        import asyncio

        if self.hang is True or (isinstance(self.hang, set) and call.service in self.hang):
            if self.lands:
                self._call(call)
            else:
                self.calls.append((call.domain, call.service, dict(call.data)))
            self.freezer.tick(timedelta(seconds=1))
            await asyncio.Event().wait()
        self._call(call)


@pytest.fixture
def short_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.spotnav.heat import dhw_runtime

    monkeypatch.setattr(dhw_runtime, "CALL_TIMEOUT_S", 0.05)


@pytest.mark.usefixtures("short_calls")
async def test_a_hung_shed_is_given_up_on_and_tried_again(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    writes = Hangs(hass, freezer)
    hot_water.tick(at)
    await settle(hass)
    assert len(writes.calls) == 1
    _fuse(monkeypatch, hot_water, "observing", {"l1": -2.0, "l2": 10.0, "l3": 10.0})
    writes.hang = True
    for minute in (1, 2):
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert writes.calls[-1] == ("select", "select_option", {"entity_id": LUX, "option": "Off"})
    assert hot_water._side is not None and hot_water._side.done()  # noqa: SLF001
    assert hot_water.shed_day is None
    writes.hang = False
    for minute in (3, 4):
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert hass.states.get(LUX).state == "Off"
    assert hot_water.shed_day is not None


@pytest.mark.usefixtures("short_calls")
async def test_a_hung_backstop_is_given_up_on_and_tried_again(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from custom_components.spotnav.heat.adapters import HEISHAMON

    from .test_heat_dhw_runtime import press

    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(HEISHAMON, HEISHA))
    hass.states.async_set(HEISHA, "off")
    writes = Hangs(hass, freezer)
    entry_id = next(entry.entry_id for entry in hass.config_entries.async_entries("spotnav") if entry.data.get("heat") is not None)
    assert (await press(hass, "start", site_id=entry_id))["result"]["ok"] is True
    await settle(hass)
    started = hot_water.ledger.last().at
    hot_water.run_len = timedelta(minutes=30)
    writes.hang = True
    hot_water.tick(started + timedelta(minutes=46))
    await settle(hass)
    assert writes.calls[-1] == ("switch", "turn_off", {"entity_id": HEISHA})
    assert hass.states.get(HEISHA).state == "on"
    writes.hang = False
    hot_water.tick(started + timedelta(minutes=47))
    await settle(hass)
    assert hass.states.get(HEISHA).state == "off"


@pytest.mark.usefixtures("short_calls")
async def test_a_hung_pulse_start_is_not_taken_and_the_pulse_is_opened(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    writes = Hangs(hass, freezer)
    writes.hang = {"turn_on"}
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    await settle(hass)
    assert hot_water.ledger.last().read_back is False
    assert hass.states.get(PULSE_SWITCH).state == "off"
    # Given up on, the switch is opened as after any pulse (sent without waiting: the integration hangs).
    assert [(domain, service) for domain, service, _ in writes.calls] == [("switch", "turn_on"), ("switch", "turn_off")]


@pytest.mark.usefixtures("short_calls")
async def test_a_hung_stop_press_is_answered_as_failed(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, _pump(CTC_BMS, CTC))
    hass.states.async_set(CTC, "0")
    writes = Hangs(hass, freezer)
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    await settle(hass)
    assert controller.heat_shadow.hot_water.boost()["state"] == "running"
    writes.hang = True
    answer = await press(hass, "stop", site_id=site.entry_id)
    assert writes.calls[-1][1] == "set_value"
    assert answer["result"]["ok"] is False


@pytest.mark.usefixtures("short_calls")
async def test_a_start_given_up_on_that_lands_is_spotnavs_and_still_shed(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    writes = Hangs(hass, freezer)
    writes.hang, writes.lands = True, True
    hot_water.tick(at)
    await settle(hass)
    assert hass.states.get(LUX).state != "Off", "the start landed"
    entry = hot_water.ledger.last()
    assert entry.read_back is True and entry.source == SOURCE_PLAN
    # SpotNav's own boost: the fuse shed still ends it.
    writes.hang, writes.lands = False, False
    _fuse(monkeypatch, hot_water, "observing", {"l1": -2.0, "l2": 10.0, "l3": 10.0})
    for minute in (1, 2, 3):
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert hass.states.get(LUX).state == "Off" and hot_water.shed_day is not None


@pytest.mark.usefixtures("short_calls")
async def test_a_pulse_that_closes_late_is_opened_at_each_look_until_it_reads_off(
    hass: HomeAssistant, freezer, monkeypatch
) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    writes = Hangs(hass, freezer)
    writes.hang = {"turn_on"}
    writes.fail = True  # the off sent after the give-up fails too (the device is unreachable)
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    await settle(hass)
    # The device comes back and the hung turn-on lands: the switch is on, SpotNav did not see it.
    hass.states.async_set(PULSE_SWITCH, "on")
    now = controller.demand.now()
    hot_water.tick(now)
    await settle(hass)
    assert hass.states.get(PULSE_SWITCH).state == "on", "not before it was on a while"
    freezer.tick(timedelta(minutes=2))
    hot_water.tick(now + timedelta(minutes=2))
    await settle(hass)
    assert hass.states.get(PULSE_SWITCH).state == "on", "the off failed"
    writes.fail = False
    hot_water.tick(now + timedelta(minutes=3))
    await settle(hass)
    assert hass.states.get(PULSE_SWITCH).state == "off"
    calls = len(writes.calls)
    hot_water.tick(now + timedelta(minutes=4))
    await settle(hass)
    assert len(writes.calls) == calls, "once off, nothing more"


# ---- Fuse review B1: a charging battery is room only while SpotNav's own executor runs a grid charge


def _own_battery(monkeypatch: pytest.MonkeyPatch, controller: Any, phase: str | None, action: str | None = None) -> None:
    """SpotNav's own battery executor in `phase` running `action`; `None`: no executor (control off)."""
    from types import SimpleNamespace

    executor = None if phase is None else SimpleNamespace(state=SimpleNamespace(phase=phase, action=action))
    monkeypatch.setattr(controller.battery_control, "executor", executor)


# The owner's shape: 20 A fuse, margin 1 A, the battery charging 5 kW (7.2 A a phase), L1 at 16.2 A on the meter.
_OWNER_MEASURED = {"l1": 2.8, "l2": 8.8, "l3": 8.8}
_OWNER_ESTIMATE = {"l1": 10.0, "l2": 16.0, "l3": 16.0}


@pytest.mark.parametrize(
    ("phase", "action", "starts"),
    [
        # The plant's own schedule (control off, shadow only, a brand not supported): it never yields.
        (None, None, False),
        ("idle", None, False),
        # SpotNav's executor runs something that does not draw from the grid: the charge is not its own.
        ("active", "discharge_house", False),
        # SpotNav's own grid charge: handed back under 1 A of headroom, per phase.
        ("active", "grid_charge", True),
        # A hold charges from the sun only: handing it back takes nothing off the grid, so its charge is no room.
        ("active", "hold", False),
    ],
)
async def test_fuse_b1_a_boost_counts_only_spotnavs_own_charge_as_room(
    hass: HomeAssistant, freezer, monkeypatch, phase: str | None, action: str | None, starts: bool
) -> None:
    controller, hot_water, at, writes = await _fuse_site(hass, freezer, monkeypatch)
    hot_water.boost_kw = 2.0  # 8.7 A on one phase: over L1's measured 2.8 A, inside the estimate's 10 A
    _own_battery(monkeypatch, controller, phase, action)
    _fuse(monkeypatch, hot_water, "observing", _OWNER_MEASURED, _OWNER_ESTIMATE)
    hot_water.tick(at)
    await settle(hass)
    assert bool(writes.calls) is starts


async def test_fuse_b1_a_boost_is_shed_on_the_measured_margin(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at, writes = await _fuse_site(hass, freezer, monkeypatch)
    _own_battery(monkeypatch, controller, None)
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    hot_water.tick(at)
    await settle(hass)
    assert len(writes.calls) == 1
    # A battery charging in its own mode puts L1 over the fuse; the estimate says it would yield, it does not.
    _fuse(monkeypatch, hot_water, "observing", {"l1": -5.9, "l2": 2.0, "l3": 2.0}, {"l1": 1.3, "l2": 9.2, "l3": 9.2})
    for minute in (1, 2, 3):
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert len(writes.calls) == 2  # the stop
    assert hot_water.shed_day is not None


async def test_fuse_b1_the_shed_does_not_wait_on_spotnavs_own_charge(hass: HomeAssistant, freezer, monkeypatch) -> None:
    """SpotNav's own charge has yielded within two looks: a phase still over then is over."""
    controller, hot_water, at, writes = await _fuse_site(hass, freezer, monkeypatch)
    _own_battery(monkeypatch, controller, "active", "grid_charge")
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    hot_water.tick(at)
    await settle(hass)
    assert len(writes.calls) == 1
    _fuse(monkeypatch, hot_water, "observing", {"l1": -1.0, "l2": 2.0, "l3": 2.0}, {"l1": 10.0, "l2": 12.0, "l3": 12.0})
    for minute in (1, 2, 3):
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert len(writes.calls) == 2


@pytest.mark.parametrize("state", ["missing_measurements", "invalid_measurements", "stale_measurements"])
async def test_a_boost_is_ended_when_the_site_measurement_is_lost(
    hass: HomeAssistant, freezer, monkeypatch, state: str
) -> None:
    """With the site's measurement lost no phase can be judged: SpotNav's own boost is ended after `SHED_LOOKS`
    looks, as a charger is stepped to its minimum, and the day is not given up for it."""
    controller, hot_water, at, writes = await _fuse_site(hass, freezer, monkeypatch)
    _own_battery(monkeypatch, controller, None)
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    hot_water.tick(at)
    await settle(hass)
    assert len(writes.calls) == 1
    _fuse(monkeypatch, hot_water, state, {})
    hot_water.tick(at + timedelta(minutes=1))
    await settle(hass)
    assert len(writes.calls) == 1, "one look lost is not yet a loss"
    for minute in (2, 3):
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert len(writes.calls) == 2  # the stop
    assert hot_water.shed_day is None


async def test_a_boost_is_kept_through_a_single_lost_look(hass: HomeAssistant, freezer, monkeypatch) -> None:
    controller, hot_water, at, writes = await _fuse_site(hass, freezer, monkeypatch)
    _own_battery(monkeypatch, controller, None)
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    hot_water.tick(at)
    await settle(hass)
    for minute, state in ((1, "stale_measurements"), (2, "observing"), (3, "stale_measurements"), (4, "observing")):
        _fuse(monkeypatch, hot_water, state, {} if state != "observing" else {"l1": 20.0, "l2": 20.0, "l3": 20.0})
        hot_water.tick(at + timedelta(minutes=minute))
        await settle(hass)
    assert len(writes.calls) == 1


async def test_fuse_b1_the_button_refuses_on_the_measured_margin(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from .test_heat_dhw_runtime import press

    site, controller = await _site(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    writes = Writes(hass)
    _own_battery(monkeypatch, controller, "active", "grid_charge")
    _fuse(monkeypatch, hot_water, "observing", {"l1": -3.0, "l2": 10.0, "l3": 10.0}, {"l1": 14.2, "l2": 27.0, "l3": 27.0})
    answer = (await press(hass, "start", site_id=site.entry_id))["result"]
    assert answer["error"] == "spotnav_no_headroom" and writes.calls == []


# ---- R1: no recorder loaded is no history, never a raise


async def test_r1_the_runs_are_not_read_without_the_recorder(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from types import SimpleNamespace

    import custom_components.spotnav.site.heat_meter as heat_meter

    site, controller = await _site(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hot_water = controller.heat_shadow.hot_water
    meter = SimpleNamespace(found=True, entity_id="sensor.heat_pump_power", kind=None)
    monkeypatch.setattr(controller.house_forecast.heat, "meter", meter)
    calls: list[Any] = []

    async def heat_hours(*args: Any, **kwargs: Any) -> dict:
        calls.append(args)
        raise KeyError("recorder")  # what `get_instance` does when the recorder is not loaded

    monkeypatch.setattr(heat_meter, "async_heat_hours", heat_hours)
    assert "recorder" not in hass.config.components
    runs = dict(hot_water.runs)
    await hot_water._async_read_runs(controller.demand.now())
    assert calls == [] and hot_water.runs == runs
