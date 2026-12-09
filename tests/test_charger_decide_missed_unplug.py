"""Whether a charger that reports seldom missed an unplug (`execution/controller/decide/missed_unplug.py`)."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.spotnav.execution.charger_profiles import PROFILES
from custom_components.spotnav.execution.controller.decide.missed_unplug import (
    CHARGED_KWH,
    missed_unplug,
    register_fell,
    register_kwh,
    SETTLE_S,
    SIGNAL_SESSION_REGISTER,
)

#: Two days after the plug-in, as in the case that was seen.
LONG_AGO_S = 2 * 86400.0


def _decide(**changes: Any) -> str | None:
    facts: dict[str, Any] = {
        "fell": True,
        "connected_before": True,
        "connected_now": True,
        "since_plug_in_s": LONG_AGO_S,
        "connection_moved": False,
    }
    facts.update(changes)
    return missed_unplug(**facts)


@pytest.mark.parametrize(
    ("text", "unit", "kwh"),
    [
        ("9.91", "kWh", 9.91),
        ("0", "kWh", 0.0),
        ("0.0", "kWh", 0.0),
        ("9910", "Wh", 9.91),
        ("0", "Wh", 0.0),
        (None, "kWh", None),  # no state at all
        ("unavailable", "kWh", None),
        ("unknown", "kWh", None),
        ("", "kWh", None),
        ("nan", "kWh", None),
        ("inf", "kWh", None),
        ("-0.2", "kWh", None),  # a per-session register counts up from zero
        ("9.91", None, None),  # no unit: not an energy
        ("9.91", "W", None),
        ("9.91", "MWh", None),  # a unit nobody checked
    ],
)
def test_the_registers_state_is_read_in_kwh_and_says_nothing_when_it_cannot_be(
    text: str | None, unit: str | None, kwh: float | None
) -> None:
    assert register_kwh(text, unit) == kwh


@pytest.mark.parametrize(
    ("before", "now", "fell"),
    [
        (9.91, 0.0, True),  # the swap that was seen
        (CHARGED_KWH, 0.0, True),
        (CHARGED_KWH - 0.01, 0.0, False),  # next to nothing was charged: nothing to fall from
        (0.0, 0.0, False),  # nothing charged since the plug-in
        (9.91, 9.92, False),  # the register counting on
        (9.91, 9.91, False),
        (9.91, 9.90, False),  # a correction downward is no new session
        (9.91, 0.05, False),  # not zero: the charger's word for a new session is zero
        (None, 0.0, False),  # the first reading after a start of Home Assistant, or after unavailable or unknown
        (9.91, None, False),  # the register went unavailable or unknown
        (None, None, False),
        (None, 9.91, False),
    ],
)
def test_the_register_fell_only_from_a_sessions_energy_to_zero_between_two_readings(
    before: float | None, now: float | None, fell: bool
) -> None:
    assert register_fell(before, now) is fell


def test_a_fall_while_the_charger_reads_connected_throughout_is_a_missed_unplug() -> None:
    assert _decide() == SIGNAL_SESSION_REGISTER


@pytest.mark.parametrize(
    ("facts", "signal"),
    [
        ({}, SIGNAL_SESSION_REGISTER),
        ({"fell": False}, None),
        # A car found connected at a restart (no plug-in was reported): a fall seen after it counts.
        ({"since_plug_in_s": None}, SIGNAL_SESSION_REGISTER),
        ({"since_plug_in_s": SETTLE_S}, SIGNAL_SESSION_REGISTER),
        # The register kept the last session's energy until this plug-in, reported with it (the status written first).
        ({"since_plug_in_s": 0.004}, None),
        ({"since_plug_in_s": SETTLE_S - 0.5}, None),
        ({"since_plug_in_s": -30.0}, None),  # the clock stepped back
        # The same, with the register written before the status: no car was known connected when it fell.
        ({"connected_before": False}, None),
        ({"connected_before": None}, None),  # nothing known since a restart
        # The unplug the charger reported itself, in the report the register fell in.
        ({"connected_now": False}, None),
        ({"connected_now": False, "connection_moved": True}, None),
        # The status says nothing (a fault, the charger restarting, its cloud away): no car is proved there.
        ({"connected_now": None}, None),
        # An unplug and a plug-in the charger reported within the settle, or a gap in what it said.
        ({"connection_moved": True}, None),
    ],
)
def test_what_else_makes_the_register_read_zero_is_no_missed_unplug(facts: dict[str, Any], signal: str | None) -> None:
    assert _decide(**facts) == signal


def test_only_the_zappis_profile_says_its_register_falls_at_a_plug_in_only() -> None:
    flagged = sorted(key for key, profile in PROFILES.items() if profile.session_register_falls_at_plug_in_only)
    assert flagged == ["myenergi"]
    assert PROFILES["myenergi"].session_energy_keys == ("charge_added",)
    assert PROFILES["myenergi"].disconnected_values, "it says when no car is plugged in, so one can be made up"
