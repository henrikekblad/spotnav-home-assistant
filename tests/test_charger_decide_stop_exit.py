"""Whether a charger refused a start out of its stop option (`execution/controller/decide/stop_exit.py`)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.spotnav.execution.controller.decide.stop_exit import (
    counts_as_taken,
    judge,
    refusals_in_a_row,
    REFUSED,
    STOP_EXIT_ROW_S,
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
        "left_stop": True,
        "charging": False,
        "stopped_since": False,
        "connected": True,
    }
    facts.update(changes)
    return judge(**facts)


@pytest.mark.parametrize(
    ("facts", "verdict"),
    [
        ({}, REFUSED),  # the mode asked for showed, and the stop option reads again at the charger's next report
        ({"left_stop": False}, None),  # the control never left its stop: an integration that shows a mode at its poll
        ({"left_stop": False, "elapsed_s": STOP_EXIT_WATCH_S - 1.0}, None),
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


@pytest.mark.parametrize(
    ("count", "since_last_s", "row"),
    [
        (0, None, 1),
        (1, 150.0, 2),  # the retry of the same failed start
        (1, STOP_EXIT_ROW_S, 2),
        (1, STOP_EXIT_ROW_S + 1.0, 1),  # a stop somebody chose on another day is no part of it
        (1, None, 1),
    ],
)
def test_refusals_count_as_in_a_row_only_close_together(count: int, since_last_s: float | None, row: int) -> None:
    assert refusals_in_a_row(count, since_last_s) == row


@pytest.mark.parametrize(
    ("since_plug_in_s", "counts"),
    [
        (None, True),  # no plug-in was seen
        (0.0, False),
        (899.0, False),
        (900.0, True),
        (86400.0, True),
        (-5.0, False),  # the clock stepped back
    ],
)
def test_a_start_taken_just_after_a_plug_in_does_not_count(since_plug_in_s: float | None, counts: bool) -> None:
    """The person stands at the charger then and may release it there, which reads as the command taken."""
    assert counts_as_taken(since_plug_in_s) is counts
