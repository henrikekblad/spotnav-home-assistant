"""Whether a charger refused a start out of its stop option (`execution/controller/decide/stop_exit.py`)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.spotnav.execution.controller.decide.stop_exit import (
    judge,
    REFUSED,
    STOP_EXIT_REFUSALS,
    STOP_EXIT_SETTLE_S,
    STOP_EXIT_TAKEN_S,
    STOP_EXIT_WATCH_S,
    TAKEN,
    VOID,
)


def _judge(**changes: Any) -> str | None:
    facts: dict[str, Any] = {
        "elapsed_s": 60.0,
        "at_stop": True,
        "charging": False,
        "stopped_since": False,
        "connected": True,
    }
    facts.update(changes)
    return judge(**facts)


@pytest.mark.parametrize(
    ("facts", "verdict"),
    [
        ({}, REFUSED),  # the stop option again at the charger's next report
        ({"connected": None}, REFUSED),  # a charger that cannot say whether a car is plugged in
        ({"elapsed_s": STOP_EXIT_SETTLE_S}, REFUSED),
        ({"elapsed_s": STOP_EXIT_SETTLE_S - 1.0}, None),  # may be the state from before the command
        ({"at_stop": None}, None),  # the control cannot be read: silence says nothing
        ({"at_stop": False}, None),  # may be the select's own echo of what was asked
        ({"at_stop": False, "elapsed_s": STOP_EXIT_TAKEN_S}, TAKEN),
        ({"charging": True}, TAKEN),
        ({"charging": True, "at_stop": None}, TAKEN),
        ({"stopped_since": True}, VOID),  # SpotNav's own stop put it there
        ({"stopped_since": True, "charging": True}, VOID),
        ({"connected": False}, VOID),  # no car: nothing to learn from
        ({"elapsed_s": STOP_EXIT_WATCH_S + 1.0}, VOID),  # somebody else's doing by now
        ({"elapsed_s": STOP_EXIT_WATCH_S + 1.0, "at_stop": False}, VOID),
    ],
)
def test_what_became_of_a_start_out_of_the_stop_option(facts: dict[str, Any], verdict: str | None) -> None:
    assert _judge(**facts) == verdict


def test_one_refusal_alone_teaches_nothing() -> None:
    assert STOP_EXIT_REFUSALS == 2
