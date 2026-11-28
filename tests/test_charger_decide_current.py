"""The charging current's pure decisions (`execution/controller/decide/current.py`), table by table: a write held under
a stop or a shut-down, what a session's write leaves owed, the person's setting taken up, the configured current and
the range a current is refused outside."""

from __future__ import annotations

import pytest

from custom_components.spotnav.execution.charger_outcomes import (
    ASSIGN_ASSIGNED,
    ASSIGN_RATE_LIMITED,
    ASSIGN_TARGET_UNAVAILABLE,
    ASSIGN_UNCHANGED,
    ASSIGN_UNCONFIRMED,
    WRITE_HANDBACK,
    WRITE_REGULATOR,
    WRITE_RESEND,
    WRITE_RESTORE,
    WRITE_SESSION_START,
    WRITE_SETTING,
    WRITE_SOLAR,
)
from custom_components.spotnav.execution.controller.const import REGULATED_SHUT_DOWN, REGULATED_STOPPING
from custom_components.spotnav.execution.controller.decide import current as decide


@pytest.mark.parametrize(
    ("reason", "shut_down", "stop", "held"),
    [
        (WRITE_REGULATOR, False, False, None),
        (WRITE_REGULATOR, False, True, REGULATED_STOPPING),
        (WRITE_SOLAR, True, True, REGULATED_SHUT_DOWN),
        (WRITE_SETTING, True, False, REGULATED_SHUT_DOWN),
        # A start's, a restore's, a re-send's, a hand-back's write is never held here.
        (WRITE_SESSION_START, True, True, None),
        (WRITE_RESTORE, True, True, None),
        (WRITE_RESEND, False, True, None),
        (WRITE_HANDBACK, True, True, None),
    ],
)
def test_write_held(reason: str, shut_down: bool, stop: bool, held: str | None) -> None:
    assert decide.write_held(reason, shut_down=shut_down, stop_in_flight=stop) == held


@pytest.mark.parametrize(
    ("reason", "outcome", "ready", "session_bound", "owed", "asked"),
    [
        (WRITE_SESSION_START, ASSIGN_ASSIGNED, False, False, "paid", False),
        (WRITE_RESEND, ASSIGN_UNCONFIRMED, False, False, "paid", False),
        (WRITE_SESSION_START, ASSIGN_TARGET_UNAVAILABLE, False, False, "owed", True),
        (WRITE_SESSION_START, ASSIGN_TARGET_UNAVAILABLE, True, False, None, True),
        (WRITE_SESSION_START, ASSIGN_TARGET_UNAVAILABLE, False, True, None, True),
        (WRITE_REGULATOR, ASSIGN_TARGET_UNAVAILABLE, False, False, None, False),
        (WRITE_SETTING, ASSIGN_ASSIGNED, False, False, None, False),
    ],
)
def test_start_write_owed_asks_readiness_only_when_it_matters(
    reason: str, outcome: str, ready: bool, session_bound: bool, owed: str | None, asked: bool
) -> None:
    calls: list[bool] = []

    def current_ready() -> bool:
        calls.append(True)
        return ready

    assert decide.start_write_owed(reason, outcome, current_ready=current_ready, session_bound=session_bound) == owed
    assert bool(calls) is asked


@pytest.mark.parametrize(
    ("reason", "outcome", "tells"),
    [
        (WRITE_REGULATOR, ASSIGN_ASSIGNED, False),
        (WRITE_SESSION_START, ASSIGN_ASSIGNED, True),
        (WRITE_SOLAR, ASSIGN_UNCHANGED, True),
        (WRITE_SETTING, ASSIGN_RATE_LIMITED, False),
    ],
)
def test_tells_site(reason: str, outcome: str, tells: bool) -> None:
    assert decide.tells_site(reason, outcome) is tells


@pytest.mark.parametrize(
    ("value", "amps"), [(10, 10), (0, None), (-6, None), (10.0, None), ("10", None), (None, None), (True, 1)]
)
def test_setting_amps(value: object, amps: int | None) -> None:
    # `True` is an int to Python, as it was to the setting's reader before.
    assert decide.setting_amps(value) == amps


@pytest.mark.parametrize(
    ("amps", "origin", "applies"),
    [(10, "plan", True), (10, "manual", True), (10, "solar", False), (10, None, False), (None, "plan", False)],
)
def test_setting_applies(amps: int | None, origin: str | None, applies: bool) -> None:
    assert decide.setting_applies(amps, origin) is applies


@pytest.mark.parametrize(
    ("commandable", "switch_only", "control_on", "paused", "stop", "written"),
    [
        (True, False, True, False, False, True),
        (False, False, True, False, False, False),
        (True, True, True, False, False, False),
        (True, False, False, False, False, False),
        (True, False, True, True, False, False),
        (True, False, True, False, True, False),
    ],
)
def test_setting_written(
    commandable: bool, switch_only: bool, control_on: bool, paused: bool, stop: bool, written: bool
) -> None:
    assert (
        decide.setting_written(
            commandable=commandable,
            switch_only=switch_only,
            control_on=control_on,
            balancing_paused=paused,
            stop_in_flight=stop,
        )
        is written
    )


@pytest.mark.parametrize(("wait", "expected"), [(0.0, 1.0), (-5.0, 1.0), (9.0, 10.0), (0.2, 1.2)])
def test_setting_retry_wait_s(wait: float, expected: float) -> None:
    assert decide.setting_retry_wait_s(wait) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("setting", "plan", "requested", "configured"),
    [
        (10, 16, 8, 10.0),
        (None, 16, 8, 16.0),
        (None, None, 8, 8.0),
        (None, None, None, None),
        (None, None, 0, None),
    ],
)
def test_configured_current_a(
    setting: int | None, plan: int | None, requested: int | None, configured: float | None
) -> None:
    assert decide.configured_current_a(setting, plan, requested) == configured


@pytest.mark.parametrize(("amps", "inside"), [(None, False), (0, False), (6, True), (32, True), (80, True), (81, False)])
def test_in_absolute_range(amps: float | None, inside: bool) -> None:
    assert decide.in_absolute_range(amps) is inside


@pytest.mark.parametrize(
    ("amps", "minimum", "maximum", "refused"),
    [
        (16, None, None, None),
        (0, None, None, "Charging current is outside the supported range"),
        (81, 6.0, 100.0, "Charging current is outside the supported range"),
        (6, 8.0, None, "Charging current must be at least 8 A"),
        (20, None, 16.0, "Charging current must be at most 16 A"),
        (20, 6.0, 32.0, None),
    ],
)
def test_amps_refused(amps: int, minimum: float | None, maximum: float | None, refused: str | None) -> None:
    assert decide.amps_refused(amps, minimum=minimum, maximum=maximum) == refused
