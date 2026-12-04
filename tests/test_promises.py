"""What must not happen at a charger, judged afterwards from what did (`execution/promises.py`): counted once, from
readings only, and shown in the diagnostics. Nothing is written to a charger."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.diagnostics import async_get_config_entry_diagnostics
from custom_components.spotnav.execution.promises import (
    DAYS_KEPT,
    MANY_PAUSES,
    MAX_GAP,
    MET_BUT_PLANNED,
    RECENT,
    Facts,
    Hit,
    Promises,
)
from custom_components.spotnav.execution.promises_runtime import ChargerPromises, read_facts, store_key
from custom_components.spotnav.runtime import charger_data
from tests.test_notifications import _charger

T0 = datetime(2026, 11, 29, 10, 49, tzinfo=UTC)
DAY = date(2026, 11, 29)
MIN = timedelta(minutes=1)
WINDOW = (T0 - timedelta(hours=1), T0 + timedelta(hours=9))


def _waiting(met: bool | None = True, plan: str | None = "old") -> Facts:
    return Facts(met=met, waiting_plan=plan, window=None, charging=False)


def _in_window(charging: bool | None, window: tuple[datetime, datetime] | None = WINDOW) -> Facts:
    return Facts(met=False, waiting_plan=None, window=window, charging=charging)


def _feed(promises: Promises, facts: list[Facts], start: datetime = T0) -> list[Hit]:
    return [hit for minute, fact in enumerate(facts) for hit in promises.look(fact, start + minute * MIN, DAY)]


def _pattern(text: str) -> list[Facts]:
    """One look a minute: `#` charging, `.` not, `?` unknown."""
    return [_in_window({"#": True, ".": False, "?": None}[mark]) for mark in text]


# ---------------------------------------------------------------------------------------------- met but planned


def test_a_met_need_with_a_plan_ahead_counts_after_ten_minutes_and_once_per_plan() -> None:
    promises = Promises()
    assert _feed(promises, [_waiting()] * 10) == []
    hits = _feed(promises, [_waiting()] * 60, T0 + 10 * MIN)
    assert [(hit.key, hit.since, hit.at) for hit in hits] == [(MET_BUT_PLANNED, T0, T0 + 10 * MIN)]
    # A short change of the answer (a forecast being fetched) is the same plan still.
    assert _feed(promises, [_waiting(False), *[_waiting()] * 30], T0 + 70 * MIN) == []
    assert [hit.key for hit in _feed(promises, [_waiting(plan="new")] * 11, T0 + 101 * MIN)] == [MET_BUT_PLANNED]
    assert promises.days == {"2026-11-29": {MET_BUT_PLANNED: 2}}


@pytest.mark.parametrize("facts", [_waiting(False), _waiting(None), _waiting(plan=None), _in_window(False)])
def test_no_met_need_or_no_plan_ahead_is_nothing(facts: Facts) -> None:
    assert _feed(Promises(), [facts] * 60) == []


# ---------------------------------------------------------------------------------------------- pauses


def test_three_pauses_in_one_window_count_once_and_then_from_none() -> None:
    promises = Promises()
    hits = _feed(promises, _pattern("##..##...####..##..##"))
    assert [(hit.key, hit.count, hit.since, hit.at) for hit in hits] == [(MANY_PAUSES, 3, T0 + 2 * MIN, T0 + 15 * MIN)]
    assert len(promises.pauses) == 1, "the fourth is the first of the next three"


@pytest.mark.parametrize(
    "pattern",
    [
        "##.##.##.##.##",  # a minute each: a reading's flicker, a short phase switch
        "..##..##.......",  # two, and a charge that stays stopped
        "....##..##..##"[:10],  # waiting for the start is no pause
        "##..??##..??##..??##",  # unknown readings in each break
    ],
)
def test_what_is_no_run_of_pauses(pattern: str) -> None:
    assert _feed(Promises(), _pattern(pattern)) == []


def test_pauses_across_windows_outside_one_or_long_apart_do_not_count() -> None:
    other = (WINDOW[1], WINDOW[1] + timedelta(hours=1))
    run = [_in_window(True), _in_window(True)]
    for between in ([_in_window(False, None)] * 5, [_in_window(False, other)] * 5):
        assert _feed(Promises(), [*run, *between, *run, *between, *run, *between, *run]) == []
    # Three pauses, the first more than eight hours before the last.
    promises = Promises()
    assert _feed(promises, _pattern("##..##..##")) == []
    long = (T0 - timedelta(hours=1), T0 + timedelta(hours=20))
    later = [_in_window(charging, long) for charging in (True, False, False, True)]
    assert _feed(promises, later, T0 + timedelta(hours=8, minutes=30)) == []


def test_a_gap_between_looks_says_nothing_about_the_time_between() -> None:
    promises = Promises()
    promises.look(_in_window(True), T0, DAY)
    promises.look(_in_window(False), T0 + MIN, DAY)
    promises.look(_in_window(True), T0 + MIN + MAX_GAP + timedelta(seconds=1), DAY)
    assert promises.pauses == []
    promises = Promises()
    promises.look(_waiting(), T0, DAY)
    assert promises.look(_waiting(), T0 + timedelta(hours=1), DAY) == []


# ---------------------------------------------------------------------------------------------- kept and shown


def test_what_is_kept_comes_back_bounded_and_a_plan_is_not_counted_again() -> None:
    promises = Promises()
    _feed(promises, [_waiting()] * 11)
    _feed(promises, _pattern("##..##..##"), T0 + timedelta(hours=1))
    again = Promises()
    again.restore(promises.stored())
    assert again.stored() == promises.stored()
    assert _feed(again, [_waiting()] * 30, T0 + timedelta(hours=2)) == []
    assert [hit.count for hit in _feed(again, _pattern("##..##"), T0 + timedelta(hours=3))] == [3]
    for number in range(40):
        day = DAY + timedelta(days=number)
        start = T0 + timedelta(days=number, hours=5)
        for minute in range(11):
            again.look(_waiting(plan=f"plan {number}"), start + minute * MIN, day)
    assert len(again.days) == DAYS_KEPT and len(again.recent) == RECENT
    assert min(again.days) == (DAY + timedelta(days=40 - DAYS_KEPT)).isoformat()


@pytest.mark.parametrize(
    "raw",
    [None, "text", {"days": []}, {"days": {"2026-11-29": {"other": 3, MANY_PAUSES: True}}, "recent": [1], "pauses": ["x", 3], "told_plan": 7}],
)
def test_what_cannot_be_read_is_left_out(raw: Any) -> None:
    promises = Promises()
    promises.restore(raw)
    assert promises.stored() == Promises().stored()


def test_the_facts_read_from_the_charger() -> None:
    plan = SimpleNamespace(auto_owned=True, auto_identity="id", windows=[WINDOW])
    controller = SimpleNamespace(plan=plan, adapter=SimpleNamespace(charging_observation=lambda: None))
    snapshot = SimpleNamespace(state="nothing_to_charge", reason="already_at_target")
    data: Any = SimpleNamespace(controller=controller, preview=SimpleNamespace(snapshot=lambda: snapshot), executor=SimpleNamespace(paused=False))
    assert read_facts(data, T0) == Facts(met=True, waiting_plan=None, window=WINDOW, charging=None)
    assert read_facts(data, WINDOW[0] - MIN).waiting_plan == "id"
    assert read_facts(data, WINDOW[1]) == Facts(met=True, waiting_plan=None, window=None, charging=None)
    snapshot.reason = "no_vehicle"
    assert read_facts(data, T0).met is False
    # A person's pause, and a plan that is not Auto's: neither a window nor a plan that waits.
    data.executor.paused = True
    assert read_facts(data, T0).window is None and read_facts(data, WINDOW[0] - MIN).waiting_plan is None
    data.executor.paused, plan.auto_owned = False, False
    assert read_facts(data, T0).window is None
    data.preview = None
    assert read_facts(data, T0).met is None


async def test_a_look_that_cannot_read_is_lost_and_the_counts_survive_a_restart(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    def broken(_now: datetime) -> Facts:
        raise ValueError("broken")

    failing = ChargerPromises(hass, "c1", broken)
    await failing.async_start()
    failing.look(T0)
    await failing.async_shutdown()
    kept = ChargerPromises(hass, "c1", lambda _now: _waiting())
    await kept.async_start()
    for minute in range(11):
        kept.look(T0 + minute * MIN)
    await kept.async_shutdown()
    assert store_key("c1") in hass_storage
    again = ChargerPromises(hass, "c1", lambda _now: _waiting())
    await again.async_start()
    assert sum(counts[MET_BUT_PLANNED] for counts in again.diagnostics()["days"].values()) == 1
    assert again.diagnostics()["recent"][0]["key"] == MET_BUT_PLANNED
    await again.async_shutdown()
    await ChargerPromises.async_remove_stored(hass, "c1")
    assert store_key("c1") not in hass_storage


async def test_a_charger_s_promises_are_in_its_diagnostics_and_end_with_the_entry(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    entry, _calls = await _charger(hass)
    data = charger_data(hass, entry.entry_id)
    assert data is not None and data.promises is not None
    real = read_facts(data, T0)
    assert real.met is False and real.waiting_plan is None and real.window is None and real.charging in (True, False, None)
    data.promises._facts = lambda _now: _waiting()  # noqa: SLF001
    for minute in range(11):
        data.promises.look(T0 + minute * MIN)
    shown = (await async_get_config_entry_diagnostics(hass, entry))["promises"]
    assert [hit["key"] for hit in shown["recent"]] == [MET_BUT_PLANNED] and len(shown["days"]) == 1
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert store_key(entry.entry_id) not in hass_storage
