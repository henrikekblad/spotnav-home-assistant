"""The short-cycle guard every relay SpotNav switches shares (`loads/short_cycle.py`): its pure rule, the readings'
track, the defaults per kind of load and each device's rules, which keep their own stricter values."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.spotnav.loads.short_cycle import (
    CHARGER,
    COMPRESSOR,
    HEATER,
    HOLD_MIN_OFF,
    HOLD_MIN_ON,
    HOLD_STARTS_DAY,
    HOLD_STARTS_HOUR,
    PUMP,
    CycleRules,
    CycleTrack,
    held_back,
)

T0 = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
M = timedelta(minutes=1)
RULES = CycleRules(min_on=10 * M, min_off=5 * M, starts_hour=2, starts_day=3)


@pytest.mark.parametrize(
    ("want_on", "on_for", "off_for", "starts_ago", "override", "reason", "until"),
    [
        # Minimum on time: an off waits until the load has been on long enough.
        (False, 9 * M, None, (), False, HOLD_MIN_ON, T0 + M),
        (False, 10 * M, None, (), False, None, None),
        (False, None, None, (), False, None, None),  # not known on since when: nothing held
        # Minimum off time: an on waits until the load has been off long enough.
        (True, None, 4 * M, (), False, HOLD_MIN_OFF, T0 + M),
        (True, None, 5 * M, (), False, None, None),
        # Starts per rolling hour and day: the oldest start that counts frees the next.
        (True, None, None, (50 * M, 20 * M), False, HOLD_STARTS_HOUR, T0 + 10 * M),
        (True, None, None, (70 * M, 20 * M), False, None, None),
        (True, None, None, (23 * 60 * M, 3 * 60 * M, 2 * 60 * M), False, HOLD_STARTS_DAY, T0 + 60 * M),
        (True, None, None, (25 * 60 * M, 3 * 60 * M, 2 * 60 * M), False, None, None),
        # A safety stop, a hard rule or a person: never held back.
        (False, 1 * M, None, (), True, None, None),
        (True, None, 1 * M, (5 * M, 10 * M), True, None, None),
    ],
)
def test_held_back(
    want_on: bool,
    on_for: timedelta | None,
    off_for: timedelta | None,
    starts_ago: tuple[timedelta, ...],
    override: bool,
    reason: str | None,
    until: datetime | None,
) -> None:
    hold = held_back(
        want_on=want_on,
        on_since=None if on_for is None else T0 - on_for,
        off_since=None if off_for is None else T0 - off_for,
        starts=[T0 - ago for ago in starts_ago],
        now=T0,
        rules=RULES,
        override=override,
    )
    assert (None if hold is None else hold.reason) == reason
    assert (None if hold is None else hold.until) == until


def test_the_stricter_rules_take_the_longer_minimum_and_the_lower_cap() -> None:
    own = CycleRules(min_on=30 * M, min_off=5 * M, starts_day=6)
    merged = own.stricter(COMPRESSOR)
    assert merged == CycleRules(min_on=30 * M, min_off=10 * M, starts_hour=3, starts_day=6)
    assert merged.at_least(own) and merged.at_least(COMPRESSOR)
    assert not own.at_least(COMPRESSOR)
    assert CycleRules().stricter(CycleRules()) == CycleRules()


def test_the_defaults_per_kind() -> None:
    # Conservative floors (the module): a compressor the strictest, a contactor on a resistive load the least.
    assert COMPRESSOR == CycleRules(min_on=10 * M, min_off=10 * M, starts_hour=3)
    assert PUMP == CycleRules(min_on=5 * M, min_off=5 * M, starts_hour=4)
    assert HEATER == CycleRules(min_on=2 * M, min_off=2 * M, starts_hour=6)
    assert CHARGER == CycleRules(min_off=2 * M)
    assert COMPRESSOR.at_least(PUMP) and PUMP.at_least(HEATER) and HEATER.at_least(CHARGER)


def test_the_track_follows_the_readings_and_holds_nothing_back_until_a_change_is_seen() -> None:
    track = CycleTrack()
    track.see(True, T0)
    # On at the first reading (a restart): since when is not known, nothing is held back.
    assert track.held_back(False, T0, HEATER) is None
    track.see(None, T0 + M)  # unreadable: nothing learnt
    track.see(False, T0 + M)
    assert track.held_back(True, T0 + 2 * M, HEATER) is not None
    assert track.held_back(True, T0 + 3 * M, HEATER) is None
    assert track.held_back(True, T0 + 3 * M, COMPRESSOR) is not None
    track.see(True, T0 + 3 * M)
    assert track.starts == [T0 + 3 * M]
    hold = track.held_back(False, T0 + 4 * M, HEATER)
    assert hold is not None and hold.reason == HOLD_MIN_ON and hold.until == T0 + 5 * M
    assert track.held_back(False, T0 + 4 * M, HEATER, override=True) is None
    again = CycleTrack.from_dict(track.as_dict())
    assert again == track
    assert CycleTrack.from_dict(None) == CycleTrack()
    # Starts older than a day are let go.
    track.see(True, T0 + 25 * 60 * M)
    assert track.starts == []


# ------------------------------------------------------------------------------------------------ per device


def test_the_heat_pumps_relay_keeps_its_own_stricter_minimum_times() -> None:
    from custom_components.spotnav.heat.relay_control import (
        LOWER_CYCLE,
        MIN_LOWER,
        MIN_NORMAL,
        MIN_RAISE,
        RAISE_CYCLE,
        REASON_MIN_LOWER,
        REASON_REST,
        SAFETY_TOO_COLD,
        Situation,
        decide,
    )

    assert LOWER_CYCLE.at_least(COMPRESSOR) and RAISE_CYCLE.at_least(COMPRESSOR)
    assert (LOWER_CYCLE.min_on, LOWER_CYCLE.min_off) == (MIN_LOWER, MIN_NORMAL)
    assert (RAISE_CYCLE.min_on, RAISE_CYCLE.min_off) == (MIN_RAISE, MIN_NORMAL)
    held = Situation(now=T0, plan_until=None, held_since=T0 - 20 * M, last_end=None, lowered_24h=20 * M, writes_today=1)
    assert decide(held).reason == REASON_MIN_LOWER and decide(held).until == T0 - 20 * M + MIN_LOWER
    # A safety reason opens the relay at once, before the minimum.
    cold = Situation(
        now=T0, plan_until=T0 + 60 * M, held_since=T0 - 5 * M, last_end=None, lowered_24h=5 * M, writes_today=1,
        safety=SAFETY_TOO_COLD,
    )
    assert decide(cold).closed is False and decide(cold).reason == SAFETY_TOO_COLD
    rest = Situation(now=T0, plan_until=T0 + 60 * M, held_since=None, last_end=T0 - 30 * M, lowered_24h=60 * M, writes_today=2)
    assert decide(rest).reason == REASON_REST


def test_the_pools_pumps_keep_their_own_stricter_minimum_times_and_starts() -> None:
    from custom_components.spotnav.pool.rules import CIRCULATION_CYCLE, HEAT_PUMP_CYCLE

    assert HEAT_PUMP_CYCLE == CycleRules(min_on=30 * M, min_off=10 * M, starts_hour=3, starts_day=6)
    assert CIRCULATION_CYCLE == CycleRules(min_on=30 * M, min_off=15 * M, starts_hour=2, starts_day=8)
    assert HEAT_PUMP_CYCLE.at_least(COMPRESSOR) and CIRCULATION_CYCLE.at_least(PUMP)


def test_the_water_heater_spa_and_sauna_take_a_heaters_defaults() -> None:
    from custom_components.spotnav.heat.water_heater import WATER_HEATER_CYCLE
    from custom_components.spotnav.pool.rules import HEATER_CYCLE

    assert WATER_HEATER_CYCLE.at_least(HEATER) and HEATER_CYCLE.at_least(HEATER)


def test_a_switch_only_chargers_resume_waits_the_minimum_off_time_after_its_pause() -> None:
    from custom_components.spotnav.site.site_capacity_controller.const import SWITCH_ONLY_CYCLE
    from custom_components.spotnav.site.site_capacity_controller.resume import Resume

    assert SWITCH_ONLY_CYCLE.at_least(CHARGER)
    gap = SWITCH_ONLY_CYCLE.min_off.total_seconds()
    site = SimpleNamespace(_switch_paused_at={"b": 1000.0})
    assert Resume._switch_off_too_short(site, "b", 1000.0 + gap - 1)  # type: ignore[arg-type]  # noqa: SLF001
    assert site._switch_paused_at == {"b": 1000.0}
    assert not Resume._switch_off_too_short(site, "b", 1000.0 + gap)  # type: ignore[arg-type]  # noqa: SLF001
    assert site._switch_paused_at == {}, "served: forgotten"
    assert not Resume._switch_off_too_short(site, "a", 0.0)  # type: ignore[arg-type]  # noqa: SLF001
