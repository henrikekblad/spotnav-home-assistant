"""Load balancing's pure decisions on one charger (`execution/controller/decide/balancing.py`), table by table: the
regulator write's outcome, the refused must-lower rule (a stop unless what the charger carries is known and not
above the proposal), how the stop is told, the assumed current, the safety gap and the restore."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.spotnav.execution.charger_outcomes import (
    ASSIGN_ASSIGNED,
    ASSIGN_FLASH_GUARD,
    ASSIGN_NO_TARGET,
    ASSIGN_RATE_LIMITED,
    ASSIGN_READ_FAILED,
    ASSIGN_TARGET_UNAVAILABLE,
    ASSIGN_UNCHANGED,
    ASSIGN_UNCONFIRMED,
    ASSIGN_UNSUPPORTED,
    ASSIGN_WRITE_FAILED,
)
from custom_components.spotnav.execution.controller.const import (
    REGULATED_HELD,
    REGULATED_SHUT_DOWN,
    REGULATED_STOPPING,
    REGULATED_WROTE,
    RESTORE_FAILED,
    RESTORE_NO_AUTHORITATIVE_CURRENT,
    RESTORE_NOT_NEEDED,
    RESTORE_RESTORED,
)
from custom_components.spotnav.execution.controller.decide import balancing as decide
from custom_components.spotnav.execution.controller.decide.answers import CurrentRestore, RegulatedWrite

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("amps", "floor", "below"),
    [(5, 6, True), (6, 6, False), (5.9999999999, 6, False), (2, 1.4, False), (1, 1.4, True)],
)
def test_below_floor(amps: float, floor: float, below: bool) -> None:
    assert decide.below_floor(amps, floor) is below


@pytest.mark.parametrize(
    ("outcome", "must_lower", "confirm", "answer", "read"),
    [
        (REGULATED_STOPPING, True, False, RegulatedWrite(REGULATED_HELD, REGULATED_STOPPING, False), False),
        (REGULATED_SHUT_DOWN, True, True, RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False), False),
        (ASSIGN_ASSIGNED, True, True, RegulatedWrite(REGULATED_WROTE, ASSIGN_ASSIGNED, True), False),
        (ASSIGN_UNCHANGED, False, False, RegulatedWrite(REGULATED_WROTE, ASSIGN_UNCHANGED, True), False),
        # Unconfirmed is in effect, unless the path had to confirm a must-lower.
        (ASSIGN_UNCONFIRMED, True, False, RegulatedWrite(REGULATED_WROTE, ASSIGN_UNCONFIRMED, True), False),
        (ASSIGN_UNCONFIRMED, True, True, None, False),
        (ASSIGN_UNCONFIRMED, False, True, RegulatedWrite(REGULATED_HELD, ASSIGN_UNCONFIRMED, False), False),
        # A refusal holds unless the fuse needs the lowering.
        (ASSIGN_RATE_LIMITED, False, False, RegulatedWrite(REGULATED_HELD, ASSIGN_RATE_LIMITED, False), False),
        (ASSIGN_FLASH_GUARD, False, False, RegulatedWrite(REGULATED_HELD, ASSIGN_FLASH_GUARD, False), False),
        (ASSIGN_RATE_LIMITED, True, False, None, True),
        (ASSIGN_WRITE_FAILED, True, False, None, True),
        # Outcomes that already say the charger cannot be read: no read, a stop.
        (ASSIGN_READ_FAILED, True, False, None, False),
        (ASSIGN_NO_TARGET, True, False, None, False),
        (ASSIGN_TARGET_UNAVAILABLE, True, False, None, False),
    ],
)
def test_judge_regulated_write(
    outcome: str, must_lower: bool, confirm: bool, answer: RegulatedWrite | None, read: bool
) -> None:
    judged = decide.judge_regulated_write(outcome, must_lower=must_lower, confirm=confirm)
    assert judged.answer == answer
    assert judged.read_carried is read


@pytest.mark.parametrize(
    ("present", "written", "carried"),
    [(None, None, None), (None, 10, None), (16, None, 16), (10, 14, 14), (16, 10, 16)],
)
def test_carried_counts_the_last_accepted_write_but_never_stands_in_for_a_read(
    present: float | None, written: float | None, carried: float | None
) -> None:
    assert decide.carried_a(present, written) == carried


@pytest.mark.parametrize(
    ("amps", "carried", "outcome", "power", "expected"),
    [
        # Unknown is a stop: never the request on record nor the last write alone.
        (12, None, ASSIGN_WRITE_FAILED, False, decide.RefusedLowering(True)),
        (12, 16, ASSIGN_TARGET_UNAVAILABLE, False, decide.RefusedLowering(True)),
        # At or below what it carries: nothing to lower.
        (12, 12, ASSIGN_WRITE_FAILED, False, decide.RefusedLowering(False)),
        (14, 10, ASSIGN_RATE_LIMITED, True, decide.RefusedLowering(False)),
        # The rate limit: remembered, and counted as an interval stop on a DC charger only.
        (8, 16, ASSIGN_RATE_LIMITED, False, decide.RefusedLowering(True, rate_limited=True)),
        (8, 16, ASSIGN_RATE_LIMITED, True, decide.RefusedLowering(True, note_interval_stop=True, rate_limited=True)),
        (8, None, ASSIGN_UNCONFIRMED, True, decide.RefusedLowering(True)),
    ],
)
def test_refused_lowering(
    amps: float, carried: float | None, outcome: str, power: bool, expected: decide.RefusedLowering
) -> None:
    assert decide.refused_lowering(amps, carried, outcome=outcome, power_control=power) == expected


@pytest.mark.parametrize(
    ("code", "cause", "paused", "power", "told"),
    [
        ("pause", None, False, False, "pause"),
        ("pause", None, True, True, "already_paused"),
        ("safety_stop", ASSIGN_RATE_LIMITED, False, True, "dc_interval"),
        ("safety_stop", ASSIGN_RATE_LIMITED, False, False, "safety"),
        ("safety_stop", ASSIGN_WRITE_FAILED, True, True, "safety"),
        ("safety_stop", None, False, False, "safety"),
    ],
)
def test_regulated_stop_told(code: str, cause: str | None, paused: bool, power: bool, told: str) -> None:
    assert decide.regulated_stop_told(code, cause, paused=paused, power_control=power) == told


@pytest.mark.parametrize(
    ("setting", "plan", "maximum", "amps", "why"),
    [
        (10, 16, None, 10, "the charging current set"),
        (None, 16, None, 16, "the plan's current"),
        (None, None, None, 16, "16 A"),
        (None, None, 13.0, 13, "the current limit's maximum"),
        (20, None, 16.0, 16, "the current limit's maximum"),
        # A maximum below the floor is no usable maximum; one above the current caps nothing.
        (None, None, 4.0, 16, "16 A"),
        (10, None, 32.0, 10, "the charging current set"),
    ],
)
def test_assumed_balancing_current(
    setting: int | None, plan: int | None, maximum: float | None, amps: int, why: str
) -> None:
    assumed = decide.assumed_balancing_current(
        setting_amps=setting, plan_amps=plan, assumed_a=16, limit_max_a=maximum, floor_a=6.0
    )
    assert (assumed.amps, assumed.why) == (amps, why)


@pytest.mark.parametrize(
    ("held", "stopped_at", "gap_s", "running"),
    [
        (False, T0 - timedelta(seconds=10), 300, False),
        (True, None, 300, False),
        (True, T0 - timedelta(seconds=299), 300, True),
        (True, T0 - timedelta(seconds=300), 300, False),
        (True, T0, 300, True),
        # A stop stamped after now (the clock stepped back): its gap has not elapsed (refactor finding S3-2).
        (True, T0 + timedelta(seconds=5), 300, True),
        (True, T0 + timedelta(seconds=900), 300, True),
    ],
)
def test_safety_gap_running(held: bool, stopped_at: datetime | None, gap_s: float, running: bool) -> None:
    assert (
        decide.safety_gap_running(held_for_safety=held, safety_stopped_at=stopped_at, now=T0, gap_s=gap_s) is running
    )


@pytest.mark.parametrize(
    ("code", "lowered", "expected"),
    [
        (ASSIGN_NO_TARGET, False, CurrentRestore(RESTORE_NOT_NEEDED, None, None, 10)),
        (ASSIGN_NO_TARGET, True, CurrentRestore(RESTORE_FAILED, ASSIGN_NO_TARGET, None, 10)),
        (ASSIGN_UNSUPPORTED, True, CurrentRestore(RESTORE_FAILED, ASSIGN_UNSUPPORTED, None, 10)),
    ],
)
def test_restore_unavailable(code: str, lowered: bool, expected: CurrentRestore) -> None:
    assert decide.restore_unavailable(code, target=10, lowered_by_balancing=lowered) == expected


@pytest.mark.parametrize(
    ("target", "actual", "lowered", "expected"),
    [
        (None, 8, True, CurrentRestore(RESTORE_FAILED, RESTORE_NO_AUTHORITATIVE_CURRENT, 8, None)),
        (None, 8, False, CurrentRestore(RESTORE_NOT_NEEDED, None, 8, None)),
        (10, 10, True, CurrentRestore(RESTORE_NOT_NEEDED, None, 10, 10)),
        (10, 16, False, CurrentRestore(RESTORE_NOT_NEEDED, None, 16, 10)),
        (10, None, False, CurrentRestore(RESTORE_FAILED, ASSIGN_READ_FAILED, None, 10)),
        # Written: balancing lowered it, or it carries less than the target.
        (10, 16, True, None),
        (10, None, True, None),
        (10, 6, False, None),
    ],
)
def test_restore_before_write(
    target: int | None, actual: int | None, lowered: bool, expected: CurrentRestore | None
) -> None:
    assert decide.restore_before_write(target=target, actual=actual, lowered_by_balancing=lowered) == expected


@pytest.mark.parametrize(
    ("outcome", "ocpp", "restored"),
    [
        (ASSIGN_ASSIGNED, True, True),
        (ASSIGN_UNCHANGED, True, False),
        (ASSIGN_UNCONFIRMED, True, False),
        (ASSIGN_ASSIGNED, False, True),
        (ASSIGN_UNCHANGED, False, True),
        (ASSIGN_UNCONFIRMED, False, False),
        (ASSIGN_RATE_LIMITED, False, False),
    ],
)
def test_restore_after_write(outcome: str, ocpp: bool, restored: bool) -> None:
    answer = decide.restore_after_write(outcome, ocpp=ocpp, actual=6, target=10)
    if restored:
        assert answer == CurrentRestore(RESTORE_RESTORED, None, 6, 10)
    else:
        assert answer == CurrentRestore(RESTORE_FAILED, outcome, 6, 10)
