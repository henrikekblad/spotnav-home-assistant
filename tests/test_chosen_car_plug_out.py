"""A fact beats a choice: the chosen car's own report that its plug went out (`identification.chosen_car_out`).

Seen on a zappi that two cars share. It is asked once a minute and does not always say that its plug went from one
car to the other. `missed_unplug.py` reads that from the session register, which says nothing while it stands at
zero: the charger idle, or only the short pulse after a plug-in. One morning:

| Time     | What happened                                                                              |
|----------|--------------------------------------------------------------------------------------------|
| 09:32:08 | The zappi reports a plug-in                                                                |
| 09:32:09 | The first car is chosen by its own plug sensor                                             |
| 09:33    | The plug goes to the second car; the zappi goes to "Waiting for EV", never "EV Disconnected" |
| 09:43:18 | The first car's own plug sensor goes off. Nothing happened: the first car stayed chosen    |

In eleven days the plug moved six times without the zappi saying so, three of them while it was not charging. Every
time the car that had been at the charger reported its plug out itself. A plug sensor also blipped off and on again
within seconds three times on a car that stayed plugged in, and one evening a car that was not at the charger
reported "in".
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from custom_components.spotnav.vehicles.identification import (
    chosen_car_out,
    Evidence,
    METHOD_ANSWERED,
    METHOD_ASSUMED,
    METHOD_CAMERA,
    METHOD_LOCATION,
    METHOD_MANUAL,
    METHOD_ONLY_CANDIDATE,
    METHOD_PLUG_SENSOR,
    NEGATIVE_ELSEWHERE,
    OUT_HOLDS_S,
    OUT_READ,
    OUT_REOPEN,
    OUT_SWITCH,
    STRONG,
    WEAK,
)


# --------------------------------------------------------------------------------- the decision

DECIDED = datetime(2026, 12, 10, 9, 32, 9, tzinfo=timezone.utc)
OUT = datetime(2026, 12, 10, 9, 43, 18, tzinfo=timezone.utc)
READ = OUT + timedelta(seconds=1)
HELD = READ + timedelta(seconds=OUT_HOLDS_S)

SILENT = (Evidence("second", None, None), None)
#: Its plug sensor went on at this plug-in.
PLUGGED = (Evidence("second", STRONG, None), OUT - timedelta(minutes=9))
#: Its plug sensor has said "in" since before the plug-in, and was written again before or after the out.
OLD_IN = (Evidence("second", WEAK, None), OUT - timedelta(seconds=1))
SAYS_IN = (Evidence("second", WEAK, None), OUT + timedelta(seconds=1))
ELSEWHERE = (Evidence("second", STRONG, NEGATIVE_ELSEWHERE), OUT + timedelta(seconds=1))
THIRD_PLUGGED = (Evidence("third", STRONG, None), OUT)
THIRD_SILENT = (Evidence("third", None, None), None)


def _out(**changes: Any) -> tuple[str | None, str | None]:
    """A car chosen by its own plug sensor in the automatic mode went out after it was chosen; the cars were read for
    it and the out has held."""
    facts: dict[str, Any] = {
        "automatic": True,
        "method": METHOD_PLUG_SENSOR,
        "decided_at": DECIDED,
        "out_at": OUT,
        "read_for": OUT,
        "read_at": READ,
        "now": HELD,
        "others": [PLUGGED],
    }
    facts.update(changes)
    return chosen_car_out(**facts)


@pytest.mark.parametrize(
    ("changes", "step"),
    [
        ({}, (OUT_SWITCH, "second")),
        # Only the chosen car's own out starts anything: while it says anything else, another car's "in" is nothing.
        ({"out_at": None}, (None, None)),
        ({"out_at": None, "read_for": None, "read_at": None, "others": [SAYS_IN]}, (None, None)),
        # An out it had said before it was chosen was known then (a question swiped away keeps such a car).
        ({"out_at": DECIDED - timedelta(seconds=1), "read_for": None, "read_at": None}, (None, None)),
        ({"out_at": DECIDED, "read_for": None, "read_at": None}, (OUT_READ, None)),
        # Any choice no person made, and no other.
        ({"method": METHOD_LOCATION}, (OUT_SWITCH, "second")),
        ({"method": METHOD_CAMERA}, (OUT_SWITCH, "second")),
        ({"method": METHOD_ASSUMED}, (OUT_SWITCH, "second")),
        ({"method": METHOD_ANSWERED}, (None, None)),
        ({"method": METHOD_MANUAL}, (None, None)),
        ({"method": METHOD_ONLY_CANDIDATE}, (None, None)),
        ({"method": None}, (None, None)),
        # Always ask, a one-car charger, or no car connected.
        ({"automatic": False}, (None, None)),
        ({"automatic": False, "read_for": None, "read_at": None}, (None, None)),
        # First the cars are read, once for this out; then nothing until the out has held.
        ({"read_for": None, "read_at": None}, (OUT_READ, None)),
        ({"now": READ}, (None, None)),
        ({"now": HELD - timedelta(seconds=1)}, (None, None)),
        # A later out than the one the cars were read for (a blip came between) is read for again.
        ({"read_for": OUT - timedelta(hours=1), "read_at": OUT - timedelta(hours=1)}, (OUT_READ, None)),
        # Which car: one that went on at this plug-in, or said "in" after the out. An "in" from before it is stale.
        ({"others": [SAYS_IN]}, (OUT_SWITCH, "second")),
        ({"others": [OLD_IN]}, (OUT_REOPEN, None)),
        ({"others": [SILENT]}, (OUT_REOPEN, None)),
        ({"others": []}, (OUT_REOPEN, None)),
        ({"others": [ELSEWHERE]}, (OUT_REOPEN, None)),
        ({"others": [PLUGGED, THIRD_SILENT]}, (OUT_SWITCH, "second")),
        ({"others": [ELSEWHERE, THIRD_PLUGGED]}, (OUT_SWITCH, "third")),
        ({"others": [SILENT, THIRD_SILENT]}, (OUT_REOPEN, None)),
        # Two cars that both say they are plugged in: the question decides.
        ({"others": [PLUGGED, THIRD_PLUGGED]}, (OUT_REOPEN, None)),
    ],
)
def test_the_chosen_cars_own_out_reads_the_cars_once_then_switches_or_reopens(
    changes: dict[str, Any], step: tuple[str | None, str | None]
) -> None:
    assert _out(**changes) == step
