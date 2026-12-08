"""A plan made in a quarter hour's last minute starts at the next quarter hour (`build_slots` leaves out a slot with
less than `MIN_SLOT_S` left). The control runs on the slot that was running until then instead of handing the
battery back for that minute and taking it again only after its re-arm (`plan_shadow.slot_or_tail`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from custom_components.spotnav.battery.control.look import Look
from custom_components.spotnav.battery.plan_model import (
    ACTION_EXPORT_DISCHARGE,
    ACTION_GRID_CHARGE,
    ACTION_HOLD,
    ACTION_SELF_CONSUME,
)
from custom_components.spotnav.battery.plan_shadow import MIN_SLOT_S, PlannedSlot, slot_or_tail

Q = timedelta(minutes=15)
T0 = datetime(2026, 12, 8, 0, 15, tzinfo=timezone.utc)


def _slot(start: datetime, action: str = ACTION_GRID_CHARGE, kw: float = 2.07, end: datetime | None = None) -> PlannedSlot:
    return PlannedSlot(start, end or start + Q, action, kw, 50.0)


def test_the_running_slot_goes_on_until_a_plan_made_in_the_last_minute_starts() -> None:
    running = _slot(T0)
    late = (_slot(T0 + Q, ACTION_GRID_CHARGE, 3.73),)
    for left in (59.0, 27.0, 8.0, 0.5):
        moment = T0 + Q - timedelta(seconds=left)
        assert slot_or_tail(late, moment, running) == running
    # From the quarter hour on, the new plan's own slot.
    assert slot_or_tail(late, T0 + Q, running) == late[0]


def test_nothing_is_kept_where_the_plan_starts_later_is_empty_or_nothing_ran() -> None:
    running = _slot(T0)
    moment = T0 + Q - timedelta(seconds=30)
    # A plan that starts more than a minute later is not the last minute's plan.
    assert slot_or_tail((_slot(T0 + 2 * Q),), moment, running) is None
    assert slot_or_tail((_slot(T0 + Q),), T0 + Q - timedelta(seconds=MIN_SLOT_S + 1), running) is None
    # No plan at all: handed back as before.
    assert slot_or_tail((), moment, running) is None
    # No slot ran before (the first plan, or the plan had none): nothing to keep.
    assert slot_or_tail((_slot(T0 + Q),), moment, None) is None
    # A slot run before that has ended is not kept.
    assert slot_or_tail((_slot(T0 + Q),), moment, _slot(T0 - Q)) is None


def test_a_running_slot_longer_than_the_gap_is_cut_at_the_plans_start() -> None:
    hour = _slot(T0, ACTION_HOLD, 0.0, end=T0 + 4 * Q)
    plan = (_slot(T0 + Q),)
    moment = T0 + Q - timedelta(seconds=20)
    assert slot_or_tail(plan, moment, hour) == PlannedSlot(T0, T0 + Q, ACTION_HOLD, 0.0, 50.0)


def _control(plan: tuple[PlannedSlot, ...]) -> SimpleNamespace:
    shadow_plan = SimpleNamespace(plan=plan, may_sell=lambda now: True)
    return SimpleNamespace(
        site=SimpleNamespace(battery_shadow=SimpleNamespace(plan=shadow_plan)), _plan_source=None,
        _running_slot=None,
    )


def test_the_control_keeps_the_charge_through_a_replan_in_the_quarters_last_minute() -> None:
    """Issue night 7-8 Dec: a plan made at 01:29:2x began at 01:30, the look at 01:29:33 found no slot and handed the
    RC force back (`no_plan_now`), taken again at 01:32:03 after the 120 s re-arm."""
    control = _control((_slot(T0, ACTION_GRID_CHARGE, 2.07),))
    plan_now = Look._plan_now
    assert plan_now(control, T0 + timedelta(minutes=14)) == (ACTION_GRID_CHARGE, 2.07, T0 + Q)
    control.site.battery_shadow.plan.plan = (_slot(T0 + Q, ACTION_GRID_CHARGE, 3.73),)
    assert plan_now(control, T0 + Q - timedelta(seconds=27)) == (ACTION_GRID_CHARGE, 2.07, T0 + Q)
    assert plan_now(control, T0 + Q - timedelta(seconds=7)) == (ACTION_GRID_CHARGE, 2.07, T0 + Q)
    assert plan_now(control, T0 + Q + timedelta(seconds=3)) == (ACTION_GRID_CHARGE, 3.73, T0 + 2 * Q)


def test_the_control_hands_back_where_the_plan_is_dropped_or_ends() -> None:
    control = _control((_slot(T0, ACTION_HOLD, 0.0),))
    plan_now = Look._plan_now
    assert plan_now(control, T0 + timedelta(minutes=14))[0] == ACTION_HOLD
    control.site.battery_shadow.plan.plan = ()
    assert plan_now(control, T0 + Q - timedelta(seconds=30)) is None
    # The running slot is not remembered across a look without one.
    control.site.battery_shadow.plan.plan = (_slot(T0 + Q),)
    assert plan_now(control, T0 + Q - timedelta(seconds=20)) is None


def test_a_kept_sale_still_needs_a_known_sell_price() -> None:
    control = _control((_slot(T0, ACTION_EXPORT_DISCHARGE, -3.0),))
    plan_now = Look._plan_now
    assert plan_now(control, T0 + timedelta(minutes=14)) == (ACTION_EXPORT_DISCHARGE, 3.0, T0 + Q)
    control.site.battery_shadow.plan.plan = (_slot(T0 + Q),)
    control.site.battery_shadow.plan.may_sell = lambda now: False
    assert plan_now(control, T0 + Q - timedelta(seconds=20)) == (ACTION_SELF_CONSUME, 0.0, T0 + Q)
