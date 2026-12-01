"""The decisions around the car ending a charge by itself (the shell: `execution/controller/car_ended.py`; the rules of
what it holds: `core.ownership`): whether an end the watch or the battery probe saw is the plan's to decide, what the
plan then waits for, whether the planner waits for the car's level, the status of that wait, and whether the charge
load balancing holds back stays held."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from ....core.ownership import CarFacts, car_ended_awaits_level, car_ended_known_full
from ....core.session import CarEnded as EndedRecord

if TYPE_CHECKING:
    from ...target_stop import SocReading
    from ..plan_record import ChargingPlan


@dataclass(frozen=True, slots=True)
class PlanChargeEnd:
    """What an end of the plan's charge is decided on: Auto's gate, a plan, the plan's charge running (its own, with
    the control on) or, for the battery probe's, held back by load balancing as the plan's with no top-off, the
    target not being stopped for, and a window open now."""

    allowed: bool
    plan: bool
    by_probe: bool
    plan_charge_running: bool
    balancing_holds_plan_charge: bool
    top_off: bool
    target_stopping: bool
    window_open: bool


def plan_charge_end_decided(end: PlanChargeEnd) -> bool:
    """Whether the car's end of the plan's charge is decided now (under the lock, as an automatic decision)."""
    plan_charge = (
        end.balancing_holds_plan_charge and not end.top_off if end.by_probe else end.plan_charge_running
    )
    return end.allowed and end.plan and plan_charge and not end.target_stopping and end.window_open


def car_ended_wait_for(
    *, full: bool, target: float | None, reading: SocReading | None, fresh_max_age_s: float
) -> dict[str, Any] | None:
    """What the plan waits for after the car ended its charge: only a plan with a target, for a car whose level can be
    read at all, ended short of full on a level nobody read then (an estimate from delivered energy, or a reading
    older than `fresh_max_age_s`). `None` when the car is full, read below the target just now (a later window charges
    it as planned), or there is no level to wait for."""
    if full or target is None or reading is None or reading.soc_percent is None:
        return None
    if not reading.estimated and reading.age_s is not None and reading.age_s <= fresh_max_age_s:
        return None
    return {"target": target, "level": reading.soc_percent, "estimated": bool(reading.estimated)}


def plan_done_for_session(
    *, full: bool, wait: dict[str, Any] | None, reading: SocReading | None, fresh_max_age_s: float, drew: bool
) -> bool:
    """Whether the plan is done for the plug-in once the car stopped taking its charge by itself
    (`core.ownership.car_ended_done_for_session`): the car had drawn in the charge, or the charger says it finished
    (`drew`; a car that refuses before any draw may run its own timer or departure schedule, and refused battery
    probes are not this), not full, no wait for a level, and no level read just now (not an estimate, at most
    `fresh_max_age_s` old) that shows room."""
    fresh = (
        reading is not None
        and reading.soc_percent is not None
        and not reading.estimated
        and reading.age_s is not None
        and reading.age_s <= fresh_max_age_s
    )
    return drew and not full and wait is None and not fresh


def auto_need(plan: ChargingPlan) -> list[Any] | None:
    """The need an Auto plan is for, as stored: its target, departure and Auto's settings revision (a person's change
    of the need); `None` for a plan of a person's own. Not its energy, nor whether it charges to the car's own limit:
    Auto works both out again from what is left (an amount capped at the battery's room is to the car's limit)."""
    if plan.auto_settings_revision is None:
        return None
    return [plan.target_soc_percent, plan.departure, plan.auto_settings_revision]


def stored_need(raw: Any) -> list[Any] | None:
    """An `auto_need` read back from storage; `None` for anything else."""
    if not isinstance(raw, list) or len(raw) != 3:
        return None
    target, departure, revision = raw
    if target is not None and (isinstance(target, bool) or not isinstance(target, (int, float))):
        return None
    if departure is not None and not isinstance(departure, str):
        return None
    if isinstance(revision, bool) or not isinstance(revision, int):
        return None
    return list(raw)


def plan_need_changed(
    previous: ChargingPlan | None, plan: ChargingPlan, ended_need: list[Any] | None = None
) -> bool:
    """Whether `plan` is for another need or departure than the one the car's end made done (`ended_need`, the
    `auto_need` of the plan the car ended), else than `previous` (none in force counts as another). A replan for new
    prices keeps the need, and so does Auto planning the energy left once the plan's last window ended and cleared it.
    A plan of a person's own is compared with `previous` alone, its energy and the car's limit too."""
    need = auto_need(plan)
    if need is not None and ended_need is not None:
        return need != ended_need
    if previous is None:
        return True
    if need is not None:
        return need != auto_need(previous)

    def own(item: ChargingPlan) -> tuple[Any, ...]:
        return (
            item.target_soc_percent, item.departure, item.to_vehicle_limit, item.auto_settings_revision, item.energy_kwh
        )

    return own(previous) != own(plan)


def plan_done_until(local_now: datetime) -> datetime:
    """The bound of a plan done for the plug-in at `local_now` (aware, local): the next local midnight, so a new day
    plans and starts the car again."""
    tomorrow = local_now.date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(0, 0), tzinfo=local_now.tzinfo)


def car_ended_waits_for(
    wait: dict[str, Any] | None,
    *,
    ended_at: datetime | None,
    ended_vehicle: str | None,
    target_percent: float | None,
    vehicle_id: str | None,
) -> bool:
    """Whether the planner waits for the car's level rather than plan the target again: the car ended the plan's
    charge short of the target with no level read then that says it is full, for this car (a car not named matches),
    and the target is not raised above the one it ended at."""
    if wait is None or ended_at is None or target_percent is None:
        return False
    if ended_vehicle is not None and vehicle_id and ended_vehicle != vehicle_id:
        return False
    return target_percent <= wait["target"]


def car_ended_wait_status(
    wait: dict[str, Any] | None, *, ended_at: datetime | None, level_full: bool | None, drawing: bool
) -> dict[str, Any] | None:
    """The status of the wait: the level the car ended at, whether that was an estimate, and the target then; `None`
    when nothing waits, a level read since says the car is below the target (`level_full` false; `None`: no level
    since), or the car draws now."""
    if wait is None or ended_at is None:
        return None
    if level_full is False:
        return None
    if drawing:
        return None
    return {"soc_percent": wait["level"], "estimated": wait["estimated"], "target_percent": wait["target"]}


def car_ended_holds_charge(holds: bool, record: EndedRecord | None, facts: CarFacts | None) -> bool:
    """Whether the charge load balancing holds back stays held for the car's end (`holds`: the window open now is not
    to start it again): a wait for the car's level that ended (a level read below the target, a raised target) holds
    nothing more, though the window open at the end would still skip a start."""
    if (
        holds
        and facts is not None
        and record is not None
        and record.wait is not None
        and not car_ended_known_full(record, facts)
        and not car_ended_awaits_level(record, facts)
    ):
        return False
    return holds
