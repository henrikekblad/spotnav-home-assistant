"""Home Assistant-facing site-capacity controller.

Reads the configured measurement entities and each associated charger's commanded state, normalizes
them through `site/site_capacity.py` and exposes the result to entities. The only write path is
`_async_apply_active_control`, which runs only when both `ACTIVE_CONTROL_READY` and this site's
`CONF_ACTIVE_CONTROL_ENABLED` option are set, and re-checks live measurements before each write.
With the option unset (the default) no charger service is ever called.
"""

from __future__ import annotations

import logging


from .const import (
    _DEMAND_ZONE_TTL_S, _DIRECTION_HISTORY_LENGTH, _WRITES_KEPT, ACKNOWLEDGED_TAKES_WHAT_FITS, BATTERY_RISE_WINDOW_S,
    CALCULATION_REUSE_S, DECISION_LOG_LENGTH, DETAIL_HELD_BATTERY_AT_LIMIT, DETAIL_HELD_METER_TOO_SLOW,
    DIRECTION_UNKNOWN_REASONS, ENABLE_ALREADY, ENABLE_ENABLED, ENABLE_UNAVAILABLE, ERROR_NO_DEPARTURE,
    ERROR_NO_IMPORT_TARGET, ERROR_NO_LATER_DEPARTURE, ERROR_STALE_DEPARTURE, IMPORT_TARGET_REASONS,
    LIMIT_AT_FUSE_MARGIN_A, LIMIT_BATTERY_CHARGING_W, LIMIT_CAUSE_BATTERY_SHARES_FUSE, LIMIT_CAUSE_HOUSE_CONSUMPTION,
    LIMIT_CAUSE_IMPORT_TARGET, LIMIT_CAUSE_MEASUREMENT_LOST, MEASUREMENT_LOST_ABOVE_MINIMUM_A, PLAN_LEVEL_HOURS,
    RAISE_CREDIT_LOWERING_SETTLE_S, RAISE_CREDIT_STEP_TOLERANCE_A, REASON_CHARGER_MEASUREMENT_UNUSABLE,
    REASON_HELD_STILL_NO_RAISE, REASON_IMPORT_TARGET_HELD, REASON_IMPORT_TARGET_PAUSED, REASON_MAGNITUDE_LOWERING,
    REASON_MAGNITUDE_RAISE, RELEASE_END_CHARGE_ENDED, RELEASE_END_DEPARTURE_CHANGED, RELEASE_END_DEPARTURE_PASSED,
    RELEASE_END_NOON, RELEASE_END_TARGET_REMOVED, RELEASE_END_UNPLUGGED, RELEASE_SOURCE_PLAN, RELEASED_UNTIL_UNPLUG,
    RELEASED_UNTIL_UNPLUG_LATEST_HOUR, RELEASED_UNTIL_UNPLUG_LEAST, RESTORE_CHARGER_NOT_LOADED,
    RESTORE_MEMBERSHIP_CONFLICT, RESUME_BACKOFF_S, RESUME_LIMIT, RESUME_WINDOW_S, RETIRE_TIMEOUT_S, SHUTDOWNS_KEY,
    START_CREDIT_RAISE_TOLERANCE_A, START_CREDIT_S, START_RESERVATION_S, SWITCH_EDGE_COMMAND_S,
    SWITCHED_FALLBACK_MAXIMUM_A, TARGET_HOUSE_HOURS, TARGET_INERT_EXPORTING, TARGET_INERT_NOT_JUDGED,
    TARGET_NOT_APPLIED_BATTERY_UNKNOWN, TARGET_NOT_APPLIED_ERROR, TARGET_NOT_APPLIED_LOAD_BALANCING_OFF,
    TARGET_NOT_APPLIED_OUTSIDE_LEVEL, TARGET_ROW_ACTIONS, TARGET_STATE_APPLIED, TARGET_STATE_OFF,
)
from .state import (
    BalancingPauseState, ChargerRestoreReport, ChargerRoute, ChargerRouteKind, ImportTargetStatus, RaiseCredit,
    RegulatedStep, RegulatedStepKind, RegulationStart, RestoreReport, SiteControllerClosed, SiteEvaluation, StartCredit,
    TargetRisk,
)
from .helpers import (
    _aware_instant, _current_write_lock, _held_still_on, _home_zone, _log_membership_conflicts,
    _log_regulator_decisions, _log_replan_failure, _log_transitions, _must_lower, _phase_count, _plugged_in_for_resume,
    _shutdowns, _source_entity_ids, _unplug_release_since, async_release_held_charges, async_wait_for_shutdown,
    charge_still_wanted, regulated_setpoint, unplug_release_latest, unplug_release_value,
)
from .core import SiteCapacityController


_LOGGER = logging.getLogger(__name__)


#: Every name the controller defined when it was one module: imported from the package itself, wherever it lives.
__all__ = [
    "ACKNOWLEDGED_TAKES_WHAT_FITS",
    "async_release_held_charges",
    "async_wait_for_shutdown",
    "_aware_instant",
    "BalancingPauseState",
    "BATTERY_RISE_WINDOW_S",
    "CALCULATION_REUSE_S",
    "charge_still_wanted",
    "ChargerRestoreReport",
    "ChargerRoute",
    "ChargerRouteKind",
    "_current_write_lock",
    "DECISION_LOG_LENGTH",
    "_DEMAND_ZONE_TTL_S",
    "DETAIL_HELD_BATTERY_AT_LIMIT",
    "DETAIL_HELD_METER_TOO_SLOW",
    "_DIRECTION_HISTORY_LENGTH",
    "DIRECTION_UNKNOWN_REASONS",
    "ENABLE_ALREADY",
    "ENABLE_ENABLED",
    "ENABLE_UNAVAILABLE",
    "ERROR_NO_DEPARTURE",
    "ERROR_NO_IMPORT_TARGET",
    "ERROR_NO_LATER_DEPARTURE",
    "ERROR_STALE_DEPARTURE",
    "_held_still_on",
    "_home_zone",
    "IMPORT_TARGET_REASONS",
    "ImportTargetStatus",
    "LIMIT_AT_FUSE_MARGIN_A",
    "LIMIT_BATTERY_CHARGING_W",
    "LIMIT_CAUSE_BATTERY_SHARES_FUSE",
    "LIMIT_CAUSE_HOUSE_CONSUMPTION",
    "LIMIT_CAUSE_IMPORT_TARGET",
    "LIMIT_CAUSE_MEASUREMENT_LOST",
    "_log_membership_conflicts",
    "_log_regulator_decisions",
    "_log_replan_failure",
    "_log_transitions",
    "_LOGGER",
    "MEASUREMENT_LOST_ABOVE_MINIMUM_A",
    "_must_lower",
    "_phase_count",
    "PLAN_LEVEL_HOURS",
    "_plugged_in_for_resume",
    "RAISE_CREDIT_LOWERING_SETTLE_S",
    "RAISE_CREDIT_STEP_TOLERANCE_A",
    "RaiseCredit",
    "REASON_CHARGER_MEASUREMENT_UNUSABLE",
    "REASON_HELD_STILL_NO_RAISE",
    "REASON_IMPORT_TARGET_HELD",
    "REASON_IMPORT_TARGET_PAUSED",
    "REASON_MAGNITUDE_LOWERING",
    "REASON_MAGNITUDE_RAISE",
    "regulated_setpoint",
    "RegulatedStep",
    "RegulatedStepKind",
    "RegulationStart",
    "RELEASE_END_CHARGE_ENDED",
    "RELEASE_END_DEPARTURE_CHANGED",
    "RELEASE_END_DEPARTURE_PASSED",
    "RELEASE_END_NOON",
    "RELEASE_END_TARGET_REMOVED",
    "RELEASE_END_UNPLUGGED",
    "RELEASE_SOURCE_PLAN",
    "RELEASED_UNTIL_UNPLUG",
    "RELEASED_UNTIL_UNPLUG_LATEST_HOUR",
    "RELEASED_UNTIL_UNPLUG_LEAST",
    "RESTORE_CHARGER_NOT_LOADED",
    "RESTORE_MEMBERSHIP_CONFLICT",
    "RestoreReport",
    "RESUME_BACKOFF_S",
    "RESUME_LIMIT",
    "RESUME_WINDOW_S",
    "RETIRE_TIMEOUT_S",
    "_shutdowns",
    "SHUTDOWNS_KEY",
    "SiteCapacityController",
    "SiteControllerClosed",
    "SiteEvaluation",
    "_source_entity_ids",
    "START_CREDIT_RAISE_TOLERANCE_A",
    "START_CREDIT_S",
    "START_RESERVATION_S",
    "StartCredit",
    "SWITCH_EDGE_COMMAND_S",
    "SWITCHED_FALLBACK_MAXIMUM_A",
    "TARGET_HOUSE_HOURS",
    "TARGET_INERT_EXPORTING",
    "TARGET_INERT_NOT_JUDGED",
    "TARGET_NOT_APPLIED_BATTERY_UNKNOWN",
    "TARGET_NOT_APPLIED_ERROR",
    "TARGET_NOT_APPLIED_LOAD_BALANCING_OFF",
    "TARGET_NOT_APPLIED_OUTSIDE_LEVEL",
    "TARGET_ROW_ACTIONS",
    "TARGET_STATE_APPLIED",
    "TARGET_STATE_OFF",
    "TargetRisk",
    "unplug_release_latest",
    "_unplug_release_since",
    "unplug_release_value",
    "_WRITES_KEPT",
]


# Loaded with this module, so the hold's first import is never a disk read on the event loop (it imports this module,
# hence here at the end rather than at the top; `__init__` takes the class from it).
from .. import import_target_hold as _import_target_hold  # noqa: E402,F401
# Loaded with this module too, for the same reason (the battery probe's runner).
from .. import battery_probe_runner as _battery_probe_runner  # noqa: E402,F401
