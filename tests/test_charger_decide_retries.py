"""What is decided again later, as pure decisions (`execution/controller/decide/retries.py`), table by table: a window
start's retries and why one is not sent, the look at a charge load balancing stopped, the look at a stop not taken, and
a command owed to a charger that is not ready."""

from __future__ import annotations

from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.spotnav.execution.controller.decide import retries as decide

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
END = T0 + timedelta(hours=1)
SEQUENCE = (60.0, 180.0, 600.0)


@pytest.mark.parametrize(("toggle", "limit"), [(True, 1), (False, 3)])
def test_start_retry_limit(toggle: bool, limit: int) -> None:
    assert decide.start_retry_limit(toggle_buttons=toggle, sequence=SEQUENCE) == limit


@pytest.mark.parametrize(
    ("since", "count", "limit", "now", "delay"),
    [
        (None, 0, 3, T0, None),
        (T0, 0, 3, T0, 60.0),
        (T0, 1, 3, T0 + timedelta(seconds=100), 80.0),
        (T0, 2, 3, T0 + timedelta(seconds=900), 0.0),
        (T0, 3, 3, T0, None),
        (T0, 1, 1, T0, None),
    ],
)
def test_start_retry_delay_s(since: datetime | None, count: int, limit: int, now: datetime, delay: float | None) -> None:
    assert decide.start_retry_delay_s(since=since, count=count, limit=limit, sequence=SEQUENCE, now=now) == delay


@dataclass(frozen=True)
class RetryFacts:
    allowed: bool = True
    charging: bool = False
    window_end: datetime | None = END
    retry_window_end: datetime | None = END
    top_off: bool = False
    connected: bool | None = True
    held_by_charger: bool = False
    charger_disabled: bool = False
    finished: bool = False
    connector_status: str | None = "Preparing"
    balancing_paused: bool = False
    hold_blocked: bool = False
    car_ended_holds: bool = False
    control_on: bool = False
    ready: bool = True


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        ({}, None),
        ({"connected": None, "connector_status": None}, None),
        ({"allowed": False, "charging": True}, "auto_paused"),
        ({"charging": True}, "charging"),
        ({"window_end": None}, "window_over"),
        ({"retry_window_end": END + timedelta(hours=1)}, "window_over"),
        ({"top_off": True}, "window_over"),
        ({"connected": False}, "unplugged"),
        ({"held_by_charger": True}, "held_by_charger"),
        ({"charger_disabled": True}, "charger_disabled"),
        ({"finished": True}, "finished"),
        ({"connector_status": "SuspendedEV"}, "car_refuses"),
        ({"connector_status": "suspendedev"}, "car_refuses"),
        ({"connector_status": "SuspendedEVSE"}, None),
        ({"balancing_paused": True}, "balancing_paused"),
        ({"hold_blocked": True}, "owned_elsewhere"),
        ({"car_ended_holds": True}, "car_ended"),
        ({"control_on": True}, "control_on"),
        ({"ready": False}, "not_ready"),
        # The first reason in the rule's order wins.
        ({"connected": False, "ready": False, "balancing_paused": True}, "unplugged"),
    ],
)
def test_start_retry_refused(change: dict[str, object], refused: str | None) -> None:
    assert decide.start_retry_refused(replace(RetryFacts(), **change)) == refused


class Counting:
    """Facts that count which were read, to prove the rule reads no further than it needs."""

    def __init__(self, facts: object) -> None:
        self._facts = facts
        self.read: list[str] = []

    def __getattr__(self, name: str) -> object:
        self.read.append(name)
        return getattr(self._facts, name)


def test_a_reason_found_reads_nothing_after_it() -> None:
    facts = Counting(replace(RetryFacts(), held_by_charger=True))
    assert decide.start_retry_refused(facts) == "held_by_charger"
    assert "car_ended_holds" not in facts.read and "connector_status" not in facts.read
    assert facts.read[-1] == "held_by_charger"


@dataclass(frozen=True)
class Unheld:
    shut_down: bool = False
    plan: bool = True
    top_off: bool = False
    window_open: bool = True
    command_on_its_way: bool = False
    balancing_paused: bool = False
    start_retry_running: bool = False
    own_stop: bool = True
    nobodys: bool = True
    control_observation: bool | None = False
    control_on: bool = False
    connected: bool | None = True
    plan_expects_charge: bool = True


@pytest.mark.parametrize(
    ("change", "unheld"),
    [
        ({}, True),
        ({"shut_down": True, "command_on_its_way": True}, False),
        ({"plan": False}, False),
        ({"top_off": True}, False),
        ({"window_open": False}, False),
        ({"command_on_its_way": True}, None),
        ({"balancing_paused": True}, False),
        ({"start_retry_running": True}, False),
        ({"own_stop": False}, False),
        ({"nobodys": False}, False),
        ({"control_observation": None}, False),
        ({"control_observation": True}, False),
        ({"control_on": True}, False),
        ({"connected": None}, False),
        ({"plan_expects_charge": False}, False),
    ],
)
def test_window_charge_unheld(change: dict[str, object], unheld: bool | None) -> None:
    assert decide.window_charge_unheld(replace(Unheld(), **change)) is unheld


def test_the_plans_expectation_is_read_last() -> None:
    """`plan_expects_charge` keeps the car facts it reads for the core's event: never read when something before it
    already answers."""
    facts = Counting(replace(Unheld(), connected=False))
    assert decide.window_charge_unheld(facts) is False
    assert "plan_expects_charge" not in facts.read
    assert [field.name for field in fields(Unheld)][-1] == "plan_expects_charge"


@pytest.mark.parametrize(
    ("unheld", "tries", "own", "observed", "relooked", "end", "restarted", "step"),
    [
        (None, 0, True, False, False, None, None, decide.UnheldStep("again", 1)),
        (None, 2, True, False, False, None, None, decide.UnheldStep("nothing", 3)),
        (False, 2, True, True, False, None, None, decide.UnheldStep("relook", 0)),
        (False, 1, True, True, True, None, None, decide.UnheldStep("nothing", 0)),
        (False, 0, False, True, False, None, None, decide.UnheldStep("nothing", 0)),
        (False, 0, True, False, False, None, None, decide.UnheldStep("nothing", 0)),
        (True, 1, True, False, False, END, None, decide.UnheldStep("restart", 0)),
        (True, 0, True, False, False, END, END, decide.UnheldStep("once_only", 0)),
    ],
)
def test_unheld_step(
    unheld: bool | None,
    tries: int,
    own: bool,
    observed: bool | None,
    relooked: bool,
    end: datetime | None,
    restarted: datetime | None,
    step: decide.UnheldStep,
) -> None:
    assert (
        decide.unheld_step(
            unheld,
            tries=tries,
            max_tries=3,
            own_stop=own,
            control_observation=observed,
            relooked=relooked,
            window_end=end,
            restarted_window_end=restarted,
        )
        == step
    )


@pytest.mark.parametrize(
    ("check", "sent", "shut_down", "charging", "start", "tries", "result"),
    [
        (T0, T0, False, True, None, 0, "again"),
        (T0, T0, False, True, T0 - timedelta(seconds=5), 1, "again"),
        (T0, T0, False, True, None, 3, "given_up"),
        (None, T0, False, True, None, 0, "none"),
        (T0, T0, True, True, None, 0, "none"),
        (T0, T0, False, False, None, 0, "none"),
        # Another stop went out after it, or a start of ours: not this stop's to look at.
        (T0, T0 + timedelta(seconds=5), False, True, None, 0, "none"),
        (T0, T0, False, True, T0, 0, "none"),
    ],
)
def test_stop_check(
    check: datetime | None,
    sent: datetime | None,
    shut_down: bool,
    charging: bool,
    start: datetime | None,
    tries: int,
    result: str,
) -> None:
    assert (
        decide.stop_check(
            check_sent_at=check,
            stop_sent_at=sent,
            shut_down=shut_down,
            charging=charging,
            start_sent_at=start,
            tries=tries,
            max_tries=3,
        )
        == result
    )


@pytest.mark.parametrize(
    ("ended", "waits", "expected"),
    [
        (None, 4, decide.OwedWait(False, 1)),
        (T0 - timedelta(seconds=10), 2, decide.OwedWait(True, 3)),
        (T0 - timedelta(seconds=600), 2, decide.OwedWait(False, 1)),
    ],
)
def test_owed_wait(ended: datetime | None, waits: int, expected: decide.OwedWait) -> None:
    assert decide.owed_wait(now=T0, last_ended_at=ended, gap_s=600.0, waits=waits) == expected


OWED = {
    "since": T0,
    "shut_down": False,
    "settling": False,
    "owed_command": True,
    "owed_current": False,
    "ready": False,
    "current_ready": False,
    "now": T0 + timedelta(seconds=30),
    "give_up_s": 1800.0,
    "window_open": False,
}


@pytest.mark.parametrize(
    ("change", "tick"),
    [
        ({}, decide.OwedTick("wait")),
        ({"since": None}, decide.OwedTick("none")),
        ({"shut_down": True}, decide.OwedTick("none")),
        ({"settling": True}, decide.OwedTick("none")),
        ({"owed_command": False}, decide.OwedTick("cancel")),
        ({"ready": True}, decide.OwedTick("settle", command=True)),
        ({"owed_command": False, "owed_current": True, "ready": True}, decide.OwedTick("wait")),
        (
            {"owed_command": False, "owed_current": True, "ready": True, "current_ready": True},
            decide.OwedTick("settle", current=True),
        ),
        (
            {"owed_current": True, "ready": True, "current_ready": True},
            decide.OwedTick("settle", command=True, current=True),
        ),
        ({"now": T0 + timedelta(seconds=1800)}, decide.OwedTick("give_up")),
        ({"now": T0 + timedelta(seconds=1800), "window_open": True}, decide.OwedTick("keep")),
        (
            {"now": T0 + timedelta(seconds=1800), "window_open": True, "owed_command": False, "owed_current": True},
            decide.OwedTick("give_up"),
        ),
    ],
)
def test_owed_tick(change: dict[str, object], tick: decide.OwedTick) -> None:
    assert decide.owed_tick(**{**OWED, **change}) == tick


@pytest.mark.parametrize(
    ("current", "amps", "origin", "paused", "can_set", "written"),
    [
        (True, 10, "plan", False, True, True),
        (False, 10, "plan", False, True, False),
        (True, None, "plan", False, True, False),
        (True, 10, None, False, True, False),
        (True, 10, "plan", True, True, False),
        (True, 10, "plan", False, False, False),
    ],
)
def test_owed_current_written(
    current: bool, amps: int | None, origin: str | None, paused: bool, can_set: bool, written: bool
) -> None:
    assert (
        decide.owed_current_written(
            current=current, amps=amps, origin=origin, balancing_paused=paused, can_set=can_set
        )
        is written
    )


@pytest.mark.parametrize(
    ("same_outage", "offline", "level"),
    [
        (True, True, "debug"),  # an outage already told
        (True, False, "debug"),
        (False, True, "warning"),  # loaded, its entities unavailable
        (False, False, "info"),  # not loaded yet: right after a restart it loads within seconds
    ],
)
def test_owed_log_level(same_outage: bool, offline: bool, level: str) -> None:
    assert decide.owed_log_level(same_outage=same_outage, offline=offline) == level


@pytest.mark.parametrize(
    ("same_outage", "offline", "near_start", "level"),
    [
        (False, True, True, "info"),  # an OCPP charger reconnecting after Home Assistant's start
        (False, True, False, "warning"),  # offline later in a run
        (False, False, True, "info"),
        (False, False, False, "info"),
        (True, True, True, "debug"),
        (True, True, False, "debug"),
    ],
)
def test_owed_log_level_near_start(same_outage: bool, offline: bool, near_start: bool, level: str) -> None:
    assert decide.owed_log_level(same_outage=same_outage, offline=offline, near_start=near_start) == level


@pytest.mark.parametrize(
    ("started_at", "after_s", "near"),
    [
        (T0, 0.0, True),
        (T0, 119.0, True),
        (T0, 120.0, False),
        (T0, 3600.0, False),
        (None, 0.0, False),  # no start known: told as any other wait
    ],
)
def test_owed_near_start(started_at: datetime | None, after_s: float, near: bool) -> None:
    now = T0 + timedelta(seconds=after_s)
    assert decide.owed_near_start(started_at=started_at, now=now, window_s=120.0) is near


@pytest.mark.parametrize(
    ("ready", "after_s", "due"),
    [
        (False, 119.0, False),
        (False, 120.0, True),
        (False, 600.0, True),
        (True, 600.0, False),  # ready: it is settled, not warned of
    ],
)
def test_owed_late_warning_due(ready: bool, after_s: float, due: bool) -> None:
    now = T0 + timedelta(seconds=after_s)
    assert decide.owed_late_warning_due(ready=ready, since=T0, now=now, warn_s=120.0) is due
