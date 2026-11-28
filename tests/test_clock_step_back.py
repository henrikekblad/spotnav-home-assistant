"""A clock step back holds a gap one gap at most (`core/clock.py`): a stamp further in the future than its gap is
taken as stamped when the step is seen, so the clock back to 1970 after an RTC failure holds no charge or battery
until the clock returns. A smaller step back keeps the strict rule (not yet elapsed until the clock reaches the stamp
and the gap after it), and a step forward is an elapsed gap as before."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.battery.commands import SIGENERGY_CONTROL
from custom_components.spotnav.battery.executor import REARM_S, Executor
from custom_components.spotnav.const import REGULATOR_DWELL_S
from custom_components.spotnav.core import events as ev
from custom_components.spotnav.core.clock import CLOCK_STEP_TOLERANCE_S, stamp_after_step_back
from custom_components.spotnav.core.ownership import (
    PERSON_HOLD_STOP_GAP_S,
    PERSON_HOLD_WINDOW_S,
    SAFETY_RESUME_GAP_S,
    clock_rebased,
    decide,
)
from custom_components.spotnav.core.session import ChargeSession
from custom_components.spotnav.execution.controller.decide import balancing as charger_decide

from tests.test_battery_hold import ARM_S, T0 as HOLD_T0, _armed_hold, _inputs as _hold_inputs, _run as _hold_run
from tests.battery_control_fakes import SIGENERGY_STATES, T0 as BATTERY_T0, FakeBattery, run
from tests.test_field_safety_stop_23_november import _HOUSE, _STEP_S, _resumes_fed, _stopped_for_safety, _the_night

T0 = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
EPOCH = datetime(1970, 1, 1, 0, 5, tzinfo=UTC)
GAP = 300.0


@pytest.mark.parametrize(
    ("stamp", "now", "kept"),
    [
        (None, T0, None),
        # A stamp in the past, however far (a step forward): kept, its gap is over.
        (T0 - timedelta(seconds=10), T0, T0 - timedelta(seconds=10)),
        (T0 - timedelta(days=400), T0, T0 - timedelta(days=400)),
        # A small step back: kept, the gap runs until the clock reaches the stamp and the gap after it.
        (T0 + timedelta(seconds=5), T0, T0 + timedelta(seconds=5)),
        (T0 + timedelta(seconds=GAP), T0, T0 + timedelta(seconds=GAP)),
        (T0 + timedelta(seconds=GAP + CLOCK_STEP_TOLERANCE_S), T0, T0 + timedelta(seconds=GAP + CLOCK_STEP_TOLERANCE_S)),
        # A step back further than the gap: stamped now.
        (T0 + timedelta(seconds=GAP + CLOCK_STEP_TOLERANCE_S + 1), T0, T0),
        (T0 + timedelta(hours=1), T0, T0),
        # The clock back to 1970.
        (T0, EPOCH, EPOCH),
    ],
)
def test_a_stamp_further_ahead_than_its_gap_is_taken_as_now(
    stamp: datetime | None, now: datetime, kept: datetime | None
) -> None:
    assert stamp_after_step_back(stamp, now, GAP) == kept


@pytest.mark.parametrize(
    ("stopped_at", "now", "running"),
    [
        # A small step back: the gap has not elapsed.
        (T0 + timedelta(seconds=5), T0, True),
        # The clock back to 1970: stamped now, so the gap runs (one gap from the step).
        (T0, EPOCH, True),
        # A step forward past the gap: over.
        (T0, T0 + timedelta(days=30), False),
    ],
)
def test_the_safety_gap_after_a_clock_step(stopped_at: datetime, now: datetime, running: bool) -> None:
    assert (
        charger_decide.safety_gap_running(held_for_safety=True, safety_stopped_at=stopped_at, now=now, gap_s=GAP)
        is running
    )


def _held(stopped_at: datetime) -> ChargeSession:
    return ChargeSession(
        plugged=True, balancing_paused=True, paused_origin="plan", held_for_safety=True, safety_stopped_at=stopped_at
    )


def _resumes(session: ChargeSession, now: datetime) -> tuple[ChargeSession, bool]:
    session, commands = decide(session, ev.BalancingResume(), now)
    return session, any(command.kind == "start" for command in commands)


@pytest.mark.parametrize(
    ("step", "held_s"),
    [
        # A small step back: held until the clock reaches the stamp and the gap after it.
        (timedelta(seconds=-60), SAFETY_RESUME_GAP_S + 60),
        # The clock back to 1970: held one gap from the step, not until the clock returns.
        (EPOCH - T0, SAFETY_RESUME_GAP_S),
    ],
    ids=["small_step_back", "back_to_1970"],
)
def test_the_core_holds_a_safety_stop_one_gap_after_a_big_step_back(step: timedelta, held_s: float) -> None:
    session = _held(T0)
    seen = T0 + step
    session, resumed = _resumes(session, seen)
    assert not resumed
    session, resumed = _resumes(session, seen + timedelta(seconds=held_s - 1))
    assert not resumed
    _session, resumed = _resumes(session, seen + timedelta(seconds=held_s))
    assert resumed


def test_a_step_forward_resumes_at_once() -> None:
    _session, resumed = _resumes(_held(T0), T0 + timedelta(days=2))
    assert resumed


def test_every_gap_stamp_of_the_session_is_rebased_and_one_within_its_gap_is_kept() -> None:
    session = _held(T0).with_changes(
        hold_tried_at=T0, hold_stop_times=(T0 - timedelta(seconds=10), T0)
    )
    assert clock_rebased(session, T0 - timedelta(seconds=PERSON_HOLD_STOP_GAP_S)) is session
    back = EPOCH
    rebased = clock_rebased(session, back)
    assert rebased.safety_stopped_at == back and rebased.hold_tried_at == back
    assert rebased.hold_stop_times == (back, back)
    # A step back within the person hold's window keeps its stops, past its last try's gap re-stamps that.
    within = T0 - timedelta(seconds=PERSON_HOLD_WINDOW_S - 100)
    rebased = clock_rebased(session, within)
    assert rebased.hold_stop_times == session.hold_stop_times and rebased.hold_tried_at == within


async def test_a_clock_back_to_1970_holds_the_safety_stop_one_gap_and_resumes_then(
    hass: HomeAssistant, monkeypatch, freezer
) -> None:
    """A plan's charge stopped for safety, then the clock steps back to 1970 (an RTC failure): the controller reads
    the gap as running from the step, keeps the re-stamped session (the stored record carries no safety stamp, as
    before: a restart ends the hold), and the regulator resumes the charge one gap and its dwell after the step."""
    night = await _the_night(hass, monkeypatch, freezer, "clockback")
    cc = night.cc
    await _stopped_for_safety(night)
    night.house = _HOUSE

    freezer.move_to(EPOCH)
    assert cc.safety_gap_running
    session = cc.session_runner.session
    assert session.safety_stopped_at == EPOCH and session.held_for_safety

    record = cc._session_record()  # noqa: SLF001 - the record as saved
    assert record is not None
    reloaded = ChargeSession.from_store(record[1])
    assert reloaded.balancing_paused and reloaded.safety_stopped_at is None and not reloaded.held_for_safety

    starts = night.starts
    await night.run(SAFETY_RESUME_GAP_S - 2 * _STEP_S)
    assert night.starts == starts and not night.on, night.log()
    assert _resumes_fed(night) == 0
    await night.run(2 * _STEP_S + REGULATOR_DWELL_S + 2 * _STEP_S)
    assert night.starts == starts + 1 and night.on, night.log()
    assert cc.session_runner.session.owner == "plan"


def test_the_battery_takes_control_again_one_rearm_after_a_big_step_back() -> None:
    """A hand-back, then the clock steps back a day: the re-arm counts from the step, not from the hand-back's
    stamp a day ahead. A small step back keeps the hand-back's own stamp."""
    executor = Executor(SIGENERGY_CONTROL)
    battery = FakeBattery(SIGENERGY_CONTROL, dict(SIGENERGY_STATES))
    now, _ = run(executor, battery, BATTERY_T0, 6, "grid_charge", 3.0)
    assert executor.state.phase == "active"
    now, _ = run(executor, battery, now, 6, None)
    released = executor.state.released_at
    assert executor.state.phase == "idle" and released is not None

    small = now - timedelta(seconds=60)
    run(executor, battery, small, 1, "grid_charge", 3.0)
    assert executor.state.released_at == released and executor.state.phase == "idle", "the re-arm is quiet"

    back = now - timedelta(days=1)
    run(executor, battery, back, 1, "grid_charge", 3.0)
    assert executor.state.released_at == back and executor.state.phase == "idle"
    run(executor, battery, back + timedelta(seconds=REARM_S), 6, "grid_charge", 3.0)
    assert executor.state.phase == "active"


def test_the_hold_counts_its_re_arm_from_a_big_step_back() -> None:
    """The battery hold's last change a day ahead (the clock stepped back): its re-arm and arming count from the
    step, as after a hand-back on time (`test_battery_hold.test_a_new_hold_waits_after_a_restore`)."""
    memory, _ = _armed_hold()
    released_at = HOLD_T0 + timedelta(seconds=ARM_S + 5)
    memory, _ = _hold_run(memory, _hold_inputs(released_at, grid_charging=False))

    back = released_at - timedelta(days=1)
    memory, decisions = _hold_run(memory, _hold_inputs(back), _hold_inputs(back + timedelta(seconds=ARM_S)))
    assert decisions == [] and memory.last_change == back
    _memory, [decision] = _hold_run(memory, _hold_inputs(back + timedelta(seconds=REARM_S + 1)))
    assert decision.action == "would_write"
