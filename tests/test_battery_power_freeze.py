"""A home battery's power reading that keeps reporting the same value while SpotNav's command to the battery moved is
taken as stale (`battery/power_freeze.py`), and one that holds still for a reason is not: at its level's end, already
running at the command, at its own limit, a hold, a slow reading. Then the battery control's read of it
(`control.exec_inputs.Inputs._battery_power`): no age while frozen, so the executor's stale path takes over."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.spotnav.battery.control.exec_inputs import Inputs
from custom_components.spotnav.battery.executor.fuse import _fresh
from custom_components.spotnav.battery.power_freeze import (
    CEILING_PCT,
    BatteryCommand,
    BatteryFreezeWatch,
    BatteryLook,
)
from custom_components.spotnav.battery.facts import BatteryFacts
from custom_components.spotnav.site.meter_freeze import MIN_REPORTS, MIN_S
from custom_components.spotnav.site.site_capacity import PhaseValue

T0 = datetime(2026, 12, 3, 21, 0, tzinfo=timezone.utc)
CHANGED = T0 - timedelta(seconds=30)
CHARGE_5 = BatteryCommand(5.0, 10.0)


def _reports(now: datetime, interval_s: float = 5.0) -> list[datetime]:
    count = int((now - T0).total_seconds() // interval_s)
    return [T0 + timedelta(seconds=interval_s * index) for index in range(max(0, count - 8), count + 1)]


def _run(
    watch: BatteryFreezeWatch,
    commands: dict[float, BatteryCommand | None],
    *,
    power_kw: float = 0.0,
    soc_pct: float | None = 50.0,
    floor_pct: float | None = None,
    until_s: float = 300.0,
    interval_s: float = 5.0,
) -> list[float]:
    """Looks every 5 s, the reading unchanged since `CHANGED` at `power_kw`; the command from `commands` (the latest
    key at or before each second). The seconds at which it was frozen."""
    frozen: list[float] = []
    second = 0.0
    while second <= until_s:
        now = T0 + timedelta(seconds=second)
        command = commands[max(key for key in commands if key <= second)]
        look = BatteryLook(CHANGED, _reports(now, interval_s), power_kw, command, soc_pct, floor_pct)
        if watch.observe(now, look):
            frozen.append(second)
        second += 5.0
    return frozen


def test_a_reading_that_stays_put_while_a_grid_charge_starts_is_frozen() -> None:
    watch = BatteryFreezeWatch()
    frozen = _run(watch, {0: None, 10: CHARGE_5})
    assert frozen and frozen[0] >= 10 + MIN_S
    (episode,) = watch.snapshot()["recent"]
    assert episode["expected_move_kw"] == 5.0 and episode["reports_after_command"] >= MIN_REPORTS


def test_a_sale_that_does_not_move_the_reading_is_frozen() -> None:
    assert _run(BatteryFreezeWatch(), {0: None, 10: BatteryCommand(-4.0, 10.0)}, soc_pct=60.0)


def test_it_clears_when_the_reading_changes() -> None:
    watch = BatteryFreezeWatch()
    _run(watch, {0: None, 10: CHARGE_5}, until_s=60)
    assert watch.frozen
    now = T0 + timedelta(seconds=65)
    assert watch.observe(now, BatteryLook(now, _reports(now), 4.9, CHARGE_5, 50.0)) is False
    assert watch.snapshot()["recent"][0]["duration_s"] is not None


@pytest.mark.parametrize(
    ("command", "power_kw", "soc_pct", "floor_pct"),
    [
        # Full: a grid charge cannot move it.
        (CHARGE_5, 0.0, CEILING_PCT, None),
        # At its floor (its own reserve read): a sale cannot move it.
        (BatteryCommand(-4.0, 10.0), 0.0, 11.0, 10.0),
        # At the floor with no reserve read.
        (BatteryCommand(-4.0, 10.0), 0.0, 1.0, None),
        # Already running at the command.
        (CHARGE_5, 5.0, 50.0, None),
        # Already at its own limit: a command beyond it asks nothing more.
        (BatteryCommand(10.0, 5.0), 5.0, 50.0, None),
        # A move under the step.
        (BatteryCommand(1.0, 10.0), 0.0, 50.0, None),
        # Its level not known.
        (CHARGE_5, 0.0, None, None),
    ],
)
def test_a_battery_that_holds_still_for_a_reason_is_not_frozen(
    command: BatteryCommand, power_kw: float, soc_pct: float | None, floor_pct: float | None
) -> None:
    assert _run(BatteryFreezeWatch(), {0: None, 10: command}, power_kw=power_kw, soc_pct=soc_pct, floor_pct=floor_pct) == []


def test_a_command_that_names_no_power_gives_no_judgement() -> None:
    """A hold, the house's discharge, the plant's own mode."""
    assert _run(BatteryFreezeWatch(), {0: None}) == []


def test_a_command_running_since_before_the_reading_last_changed_is_no_evidence() -> None:
    """After a restart the running command is the baseline: only a change of command since the reading's last change
    says it should have moved."""
    assert _run(BatteryFreezeWatch(), {0: CHARGE_5}) == []


def test_a_slow_reading_is_judged_on_its_own_reports() -> None:
    frozen = _run(BatteryFreezeWatch(), {0: None, 10: CHARGE_5}, interval_s=60.0, until_s=400.0)
    assert frozen and frozen[0] >= 10 + (MIN_REPORTS - 1) * 60.0


# -- the battery control's read


def _control(watch: BatteryFreezeWatch, *, changed: datetime, reports: list[datetime], action: str = "grid_charge"):
    site = SimpleNamespace(
        battery_aggregate_power=lambda: PhaseValue(0.0, 400.0, report_age_s=2.0),
        battery_entity_ids=lambda: ["sensor.battery_power"],
        reading_instants=lambda entity_ids: (changed, reports),
    )
    state = SimpleNamespace(phase="active", pending=None, rate_kw=5.0, action=action)
    failed: list[str] = []
    control = SimpleNamespace(
        site=site,
        executor=SimpleNamespace(state=state),
        facts=BatteryFacts(soc_pct=50.0, rated_charge_kw=10.0),
        battery_freeze=watch,
        _look_failed=failed.append,
    )
    for name in ("_battery_command", "_observe_battery_freeze"):
        setattr(control, name, getattr(Inputs, name).__get__(control))
    return control, state, failed


def test_the_control_reads_a_frozen_battery_as_having_no_age(freezer) -> None:
    freezer.move_to(T0)
    watch = BatteryFreezeWatch()
    control, state, failed = _control(watch, changed=CHANGED, reports=[])
    state.action = "hold"
    assert Inputs._battery_power(control) == (0.0, 2.0)  # type: ignore[arg-type]
    state.action = "grid_charge"
    for second in range(0, 120, 5):
        freezer.move_to(T0 + timedelta(seconds=second))
        control.site.reading_instants = lambda ids, s=second: (CHANGED, _reports(T0 + timedelta(seconds=s)))
        power, age = Inputs._battery_power(control)  # type: ignore[arg-type]
    assert watch.frozen and (power, age) == (0.0, None) and failed == []
    # The executor's own test of a fresh reading then fails: its stale path (ride out, then hand back) takes over.
    assert not _fresh(SimpleNamespace(battery_age_s=age, facts=SimpleNamespace(power_kw=power)))  # type: ignore[arg-type]
    assert watch.snapshot()["recent"][0]["entities"] == ["sensor.battery_power"]


def test_reports_count_per_entity_for_an_import_export_pair() -> None:
    """An import/export pair each reporting once a minute, staggered: together they reach `MIN_REPORTS` long before
    either did after the command."""
    watch = BatteryFreezeWatch()
    offsets = {"sensor.charge": 0.0, "sensor.discharge": 30.0}
    frozen: list[float] = []
    for second in range(0, 400, 5):
        now = T0 + timedelta(seconds=second)
        reports = {
            entity_id: [T0 + timedelta(seconds=offset + 60.0 * index)
                        for index in range(int(((now - T0).total_seconds() - offset) // 60) + 1)]
            for entity_id, offset in offsets.items()
        }
        command = None if second < 10 else CHARGE_5
        if watch.observe(now, BatteryLook(CHANGED, reports, 0.0, command, 50.0)):
            frozen.append(second)
    # The first entity to report three times after the command at 10 s is the discharge's (30, 90, 150 s); both
    # together had by 90 s.
    assert frozen and frozen[0] >= 150
