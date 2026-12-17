"""The charging controller's constants: its store's keys, its timings and the codes its answers name."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

# Defined beside the integration's other constants, so the planning reads them without loading the controller.
from ..charger_outcomes import ASSIGN_RATE_LIMITED, ASSIGN_READ_FAILED, ASSIGN_TARGET_UNAVAILABLE, ASSIGN_WRITE_FAILED
from ...const import (  # noqa: F401 - the controller's own names for them
    CURRENT_RANGE_DEFAULT_MAX_A,
    CURRENT_RANGE_MIN_A,
    CURRENT_RANGE_SOURCE_CURRENT_LIMIT,
    CURRENT_RANGE_SOURCE_DEFAULT,
    CURRENT_RANGE_SOURCE_SESSION_LIMIT,
    CURRENT_RANGE_SOURCE_STATION_MAXIMUM,
)


#: The charger record's key for the last `safety_stop: rate_limited` (`ChargingController.rate_limited_stop_at`).
RATE_LIMITED_STOP_STORE_KEY = "rate_limited_stop_at"

#: The charger record's key for load balancing's stop for an overload that no start has followed yet
#: (`ChargingController._overload_stopped`): `True`, and written only while it holds.
OVERLOAD_STOPPED_STORE_KEY = "overload_stopped"

#: How often a charge is looked at for the phases it uses.
PHASE_SAMPLE_INTERVAL = timedelta(seconds=30)
#: How often the plan's charge is looked at for the car ending it by itself (`PlanChargeWatch`).
PLAN_WATCH_INTERVAL = timedelta(seconds=30)
#: The car's plug sensor standing in is found again every this many plan watches (five minutes).
CAR_PLUG_REFRESH_TICKS: Final = 10
STORE_VERSION = 1
#: The store key of the core's own session record (`ChargeSession.to_store`), the truth a restart reads.
SESSION_STORE_KEY = "charge_session"
#: A change of the core's session that no other save carried is saved by the first decision at least this
#: long after it (or at shutdown), once: never at every report. No timer of its own: a restart's timers are not moved.
#: A change of the owner or the person intent is not debounced: it is saved at once (`_persist_session`).
SESSION_SAVE_DELAY_S = 30.0
#: The store key an earlier build wrote beside its record: which was newer, the record or the ownership keys, as two
#: marks on one counter (`session`, `keys`). No longer written. Read once only, as a migration: an earlier build's
#: marks saying its keys were written after its record make the restart read the keys, as that build would have.
SESSION_ORDER_KEY = "charge_session_order"
#: The ownership keys a 2.x release kept beside the core's record (derived from it, for a rollback to the release before
#: the core). No longer written: read once, to migrate into the core's record (`core.migration.migrate_from_keys`), and a
#: record that still carries any of them is saved again at once without them (`_restore_locked`). `top_off_until` is
#: not one of them: the top-off's deadline is the controller's own state, saved and read as before.
OWNERSHIP_KEYS = (
    "plan_charge",
    "charge_origin",
    "car_ended_at",
    "car_ended_soc",
    "car_ended_vehicle",
    "car_ended_wait",
    "balancing_pause",
    "hold",
)

#: How long an accepted Start counts as the cause of the charge that follows it (the charge session record).
START_CAUSE_TTL_S = 300.0

# Token for hybrid window-end handoff logs (see `_async_end_callback`).
HYBRID_LOG_TOKEN = "HYBRID"

#: What a connection handler is told (`set_connection_handler`): a vehicle was plugged in, or unplugged.
CONNECTION_PLUGGED_IN = "plugged_in"
CONNECTION_UNPLUGGED = "unplugged"

# Stable codes an installation failure is reported with; the message beside each is for the log.
EXECUTION_STORAGE_FAILED = "storage_failed"
EXECUTION_RESCHEDULE_FAILED = "reschedule_failed"
EXECUTION_ROLLBACK_FAILED = "rollback_failed"
#: A stop the charger's control did not execute (it was unavailable): nothing of the charge is forgotten.
EXECUTION_STOP_NOT_EXECUTED = "stop_not_executed"
#: A stop the charger answered by holding the charge at its 6 A floor instead of pausing it (a Peblar out of the
#: pauses its relays allow): the charge runs on, so, as for one not executed, nothing of it is forgotten.
EXECUTION_STOP_HELD_AT_FLOOR = "stop_held_at_floor"
#: The codes of a stop that did not end the charge.
STOP_NOT_DONE_CODES: Final = frozenset({EXECUTION_STOP_NOT_EXECUTED, EXECUTION_STOP_HELD_AT_FLOOR})


#: What an automatic decision is about to do, as the execution boundary's gate is asked
#: (`AutomaticGate`): start a charge (a window, a plug-in, the claim of a charge as the plan's), stop one
#: (a window's end, the hold, a stray charge, a top-off, a target), or resume one load balancing paused.
AUTOMATIC_START: Final = "start"
AUTOMATIC_STOP: Final = "stop"
AUTOMATIC_BALANCING_RESUME: Final = "balancing_resume"
#: Load balancing resuming a charge a person started (a Start under any pause): theirs, so it goes on as
#: a manual Start's does, unless a person's Stop holds the charger off.
AUTOMATIC_PERSON_RESUME: Final = "person_resume"

#: How long (seconds) after an automatic stop the charger's control did not execute, while the charger is
#: seen charging, the decision is taken again (besides the next report of the charger's state).
STOP_RETRY_S: Final = 30.0
#: How long (seconds) after a stop ended a boost of the charger's own (`_stop_locked`) the charger's status may still
#: read the boost: it reports about once a minute. A stop decided again meanwhile does not end the boost again.
BOOST_STOP_SETTLE_S: Final = 120.0
#: A command an automatic decision made while the charger's integration had not loaded its entities or services
#: (right after a restart, before an OCPP charge point is there) is neither sent nor done: it is owed, the charger
#: is looked at every `OWED_CHECK_S`, and once it is ready the decision is taken again on what holds then (never
#: the stale command replayed). Given up on, logged once, after `OWED_GIVE_UP_S`; an owed start of a window that is
#: still open is not given up until the window ends.
OWED_CHECK_S: Final = 5.0
OWED_GIVE_UP_S: Final = 900.0
#: One outage of a charger is logged once: a wait (`_owe`) that begins within this many seconds of the last one's end
#: is the same outage (an OCPP link that drops every few minutes), logged at debug level only.
OWED_OUTAGE_GAP_S: Final = 1800.0
#: A command owed because the charger's integration has not loaded (not one that is offline) is told at info level:
#: right after a restart it loads within seconds. Still not ready this many seconds later, it is warned of once.
OWED_NOT_LOADED_WARN_S: Final = 120.0
#: A charger offline (its entities unavailable) when a command is owed within this many seconds of the controller's
#: start (a start of Home Assistant, or a reload) is told at info level too: an OCPP charger (Charge Amps HALO)
#: reconnects about a minute after Home Assistant starts. Still not ready `OWED_NOT_LOADED_WARN_S` later, it is
#: warned of once. Offline later in a run, it is a warning at once.
OWED_START_GRACE_S: Final = 120.0
#: A window's start (its timer, a re-arm, a plug-in, an owed start settled) that leaves the charger not charging is
#: decided again this many seconds after it, at most once each: a cloud error, a start the charger accepted and did
#: not act on (Easee's `awaiting_start`). Never while the charger's own scheduler holds the charge, while its enable
#: switch is off, once it says the car finished, or while its charge control is already on (no stop-and-start kick).
START_RETRY_AFTER_S: Final = (90.0, 300.0, 600.0)
#: A charge load balancing paused in an open window of the plan is looked at again this long after the pause
#: (`_async_unheld_check_callback`): off by that pause, with no pause on record for the regulator to resume and nothing
#: else holding it, the window's start is decided again (its retries, `START_RETRY_AFTER_S`), at most once per window.
#: While a command of ours is still on its way it is looked at again, at most `UNHELD_CHECK_TRIES` times; a charger
#: still reading on is looked at once more. Never after a safety stop: the core holds a plan's charge it stopped back
#: for the regulator's resume (its gap, margin, dwell and resume limit), so a fuse that keeps needing the stop never
#: cycles the charger.
UNHELD_CHECK_S: Final = 90.0
UNHELD_CHECK_TRIES: Final = 3
# The stops under a person's Stop (`PERSON_HOLD_STOP_GAP_S`, `PERSON_HOLD_MAX_STOPS`, `PERSON_HOLD_WINDOW_S`) are
# defined once, in `core/ownership.py`, and imported above: the controller's person hold (`person_hold.py`) times and
# logs what the core enforces.

# Absolute safety bounds for any current treated as valid, independent of a current-limit entity's
# own min/max (which may narrow but never widen them).
ABSOLUTE_MIN_AMPS = 1
ABSOLUTE_MAX_AMPS = 80

# The stored record's key for a switched charger's learned current (`SwitchedCurrent.to_store`).
SWITCHED_CURRENT_STORE_KEY = "switched_current"

# Unit strings accepted for a current-limit entity. A missing or unknown unit is never
# assumed to be amperes (same rule as `site_capacity.classify_current`).
_AMPERE_UNITS = ("a", "amp", "amps", "ampere", "amperes")

#: How long a charge still running after a stop of ours is taken as that stop on its way, not as a charge
#: the charger began by itself (`ChargingController.self_started_charge`).
STOP_ACK_S: Final = 120.0
#: How long a stop sent is taken as the one on its way for any other off decision (`_stop_settling`): another path
#: deciding the same (a re-arm right after the last window's end, the regulator's next pass) sends nothing more, as
#: a charger that has ended the transaction rejects a second stop. Shorter than the retry of a stop that did not go
#: out (`STOP_RETRY_S`) and the person's hold's gap (`PERSON_HOLD_STOP_GAP_S`), so neither changes.
STOP_SETTLE_S: Final = 15.0
#: How long load balancing's safety stop is taken as the one on its way for its next safety stops
#: (`_safety_stop_settling`): the regulator's next passes, which may come several a second on a fast meter while the
#: charger still reads charging, send no second stop (a Sigen DC charger rejected the seventh of ten in 1.6 s, and the
#: rejected ones were logged as failed safety stops). Only after a safety stop: one after a pause always goes out.
#: Shorter than `STOP_SETTLE_S`, as the fuse waits on it: a stop the charger has not taken by then is sent again. The
#: DC charger's write interval, the slowest charger answer a safety stop meets.
SAFETY_STOP_RESEND_S: Final = 10.0
#: A charger turning to "the car finished" this long after a stop of ours (with no charge or start since) is that stop
#: landing (a Zaptec's `connected_finished`), not the car ending the charge (`_observe_finished`).
FINISHED_AFTER_STOP_S: Final = 300.0
#: An automatic stop that went out is looked at again this long after (`_async_stop_check_callback`): a charger still
#: charging then, never seen off since and with no start of ours after the stop, did not take it (an OCPP charger right
#: after Home Assistant's restart: its integration does not know the transaction yet, and takes the stop as done with
#: nothing sent). The decision is taken again, at most `STOP_CHECK_TRIES` times while the charge is never seen off.
STOP_CHECK_S: Final = STOP_ACK_S
STOP_CHECK_TRIES: Final = 3
#: What load balancing reckons a running charge at when nothing says what it asks for and no current is set or planned
#: (`ChargingController.balancing_current`): a common home charger's 16 A, capped by the current-limit entity's own
#: maximum. Reckoned at it, the charge is regulated (lowered to what the fuse allows) rather than left unregulated.
ASSUMED_CURRENT_A: Final = 16

#: Why a top-off ends (`_async_end_top_off`): the car stopped drawing by itself, its deadline came, the
#: car was unplugged, or the charge was turned off by other means.
TOP_OFF_FULL = "full"
TOP_OFF_DEADLINE = "deadline"
TOP_OFF_UNPLUGGED = "unplugged"
TOP_OFF_OFF = "off"

RESTORE_NOT_NEEDED = "not_needed"
RESTORE_RESTORED = "restored"
RESTORE_FAILED = "failed"
RESTORE_NO_AUTHORITATIVE_CURRENT = "no_authoritative_current"


#: What became of one regulator write (`ChargingController.async_apply_regulated_current`).
REGULATED_WROTE = "wrote"
#: Refused by the adapter's policy, nothing sent, and the fuse did not need it.
REGULATED_HELD = "held"
#: The fuse needed a lower current the adapter could not write in time: the charge was stopped.
REGULATED_STOPPED = "stopped"
#: The fuse needed a lower current and the stop for it did not pause the charge: the charger holds it at the 6 A
#: floor (a Peblar out of pauses), so that is what it draws.
REGULATED_FLOORED = "held_at_floor"
#: Why a write was held: a stop of the charge was on its way.
REGULATED_STOPPING = "stop_in_flight"
#: The controller has shut down: nothing more is sent to its charger.
REGULATED_SHUT_DOWN = "shut_down"

#: The outcomes of a session start's current write that leave the charger at whatever it carried: refused by its write
#: interval, failed, or the charge point or the number could not be read (`Start._capped_start_unlimited`).
START_WRITE_NOT_TAKEN: Final = frozenset(
    {ASSIGN_RATE_LIMITED, ASSIGN_WRITE_FAILED, ASSIGN_READ_FAILED, ASSIGN_TARGET_UNAVAILABLE}
)

#: A refused lowering the fuse needs reads what the charger carries at most this long (s, `_async_known_carried_a`):
#: on OCPP that read is a service call, and no answer in time is a stop.
PRESENT_READ_TIMEOUT_S: Final = 3.0

#: The core's owners as today's two owner fields (`charge_origin`, `plan_charge`): nobody's, and the charger's own
#: charge, are neither.
_CORE_OWNER_ORIGIN: Final = {
    "plan": ("plan_window", True),
    "top_off": ("plan_window", True),
    "person": ("manual", False),
    "solar": ("solar", False),
    "charge_now": ("other", False),
    "min_soc": ("min_soc", False),
}
