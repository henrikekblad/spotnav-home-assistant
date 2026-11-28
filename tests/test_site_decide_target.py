"""The import target's pure decisions in the site controller (`site/site_capacity_controller/decide/target.py`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.spotnav.site import import_target
from custom_components.spotnav.site.site_capacity_controller.decide import target as d

_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
_HOUR = timedelta(hours=1)


def test_the_share_actions_are_the_import_targets_own() -> None:
    assert (d.ACTION_HELD, d.ACTION_PAUSED, d.ACTION_UNHELD) == (
        import_target.ACTION_HELD,
        import_target.ACTION_PAUSED,
        import_target.ACTION_UNHELD,
    )


@pytest.mark.parametrize(
    ("action", "room", "lock", "ceiling"),
    [
        (None, 8.0, 6.0, None),  # no share
        ("unheld", 8.0, 6.0, None),
        ("paused", 8.0, None, 0.0),
        ("held", 8.0, None, 8.0),
        ("held", 8.0, 6.0, 6.0),  # the hour's end keeps it lower
        ("held", 8.0, 10.0, 8.0),
        ("held", None, 6.0, None),  # no room known
        ("free", 12.0, None, 12.0),
    ],
)
def test_the_most_the_target_leaves_a_charger(action, room, lock, ceiling) -> None:
    assert d.target_ceiling_a(action, room, lock) == ceiling


@pytest.mark.parametrize(
    ("action", "cap", "lock", "start_cap"),
    [
        (None, 8.0, 6.0, None),
        ("paused", 8.0, 6.0, 0.0),
        ("held", 8.0, None, 8.0),
        ("held", 8.0, 6.0, 6.0),
        ("held", None, 6.0, 6.0),
        ("held", 8.0, 0.0, 8.0),  # a lock of nothing is no lock
        ("free", 8.0, None, None),  # only a held share has a cap
        ("free", 8.0, 7.0, 7.0),
        ("unheld", None, 7.0, None),  # an unheld share's lock is not read
    ],
)
def test_what_a_resume_or_a_probe_may_give(action, cap, lock, start_cap) -> None:
    assert d.target_start_cap(action, cap, lock) == start_cap


@pytest.mark.parametrize(
    ("target", "level", "hold"),
    [(None, None, None), (None, 5.0, 5.0), (6.0, None, 6.0), (6.0, 5.0, 5.0), (4.0, 5.0, 4.0)],
)
def test_the_level_a_plan_counts_on(target, level, hold) -> None:
    assert d.plan_hold_kw(target, level) == hold


def test_the_planned_power_is_never_below_the_minimum() -> None:
    assert d.planned_kw(6.0, 1.4, 2.0) == 4.0
    assert d.planned_kw(3.0, 1.4, 2.0) == 1.4
    assert d.planned_kw(3.0, 4.1, -1.0) == 4.1


@pytest.mark.parametrize(
    ("hours", "kept", "running_wh", "covered_s", "typical"),
    [
        ([], 3, None, 0.0, None),  # nothing measured yet
        ([1.0, 2.0, 3.0, 4.0], 3, None, 0.0, 3.0),  # the last three hours
        ([2.0], 3, 500.0, 1800.0, 2.5 / 1.5),  # 2 kWh + 0.5 kWh over 1.5 h
        ([], 3, 300.0, 900.0, 1.2),  # the running hour alone
        ([], 3, 300.0, 0.0, None),  # a running hour with nothing covered
    ],
)
def test_the_houses_typical_load(hours, kept, running_wh, covered_s, typical) -> None:
    got = d.typical_house_kw(hours, hours_kept=kept, running_wh=running_wh, running_covered_s=covered_s)
    if typical is None:
        assert got is None
    else:
        assert got == pytest.approx(typical)


def test_the_hours_mark() -> None:
    assert d.target_mark(held=False, paused_hours=[], hour_start=_NOW) is None
    assert d.target_mark(held=False, paused_hours=[_NOW - _HOUR], hour_start=_NOW) is None  # an earlier hour's
    assert d.target_mark(held=True, paused_hours=[], hour_start=_NOW) == (True, False)
    assert d.target_mark(held=False, paused_hours=[_NOW - _HOUR, _NOW], hour_start=_NOW) == (False, True)


def _release(**kw):
    base = {
        "unplugged": False,
        "unplug_since": None,
        "car_ended_at": None,
        "unplug_latest": None,
        "departure_at": _NOW + _HOUR,
        "plan_departure_is_this": True,
        "now": _NOW,
    }
    return d.release_end(**{**base, **kw})


def test_a_set_aside_until_a_departure() -> None:
    assert _release() is None
    assert _release(unplugged=True) == "unplugged"
    assert _release(departure_at=_NOW) == "departure_passed"
    assert _release(departure_at=None) == "departure_passed"  # unreadable
    assert _release(plan_departure_is_this=False) == "departure_changed"


def test_a_set_aside_until_the_unplug() -> None:
    since = _NOW - _HOUR
    noon = _NOW + 24 * _HOUR
    assert _release(unplug_since=since, unplug_latest=noon, departure_at=None) is None
    assert _release(unplug_since=since, unplug_latest=_NOW, departure_at=None) == "noon"
    assert _release(unplug_since=since, unplug_latest=noon, car_ended_at=_NOW - 2 * _HOUR) is None  # before it
    assert _release(unplug_since=since, unplug_latest=noon, car_ended_at=_NOW) == "charge_ended"
    assert _release(unplug_since=since, unplug_latest=noon, car_ended_at="yesterday") is None
    assert _release(unplugged=True, unplug_since=since, unplug_latest=noon) == "unplugged"


@pytest.mark.parametrize(
    ("unplugged", "to", "plan", "end"),
    [
        (False, _NOW + 2 * _HOUR, _NOW + 2 * _HOUR, None),  # the plan is for the later one
        (False, _NOW + 2 * _HOUR, _NOW + _HOUR, None),  # not made again yet
        (True, _NOW + 2 * _HOUR, _NOW + 2 * _HOUR, "unplugged"),
        (False, _NOW, _NOW, "departure_passed"),
        (False, _NOW + 2 * _HOUR, _NOW + 3 * _HOUR, "departure_changed"),
        (False, _NOW + 2 * _HOUR, None, "departure_changed"),
    ],
)
def test_a_later_departure_ends(unplugged, to, plan, end) -> None:
    assert d.later_end(unplugged=unplugged, moved=_NOW + _HOUR, to=to, plan_departure=plan, now=_NOW) == end
