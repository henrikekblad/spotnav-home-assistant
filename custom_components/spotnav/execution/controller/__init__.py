"""Persistent charging schedule and charger control.

* `ChargingController` owns one charger: its plan, the timers that follow it, and every command
  sent to the charger.
* `_lock` serializes every public entry point (install, start, stop, follow, restore, window
  callbacks); `*_locked` methods assume it is held and must never re-acquire it. `_assign_lock` is
  taken inside it, for the whole read-modify-write of `AssignedCurrent`, so no two writers interleave.
* A plan is validated, persisted, then adopted in memory and armed, in that order; a failure at any
  step restores the previous state.
* A window boundary only starts or stops charging. It never extends or moves a window, and a
  target-state-of-charge stop is terminal for the plan.

The package's parts: the class with its state and the read-only views of the core's session (`core.py`), and its
mixins, each on that one state: the restore and the shutdown (`lifecycle.py`), the record (`record.py`), what it
reads of the charger (`readings.py`), the watch of the charger's reports (`observation.py`), the car's connection
(`connection.py`), the car ending a charge (`car_ended.py`), the car refusing the offered current
(`car_refusal.py`), the plan's install (`install.py`) and windows (`windows.py`), the gate and the holds
(`holds.py`), the start (`start.py`), the stop (`stop.py`), the charging current (`current.py`), load balancing's
side (`balancing.py`), phase switching (`phases.py`), the sun's part (`solar.py`), what is decided again later
(`retries.py`), the target (`target.py`), the top-off (`topping_off.py`), the core runner's feed (`core_feed.py`)
and what only the diagnostics read (`diagnostics.py`). Beside them: the constants (`const.py`), the plan
(`plan_record.py`), the validated readings (`values.py`), the record's shapes (`records.py`) and the answers
(`results.py`). This module names them all, so every import of `execution.controller` keeps working.
"""

from __future__ import annotations

import logging

from ..chargers.base import ASSIGN_UNCONFIRMED, IN_EFFECT_OUTCOMES
from ...core.ownership import PERSON_HOLD_MAX_STOPS, PERSON_HOLD_STOP_GAP_S, PERSON_HOLD_WINDOW_S
from .const import (
    ABSOLUTE_MAX_AMPS,
    ABSOLUTE_MIN_AMPS,
    ASSUMED_CURRENT_A,
    AUTOMATIC_BALANCING_RESUME,
    AUTOMATIC_PERSON_RESUME,
    AUTOMATIC_START,
    AUTOMATIC_STOP,
    CAR_PLUG_REFRESH_TICKS,
    CONNECTION_PLUGGED_IN,
    CONNECTION_UNPLUGGED,
    CURRENT_RANGE_DEFAULT_MAX_A,
    CURRENT_RANGE_MIN_A,
    CURRENT_RANGE_SOURCE_CURRENT_LIMIT,
    CURRENT_RANGE_SOURCE_DEFAULT,
    CURRENT_RANGE_SOURCE_SESSION_LIMIT,
    CURRENT_RANGE_SOURCE_STATION_MAXIMUM,
    EXECUTION_RESCHEDULE_FAILED,
    EXECUTION_ROLLBACK_FAILED,
    EXECUTION_STOP_HELD_AT_FLOOR,
    EXECUTION_STOP_NOT_EXECUTED,
    EXECUTION_STORAGE_FAILED,
    FINISHED_AFTER_STOP_S,
    HYBRID_LOG_TOKEN,
    OWED_CHECK_S,
    OWED_GIVE_UP_S,
    OWED_OUTAGE_GAP_S,
    OWNERSHIP_KEYS,
    PHASE_SAMPLE_INTERVAL,
    PLAN_WATCH_INTERVAL,
    RATE_LIMITED_STOP_STORE_KEY,
    REGULATED_FLOORED,
    REGULATED_HELD,
    REGULATED_SHUT_DOWN,
    REGULATED_STOPPED,
    REGULATED_STOPPING,
    REGULATED_WROTE,
    RESTORE_FAILED,
    RESTORE_NOT_NEEDED,
    RESTORE_NO_AUTHORITATIVE_CURRENT,
    RESTORE_RESTORED,
    SESSION_ORDER_KEY,
    SESSION_SAVE_DELAY_S,
    SESSION_STORE_KEY,
    START_CAUSE_TTL_S,
    START_RETRY_AFTER_S,
    STOP_ACK_S,
    STOP_CHECK_S,
    STOP_CHECK_TRIES,
    STOP_NOT_DONE_CODES,
    STOP_RETRY_S,
    STOP_SETTLE_S,
    STORE_VERSION,
    SWITCHED_CURRENT_STORE_KEY,
    TOP_OFF_DEADLINE,
    TOP_OFF_FULL,
    TOP_OFF_OFF,
    TOP_OFF_UNPLUGGED,
    UNHELD_CHECK_S,
    UNHELD_CHECK_TRIES,
    _AMPERE_UNITS,
    _CORE_OWNER_ORIGIN,
)
from .plan_record import ChargingPlan, _is_auto_identity, _parse_datetime, stored_plan
from .records import (
    _carries_ownership_keys,
    _earlier_keys_newer,
    _ended_record,
    _record_view,
    _report_kind,
    async_remove_controller_store,
    store_key,
)
from .results import AutomaticGate, ChargingExecutionError, CurrentRestore, RegulatedWrite, ResolvedCurrent
from .values import (
    _charger_maximum_from_state,
    _optional_percent,
    _safe_float,
    _stored_ocpp_target,
    _validate_current_limit_state,
    _validate_stored_amps,
    charger_current_range,
    current_range_dict,
    ocpp_target_of,
    power_range,
    power_start_retry_sleep,
)
from .core import ChargingController

_LOGGER = logging.getLogger(__name__)


_LOGGER = logging.getLogger(__name__)

__all__ = [
    "ABSOLUTE_MAX_AMPS",
    "ABSOLUTE_MIN_AMPS",
    "ASSIGN_UNCONFIRMED",
    "ASSUMED_CURRENT_A",
    "AUTOMATIC_BALANCING_RESUME",
    "AUTOMATIC_PERSON_RESUME",
    "AUTOMATIC_START",
    "AUTOMATIC_STOP",
    "AutomaticGate",
    "CAR_PLUG_REFRESH_TICKS",
    "CONNECTION_PLUGGED_IN",
    "CONNECTION_UNPLUGGED",
    "CURRENT_RANGE_DEFAULT_MAX_A",
    "CURRENT_RANGE_MIN_A",
    "CURRENT_RANGE_SOURCE_CURRENT_LIMIT",
    "CURRENT_RANGE_SOURCE_DEFAULT",
    "CURRENT_RANGE_SOURCE_SESSION_LIMIT",
    "CURRENT_RANGE_SOURCE_STATION_MAXIMUM",
    "ChargingController",
    "ChargingExecutionError",
    "ChargingPlan",
    "CurrentRestore",
    "EXECUTION_RESCHEDULE_FAILED",
    "EXECUTION_ROLLBACK_FAILED",
    "EXECUTION_STOP_HELD_AT_FLOOR",
    "EXECUTION_STOP_NOT_EXECUTED",
    "EXECUTION_STORAGE_FAILED",
    "FINISHED_AFTER_STOP_S",
    "HYBRID_LOG_TOKEN",
    "IN_EFFECT_OUTCOMES",
    "OWED_CHECK_S",
    "OWED_GIVE_UP_S",
    "OWED_OUTAGE_GAP_S",
    "OWNERSHIP_KEYS",
    "PERSON_HOLD_MAX_STOPS",
    "PERSON_HOLD_STOP_GAP_S",
    "PERSON_HOLD_WINDOW_S",
    "PHASE_SAMPLE_INTERVAL",
    "PLAN_WATCH_INTERVAL",
    "RATE_LIMITED_STOP_STORE_KEY",
    "REGULATED_FLOORED",
    "REGULATED_HELD",
    "REGULATED_SHUT_DOWN",
    "REGULATED_STOPPED",
    "REGULATED_STOPPING",
    "REGULATED_WROTE",
    "RESTORE_FAILED",
    "RESTORE_NOT_NEEDED",
    "RESTORE_NO_AUTHORITATIVE_CURRENT",
    "RESTORE_RESTORED",
    "RegulatedWrite",
    "ResolvedCurrent",
    "SESSION_ORDER_KEY",
    "SESSION_SAVE_DELAY_S",
    "SESSION_STORE_KEY",
    "START_CAUSE_TTL_S",
    "START_RETRY_AFTER_S",
    "STOP_ACK_S",
    "STOP_CHECK_S",
    "STOP_CHECK_TRIES",
    "STOP_NOT_DONE_CODES",
    "STOP_RETRY_S",
    "STOP_SETTLE_S",
    "STORE_VERSION",
    "SWITCHED_CURRENT_STORE_KEY",
    "TOP_OFF_DEADLINE",
    "TOP_OFF_FULL",
    "TOP_OFF_OFF",
    "TOP_OFF_UNPLUGGED",
    "UNHELD_CHECK_S",
    "UNHELD_CHECK_TRIES",
    "_AMPERE_UNITS",
    "_CORE_OWNER_ORIGIN",
    "_LOGGER",
    "_carries_ownership_keys",
    "_charger_maximum_from_state",
    "_earlier_keys_newer",
    "_ended_record",
    "_is_auto_identity",
    "_optional_percent",
    "_parse_datetime",
    "_record_view",
    "_report_kind",
    "_safe_float",
    "_stored_ocpp_target",
    "_validate_current_limit_state",
    "_validate_stored_amps",
    "async_remove_controller_store",
    "charger_current_range",
    "current_range_dict",
    "ocpp_target_of",
    "power_range",
    "power_start_retry_sleep",
    "store_key",
    "stored_plan",
]


# Loaded with this module, so the person hold's first import is never a disk read on the event loop (it imports this
# module, hence here at the end rather than at the top; `__init__` takes the class from it).
from .. import person_hold as _person_hold  # noqa: E402,F401
