"""The night's review planned again closed loop (`battery/review_replay.py`): each mode from its own simulated battery
on the day's stored inputs, as `tools/replay_day.py` replays a day record (plans/balanced_hold_investigation.md)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.spotnav.battery import plan as plan_module
from custom_components.spotnav.battery.plan_model import (
    ACTION_GRID_CHARGE, ACTION_SELF_CONSUME, MODE_BALANCED, sell_margin_minor_per_kwh,
)
from custom_components.spotnav.battery.plan_runtime import BatteryPlanShadow
from custom_components.spotnav.battery.gate import BEST_PHASE_HOLD
from custom_components.spotnav.battery.plan_shadow import (
    MODES_BEST, MODES_MIXED, VARIANT_NOADD, VARIANT_UNPRICED, DayReview, PlanActuals, PriceSlot, review_day,
)
from custom_components.spotnav.battery.stored_value import DayMoney
from custom_components.spotnav.battery.review_replay import (
    ReplayInputs,
    day_bounds,
    day_prices,
    house_with_measured,
    replay,
    wants_replay,
)

FIXTURE = Path(__file__).parent / "fixtures" / "day_record" / "2026-09-22.json"
TOOLS = Path(__file__).parent.parent / "tools"
NOW = datetime(2026, 9, 23, 0, 5, tzinfo=timezone.utc)


def _tool() -> Any:
    spec = importlib.util.spec_from_file_location("replay_day", TOOLS / "replay_day.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay_day = _tool()


def _record() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _inputs(record: dict[str, Any]) -> tuple[ReplayInputs, list[Any], Any]:
    """The record's day as the shell hands it to the replay: the quarter hours' prices, the first forecasts, the cap."""
    shadow, _plan, model = replay_day._modules()  # noqa: SLF001 - the tool's own loader
    battery = replay_day.battery_of(record, model)
    buckets = [b for b in (shadow.Bucket.from_row(row) for row in record["quarters"]["rows"]) if b is not None]
    day, tz = date.fromisoformat(record["date"]), record["tz"]
    start, end = day_bounds(day, tz)
    table = [
        PriceSlot(first, last, float(buy), 0.0 if sell is None else float(sell), sell is not None)
        for first, last, buy, sell in replay_day._price_table(record)  # noqa: SLF001
        if buy is not None
    ]
    kinds = record["forecasts"]["kinds"]
    house = {replay_day._instant(row[0]): float(row[1]) for row in kinds["house_kw_median"] if row[1] is not None}  # noqa: SLF001
    sun = {replay_day._instant(row[0]): float(row[1]) * 1000 for row in kinds["sun_kwh_corrected"] if row[1] is not None}  # noqa: SLF001
    review = DayReview.from_dict(record["battery_review"])
    assert review is not None
    inputs = ReplayInputs(
        day=day,
        tz=tz,
        battery=battery,
        modes=("self_consumption", "balanced", "max_profit"),
        start_soc_pct=review.start_soc_pct,
        wear=model.wear_minor_per_kwh("SEK"),
        sell_margin=sell_margin_minor_per_kwh("SEK"),
        prices=tuple(day_prices(sorted(buckets, key=lambda b: b.start), table, start, end)),
        house_by_hour=house_with_measured(house, buckets, day, tz),
        solar_wh_by_hour=sun,
        buckets=tuple(buckets),
        cap_kw=record["settings"]["import_cap_kw"],
    )
    return inputs, buckets, review


def test_a_day_is_planned_again_where_the_battery_did_not_follow_the_plans() -> None:
    assert wants_replay(controlled=False, soc_mae=None)
    assert wants_replay(controlled=False, soc_mae=0.5)
    assert wants_replay(controlled=True, soc_mae=12.0)
    # SpotNav ran the battery and it followed: the recorded actions are what happened to the plans.
    assert not wants_replay(controlled=True, soc_mae=2.0)
    assert not wants_replay(controlled=True, soc_mae=None)


def test_the_closed_loop_review_is_the_day_tools_hourly_replay() -> None:
    record = _record()
    inputs, buckets, recorded = _inputs(record)
    actions = replay(inputs)
    assert actions is not None
    made = review_day(
        inputs.day, buckets, inputs.battery, inputs.tz, NOW, ["balanced", "max_profit"], MODE_BALANCED,
        replayed=actions,
    )
    assert made is not None and made.replanned
    tool = replay_day.replay(record)["replayed"]
    # The same planner on the same inputs, planned each hour from the SoC its own actions left: the same figures.
    assert made.saving == pytest.approx(tool["saving"], abs=0.01)
    for mode, saving in tool["mode_savings"].items():
        assert made.mode_savings[mode] == pytest.approx(saving, abs=0.01)
    # The runs that do not plan are the same day measured the same way.
    assert made.actual_saving == pytest.approx(tool["actual_saving"], abs=0.01)
    assert made.net(made.self_consumption) == pytest.approx(tool["self_consumption_net"], abs=0.01)
    # The SoC error is the real battery against the plans of the day, whatever the review runs.
    assert made.soc_mae == pytest.approx(recorded.soc_mae, abs=0.01)


def test_without_its_replay_the_review_runs_the_recorded_actions_as_before() -> None:
    record = _record()
    inputs, buckets, recorded = _inputs(record)
    made = review_day(inputs.day, buckets, inputs.battery, inputs.tz, NOW, ["balanced", "max_profit"], MODE_BALANCED)
    assert made is not None and not made.replanned
    assert made.saving == pytest.approx(recorded.saving, abs=1.0)
    # A replay that misses a measured quarter hour is no replay: the recorded actions stand.
    actions = replay(inputs)
    assert actions is not None
    first = min(actions)
    partial = {start: chosen for start, chosen in actions.items() if start != first}
    again = review_day(
        inputs.day, buckets, inputs.battery, inputs.tz, NOW, ["balanced", "max_profit"], MODE_BALANCED,
        replayed=partial,
    )
    assert again is not None and not again.replanned and again.saving == pytest.approx(made.saving)


def test_a_day_without_its_prices_cannot_be_planned_again() -> None:
    inputs, _buckets, _review = _inputs(_record())
    assert replay(replace(inputs, prices=inputs.prices[:40])) is None


def test_the_replanned_review_and_its_actions_survive_a_reload() -> None:
    inputs, buckets, _review = _inputs(_record())
    actions = replay(inputs)
    assert actions is not None
    made = review_day(
        inputs.day, buckets, inputs.battery, inputs.tz, NOW, ["balanced", "max_profit"], MODE_BALANCED,
        replayed=actions,
    )
    assert made is not None
    again = DayReview.from_dict(json.loads(json.dumps(made.as_dict())))
    assert again is not None and again.replanned and again.saving == pytest.approx(made.saving, abs=0.01)
    # The energy left at midnight valued again (the facit's next-day price): every figure moves with it.
    revalued = DayReview.from_dict(json.loads(json.dumps(replace(made, end_value=made.end_value * 2).as_dict())))
    assert revalued is not None and revalued.end_value == pytest.approx(made.end_value * 2, abs=0.01)
    # An older review has no flag and reads as before.
    old = made.as_dict()
    old.pop("replanned")
    assert DayReview.from_dict(old) is not None and not DayReview.from_dict(old).replanned  # type: ignore[union-attr]

    actuals = PlanActuals()
    for bucket in buckets:
        actuals.buckets[bucket.start] = bucket
    actuals.replayed.update(actions)
    stored = json.loads(json.dumps(actuals.as_dict()))
    back = PlanActuals.from_dict(stored, NOW)
    first = min(actions)
    assert back.replayed[first] == {name: (action, pytest.approx(kw, abs=1e-3)) for name, (action, kw) in actions[first].items()}
    assert len(back.replayed) == len(actions)
    # A malformed row is dropped, the rest kept.
    stored["replayed"].append(["2026-09-22T10:00:00+00:00", {"balanced": ["fly", 1.0]}])
    assert len(PlanActuals.from_dict(stored, NOW).replayed) == len(actions)


def test_the_day_tool_plans_with_the_currencys_sell_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _record()
    record["prices"]["currency"] = "EUR"
    margins: list[float] = []
    original = plan_module.plan_mode

    def spy(*args: Any, **kwargs: Any) -> Any:
        margins.append(kwargs["sell_margin"])
        return original(*args, **kwargs)

    monkeypatch.setattr(plan_module, "plan_mode", spy)
    replay_day.replay(record)
    # 10 cent a kWh on an EUR site, not the SEK figure (100) read as cents.
    assert margins and set(margins) == {sell_margin_minor_per_kwh("EUR")} and sell_margin_minor_per_kwh("EUR") == 10


def test_a_grid_charge_is_planned_under_the_cap_the_replay_is_given() -> None:
    inputs, _buckets, _review = _inputs(_record())
    capped = replay(replace(inputs, grid_charge_cap_kw=0.5))
    assert capped is not None
    charges = [kw for chosen in capped.values() for action, kw in chosen.values() if action == ACTION_GRID_CHARGE]
    assert all(kw <= 0.5 + 1e-6 for kw in charges)


def _shell(buckets: list[Any], tz: str) -> Any:
    """What `BatteryPlanShadow._review_replayed` reads of the plan's shell."""
    actuals = PlanActuals()
    for bucket in buckets:
        actuals.buckets[bucket.start] = bucket
    return SimpleNamespace(actuals=actuals, _tz=tz, _wear=lambda: (0.0, False), _demand_basis=lambda _day: None)


def _with_variants(buckets: list[Any], *, noadd_ran: bool) -> list[Any]:
    """The day with don't add and the plan without the demand charge recorded beside the modes; with `noadd_ran`,
    don't add was the plan in force (the action run is its own, not the unpriced plan's)."""
    out = []
    for bucket in buckets:
        ran = (bucket.ran_action, bucket.ran_kw or 0.0) if bucket.ran_action is not None else (ACTION_SELF_CONSUME, 0.0)
        unpriced = (ACTION_GRID_CHARGE, 2.5) if noadd_ran else ran
        out.append(replace(bucket, ran_modes={**bucket.ran_modes, VARIANT_NOADD: ran, VARIANT_UNPRICED: unpriced}))
    return out


def test_a_replayed_review_keeps_the_dont_add_and_unpriced_rows() -> None:
    """The review planned again closed loop counts the same runs as the tick's: don't add and the plan without the
    demand charge stay beside it, on their recorded actions."""
    inputs, buckets, review = _inputs(_record())
    buckets = _with_variants(buckets, noadd_ran=False)
    actions = replay(inputs)
    assert actions is not None
    again = BatteryPlanShadow._review_replayed(  # noqa: SLF001
        _shell(buckets, inputs.tz), replace(review, mode=MODE_BALANCED), inputs.battery, actions, NOW, False,
    )
    assert again is not None and again.replanned
    assert VARIANT_NOADD in again.modes and VARIANT_UNPRICED in again.modes
    # Not held: the headline is the site's mode replayed.
    replayed = review_day(
        inputs.day, buckets, inputs.battery, inputs.tz, NOW, ["balanced"], MODE_BALANCED, replayed=actions,
    )
    assert replayed is not None and again.saving == pytest.approx(replayed.saving, abs=0.01)


def test_on_a_day_dont_add_held_the_replayed_review_keeps_the_recorded_plan() -> None:
    inputs, buckets, review = _inputs(_record())
    buckets = _with_variants(buckets, noadd_ran=True)
    actions = replay(inputs)
    assert actions is not None
    again = BatteryPlanShadow._review_replayed(  # noqa: SLF001
        _shell(buckets, inputs.tz), replace(review, mode=MODE_BALANCED), inputs.battery, actions, NOW, False,
    )
    recorded = review_day(inputs.day, buckets, inputs.battery, inputs.tz, NOW, ["balanced"], MODE_BALANCED)
    assert again is not None and again.replanned and recorded is not None
    assert again.plan == recorded.plan


def test_a_replay_runs_as_a_background_task_kept_for_the_shutdown() -> None:
    """Up to three days are planned again right after a start: their executor rounds must not hold Home Assistant's
    start-up, so the replay is a background task, still kept so the shutdown can cancel it."""
    made: list[str] = []

    class Task:
        def add_done_callback(self, _callback: Any) -> None:
            return None

    class Hass:
        def async_create_task(self, job: Any, name: str, eager_start: bool = True) -> Any:
            made.append("tracked")
            job.close()
            return Task()

        def async_create_background_task(self, job: Any, name: str, eager_start: bool = True) -> Any:
            made.append("background")
            job.close()
            return Task()

    async def job(*_args: Any) -> None:
        return None

    review = SimpleNamespace(day=date(2026, 9, 22))
    shell = SimpleNamespace(
        hass=Hass(), _tasks=set(), _replay_day=None, _closed=False, reviews=[review], _replay_tried=set(),
        _replay_due=lambda _review: True, _async_replay=job,
    )
    shell._start = lambda work, name, **kw: BatteryPlanShadow._start(shell, work, name, **kw)  # noqa: SLF001
    BatteryPlanShadow._ask_replay(shell, NOW)  # noqa: SLF001
    assert made == ["background"] and len(shell._tasks) == 1  # noqa: SLF001


def test_a_replay_that_raises_is_told_once_at_warning(caplog: pytest.LogCaptureFixture) -> None:
    """The open-loop review stands, but a bug in the replay is heard: one WARNING with the traceback, then DEBUG."""
    import asyncio

    class Broken:
        def __iter__(self) -> Any:
            raise RuntimeError("a bug")

    shell = SimpleNamespace(reviews=Broken(), _replay_warned=False, _replay_day=date(2026, 9, 22))
    for _ in range(3):
        asyncio.run(BatteryPlanShadow._async_replay(shell, date(2026, 9, 22), NOW))  # noqa: SLF001
    told = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(told) == 1 and told[0].exc_info is not None and shell._replay_day is None  # noqa: SLF001


def _replay_shell(inputs: ReplayInputs, buckets: list[Any], *, site_cap: float | None, best_cap: float | None,
                  controlled: bool) -> Any:
    """What `BatteryPlanShadow._replay_inputs` reads of the plan's shell: the site's cap [site_cap], the plant's best
    rule [best_cap], and whether SpotNav controlled the day."""
    actuals = PlanActuals()
    for bucket in buckets:
        actuals.buckets[bucket.start] = bucket
    table = list(inputs.prices)
    site = SimpleNamespace(
        config={}, site_phases=("L1", "L2", "L3"),
        house_forecast=SimpleNamespace(log=SimpleNamespace(hours=lambda _kind: {})),
    )
    return SimpleNamespace(
        actuals=actuals, site=site, _tz=inputs.tz, _day_bounds=lambda day: day_bounds(day, inputs.tz),
        _prices_after=lambda _day: table, _wear=lambda: (0.0, False), _grid_cap=lambda _now: (site_cap, "rule"),
        _day_controlled=lambda _day: controlled, _best_cap=lambda _now, _live: (best_cap, BEST_PHASE_HOLD),
        _sell_margin=lambda: 0.0, _cap=lambda: inputs.cap_kw, _charge_room=lambda _now: None,
        _currency=lambda: "SEK",
    )


@pytest.mark.parametrize(
    ("site_cap", "best_cap", "controlled", "cap_used", "best"),
    [
        # The owner's case: the per-phase import limit already lifts the site's cap, SpotNav not in control. The modes
        # are planned under the best rule, as the plan's own best plans are (`_keep_best`), so the day counts as best.
        (None, None, False, None, True),
        # The site's cap holds a grid charge back that the best rule lets: the modes are planned under the best rule.
        (0.0, None, False, None, True),
        # In control the site's own cap stands: best only where the best rule would lift no more.
        (0.0, None, True, 0.0, False),
        (None, None, True, None, True),
    ],
)
def test_a_replayed_day_counts_as_planned_under_the_best_rule_where_nothing_better_held_it_back(
    site_cap: float | None, best_cap: float | None, controlled: bool, cap_used: float | None, best: bool,
) -> None:
    inputs, buckets, review = _inputs(_record())
    shell = _replay_shell(inputs, buckets, site_cap=site_cap, best_cap=best_cap, controlled=controlled)
    made = BatteryPlanShadow._replay_inputs(shell, review, NOW, inputs.battery)  # noqa: SLF001
    assert made is not None
    replayed, is_best = made
    assert replayed.grid_charge_cap_kw == cap_used
    assert is_best is best


def test_a_stored_replayed_day_without_control_is_healed_to_best_on_load() -> None:
    """Before 3.5.2 a replayed day on a site whose own cap was already the best rule was stored with no basis, and the
    month's share of perfect then counted only the one day marked best (the owner's December: 1 day of 31)."""
    _inputs_, _buckets, review = _inputs(_record())
    day = review.day
    plain = replace(review, modes_basis=None, replanned=True)
    shell = SimpleNamespace(stored=SimpleNamespace(days={day: DayMoney(quarters=96, controlled=0)}))
    assert BatteryPlanShadow._healed_basis(shell, plain).modes_basis == MODES_BEST  # noqa: SLF001
    # Controlled, not replayed, already marked, or without its counted day: left as stored.
    controlled = SimpleNamespace(stored=SimpleNamespace(days={day: DayMoney(quarters=96, controlled=96)}))
    assert BatteryPlanShadow._healed_basis(controlled, plain).modes_basis is None  # noqa: SLF001
    assert BatteryPlanShadow._healed_basis(shell, replace(plain, replanned=False)).modes_basis is None  # noqa: SLF001
    mixed = replace(plain, modes_basis=MODES_MIXED)
    assert BatteryPlanShadow._healed_basis(shell, mixed).modes_basis == MODES_MIXED  # noqa: SLF001
    empty = SimpleNamespace(stored=SimpleNamespace(days={}))
    assert BatteryPlanShadow._healed_basis(empty, plain).modes_basis is None  # noqa: SLF001
