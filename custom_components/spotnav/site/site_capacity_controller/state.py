"""The site controller's records: a start's and a raise's credit, what the import target does to a charger and the
departure it puts at risk, what turning active control off restored, one evaluation, and a charger's route and
regulated step through an apply pass."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from ...execution.controller import CurrentRestore
from ...execution.yield_stepping import YieldVerdict
from ...planning.auto_settings import IF_NOT_READY_ASK
from ...vehicles.capability import SiteCapabilitySnapshot
from ..regulator_damping import DampingDecision, RegulatorDamper
from ..regulator import ApplyabilityFailure, RegulatorDecision
from ..site_capacity import DirectPhaseMeasurement, PhaseName


@dataclass(frozen=True, slots=True)
class StartCredit:
    """A charger just started: the amps it was given, when (`_yield_now` seconds), the site's current per phase
    just before, so only what the site rose by since is credited, and what every other charger drew per phase
    then (its own reading or its credit), so a rise that is theirs is not credited to this one too. `seq` orders
    starts of the same moment. `battery_w` is the home battery's power (W, positive while it charges) with that
    baseline, on a fresh reading, else `None`, and `battery_phase_a` its current per phase (A, positive while it
    charges) where the site reads it per phase, else `None`: what the battery stopped drawing since hides as much of
    the car's draw from the site's rise."""

    amps: float
    since: float
    baseline_a: Mapping[PhaseName, float | None]
    others_a: Mapping[str, Mapping[PhaseName, float]]
    seq: int
    battery_w: float | None = None
    battery_phase_a: Mapping[PhaseName, float] | None = None

@dataclass(frozen=True, slots=True)
class RaiseCredit:
    """A raise the regulator wrote to a charger already drawing: when (epoch seconds, as `_written_at`), every current
    written to the charger since, by any path, with when (`writes`, oldest first, the raise itself first), the site's
    current and the charger's own reading per phase just before the raise, and what every other charger drew per phase
    then, so only what the site rose by since, and not on their account, may be the car's
    (`_raise_credited_measurements`)."""

    at: float
    writes: tuple[tuple[float, float], ...]
    baseline_a: Mapping[PhaseName, float | None]
    delivered_a: Mapping[PhaseName, float]
    others_a: Mapping[str, Mapping[PhaseName, float]]

@dataclass(frozen=True, slots=True)
class BalancingPauseState:
    """A charge load balancing holds back, as the status says it: when it is tried again (`None`: as soon as there
    is room, with no time to name) and why there is no room (`LIMIT_CAUSE_*`)."""

    retry_at: datetime | None
    cause: str

@dataclass(frozen=True, slots=True)
class ImportTargetStatus:
    """What the site's import target does to one charger now (`SiteCapacityController.import_target_status`): the
    target and the hour's mean so far (kW); the amps it holds the charger to (`None`: not held); the end of the hour
    it is paused to (`None`: not paused by it); the departure it is set aside for (`None`: not); and whether the
    house alone ends the hour above the target."""

    target_kw: float
    #: The import target as set; below `target_kw` where the month's free level lifts it this hour.
    set_kw: float
    hour_kw: float
    held_a: float | None
    paused_until: datetime | None
    released_for: str | None
    house_over: bool
    #: Whether the plan's own choice set it aside (`released_for` then says until when), not a person's press.
    released_automatically: bool = False
    #: The departure the charge will miss under the target, and by how much (`TargetRisk`), else `None`.
    at_risk: TargetRisk | None = None
    #: What a release would mean, for the card's confirmation: until when it would last (the plan's departure ahead,
    #: `None`: until the car is unplugged), and the hour's import it may reach (kW, whole: the house's typical load and
    #: the charge's full power at its setting; `None` when not known).
    release_until: str | None = None
    release_peak_kw: float | None = None

@dataclass(frozen=True, slots=True)
class TargetRisk:
    """A plan's departure the import target makes it miss (`SiteCapacityController._hold_to_import_target`): the
    departure (ISO), the energy (kWh) the held power leaves short of it, and the target."""

    departure: str
    missing_kwh: float
    target_kw: float
    #: The plan's `if_not_ready`: `ask` is told and offered "Release the import target for this charge", `hold` only said, `release` set aside.
    choice: str = IF_NOT_READY_ASK
    #: The import target as set, below `target_kw` where the month's peak lifts the running hour (`None`: the same).
    set_kw: float | None = None
    #: What the plan still needs by the departure (kWh), of which `missing_kwh` does not fit (`None`: not known).
    need_kwh: float | None = None
    #: The earliest whole hour after the departure (ISO) by which it all fits under the same ceiling within the prices
    #: held (`import_target.later_departure`), `None` where none does: what "Later departure" moves it to.
    later_departure: str | None = None

class SiteControllerClosed(Exception):
    """The controller was shut down (its entry unloaded or reloading): it accepts no transition."""

@dataclass(frozen=True, slots=True)
class ChargerRestoreReport:
    """One member charger's part of an off transition."""

    charger_entry_id: str
    restore: CurrentRestore

@dataclass(frozen=True, slots=True)
class RestoreReport:
    """What disabling active control did about currents balancing may have lowered.

    `outcome` is `failed` if any charger's restore failed, else `restored` if any was written and
    confirmed, else `not_needed`. Never `restored` while a charger is still unrestored.
    """

    outcome: str
    chargers: tuple[ChargerRestoreReport, ...]

@dataclass(frozen=True, slots=True)
class SiteEvaluation:
    """What the site's sensors read besides `result`, computed once per evaluation in `_recompute`.

    Building these (the capability snapshot re-reads every measurement and charger; the measured
    currents and the grid power read states) per entity and per state write made a sensor update
    slow, so the entities read this and never recompute.
    """

    capability: SiteCapabilitySnapshot
    charger_measured_current: Mapping[str, DirectPhaseMeasurement | None]
    grid_power: dict[str, Any]

ChargerRouteKind = Literal[
    "held",
    "switch_only",
    "battery_probe",
    "step_to_minimum",
    "resume_direction_unknown",
    "resume_or_probe_unusable",
    "no_proposal",
    "magnitude_lowering",
    "magnitude_raise",
    "regulate",
]

@dataclass(frozen=True, slots=True)
class ChargerRoute:
    """Which path one charger's step takes (`SiteCapacityController._charger_route`), decided before anything is
    awaited; `regulate` is the regulator's own current, decided by `_regulation_start` and `_decide_regulated_step`.
    `detail`/`detail_phase` name a hold, `probe` the running battery probe, `lost` how the measurement is lost."""

    kind: ChargerRouteKind
    detail: str | None = None
    detail_phase: PhaseName | None = None
    probe: Any = None
    lost: ApplyabilityFailure | None = None

@dataclass(frozen=True, slots=True)
class RegulationStart:
    """A regulated step as it stands before the resume and the battery probe are awaited
    (`SiteCapacityController._regulation_start`): the decision with an overload's proposal capped at what was
    written, what is taken to be on the charger (`previous_setpoint`), what was written (`written_a`), and whether a
    lowering is due."""

    decision: RegulatorDecision
    proposed: float
    damper: RegulatorDamper
    previous_setpoint: float | None
    written_a: float | None
    overload: bool
    lowering_due: bool

RegulatedStepKind = Literal["held", "must_lower", "write", "stopped"]

@dataclass(frozen=True, slots=True)
class RegulatedStep:
    """What a regulated step does (`SiteCapacityController._decide_regulated_step`), carried out by
    `_async_take_regulated_step`: a hold (logged, with what was written given back to the damper first when
    `restore_written_a` is set and differs), a must-lower to `target_a`, a write of `setpoint` under `damping`, or
    nothing because active control was turned off or the site closed (`stopped`)."""

    kind: RegulatedStepKind
    decision: RegulatorDecision
    yield_verdict: YieldVerdict | None = None
    detail: str | None = None
    restore_written_a: float | None = None
    target_a: float | None = None
    damping: DampingDecision | None = None
    setpoint: int | float | None = None
    site_read_at: float | None = None
    phases_read_at: Mapping[PhaseName, float | None] | None = None
