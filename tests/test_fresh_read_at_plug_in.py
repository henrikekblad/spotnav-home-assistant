"""A fresh read of the car at a plug-in (issue #14, `vehicle_wake.async_fresh_read`, `VehicleIdentifier._read_afresh`).

Seen on a zappi with two cars on the Tesla Custom Integration (`tesla_custom`), which polls every 660 s and answers
`homeassistant.update_entity` from what it has inside that interval. The plug was out for four minutes, so the zappi
reported the unplug and the plug-in, and identification began:

| Time     | What happened                                                                             |
|----------|-------------------------------------------------------------------------------------------|
| 12:31:18 | The zappi reports the plug-in; both cars' plug sensors read what they read 7 minutes ago  |
| 12:34:18 | Nothing decisive: the question is sent                                                    |
| 12:34:27 | The arriving car's "Force data update" button is pressed by hand                          |
| 12:34:27 | Its plug sensor goes on 0.3 s later, and that car is decided by `plug_sensor`             |

Now that button is pressed at the plug-in. It wakes a sleeping car, so it goes under the car's "Wake the car for a
reading": a car that opted in is asked; one that did not, only while its asleep sensor reads awake from a change
seen since Home Assistant started. Once per car per plug-in, inside the 30 minutes kept between a car's wakes, and
only at a plug-in the charger itself reported.
"""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.spotnav.vehicles import vehicle_wake
from custom_components.spotnav.vehicles.vehicle_wake import (
    fresh_read_skip,
    reads_awake,
    SKIP_BUSY,
    SKIP_NOT_AWAKE,
    SKIP_NOT_REPORTED,
    SKIP_SAME_OCCASION,
    SKIP_STALE_AWAKE,
    SKIP_TOO_SOON,
    SKIP_UNSUPPORTED,
    WAKE_MIN_INTERVAL_S,
)

pytestmark = pytest.mark.usefixtures("offline_relay")

TESLA_CUSTOM = "tesla_custom"


# --------------------------------------------------------------------------------- the decision


def _skip(**changes: Any) -> str | None:
    """A car that did not opt in, awake from a change seen, at a plug-in the charger reported: it may be read."""
    facts: dict[str, Any] = {
        "reported": True,
        "supported": True,
        "opted_in": False,
        "awake": True,
        "awake_seen": True,
        "busy": False,
        "same_occasion": False,
        "since_last_s": None,
    }
    facts.update(changes)
    return fresh_read_skip(**facts)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({}, None),
        # Only at a plug-in the charger itself reported, and only through an integration with a fresh read.
        ({"reported": False}, SKIP_NOT_REPORTED),
        ({"reported": False, "opted_in": True}, SKIP_NOT_REPORTED),
        ({"supported": False}, SKIP_UNSUPPORTED),
        ({"supported": False, "opted_in": True}, SKIP_UNSUPPORTED),
        # A car that did not opt in: only while it reads awake, from a change seen since Home Assistant started.
        ({"awake": False}, SKIP_NOT_AWAKE),
        ({"awake": False, "awake_seen": False}, SKIP_NOT_AWAKE),
        ({"awake_seen": False}, SKIP_STALE_AWAKE),
        # A car that opted in is asked whatever it reads: the read may wake it, as its wakes do.
        ({"opted_in": True, "awake": False}, None),
        ({"opted_in": True, "awake": False, "awake_seen": False}, None),
        ({"opted_in": True, "awake_seen": False}, None),
        # Every car: one at a time, once per plug-in, and never within the wakes' interval of its last wake or read.
        ({"busy": True}, SKIP_BUSY),
        ({"same_occasion": True}, SKIP_SAME_OCCASION),
        ({"since_last_s": 0.0}, SKIP_TOO_SOON),
        ({"since_last_s": WAKE_MIN_INTERVAL_S - 1}, SKIP_TOO_SOON),
        ({"since_last_s": WAKE_MIN_INTERVAL_S}, None),
        ({"opted_in": True, "busy": True}, SKIP_BUSY),
        ({"opted_in": True, "same_occasion": True}, SKIP_SAME_OCCASION),
        ({"opted_in": True, "since_last_s": 600.0}, SKIP_TOO_SOON),
        ({"opted_in": True, "since_last_s": WAKE_MIN_INTERVAL_S + 1}, None),
        # A sleeping car that did not opt in is left alone before anything else is looked at.
        ({"awake": False, "since_last_s": 600.0}, SKIP_NOT_AWAKE),
    ],
)
def test_a_car_is_read_afresh_only_at_a_reported_plug_in_when_it_opted_in_or_is_seen_awake(
    changes: dict[str, Any], reason: str | None
) -> None:
    assert _skip(**changes) == reason


@pytest.mark.parametrize(
    ("asleep", "online", "has_online", "awake"),
    [
        ("off", "on", True, True),
        ("on", "off", True, False),  # asleep
        ("off", "off", True, False),  # out of reach: neither asleep nor online
        ("off", None, True, False),  # its online sensor is disabled: not known
        ("off", "unavailable", True, False),
        ("unavailable", "on", True, False),
        ("unknown", "on", True, False),
        (None, "on", True, False),  # no asleep sensor
        ("on", "on", True, False),
        ("off", None, False, True),  # an integration with an asleep sensor only
        ("on", None, False, False),
        (None, None, False, False),
    ],
)
def test_a_car_reads_awake_only_when_its_asleep_sensor_says_off_and_its_online_sensor_says_on(
    asleep: str | None, online: str | None, has_online: bool, awake: bool
) -> None:
    assert reads_awake(asleep, online, has_online=has_online) is awake


def test_only_the_tesla_custom_integration_has_a_fresh_read() -> None:
    assert set(vehicle_wake.FRESH_READ_METHODS) == {TESLA_CUSTOM}
    method = vehicle_wake.FRESH_READ_METHODS[TESLA_CUSTOM]
    assert (method.button_key, method.asleep_key, method.online_key) == ("force_data_update", "asleep", "online")
    assert TESLA_CUSTOM not in vehicle_wake.WAKE_METHODS, "no wake at a charge's end through it"
