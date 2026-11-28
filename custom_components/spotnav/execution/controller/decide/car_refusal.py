"""The decisions around the car refusing the current the charger offers (the shell:
`execution/controller/car_refusal.py`; the watch and the level rules: `execution/car_start.py`): which car and target
it is about, the charger's status saying the car refuses, the call in the car on its way, whether the refusal has
lasted long enough to act, the call's answer, and the notice told before a restart looked for again."""

from __future__ import annotations

from datetime import datetime
from typing import Literal


def car_start_subject(
    settings: tuple[str | None, float | None],
    *,
    plan_charge: bool,
    plan_vehicle: str | None,
    plan_target: float | None,
) -> tuple[str | None, float | None]:
    """The car at this charger and its target: the plan's, for the plan's charge (its car, else the one the settings
    name), else what the settings name."""
    vehicle_id, target = settings
    if plan_charge:
        vehicle_id = plan_vehicle or vehicle_id
        target = plan_target
    return vehicle_id, target


def refuses_by_status(status: str | None, suspended_ev: str) -> bool:
    """Whether an OCPP connector's status says the charger offers current and the car refuses it (`SuspendedEV`)."""
    return status is not None and status.lower() == suspended_ev.lower()


CallStep = Literal["waiting", "timed_out"]


def car_start_call(
    *, started_at: datetime | None, answered_at: datetime | None, now: datetime, give_up_s: float
) -> CallStep | None:
    """The start in the car on its way: nothing is decided until it answers (`waiting`, it may wake the car first);
    one that never answered within `give_up_s` counts as timed out; `None` when none is on its way."""
    if started_at is None or answered_at is not None:
        return None
    if (now - started_at).total_seconds() < give_up_s:
        return "waiting"
    return "timed_out"


def refusal_acted_on(refused_s: float | None, *, after_s: float, told: bool) -> bool:
    """Whether the car refusing the offered current is acted on now: it has refused for `after_s` and nothing was told
    in this plug-in yet."""
    return refused_s is not None and refused_s >= after_s and not told


def start_answer_refuses(result: str, *, answered_ok: tuple[str, ...], line_started: bool) -> bool:
    """Whether the start in the car's answer is told as the car refusing: a start that failed (or could not be made
    after all) while its line still says it was started; an answer that went out (or timed out) waits for the car."""
    return result not in answered_ok and line_started


RestoreLook = Literal["later", "done", "look"]


def refuses_restore_look(*, connected: bool | None, plug_in: str | None, vehicle_id: str | None) -> RestoreLook:
    """The look for a notice told before a restart in this plug-in: `later` while it is not known whether the car is
    still there or which car it is; `done` (never again) once the car is gone or the plug-in is not named; `look`
    for the stored notice."""
    if connected is None:
        return "later"
    if connected is False or plug_in is None:
        return "done"
    if vehicle_id is None:
        return "later"
    return "look"
