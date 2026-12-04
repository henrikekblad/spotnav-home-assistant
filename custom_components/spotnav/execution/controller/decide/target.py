"""The target's decisions around the target-stop rules (the shell: `execution/controller/target.py`; the rules
themselves: `execution/target_stop.py`): a stop record that still stands for a plan being installed, an ask of the car
answered, the wait left for that answer, the record of a target's stop and the completion it is told with."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ...target_stop import EstimateCheck, SocReading


def stop_may_stand(*, plan_target: float | None, to_vehicle_limit: bool, reading: SocReading | None) -> bool:
    """Whether the stop record a plan being installed replaces may still stand for it (to be confirmed by
    `target_stop_lapse`): a plan with a target SpotNav stops for (not the car's own limit), and a level now (read or
    estimated) still at that target."""
    return (
        plan_target is not None
        and not to_vehicle_limit
        and reading is not None
        and reading.soc_percent is not None
        and reading.soc_percent >= plan_target
    )


def estimate_answered(
    check: EstimateCheck | None, reading: SocReading | None, *, target: float, now: datetime
) -> bool:
    """Whether a reading answers the ask of the car: a reading (not an estimate) of the car asked, taken after it was
    asked, below the target. The car is asked again only once the estimate has moved on."""
    if (
        check is None
        or check.answered
        or reading is None
        or reading.estimated
        or reading.soc_percent is None
        or reading.age_s is None
        or reading.vehicle_id != check.vehicle_id
        or reading.soc_percent >= target
    ):
        return False
    read_at = now - timedelta(seconds=reading.age_s)
    return read_at >= check.asked_at


def estimate_wait_left_s(
    check: EstimateCheck | None, *, now: datetime, wait_s: float, shut_down: bool
) -> float | None:
    """How long (seconds) the wait for the asked reading still runs, for a timer that looks again then; `None` when
    nothing waits (no ask, answered, a car that offers no refresh, shut down, or the wait already over)."""
    if check is None or check.answered or not check.refreshable or shut_down:
        return None
    left = wait_s - (now - check.asked_at).total_seconds()
    return None if left < 0 else left


def target_stop_record(
    reading: SocReading | None, *, target: float | None, car_ended: bool, now: datetime
) -> dict[str, Any]:
    """The record of a target's stop: when, the level and the target, which evidence ended the charge (a fresh
    reading, or the delivered-energy estimate: target plus margin) and how old its reading was, and whether the car had
    stopped taking the charge by itself."""
    return {
        "at": now.isoformat(),
        "soc_percent": reading.soc_percent if reading else None,
        "target_soc_percent": target,
        "source": reading.source if reading else None,
        "vehicle_id": reading.vehicle_id if reading else None,
        "reading_age_s": reading.age_s if reading else None,
        "estimated": bool(reading.estimated) if reading else False,
        "basis": "estimate" if reading is not None and reading.estimated else "reading",
        "car_ended": car_ended,
    }


def target_completion(*, car_ended: bool, to_vehicle_limit: bool) -> str:
    """The completion a target's stop is told with: a charge to the car's own limit that the car ended is the car
    being full (as a top-off's end is); any other is the target."""
    return "vehicle_full" if car_ended and to_vehicle_limit else "target"
