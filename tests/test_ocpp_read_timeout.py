"""An OCPP `get_configuration` read that never answers.

Every write to an OCPP charge point reads its `AssignedCurrent` slot first, under the charger's write lock. That
first read had no bound, so one that never answered held the lock for good: a stop waited behind it, a lowering the
fuse needs was never sent or judged, and the hand-back at a removal never ended. Each read is bounded now; a lowering
the fuse needs whose first read gives no answer is a refused lowering, and the charge is stopped.

The real charging controller and OCPP path; the `ocpp` services are the fakes, and the event loop's own clock is
moved, so every `asyncio.timeout` runs out without waiting.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse

from custom_components.spotnav.execution.chargers.ocpp import OCPP_READ_TIMEOUT_S, OCPP_VERIFY_TIMEOUT_S

from .test_writes_through_site import _at_ten


async def _pass(monkeypatch: Any, seconds: float) -> None:
    """Move the event loop's clock on by `seconds`, a second at a time, letting what is due run."""
    loop = asyncio.get_running_loop()
    real = type(loop).time.__get__(loop)
    moved = getattr(loop, "_test_moved", 0.0)
    for _ in range(round(seconds)):
        moved += 1.0
        loop._test_moved = moved  # type: ignore[attr-defined]  # noqa: SLF001
        monkeypatch.setattr(loop, "time", lambda: real() + loop._test_moved, raising=False)  # type: ignore[attr-defined]  # noqa: SLF001
        for _turn in range(10):
            await asyncio.sleep(0)


def _unanswered_reads(hass: HomeAssistant, answer: str = "1.10,2.10") -> tuple[asyncio.Event, list[ServiceCall]]:
    """`ocpp.get_configuration` gives no answer until the event is set; then `answer`."""
    answered, calls = asyncio.Event(), []

    async def handler(call: ServiceCall) -> dict[str, Any]:
        calls.append(call)
        await answered.wait()
        return {"value": answer}

    hass.services.async_register("ocpp", "get_configuration", handler, supports_response=SupportsResponse.ONLY)
    return answered, calls


async def _turns() -> None:
    for _turn in range(10):
        await asyncio.sleep(0)


async def test_a_read_that_never_answers_is_given_up_on(hass: HomeAssistant, monkeypatch: Any, freezer: Any) -> None:
    halo = await _at_ten(hass, monkeypatch, freezer, "read")
    answered, calls = _unanswered_reads(hass)
    reading = hass.async_create_task(halo.cc.adapter.current.async_read_assigned_current())
    await _turns()
    assert calls
    await _pass(monkeypatch, OCPP_READ_TIMEOUT_S - 2.0)
    assert not reading.done(), "a slow charge point is waited for"
    await _pass(monkeypatch, 4.0)
    assert reading.done() and reading.result() is None
    answered.set()
    await hass.async_block_till_done()


async def test_a_read_that_answers_late_but_in_time_still_writes(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """No extra failure for a charge point that takes its seconds: the write goes out on the answer."""
    halo = await _at_ten(hass, monkeypatch, freezer, "slow")
    halo.configure.clear()
    answered, calls = _unanswered_reads(hass)
    raising = hass.async_create_task(halo.cc.async_apply_regulated_current(12, must_lower=False))
    await _turns()
    assert calls
    await _pass(monkeypatch, OCPP_READ_TIMEOUT_S - 2.0)
    answered.set()
    written = await raising
    assert written.written and halo.written() == ["1.12,2.10"] and halo.turn_off == []


@pytest.mark.parametrize("stop", ["person", "pause"])
async def test_a_stop_goes_out_though_a_raise_s_read_never_answers(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any, stop: str
) -> None:
    """A raise is on its way and its read hangs. A person's Stop, or load balancing's pause, waits for that read's
    bound at most, then goes out; the raise is given up on and writes nothing, before or after the stop."""
    halo = await _at_ten(hass, monkeypatch, freezer, f"stop_{stop}")
    halo.configure.clear()
    answered, calls = _unanswered_reads(hass)
    raising = hass.async_create_task(halo.cc.async_apply_regulated_current(12, must_lower=False))
    await _turns()
    assert calls
    if stop == "person":
        stopping = hass.async_create_task(halo.cc.async_stop(by_person=True))
    else:
        stopping = hass.async_create_task(halo.cc.async_apply_regulated_current(0, must_lower=True))
    await _pass(monkeypatch, OCPP_READ_TIMEOUT_S + 2.0)
    assert len(halo.turn_off) == 1, "the stop has not been sent"
    assert raising.done() and raising.result().written is False
    assert raising.result().code == "assigned_current_unreadable"
    answered.set()
    await stopping
    await hass.async_block_till_done()
    assert halo.written() == [] and len(halo.turn_off) == 1


async def test_a_lowering_the_fuse_needs_whose_first_read_never_answers_stops_the_charge(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The first read of a must-lower has the read-back's own bound: unanswered, the lowering is refused and the
    charge is stopped, with no second read of what the charger carries (it has just shown that it cannot be read)."""
    halo = await _at_ten(hass, monkeypatch, freezer, "must")
    halo.configure.clear()
    answered, calls = _unanswered_reads(hass)
    lowering = hass.async_create_task(halo.cc.async_apply_regulated_current(8, must_lower=True))
    await _turns()
    assert len(calls) == 1
    await _pass(monkeypatch, OCPP_VERIFY_TIMEOUT_S - 2.0)
    assert halo.turn_off == [] and not lowering.done()
    await _pass(monkeypatch, 4.0)
    assert len(halo.turn_off) == 1, "the charge was not stopped"
    answer = await lowering
    assert (answer.outcome, answer.code) == ("stopped", "safety_stop")
    assert len(calls) == 1 and halo.written() == []
    answered.set()
    await hass.async_block_till_done()


async def test_a_lowering_whose_first_read_answers_is_written_and_stops_nothing(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    halo = await _at_ten(hass, monkeypatch, freezer, "answers")
    halo.configure.clear()
    answer = await halo.cc.async_apply_regulated_current(8, must_lower=True)
    assert answer.written and halo.written() == ["1.8,2.10"] and halo.turn_off == []


async def test_a_removal_ends_though_the_charge_point_never_answers(
    hass: HomeAssistant, monkeypatch: Any, freezer: Any
) -> None:
    """The hand-back at a removal reads what the charger carries first: bounded too, so the entry goes."""
    halo = await _at_ten(hass, monkeypatch, freezer, "removal")
    answered, _calls = _unanswered_reads(hass)
    removing = hass.async_create_task(hass.config_entries.async_remove(halo.charger.entry_id))
    await _pass(monkeypatch, 60.0)
    done = removing.done()
    answered.set()
    await removing
    await hass.async_block_till_done()
    assert done, "the charger's entry is still being removed a minute later"
