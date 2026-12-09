"""The stop's pure decisions (`execution/controller/decide/stop.py`), table by table: the settle, the deferral of an
automatic stop, the stop's route, the boost a stop ends on a charger at rest, the boost that begins under a person's
Stop, whose the stopped state is, the top-off it ends, and an automatic stop not done."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.spotnav.execution.controller.const import (
    EXECUTION_STOP_HELD_AT_FLOOR,
    EXECUTION_STOP_NOT_EXECUTED,
)
from custom_components.spotnav.execution.controller.decide import stop as decide

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("since", "settling"),
    [(None, False), (T0, True), (T0 - timedelta(seconds=29), True), (T0 - timedelta(seconds=30), False),
     # A stop stamped after now (the clock stepped back): its settle has not elapsed (refactor finding S3-2).
     (T0 + timedelta(seconds=1), True), (T0 + timedelta(hours=1), True)],
)
def test_stop_settling(since: datetime | None, settling: bool) -> None:
    assert decide.stop_settling(since, T0, 30.0) is settling


@pytest.mark.parametrize(
    ("defer", "needed", "observed", "deferred"),
    [
        (True, False, None, True),
        (False, False, None, False),
        (True, True, None, False),
        (True, False, False, False),
        (True, False, True, False),
    ],
)
def test_stop_deferred(defer: bool, needed: bool, observed: bool | None, deferred: bool) -> None:
    assert decide.stop_deferred(defer_unready=defer, stop_needed=needed, control_observation=observed) is deferred


@pytest.mark.parametrize(
    ("needed", "urgent", "pending", "observed", "settling", "send", "start", "unobserved"),
    [
        # A charge to stop: sent, unless an automatic stop meets one of ours still settling.
        (True, False, False, True, False, "send", False, False),
        (True, False, False, True, True, "settled", False, False),
        (True, True, False, True, True, "send", False, False),
        # A start of ours unanswered: any stop answers it, an automatic one (a window's end, a re-arm, a target)
        # too, so a start that lands late never runs past the stop (refactor finding S3-1).
        (False, True, True, False, False, "send", True, False),
        (False, False, True, False, True, "settled", True, False),
        (False, False, True, False, False, "send", True, False),
        (False, False, True, None, False, "send", True, False),
        # Nothing to stop: the core still hears of a stop while the control reads something.
        (False, True, False, False, False, "unfed", False, False),
        (False, False, False, False, False, "unfed", False, False),
        (False, True, False, None, False, "nothing", False, True),
        (False, False, False, None, True, "nothing", False, True),
    ],
)
def test_plan_stop(
    needed: bool,
    urgent: bool,
    pending: bool,
    observed: bool | None,
    settling: bool,
    send: str,
    start: bool,
    unobserved: bool,
) -> None:
    plan = decide.plan_stop(
        stop_needed=needed,
        urgent=urgent,
        start_pending=pending,
        control_observation=observed,
        settling=settling,
    )
    assert plan == decide.StopPlan(send, start, unobserved)


@pytest.mark.parametrize(
    ("resting", "boosting", "can_end", "since_last_s", "ends"),
    [
        (True, True, True, None, True),
        (False, True, True, None, False),  # not at rest: the stop itself ends what runs
        (True, False, True, None, False),  # at rest on the surplus, or waiting for it
        (True, True, False, None, False),  # no service named for it
        (True, True, True, 30.0, False),  # ended a moment ago: the status may still read the boost
        (True, True, True, 120.0, True),
        (True, True, True, -5.0, True),  # the clock stepped back
    ],
)
def test_ends_boost(resting: bool, boosting: bool, can_end: bool, since_last_s: float | None, ends: bool) -> None:
    assert (
        decide.ends_boost(
            resting=resting, boosting=boosting, can_end=can_end, since_last_s=since_last_s, settle_s=120.0
        )
        is ends
    )


@pytest.mark.parametrize(
    ("held", "start_pending", "ended", "resting", "boosting", "can_end", "since_last_s", "ends"),
    [
        # A boost seen at rest under a person's Stop is ended, also long after a stop last ended one.
        (True, False, False, True, True, True, None, True),
        (True, False, False, True, True, True, 3600.0, True),
        # Not a second time in the plug-in: a boost that begins after the one ending is the person's.
        (True, False, True, True, True, True, None, False),
        (True, False, True, True, True, True, 3600.0, False),
        # With no person's Stop a boost at rest is left alone, as before.
        (False, False, False, True, True, True, None, False),
        # The person's Start is on its way: it replaces their Stop.
        (True, True, False, True, True, True, None, False),
        # A boost the Stop itself just ended may still read as one until the charger's next report.
        (True, False, False, True, True, True, 30.0, False),
        (True, False, False, True, True, True, 120.0, True),
        # Not at rest (the charger's stop holds it), nothing boosting, or no service to end one with.
        (True, False, False, False, False, True, None, False),
        (True, False, False, True, False, True, None, False),
        (True, False, False, True, True, False, None, False),
    ],
)
def test_ends_boost_under_stop(
    held: bool,
    start_pending: bool,
    ended: bool,
    resting: bool,
    boosting: bool,
    can_end: bool,
    since_last_s: float | None,
    ends: bool,
) -> None:
    assert (
        decide.ends_boost_under_stop(
            held_off_by_person=held,
            start_pending=start_pending,
            ended_this_plug_in=ended,
            resting=resting,
            boosting=boosting,
            can_end=can_end,
            since_last_s=since_last_s,
            settle_s=120.0,
        )
        is ends
    )


@pytest.mark.parametrize(
    ("by_person", "held", "span", "own"),
    [(True, False, False, None), (True, True, True, None), (False, False, False, True), (False, True, False, False),
     (False, False, True, False)],
)
def test_own_stop_after_send(by_person: bool, held: bool, span: bool, own: bool | None) -> None:
    assert decide.own_stop_after_send(by_person=by_person, held_off_by_person=held, span_pause=span) is own


@pytest.mark.parametrize(
    ("running", "balancing", "ends"), [(True, False, True), (True, True, False), (False, False, False)]
)
def test_ends_top_off(running: bool, balancing: bool, ends: bool) -> None:
    assert decide.ends_top_off(top_off_running=running, balancing=balancing) is ends


@pytest.mark.parametrize(
    ("code", "ready", "charging", "control_on", "expected"),
    [
        (EXECUTION_STOP_HELD_AT_FLOOR, True, True, True, decide.AutomaticStopNotDone("floor_retry", False, True)),
        (EXECUTION_STOP_HELD_AT_FLOOR, False, False, False, decide.AutomaticStopNotDone("floor_retry", False, True)),
        (EXECUTION_STOP_NOT_EXECUTED, True, True, False, decide.AutomaticStopNotDone("retry", False, True)),
        (EXECUTION_STOP_NOT_EXECUTED, False, False, True, decide.AutomaticStopNotDone("retry", True, True)),
        (EXECUTION_STOP_NOT_EXECUTED, True, False, False, decide.AutomaticStopNotDone("nothing_left", False, False)),
        (EXECUTION_STOP_NOT_EXECUTED, False, False, False, decide.AutomaticStopNotDone("owed_only", True, False)),
    ],
)
def test_automatic_stop_not_done(
    code: str, ready: bool, charging: bool, control_on: bool, expected: decide.AutomaticStopNotDone
) -> None:
    assert decide.automatic_stop_not_done(code, ready=ready, charging=charging, control_on=control_on) == expected
