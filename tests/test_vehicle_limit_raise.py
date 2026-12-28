"""Raising the car's own charge limit to a target above it, once per plug-in, and putting it back at the unplug
(`vehicles/vehicle_limit_raise.py`, `execution/controller/limit_raise.py`)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, UTC
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.spotnav.execution.controller import ChargingController
from custom_components.spotnav.execution.controller import limit_raise as lrc
from custom_components.spotnav.execution.ownership_state import CarEndedRecord
from custom_components.spotnav.runtime import domain_data
from custom_components.spotnav.vehicles import vehicle_charge_limit, vehicle_charge_start, vehicle_limit_raise as lr
from custom_components.spotnav.vehicles.discovery_decisions import DiscoveryDecisionStore

from .test_car_start import CONFIG, STATUS, Car, Halo, _later, _plan
from .world import vehicle_device, vehicle_entity

T0 = datetime(2026, 12, 8, 6, 0, tzinfo=UTC)
PLUG_IN = "2026-12-08T05:00:00+00:00"
NEXT_PLUG_IN = "2026-12-09T05:00:00+00:00"


async def _store(hass: HomeAssistant) -> DiscoveryDecisionStore:
    store = DiscoveryDecisionStore(hass)
    await store.async_load()
    domain_data(hass).decision_store = store
    return store


def _writes(hass: HomeAssistant, *, fail: bool = False) -> list[float]:
    """`number.set_value` as the car's integration answers it: the limit reads the value written."""
    written: list[float] = []

    async def handle(call: ServiceCall) -> None:
        if fail:
            raise HomeAssistantError("car not reachable")
        entity_id = call.data["entity_id"]
        written.append(float(call.data["value"]))
        state = hass.states.get(entity_id)
        assert state is not None
        hass.states.async_set(entity_id, str(call.data["value"]), state.attributes)

    hass.services.async_register("number", "set_value", handle)
    return written


def _times_out(hass: HomeAssistant) -> list[float]:
    """`number.set_value` as a car's cloud that does not answer in time: the call times out, nothing reads back."""
    asked: list[float] = []

    async def handle(call: ServiceCall) -> None:
        asked.append(float(call.data["value"]))
        raise TimeoutError

    hass.services.async_register("number", "set_value", handle)
    return asked


def _car(hass: HomeAssistant, limit: str = "80", unique_id: str = "car_a") -> tuple[str, str]:
    car = vehicle_device(hass, unique_id=unique_id, name="Car", limits=(("charge_limit", limit),))
    return car["device_id"], car["limits"][0]


def _forget_interval(hass: HomeAssistant) -> None:
    vehicle_charge_limit.limiter_for(hass).last_write_s.clear()


def _limit_state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


def _set_limit(hass: HomeAssistant, entity_id: str, value: str) -> None:
    state = hass.states.get(entity_id)
    assert state is not None
    hass.states.async_set(entity_id, value, state.attributes)


# ---------------------------------------------------------------------------------------------- the rules


def test_the_raise_is_wanted_only_for_a_target_above_the_limit_with_the_level_near_it() -> None:
    assert lr.raise_wanted(75.0, 80.0, 90.0)
    assert lr.raise_wanted(80.0, 80.0, 90.0)  # a car that already stopped at its limit
    assert not lr.raise_wanted(74.9, 80.0, 90.0)  # not near the limit yet: nothing written
    assert not lr.raise_wanted(79.0, 80.0, 80.0)  # the target is the limit
    assert not lr.raise_wanted(79.0, 80.4, 80.0)
    assert not lr.raise_wanted(None, 80.0, 90.0)
    assert not lr.raise_wanted(79.0, None, 90.0)


def test_a_target_is_planned_past_the_limit_only_while_a_raise_can_come() -> None:
    assert lr.ceiling_for(80.0, 90.0, 100.0) == 90.0
    assert lr.ceiling_for(80.0, 100.0, 95.0) == 95.0
    assert lr.ceiling_for(80.0, 90.0, None) == 80.0  # no raise can come: the limit caps it
    assert lr.ceiling_for(80.0, 80.0, 100.0) == 80.0  # at the limit: the car's own limit, as before
    assert lr.ceiling_for(80.0, 70.0, 100.0) == 80.0
    assert lr.ceiling_for(80.0, None, 100.0) == 80.0
    assert lr.ceiling_for(None, 90.0, 100.0) is None
    assert lr.ceiling_for(80.6, 81.0, 100.0) == 81.0


async def test_the_limit_written_is_the_target_rounded_up_to_the_steps_or_the_option_at_or_above_it(
    hass: HomeAssistant,
) -> None:
    car, _limit = _car(hass)
    assert lr.raise_to_percent(hass, car, {"min": 50.0, "max": 100.0, "step": 5.0}, 90) == 90.0
    assert lr.raise_to_percent(hass, car, {"min": 50.0, "max": 100.0, "step": 5.0}, 92) == 95.0
    assert lr.raise_to_percent(hass, car, {"min": 50.0, "max": 95.0, "step": 1.0}, 100) == 95.0
    picker = vehicle_device(hass, unique_id="picker", name="Picker", limits=())["device_id"]
    vehicle_entity(
        hass,
        device_id=picker,
        domain="select",
        object_id="charge_limit",
        state="80%",
        attributes={"options": ["50%", "80%", "90%", "100%"]},
    )
    span = vehicle_charge_limit.charge_limit_range(hass, picker)
    assert span is not None
    # Uneven options: never one below the target (which may be the limit as it stands).
    assert lr.raise_to_percent(hass, picker, span, 85) == 90.0
    assert lr.raise_to_percent(hass, picker, span, 90) == 90.0
    assert lr.raise_to_percent(hass, picker, span, 95) == 100.0


async def test_a_raise_can_come_once_per_plug_in_for_a_car_whose_limit_is_writable(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store(hass)
    car, _limit = _car(hass)
    _writes(hass)
    assert lr.raise_possible_max(hass, car, PLUG_IN) == 100.0
    assert lr.raise_possible_max(hass, car, None) is None
    assert lr.limit_writable(hass, car)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    assert lr.raise_possible_max(hass, car, PLUG_IN) is None  # made: the car's own limit reads it now
    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert lr.raise_possible_max(hass, car, NEXT_PLUG_IN) == 100.0
    monkeypatch.setattr(vehicle_charge_limit, "charge_limit_range", lambda *_: None)
    assert lr.raise_possible_max(hass, car, NEXT_PLUG_IN) is None
    assert not lr.limit_writable(hass, car)


async def test_a_limit_changed_after_the_target_caps_it_until_the_target_is_set_again(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The latest change wins (#40): a limit set in the car's app after the person's target is the ceiling."""
    from custom_components.spotnav.vehicles import vehicle_target

    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _writes(hass)
    assert lr.raise_possible_max(hass, car, PLUG_IN) == 100.0, "the first reading of the limit knows no time"
    vehicle_target.note_target(hass, car, 90.0)
    freezer.tick(timedelta(hours=1))
    hass.states.async_set(limit, "70", hass.states.get(limit).attributes)
    assert lr.limit_newer_than_target(hass, car)
    assert lr.raise_possible_max(hass, car, PLUG_IN) is None
    assert lr.raise_skip_reason(hass, car, PLUG_IN, 70.0, 90.0) == lr.SKIP_LIMIT_NEWER

    freezer.tick(timedelta(hours=1))
    vehicle_target.note_target(hass, car, 95.0)
    assert not lr.limit_newer_than_target(hass, car)
    assert lr.raise_possible_max(hass, car, PLUG_IN) == 100.0


async def test_spotnavs_own_raise_and_putting_back_are_no_change_of_the_persons(
    hass: HomeAssistant, freezer: Any
) -> None:
    from custom_components.spotnav.vehicles import vehicle_target

    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _writes(hass)
    lr.limit_changed_at(hass, car)  # the limit first seen: 80
    vehicle_target.note_target(hass, car, 90.0)
    freezer.tick(timedelta(minutes=5))
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    assert float(_limit_state(hass, limit)) == 90.0
    assert not lr.limit_newer_than_target(hass, car)
    freezer.tick(timedelta(hours=2))
    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert float(_limit_state(hass, limit)) == 80.0
    assert not lr.limit_newer_than_target(hass, car)
    assert lr.raise_possible_max(hass, car, NEXT_PLUG_IN) == 100.0


async def test_the_times_survive_a_restart(hass: HomeAssistant, freezer: Any) -> None:
    from custom_components.spotnav.vehicles import vehicle_target

    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    lr.limit_changed_at(hass, car)
    vehicle_target.note_target(hass, car, 90.0)
    freezer.tick(timedelta(hours=1))
    hass.states.async_set(limit, "70", hass.states.get(limit).attributes)
    assert lr.limit_newer_than_target(hass, car)
    await hass.async_block_till_done()
    hass.data.pop("spotnav_vehicle_limit_seen")
    hass.data.pop("spotnav_vehicle_target_set_at")
    assert lr.limit_newer_than_target(hass, car), "read back from the store"


# ---------------------------------------------------------------------------------------------- raising


async def test_raised_once_per_plug_in_recorded_before_the_call(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    seen_before: list[Any] = []

    async def handle(call: ServiceCall) -> None:
        seen_before.append(lr.limit_raise_record(hass, car))
        _set_limit(hass, limit, str(call.data["value"]))

    hass.services.async_register("number", "set_value", handle)

    assert await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0) == lr.RESULT_OK
    assert seen_before[0]["result"] == lr.RESULT_ASKED and seen_before[0]["replaced"] == 80.0
    record = lr.limit_raise_record(hass, car)
    assert record is not None
    assert (record["replaced"], record["written"], record["result"], record["active"]) == (80.0, 90.0, "ok", True)
    assert _limit_state(hass, limit) == "90.0"

    _forget_interval(hass)
    assert await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 95.0, 90.0) == lr.SKIP_SAME_PLUG_IN
    assert len(seen_before) == 1


async def test_the_limit_put_back_is_the_one_the_charger_read_not_a_passing_reading(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    written = _writes(hass)
    _set_limit(hass, limit, "50")  # a glitch in the car's cloud at that moment; the charger held 80
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == [90.0, 80.0]


async def test_nothing_is_written_for_a_target_not_above_the_limit_or_within_the_interval(
    hass: HomeAssistant,
) -> None:
    await _store(hass)
    car, _limit = _car(hass)
    written = _writes(hass)
    assert await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 80.0, 80.0) == lr.SKIP_NOT_ABOVE
    vehicle_charge_limit.limiter_for(hass).note_write(car)  # a person wrote it a moment ago
    assert await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0) == lr.SKIP_TOO_SOON
    assert await lr.async_raise_limit(hass, car, "charger", None, 90.0, 80.0) == lr.SKIP_NO_PLUG_IN
    assert written == []
    assert lr.limit_raise_record(hass, car) is None


async def test_a_raise_that_failed_caps_the_target_at_the_limit_for_the_rest_of_the_plug_in(hass: HomeAssistant) -> None:
    await _store(hass)
    car, _limit = _car(hass)
    _writes(hass, fail=True)
    assert await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0) == lr.RESULT_FAILED
    record = lr.limit_raise_record(hass, car)
    assert record is not None and not record["active"]
    assert lr.raise_possible_max(hass, car, PLUG_IN) is None
    assert lr.raise_possible_max(hass, car, NEXT_PLUG_IN) == 100.0  # the next plug-in may raise it again


async def test_at_most_three_raises_in_a_day_whatever_the_plug_ins(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, _limit = _car(hass)
    written = _writes(hass)
    for hour in range(3):
        plug_in = (T0 + timedelta(hours=hour)).isoformat()
        assert await lr.async_raise_limit(hass, car, "charger", plug_in, 90.0, 80.0) == lr.RESULT_OK
        _forget_interval(hass)
        await lr.async_put_back_at_unplug(hass, "charger", plug_in, seen=True)
        _forget_interval(hass)
    flap = (T0 + timedelta(hours=4)).isoformat()
    assert lr.raise_possible_max(hass, car, flap) is None
    assert await lr.async_raise_limit(hass, car, "charger", flap, 90.0, 80.0) == lr.SKIP_DAILY_CAP
    assert len(written) == 6
    freezer.move_to(T0 + timedelta(days=1, hours=1))
    assert lr.raise_possible_max(hass, car, (T0 + timedelta(days=1, hours=1)).isoformat()) == 100.0


async def test_without_a_store_nothing_is_written(hass: HomeAssistant) -> None:
    car, _limit = _car(hass)
    domain_data(hass).decision_store = None
    written = _writes(hass)
    assert await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0) == lr.RESULT_FAILED
    assert written == []


# ---------------------------------------------------------------------------------------------- putting back


async def test_put_back_at_the_unplug_of_that_plug_in_only(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    written = _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _forget_interval(hass)

    await lr.async_put_back_at_unplug(hass, "other charger", PLUG_IN, seen=True)
    await lr.async_put_back_at_unplug(hass, "charger", NEXT_PLUG_IN, seen=True)
    assert written == [90.0]  # another charger's, or another plug-in's: not this car's to put back

    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == [90.0, 80.0]
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["put_back"] == "ok" and not record["active"]
    assert _limit_state(hass, limit) == "80.0"

    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == [90.0, 80.0]


async def test_another_cars_unplug_never_writes_to_a_car_that_left(hass: HomeAssistant) -> None:
    await _store(hass)
    car_a, limit_a = _car(hass)
    car_b, _limit_b = _car(hass, unique_id="car_b")
    _writes(hass)
    await lr.async_raise_limit(hass, car_a, "charger", PLUG_IN, 90.0, 80.0)
    _forget_interval(hass)
    failing = _writes(hass, fail=True)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)  # car A's put-back fails; A drives off
    written = _writes(hass)
    # Car B's plug-in at the same charger ends.
    await lr.async_put_back_at_unplug(hass, "charger", NEXT_PLUG_IN, seen=True)
    assert written == [] and failing == []
    assert _limit_state(hass, limit_a) == "90.0"
    assert lr.put_back_due(hass, car_a, NEXT_PLUG_IN)  # still owed to A, at its own next plug-in
    assert not lr.put_back_due(hass, car_b, NEXT_PLUG_IN)


async def test_an_unplug_right_after_the_raise_waits_the_interval_out(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store(hass)
    car, limit = _car(hass)
    written = _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        _forget_interval(hass)

    monkeypatch.setattr(lr.asyncio, "sleep", sleep)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert waited and 0 < waited[0] <= vehicle_charge_limit.CHARGE_LIMIT_MIN_INTERVAL_S
    assert written == [90.0, 80.0]
    assert _limit_state(hass, limit) == "80.0"


async def test_a_limit_someone_changed_is_let_go_and_never_put_back(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    written = _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _set_limit(hass, limit, "85")  # moved in the car's app

    assert not await lr.async_look_for_change(hass, car, PLUG_IN)  # too soon to tell from a late read
    freezer.move_to(T0 + timedelta(seconds=lr.SETTLE_S + 1))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)  # one reading is not enough
    freezer.move_to(T0 + timedelta(seconds=lr.SETTLE_S + 1 + lr.CHANGED_FOR_S))
    assert await lr.async_look_for_change(hass, car, PLUG_IN)
    assert lr.raise_possible_max(hass, car, PLUG_IN) is None  # the car's own limit caps again

    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == [90.0]
    assert _limit_state(hass, limit) == "85"
    record = lr.limit_raise_record(hass, car)
    assert record is not None and not record["active"]


async def test_one_passing_reading_is_not_a_person_changing_the_limit(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    freezer.move_to(T0 + timedelta(seconds=lr.SETTLE_S + 1))
    _set_limit(hass, limit, "50")
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    _set_limit(hass, limit, "90.0")
    freezer.tick(timedelta(seconds=lr.CHANGED_FOR_S))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and not record.get("let_go")


async def test_a_raise_that_timed_out_counts_once_the_limit_reads_the_value_asked_for(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    asked = _times_out(hass)
    assert await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0) == lr.RESULT_TIMEOUT
    assert asked == [90.0]
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["result"] == lr.RESULT_TIMEOUT and record["active"]
    # Not taken as made: the car's own limit caps the target, and no second raise comes in this plug-in.
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) is None
    assert lr.raise_possible_max(hass, car, PLUG_IN) is None

    # Long after, the limit still reads the value before the raise: not landed (yet), and no person's change.
    freezer.move_to(T0 + timedelta(seconds=lr.SETTLE_S + 1))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    freezer.tick(timedelta(seconds=lr.CHANGED_FOR_S))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["active"] and not record.get("let_go")
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) is None

    # The car took it after all (its integration reads it at a later poll): raised in this plug-in from here on.
    freezer.tick(timedelta(minutes=5))
    _set_limit(hass, limit, "90")
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["result"] == lr.RESULT_OK and record["active"]
    assert record["read_back_at"] == dt_util.utcnow().isoformat()
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) == 90.0
    # Another plug-in's look, or another plug-in's question, is not this raise's.
    assert lr.raised_this_plug_in(hass, car, NEXT_PLUG_IN) is None

    # And it is put back at the unplug, as a raise that answered in time.
    written = _writes(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == [80.0]
    assert _limit_state(hass, limit) == "80.0"
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["put_back"] == "ok" and not record["active"]


async def test_a_raise_that_timed_out_and_lands_only_at_another_plug_in_is_not_counted(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    _times_out(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _set_limit(hass, limit, "90")
    assert not await lr.async_look_for_change(hass, car, NEXT_PLUG_IN)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["result"] == lr.RESULT_TIMEOUT and "read_back_at" not in record


async def test_a_raise_that_timed_out_is_let_go_when_the_limit_reads_a_third_value(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _times_out(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _set_limit(hass, limit, "85")  # neither the limit before nor the one asked for: a person's
    freezer.move_to(T0 + timedelta(seconds=lr.SETTLE_S + 1))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    freezer.tick(timedelta(seconds=lr.CHANGED_FOR_S))
    assert await lr.async_look_for_change(hass, car, PLUG_IN)
    # Let go for good: the same value read later is the person's too.
    _set_limit(hass, limit, "90")
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) is None
    written = _writes(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == []


async def test_a_raise_that_timed_out_and_never_landed_writes_nothing_at_the_unplug(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    _times_out(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    written = _writes(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == []
    assert _limit_state(hass, limit) == "80"
    # Still the limit from before a write never read back: not a person's change, the write may yet land. Owed on.
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["active"] and not record.get("let_go")
    assert record["put_back"] == lr.PUT_BACK_PENDING
    assert lr.put_back_due(hass, car, NEXT_PLUG_IN)

    # The write lands after the unplug. At the car's next plug-in the limit reads it: put back, once.
    _set_limit(hass, limit, "90")
    assert await lr.async_raise_limit(hass, car, "charger", NEXT_PLUG_IN, 95.0, 90.0) == lr.SKIP_PUT_BACK_PENDING
    await lr.async_put_back_at_plug_in(hass, car)
    assert written == [80.0]
    assert _limit_state(hass, limit) == "80.0"
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["put_back"] == "ok" and not record["active"]
    assert not lr.put_back_due(hass, car, NEXT_PLUG_IN)


@pytest.mark.parametrize("cloud", ["times_out", "answers_unread"])
async def test_a_raise_that_never_landed_ends_at_the_next_plug_in_with_nothing_written(
    hass: HomeAssistant, cloud: str
) -> None:
    await _store(hass)
    car, limit = _car(hass)
    if cloud == "times_out":
        _times_out(hass)
    else:
        _slow_cloud(hass)  # the call answered, the limit never read the value
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    written = _writes(hass)
    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["active"] and record["put_back"] == lr.PUT_BACK_PENDING

    # At the next plug-in the limit still reads the value before the raise: nothing landed, so nothing is written,
    # nothing is owed any more, and it is no person's change either.
    await lr.async_put_back_at_plug_in(hass, car)
    assert written == []
    assert _limit_state(hass, limit) == "80"
    record = lr.limit_raise_record(hass, car)
    assert record is not None and not record["active"] and not record.get("let_go")
    assert not lr.put_back_due(hass, car, NEXT_PLUG_IN)
    # The new plug-in's own raise can come, as after any put-back.
    assert lr.raise_possible_max(hass, car, NEXT_PLUG_IN) == 100.0
    assert await lr.async_raise_limit(hass, car, "charger", NEXT_PLUG_IN, 90.0, 80.0) == lr.RESULT_OK
    assert written == [90.0]


async def test_a_raise_that_never_landed_and_reads_a_third_value_at_the_unplug_is_let_go(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    _times_out(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _set_limit(hass, limit, "85")  # neither the limit before nor the one asked for: a person's
    written = _writes(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == []
    record = lr.limit_raise_record(hass, car)
    assert record is not None and not record["active"] and record["let_go"]


async def test_the_record_says_when_the_limit_first_read_the_value_written(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["read_back_at"] == T0.isoformat()  # the call's answer read it
    # Once read back, the limit from before the raise is a person's change, as any other value.
    _set_limit(hass, limit, "80")
    freezer.move_to(T0 + timedelta(seconds=lr.SETTLE_S + 1))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    freezer.tick(timedelta(seconds=lr.CHANGED_FOR_S))
    assert await lr.async_look_for_change(hass, car, PLUG_IN)


def _slow_cloud(hass: HomeAssistant) -> list[float]:
    """`number.set_value` that answers while the limit entity goes on reading what it read: nothing reads back."""
    asked: list[float] = []

    async def handle(call: ServiceCall) -> None:
        asked.append(float(call.data["value"]))

    hass.services.async_register("number", "set_value", handle)
    return asked


@pytest.mark.parametrize("reads", ["unavailable", "unknown", "80"])
async def test_a_raise_the_limit_never_reads_back_is_given_up_after_a_bounded_time(
    hass: HomeAssistant, freezer: Any, reads: str
) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _slow_cloud(hass)
    assert await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0) == lr.RESULT_OK
    _set_limit(hass, limit, reads)  # no reading at all, or the limit from before the raise
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) == 90.0  # stands from the write on, unread
    freezer.move_to(T0 + timedelta(seconds=lr.UNREAD_FOR_S - 1))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) == 90.0
    freezer.move_to(T0 + timedelta(seconds=lr.UNREAD_FOR_S))
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) is None  # given up: the car's own limit caps again
    assert lr.raise_possible_max(hass, car, PLUG_IN) is None  # and no second raise in this plug-in
    freezer.tick(timedelta(hours=2))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["active"] and not record.get("let_go")  # still owed, not a person's

    # The limit reads the value after all: the raise counts again, and is put back at the unplug.
    _set_limit(hass, limit, "90")
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) == 90.0
    written = _writes(hass)
    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == [80.0]


async def test_a_raise_read_back_once_stands_while_the_limit_reads_nothing(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _set_limit(hass, limit, "unavailable")  # the car fell asleep, its cloud is out
    freezer.move_to(T0 + timedelta(hours=6))
    assert not await lr.async_look_for_change(hass, car, PLUG_IN)
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) == 90.0


async def test_a_raise_given_up_unread_stays_owed_past_an_unplug_that_reads_nothing(
    hass: HomeAssistant, freezer: Any
) -> None:
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _slow_cloud(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _set_limit(hass, limit, "unavailable")
    freezer.move_to(T0 + timedelta(seconds=lr.UNREAD_FOR_S))
    assert lr.raised_this_plug_in(hass, car, PLUG_IN) is None
    # At the unplug the limit still reads nothing, so nothing can be written: owed at the car's next plug-in, as
    # any put-back that did not go out.
    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["active"] and record["put_back"] == lr.RESULT_REFUSED
    assert lr.put_back_due(hass, car, NEXT_PLUG_IN)
    # There the car reads the limit SpotNav wrote (it had taken the write): put back.
    _set_limit(hass, limit, "90")
    written = _writes(hass)
    await lr.async_put_back_at_plug_in(hass, car)
    assert written == [80.0]


async def test_changed_between_the_last_look_and_the_unplug_is_not_put_back(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    written = _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _set_limit(hass, limit, "100")
    _forget_interval(hass)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    assert written == [90.0]


async def test_an_unplug_found_after_a_restart_is_put_back_at_the_next_plug_in(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    written = _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _forget_interval(hass)

    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=False)
    assert written == [90.0]  # the car may be away and asleep: nothing written
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["put_back"] == lr.PUT_BACK_PENDING
    assert not lr.put_back_due(hass, car, PLUG_IN)
    assert lr.put_back_due(hass, car, NEXT_PLUG_IN)
    # Its next plug-in raises nothing until it is put back.
    assert await lr.async_raise_limit(hass, car, "charger", NEXT_PLUG_IN, 90.0, 90.0) == lr.SKIP_PUT_BACK_PENDING

    await lr.async_put_back_at_plug_in(hass, car)
    assert written == [90.0, 80.0]
    assert not lr.put_back_due(hass, car, NEXT_PLUG_IN)
    assert _limit_state(hass, limit) == "80.0"


async def test_a_put_back_that_fails_is_tried_once_more_at_the_next_plug_in(hass: HomeAssistant) -> None:
    await _store(hass)
    car, limit = _car(hass)
    _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    _forget_interval(hass)
    failing = _writes(hass, fail=True)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["put_back"] == lr.RESULT_FAILED and record["active"]
    assert lr.put_back_due(hass, car, NEXT_PLUG_IN)

    await lr.async_put_back_at_plug_in(hass, car)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and not record["active"]  # once: a car that refuses it is left as it is
    assert failing == []

    written = _writes(hass)
    _forget_interval(hass)
    await lr.async_put_back_at_plug_in(hass, car)
    assert written == []
    assert _limit_state(hass, limit) == "90.0"


async def test_diagnostics_show_the_record_and_whether_the_limit_is_writable(hass: HomeAssistant) -> None:
    await _store(hass)
    car, _limit = _car(hass)
    _writes(hass)
    await lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0)
    shown = lr.limit_raise_diagnostics(hass)
    assert shown[car]["writable"] is True
    assert shown[car]["last"]["written"] == 90.0


# ---------------------------------------------------------------------------------------------- the controller

_RAISE_CONTROLLERS: list[ChargingController] = []


@pytest.fixture(autouse=True)
async def _shut_down_raise() -> Any:
    yield
    while _RAISE_CONTROLLERS:
        await _RAISE_CONTROLLERS.pop().async_shutdown()


@pytest.fixture
def car_here(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    answer = {"here": True}
    monkeypatch.setattr(vehicle_charge_start, "car_here", lambda _hass, _entry, _car: answer["here"])
    return answer


async def _charging(
    hass: HomeAssistant, freezer: Any, *, level: float, target: float = 90.0
) -> tuple[ChargingController, Halo, Car, str, str]:
    """A plan's charge to `target` running in an open window for a car whose own limit (80 %) SpotNav can write."""
    freezer.move_to(T0)
    await _store(hass)
    car, limit = _car(hass)
    _writes(hass)
    halo = Halo(hass, None)
    reading = Car(level)

    def own_limit(_vehicle_id: str | None) -> float | None:
        return lr.limit_reading(hass, car)

    controller = ChargingController(hass, "halo", dict(CONFIG), soc_reader=reading, vehicle_limit_reader=own_limit)
    await controller.async_initialize()
    _RAISE_CONTROLLERS.append(controller)
    controller._plugged_in_at = T0 - timedelta(hours=1)  # noqa: SLF001
    adapter = controller.adapter
    adapter.status_entity_id = STATUS
    adapter._charging_values = ("charging",)  # noqa: SLF001
    adapter._idle_values = ("suspended_ev",)  # noqa: SLF001
    adapter._disconnected_values = ("disconnected",)  # noqa: SLF001
    controller._observe_connection()  # noqa: SLF001
    await controller.async_install(_plan(car, target))
    await hass.async_block_till_done()
    halo.draws()
    return controller, halo, reading, car, limit


async def test_the_charge_raises_the_limit_near_it_and_the_unplug_puts_it_back(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, reading, car, limit = await _charging(hass, freezer, level=70.0)
    # Planned to the target while the raise can come, and SpotNav's to stop there, not the car's to end at its limit.
    assert controller.limit_raise_max(car) == 100.0
    assert controller.vehicle_limit_percent(car) == 90.0
    assert controller.vehicle_own_limit_percent(car) == 80.0
    assert not controller.charges_to_vehicle_limit()

    await _later(hass, freezer, 90)
    assert _limit_state(hass, limit) == "80"  # not near the limit yet

    reading.percent = 75.5
    await _later(hass, freezer, 60)
    assert _limit_state(hass, limit) == "90.0"
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["entry_id"] == "halo" and record["plug_in"] == controller._car_start_plug_in()  # noqa: SLF001
    # Raised: the car's own limit is the target now, and no second raise can come in this plug-in; a charge the car
    # ends at it is a reached target.
    assert controller.limit_raise_max(car) == 90.0
    assert controller.vehicle_limit_percent(car) == 90.0
    assert not controller.charges_to_vehicle_limit()

    _forget_interval(hass)
    halo.status("disconnected")
    halo.amps(0.0)
    controller._observe_connection()  # noqa: SLF001
    await hass.async_block_till_done()
    assert _limit_state(hass, limit) == "80.0"


async def test_a_car_not_confirmed_here_is_never_raised_and_its_limit_caps_the_target(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    car_here["here"] = False
    controller, _halo, _reading, car, limit = await _charging(hass, freezer, level=78.0)
    await _later(hass, freezer, 120)
    assert _limit_state(hass, limit) == "80"
    # No raise can come here: planned and ended as before, at the car's own limit.
    assert controller.limit_raise_max(car) is None
    assert controller.vehicle_limit_percent(car) == 80.0
    assert not controller.limit_raise_owns_target(car, 90.0)
    assert controller.charges_to_vehicle_limit()


async def test_a_target_moved_up_after_the_raise_is_capped_at_the_raised_limit(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, _halo, _reading, car, limit = await _charging(hass, freezer, level=78.0)
    await _later(hass, freezer, 60)
    assert _limit_state(hass, limit) == "90.0"
    await controller.async_install(_plan(car, 95.0))
    await hass.async_block_till_done()
    assert controller.vehicle_limit_percent(car) == 90.0
    await _later(hass, freezer, 120)
    assert _limit_state(hass, limit) == "90.0"


async def test_a_charge_that_is_not_the_plans_raises_nothing(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, _halo, _reading, _car_id, limit = await _charging(hass, freezer, level=78.0)
    # The sun's, a person's Start, the car's minimum level: not the plan's charge.
    monkeypatch.setattr(type(controller), "_is_plan_charge", property(lambda _self: False))
    await _later(hass, freezer, 120)
    assert _limit_state(hass, limit) == "80"


async def test_a_target_at_the_limit_writes_nothing(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, _halo, _reading, car, limit = await _charging(hass, freezer, level=78.0, target=80.0)
    await _later(hass, freezer, 120)
    assert _limit_state(hass, limit) == "80"
    assert controller.vehicle_limit_percent(car) == 80.0
    assert controller.charges_to_vehicle_limit()
    assert lr.limit_raise_record(hass, car) is None


async def test_planned_to_the_written_limit_until_the_car_reads_it_back(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, _halo, _reading, car, limit = await _charging(hass, freezer, level=78.0)
    written: list[float] = []

    async def slow_cloud(call: ServiceCall) -> None:
        written.append(float(call.data["value"]))  # the car's integration reads the car again only later

    hass.services.async_register("number", "set_value", slow_cloud)
    await _later(hass, freezer, 60)
    assert written == [90.0]
    assert _limit_state(hass, limit) == "80"
    # Not the old limit meanwhile: the plan's need and stop stay at the target.
    assert controller.vehicle_limit_percent(car) == 90.0
    assert not controller.charges_to_vehicle_limit()


async def test_an_unplug_while_the_raise_is_on_its_way_puts_it_back_when_it_answers(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _store(hass)
    car, limit = _car(hass)
    written: list[float] = []
    release = asyncio.Event()

    async def handle(call: ServiceCall) -> None:
        written.append(float(call.data["value"]))
        if len(written) == 1:
            await release.wait()
        _set_limit(hass, limit, str(call.data["value"]))

    hass.services.async_register("number", "set_value", handle)
    raising = hass.async_create_task(lr.async_raise_limit(hass, car, "charger", PLUG_IN, 90.0, 80.0))
    await asyncio.sleep(0)
    while not written:
        await asyncio.sleep(0)
    await lr.async_put_back_at_unplug(hass, "charger", PLUG_IN, seen=True)  # unplugged meanwhile
    assert written == [90.0], "not written back while the raise's call is still on its way"
    limiter = vehicle_charge_limit.limiter_for(hass)
    monkeypatch.setattr(type(limiter), "retry_after_s", lambda _self, _vid: None)  # no wait out of the interval
    release.set()
    assert await raising == lr.RESULT_OK
    assert written == [90.0, 80.0]
    assert _limit_state(hass, limit) == "80.0"
    record = lr.limit_raise_record(hass, car)
    assert record is not None and not record["active"]


async def test_the_car_ending_at_the_raised_limit_is_a_reached_target_and_the_charger_is_stopped(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, reading, car, limit = await _charging(hass, freezer, level=78.0)
    await _later(hass, freezer, 60)
    assert _limit_state(hass, limit) == "90.0"
    # The car charges on to the raised limit and stops there by itself.
    reading.percent = 90.0
    halo.status("suspended_ev")
    halo.amps(0.0)
    assert not controller._leave_on_wanted()  # noqa: SLF001 - not left on as for a charge to the car's own limit
    await _later(hass, freezer, 3 * 3600)
    assert halo.calls[-1] == "turn_off", "stopped as a reached target, not left on until the unplug"


async def test_a_car_at_its_limit_is_raised_only_soon_after_the_plans_watch_saw_it_end(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, _halo, _reading, _car_id, limit = await _charging(hass, freezer, level=80.0)
    # No charge of the plan's runs (the car ended it, or a person's charge did): only the plan's own end counts.
    monkeypatch.setattr(type(controller), "_is_plan_charge", property(lambda _self: False))
    ended = CarEndedRecord(at=T0, soc=80.0, vehicle=None, wait=None)
    monkeypatch.setattr(type(controller), "_car_ended", property(lambda _self: ended))
    assert not controller._limit_raise_charge_runs()  # noqa: SLF001 - a person's charge the car ended
    controller._plan_car_ended = (controller._session_generation, T0)  # noqa: SLF001 - the plan's watch saw it
    assert controller._limit_raise_charge_runs()  # noqa: SLF001
    freezer.move_to(T0 + timedelta(minutes=11))
    assert not controller._limit_raise_charge_runs()  # noqa: SLF001 - long ago: the car may be asleep
    await _later(hass, freezer, 120)
    assert _limit_state(hass, limit) == "80"
    controller._plan_car_ended = (controller._session_generation - 1, dt_util.utcnow())  # noqa: SLF001
    assert not controller._limit_raise_charge_runs()  # noqa: SLF001 - an earlier plug-in's


async def test_no_raise_after_the_car_ended_the_charge_at_its_own_limit_caps_the_target_there_for_the_plug_in(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The car stops at its own limit (80 %) below the target (90 %) and no raise is made (here: always too soon). Once
    `RAISE_AFTER_PLAN_END_S` has passed since the plan's watch saw the car end the plan's charge, no raise can come in
    this plug-in: the car's own limit caps the target again, the car reads full at it and the plan ends, and the
    planner is told. Before, the target stayed planned past the limit until the unplug, and so did the plan."""
    monkeypatch.setattr(lr, "raise_skip_reason", lambda *_args: lr.SKIP_TOO_SOON)
    controller, halo, _reading, car, limit = await _charging(hass, freezer, level=80.0)
    told: list[tuple[str | None, bool]] = []
    controller.set_car_ended_observer(lambda vehicle_id, full: told.append((vehicle_id, full)))
    assert controller.limit_raise_max(car, 90.0) == 100.0 and controller.vehicle_limit_percent(car) == 90.0
    # The car stops taking the charge at its own limit; the plan's watch sees it end the plan's charge.
    halo.status("suspended_ev")
    halo.amps(0.0)
    await _later(hass, freezer, 6 * 60)
    ended = controller._plan_car_ended  # noqa: SLF001
    assert ended is not None and ended[0] == controller._session_generation  # noqa: SLF001
    assert told == [(car, False)], "not full while a raise was still expected"
    assert controller.plan is not None and controller.limit_raise_max(car, 90.0) == 100.0
    assert _limit_state(hass, limit) == "80"

    await _later(hass, freezer, lrc.RAISE_AFTER_PLAN_END_S + 60)
    assert _limit_state(hass, limit) == "80", "nothing written"
    assert controller.limit_raise_max(car, 90.0) is None
    assert not controller.limit_raise_owns_target(car, 90.0)
    assert controller.vehicle_limit_percent(car) == 80.0
    assert controller.plan is None, "full at its own limit: the plan ended"
    assert told[-1] == (car, True)
    assert len(told) == 2, "given up once for the plug-in"


async def test_a_new_plug_in_expects_a_raise_again_after_one_was_given_up(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, _reading, car, _limit = await _charging(hass, freezer, level=80.0)
    halo.status("suspended_ev")  # the car draws nothing
    halo.amps(0.0)
    controller._plan_car_ended = (controller._session_generation, T0)  # noqa: SLF001 - the plan's watch saw it end
    freezer.move_to(T0 + timedelta(seconds=lrc.RAISE_AFTER_PLAN_END_S - 30))
    controller._look_at_limit_raise_give_up()  # noqa: SLF001
    assert controller.limit_raise_max(car, 90.0) == 100.0, "still within the time a raise may come"
    freezer.move_to(T0 + timedelta(seconds=lrc.RAISE_AFTER_PLAN_END_S + 30))
    controller._look_at_limit_raise_give_up()  # noqa: SLF001
    assert controller.limit_raise_max(car, 90.0) is None
    # Another plug-in (the charger's generation moves at every plug-in and unplug): a raise is expected again.
    controller._session_generation += 1  # noqa: SLF001
    assert controller.limit_raise_max(car, 90.0) == 100.0


async def test_a_car_that_ended_the_charge_well_below_its_own_limit_still_expects_a_raise(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, reading, car, _limit = await _charging(hass, freezer, level=60.0)
    halo.status("suspended_ev")  # the car draws nothing
    halo.amps(0.0)
    controller._plan_car_ended = (controller._session_generation, T0)  # noqa: SLF001
    freezer.move_to(T0 + timedelta(seconds=lrc.RAISE_AFTER_PLAN_END_S + 30))
    controller._look_at_limit_raise_give_up()  # noqa: SLF001
    assert controller.limit_raise_max(car, 90.0) == 100.0, "stopped for a reason of its own: a later charge may raise it"
    reading.percent = 78.0
    controller._look_at_limit_raise_give_up()  # noqa: SLF001
    assert controller.limit_raise_max(car, 90.0) is None


async def test_another_target_or_a_persons_start_expects_a_raise_again_after_one_was_given_up(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    """Given up for the plan's target only: a target raised later in the plug-in (or another car) is planned past the
    car's own limit again and its raise tried, and a person's Start drops the give-up altogether."""
    controller, halo, _reading, car, _limit = await _charging(hass, freezer, level=80.0)
    halo.status("suspended_ev")  # the car draws nothing
    halo.amps(0.0)
    controller._plan_car_ended = (controller._session_generation, T0)  # noqa: SLF001 - the plan's watch saw it end
    freezer.move_to(T0 + timedelta(seconds=lrc.RAISE_AFTER_PLAN_END_S + 30))
    controller._look_at_limit_raise_give_up()  # noqa: SLF001
    await hass.async_block_till_done()
    assert controller.limit_raise_max(car, 90.0) is None
    assert not controller.limit_raise_owns_target(car, 90.0)
    # An hour later the person raises the target: planned to it again while the raise can come, and SpotNav's to stop.
    freezer.tick(timedelta(hours=1))
    assert controller.limit_raise_max(car, 100.0) == 100.0
    assert controller.limit_raise_owns_target(car, 100.0)
    await controller.async_install(_plan(car, 100.0))
    await hass.async_block_till_done()
    assert controller.vehicle_limit_percent(car) == 100.0
    assert not controller.charges_to_vehicle_limit()
    # Another car is not the one given up for.
    assert controller._limit_raise_given_up_for(car, 90.0)  # noqa: SLF001
    assert not controller._limit_raise_given_up_for("another-car", 90.0)  # noqa: SLF001
    # A person's Start drops the give-up, also for the target it was given up for.
    await controller.async_install(_plan(car, 90.0))
    await hass.async_block_till_done()
    assert controller._limit_raise_given_up_for(car, 90.0)  # noqa: SLF001
    await controller.async_start(manual=True)
    await hass.async_block_till_done()
    assert not controller._limit_raise_given_up_for(car, 90.0)  # noqa: SLF001
    assert controller.limit_raise_max(car, 90.0) == 100.0


async def test_a_persons_start_keeps_the_give_up_dropped_until_the_car_ends_the_charge_again(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    """After a person's Start the car's earlier end of the plan's charge gives up the raise no more: the car drawing
    nothing for a while after the Start is no new end. Only an end of the plan's charge after the Start counts again.
    Before, the give-up came back within one look, and the plan was ended at the car's own limit once more."""
    controller, halo, _reading, car, _limit = await _charging(hass, freezer, level=80.0)
    halo.status("suspended_ev")  # the car draws nothing
    halo.amps(0.0)
    controller._plan_car_ended = (controller._session_generation, T0)  # noqa: SLF001 - the plan's watch saw it end
    freezer.move_to(T0 + timedelta(seconds=lrc.RAISE_AFTER_PLAN_END_S + 30))
    controller._look_at_limit_raise_give_up()  # noqa: SLF001
    await hass.async_block_till_done()
    assert controller._limit_raise_given_up_for(car, 90.0)  # noqa: SLF001
    await controller.async_install(_plan(car, 90.0))
    await hass.async_block_till_done()
    await controller.async_start(manual=True)
    await hass.async_block_till_done()
    assert not controller._limit_raise_given_up_for(car, 90.0)  # noqa: SLF001
    # The car still draws nothing; look after look, well past the time a raise may come.
    for _ in range(3):
        freezer.tick(timedelta(seconds=lrc.RAISE_AFTER_PLAN_END_S))
        controller._look_at_limit_raise_give_up()  # noqa: SLF001
        await hass.async_block_till_done()
        assert not controller._limit_raise_given_up_for(car, 90.0), "the end before the Start counts no more"  # noqa: SLF001
    # The car ends a charge of the plan's after the Start: no raise came after that end either, so it is given up.
    ended_at = dt_util.utcnow()
    controller._plan_car_ended = (controller._session_generation, ended_at)  # noqa: SLF001
    freezer.move_to(ended_at + timedelta(seconds=lrc.RAISE_AFTER_PLAN_END_S + 30))
    controller._look_at_limit_raise_give_up()  # noqa: SLF001
    await hass.async_block_till_done()
    assert controller._limit_raise_given_up_for(car, 90.0)  # noqa: SLF001


async def test_the_end_after_a_give_up_leaves_a_plan_for_another_target_alone(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    """The plan changed between the give-up and its end taking the lock: the plan in force is not the one given up
    for, so it is not ended against the car's old limit. The plan given up for is."""
    controller, halo, _reading, car, _limit = await _charging(hass, freezer, level=80.0)
    halo.status("suspended_ev")  # the car draws nothing
    halo.amps(0.0)
    generation = controller._session_generation  # noqa: SLF001
    controller._limit_raise_given_up = (generation, car, 90.0)  # noqa: SLF001 - given up for the 90 % plan
    await controller.async_install(_plan(car, 95.0))  # the target moved meanwhile
    await hass.async_block_till_done()
    await controller._async_car_full_after_raise_given_up()  # noqa: SLF001
    assert controller.plan is not None and controller.plan.target_soc_percent == 95.0, "left alone"

    await controller.async_install(_plan(car, 90.0))
    await hass.async_block_till_done()
    controller._limit_raise_given_up = (generation + 1, car, 90.0)  # noqa: SLF001 - an earlier plug-in's
    await controller._async_car_full_after_raise_given_up()  # noqa: SLF001
    assert controller.plan is not None, "another plug-in's give-up ends nothing"

    controller._limit_raise_given_up = (generation, car, 90.0)  # noqa: SLF001
    await controller._async_car_full_after_raise_given_up()  # noqa: SLF001
    await hass.async_block_till_done()
    assert controller.plan is None, "full at its own limit for the plan given up for: ended"


async def test_the_end_after_a_give_up_does_nothing_once_unloaded_while_it_waited_for_the_lock(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    """The entry is unloaded while the end after a give-up waits for the controller's lock: once it has the lock it
    ends no plan and tells nobody. The same end on a controller still loaded ends the plan."""
    controller, halo, _reading, car, _limit = await _charging(hass, freezer, level=80.0)
    halo.status("suspended_ev")  # the car draws nothing
    halo.amps(0.0)
    told: list[tuple[str | None, bool]] = []
    controller.set_car_ended_observer(lambda vehicle_id, full: told.append((vehicle_id, full)))
    controller._limit_raise_given_up = (controller._session_generation, car, 90.0)  # noqa: SLF001
    async with controller._lock:  # noqa: SLF001 - something else holds the lock while the entry unloads
        ending = hass.async_create_task(controller._async_car_full_after_raise_given_up())  # noqa: SLF001
        await asyncio.sleep(0)
        controller._shut_down = True  # noqa: SLF001
    await ending
    assert controller.plan is not None and told == [], "nothing ended or told after the unload"

    controller._shut_down = False  # noqa: SLF001 - loaded after all: the same end ends the plan
    await controller._async_car_full_after_raise_given_up()  # noqa: SLF001
    await hass.async_block_till_done()
    assert controller.plan is None and told == [(car, True)]


async def test_a_timed_out_raise_that_lands_later_is_stopped_at_the_target_and_put_back(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, reading, car, limit = await _charging(hass, freezer, level=78.0)
    asked = _times_out(hass)
    await _later(hass, freezer, 60)
    assert asked == [90.0]
    assert _limit_state(hass, limit) == "80"
    # Timed out: not taken as made, so the car's own limit caps the target and the car ends the charge at it.
    assert controller.limit_raise_max(car) is None
    assert controller.vehicle_limit_percent(car) == 80.0
    assert controller.charges_to_vehicle_limit()

    # The car took the write after all: the next look counts it as this plug-in's raise.
    _set_limit(hass, limit, "90")
    await _later(hass, freezer, 30)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["result"] == lr.RESULT_OK and record["read_back_at"]
    assert controller.limit_raise_max(car) == 90.0
    assert controller.vehicle_limit_percent(car) == 90.0
    assert not controller.charges_to_vehicle_limit()

    # The car charges on to the raised limit and stops there: a reached target, the charger stopped, not left on.
    reading.percent = 90.0
    halo.status("suspended_ev")
    halo.amps(0.0)
    assert not controller._leave_on_wanted()  # noqa: SLF001
    await _later(hass, freezer, 3 * 3600)
    assert halo.calls[-1] == "turn_off"

    written = _writes(hass)
    halo.status("disconnected")
    controller._observe_connection()  # noqa: SLF001
    await hass.async_block_till_done()
    assert written == [80.0]
    assert _limit_state(hass, limit) == "80.0"


async def test_a_raise_the_limit_never_reads_back_hands_the_target_back_to_the_cars_own_limit(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, _halo, _reading, car, limit = await _charging(hass, freezer, level=78.0)
    asked = _slow_cloud(hass)
    controller._vehicle_limit_reader = lambda _vehicle_id: 80.0  # noqa: SLF001 - the reader keeps the last limit read
    await _later(hass, freezer, 60)
    assert asked == [90.0]
    _set_limit(hass, limit, "unavailable")
    # From the write on the plan counts on the raise, unread.
    assert controller.vehicle_limit_percent(car) == 90.0
    assert not controller.charges_to_vehicle_limit()

    await _later(hass, freezer, lr.UNREAD_FOR_S)
    # Never read back: given up. The car's own limit caps the target, and the car ends the charge at it, as for any
    # target at or above the limit; the plan does not wait at 90 % for energy the car will not take.
    assert controller.limit_raise_max(car) is None
    assert controller.vehicle_limit_percent(car) == 80.0
    assert controller.charges_to_vehicle_limit()
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["active"] and not record.get("let_go")


async def test_the_cars_readings_dropping_out_at_the_plans_end_do_not_leave_a_raised_charge_on(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, reading, car, limit = await _charging(hass, freezer, level=78.0)
    await _later(hass, freezer, 60)
    assert _limit_state(hass, limit) == "90.0"
    # The car stops at the raised limit, and its location or plug reading drops out (asleep, its cloud out).
    reading.percent = 90.0
    halo.status("suspended_ev")
    halo.amps(0.0)
    car_here["here"] = False
    # The raise is recorded for this plug-in: the record and the plug-in decide, not the car's readings now.
    assert controller.limit_raise_max(car) == 90.0
    assert controller.vehicle_limit_percent(car) == 90.0
    assert controller.limit_raise_owns_target(car, 90.0)
    assert not controller.charges_to_vehicle_limit()
    assert not controller._leave_on_wanted()  # noqa: SLF001
    await _later(hass, freezer, 3 * 3600)
    assert halo.calls[-1] == "turn_off", "stopped as a reached target, not left on until the unplug"


async def test_the_cars_readings_dropping_out_before_a_raise_is_recorded_change_nothing(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, _halo, _reading, car, limit = await _charging(hass, freezer, level=70.0)
    assert controller.limit_raise_owns_target(car, 90.0)  # confirmed here, a raise still to come
    car_here["here"] = False
    # As before: no raise comes for a car not confirmed here, its own limit caps the target, and the car ends it.
    assert controller.limit_raise_max(car) is None
    assert not controller.limit_raise_owns_target(car, 90.0)
    assert controller.vehicle_limit_percent(car) == 80.0
    assert controller.charges_to_vehicle_limit()
    await _later(hass, freezer, 120)
    assert _limit_state(hass, limit) == "80"
    assert lr.limit_raise_record(hass, car) is None


async def test_a_recorded_raise_is_this_chargers_only_and_only_until_the_charger_says_unplugged(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, _reading, car, limit = await _charging(hass, freezer, level=78.0)
    await _later(hass, freezer, 60)
    assert controller.limit_raise_max(car) == 90.0
    car_here["here"] = False
    # Another charger's record for the same car is not this charger's raise.
    record = lr.limit_raise_record(hass, car)
    assert record is not None
    store = domain_data(hass).decision_store
    assert store is not None
    await store.async_confirm(lr.DECISION_DOMAIN_VEHICLE_LIMIT_RAISE, car, {**record, "entry_id": "other charger"})
    assert controller.limit_raise_max(car) is None
    assert not controller.limit_raise_owns_target(car, 90.0)
    await store.async_confirm(lr.DECISION_DOMAIN_VEHICLE_LIMIT_RAISE, car, record)
    assert controller.limit_raise_owns_target(car, 90.0)
    # The charger's own word that the car is unplugged ends it, before the put-back has answered.
    halo.status("disconnected")
    assert controller.limit_raise_max(car) is None
    assert not controller.limit_raise_owns_target(car, 90.0)


async def test_a_raise_that_lands_while_the_cars_readings_are_out_is_still_counted(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, _halo, _reading, car, limit = await _charging(hass, freezer, level=78.0)
    _times_out(hass)
    await _later(hass, freezer, 60)
    assert controller.limit_raise_max(car) is None
    car_here["here"] = False
    _set_limit(hass, limit, "90")
    await _later(hass, freezer, 30)
    assert controller.limit_raise_max(car) == 90.0
    assert not controller.charges_to_vehicle_limit()



async def _stopped_at_the_plans_end_with_a_raise_timed_out(
    hass: HomeAssistant, freezer: Any
) -> tuple[ChargingController, Halo, Car, str, str]:
    """A plan to 90 % whose raise timed out, ended at its last window's end, which is the departure (so no top-off
    follows): the charger is stopped and no plan is in force, with the car at 79 %, still plugged in and its limit
    still reading 80 %."""
    controller, halo, reading, car, limit = await _charging(hass, freezer, level=78.0)
    start, end = T0 - timedelta(minutes=5), T0 + timedelta(minutes=10)
    plan = _plan(car, 90.0)
    plan.start, plan.end, plan.departure = start.isoformat(), end.isoformat(), end.isoformat()
    plan.periods = [{"start": start.isoformat(), "end": end.isoformat()}]
    await controller.async_install(plan)
    await hass.async_block_till_done()
    asked = _times_out(hass)
    await _later(hass, freezer, 60)
    assert asked == [90.0]
    reading.percent = 79.0
    await _later(hass, freezer, 10 * 60)
    halo.status("suspended_ev")
    halo.amps(0.0)
    assert halo.calls == ["turn_on", "turn_off"]
    assert controller.plan is None
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["result"] == lr.RESULT_TIMEOUT and record["active"]
    return controller, halo, reading, car, limit


async def test_a_raise_that_lands_after_the_plan_ended_with_the_charger_stopped_starts_nothing(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, reading, car, limit = await _stopped_at_the_plans_end_with_a_raise_timed_out(hass, freezer)

    # The car takes the write after all. No plan is in force, so nothing looks at the limit: the charger stays
    # stopped, and the raise is not counted (yet). The car's own limit reads the raised value by itself.
    _set_limit(hass, limit, "90")
    await _later(hass, freezer, 3600)
    assert halo.calls == ["turn_on", "turn_off"]
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["result"] == lr.RESULT_TIMEOUT and "read_back_at" not in record
    assert controller.limit_raise_max(car) is None
    assert controller.vehicle_own_limit_percent(car) == 90.0

    # A plan for that car in the same plug-in (Auto plans on the limit the car reads, 90 % now): its first look
    # counts the raise, so the target is SpotNav's to stop at, not the car's to end at its limit.
    await controller.async_install(_plan(car, 90.0))
    await hass.async_block_till_done()
    assert halo.calls[-1] == "turn_on"
    halo.draws()
    await _later(hass, freezer, 30)
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["result"] == lr.RESULT_OK and record["read_back_at"]
    assert controller.limit_raise_max(car) == 90.0
    assert controller.limit_raise_owns_target(car, 90.0)
    assert not controller.charges_to_vehicle_limit()
    reading.percent = 90.0
    halo.status("suspended_ev")
    halo.amps(0.0)
    await _later(hass, freezer, 3 * 3600)
    assert halo.calls[-1] == "turn_off", "stopped as a reached target, not left on until the unplug"

    # And the unplug puts the limit back.
    written = _writes(hass)
    halo.status("disconnected")
    controller._observe_connection()  # noqa: SLF001
    await hass.async_block_till_done()
    assert written == [80.0]
    assert _limit_state(hass, limit) == "80.0"


async def test_a_raise_that_lands_after_the_plan_ended_and_is_never_planned_for_is_put_back_at_the_unplug(
    hass: HomeAssistant, freezer: Any, car_here: dict[str, bool]
) -> None:
    controller, halo, _reading, car, limit = await _stopped_at_the_plans_end_with_a_raise_timed_out(hass, freezer)
    _set_limit(hass, limit, "90")
    await _later(hass, freezer, 3600)
    # No plan came again: the raise was never counted, and the unplug still puts back the limit that reads what
    # SpotNav asked for.
    written = _writes(hass)
    halo.status("disconnected")
    controller._observe_connection()  # noqa: SLF001
    await hass.async_block_till_done()
    assert halo.calls == ["turn_on", "turn_off"]
    assert written == [80.0]
    assert _limit_state(hass, limit) == "80.0"
    record = lr.limit_raise_record(hass, car)
    assert record is not None and record["put_back"] == "ok" and not record["active"]
