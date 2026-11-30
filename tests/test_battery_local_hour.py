"""Waits outside the executor that are counted between two local times, over a change of the local hour: the battery's
timed reaction, the export limit's bridge over a short positive price, and the watch for another controller's setting
changes. Each takes the times as Home Assistant gives them (local, with a zone) and counts real time."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.spotnav.battery.export_gate import BRIDGE_GAP_S, ExportGate, bridges
from custom_components.spotnav.battery.outside_control import SETTING_WINDOW, OutsideControlWatch
from custom_components.spotnav.battery.reaction import ResponseLog
from tests.test_battery_outside_control import LIMIT, MODE, _obs

STOCKHOLM = ZoneInfo("Europe/Stockholm")
AUTUMN = datetime(2027, 10, 31, 1, 0, tzinfo=timezone.utc)
SPRING = datetime(2027, 3, 28, 1, 0, tzinfo=timezone.utc)
NIGHTS = pytest.mark.parametrize(
    "edge", [AUTUMN - timedelta(days=1), AUTUMN, SPRING], ids=["an_ordinary_night", "autumn", "spring"]
)


def _local(real: datetime) -> datetime:
    return real.astimezone(STOCKHOLM)


@NIGHTS
def test_the_batterys_reaction_is_timed_in_real_seconds(edge: datetime) -> None:
    log = ResponseLog()
    log.wrote(_local(edge - timedelta(seconds=5)), 6.0, 1.0)
    assert log.observe(_local(edge + timedelta(seconds=5)), 5.8) == pytest.approx(10.0)
    assert list(log.latencies) == [10.0] and log.dropped == 0


@NIGHTS
def test_a_curtail_is_bridged_over_twenty_real_minutes_of_positive_price(edge: datetime) -> None:
    last = edge - timedelta(minutes=10)
    again = last + timedelta(minutes=25)  # negative again within the half hour's gap

    def sell_at(at: datetime) -> float:
        return -5.0 if at.timestamp() >= again.timestamp() else 5.0

    now = last + timedelta(minutes=20)
    assert BRIDGE_GAP_S == 1800.0 and bridges(_local(now), _local(last), sell_at)
    gate = ExportGate()
    gate.last_negative_at = _local(last)
    assert gate.bridged(_local(now), sell_at)
    assert not gate.bridged(_local(last + timedelta(minutes=40)), sell_at), "past the gap by real time"


@NIGHTS
def test_setting_changes_a_real_day_apart_are_not_counted_together(edge: datetime) -> None:
    # Two changes, and a third 24 real hours and a half later: a person's, never "someone else's".
    start = edge - timedelta(hours=12)
    watch = OutsideControlWatch()
    watch.observe(_obs(_local(start)))
    assert watch.observe(_obs(_local(start + timedelta(minutes=1)), modes={MODE: "ai_mode"}, management="self_managed")) == []
    assert watch.observe(_obs(_local(start + timedelta(minutes=2)))) == []
    late = start + SETTING_WINDOW + timedelta(minutes=30)
    assert watch.observe(_obs(_local(late), controls={LIMIT: "0.0"})) == []
    assert watch.counts == {}


@NIGHTS
def test_three_setting_changes_within_a_real_day_are_someone_elses(edge: datetime) -> None:
    start = edge - timedelta(hours=12)
    watch = OutsideControlWatch()
    watch.observe(_obs(_local(start)))
    watch.observe(_obs(_local(start + timedelta(minutes=1)), modes={MODE: "ai_mode"}, management="self_managed"))
    watch.observe(_obs(_local(start + timedelta(minutes=2))))
    soon = start + SETTING_WINDOW - timedelta(minutes=30)
    [started] = watch.observe(_obs(_local(soon), controls={LIMIT: "0.0"}))
    assert started["reason"] == "settings_changed"
