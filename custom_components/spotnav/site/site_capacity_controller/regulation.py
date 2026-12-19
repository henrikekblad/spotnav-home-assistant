"""The regulator's inputs and decisions: one request per charger (its phases, its current, its priority, a start's or a
raise's credit), the decisions allocated on the latest result with the import target min-ed in, which chargers active
control governs and whether it may write, a charger's minimum and floor, and what load balancing holds a charger to
and why."""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from datetime import datetime
from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import (
    CONF_CHARGER_PRIORITY,
    DEFAULT_CHARGER_PRIORITY,
    CONF_ACTIVE_CONTROL_ENABLED,
    CONF_CHARGER_ENTRY_IDS,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_MEASUREMENT_MODE,
    CONF_MAX_AGE_S,
    CONF_PHASE_WIRING,
    DEFAULT_MAX_AGE_S,
    MEASUREMENT_MODE_DERIVED,
    MEASUREMENT_MODE_DIRECT,
)
from ..priority import charger_rank
from ..import_target import ACTION_HELD
from ...core.electric import PHASE_V
from ...runtime import controller_for
from ..measurement_source import source_from_dict
from ..regulator import (
    rate_limit_margin_a,
    allocate_regulator_decisions,
    confirmed_direction,
    DEFAULT_HELP_MARGIN_FACTOR,
    DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS,
    DEFAULT_ZERO_MARGIN_W,
    direction_phases,
    DirectionClass,
    RegulatorDecision,
)
from ..site_capacity import (
    ACTIVE_CONTROL_READY,
    ChargerRequest,
    flat_zero_aged_by_report,
    PhaseBasis,
    PhaseName,
    PHASES,
    resolve_worst_case_phases,
    SiteCapacityResult,
)
from .decide.regulation import (
    battery_charging,
    charger_floor_a,
    held_still_proposal,
    limit_cause,
    minimum_setpoint,
    requested_current_a,
    TargetHold,
    tightest_margin_a,
)
from .const import (
    LIMIT_AT_FUSE_MARGIN_A, LIMIT_BATTERY_CHARGING_W, LIMIT_CAUSE_BATTERY_SHARES_FUSE, LIMIT_CAUSE_HOUSE_CONSUMPTION,
    LIMIT_CAUSE_IMPORT_TARGET, LIMIT_CAUSE_MEASUREMENT_LOST, REASON_HELD_STILL_NO_RAISE, START_CREDIT_RAISE_TOLERANCE_A,
    TARGET_NOT_APPLIED_ERROR,
)

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class Regulation(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    @staticmethod
    def _is_commandable_charger(charger_controller: object) -> bool:
        """The predicate active control gates each write on.

        Commandable means a loaded `ChargingController` that opted in to a way of setting its
        current (`ChargingController.is_commandable`: OCPP's `ChangeConfiguration`, or an adapter
        that can set one). `capability_snapshot` reports the same notion as `active_available`, so
        the two must agree. Not the same as `charger_has_current_control`, which only says a
        current-limit entity exists.
        """
        return charger_controller is not None and charger_controller.is_commandable

    @staticmethod
    def _write_margin_a(charger_controller: object) -> float:
        """The room a write to this charger keeps free below the fuse (`regulator.rate_limit_margin_a`): a charger
        that takes the next current write only after its policy's interval cannot be lowered in it, once it was
        stopped for that within the last week. Only a charger whose current SpotNav sets (`is_commandable`)."""
        if charger_controller is None or getattr(charger_controller, "is_commandable", False) is not True:
            return 0.0
        adapter = getattr(charger_controller, "adapter", None)
        policy = getattr(adapter, "policy", None)
        interval = getattr(policy, "min_interval_s", None)
        if not isinstance(interval, (int, float)) or isinstance(interval, bool):
            return 0.0
        confirms = getattr(getattr(adapter, "current", None), "confirms_must_lower", False) is True
        last_stop = getattr(charger_controller, "rate_limited_stop_at", None)
        return rate_limit_margin_a(
            float(interval),
            last_stop_at=last_stop if isinstance(last_stop, datetime) else None,
            now=dt_util.utcnow(),
            confirms_must_lower=confirms,
            phase_v=PHASE_V,
        )

    @staticmethod
    def _is_switch_only_charger(charger_controller: object) -> bool:
        """A loaded charger SpotNav can start and stop but whose current it cannot set
        (`ChargingController.is_switch_only`): load balancing pauses and resumes it whole, at its switched current."""
        return charger_controller is not None and getattr(charger_controller, "is_switch_only", False) is True

    def _is_governed_charger(self, charger_controller: object) -> bool:
        """Whether active control acts on this charger at all: one whose current it sets, or one it can only pause."""
        return self._is_commandable_charger(charger_controller) or self._is_switch_only_charger(charger_controller)

    def _assigned_current_a(self, charger_entry_id: str, min_current_a: float) -> float | None:
        """What this charger was last set to, by the site's own record of its last write (`ChargerRequest.
        assigned_current_a`): `None` with none on record (a first write) or a pause (below its minimum)."""
        damper = self._dampers.get(charger_entry_id)
        written = None if damper is None else damper.last_written_a
        if written is None or written < min_current_a:
            return None
        return float(written)

    def charger_allowed_a(self, charger_entry_id: str) -> float | None:
        """What this charger may draw per phase if nothing writes it again (A): what load balancing last wrote to it,
        else what SpotNav asked of it or its current limit reads (`resolve_current`); `None` when neither is known.
        A charger keeps its last current when Home Assistant stops (the home battery's HA-down grid charge cap)."""
        damper = self._dampers.get(charger_entry_id)
        if damper is not None and damper.last_written_a is not None:
            return float(damper.last_written_a)
        charger = controller_for(self.hass, charger_entry_id)
        amps = None if charger is None else charger.resolve_current().amps
        return None if amps is None else float(amps)

    def load_balancing_limit(self, charger_entry_id: str) -> tuple[float | None, str | None]:
        """`(limit_a, cause)` while active control holds this charger below what it asked for, else
        `(None, None)`. `limit_a` is the current it was last given; `cause` is the battery sharing
        the fuse, house consumption, the site's measurement lost (`limit_a` is then the charger's minimum), the
        site's import target (`_hold_to_import_target`), or `None` when it is not known.
        """
        decision = self.regulator_decisions.get(charger_entry_id)
        damper = self._dampers.get(charger_entry_id)
        if decision is None or damper is None or not self._active_control_allowed():
            return None, None
        if self._is_switch_only_charger(controller_for(self.hass, charger_entry_id)):
            # Nothing is ever applied to its current: it runs whole or is paused (`balancing_pause`).
            return None, None
        if self._measurement_lost_due(charger_entry_id, self.result) is not None:
            # Held at its minimum until the measurement is back, whatever it asked for.
            return self._minimum_setpoint(charger_entry_id), LIMIT_CAUSE_MEASUREMENT_LOST
        share = self._target_shares.get(charger_entry_id)
        # The import target, not the fuse, holds it where the hour's budget leaves it no more.
        return limit_cause(
            assigned_a=damper.last_written_a,
            minimum_a=self._minimum_setpoint(charger_entry_id),
            target=TargetHold(
                lowered=charger_entry_id in self._target_lowered,
                held_cap_a=share.cap_a if share is not None and share.action == ACTION_HELD else None,
            ),
            requested_a=next((basis.requested_current_a for basis in decision.basis.values()), None),
            margins_a=[self.result.measured_margin_a.get(phase) for phase in decision.basis],
            battery_charging=battery_charging(self.battery_aggregate_power(), LIMIT_BATTERY_CHARGING_W),
            at_fuse_margin_a=LIMIT_AT_FUSE_MARGIN_A,
            causes=(LIMIT_CAUSE_IMPORT_TARGET, LIMIT_CAUSE_BATTERY_SHARES_FUSE, LIMIT_CAUSE_HOUSE_CONSUMPTION),
        )

    def active_control_writes(self, charger_entry_id: str) -> bool:
        """Whether the active-control pass writes this charger's requested current at all: active control on, a
        site that knows the direction on every phase the charger may draw on (a derived site, or a direct one whose
        signed current is confirmed there; the regulator decides nothing elsewhere, `phase_direction_unknown`), its
        own measured current configured, and a charger it can command. An "Automatic" single-phase charger counts: the regulator
        reckons it on its followed or worst phase. Wherever it does not, the sun writes its own current
        (`execution/solar_execution.py`); wherever it does, it stays the only writer. On a direct site the direction
        is the one the charge started with (`_update_charge_writers`), so the writer does not change mid-charge.
        Whoever writes, a charge on a phase whose direction is not known is still lowered on an overload by |I| and
        raised again within the room |I| leaves, never above its request (`regulator.magnitude_decision`): that
        path judges the fuse on the magnitude alone and writes nothing the writer did not ask for.
        """
        if not self._active_control_allowed():
            return False
        if not self._writer_direction_known(charger_entry_id):
            return False
        wiring = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        if source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE)) is None:
            return False
        return self._is_commandable_charger(controller_for(self.hass, charger_entry_id))

    def _writer_direction_known(self, charger_entry_id: str) -> bool:
        """`_direction_known_for`, except on a direct site in a charge, where it is what it was when the charge
        started."""
        held = self._direction_at_charge_start.get(charger_entry_id)
        if held is not None and self._in_charge(charger_entry_id):
            return held
        return self._direction_known_for(charger_entry_id)

    def _in_charge(self, charger_entry_id: str) -> bool:
        """Whether this charger is in a charge: charging, a start of ours on its way, or paused by load balancing
        (the charge goes on once there is room). Ends when the charger stops or the car is unplugged."""
        charger_controller = controller_for(self.hass, charger_entry_id)
        if charger_controller is None:
            return False
        return bool(
            charger_controller.charging or charger_controller.start_pending or charger_controller.paused_by_balancing
        )

    def _update_charge_writers(self) -> None:
        """On a direct site, note for each charger whose charge just started whether its direction is known now,
        and forget it for a charger no longer in a charge. A charge that started with the sun writing its current
        keeps the sun as its writer, and the regulator's full rules off it, even once its phases are confirmed; one
        that started with active control keeps active control, which falls back to the magnitude's rules if a
        confirmation is withdrawn (a lowering on an overload by |I|, a raise within the room |I| leaves) rather
        than handing the charge to the sun."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DIRECT:
            self._direction_at_charge_start.clear()
            return
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            if not self._in_charge(charger_entry_id):
                self._direction_at_charge_start.pop(charger_entry_id, None)
            elif charger_entry_id not in self._direction_at_charge_start:
                self._direction_at_charge_start[charger_entry_id] = self._direction_known_for(charger_entry_id)

    def _direction_known_for(self, charger_entry_id: str) -> bool:
        """Whether the latest result knows the direction on every phase this charger may draw on
        (`regulator.direction_phases`), as the regulator requires before deciding on it."""
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DERIVED:
            return True
        if mode != MEASUREMENT_MODE_DIRECT:
            return False
        request = next(
            (request for request in self._build_requests() if request.charger_entry_id == charger_entry_id), None
        )
        if request is None:
            return False
        sources = self.result.phase_direction_source
        return all(sources.get(phase) for phase in direction_phases(request))

    def _active_control_allowed(self) -> bool:
        """Both gates: the compile-time `ACTIVE_CONTROL_READY` and this site's
        `CONF_ACTIVE_CONTROL_ENABLED` option (off by default). They are independent so neither alone
        can move a charger.
        """
        return bool(ACTIVE_CONTROL_READY) and bool(
            self.config.get(CONF_ACTIVE_CONTROL_ENABLED, False)
        )

    def _minimum_setpoint(self, charger_entry_id: str) -> int | float:
        """The charger's minimum current in whole amps, never below the floor below which a write is a pause; a DC
        charger's floor (`_charger_floor_a`) as it is, not a whole ampere."""
        return minimum_setpoint(self._min_current_a(charger_entry_id), self._charger_floor_a(charger_entry_id))

    def _charger_floor_a(self, charger_entry_id: str) -> float:
        """The charger's own floor (`ChargingController.min_current_a`) where it is below the 6 A of an AC charger (a
        DC charger given a power, `execution/chargers/sigenergy.py`), else 6 A. Never above 6 A: a charger's floor
        only ever lowers what the site reckons as a charger's minimum.

        While the charger charges this is its running floor (`ChargingController.running_min_current_a`): for a DC
        charger whose running minimum is recorded (`sigenergy.EVDC_RUN_MIN_CONFIRMED`) the lower power it holds once
        charging, so load balancing lowers a running charge to it before it pauses, and the sun before it stops. A
        charger that does not charge reckons with its start floor, so a resume or a start still needs that."""
        charger = controller_for(self.hass, charger_entry_id)
        if charger is None:
            return charger_floor_a(None, None)
        return charger_floor_a(getattr(charger, "running_min_current_a", None), getattr(charger, "min_current_a", None))

    def charger_min_current_a(self, charger_entry_id: str) -> float:
        """The charger's minimum current: the wiring's, else its own floor (`_charger_floor_a`: 6 A, a DC charger's
        lowest power as a current per phase, or while it charges its running minimum where that is recorded). Below it
        the regulator pauses, the sun stops and the import target's hold pauses rather than lowers."""
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        configured = wiring.get("min_current_a")
        if configured is None:
            return self._charger_floor_a(charger_entry_id)
        return float(configured)

    def _min_current_a(self, charger_entry_id: str) -> float:
        return self.charger_min_current_a(charger_entry_id)

    def _most_restrictive_margin_by_charger(
        self, result: SiteCapacityResult
    ) -> dict[str, float | None]:
        """Each charger's tightest remaining margin in amps: the minimum across its own phases.

        `None` if its wiring is unknown or no phase has a usable margin, which the damper reads as
        hold.
        """
        return {
            request.charger_entry_id: tightest_margin_a(request.phases_used() or (), result.measured_margin_a)
            for request in self._build_requests()
        }

    def _build_requests(self, *, credit: bool = True, resolve: bool = True) -> list[ChargerRequest]:
        """One request per charger; with `credit`, a charger just started is credited with the draw the latest
        result shows it took (`_credited_measurements`). A read: the credits are reckoned as the next decision would
        reckon them, and none is ended, stamped or recorded (`_with_credits(commit=False)`); only the decision itself
        (`_compute_regulator_decisions`) moves them, so their timeline never depends on when the site was read.

        An "Automatic" single-phase charger (no phase chosen) is on the phase its own measured current shows it
        drawing on (`_followed_phase`), else, with `resolve`, on the phase with the least headroom in the latest
        result (`resolve_worst_case_phases`)."""
        charger_entry_ids: list[str] = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        requests: list[ChargerRequest] = []
        for order, charger_entry_id in enumerate(charger_entry_ids):
            wiring = phase_wiring.get(charger_entry_id) or {}
            phases, phase = self.reckoned_phases(charger_entry_id)
            measured = self._read_charger_measured_current(wiring)
            basis: PhaseBasis = "chosen"
            requested = self._charger_requested_current(charger_entry_id)
            min_current_a = self._min_current_a(charger_entry_id)
            charger_controller = controller_for(self.hass, charger_entry_id)
            switch_only = self._is_switch_only_charger(charger_controller)
            if switch_only:
                # Reckoned at its whole switched current, never an unknown one: it draws all of it or nothing.
                switched = float(math.ceil(charger_controller.switched_current().amps - 1e-9))
                min_current_a = switched
                if requested is None or requested > 0:
                    requested = switched
                if measured is None:
                    measured = self._switched_measurement(charger_controller, phases, phase, switched)
            if phases != 1 and not switch_only:
                # A one-phase car on a charger wired for three phases: its flat 0 A on the other two phases is aged
                # by the charger's last report of them, not by the value, so the reading stays usable.
                measured = flat_zero_aged_by_report(measured, max_age_s)
            if phases == 1 and phase is None:
                phase = self._followed_phase(charger_entry_id, measured)
                basis = "measured" if phase is not None else "worst_case"
            request = ChargerRequest(
                charger_entry_id=charger_entry_id,
                requested_current_a=requested,
                phases=phases,
                phase=phase,
                min_current_a=min_current_a,
                measured_current_a=measured,
                priority=self.charger_priority(charger_entry_id),
                order=order,
                phase_basis=basis,
                switch_only=switch_only,
                write_margin_a=0.0 if switch_only else self._write_margin_a(charger_controller),
                known_idle=self._known_idle(charger_entry_id, charger_controller, measured),
                assigned_current_a=None if switch_only else self._assigned_current_a(charger_entry_id, min_current_a),
            )
            requests.append(request)
        latest: SiteCapacityResult | None = getattr(self, "result", None)
        if resolve and latest is not None:
            requests = resolve_worst_case_phases(requests, latest.measured_margin_a, self.site_phases)
        if not credit:
            return requests
        return self._with_credits(requests, commit=False)

    def _with_credits(self, requests: list[ChargerRequest], *, commit: bool = True) -> list[ChargerRequest]:
        """`requests` (built without the credit) with a charger just started, or just raised, credited
        (`_build_requests`). Without `commit` the credits' own state is left exactly as it was: what reckoning them
        ends, stamps or records is undone."""
        site_a = self.result.measured_phase_current_a
        if commit:
            credited = self._credited_measurements(requests, site_a)
            credited = {**credited, **self._raise_credited_measurements(requests, site_a, credited)}
        else:
            tables = (self._start_credits, self._credited_a, self._raise_credits, self._raise_credited_a)
            saved = [dict(table) for table in tables]
            try:
                credited = self._credited_measurements(requests, site_a)
                credited = {**credited, **self._raise_credited_measurements(requests, site_a, credited)}
            finally:
                for table, kept in zip(tables, saved, strict=True):
                    table.clear()
                    table.update(kept)
        return [
            replace(request, measured_current_a=credited[request.charger_entry_id])
            if request.charger_entry_id in credited
            else request
            for request in requests
        ]

    def charger_priority(self, charger_entry_id: str) -> str | int:
        """The charger's place in the site's order: its row in the site's priority list (0 the top,
        `site/priority.charger_rank`) once one is stored; until then its own `CONF_CHARGER_PRIORITY` as before,
        "normal" when none is stored or its entry is gone."""
        rank = charger_rank(self.config, charger_entry_id)
        if rank is not None:
            return rank
        entry = self.hass.config_entries.async_get_entry(charger_entry_id)
        if entry is None:
            return DEFAULT_CHARGER_PRIORITY
        return str(entry.data.get(CONF_CHARGER_PRIORITY) or DEFAULT_CHARGER_PRIORITY)

    def _compute_regulator_decisions(self) -> dict[str, RegulatorDecision]:
        """One regulator decision per associated charger on top of `self.result`
        (`site/regulator.py`); calls no service.

        `allocate_regulator_decisions` uses a shared remaining-headroom pool so chargers sharing a
        phase are not offered the same headroom.
        """
        config = self._build_config()
        voltage_by_phase: dict[PhaseName, float | None] = (
            {phase: config.derived.get(phase).voltage_v.value for phase in PHASES}
            if config.measurement_mode == MEASUREMENT_MODE_DERIVED and config.derived is not None
            else {
                # A direct site's signed current stands in for power at the nominal voltage it was multiplied by.
                phase: PHASE_V
                if self.result.phase_direction_source.get(phase) == "signed_current"
                else None
                for phase in PHASES
            }
        )
        confirmed_direction_by_phase: dict[PhaseName, DirectionClass | None] = {
            phase: confirmed_direction(
                list(self._direction_history[phase]), DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS
            )
            for phase in PHASES
        }
        self._update_charge_writers()
        # A charge on a phase whose direction is not known (never confirmed, lost meanwhile, or a charge that started
        # before it was), whoever started it, is decided on the measured magnitude (`regulator.magnitude_decision`):
        # lowered on an overload by |I|, raised within the room |I| leaves, never above its request. The one case this
        # does worse is a phase over the limit by export, which the car's draw was reducing; a direct site cannot
        # tell that from import, and the limit read on |I| is the fuse's own measure. A direct site's charge that
        # started without a known direction stays the sun's (or nobody's) to write: the regulator's full rules never
        # reach it, even once its phases are confirmed.
        in_charge = {
            charger_entry_id
            for charger_entry_id in (self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
            if self._in_charge(charger_entry_id)
        }
        not_ours = {
            charger_entry_id
            for charger_entry_id, known in self._direction_at_charge_start.items()
            if not known and charger_entry_id in in_charge
        }
        # Built once: the credited requests are the same requests with a start's credit applied.
        uncredited = self._build_requests(credit=False)
        credited = self._with_credits(uncredited)
        decisions = allocate_regulator_decisions(
            site_result=self.result,
            requests=credited,
            # A credited start or raise is judged on its own reading too: the credit never stands for a raise.
            own_measured_current_a={request.charger_entry_id: request.measured_current_a for request in uncredited},
            credit_raise_tolerance_a=START_CREDIT_RAISE_TOLERANCE_A,
            voltage_by_phase=voltage_by_phase,
            confirmed_direction_by_phase=confirmed_direction_by_phase,
            max_age_s=config.max_age_s,
            zero_margin_w=DEFAULT_ZERO_MARGIN_W,
            help_margin_factor=DEFAULT_HELP_MARGIN_FACTOR,
            increase_reserved_by_phase=self._solar_reserved_a() if not_ours else None,
            direction_unknown_in_charge=in_charge,
            direction_unknown_at_start=not_ours,
        )
        for request in credited:
            decision = decisions.get(request.charger_entry_id)
            if decision is not None and decision.reason == REASON_HELD_STILL_NO_RAISE:
                decisions[request.charger_entry_id] = self._held_still_kept(request, decision)
        try:
            return self._hold_to_import_target(decisions, credited, voltage_by_phase, config.max_age_s)
        except Exception:  # noqa: BLE001 - the import target never stands in the fuse's way: its decisions go as they are
            if not self._target_failed_logged:
                self._target_failed_logged = True
                _LOGGER.exception("SpotNav site %s: the import target could not be applied; nothing is held for it", self.entry_id)
            # What the hold decided on its last run, as its own start resets it (`_hold_to_import_target`): a plan
            # reads the inert and floor-limited chargers with no budget in force. The pauses and caps kept for their
            # hour stay; a later hour's budget drops them.
            self._target_budget = None
            self._target_shares = {}
            self._target_lowered = set()
            self._target_locked = set()
            self._target_raise_lock = {}
            self._target_write_wait = {}
            self._target_inert = {}
            self._target_floor_limited = set()
            self.shed_order.clear(dt_util.utcnow(), "error")
            self._target_not_applied = TARGET_NOT_APPLIED_ERROR
            self._note_target_state(TARGET_NOT_APPLIED_ERROR)
            return decisions

    def _held_still_kept(self, request: ChargerRequest, decision: RegulatorDecision) -> RegulatorDecision:
        """A raise refused on a still phase (`held_still_no_raise`) keeps what the charger was last written, never
        less: the regulator's "current" is what the car draws, which is 0 A for a charge just started (or below the
        written current while it ramps), and taking that would lower it, or pause it below its minimum. With no
        written current at or above the charger's minimum known, no decision (nothing is written, nothing paused), as
        for a phase that cannot be judged. Lowerings (an overload, the import target) still act on the kept value."""
        charger_controller = controller_for(self.hass, request.charger_entry_id)
        written = None if charger_controller is None else getattr(charger_controller.adapter, "last_current_a", None)
        kept = held_still_proposal(
            written_a=written, min_current_a=request.min_current_a, proposed=decision.proposed_current_a
        )
        return decision if kept == decision.proposed_current_a else replace(decision, proposed_current_a=kept)

    def _charger_requested_current(self, charger_entry_id: str) -> float | None:
        """How much this charger asks to draw, for capacity purposes.

        `0.0` when it is off or not loaded; otherwise `ChargingController.balancing_current()`
        (SpotNav's request, else the current-limit entity's setpoint, else, while it charges, the
        current it is reckoned at so it is regulated: never a guessed `0.0`, and never unknown for a
        charge that runs, which the regulator would otherwise leave unregulated). `None` only from a
        charger controller that cannot say.
        """
        charger_controller = controller_for(self.hass, charger_entry_id)
        # Off, and no start of ours on its way: it asks for nothing. A start the charger has not answered yet, or not
        # reported yet (`_start_on_its_way`), asks for what it was given, or the regulator would pause the start it is
        # waiting for, and leave a car it does not know of alone in an overload. So does a charger whose current
        # is set that waits on its own solar regulation (a Peblar on Pure solar): it begins drawing by itself when the
        # sun comes, so it keeps room for its current, and a pause for asking nothing would undo the hand-over and
        # spend the charger's pauses. A switch-only one there is the switched path's (`switched.py`).
        waits_on_own_solar = (
            charger_controller is not None
            and getattr(charger_controller, "on_own_solar", False) is True
            and getattr(charger_controller, "is_switch_only", False) is not True
        )
        on_its_way = charger_controller is not None and self._start_on_its_way(charger_entry_id, charger_controller)
        if charger_controller is None or (not charger_controller.charging and not on_its_way and not waits_on_own_solar):
            return requested_current_a(loaded=False, charging=False, start_pending=False, balancing_a=None)
        return requested_current_a(
            loaded=True,
            charging=charger_controller.charging,
            start_pending=on_its_way or waits_on_own_solar,
            balancing_a=charger_controller.balancing_current().amps,
        )
