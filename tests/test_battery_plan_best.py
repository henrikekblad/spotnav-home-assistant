"""The battery comparison rows under the best grid charge rule the plant's brand can reach (`plan_runtime`'s best
plans, `BatteryControl.best_grid_charge_cap`), while the plan in force and real control stay on the site's own cap.

The owner's case: a 20 A Sigenergy site whose HA-down cap is 0 kW plans no grid charge, so the comparison rows showed
SpotNav at about 45 % of perfect; under the plant's per-phase import-limit hold SpotNav plans grid charge as it would
with that hold on. The rows say which rule they were planned under (`DayReview.modes_basis`, the card's best lines).
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.battery import plan_runtime
from custom_components.spotnav.battery.control import BatteryControl
from custom_components.spotnav.battery.gate import BEST_ACCEPTED, BEST_LIVE, BEST_PHASE_HOLD
from custom_components.spotnav.battery.plan_model import (
    ACTION_GRID_CHARGE,
    MODE_BALANCED,
    MODE_MAX_PROFIT,
    BatteryParams,
)
from custom_components.spotnav.battery.plan_runtime import BatteryPlanShadow, _solve, best_binds
from custom_components.spotnav.battery.plan_shadow import (
    BUCKET,
    MODES_BEST,
    MODES_MIXED,
    TRIGGER_INPUTS,
    Bucket,
    ChargeRoom,
    DayReview,
    PlanActuals,
    PriceSlot,
    Run,
    modes_basis,
)

from tests.test_battery_plan_runtime import _give_prices, _house_forecast, _prices
from tests.test_battery_runtime import _service_calls, _site

UTC = timezone.utc
TZ = "Europe/Stockholm"
MIDNIGHT = datetime(2026, 11, 12, 23, 0, tzinfo=UTC)
#: A 20 A site's Sigenergy as the planner sees it: 13.2 kW of charge.
BATTERY = BatteryParams(usable_kwh=20, max_charge_kw=13.2, max_discharge_kw=13.2, min_soc_pct=10, max_soc_pct=100)
#: A sunless November day: cheap night, dear evening.
BUY = [20, 20, 20, 20, 300, 300, 300, 300]
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)

pytestmark = pytest.mark.usefixtures("offline_relay")


@pytest.fixture
def frozen(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A fixed instant, and a modes budget that never runs out on a slow machine (patched after `freeze_time`, see
    `tests/test_battery_plan_runtime.py`)."""
    with freeze_time("2026-09-22 08:20:00"):
        monkeypatch.setattr(plan_runtime, "budget_clock", lambda: 0.0)
        yield


def _prices_night() -> list[PriceSlot]:
    return [PriceSlot(MIDNIGHT + timedelta(hours=i), MIDNIGHT + timedelta(hours=i + 1), p, 40.0) for i, p in enumerate(BUY)]


def _house(kw: float = 2.0) -> dict[datetime, float]:
    return {MIDNIGHT + timedelta(hours=i): kw for i in range(len(BUY))}


def _keeps() -> dict[str, Any]:
    return {name: None for name in plan_runtime.REVIEWED}


def _grid_charge_kwh(plan: Any) -> float:
    return sum(max(0.0, d.battery_kw) * (d.end - d.start).total_seconds() / 3600.0 for d in plan.plan.decisions
               if d.action == ACTION_GRID_CHARGE)


# ---- the solve ---------------------------------------------------------------------------------------------------


def test_the_comparison_plans_grid_charge_under_the_charge_room_where_the_sites_cap_plans_none() -> None:
    # The site's HA-down cap is 0 kW; the plant's per-phase hold has no such cap, only the live charge room (6 kW
    # of import here, the house's 2 kW in it).
    room = ChargeRoom(cap_kw=6.0)
    solved = _solve(
        MIDNIGHT, TZ, _prices_night(), _house(), None, [], None, BATTERY, 10.0, MODE_BALANCED, 0.0, _keeps(),
        grid_charge_cap_kw=0.0, charge_room=room, best=(None, _keeps()),
    )

    for name in (MODE_BALANCED, MODE_MAX_PROFIT):
        assert _grid_charge_kwh(solved.plans[name]) == pytest.approx(0.0, abs=1e-6), "the plan in force charges nothing"
        best = solved.best[name]
        assert _grid_charge_kwh(best) > 5.0, f"{name}'s comparison row grid charges"
        for slot, decision in zip(solved.slots, best.plan.decisions, strict=True):
            assert slot.grid_charge_cap_kw == 0.0, "the plan in force's slots keep the site's cap"
            # Never past the live charge room: the house and the charge within the fuse guard's import.
            assert slot.house_kw + max(0.0, decision.battery_kw) <= 6.0 + 1e-6
    assert solved.best_skipped == ()
    # The site's mode's best plan, without a cap, is the what-if of what the cap held back: no third solve.
    assert solved.grid_held is not None and solved.grid_held[0] == pytest.approx(_grid_charge_kwh(solved.best[MODE_BALANCED]))


def test_a_brand_without_a_per_phase_hold_plans_the_comparison_under_the_empty_house_cap() -> None:
    solved = _solve(
        MIDNIGHT, TZ, _prices_night(), _house(), None, [], None, BATTERY, 10.0, MODE_BALANCED, 0.0, _keeps(),
        grid_charge_cap_kw=0.0, best=(4.0, _keeps()),
    )

    best = solved.best[MODE_BALANCED]
    assert _grid_charge_kwh(best) > 5.0
    assert max(d.battery_kw for d in best.plan.decisions if d.action == ACTION_GRID_CHARGE) <= 4.0 + 1e-6
    assert _grid_charge_kwh(solved.plans[MODE_BALANCED]) == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize(
    ("site", "best", "expected"),
    [
        (0.0, None, True),  # the owner's: 0 kW against the per-phase hold
        (0.0, 4.0, True),
        (2.0, 4.0, True),
        (None, None, False),  # the site runs the plant's own hold already
        (13.2, None, False),  # a cap at the rated charge holds nothing back
        (2.0, 2.0, False),  # the site's cap is the best rule (accepted already)
        (2.0, 2.05, False),
        (4.0, 2.0, False),
    ],
)
def test_the_modes_are_planned_twice_only_where_the_sites_cap_holds_back_more(
    site: float | None, best: float | None, expected: bool
) -> None:
    assert best_binds(site, best, BATTERY.max_charge_kw) is expected


def test_a_mode_the_budget_leaves_out_has_no_best_plan_and_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    # The start, the second mode, the site's mode's best plan: then the budget is spent.
    ticks = iter([0.0, 0.0, 0.0])
    monkeypatch.setattr(plan_runtime, "budget_clock", lambda: next(ticks, 100.0))
    solved = _solve(
        MIDNIGHT, TZ, _prices_night(), _house(), None, [], None, BATTERY, 10.0, MODE_BALANCED, 0.0, _keeps(),
        grid_charge_cap_kw=0.0, best=(None, _keeps()),
    )

    assert set(solved.plans) >= {MODE_BALANCED, MODE_MAX_PROFIT}
    assert MODE_MAX_PROFIT in solved.best_skipped and MODE_MAX_PROFIT not in solved.best


# ---- the plant's best rule ---------------------------------------------------------------------------------------


def _control(
    *, brand: str = "sigenergy", live: tuple[float | None, str] = (0.0, "no_grid_charge"), phase_path: bool = False,
    expiry: bool = False, empty_kw: float = 13.0, charge_entity_kw: float | None = None,
) -> Any:
    class Fake:
        executor = None
        facts = SimpleNamespace(brand=brand, control_brand=brand)

        def plan_grid_charge_cap(self, now: datetime) -> tuple[float | None, str]:
            return live

        def options(self) -> Any:
            raise AssertionError("the best rule is the recipe's and the gate's, never the site's options")

        def control_report(self) -> Any:
            return {"modes": {"charge": {"via": "direct"}}}

        def _fixed_charge_kw(self) -> None:
            return None

        def _expiry_lifts(self, control: Any, *, phased: bool) -> bool:
            return expiry

        def _phase_path_open(self) -> bool:
            return phase_path

        def _empty_house_kw(self, now: datetime, control: Any) -> float:
            return empty_kw

        def _within_charge_power(self, cap: float | None) -> float | None:
            if charge_entity_kw is None:
                return cap
            return charge_entity_kw if cap is None else min(cap, charge_entity_kw)

        def closed_actions(self) -> frozenset[str]:
            return frozenset()  # every kind of command shown by a person's test

    return Fake()


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        # Sigenergy, the per-phase hold open to the site (the switch off): no HA-down cap.
        ({"phase_path": True}, (None, BEST_PHASE_HOLD)),
        ({"phase_path": True, "charge_entity_kw": 10.0}, (10.0, BEST_PHASE_HOLD)),
        # Sigenergy where the hold is ruled out (not three-phase): as if the HA-down risk were accepted.
        ({"phase_path": False}, (13.0, BEST_ACCEPTED)),
        ({"brand": "solax", "live": (1.5, "learned")}, (13.0, BEST_ACCEPTED)),
        ({"brand": "solax", "live": (1.5, "learned"), "charge_entity_kw": 6.0}, (6.0, BEST_ACCEPTED)),
        ({"brand": "solax", "live": (1.5, "learned"), "empty_kw": 0.2}, (1.5, BEST_LIVE)),
        # A measured expiry already lifts the cap: the site's cap is the best.
        ({"brand": "solax", "live": (12.0, "learned"), "expiry": True}, (12.0, BEST_LIVE)),
        # Tesla (slow, its own rate): no acceptance applies.
        ({"brand": "tesla", "live": (0.0, "conservative")}, (0.0, BEST_LIVE)),
        # Deye: limits only, never a grid charge.
        ({"brand": "deye", "live": (0.0, "no_grid_charge")}, (0.0, BEST_LIVE)),
        # FoxESS: limits only while its grid charge is held back (`commands.FOXESS_FORCE_ENABLED`).
        ({"brand": "foxess", "live": (0.0, "no_grid_charge")}, (0.0, BEST_LIVE)),
    ],
)
def test_each_brand_has_its_best_rule(kwargs: dict[str, Any], expected: tuple[float | None, str]) -> None:
    assert BatteryControl.best_grid_charge_cap(_control(**kwargs), NOW) == expected  # type: ignore[arg-type]


def test_the_best_rule_falls_back_on_the_sites_cap_on_any_failure() -> None:
    fake = _control(brand="solax", live=(1.5, "learned"))
    fake._phase_path_open = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    assert BatteryControl.best_grid_charge_cap(fake, NOW) == (1.5, BEST_LIVE)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((None, BEST_PHASE_HOLD), (None, BEST_PHASE_HOLD)),
        ((7.5, BEST_ACCEPTED), (7.5, BEST_ACCEPTED)),
        ((3.0, BEST_LIVE), (0.0, BEST_LIVE)),  # the site's cap as the shell has it
        ((math.nan, BEST_ACCEPTED), (0.0, BEST_LIVE)),
        ((None, "other"), (0.0, BEST_LIVE)),
        (RuntimeError("boom"), (0.0, BEST_LIVE)),
    ],
)
def test_the_shell_takes_the_best_rule_or_the_sites_cap(answer: Any, expected: tuple[float | None, str]) -> None:
    class Control:
        def best_grid_charge_cap(self, now: datetime) -> Any:
            if isinstance(answer, Exception):
                raise answer
            return answer

    shadow = object.__new__(BatteryPlanShadow)
    shadow.site = SimpleNamespace(battery_control=Control())
    assert shadow._best_cap(NOW, 0.0) == expected


# ---- on a site ---------------------------------------------------------------------------------------------------


def _hold(monkeypatch: pytest.MonkeyPatch, controller: Any, best: tuple[float | None, str]) -> None:
    """The owner's 20 A site: the HA-down cap 0 kW (no grid charge), and the plant's best rule [best]."""
    monkeypatch.setattr(controller.battery_control, "plan_grid_charge_cap", lambda _now: (0.0, "no_grid_charge"))
    monkeypatch.setattr(controller.battery_control, "best_grid_charge_cap", lambda _now: best)


async def _read_facts(hass: HomeAssistant, controller: Any, now: datetime) -> None:
    """The battery's facts read (the first tick, which plans too)."""
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done()


def _forget(shadow: BatteryPlanShadow) -> None:
    """No plan held: each plan below starts from the same keeps."""
    shadow.plan, shadow.mode_plans, shadow.best_plans = (), {}, {}


@pytest.mark.usefixtures("frozen")
async def test_the_owners_site_compares_with_grid_charge_while_control_runs_none(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry, controller = await _site(hass)
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now, kw=6.0)  # a cold evening: more than the battery holds
    shadow = controller.battery_shadow.plan
    control = controller.battery_control
    calls = _service_calls(hass)

    # As before the change: the best rule is the site's own cap.
    _hold(monkeypatch, controller, (0.0, BEST_LIVE))
    await _read_facts(hass, controller, now)
    _forget(shadow)
    await shadow.async_plan(now, TRIGGER_INPUTS)
    quarters = [bucket_start_at(now) + BUCKET * i for i in range(40)]
    before = (shadow.plan, dict(shadow.mode_plans), dict(shadow.mode_views), [control._plan_now(q) for q in quarters])
    assert shadow.best_plans == {} and shadow.best is not None and shadow.best["binds"] is False
    assert shadow.best_needs is None

    _forget(shadow)
    _hold(monkeypatch, controller, (None, BEST_PHASE_HOLD))
    await shadow.async_plan(now, TRIGGER_INPUTS)
    await hass.async_block_till_done()

    # Real control: the same plan, views and actions, and no grid charge in force.
    assert (shadow.plan, shadow.mode_plans, shadow.mode_views, [control._plan_now(q) for q in quarters]) == before
    assert all(slot.action != ACTION_GRID_CHARGE or slot.battery_kw <= 1e-6 for slot in shadow.plan)
    assert shadow.grid_cap["cap_kw"] == 0.0
    assert calls == [], "planning writes nothing"
    # The comparison rows: each planning mode under the per-phase hold, with grid charge.
    assert set(shadow.best_plans) == {MODE_BALANCED, MODE_MAX_PROFIT}
    assert any(slot.action == ACTION_GRID_CHARGE and slot.battery_kw > 0.5 for slot in shadow.best_plans[MODE_BALANCED])
    assert shadow.best_needs == BEST_PHASE_HOLD
    snapshot = controller.battery_shadow.snapshot()["plan"]
    assert snapshot["best"] == {"cap_kw": None, "rule": BEST_PHASE_HOLD, "binds": True, "skipped": [], "needs": BEST_PHASE_HOLD}

    # The quarter hour of the first best grid charge replays the best plans for the modes, the plan in force as ran.
    quarter = next(
        bucket_start_at(slot.start) for slot in shadow.best_plans[MODE_BALANCED]
        if slot.action == ACTION_GRID_CHARGE and bucket_start_at(slot.start) == slot.start
    )
    shadow._quarter = None
    shadow._observe(quarter, shadow._facts)
    bucket = shadow.actuals.buckets[quarter]
    assert bucket.ran_modes[MODE_BALANCED][0] == ACTION_GRID_CHARGE
    assert bucket.ran_action != ACTION_GRID_CHARGE
    assert quarter in shadow.actuals.best
    assert calls == []


@pytest.mark.usefixtures("frozen")
async def test_a_site_already_at_its_best_plans_once_and_its_quarter_hours_count_as_best(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry, controller = await _site(hass)
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    shadow = controller.battery_shadow.plan
    monkeypatch.setattr(controller.battery_control, "plan_grid_charge_cap", lambda _now: (None, "import_limit"))
    monkeypatch.setattr(controller.battery_control, "best_grid_charge_cap", lambda _now: (None, BEST_PHASE_HOLD))
    await _read_facts(hass, controller, now)
    solved: list[Any] = []
    real = plan_runtime._solve

    def spy(*args: Any, **kwargs: Any) -> Any:
        solved.append(kwargs.get("best"))
        return real(*args, **kwargs)

    monkeypatch.setattr(plan_runtime, "_solve", spy)
    await shadow.async_plan(now, TRIGGER_INPUTS)

    assert solved == [None], "no second plan"
    assert shadow.best_plans == {} and shadow.best["binds"] is False and shadow.best_needs is None
    quarter = bucket_start_at(now) + BUCKET
    shadow._quarter = None
    shadow._observe(quarter, shadow._facts)
    assert quarter in shadow.actuals.best
    assert shadow.actuals.buckets[quarter].ran_modes[MODE_BALANCED] == (
        plan_runtime.slot_at(shadow.mode_plans[MODE_BALANCED], quarter).action,
        plan_runtime.slot_at(shadow.mode_plans[MODE_BALANCED], quarter).battery_kw,
    )


@pytest.mark.usefixtures("frozen")
async def test_where_the_budget_runs_out_the_plan_in_force_stands_in_and_says_so(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry, controller = await _site(hass)
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    shadow = controller.battery_shadow.plan
    _hold(monkeypatch, controller, (None, BEST_PHASE_HOLD))
    await _read_facts(hass, controller, now)
    _forget(shadow)
    ticks = iter(range(0, 1000, 10))
    monkeypatch.setattr(plan_runtime, "budget_clock", lambda: float(next(ticks)))
    await shadow.async_plan(now, TRIGGER_INPUTS)

    assert shadow.best_plans == {} and shadow.best["skipped"] == [MODE_BALANCED]
    quarter = bucket_start_at(now) + BUCKET
    shadow._quarter = None
    shadow._observe(quarter, shadow._facts)
    # The plan in force's series stands in, and the quarter hour does not count as best.
    assert quarter not in shadow.actuals.best
    held = plan_runtime.slot_at(shadow.mode_plans[MODE_BALANCED], quarter)
    assert shadow.actuals.buckets[quarter].ran_modes[MODE_BALANCED] == (held.action, held.battery_kw)


@pytest.mark.usefixtures("frozen")
async def test_the_best_plans_survive_a_reload_and_an_older_record_loads_without_them(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry, controller = await _site(hass)
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    shadow = controller.battery_shadow.plan
    _hold(monkeypatch, controller, (None, BEST_PHASE_HOLD))
    await _read_facts(hass, controller, now)
    quarter = bucket_start_at(now) + BUCKET
    shadow._quarter = None
    shadow._observe(quarter, shadow._facts)
    stored = shadow.as_dict()

    # 3.0.0rc1 reads past the new keys: the plan's `best` and the actuals' `best` are beside what it reads, and a
    # quarter hour's row keeps its 19 fields.
    assert set(stored["plan"]) == {"soc_at_plan", "slots", "mode", "mode_slots", "best"}
    assert set(stored["plan"]["mode_slots"]) == set(shadow.mode_plans)
    assert stored["actuals"]["best"] == [quarter.isoformat()]
    assert all(len(row) == 19 for row in stored["actuals"]["buckets"])

    again = object.__new__(BatteryPlanShadow)
    again.__init__(hass, controller)  # type: ignore[misc]
    again._restore(stored, now)
    rows = {m: [slot.as_row() for slot in slots] for m, slots in shadow.best_plans.items()}
    assert {m: [slot.as_row() for slot in slots] for m, slots in again.best_plans.items()} == rows
    assert again._best_ready and again.best_needs == BEST_PHASE_HOLD
    assert quarter in again.actuals.best

    # A record from 3.0.0rc1: no best plans, no best quarter hours; the modes as they were.
    older = {**stored, "plan": {k: v for k, v in stored["plan"].items() if k != "best"},
             "actuals": {k: v for k, v in stored["actuals"].items() if k != "best"}}
    old = object.__new__(BatteryPlanShadow)
    old.__init__(hass, controller)  # type: ignore[misc]
    old._restore(older, now)
    assert old.best_plans == {} and not old._best_ready and old.actuals.best == set()
    assert set(old.mode_plans) == set(shadow.mode_plans)
    # Until its first plan, a quarter hour opened does not count as best.
    old._quarter = None
    old._observe(quarter + BUCKET, old._facts)
    assert quarter + BUCKET not in old.actuals.best


def bucket_start_at(moment: datetime) -> datetime:
    from custom_components.spotnav.battery.plan_shadow import bucket_start

    return bucket_start(moment)


# ---- the review --------------------------------------------------------------------------------------------------


def _day_buckets(day_start: datetime, quarters: int) -> list[Bucket]:
    out = []
    for i in range(quarters):
        bucket = Bucket(start=day_start + BUCKET * i, buy=100.0, covered_s=900.0)
        bucket.ran_action = "self_consumption"
        out.append(bucket)
    return out


def test_a_days_modes_basis_is_best_only_where_every_planned_quarter_hour_was() -> None:
    start = datetime(2026, 11, 29, 23, 0, tzinfo=UTC)  # 30 Nov, local midnight
    day = date(2026, 11, 30)
    buckets = _day_buckets(start, 96)
    every = {b.start for b in buckets}
    assert modes_basis(buckets, every, day, TZ) == MODES_BEST
    assert modes_basis(buckets, set(list(every)[:10]), day, TZ) == MODES_MIXED
    assert modes_basis(buckets, set(), day, TZ) is None
    assert modes_basis(buckets, every, date(2026, 12, 1), TZ) is None


def test_the_reviews_basis_round_trips_and_an_older_review_reads_none() -> None:
    review = DayReview(
        day=date(2026, 11, 30), reviewed_at=NOW, quarters=96, covered=96, unplanned=0, start_soc_pct=50.0,
        end_value=100.0, usable_kwh=20.0, actual=Run(100.0, 50.0), plan=Run(100.0, 50.0),
        self_consumption=Run(100.0, 50.0), modes={MODE_BALANCED: Run(80.0, 50.0)}, modes_basis=MODES_BEST,
    )
    raw = review.as_dict()
    assert raw["modes_basis"] == MODES_BEST
    assert DayReview.from_dict(raw) == review
    older = {k: v for k, v in raw.items() if k != "modes_basis"}
    assert DayReview.from_dict(older) == replace(review, modes_basis=None)
    assert "modes_basis" not in replace(review, modes_basis=None).as_dict(), "an older review's record is as before"
    assert DayReview.from_dict({**raw, "modes_basis": "other"}).modes_basis is None


def test_the_actuals_keep_their_best_quarter_hours_as_long_as_the_quarter_hours() -> None:
    actuals = PlanActuals()
    start = datetime(2026, 11, 29, 23, 0, tzinfo=UTC)
    for bucket in _day_buckets(start, 4):
        actuals.buckets[bucket.start] = bucket
    actuals.best = {start, start + BUCKET}
    loaded = PlanActuals.from_dict(actuals.as_dict(), start + timedelta(hours=1))
    assert loaded.best == {start, start + BUCKET}
    assert PlanActuals.from_dict(actuals.as_dict(), start + timedelta(days=10)).best == set()
