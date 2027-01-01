"""The executor's constants: the fuse margins, dwell times, write caps, the restore's retries and the reasons that
block (see the package's docstring for the rules they belong to)."""

from __future__ import annotations

from typing import Final, Literal

from ..commands import ACTION_CURTAIL_EXPORT
from ..plan_model import ACTION_DISCHARGE_HOUSE, ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD

#: A battery reading older than this is stale (s).
BATTERY_MAX_AGE_S: Final = 120.0
#: The headroom kept when a grid charge is sized or a hold starts (A per phase), under the site's own safety margin
#: (the headroom read is the fuse less that margin less the load): the guard's band. A grid charge keeps this plus
#: the battery's reaction margin (`ExecInputs.charge_margin_a`, `battery/reaction.py`), the plan's charge cap the
#: same (`plan_shadow.charge_import_cap_kw`). The ladder under it is fixed relative to it: the hand-back
#: (`RESTORE_HEADROOM_A`) below the peak cover (`PEAK_COVER_A`) below this, and a grid target per phase
#: (`PHASE_GRID_MARGIN_A`) above it.
HEADROOM_MARGIN_A: Final = 2.0
#: Below this headroom (A) any action that adds import is handed back at once.
RESTORE_HEADROOM_A: Final = HEADROOM_MARGIN_A - 1.0
#: Under a hold, below this headroom (A) the hold is lifted (the battery covers the peak) before anything else.
#: Between `RESTORE_HEADROOM_A` and `HEADROOM_MARGIN_A`: a hold starts only with `HEADROOM_MARGIN_A` left, so a
#: hold that just started does not lift at once.
PEAK_COVER_A: Final = HEADROOM_MARGIN_A - 0.5
#: A lifted hold whose headroom stays under `PEAK_COVER_A` this long (s) is handed back in full.
PEAK_RECOVER_S: Final = 30.0
#: A lifted hold holds again no sooner than this (s): its own lift is why the headroom recovered.
PEAK_REHOLD_S: Final = 900.0
#: An idle hold (`HoldVariant.idle`) whose battery charges more than this (kW) for this long (s) is handed back.
HOLD_CHARGE_KW: Final = 0.5
HOLD_CHARGE_S: Final = 60.0
#: A hold whose battery discharges more than this (kW) for this long (s), counted only once every write of the hold
#: reads back, did not take it: a mode the plant ignores (an EcoFlow "Native" hold on a firmware that drops it).
#: Not judged under a hold that is a floor at the SoC (`BrandControl.hold_grid_guard`): it may discharge to the floor.
HOLD_DISCHARGE_KW: Final = 0.5
HOLD_DISCHARGE_S: Final = 300.0
#: A balanced grid charge that takes more from the grid than commanded (the lesser of its charge and the site's
#: import, over the rate by this much (kW) or a quarter of it, whichever is more) for this long (s), judged from this
#: long after its rate last changed (s; at least the recipe's read-back wait), did not take its rate: a wrong base
#: for a share of the rated power, a wrong sign, a fixed rate above its estimate.
CHARGE_OVER_KW: Final = 0.3
CHARGE_OVER_S: Final = 60.0
CHARGE_OVER_GRACE_S: Final = 120.0
#: The rate goes up only by this much (kW), after this long since its last change (s).
RATE_STEP_KW: Final = 0.5
RATE_UP_DWELL_S: Final = 60.0
#: A rate is lowered when the clamp is under it by more than this (kW).
RATE_TOLERANCE_KW: Final = 0.1
#: A phase's target is lowered when its room is under it by more than this (kW), and raised back to what the caps
#: allow when that is more than this above it.
PHASE_TOLERANCE_KW: Final = 0.05
#: A fixed-rate charge (`BrandControl.fixed_charge`) is judged only on whether the battery charges at all: the rate
#: the monitor expects (kW), far under what such a plant does.
FIXED_CHARGE_JUDGE_KW: Final = 1.0
#: The step a phase's charge is rounded down to: whole amps (A), so a wobbling reading writes nothing; the
#: verification's probe is rounded to this instead (kW).
PHASE_STEP_A: Final = 1.0
PHASE_STEP_KW: Final = 0.01
#: A value this near under a whole amp counts as that amp (in amps): what a target lost when it was rounded down to
#: `PHASE_STEP_KW` must not cost a whole amp when it is counted back.
_AMP_SLACK: Final = 0.02
#: A phase's room that falls is not acted on this long after a raise (s): what the plant takes on the phase is
#: counted back from its own power, which shows the raise a reading or two late. The fuse's own hand-back still acts.
PHASE_RAISE_SETTLE_S: Final = 10.0
#: The headroom a charge per phase by `grid` targets is sized to leave on each phase (A): more than
#: `HEADROOM_MARGIN_A`, since with the HA-down cap lifted (`gate.grid_charge_phase_caps_kw`) nothing else stands
#: between the charge and the fuse; a load that starts on a phase then lowers that phase's charge at the next look
#: instead of handing everything back (`RESTORE_HEADROOM_A`).
PHASE_GRID_MARGIN_A: Final = HEADROOM_MARGIN_A + 2.0
#: A `grid` target per phase follows the load behind its point: written again when a target would move by more than
#: this (kW), no sooner than this after the last change (s). Between two the plant holds the point's power, so a
#: load that changes is taken by the battery, never by the grid.
PHASE_TRACK_KW: Final = 0.3
PHASE_TRACK_S: Final = 30.0
#: The day's setting writes a grid charge leaves untouched, so a hold can still start after it.
CHARGE_WRITE_RESERVE: Final = 12
#: The most the verification's probe may discharge on one phase (kW).
PHASE_PROBE_MAX_KW: Final = 1.0
#: With "car first", how much the battery's grid charge gives up per review while a car is held (kW).
YIELD_STEP_KW: Final = 1.0
#: After a hand-back, no new action for this long (s).
REARM_S: Final = 120.0
#: A management reading may be unknown this long (Sigenergy's Remote EMS entities blink, issue #427) (s).
MANAGEMENT_GRACE_S: Final = 60.0
#: A running action whose battery reading is missing or stale (a plant whose link goes silent a while: one Sigenergy
#: plant does not answer Modbus for about 90 s each night) is ridden out this long (s) before it is handed back as
#: stale data: nothing is written meanwhile, and only while the fuse allows it without the battery's own reading
#: (`Executor._ride_out`). The site's measurement lost is still handed back at once.
SILENCE_GRACE_S: Final = 180.0
#: A block for a real management change (the app, the plant's own optimiser) clears by itself this long after the
#: hand-back (s): the start rule still refuses a plant that is not free, so nothing is fought.
MANAGEMENT_BLOCK_S: Final = 6 * 3600.0
#: A block for a write whose service call the shell gave up on (`call_timeout`: a slow integration, no finding about
#: the plant) clears by itself this long after the hand-back (s).
CALL_TIMEOUT_BLOCK_S: Final = 900.0
#: How long after a hand-back (or a restart) a write that never read back may still land (`ExecState.late`, s), and
#: how long at most for a role that cannot be read, whose time counts again from each reading missed.
LATE_S: Final = 3600.0
LATE_UNREAD_S: Final = 86400.0
#: Writes a day outside restores and watchdog renewals (flash wear is unknown for most brands). A renewal is bounded
#: by its timer: `WATCHDOG_RENEW_S` per role (SolarEdge renews two roles: 192 a day).
DAILY_WRITE_CAP: Final = 96
#: The least time since the last renewal (or change) before a change of action renews the watchdog roles it leaves
#: as they were (s).
RENEW_ON_CHANGE_GAP_S: Final = 60.0
#: The checklist's code for a sale left standing in a setpoint SpotNav holds no snapshot of (`told_problems`).
SETPOINT_SELLING: Final = "grid_setpoint_selling"
#: Hand-back reasons for a day's budget that neither block the control nor are logged at every look after.
_BUDGET_REASONS: Final = ("setpoint_write_cap", "charge_write_budget", "renewal_cap")
#: A command that lapses by itself (its documented fallback read while it runs, `BrandControl.command_role`) is handed
#: back and may start again; this many lapses in a day block the control (`lapsed_repeatedly`, clearing by itself).
LAPSES_A_DAY: Final = 3
#: How long a hand-back of a recipe that restores only its own values waits for a first reading of a role after a
#: restart before writing it back as before (s; `BrandControl.restore_own_only`): a few slow polls.
RESTORE_READ_WAIT_S: Final = 180.0
#: How long a value SpotNav itself set for the command role (`BrandControl.command_role`) still reads as its own (s):
#: an integration that polls its registers slowly shows a power SpotNav set a step or two before, when it lowers the
#: power in quick steps for the fuse (issue 44). Within this a reading of one of those values is never someone else's.
OWN_RECENT_S: Final = 180.0
#: A restore write that does not read back is retried after these delays (s), then given up.
RESTORE_RETRY_S: Final = (30.0, 60.0, 120.0, 300.0, 600.0)
RESTORE_ATTEMPTS: Final = len(RESTORE_RETRY_S)
#: A role whose restore writes the plant did not take have reached the day's writes for a setting
#: (`BrandControl.write_cap`: 96, Deye 48, Tesla 24) is from then on tried once in this long only (s), a single write
#: each time, for as long as it takes: a register that may be kept in flash, or a cloud command that may be billed,
#: is not written hundreds of times a day for a plant that takes nothing. Never the fuse's own sends
#: (`HandBack._hurry`), an unload's hand-back or a restart's.
RESTORE_PACED_S: Final = 3600.0
#: A restore given up after every retry is tried again this often while the control is blocked (s): Remote EMS or a
#: limit left set must not wait for a restart.
BLOCKED_RESTORE_S: Final = 900.0
#: While the fuse is near (under `RESTORE_HEADROOM_A`) a hand-back's write that is lost is sent again without waiting
#: for the restore's own retry (`HandBack._hurry`): at most this many times for one hand-back, the first write of a
#: hand-back begun for the fuse counted, and no closer than `FUSE_SEND_GAP_S` (s; a little under the timer's look, so
#: each look sends once and the fuse watch's readings in between send nothing more). A write whose call failed, whose
#: read-back time ran out or whose restore was given up is lost; one only still awaited counts as lost once it has
#: not shown for `FUSE_AWAIT_S` (s, two looks: one look late is a slow poll, no fault). Six sends span the minute a
#: write may take to read back (`READBACK_DEADLINE_S`): a call that failed, a write the link dropped and a slow poll
#: are all past by then. After the six, while the fuse stays near, what is lost is sent again no closer than
#: `FUSE_SLOW_S` (s, the read-back time: each send has had its whole time to show), so a stop is not left for the
#: restore's own retries (up to 15 minutes apart) for as long as the fuse is near. In all, one hand-back is sent at
#: most the recipe's own setting writes a day for the fuse (`BrandControl.write_cap`, at most `DAILY_WRITE_CAP`: 96,
#: Deye 48): a register that may be kept in flash is not worn by a plant that takes nothing, and about an hour and a
#: half of a near fuse is covered; then the restore's own retries go on as they do without the fuse. A slow recipe
#: (`BrandControl.slow`, a cloud: Tesla) gets the six only: each of its writes is a command that may be billed or
#: capped by the maker, and it shows minutes late, so more of them tell nothing. A headroom that leaves the mark and
#: comes back gives no new six: the count is the hand-back's, so a value that flaps around the mark never sends more
#: often than this.
FUSE_SENDS: Final = 6
FUSE_SEND_GAP_S: Final = 8.0
FUSE_AWAIT_S: Final = 20.0
#: The longest a role that is idle until its switch takes the plant (`Role.idle_when`: EcoFlow's mode and powers until
#: the integration's heartbeat holds control, a few seconds after its switch reads on) is waited for before it is
#: written (s): written while idle, Home Assistant skips the call and the command is handed back at once.
IDLE_WAKE_S: Final = 30.0
FUSE_SLOW_S: Final = 60.0
#: A renewal's button press (SolaX's trigger) whose call failed is pressed again at the next looks, this many tries
#: in all, before the action is handed back as a write not taken: one failed call a quarter of an hour into a
#: half-hour lease is no reason to end a charge and block the control, and three in a row, half a minute (a minute
#: and a half where each call is given up on), leave most of the lease for the hand-back.
RENEW_PRESS_TRIES: Final = 3
#: A restore read back only by Home Assistant's echo that shows SpotNav's value again within the recipe's
#: `settle_s` is written again this many times; then the control blocks (`restore_not_held:<roles>`) until the role
#: reads the value found again (set back by hand) or someone else's.
SETTLE_ATTEMPTS: Final = 2

Phase = Literal["idle", "active", "restoring", "blocked"]
_PHASES: Final = frozenset({"idle", "active", "restoring", "blocked"})
#: Hand-back reasons that block the control until it is reset (the cap until the next day; `_SELF_CLEARING` after
#: `MANAGEMENT_BLOCK_S`).
_BLOCKING_PREFIXES: Final = (
    "write_not_taken", "changed_outside_spotnav", "no_effect", "management_changed", "not_obeyed", "call_timeout",
    "lapsed_repeatedly",
)
#: Blocks that clear by themselves `MANAGEMENT_BLOCK_S` after the hand-back: a management change, and an idle hold
#: that charged (the plant may take it another day; a block until reset would stop control for good).
_SELF_CLEARING: Final = (
    "management_changed", f"not_obeyed:{ACTION_HOLD}:charging", f"not_obeyed:{ACTION_HOLD}:discharging",
    f"not_obeyed:{ACTION_GRID_CHARGE}:over", "call_timeout", "lapsed_repeatedly",
)
#: Blocks the expiry test's silence never leaves behind (`ExecInputs.expiry_probe`): nothing new was asked of the plant,
#: and a fallback reads as a command not obeyed.
_PROBE_UNBLOCKED: Final = ("not_obeyed", "no_effect")
#: States that are no value: never a snapshot to write back.
_NO_VALUE: Final = frozenset({"", "unavailable", "unknown", "none"})
_RAISES_IMPORT: Final = frozenset({ACTION_HOLD, ACTION_GRID_CHARGE})
#: Handed back at once under `RESTORE_HEADROOM_A`: what adds import, and a sale (in a commanded discharge the plant
#: may spread its output evenly and stop covering the loaded phase).
_FUSE_HANDED_BACK: Final = _RAISES_IMPORT | {ACTION_EXPORT_DISCHARGE}
#: Hand-backs for the fuse: every role is written at once, without waiting for the last one's read-back.
_FUSE_REASONS: Final = frozenset({"fuse_headroom"})
_MONITORED: Final = {ACTION_HOLD: "hold", ACTION_GRID_CHARGE: "charge", ACTION_DISCHARGE_HOUSE: "discharge",
                     ACTION_EXPORT_DISCHARGE: "discharge", ACTION_CURTAIL_EXPORT: "curtail"}
