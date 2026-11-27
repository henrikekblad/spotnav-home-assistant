"""The plan's grid charge within what the fuse guard lets through (`PlanSlot.charge_import_cap_kw`): the fuse less
the site's margin and the guard's charge margin on the tightest phase."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from custom_components.spotnav.battery import plan_runtime
from custom_components.spotnav.battery.plan import _apply, action_power, plan_battery, refill_power_kw
from custom_components.spotnav.battery.plan_model import (
    ACTION_GRID_CHARGE,
    ACTION_HOLD,
    BatteryParams,
    PlanInputError,
    PlanRequest,
    PlanSlot,
)
from custom_components.spotnav.battery.plan_shadow import (
    ChargeRoom,
    PriceSlot,
    build_slots,
    charge_import_cap_kw,
)
from custom_components.spotnav.const import CONF_MAIN_FUSE_A, CONF_SAFETY_MARGIN_A
from custom_components.spotnav.core.electric import power_kw

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
BATTERY = BatteryParams(usable_kwh=20, max_charge_kw=12, max_discharge_kw=12, min_soc_pct=10, max_soc_pct=100)


def _slot(house: float, *, buy: float = 20.0, cap: float | None = None, charge_cap: float | None = None,
          solar: float = 0.0, index: int = 0) -> PlanSlot:
    return PlanSlot(
        start=T0 + timedelta(hours=index), end=T0 + timedelta(hours=index + 1), buy=buy, sell=buy - 60,
        house_kw=house, solar_kw=solar, import_cap_kw=cap, charge_import_cap_kw=charge_cap,
    )


def test_a_balanced_house_takes_only_the_margin_off_and_an_unbalanced_one_its_tightest_phase() -> None:
    room = ChargeRoom(10.0)
    assert charge_import_cap_kw(13.8, room, 3.0) == pytest.approx(10.0)
    # Half the house on one phase: counted as if every phase carried that half, 1.5 kW more of the 3 kW house.
    assert charge_import_cap_kw(13.8, ChargeRoom(10.0, 0.5), 3.0) == pytest.approx(8.5)
    # Never above the slot's own cap, never below 0, nothing without a room.
    assert charge_import_cap_kw(6.0, ChargeRoom(10.0, 0.5), 3.0) == pytest.approx(6.0)
    assert charge_import_cap_kw(13.8, ChargeRoom(1.0, 1.0), 3.0) == 0.0
    assert charge_import_cap_kw(13.8, None, 3.0) is None
    assert charge_import_cap_kw(13.8, ChargeRoom(None), 3.0) is None
    # A share under a third (or not a number) counts as balanced.
    assert charge_import_cap_kw(None, ChargeRoom(10.0, 0.1), 3.0) == pytest.approx(10.0)


def test_a_grid_charge_keeps_the_grid_under_the_charge_cap_and_never_discharges_for_it() -> None:
    slot = _slot(3.0, cap=13.8, charge_cap=10.0)
    assert action_power(slot, BATTERY, 10.0, ACTION_GRID_CHARGE, 12.0) == pytest.approx(7.0)
    # A house above the charge cap but under the import cap: no charge, and a hold does not discharge either.
    busy = _slot(11.0, cap=13.8, charge_cap=10.0)
    assert action_power(busy, BATTERY, 10.0, ACTION_GRID_CHARGE, 12.0) == pytest.approx(0.0)
    assert _apply(busy, BATTERY, 10.0, ACTION_HOLD, 0.0, 0.0).battery_kw == pytest.approx(0.0)
    # The sun's surplus is never held back.
    sunny = _slot(1.0, cap=13.8, charge_cap=0.0, solar=4.0)
    assert action_power(sunny, BATTERY, 10.0, ACTION_GRID_CHARGE, 12.0) == pytest.approx(3.0)


def test_the_plan_and_the_refill_count_the_charge_cap() -> None:
    buys = [10.0] * 4 + [400.0] * 4
    free = tuple(_slot(3.0, buy=price, cap=13.8, index=i) for i, price in enumerate(buys))
    capped = tuple(replace(slot, charge_import_cap_kw=8.0) for slot in free)
    request = PlanRequest(slots=capped, battery=BATTERY, soc_now_pct=10, end_value=0)
    decisions = plan_battery(request).plan.decisions
    assert all(d.grid_kw <= 8.0 + 1e-9 for d in decisions if d.action == ACTION_GRID_CHARGE)
    assert any(d.action == ACTION_GRID_CHARGE for d in decisions)
    assert refill_power_kw(free, BATTERY) == pytest.approx(10.8)
    assert refill_power_kw(capped, BATTERY) == pytest.approx(5.0)


def test_a_negative_charge_cap_is_refused() -> None:
    with pytest.raises(PlanInputError):
        _slot(1.0, charge_cap=-1.0).validate()


def test_build_slots_gives_each_slot_its_charge_cap_from_its_own_house() -> None:
    prices = [PriceSlot(T0 + timedelta(hours=i), T0 + timedelta(hours=i + 1), 50.0, 10.0) for i in range(3)]
    house = {T0 + timedelta(hours=i): kw for i, kw in enumerate((1.0, 2.0, 4.0))}
    slots, _ = build_slots(T0, prices, house, None, [], 13.8, "UTC", charge_room=ChargeRoom(11.0, 0.5))
    assert [slot.charge_import_cap_kw for slot in slots] == pytest.approx([10.5, 10.0, 9.0])
    plain, _ = build_slots(T0, prices, house, None, [], 13.8, "UTC")
    assert all(slot.charge_import_cap_kw is None for slot in plain)


def _site(fuse: float, margin: float, *, phases: tuple[str, ...] = ("L1", "L2", "L3"), peaks=None) -> SimpleNamespace:
    learned = SimpleNamespace(phase_peaks=lambda: peaks)
    return SimpleNamespace(
        config={CONF_MAIN_FUSE_A: fuse, CONF_SAFETY_MARGIN_A: margin}, site_phases=phases,
        phase_peaks=SimpleNamespace(learned=lambda _now: learned),
    )


def test_the_site_charge_room_counts_the_sites_margin_once_and_the_guards_on_top(monkeypatch) -> None:
    site = _site(20.0, 0.0, peaks={"L1": 12.0, "L2": 6.0, "L3": 6.0})
    room = plan_runtime.site_charge_room(None, site, 2.0, T0)  # type: ignore[arg-type]
    assert room is not None
    assert room.cap_kw == pytest.approx(power_kw(18.0, 3, 400.0))
    assert (room.house_share, room.basis) == (pytest.approx(0.5), "learned_peaks")
    single = plan_runtime.site_charge_room(None, _site(25.0, 1.0, phases=("L1",)), 3.0, T0)  # type: ignore[arg-type]
    assert single is not None and single.cap_kw == pytest.approx(power_kw(21.0, 1, 400.0))
    assert (single.house_share, single.basis) == (pytest.approx(1 / 3), "balanced")
    assert plan_runtime.site_charge_room(None, _site(None, 0.0), 2.0, T0) is None  # type: ignore[arg-type]


def test_without_learned_peaks_the_split_now_is_used_else_balanced(monkeypatch) -> None:
    from custom_components.spotnav.site import phase_peaks

    site = _site(20.0, 0.0, peaks=None)
    monkeypatch.setattr(phase_peaks, "read_site", lambda _site, _now: "reading")
    monkeypatch.setattr(phase_peaks, "house_phase", lambda _reading: ((2.0, 1.0, 1.0), True))
    assert plan_runtime.tight_house_share(site, T0) == (pytest.approx(0.5), "live")  # type: ignore[arg-type]
    monkeypatch.setattr(phase_peaks, "house_phase", lambda _reading: ((0.2, 0.1, 0.1), True))
    assert plan_runtime.tight_house_share(site, T0) == (pytest.approx(1 / 3), "balanced")  # type: ignore[arg-type]


def _shadow(control: object) -> plan_runtime.BatteryPlanShadow:
    shadow = object.__new__(plan_runtime.BatteryPlanShadow)
    shadow.site = SimpleNamespace(battery_control=control)
    return shadow


def test_the_plan_reads_the_guards_charge_margin_never_under_its_band() -> None:
    from custom_components.spotnav.battery.executor import HEADROOM_MARGIN_A

    class Control:
        def __init__(self, answer: object) -> None:
            self.answer = answer

        def charge_margin_a(self, _now: datetime) -> object:
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    assert _shadow(Control(3.5))._charge_margin_a(T0) == 3.5
    for answer in (None, float("nan"), "2", RuntimeError("boom"), 0.5):
        assert _shadow(Control(answer))._charge_margin_a(T0) == HEADROOM_MARGIN_A
    assert _shadow(None)._charge_margin_a(T0) == HEADROOM_MARGIN_A


def test_a_short_charge_plans_again_at_the_next_check_and_only_once() -> None:
    from custom_components.spotnav.battery.plan_shadow import TRIGGER_CHARGE_SHORT, TriggerMemory

    keys = {"prices_key": 1, "forecast_key": 1, "hour": T0, "inputs_key": 1}
    shadow = object.__new__(plan_runtime.BatteryPlanShadow)
    shadow.memory = TriggerMemory(planned_at=T0, prices_key=1, forecast_key=1, hour=T0, inputs_key=1)
    shadow.soc_at_plan = None
    shadow._running = False
    shadow._charge_short = True
    shadow._keys = lambda _now, _facts: keys  # type: ignore[method-assign]
    started: list[str] = []

    async def plan(_now: datetime, trigger: str) -> None:
        started.append(trigger)

    shadow.async_plan = plan  # type: ignore[method-assign]
    shadow._start = lambda job, _name: job.close() or started.append("started")  # type: ignore[method-assign]
    facts = SimpleNamespace(soc_pct=50.0)
    shadow._check(T0, facts)  # type: ignore[arg-type]
    assert started == ["started"] and shadow._charge_short is False
    shadow._running = False
    shadow._check(T0, facts)  # type: ignore[arg-type]
    assert started == ["started"]
    assert TRIGGER_CHARGE_SHORT == "charge_short"
