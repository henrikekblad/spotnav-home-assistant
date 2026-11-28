"""The site controller's constants: its timings, bounds, reasons, causes, codes and the import target's states."""

from __future__ import annotations

from datetime import timedelta

from ...const import DOMAIN
from ..import_target import ACTION_UNHELD
from ..regulator import MAGNITUDE_RAISE_REASON


# Rolling window per phase for consecutive-direction confirmation; longer than
# DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS so one bad reading ages out.
_DIRECTION_HISTORY_LENGTH = 10

# Decisions kept per site for diagnostics and the debug bundle (oldest dropped first).
DECISION_LOG_LENGTH = 200

#: How long (seconds) a start on its way holds its share of the site's margin for other starts, when the
#: charger's own current has not shown it drawing by then (`SiteCapacityController.reserve_start`): longer
#: than a slow charger takes to answer a Start and a meter to report the draw.
START_RESERVATION_S = 120.0

#: How long (seconds) a charger just started (a start of ours sent, or the charger seen charging) may be credited
#: with the draw the site meter shows, while its own current still reads nothing (`_credited_measurements`). A
#: charger's own reading lags (OCPP meter values come every so often) while the site meter shows the car within
#: seconds; without the credit the car reads as house load and the regulator pauses its own start. Longer than the
#: charger has to acknowledge the start (`START_ACK_TIMEOUT_S`, 30 s) and a usual meter-value interval after it;
#: shorter than the start's reservation (`START_RESERVATION_S`). After it the charger's reading counts alone again.
START_CREDIT_S = 90.0

# A switch-only charger's site step (`_learn_switched_currents`) is learned only from an edge seen within this long
# of the start or stop SpotNav sent.
SWITCH_EDGE_COMMAND_S = 60.0

# The most a site step may show where neither a current setting nor the main fuse bounds it.
SWITCHED_FALLBACK_MAXIMUM_A = 32.0

#: How far (amps) a decision on a credited reading may go above what is credited on a phase and still stand: the
#: credit is the site meter's rise, which carries the house's own flicker. A decision that would raise the charger
#: further rests on the credit for an increase, which it never may (`allocate_regulator_decisions`): the decision on
#: the charger's own reading is taken instead.
START_CREDIT_RAISE_TOLERANCE_A = 1.0

#: How far (amps) the site's rise on a raised charger's phases may be from the step written and still be the car's
#: (`_raise_credited_measurements`): a car draws a little either side of what it is set to, and the site meter carries
#: the house's flicker. A rise further from the step is something else (a load that came on with it, a car that did not
#: take it) and is never credited.
RAISE_CREDIT_STEP_TOLERANCE_A = 1.0

#: How long (s) after a lowering (or a pause) written to a charger with a raise credit the car is given to come down,
#: about one site reading: a car takes a few seconds to ramp, so a site reading taken within this of the write may still
#: show it at the higher current. Only a site reading taken more than this after the write counts the lower current as
#: on the charger (`_raise_credit_in_force`), and only such a reading that is still over the limit ends the credit
#: (`_raise_credited_measurements`).
RAISE_CREDIT_LOWERING_SETTLE_S = 5.0

#: How many resumes of a charge balancing paused (`_async_maybe_resume_paused_charge`) may go out in any
#: `RESUME_WINDOW_S`, and how long (seconds) no resume goes out once one more would be due within it. A load that
#: comes and goes would otherwise cycle the relays as often as the dwell allows; with two resumes in ten minutes the
#: charger is paused at most three times in them, as Peblar allows (`PAUSE_WINDOW_S`, three pauses), like the battery
#: probe's own back-off. The charge's next window, a person's Start or solar still start it as before.
RESUME_LIMIT = 2

RESUME_WINDOW_S = 600.0

RESUME_BACKOFF_S = 900.0

#: How long (seconds) shutdown and turning active control off wait for the apply passes and the chargers'
#: operations they cancel to end.
RETIRE_TIMEOUT_S = 5.0

#: Where each site's shutdown in progress is kept, per entry id (`async_wait_for_shutdown`): a site set up again (a
#: reload, a retried setup) or removed waits for the copy before it to have handed back and saved, so two copies
#: never write to the plant at once and the old one never saves over the new one's stores.
SHUTDOWNS_KEY = f"{DOMAIN}_site_shutdowns"

# Battery charge power (W) from which the battery counts as charging for the limit explanation, and
# the remaining fuse margin (A) at or below which the site counts as sitting at its limit.
LIMIT_BATTERY_CHARGING_W = 300.0

LIMIT_AT_FUSE_MARGIN_A = 2.0

#: Why load balancing holds a car below what it asked for, where known.
LIMIT_CAUSE_BATTERY_SHARES_FUSE = "battery_shares_fuse"

LIMIT_CAUSE_HOUSE_CONSUMPTION = "house_consumption"

#: The site's measurement is lost and the car is held at its minimum until it is back (`_async_step_to_minimum`).
LIMIT_CAUSE_MEASUREMENT_LOST = "measurement_lost"

#: The site's import target holds the car below what the fuse allows (`_hold_to_import_target`), or paused it until
#: the next clock hour (`balancing_pause`).
LIMIT_CAUSE_IMPORT_TARGET = "import_target"

#: The import target's two decisions (`site/regulator.py`): a lowering, never an overload's.
REASON_IMPORT_TARGET_HELD = "import_target_held"

REASON_IMPORT_TARGET_PAUSED = "import_target_paused"

IMPORT_TARGET_REASONS = frozenset({REASON_IMPORT_TARGET_HELD, REASON_IMPORT_TARGET_PAUSED})

#: Why the import target is not applied besides the hour itself (`site/import_target.py` names the rest).
TARGET_NOT_APPLIED_LOAD_BALANCING_OFF = "load_balancing_off"

TARGET_NOT_APPLIED_BATTERY_UNKNOWN = "battery_unknown"

#: No import target is set and the price's power level does not hold in the running hour: nothing to hold to.
TARGET_NOT_APPLIED_OUTSIDE_LEVEL = "outside_power_level"

#: How many hours ahead a plan is capped in the power level's hours when there is no house forecast
#: (`import_target_plan_kw_by_hour`).
PLAN_LEVEL_HOURS = 48

#: Why a person's set-aside was refused (`async_release_import_target`).
ERROR_NO_IMPORT_TARGET = "spotnav_no_import_target"

#: What a set-aside with no departure ahead (a person's Start, a plan without one) is kept as, followed by "/" and the
#: moment it was given (`_unplug_release_since`): until the car is unplugged, the car ends the charge by itself, or the
#: next local noon, whichever comes first, so a release always ends by then, even on a charger that never reports a plug state.
RELEASED_UNTIL_UNPLUG = "until_unplug"

#: The local hour an until-unplug set-aside ends at the latest, at least `RELEASED_UNTIL_UNPLUG_LEAST` after it was
#: given: one given at 11:59 lasts to the next day's noon.
RELEASED_UNTIL_UNPLUG_LATEST_HOUR = 12

RELEASED_UNTIL_UNPLUG_LEAST = timedelta(hours=6)

#: A phone's button was for a departure that is not the plan's any more (`async_take_what_fits`,
#: `async_release_import_target`).
ERROR_STALE_DEPARTURE = "spotnav_stale_departure"

#: "Take what fits" asked for a charge with no plan's departure ahead (`async_take_what_fits`).
ERROR_NO_DEPARTURE = "spotnav_no_departure"

#: The one choice a person may make for one departure only (`async_take_what_fits`).
ACKNOWLEDGED_TAKES_WHAT_FITS = "takes_what_fits"

#: "Later departure" asked where no later departure fits within the prices held (`async_later_departure`).
ERROR_NO_LATER_DEPARTURE = "spotnav_no_later_departure"

#: The target's own code failed (`_compute_regulator_decisions`): the fuse's decisions went as they were.
TARGET_NOT_APPLIED_ERROR = "error"

#: The hour tracker has not been fed since its feed began to fail (`_observe_demand`): the running hour cannot be
#: measured, so nothing is held to it until the feed works again.
TARGET_NOT_APPLIED_TRACKER_STALLED = "hour_feed_failing"

#: Why the target could not hold a charger it would hold (`import_target_snapshot`'s `inert`): a phase it draws on has
#: no fresh signed reading or none of the charger's own, or a lowering would turn a phase from import to export.
TARGET_INERT_NOT_JUDGED = "phase_cannot_be_judged"

TARGET_INERT_EXPORTING = "phase_exporting"

#: How many of the house's last measured hours a plan under the import target takes its typical load from
#: (`import_target_plan_kw`).
TARGET_HOUSE_HOURS = 24

#: What a charger's minute row says the import target does to it (`import_target_charger_row`).
TARGET_ROW_ACTIONS = {ACTION_UNHELD: "exempt"}

#: The regulator kept a charger where it was rather than raise it on a phase whose active power sits still
#: (`regulator._decide_phase`'s `held_still`); no yield step, probe or resume raises it either.
REASON_HELD_STILL_NO_RAISE = "held_still_no_raise"

#: Where a release of the import target came from (`async_release_import_target`'s `source`, in the change log).
RELEASE_SOURCE_PLAN = "plan"

#: Why a release ended (`_release_end`, in the change log).
RELEASE_END_DEPARTURE_PASSED = "departure_passed"

RELEASE_END_UNPLUGGED = "unplugged"

RELEASE_END_CHARGE_ENDED = "charge_ended"

RELEASE_END_NOON = "noon"

RELEASE_END_DEPARTURE_CHANGED = "departure_changed"

RELEASE_END_TARGET_REMOVED = "target_removed"

#: The import target's state as the change log tells its transitions: off (no target), applied, or why not.
TARGET_STATE_OFF = "off"

TARGET_STATE_APPLIED = "applied"

#: How far (amps) above its minimum a charger's own fresh reading must be for a charger whose current the site does
#: not know to count as drawing above it, once the site's measurement is lost: a car at its minimum reads a little
#: either side of it.
MEASUREMENT_LOST_ABOVE_MINIMUM_A = 1.0

#: How far back (seconds) a rise of the home battery's power counts (`_battery_takes_the_fuse`): a battery that
#: begins its own grid charge at a quarter-hour's boundary reads a few hundred watts at first and its full power
#: seconds later.
BATTERY_RISE_WINDOW_S = 60.0

#: The regulator decision a charger whose own reading is too old to decide on gets (`site/regulator.py`). An OCPP
#: charger sends no meter values while no transaction runs, so a charger load balancing stopped reads its last value,
#: unchanged and unreported, for as long as it is stopped.
REASON_CHARGER_MEASUREMENT_UNUSABLE = "charger_measurement_unusable"

REASON_MAGNITUDE_LOWERING = "lowering_overload_on_current_magnitude_direction_unknown"

# The regulator's raise of a charge on a phase whose direction is not known, within the room the measured |I| leaves
# (`regulator.magnitude_decision`): written on its own path (`_async_apply_magnitude_raise`), which needs no signed
# power, with the step guard's margin and the damper's deadband and dwell as any raise.
REASON_MAGNITUDE_RAISE = MAGNITUDE_RAISE_REASON

# The regulator's reasons for deciding nothing on a charger because a phase's direction is not known: an overload by
# |I| still lowers it (`magnitude_overload_lowering`), a charge below its request is raised within the room |I| leaves
# (`magnitude_decision`), and a charge that lowering paused is still resumed.
DIRECTION_UNKNOWN_REASONS = frozenset({"phase_direction_unknown", "phase_direction_unknown_at_charge_start"})

#: The regulator writes kept per charger, newest last, to tell which of them a site reading may already show
#: (`_written_at_reading`).
_WRITES_KEPT = 4

#: How long (s) one site calculation stands for the same readings (`SiteCapacityController._calculate`). A reading's
#: age is taken when it is calculated, so a result is reused only within this, and only while no reading changed.
CALCULATION_REUSE_S = 1.0

#: Decision-log details of the battery-on-the-fuse handling (`site/battery_probe.py`).
DETAIL_HELD_BATTERY_AT_LIMIT = "held_battery_at_limit"

#: Decision-log detail of a proposal held because a meter load balancing reads updates too seldom
#: (`site/meter_cadence.py`).
DETAIL_HELD_METER_TOO_SLOW = "meter_too_slow"

#: Stable codes of the active-control transitions that are not a charger's own restore code.
RESTORE_CHARGER_NOT_LOADED = "charger_not_loaded"

RESTORE_MEMBERSHIP_CONFLICT = "membership_conflict"

ENABLE_ENABLED = "enabled"

ENABLE_ALREADY = "already_enabled"

ENABLE_UNAVAILABLE = "active_control_unavailable"

#: How long the hour tracker's clock (`SiteCapacityController.demand_zone`) is kept before it is resolved again.
_DEMAND_ZONE_TTL_S = 300.0

#: How often a charger still held at its minimum on a lost measurement is warned of again (s): it is noticed, and
#: never more than hourly.
MEASUREMENT_LOST_REPEAT_S = 3600.0
