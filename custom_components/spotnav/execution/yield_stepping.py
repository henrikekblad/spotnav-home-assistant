"""Yield-verified stepping: find out from the site's own readings whether a load on the site
gives way to the charger, and if so use that instead of ignoring it.

`site/site_capacity.py` measures headroom against the fuse. Where a house battery holds the grid
current at a setpoint slightly above the fuse, that headroom is always negative, so the overload
branch fires forever and the car sits at its floor. Instead of judging *where* the site current is,
this module judges whether a proposed change *moves* it, using only the two readings the integration
already has, before and after one step.

Two traps the code exists to avoid:

1. Never derive a setpoint from delivered current. A car delivers less than assigned (about 89 %,
   about 98 % at the floor). Every setpoint proposed here, a step or a revert, comes from
   `assigned_a` and the `stable_assigned`/`baseline_assigned` recorded from it. Delivered current
   only detects that a step happened and measures the response.
2. "Hold" means "do not write". A `hold` verdict carries `current_a is None`; writing the measured
   current back would itself be an unintended reduction.

The floor is not a plateau: a raw pause below `min_current_a` with `assigned_a` already at or below
it is never written, so `raw` and `assigned_a` would never converge. It is treated as a hold
(`held_at_floor_raw_pause`) so a probe can be considered; a pause above the floor still passes
through.

Pure Python: no Home Assistant import, I/O, asyncio or clock. Time arrives through
`YieldObservation.now`, so tests can replay observations. It decides one thing: whether the raw,
already-safe decision should be overridden, and how, never beyond what the raw decision's own
evidence supports.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Literal, Mapping

from ..const import PROTECTION_BAND_A
from ..core.electric import PHASE_V
from ..site.battery_probe import held_band_extra_a
from ..site.site_capacity import PhaseName


# Per-charger state.
YieldState = Literal["unknown", "settling", "confirmed", "backoff"]

# What a verdict tells the caller to do; only `"write"` carries `YieldVerdict.current_a`.
YieldAction = Literal["write", "hold", "passthrough"]

# Every reason a verdict can carry, one per rule in `observe`'s ordered steps, so a log
# line always says which rule decided.
YieldReason = Literal[
    # Step 1: a needed reading, `assigned_a`, or the raw proposal was `None`.
    "passthrough_no_basis",
    # Step 2: the hard ceiling, which nothing overrides.
    "passthrough_ceiling",
    # Step 2, one over-ceiling sample while yield stepping is verified and the excess is small:
    # one urgent step back, not the floor. A second consecutive sample takes `passthrough_ceiling`.
    "transient_step_back",
    # Step 3, still inside the settle window.
    "settling_hold",
    # Step 3 expiry, step absorbed (`y >= confirm_y`). A hold: the stepped assignment is
    # not touched again this tick; a further step waits for a later observation.
    "confirmed_after_settling",
    # Step 3 expiry, step not absorbed (`y < confirm_y`) and the site over its limit: urgent revert
    # to the pre-step value, and `backoff` begins.
    "revert_not_absorbed",
    # Step 3 expiry, step not absorbed with every phase within its limit: the grid carries the
    # raise, so it stays; nothing was verified, and `backoff` begins.
    "kept_not_absorbed_within_limit",
    # Step 4: real headroom exists on the raw decision's own evidence.
    "passthrough_raw_increase",
    # Step 5, confirmed and flat: the site sits where the yielding load holds it.
    "held_at_yield_setpoint",
    # Step 5, at the floor with a raw pause that cannot be carried out (below
    # `min_current_a`, nothing left to reduce); only changes what step 6 may do.
    "held_at_floor_raw_pause",
    # Step 5, otherwise, with a reference on record: the site rose above it, so the raw
    # reduction goes through at once.
    "passthrough_site_rising",
    # Step 5, otherwise, with no reference recorded: an ordinary passthrough.
    "passthrough_raw_reduce",
    # Step 6, confirmed and fresh and flat: a licensed step.
    "confirmed_step",
    # Step 6, unknown or confirmed-but-stale: an unverified probe.
    "probe_step",
    "passthrough_not_drawing",
    "passthrough_car_not_using_assignment",
    # Step 3b: a verified downward step relieved nothing on the limiting phase while the battery
    # charges, so the battery absorbed it: the car goes back to its previous current.
    "down_step_absorbed_by_battery",
    # Step 5, a down step is awaiting its measurement: no further lowering at the limit meanwhile.
    "held_while_verifying_down_step",
    # Step 5, `car_first`, a battery that absorbs and charges: the grid only sits at the limit,
    # which is no reason to lower the car.
    "held_at_limit_battery_absorbs",
    # Step 6 licensed nothing and step 5 did not hold (raw held at `assigned_a`, or a step
    # was blocked by `backoff` or `requested_a` already being met).
    "passthrough_raw_holds",
    # Step 5, a battery charging from the grid by at least a step's worth with the site at its
    # limit: the reduction is held so step 6 may try one step into the battery's share.
    "held_for_battery_probe",
    # A step into the battery's share is written and the car's reading has not shown it yet.
    "held_battery_probe_in_flight",
    # A step into the battery's share: the site went over the allowance, or the car's reading never
    # showed the step within `battery_probe_detect_s`. Urgent revert, and `backoff` begins.
    "revert_over_allowance",
    "revert_probe_not_seen",
]



@dataclass(frozen=True, slots=True, kw_only=True)
class YieldConfig:
    """Every tunable, with its default.

    `ceiling_a` has no default: it is a property of the site, so the caller supplies it. It holds only while
    the battery's yield is verified on the site (`YieldStepper.yield_verified`); until then the ceiling is
    `unverified_ceiling_a` (the main fuse), so no step takes a site above its fuse on a battery that has not shown it
    gives way. The one exception is a step into the battery's share (`battery_probe_over_a`): bound by its own
    allowance over the limit and taken back unless the battery gives way, it is how the yield gets verified on a
    battery that holds the grid at the fuse. `None` there keeps `ceiling_a` throughout. `min_current_a` is the charger's configured
    minimum; a raw pause at the floor is recognised as not a carryable reduction by using it.
    """

    step_a: float = 2.0
    min_delta_a: float = 1.5
    steady_a: float = 0.3
    settle_s: float = 30.0
    confirm_y: float = 0.7
    ttl_s: float = 300.0
    absorb_tol_a: float = 0.5
    session_floor_a: float = 1.0
    # A step is licensed only while the car demonstrably uses the current it has: delivered at
    # least this fraction of assigned on every phase (normally 0.89, 0.98 at the floor).
    follow_ratio: float = 0.8
    backoff_initial_s: float = 600.0
    backoff_max_s: float = 3600.0
    min_current_a: float = 6.0
    # Credited climb: while the home battery is verified to give way to the car (see
    # `YieldVerdict.battery_verified`) and sun/grid priority is `car_first`, a step may be larger,
    # up to the battery's own charge current per phase and never above `max_step_a`; within
    # `near_target_a` of the request it is back to 1 A. The next step waits `step_gap_s` so the
    # previous one is measured first.
    max_step_a: float = 3.0
    near_target_a: float = 3.0
    credit_min_a: float = 1.0
    step_gap_s: float = 20.0
    # One over-ceiling sample is a transient only while it is no more than `transient_excess_a`
    # above the ceiling and fewer than `transient_limit` transients happened within
    # `transient_window_s`; anything else is the existing hard stop.
    transient_excess_a: float = 4.0
    transient_limit: int = 2
    transient_window_s: float = 120.0
    # Verified downward steps (`car_first` only): a battery charging at or above `battery_charging_w`
    # that does not let the site current fall by `down_absorb_fraction` of the car's decrease
    # absorbs the freed current. The car is then lowered only on real excess: more than
    # `real_excess_a` (the regulator's hysteresis) above the limit. `at_limit_tol_a` is how near the
    # limit counts as "at" it.
    battery_charging_w: float = 300.0
    down_absorb_fraction: float = 0.5
    down_min_car_drop_a: float = 0.5
    real_excess_a: float = 1.0
    at_limit_tol_a: float = 0.3
    # Stepping into the battery's share: with the site at its limit and the battery charging from
    # the grid by at least a step's worth (`step_a` x 230 V x phases, on a fresh reading), one step
    # may take the site over its limit (fuse less safety margin) by at most `battery_probe_over_a`
    # (the held band's 0.5 A plus one 2 A step, and never past `ceiling_a`) while it is measured; on a phase whose
    # measured voltage is low by the band's widening too (`held_band_extra_a`), so the step starts where the battery
    # holds the grid there.
    # A step the car's reading has not shown within `battery_probe_detect_s` (an OCPP charger
    # reports about once a minute) is taken back.
    battery_probe_over_a: float = 2.5
    battery_probe_detect_s: float = 90.0
    # A battery that holds the grid at the limit reads a few hundredths over it (`site/battery_probe.py`'s
    # `HELD_BAND_A`): within this band above the limit the unverified ceiling (the fuse) does not stop a step into
    # the battery's share, which is bound by its own allowance instead. On a phase whose measured voltage is low the
    # band, and `real_excess_a` with it, is wider by `held_band_extra_a` (`YieldObservation.voltage_v`).
    held_band_a: float = 0.5
    ceiling_a: float
    unverified_ceiling_a: float | None = None


@dataclass(frozen=True, slots=True)
class YieldObservation:
    """One snapshot of the two readings this layer may use.

    `site_current_a` and `delivered_current_a` are keyed by phase; a missing or `None` entry means "no
    basis". `now` is seconds from the caller's clock; this module never reads one.
    """

    now: float
    site_current_a: Mapping[PhaseName, float | None]
    delivered_current_a: Mapping[PhaseName, float | None]
    phases: tuple[PhaseName, ...]
    # The home battery's charge current per phase in amps (the smallest across this charger's
    # phases), `None` when there is no usable reading or it is not charging.
    battery_charge_a: float | None = None
    # Whether the site's solar priority lets the car take what the battery gives up (`car_first`).
    credit_allowed: bool = False
    # The battery's charge power in watts (positive = charging), `None` when unknown.
    battery_power_w: float | None = None
    # The site's current limit per phase (measured current plus the uncredited margin: the main
    # fuse less the safety margin); `None` or missing disables the down-step verification.
    limit_a: Mapping[PhaseName, float | None] | None = None
    # Whether `battery_power_w` is a fresh reading (within the site's maximum age); only a fresh
    # one licenses a step into the battery's share.
    battery_fresh: bool = False
    # Each phase's voltage where the site measures it and reads it fresh, `None` or missing otherwise: a battery
    # that limits the grid by power holds more amps at a low voltage, so the held band and the real excess are that
    # much wider there (`site/battery_probe.py`'s `held_band_extra_a`).
    voltage_v: Mapping[PhaseName, float | None] | None = None


@dataclass(frozen=True, slots=True)
class _DownStep:
    """A lowering seen while the grid sat at the limit and the battery charged, awaiting its
    measurement."""

    t: float
    from_a: float
    site_before: dict[PhaseName, float]
    delivered_before: dict[PhaseName, float]


@dataclass(frozen=True, slots=True)
class _BatteryProbe:
    """A step into the battery's share, proposed from `from_a` to `to_a`, written (seen in
    `assigned_a`) at `written_at`."""

    from_a: float
    to_a: float
    # The car's highest phase reading when the step was proposed.
    delivered_before_a: float
    written_at: float | None = None
    # The last readings before the step was written, the baseline that measures a step too small
    # for the ordinary step detection (`min_delta_a`).
    site_before: dict[PhaseName, float] | None = None
    delivered_before: dict[PhaseName, float] | None = None
    battery_before_a: float | None = None


@dataclass(frozen=True, slots=True)
class _Readings:
    """One observation's readings on the charger's phases, every one known, its limit (`None` when unknown), and
    whether the battery charges (`car_first` and at least `battery_charging_w`)."""

    site_a: dict[PhaseName, float]
    delivered_a: dict[PhaseName, float]
    limit_a: dict[PhaseName, float] | None
    battery_charging: bool


@dataclass(frozen=True, slots=True)
class YieldVerdict:
    """What to do about one charger this observation, and why.

    `current_a` is set only for `"write"`; a `"hold"` carries `None`. `y` and `y_age_s` are the current
    estimate and its age (`None` before any confirmed step). `reference_a` is the per-phase site current
    the yielding load was last seen to hold, empty until the first confirm.
    """

    action: YieldAction
    current_a: float | None
    reason: YieldReason
    urgent: bool
    state: YieldState
    y: float | None
    y_age_s: float | None
    reference_a: Mapping[PhaseName, float]
    # The last confirmed step was met by a matching drop of the battery's charge current, so the
    # battery's charge may be credited as headroom for the car.
    battery_verified: bool = False
    # The battery charge current (A per phase) a larger step was sized from, else `None`.
    battery_credit_a: float | None = None
    # A step up cut short by the charger's requested current: it lands on the request, and may be
    # smaller than the regulator's deadband.
    reaches_request: bool = False
    # The battery's yield is verified on the site (`YieldStepper.yield_verified`): the configured ceiling holds,
    # and an import overload below it is the stepper's to judge (`SiteCapacityController`).
    yield_verified: bool = False
    # A step into the battery's share is being tried (proposed, in flight or settling) within its allowance over the
    # limit: like a verified yield, an import overload within that allowance is the stepper's to judge.
    battery_share_step: bool = False


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


class YieldStepper:
    """One instance per charger: the state machine fed one `YieldObservation` at a time."""

    def __init__(self, config: YieldConfig) -> None:
        self._config = config

        self._state: YieldState = "unknown"

        # Most recent steady (non-ramping) reading: the baseline the next step is detected against.
        self._stable_site: dict[PhaseName, float] | None = None
        self._stable_delivered: dict[PhaseName, float] | None = None
        self._stable_assigned: float | None = None

        # Previous observation's delivered current, to decide whether this one is steady enough
        # to update the stable baseline (which a ramp in progress must not overwrite).
        self._prev_delivered: dict[PhaseName, float] | None = None

        # Baseline of the step being settled, copied when it was detected so a later ramp
        # cannot move it.
        self._t_step: float | None = None
        self._baseline_site: dict[PhaseName, float] | None = None
        self._baseline_delivered: dict[PhaseName, float] | None = None
        self._baseline_assigned: float | None = None
        # Whether settling interrupted "confirmed"; needed to restore it if the car did not follow.
        self._was_confirmed_before_settling = False
        # The rise that counts as the car following the step being settled; `None` is
        # `min_delta_a`, a small step into the battery's share sets its own.
        self._settle_delta_a: float | None = None

        self._y: float | None = None
        self._y_at: float | None = None
        self._reference: dict[PhaseName, float] | None = None

        # The battery's per-phase charge current, kept like the stable/baseline site current.
        self._stable_battery: float | None = None
        self._baseline_battery: float | None = None
        # Whether a fresh battery reading showed it not charging (below `battery_charging_w`), kept the same way: only
        # then is a step nothing gave way to no failed yield (`None`, no fresh reading, is not "idle").
        self._stable_battery_idle = False
        self._baseline_battery_idle = False
        self._battery_verified = False
        # The site's battery probe saw the battery give way to this car's minimum (`note_battery_yielded`).
        self._probe_verified = False

        # Verified downward steps: the previous observation, the step awaiting measurement, whether
        # the battery was found to take every freed amp, and the last value this stepper wrote.
        self._last_obs: tuple[float, dict[PhaseName, float], dict[PhaseName, float]] | None = None
        self._last_assigned: float | None = None
        self._last_write_a: float | None = None
        self._down: _DownStep | None = None
        self._battery_absorbs = False

        # Over-ceiling bookkeeping for the transient rule.
        self._ceiling_hits = 0
        self._transient_times: list[float] = []
        # The size of the last licensed step, the size a transient steps back, and when the next
        # credited step may be licensed.
        self._last_step_a = self._config.step_a
        self._next_step_at = 0.0

        # A step into the battery's share awaiting the car's reading, and whether the steps since
        # the first such step are bound by the allowance over the limit.
        self._battery_probe: _BatteryProbe | None = None
        self._over_limit_steps = False

        # This observation's widening of the held band per phase (`held_band_extra_a`); empty with no limit.
        self._band_extra_a: dict[PhaseName, float] = {}

        self._backoff_until: float | None = None
        # Duration of the next backoff: doubles on each consecutive failure up to
        # `backoff_max_s`, reset by a confirm.
        self._next_backoff_s = self._config.backoff_initial_s

    @property
    def yield_verified(self) -> bool:
        """Whether the battery's yield is verified on the site: the site's battery probe saw it give way to the car's
        minimum (`note_battery_yielded`), or a confirmed step (or a step settling from one) was given way to by the
        battery's own charge current (`battery_verified`). A backoff or the end of the car's draw forgets it."""
        if self._probe_verified:
            return True
        confirmed = self._state == "confirmed" or (
            self._state == "settling" and self._was_confirmed_before_settling
        )
        return confirmed and self._battery_verified

    def note_battery_yielded(self) -> None:
        """The site's battery probe (`site/battery_probe.py`) saw the battery give way to this car at its minimum:
        its yield is verified on the site until a backoff or the car's draw ends."""
        self._probe_verified = True

    def _ceiling_a(self) -> float:
        """The hard ceiling in force: `ceiling_a` while the battery's yield is verified, else no higher than
        `unverified_ceiling_a`."""
        cfg = self._config
        if cfg.unverified_ceiling_a is None or self.yield_verified:
            return cfg.ceiling_a
        return min(cfg.ceiling_a, cfg.unverified_ceiling_a)

    def _share_step_active(self) -> bool:
        """A step into the battery's share is proposed, in flight or being measured (until a backoff)."""
        return self._battery_probe is not None or self._over_limit_steps

    def _hard_ceiling_a(
        self,
        observation: YieldObservation,
        site_a: Mapping[PhaseName, float],
        limit_a: Mapping[PhaseName, float] | None,
    ) -> float:
        """The hard ceiling of step 2. `_ceiling_a` as a rule; while a step into the battery's share is tried, or one
        may start (the battery charges from the grid by a step's worth and holds every phase within the held band
        over the limit), the configured `ceiling_a`: such a step answers to its allowance, which is lower."""
        cfg = self._config
        ceiling_a = self._ceiling_a()
        if ceiling_a >= cfg.ceiling_a or limit_a is None:
            return ceiling_a
        if self._share_step_active() and self._state != "backoff":
            return cfg.ceiling_a
        if (
            self._state == "unknown"
            and all(
                site_a[phase] <= limit_a[phase] + cfg.held_band_a + self._band_extra_a.get(phase, 0.0)
                for phase in site_a
            )
            and self._battery_room(observation, site_a, limit_a)
        ):
            return cfg.ceiling_a
        return ceiling_a

    def observe(
        self,
        raw_proposed_current_a: float | None,
        requested_a: float,
        assigned_a: float | None,
        observation: YieldObservation,
    ) -> YieldVerdict:
        """Update state from one observation and return its verdict, evaluating the rules in order.

        `raw_proposed_current_a` is the regulator's proposal (may be `None`); `requested_a` is the
        plan's requested current, always known and never a reason to pass through; `assigned_a` is the last
        written value, `None` before a session's first write.
        """
        cfg = self._config
        now = observation.now
        phases = observation.phases
        site = observation.site_current_a
        delivered = observation.delivered_current_a
        # This observation's widening only: an observation with no basis leaves none of an earlier one's behind.
        self._band_extra_a = {}

        # 1. No basis: never act on data the raw decision could not use.
        if (
            raw_proposed_current_a is None
            or assigned_a is None
            or any(site.get(phase) is None or delivered.get(phase) is None for phase in phases)
        ):
            return self._verdict(now, "passthrough", None, "passthrough_no_basis", False)

        readings = self._take_readings(assigned_a, observation)
        site_a = readings.site_a
        delivered_a = readings.delivered_a
        limit_a = readings.limit_a

        # Session reset: the car stopped drawing, so nothing from the last session applies.
        if all(delivered_a[phase] < cfg.session_floor_a for phase in phases):
            # A car that is not drawing can confirm nothing, so no step may be licensed.
            self._reset_session()
            return self._verdict(now, "passthrough", None, "passthrough_not_drawing", False)

        self._end_elapsed_backoff(now)
        self._track_baseline(assigned_a, site_a, delivered_a, observation)

        # 2. Hard ceiling.
        verdict = self._check_ceiling(raw_proposed_current_a, assigned_a, site_a, limit_a, observation)
        if verdict is not None:
            return verdict

        # 3. Settling: hold until `settle_s` elapses, then measure.
        if self._state == "settling":
            verdict = self._measure_settling(site_a, delivered_a, limit_a, observation)
            if verdict is not None:
                return verdict

        # 3b. A lowering awaiting its measurement.
        verified = self._verify_down_step(
            now, assigned_a, site_a, delivered_a, limit_a, requested_a
        )
        if verified is not None:
            return verified

        # 3c. A step into the battery's share the car's reading has not shown yet.
        pending = self._battery_probe_pending(
            now, assigned_a, site_a, delivered_a, limit_a, observation.battery_charge_a
        )
        if pending is not None:
            return pending

        # 4. Raw wants to go up: real headroom on its own evidence, so it wins.
        if raw_proposed_current_a > assigned_a:
            return self._verdict(now, "passthrough", None, "passthrough_raw_increase", False)

        # --- 5. Raw wants to reduce or pause.
        following = all(
            delivered_a[phase] >= cfg.follow_ratio * assigned_a for phase in phases
        )
        battery_room = self._battery_room(observation, site_a, limit_a)
        step5_verdict: YieldVerdict | None = None
        if raw_proposed_current_a < assigned_a:
            step5_verdict = self._judge_reduction(
                raw_proposed_current_a,
                requested_a,
                assigned_a,
                site_a,
                limit_a,
                readings.battery_charging,
                following,
                battery_room,
                now,
            )
            if step5_verdict.action == "passthrough":
                return step5_verdict

        # A lowering still being measured: nothing is stepped up meanwhile, which would only
        # confuse the measurement.
        if self._down is not None:
            return step5_verdict or self._verdict(
                now, "hold", None, "held_while_verifying_down_step", False
            )

        # 6. Raw holds, or step 5 held: consider one step up.
        verdict = self._consider_step_up(
            requested_a,
            assigned_a,
            site_a,
            delivered_a,
            limit_a,
            following,
            battery_room,
            step5_verdict,
            observation,
        )
        if verdict is not None:
            return verdict

        if step5_verdict is not None:
            return step5_verdict
        return self._verdict(now, "passthrough", None, "passthrough_raw_holds", False)

    def _take_readings(self, assigned_a: float, observation: YieldObservation) -> _Readings:
        """This observation's readings on the charger's phases (every one known), its limit and the held band's
        widening, and whether the battery charges; starts a down-step verification when the assignment was lowered."""
        cfg = self._config
        now = observation.now
        phases = observation.phases
        site = observation.site_current_a
        delivered = observation.delivered_current_a
        site_a = {phase: site[phase] for phase in phases}
        delivered_a = {phase: delivered[phase] for phase in phases}

        battery_charging = (
            observation.credit_allowed
            and observation.battery_power_w is not None
            and observation.battery_power_w >= cfg.battery_charging_w
        )
        limit_a = self._limit(observation)
        voltage_v = observation.voltage_v or {}
        self._band_extra_a = (
            {}
            if limit_a is None
            else {phase: held_band_extra_a(limit_a[phase], voltage_v.get(phase)) for phase in limit_a}
        )
        self._note_lowering(assigned_a, site_a, delivered_a, battery_charging, limit_a, now)
        if not battery_charging:
            self._battery_absorbs = False
            self._down = None
        return _Readings(site_a, delivered_a, limit_a, battery_charging)

    def _end_elapsed_backoff(self, now: float) -> None:
        """An elapsed backoff is over: probing restarts from "unknown", not from confirmed
        data a revert already disproved."""
        if (
            self._state == "backoff"
            and self._backoff_until is not None
            and now >= self._backoff_until
        ):
            self._state = "unknown"
            self._battery_verified = False
            self._y = None
            self._y_at = None
            self._reference = None

    def _track_baseline(
        self,
        assigned_a: float,
        site_a: dict[PhaseName, float],
        delivered_a: dict[PhaseName, float],
        observation: YieldObservation,
    ) -> None:
        """Stable baseline and step detection, only while not settling: a ramp must not
        overwrite the pre-ramp baseline nor be redetected against a moved one."""
        cfg = self._config
        now = observation.now
        phases = observation.phases
        prev_delivered = self._prev_delivered
        self._prev_delivered = dict(delivered_a)
        if self._state != "settling":
            steady = prev_delivered is not None and all(
                abs(delivered_a[phase] - prev_delivered.get(phase, delivered_a[phase])) < cfg.steady_a
                for phase in phases
            )
            # A step just written whose delivered current has not risen yet is in flight: the
            # baseline must keep the value from before it, or a revert would restore the step.
            in_flight = (
                self._stable_assigned is not None
                and assigned_a > self._stable_assigned
                and any(delivered_a[phase] < cfg.follow_ratio * assigned_a for phase in phases)
            ) or (
                # A step into the battery's share is in flight until the car's reading shows it, however near the car
                # already draws to the new setting (8.9 A of 9 A is 0.8 of 11 A).
                self._battery_probe is not None and assigned_a >= self._battery_probe.to_a - 0.01
            )
            if prev_delivered is None or (steady and not in_flight):
                self._stable_site = dict(site_a)
                self._stable_delivered = dict(delivered_a)
                self._stable_assigned = assigned_a
                self._stable_battery = observation.battery_charge_a
                self._stable_battery_idle = (
                    observation.battery_fresh
                    and observation.battery_power_w is not None
                    and observation.battery_power_w < cfg.battery_charging_w
                )

            if self._stable_delivered is not None and any(
                delivered_a[phase] - self._stable_delivered[phase] >= cfg.min_delta_a for phase in phases
            ):
                self._was_confirmed_before_settling = self._state == "confirmed"
                self._settle_delta_a = None
                self._state = "settling"
                self._t_step = now
                self._baseline_site = dict(self._stable_site)
                self._baseline_delivered = dict(self._stable_delivered)
                self._baseline_assigned = self._stable_assigned
                self._baseline_battery = self._stable_battery
                self._baseline_battery_idle = self._stable_battery_idle
                probe = self._battery_probe
                if (
                    probe is not None
                    and assigned_a >= probe.to_a - 0.01
                    and probe.site_before is not None
                    and probe.delivered_before is not None
                ):
                    # A step into the battery's share is measured from the readings before it was
                    # written: the site meter sees the car before the charger reports it, so the
                    # stable baseline may already hold the rise (and the new setting).
                    self._baseline_site = dict(probe.site_before)
                    self._baseline_delivered = dict(probe.delivered_before)
                    self._baseline_assigned = probe.from_a
                    self._baseline_battery = probe.battery_before_a
                    self._baseline_battery_idle = False
                # The car's reading shows the step: settling measures it from here.
                self._battery_probe = None

    def _check_ceiling(
        self,
        raw_proposed_current_a: float,
        assigned_a: float,
        site_a: dict[PhaseName, float],
        limit_a: dict[PhaseName, float] | None,
        observation: YieldObservation,
    ) -> YieldVerdict | None:
        """2. Hard ceiling: checked before everything else; nothing overrides it. A step into the battery's share is
        bound by its allowance instead (`_over_allowance`, checked where the step is measured), and a grid the
        battery holds within the band over the limit is not over the unverified ceiling for one about to start.
        `None` when no phase is over it."""
        now = observation.now
        phases = observation.phases
        ceiling_a = self._hard_ceiling_a(observation, site_a, limit_a)
        over_ceiling = [site_a[phase] - ceiling_a for phase in phases if site_a[phase] >= ceiling_a]
        if not over_ceiling:
            self._ceiling_hits = 0
        else:
            self._ceiling_hits += 1
            transient = self._transient_step_back(now, assigned_a, max(over_ceiling))
            if transient is not None:
                return transient
            if self._state in ("settling", "confirmed") or self._battery_probe is not None:
                self._enter_backoff(now)
            urgent = raw_proposed_current_a < assigned_a
            return self._verdict(now, "passthrough", None, "passthrough_ceiling", urgent)
        return None

    def _measure_settling(
        self,
        site_a: dict[PhaseName, float],
        delivered_a: dict[PhaseName, float],
        limit_a: dict[PhaseName, float] | None,
        observation: YieldObservation,
    ) -> YieldVerdict | None:
        """3. Settling (called only in "settling"): hold until `settle_s` elapses, then measure. `None` when the car
        did not follow the step: the state returns to what it was before settling and the rules go on."""
        cfg = self._config
        now = observation.now
        phases = observation.phases
        assert self._t_step is not None
        if self._over_limit_steps and self._over_allowance(site_a, limit_a):
            revert_to = self._baseline_assigned
            self._enter_backoff(now)
            if revert_to is None:
                return self._verdict(now, "passthrough", None, "passthrough_ceiling", True)
            return self._verdict(now, "write", revert_to, "revert_over_allowance", True)
        if now - self._t_step < cfg.settle_s:
            return self._verdict(now, "hold", None, "settling_hold", False)

        assert self._baseline_delivered is not None
        changed_phases = [
            phase
            for phase in phases
            if delivered_a[phase] - self._baseline_delivered[phase]
            >= (cfg.min_delta_a if self._settle_delta_a is None else self._settle_delta_a)
        ]
        if not changed_phases:
            # The car did not follow (not a failure): return to the pre-settling state and
            # continue as if it had never begun.
            if self._was_confirmed_before_settling:
                self._state = "confirmed"
            else:
                self._state = "unknown"
                self._battery_verified = False
                self._y = None
                self._y_at = None
                self._reference = None
            return None
        assert self._baseline_site is not None
        y_values = [
            _clamp01(
                1.0
                - (site_a[phase] - self._baseline_site[phase])
                / (delivered_a[phase] - self._baseline_delivered[phase])
            )
            for phase in changed_phases
        ]
        y = min(y_values)
        if y >= cfg.confirm_y:
            rise = max(
                delivered_a[phase] - self._baseline_delivered[phase] for phase in changed_phases
            )
            self._battery_verified = self._battery_gave_way(
                self._baseline_battery, observation.battery_charge_a, rise
            )
            self._state = "confirmed"
            self._y = y
            self._y_at = now
            self._reference = dict(site_a)
            self._next_backoff_s = cfg.backoff_initial_s
            # A hold: a further step waits for a later observation.
            return self._verdict(now, "hold", None, "confirmed_after_settling", False)
        within_limit = limit_a is not None and all(
            site_a[phase] <= limit_a[phase] for phase in phases
        )
        if within_limit and self._baseline_battery_idle and not self._over_limit_steps:
            # A fresh reading showed the battery idle when the step began, so nothing could give way: an ordinary
            # raise the grid carries, not a failed yield. No backoff, or a later battery's
            # first step would wait for every such raise doubled (the night of 2026-11-09:
            # two raises with the battery idle held the car at 7 A for 24 minutes).
            self._state = "unknown"
            self._battery_verified = False
            self._y = None
            self._y_at = None
            self._reference = None
            return self._verdict(
                now, "passthrough", None, "kept_not_absorbed_within_limit", False
            )
        self._enter_backoff(now)
        if within_limit:
            # Nothing gave way, but the grid carries the raise within its limit: an ordinary
            # raise, not one to take back. A revert is for a step that took the site over.
            return self._verdict(
                now, "passthrough", None, "kept_not_absorbed_within_limit", False
            )
        return self._verdict(
            now, "write", self._baseline_assigned, "revert_not_absorbed", True
        )

    def _judge_reduction(
        self,
        raw_proposed_current_a: float,
        requested_a: float,
        assigned_a: float,
        site_a: dict[PhaseName, float],
        limit_a: dict[PhaseName, float] | None,
        battery_charging: bool,
        following: bool,
        battery_room: bool,
        now: float,
    ) -> YieldVerdict:
        """5. Raw wants to reduce or pause (`raw_proposed_current_a < assigned_a`). A `"hold"` lets step 6 still
        consider a step and is returned only if none is taken; a `"passthrough"` is the verdict at once."""
        cfg = self._config
        fresh_y = self._y_at is not None and (now - self._y_at) <= cfg.ttl_s
        floor_pause = raw_proposed_current_a < cfg.min_current_a and assigned_a <= cfg.min_current_a
        if floor_pause:
            # A pause that cannot legally be carried out (below the charger minimum) with
            # nothing left to reduce is not a real "wants to reduce" signal; hold the previous
            # assignment and let step 6 consider a probe.
            return self._verdict(
                now, "hold", None, "held_at_floor_raw_pause", False
            )
        if (
            battery_room
            and following
            and assigned_a < requested_a
            and self._down is None
            and (self._state == "unknown" or (self._state == "confirmed" and not fresh_y))
        ):
            # The site sits at its limit only because the battery charges from the grid by
            # more than a step: not a reason to lower the car, and step 6 may try a step
            # into the battery's share.
            return self._verdict(now, "hold", None, "held_for_battery_probe", False)
        if battery_charging and (
            self._battery_absorbs or self._battery_verified or self._down is not None
        ) and not self._real_excess(site_a, limit_a):
            return self._verdict(
                now,
                "hold",
                None,
                "held_while_verifying_down_step"
                if self._down is not None and not self._battery_absorbs
                else "held_at_limit_battery_absorbs",
                False,
            )
        if self._state == "confirmed" and all(
            site_a[phase] <= self._reference[phase] + cfg.absorb_tol_a for phase in site_a
        ):
            return self._verdict(
                now, "hold", None, "held_at_yield_setpoint", False
            )
        if self._reference is not None:
            return self._verdict(now, "passthrough", None, "passthrough_site_rising", True)
        # A reduction is the fuse's matter only over the limit or within the protection band of it: urgent there (the
        # damper writes such a one at once anyway). Elsewhere it is regulation, paced by the damper's deadband and dwell
        # as it is with yield stepping off; urgent, a rate-limited charger was walked down an ampere a minute.
        return self._verdict(now, "passthrough", None, "passthrough_raw_reduce", _near_limit(site_a, limit_a))

    def _consider_step_up(
        self,
        requested_a: float,
        assigned_a: float,
        site_a: dict[PhaseName, float],
        delivered_a: dict[PhaseName, float],
        limit_a: dict[PhaseName, float] | None,
        following: bool,
        battery_room: bool,
        step5_verdict: YieldVerdict | None,
        observation: YieldObservation,
    ) -> YieldVerdict | None:
        """6. Raw holds, or step 5 held: consider one step up. Reached only when raw equals
        `assigned_a` or step 5 held. `None` when no step is licensed and the car uses its assignment."""
        cfg = self._config
        now = observation.now
        if assigned_a < requested_a and self._state != "backoff" and not following:
            if step5_verdict is not None:
                return step5_verdict
            return self._verdict(
                now, "passthrough", None, "passthrough_car_not_using_assignment", False
            )
        if assigned_a < requested_a and self._state != "backoff":
            fresh = self._y_at is not None and (now - self._y_at) <= cfg.ttl_s
            absorbed = self._reference is not None and all(
                site_a[phase] <= self._reference[phase] + cfg.absorb_tol_a for phase in observation.phases
            )

            if self._state == "confirmed" and fresh and absorbed:
                verdict = self._confirmed_step(
                    requested_a, assigned_a, site_a, delivered_a, limit_a, observation
                )
                if verdict is not None:
                    return verdict

            return self._probe_step(
                requested_a, assigned_a, site_a, delivered_a, battery_room, fresh, observation
            )
        return None

    def _confirmed_step(
        self,
        requested_a: float,
        assigned_a: float,
        site_a: dict[PhaseName, float],
        delivered_a: dict[PhaseName, float],
        limit_a: dict[PhaseName, float] | None,
        observation: YieldObservation,
    ) -> YieldVerdict | None:
        """6, confirmed, fresh and absorbed: a licensed step, sized by the battery's credit when verified and by the
        allowance over the limit while steps go into the battery's share. `None` when no step is licensed."""
        cfg = self._config
        now = observation.now
        credit_a = (
            observation.battery_charge_a
            if self._battery_verified and observation.credit_allowed
            else None
        )
        if credit_a is None:
            step_a = cfg.step_a
            unabsorbed_a = step_a
        else:
            # The battery gives up what the car takes, so only the part it did not absorb
            # in the verified step can reach the grid. At least one whole amp.
            step_a = float(math.floor(min(cfg.max_step_a, credit_a)))
            if requested_a - assigned_a <= cfg.near_target_a:
                step_a = min(step_a, 1.0)
            unabsorbed_a = step_a * (1.0 - (self._y or 0.0))
        if self._over_limit_steps:
            # Over the limit: sized as if the battery gave up nothing until it is measured,
            # so the site stays within the allowance whatever the battery's own lag.
            room_a = self._allowance_room(site_a, limit_a)
            step_a = float(math.floor(min(step_a, room_a)))
            unabsorbed_a = step_a
        if (
            step_a >= (cfg.step_a if credit_a is None else cfg.credit_min_a)
            and now >= self._next_step_at
            and all(site_a[phase] + unabsorbed_a <= self._ceiling_a() for phase in observation.phases)
        ):
            target = min(requested_a, assigned_a + step_a)
            self._last_step_a = step_a
            if self._over_limit_steps:
                # Watched like the first step until the car's reading shows it.
                self._battery_probe = _BatteryProbe(
                    from_a=assigned_a,
                    to_a=target,
                    delivered_before_a=max(delivered_a.values()),
                )
            if credit_a is not None:
                self._next_step_at = now + cfg.step_gap_s
            return self._verdict(
                now,
                "write",
                target,
                "confirmed_step",
                False,
                battery_credit_a=credit_a,
                reaches_request=assigned_a + step_a > requested_a,
            )
        return None

    def _probe_step(
        self,
        requested_a: float,
        assigned_a: float,
        site_a: dict[PhaseName, float],
        delivered_a: dict[PhaseName, float],
        battery_room: bool,
        fresh: bool,
        observation: YieldObservation,
    ) -> YieldVerdict | None:
        """6, unknown or confirmed but stale: an unverified probe, into the battery's share when it has room.
        `None` when none may be taken."""
        cfg = self._config
        now = observation.now
        # A step into the battery's share is bound by its allowance (`_battery_room`), not by the unverified ceiling.
        ceiling_ok = battery_room or all(
            site_a[phase] + cfg.step_a <= self._ceiling_a() for phase in observation.phases
        )
        stale_confirmed = self._state == "confirmed" and not fresh
        if (self._state == "unknown" or stale_confirmed) and ceiling_ok:
            target = min(requested_a, assigned_a + cfg.step_a)
            self._last_step_a = cfg.step_a
            if battery_room:
                # Into the battery's share: watched until the car's reading shows it, and
                # bound by the allowance over the limit until a backoff. Measured, and taken
                # back, from the readings before it.
                if self._battery_probe is None or self._battery_probe.to_a != target:
                    self._battery_probe = _BatteryProbe(
                        from_a=assigned_a,
                        to_a=target,
                        delivered_before_a=max(delivered_a.values()),
                        site_before=dict(site_a),
                        delivered_before=dict(delivered_a),
                        battery_before_a=observation.battery_charge_a,
                    )
                self._over_limit_steps = True
            return self._verdict(
                now,
                "write",
                target,
                "probe_step",
                False,
                reaches_request=assigned_a + cfg.step_a > requested_a,
            )
        return None

    def _over_allowance(
        self, site_a: Mapping[PhaseName, float], limit_a: Mapping[PhaseName, float] | None
    ) -> bool:
        """Whether a phase is (or would be) over its allowance (`_allowance_a`). An unknown limit counts as over. The
        allowance is a step into the battery's share's own bound, so the unverified ceiling (the fuse) does not cut it:
        the step is what verifies the yield."""
        if limit_a is None:
            return True
        return any(site_a[phase] > self._allowance_a(phase, limit_a) for phase in site_a)

    def _allowance_a(self, phase: PhaseName, limit_a: Mapping[PhaseName, float]) -> float:
        """The most a step into the battery's share may take `phase` to: its limit plus `battery_probe_over_a` and the
        band's widening for a low voltage, and never past `ceiling_a`."""
        cfg = self._config
        return min(
            cfg.ceiling_a, limit_a[phase] + cfg.battery_probe_over_a + self._band_extra_a.get(phase, 0.0)
        )

    def _allowance_room(
        self, site_a: Mapping[PhaseName, float], limit_a: Mapping[PhaseName, float] | None
    ) -> float:
        """How far (A) the most loaded phase is below the allowance over its limit (and the
        ceiling); 0 when the limit is unknown."""
        if limit_a is None:
            return 0.0
        return max(0.0, min(self._allowance_a(phase, limit_a) - site_a[phase] for phase in site_a))

    def _battery_room(
        self,
        observation: YieldObservation,
        site_a: Mapping[PhaseName, float],
        limit_a: Mapping[PhaseName, float] | None,
    ) -> bool:
        """Whether one step may go into the battery's share: `car_first`, a fresh battery reading
        charging from the grid by at least the step's power over the charger's phases, and the
        site after a step that the battery did not give way to still within the allowance."""
        cfg = self._config
        watts = observation.battery_power_w
        if (
            not observation.credit_allowed
            or not observation.battery_fresh
            or watts is None
            or watts < cfg.step_a * PHASE_V * len(observation.phases)
        ):
            return False
        return not self._over_allowance(
            {phase: value + cfg.step_a for phase, value in site_a.items()}, limit_a
        )

    def _battery_probe_pending(
        self,
        now: float,
        assigned_a: float,
        site_a: Mapping[PhaseName, float],
        delivered_a: Mapping[PhaseName, float],
        limit_a: Mapping[PhaseName, float] | None,
        battery_charge_a: float | None,
    ) -> YieldVerdict | None:
        """A step into the battery's share between its proposal and the car's reading showing it.
        Not yet written: nothing to do (the rules propose it again or not). Written: held while
        the site stays within the allowance and the car's reading may still be on its way, else
        taken back at once and `backoff` begins. A step too small for the ordinary step detection
        (the last amp to the request) is settled and measured from the readings before it."""
        probe = self._battery_probe
        if probe is None:
            return None
        if assigned_a < probe.to_a - 0.01:
            if abs(assigned_a - probe.from_a) > 0.01:
                # Something else moved the charger: the probe is void.
                self._battery_probe = None
            else:
                # Not written yet: the latest readings are the baseline it will be measured from.
                self._battery_probe = replace(
                    probe,
                    site_before=dict(site_a),
                    delivered_before=dict(delivered_a),
                    battery_before_a=battery_charge_a,
                )
            return None
        cfg = self._config
        step_a = probe.to_a - probe.from_a
        if max(delivered_a.values()) - probe.delivered_before_a >= min(
            cfg.min_delta_a, cfg.confirm_y * step_a
        ):
            self._battery_probe = None
            if (
                step_a < cfg.min_delta_a
                and self._state != "settling"
                and probe.site_before is not None
                and probe.delivered_before is not None
            ):
                # Shown, but too small for the step detection: settled and measured like any
                # step, so one the battery does not make room for is taken back.
                self._was_confirmed_before_settling = self._state == "confirmed"
                self._settle_delta_a = cfg.confirm_y * step_a
                self._state = "settling"
                self._t_step = now
                self._baseline_site = dict(probe.site_before)
                self._baseline_delivered = dict(probe.delivered_before)
                self._baseline_assigned = probe.from_a
                self._baseline_battery = probe.battery_before_a
                self._baseline_battery_idle = False
                return self._verdict(now, "hold", None, "settling_hold", False)
            # Shown: the ordinary rules from here.
            return None
        if probe.written_at is None:
            probe = self._battery_probe = replace(probe, written_at=now)
        assert probe.written_at is not None
        reason: YieldReason | None = None
        if self._over_allowance(site_a, limit_a):
            reason = "revert_over_allowance"
        elif now - probe.written_at > cfg.battery_probe_detect_s:
            reason = "revert_probe_not_seen"
        if reason is None:
            return self._verdict(now, "hold", None, "held_battery_probe_in_flight", False)
        self._enter_backoff(now)
        return self._verdict(now, "write", probe.from_a, reason, True)

    @staticmethod
    def _limit(observation: YieldObservation) -> dict[PhaseName, float] | None:
        if observation.limit_a is None:
            return None
        limit = {phase: observation.limit_a.get(phase) for phase in observation.phases}
        if any(value is None for value in limit.values()):
            return None
        return {phase: float(value) for phase, value in limit.items() if value is not None}

    def _real_excess(
        self, site_a: Mapping[PhaseName, float], limit_a: Mapping[PhaseName, float] | None
    ) -> bool:
        """Whether the site genuinely exceeds its limit, beyond the hysteresis and the band's widening for a low
        voltage (`_band_extra_a`). An unknown limit counts as excess, so nothing is held on a guess."""
        if limit_a is None:
            return True
        return any(
            site_a[phase] > limit_a[phase] + self._config.real_excess_a + self._band_extra_a.get(phase, 0.0)
            for phase in site_a
        )

    def _note_lowering(
        self,
        assigned_a: float,
        site_a: dict[PhaseName, float],
        delivered_a: dict[PhaseName, float],
        battery_charging: bool,
        limit_a: dict[PhaseName, float] | None,
        now: float,
    ) -> None:
        """Start a down-step verification when the assignment was lowered (not by this stepper)
        while the site sat at or above its limit and the battery charged. Always keeps the
        observation for the next call."""
        cfg = self._config
        previous = self._last_obs
        previous_assigned = self._last_assigned
        self._last_obs = (now, dict(site_a), dict(delivered_a))
        self._last_assigned = assigned_a
        if (
            previous is None
            or previous_assigned is None
            or not battery_charging
            or limit_a is None
            or self._down is not None
            or assigned_a >= previous_assigned - 0.5
            or assigned_a < cfg.min_current_a
            or (self._last_write_a is not None and abs(assigned_a - self._last_write_a) < 0.01)
        ):
            return
        _, site_before, delivered_before = previous
        if not all(
            phase in site_before and site_before[phase] >= limit_a[phase] - cfg.at_limit_tol_a
            for phase in limit_a
            if phase in site_a
        ):
            return
        self._down = _DownStep(now, previous_assigned, site_before, delivered_before)

    def _verify_down_step(
        self,
        now: float,
        assigned_a: float,
        site_a: dict[PhaseName, float],
        delivered_a: dict[PhaseName, float],
        limit_a: dict[PhaseName, float] | None,
        requested_a: float,
    ) -> YieldVerdict | None:
        """Measure a pending down step once the settle time has passed: if the site current did not
        fall by `down_absorb_fraction` of the car's decrease on the limiting phase, the battery
        took the freed current. Then the previous current is restored (a write), as far as the
        ceiling in force leaves room for the whole step on every phase: taking the freed current is
        no proof the battery gives it back, so until its yield is verified the fuse bounds the
        step back up as it bounds any other raise."""
        cfg = self._config
        down = self._down
        if down is None or now - down.t < cfg.settle_s:
            return None
        phases = tuple(site_a)
        limiting = max(phases, key=lambda phase: down.site_before.get(phase, 0.0))
        car_drop = down.delivered_before.get(limiting, 0.0) - delivered_a[limiting]
        if car_drop < cfg.down_min_car_drop_a:
            # The car has not followed: give it one more settle time, then forget the step.
            if now - down.t >= 2.0 * cfg.settle_s:
                self._down = None
            return None
        self._down = None
        site_drop = down.site_before.get(limiting, site_a[limiting]) - site_a[limiting]
        if site_drop >= cfg.down_absorb_fraction * car_drop:
            self._battery_absorbs = False
            return None
        self._battery_absorbs = True
        if self._real_excess(site_a, limit_a):
            return None
        room_a = min(self._ceiling_a() - site_a[phase] for phase in phases)
        target = min(requested_a, down.from_a, assigned_a + float(math.floor(max(0.0, room_a))))
        if target <= assigned_a:
            # No room under the ceiling for even one amp: the car is held where it is (step 5's
            # `held_at_limit_battery_absorbs`), not stepped back up.
            return None
        return self._verdict(now, "write", target, "down_step_absorbed_by_battery", False)

    def _battery_gave_way(
        self, before_a: float | None, after_a: float | None, rise_a: float
    ) -> bool:
        """Whether the battery's charge current fell by `confirm_y` of what the car's delivered
        current rose by (both per phase), so the grid stayed put because the battery gave way, not
        because something else did. Unknown on either side is not verified.
        """
        if before_a is None or after_a is None or rise_a <= 0.0:
            return False
        return _clamp01((before_a - after_a) / rise_a) >= self._config.confirm_y

    def _transient_step_back(
        self, now: float, assigned_a: float, excess_a: float
    ) -> YieldVerdict | None:
        """One over-ceiling sample while yield stepping is verified: a single urgent step back
        instead of the hard stop. `None` when the hard stop applies: not verified, a second
        consecutive sample, a large excess, too many recent transients, or no room above the floor.
        """
        cfg = self._config
        verified = self._state == "confirmed" or (
            self._state == "settling" and self._was_confirmed_before_settling
        )
        self._transient_times = [t for t in self._transient_times if now - t < cfg.transient_window_s]
        if (
            not verified
            or self._ceiling_hits != 1
            or excess_a > cfg.transient_excess_a
            or len(self._transient_times) >= cfg.transient_limit
            or assigned_a <= cfg.min_current_a
        ):
            return None
        target = max(cfg.min_current_a, assigned_a - max(1.0, self._last_step_a))
        if self._state == "settling":
            baseline = self._baseline_assigned
            if baseline is not None and cfg.min_current_a <= baseline < assigned_a:
                target = min(target, baseline)
            # The step in progress is abandoned; yield stays confirmed as it was.
            self._state = "confirmed"
        self._transient_times.append(now)
        self._next_step_at = now + cfg.settle_s + cfg.step_gap_s
        return self._verdict(now, "write", target, "transient_step_back", True)

    def _enter_backoff(self, now: float) -> None:
        """Start or restart backoff: doubles on each consecutive failure, capped at
        `backoff_max_s`; a confirm resets it (done in `observe`'s settling branch).
        """
        duration = self._next_backoff_s
        self._backoff_until = now + duration
        self._state = "backoff"
        self._battery_verified = False
        self._probe_verified = False
        self._battery_probe = None
        self._over_limit_steps = False
        self._next_backoff_s = min(duration * 2.0, self._config.backoff_max_s)

    def _reset_session(self) -> None:
        """The car stopped drawing: discard everything, including a step in progress."""
        self._state = "unknown"
        self._stable_site = None
        self._stable_delivered = None
        self._stable_assigned = None
        self._prev_delivered = None
        self._t_step = None
        self._baseline_site = None
        self._baseline_delivered = None
        self._baseline_assigned = None
        self._was_confirmed_before_settling = False
        self._settle_delta_a = None
        self._y = None
        self._y_at = None
        self._reference = None
        self._stable_battery = None
        self._baseline_battery = None
        self._stable_battery_idle = False
        self._baseline_battery_idle = False
        self._battery_verified = False
        self._probe_verified = False
        self._last_obs = None
        self._last_assigned = None
        self._last_write_a = None
        self._down = None
        self._battery_absorbs = False
        self._ceiling_hits = 0
        self._transient_times = []
        self._next_step_at = 0.0
        self._backoff_until = None
        self._next_backoff_s = self._config.backoff_initial_s
        self._battery_probe = None
        self._over_limit_steps = False

    def _verdict(
        self,
        now: float,
        action: YieldAction,
        current_a: float | None,
        reason: YieldReason,
        urgent: bool,
        battery_credit_a: float | None = None,
        reaches_request: bool = False,
    ) -> YieldVerdict:
        if action == "write":
            self._last_write_a = current_a
        y_age_s = None if self._y_at is None else now - self._y_at
        return YieldVerdict(
            action=action,
            current_a=current_a,
            reason=reason,
            urgent=urgent,
            state=self._state,
            y=self._y,
            y_age_s=y_age_s,
            reference_a=dict(self._reference) if self._reference is not None else {},
            battery_verified=self._battery_verified,
            battery_credit_a=battery_credit_a,
            reaches_request=reaches_request,
            yield_verified=self.yield_verified,
            battery_share_step=(
                self._share_step_active()
                and self._state != "backoff"
                and reason
                in (
                    "probe_step",
                    "held_battery_probe_in_flight",
                    "settling_hold",
                    "confirmed_after_settling",
                    "confirmed_step",
                )
            ),
        )


def _near_limit(site_a: Mapping[PhaseName, float], limit_a: Mapping[PhaseName, float] | None) -> bool:
    """Whether a phase is over its limit or within `PROTECTION_BAND_A` of it; with no limit known, taken as near."""
    if limit_a is None:
        return True
    return any(
        limit_a.get(phase) is None or limit_a[phase] - amps <= PROTECTION_BAND_A for phase, amps in site_a.items()
    )
