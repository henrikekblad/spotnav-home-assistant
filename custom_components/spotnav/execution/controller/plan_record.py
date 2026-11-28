"""The charging plan as SpotNav sends it, and the strict reader of one stored."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from ...const import MAX_SCHEDULE_PERIODS
from .const import ABSOLUTE_MAX_AMPS, ABSOLUTE_MIN_AMPS


@dataclass(slots=True)
class ChargingPlan:
    """A charging period received from SpotNav."""

    start: str
    end: str
    amps: int
    phases: int = 3
    power_kw: float | None = None
    energy_kwh: float | None = None
    price_area: str | None = None
    unpriced: bool = False
    periods: list[dict[str, str]] | None = None
    # The target state of charge this charge must stop at, and which vehicle to read it
    # from. Both optional; absent means "no target": the charge ends with its window.
    target_soc_percent: float | None = None
    vehicle_id: str | None = None
    # A manual amount at least the room left in the battery: the car ends the charge when it is full,
    # so neither the delivered energy nor an estimate ends it first.
    to_vehicle_limit: bool = False
    # The departure this plan is for (an ISO instant), when it has one: a top-off past the last window
    # never runs beyond it (`top_off.py`).
    departure: str | None = None
    # What Auto built this plan from: identity, settings revision and price identity.
    # Internal metadata, never read out of a payload.
    auto_identity: str | None = None
    auto_settings_revision: int | None = None
    auto_price_identity: str | None = None

    @property
    def auto_owned(self) -> bool:
        """Whether Auto built this plan, from the identity it stamped on it."""
        return bool(self.auto_identity)

    @property
    def start_time(self) -> datetime:
        return _parse_datetime(self.start)

    @property
    def end_time(self) -> datetime:
        return _parse_datetime(self.end)

    @property
    def windows(self) -> list[tuple[datetime, datetime]]:
        if not self.periods:
            return [(self.start_time, self.end_time)]
        return [(_parse_datetime(item["start"]), _parse_datetime(item["end"])) for item in self.periods]


def _is_auto_identity(value: Any) -> bool:
    """A lowercase 32-hex application identity, exactly as this release writes it."""
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(character in "0123456789abcdef" for character in value)
    )


def _number_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool))


def _text_or_none(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _fields_typed(plan: ChargingPlan) -> bool:
    """Whether every field of a stored plan has the type this release writes: instants as text, each period a
    mapping of a text start and end, numbers as numbers (never a bool), flags as bools. A field of another type
    would raise out of the restore (`KeyError`, `TypeError`) or fail later in a comparison."""
    if not isinstance(plan.start, str) or not isinstance(plan.end, str):
        return False
    if plan.periods is not None:
        if not isinstance(plan.periods, list):
            return False
        for item in plan.periods:
            if not isinstance(item, dict) or not isinstance(item.get("start"), str) or not isinstance(
                item.get("end"), str
            ):
                return False
    return (
        _number_or_none(plan.target_soc_percent)
        and _number_or_none(plan.energy_kwh)
        and _number_or_none(plan.power_kw)
        and _text_or_none(plan.vehicle_id)
        and _text_or_none(plan.departure)
        and _text_or_none(plan.price_area)
        and isinstance(plan.unpriced, bool)
        and isinstance(plan.to_vehicle_limit, bool)
    )


def stored_plan(raw: Any) -> ChargingPlan | None:
    """A stored plan record as a plan, or `None` when it may not be trusted as one.

    Stored JSON is untrusted and the record carries ownership, so the policy is strict: a record whose
    metadata is partial, contradictory, unknown or mistyped is discarded, not repaired, because wrongly
    adopting one makes Auto defend a schedule it does not own. Shape and safety are checked too (ordered
    periods, each ending after it starts, timezone-aware instants, a whole-number current within
    bounds), so an invalid record never reaches timer arming. An expired plan is accepted: it is
    history, reported as `complete`.
    """
    if not isinstance(raw, dict):
        return None
    identity = raw.get("auto_identity")
    revision = raw.get("auto_settings_revision")
    price_identity = raw.get("auto_price_identity")
    if not _is_auto_identity(identity):
        return None
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        return None
    if not isinstance(price_identity, str) or not price_identity or len(price_identity) > 512:
        return None
    try:
        plan = ChargingPlan(**raw)
    except TypeError:
        # Unknown keys: a shape this release did not write.
        return None
    if not _fields_typed(plan):
        return None
    try:
        windows = plan.windows
    except ValueError:
        return None
    if not windows or len(windows) > MAX_SCHEDULE_PERIODS:
        return None
    previous_end: datetime | None = None
    for start, end in windows:
        if end <= start:
            return None
        if previous_end is not None and start < previous_end:
            return None
        previous_end = end
    if isinstance(plan.amps, bool) or not isinstance(plan.amps, int):
        return None
    if not ABSOLUTE_MIN_AMPS <= plan.amps <= ABSOLUTE_MAX_AMPS:
        return None
    if plan.phases not in (1, 3):
        return None
    return plan


def _parse_datetime(value: str) -> datetime:
    parsed = dt_util.parse_datetime(value)
    if parsed is None or parsed.tzinfo is None:
        raise ValueError("Timestamp must include a time zone")
    return parsed
