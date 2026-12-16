"""A charger at rest in its own solar mode (`core.session.OWNER_RESTING`).

A zappi whose operator authorises each session (OCPP, a PIN at the charger) ends that session on Stopped, and no
command begins another. Once it has refused a start out of Stopped it has learnt to rest (`StartStopPath.rests`):
where the core decides a stop, the shell selects the charger's own solar mode instead and says so in the stop's result
(`CommandResult.rested`). The charge control then reads on with nothing running that anybody asked for, and whatever
the charger takes there is the surplus: nobody's to hold, claim or stop. These are the core's rules for it; what the
shell sends is in `test_own_solar_regulation.py`.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.spotnav.core import events as ev
from custom_components.spotnav.core.ownership import decide, safety_resume_gap_s, window_end_spared
from custom_components.spotnav.core.session import (
    ChargeSession,
    ManualPause,
    OWNER_CHARGER_SELF,
    OWNER_NONE,
    OWNER_PERSON,
    OWNER_PLAN,
    OWNER_RESTING,
    OWNER_SOLAR,
    SPOTNAV_OWNERS,
)

T0 = dt_util.parse_datetime("2026-12-08T12:00:00+00:00")
assert T0 is not None


def _run(session: ChargeSession, *events: ev.Event) -> tuple[ChargeSession, list[tuple[str, str]]]:
    commands: tuple = ()
    for event in events:
        session, commands = decide(session, event, T0)
    return session, [(command.kind, getattr(command, "reason", "")) for command in commands if command.kind != "keep"]


RESTING = ChargeSession(plugged=True, owner=OWNER_RESTING)


def _report(**changes: Any) -> ev.ChargerReportedOn:
    base: dict[str, Any] = {"charging": True, "was_on": True, "connected": True, "rest_mode": True}
    base.update(changes)
    return ev.ChargerReportedOn(**base)


@pytest.mark.parametrize(("rested", "owner"), [(True, OWNER_RESTING), (False, OWNER_NONE)])
def test_a_stop_carried_out_as_a_rest_leaves_the_charger_resting(rested: bool, owner: str) -> None:
    session, commands = _run(ChargeSession(plugged=True, owner=OWNER_PLAN), ev.TargetReached())
    assert commands == [("stop", "target")]

    session, commands = _run(session, ev.CommandResult(command="stop", reason="target", rested=rested))

    assert session.owner == owner and commands == []


def test_resting_is_no_charge_of_spotnavs_and_is_stored_as_nobodys() -> None:
    assert OWNER_RESTING not in SPOTNAV_OWNERS
    assert RESTING.to_store()["owner"] == OWNER_NONE
    assert RESTING.stored().owner == OWNER_NONE


@pytest.mark.parametrize("owner", [OWNER_NONE, OWNER_CHARGER_SELF, OWNER_RESTING])
@pytest.mark.parametrize(
    "facts",
    [
        {"was_on": False, "window_ahead_outside": True},  # a surplus charge outside the windows: not held
        {"window_open": True, "in_window": True},  # nor claimed as the plan's inside one
        {"plan_present": True},
        {"charging": False},  # resting with nothing drawn
    ],
)
def test_a_report_of_the_control_at_rest_decides_nothing_and_the_charger_rests(
    owner: str, facts: dict[str, Any]
) -> None:
    session, commands = _run(ChargeSession(plugged=True, owner=owner), _report(**facts))

    assert commands == [] and session.owner == OWNER_RESTING
    assert not session.held and not session.overridden


@pytest.mark.parametrize("owner", [OWNER_PLAN, OWNER_SOLAR, OWNER_PERSON])
def test_a_charge_somebody_runs_in_that_mode_keeps_its_owner(owner: str) -> None:
    """The sun under the charger's own regulation, say: the mode is the same, the charge is the sun's."""
    session, commands = _run(ChargeSession(plugged=True, owner=owner), _report())

    assert session.owner == owner and commands == []


def test_a_start_on_its_way_is_not_taken_for_a_rest() -> None:
    session, _commands = _run(ChargeSession(plugged=True, owner=OWNER_NONE), _report(start_pending=True))

    assert session.owner != OWNER_RESTING


def test_a_mode_chosen_at_the_charger_leaves_the_rest_as_a_charge_that_began_by_itself() -> None:
    """Fast chosen at the charger outside the windows: held once, as any charge nobody here started, and a second
    one is the person's."""
    held, commands = _run(RESTING, _report(rest_mode=False, window_ahead_outside=True))
    assert commands == [("stop", "hold")] and held.held and held.owner == OWNER_CHARGER_SELF

    rested, _ = _run(held, ev.CommandResult(command="stop", reason="hold", rested=True))
    assert rested.owner == OWNER_RESTING and rested.held

    again, commands = _run(rested, _report(rest_mode=False, window_ahead_outside=True))
    assert commands == [] and again.overridden


def test_inside_a_window_a_charge_that_left_the_rest_is_claimed_as_the_plans() -> None:
    session, commands = _run(RESTING, _report(rest_mode=False, window_open=True, in_window=True, plan_present=True))

    assert commands == [("start", "claim")]
    session, _ = _run(session, ev.CommandResult(command="start", reason="claim"))
    assert session.owner == OWNER_PLAN


def test_under_a_persons_stop_the_rest_is_left_alone_and_a_mode_chosen_at_the_charger_is_put_back() -> None:
    stopped = ChargeSession(plugged=True, owner=OWNER_RESTING, manual=ManualPause("stop", "plug_in"))
    assert stopped.held_off_by_person

    session, commands = _run(stopped, _report(was_on=False))
    assert commands == [] and session.owner == OWNER_RESTING

    session, commands = _run(stopped, _report(rest_mode=False))
    assert commands == [("stop", "person_hold")]


def test_nothing_of_the_plans_or_the_suns_stops_a_charger_at_rest() -> None:
    assert _run(RESTING, ev.Rearm(past_last=False, charging=True, connected=True))[1] == []
    assert _run(RESTING, ev.Rearm(past_last=True, control_on=True))[1] == []
    hold = ev.Recheck(what=ev.RECHECK_HOLD, control_on=True, window_ahead_outside=True)
    assert _run(RESTING, hold)[1] == []
    stray = ev.Recheck(what=ev.RECHECK_STRAY, control_on=True, plan_present=True)
    assert _run(RESTING, stray)[1] == []
    left_on = ev.Recheck(what=ev.RECHECK_LEFT_ON, control_on=True)
    assert _run(RESTING, left_on)[1] == []
    assert _run(RESTING, ev.SolarStop())[1] == []
    assert _run(RESTING, ev.SolarStop(take_over=True, charging=True))[1] == []


def test_a_plan_windows_start_and_the_suns_start_take_the_charger_out_of_the_rest() -> None:
    session, commands = _run(RESTING, ev.WindowStart(open_window_start=T0, connected=True))
    assert commands == [("start", "plan_window")]
    session, _ = _run(session, ev.CommandResult(command="start", reason="plan_window"))
    assert session.owner == OWNER_PLAN

    session, commands = _run(RESTING, ev.SolarStart())
    assert commands == [("start", "solar")]
    session, _ = _run(session, ev.CommandResult(command="start", reason="solar"))
    assert session.owner == OWNER_SOLAR


def test_a_charge_load_balancing_holds_back_is_spared_at_a_windows_end_as_its_own_owners() -> None:
    held_back = ChargeSession(plugged=True, owner=OWNER_RESTING, balancing_paused=True, paused_origin=OWNER_PERSON)
    assert window_end_spared(held_back)
    assert not window_end_spared(RESTING)


@pytest.mark.parametrize(("code", "safety"), [("pause", False), ("safety_stop", True)])
def test_an_overload_stop_of_a_charger_at_rest_is_held_back_and_its_resume_gives_the_rest_back(
    code: str, safety: bool
) -> None:
    """At rest the charger may still draw its whole current (its own boost, a share from the grid). Stopped for the
    fuse, it is held back as nobody's charge: only the regulator's resume puts it in its own solar mode again, a
    safety stop no sooner than its gap, and it is then at rest as before, with no charge of SpotNav's."""
    session, commands = _run(RESTING, ev.BalancingPause(code=code, was_on=True))
    assert commands == [("stop", "balancing")]

    session, _ = _run(session, ev.CommandResult(command="stop", reason="balancing"))
    assert (session.owner, session.balancing_paused, session.paused_origin) == (OWNER_NONE, True, None)
    assert session.held_for_safety is safety

    if safety:
        _same, commands = _run(session, ev.BalancingResume())
        assert commands == [], "inside the safety stop's gap"
    later = T0 + timedelta(seconds=safety_resume_gap_s(session))
    session, asked = decide(session, ev.BalancingResume(), later)
    assert [(command.kind, command.reason) for command in asked] == [("start", "balancing_resume")]

    session, _ = decide(session, ev.CommandResult(command="start", reason="balancing_resume", rested=True), later)
    assert (session.owner, session.balancing_paused, session.held_for_safety) == (OWNER_RESTING, False, False)
    assert session.spotnav_resumed is False, "a rest is no charge SpotNav gave back"


def test_a_pause_that_only_rests_a_resting_charger_again_holds_nothing_back() -> None:
    """The import target's pause: the charger stays in its own solar mode, and nothing waits for the regulator."""
    session, _ = _run(
        RESTING,
        ev.BalancingPause(code="pause", was_on=True),
        ev.CommandResult(command="stop", reason="balancing", rested=True),
    )

    assert (session.owner, session.balancing_paused) == (OWNER_RESTING, False)
