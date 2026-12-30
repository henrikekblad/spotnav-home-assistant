"""What a look reads for the executors: the executor of each instance, the plant's facts and role reads (a stored entity
where the registry lookup fails), and the inputs of a look, of a hand-back and of the export limit."""

from __future__ import annotations

import logging
from collections.abc import Mapping
import math
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ...const import CONF_CHARGER_ENTRY_IDS, SOLAR_PRIORITY_CAR_FIRST
from ...site.priority import solar_priority
from ...planning.grid_voltage import stored_voltage_between_phases_v
from ...site.measurement_problem import UNHEALTHY_STATES
from .. import gate
from ..commands import ACTION_CURTAIL_EXPORT, BrandControl, Phases, control_for
from ..executor import ExecInputs, Executor, RoleRead
from ..export_curtail import curtails
from ..facts import BatteryFacts
from ..plan_model import ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD, ACTION_SELF_CONSUME
from ..power_freeze import BatteryCommand, BatteryFreezeWatch, BatteryLook
from ..runtime import (
    package_plants, read_battery_facts, read_export_facts, read_role_reads, site_phase_total, site_signed_w,
)
from .const import ACTING_GRACE_S, ACTING_POLL_MARGIN_S, _UNSET
from .helpers import _answer_seen, _float, _state_of
from .io import stored_reads

_LOGGER = logging.getLogger(__package__)  # the shell's one logger, whichever of its modules logs


def acting_grace_s(control: BrandControl) -> float:
    """How long after a hand-back the plant's changes still count as SpotNav's own for this recipe (s):
    `ACTING_GRACE_S`, and for a recipe whose own command states read as another system's command while SpotNav acts
    on nothing (`BrandControl.command_role` with `own_states`: Solis's force, `runtime._foreign_command`) at least
    the longest time such a command ends in by itself (a device's dead-man or lease, `Expiry.window_s`) and a poll
    margin past it (`ACTING_POLL_MARGIN_S`). A stop that did not reach the plant leaves SpotNav's own command
    standing for that long at most, and one sighting of it as a foreign command locks the control for two days.
    Every other recipe keeps the shorter time: a longer one only delays the finding of a real outside change, and
    nothing of theirs is read as a foreign command by its mere state."""
    if control.command_role is None or not control.own_states:
        return ACTING_GRACE_S
    windows = [
        expiry.window_s for expiry in (control.expiry, *control.expiry_by_action.values())
        if expiry.kind in ("device_deadman", "device_lease") and expiry.window_s
    ]
    return max([ACTING_GRACE_S, *(window + ACTING_POLL_MARGIN_S for window in windows)])


class Inputs:
    """The reads and an executor's inputs. A mixin of `BatteryControl`, on its state."""

    #: The plan's slot as the last `_control_slot` gave it is its grid charge held under the cap (`gate.restricted`).
    _plan_charge_held = False

    if TYPE_CHECKING:
        # A Deye's time-of-use table (`tou.py`), on the same `BatteryControl` (seen by the type checker only).
        tou_owner: Any

        def _tou_facts(self, facts: BatteryFacts) -> BatteryFacts: ...

        # `BatteryControl`'s site and its look failures (`look.py`).
        site: Any

        def _look_failed(self, kind: str) -> None: ...

        # What the report allows on the plant (`report.py`) and whether its hold charges (`look.py`).
        def control_report(self, key: str | None = None) -> Mapping[str, Any] | None: ...

        def _supported(self, actions: frozenset[str]) -> frozenset[str]: ...

        def _export_needs(self) -> tuple[bool, bool]: ...

        def _hold_charges(self) -> bool: ...

        # The recipe variant of the loaded integration release (`per_phase.py`), and its timed command's lapse as
        # the integration tells it (`expiry.py`).
        def recipe_name(self, control: BrandControl | None) -> str: ...

        def _lease_lapsed(self, now: datetime, control: BrandControl) -> bool: ...

    # `BatteryControl`'s own, which this mixin works on.
    hass: HomeAssistant
    #: The frozen battery-reading rule (`battery/power_freeze.py`).
    battery_freeze: BatteryFreezeWatch

    # ---- reads

    def _executor(self) -> Executor | None:
        """The battery's executor, built on first use, running the recipe variant of the integration's loaded
        release (`recipe_name`): as it is built, and changed to it once it holds nothing (`Executor.use_recipe`), so
        control, the routine and a person's hardware test all write by the same recipe."""
        if self.executor is None:
            self.facts = self._read_facts()
            control = control_for(self.facts.control_brand)
            if control is None:
                return None
            control = control.with_recipe(self.recipe_name(control))
            self.executor = Executor(control, watchdog_s=self._watchdog_s)
        elif self.executor.control.recipe_variants or self.executor.control.recipe:
            self.executor.use_recipe(self.recipe_name(self.executor.control))
        return self.executor

    def _battery_power(self) -> tuple[float | None, float | None]:
        """The battery's power (kW, + charge) and how old the reading is (s): its value's age or its last report's,
        whichever is newer. The age is `None` (never fresh) while the reading is taken for frozen
        (`battery/power_freeze.py`)."""
        host: Any = self  # `BatteryControl`, whose site and look record this mixin reads
        reading = host.site.battery_aggregate_power()
        if reading is None or reading.value is None:
            return None, None
        power_kw = reading.value / 1000.0
        ages = [age for age in (reading.age_s, reading.report_age_s) if age is not None]
        try:
            frozen = self._observe_battery_freeze(power_kw)
        except Exception:  # noqa: BLE001 - the rule only ever takes a reading away, never holds a look up
            host._look_failed("battery_freeze")
            frozen = False
        return power_kw, None if frozen or not ages else min(ages)

    def _battery_command(self) -> BatteryCommand | None:
        """SpotNav's command to the battery as power (`power_freeze.BatteryCommand`): a grid charge's rate or a
        sale's, run and read back, bounded by the limits the plant reads that way; `None` for anything else."""
        executor = self.executor
        state = None if executor is None else executor.state
        if state is None or state.phase != "active" or state.pending is not None or state.rate_kw <= 0:
            return None
        facts = self.facts
        if state.action == ACTION_GRID_CHARGE:
            limits = (facts.rated_charge_kw, facts.bms_charge_kw, facts.inverter_charge_kw, facts.plant_max_kw)
            kw = state.rate_kw
        elif state.action == ACTION_EXPORT_DISCHARGE:
            limits = (facts.rated_discharge_kw, facts.inverter_discharge_kw, facts.plant_max_kw)
            kw = -state.rate_kw
        else:
            return None
        known = [limit for limit in limits if limit is not None and math.isfinite(limit) and limit > 0]
        return BatteryCommand(kw, min(known) if known else None)

    def _observe_battery_freeze(self, power_kw: float) -> bool:
        """Feed the frozen battery-reading rule one look (`battery/power_freeze.py`); whether the reading is frozen."""
        watch = self.battery_freeze
        host: Any = self
        site = host.site
        entity_ids = site.battery_entity_ids()
        changed, reports = site.reading_instants(entity_ids)
        was = watch.frozen
        frozen = watch.observe(
            dt_util.utcnow(),
            BatteryLook(
                changed_at=changed,
                reports=reports,
                power_kw=power_kw,
                command=self._battery_command(),
                soc_pct=self.facts.soc_pct,
                floor_pct=self.facts.reserve_soc_pct,
            ),
        )
        if frozen and not was:
            watch.log.note({"entities": list(entity_ids), "brand": self.facts.brand})
            _LOGGER.warning(
                "SpotNav battery: its power reading (%s) has not changed while SpotNav's command moved; it is taken "
                "as stale until it changes (episode %d)", ", ".join(entity_ids), watch.episodes,
            )
        elif was and not frozen:
            _LOGGER.info("SpotNav battery: its power reading changes again; used again")
        return frozen

    def _read_facts(self) -> BatteryFacts:
        power_kw, _age = self._battery_power()
        return self._tou_facts(
            self._with_outside(read_battery_facts(self.hass, self.site.config, power_kw, self.found_states()))
        )

    def _with_outside(self, facts: BatteryFacts) -> BatteryFacts:
        """A battery the site's outside-control watch marks is another system's: every look refuses it. A level or
        power no battery can have is the last good one, then unknown, as the shadow reads it (`plausible`)."""
        battery_shadow = getattr(self.site, "battery_shadow", None)
        return facts if battery_shadow is None else battery_shadow.with_outside(battery_shadow.plausible(facts))

    def found_states(self) -> dict[str, str]:
        """The states the battery's executor found before it first wrote, by entity id (`Executor.found_states`)."""
        executor = self.executor
        return {} if executor is None else executor.found_states()

    def acting(self) -> bool:
        """Whether this path acts on the battery or the export limit now (its writes are no one else's), and for
        a while after a hand-back (`acting_grace_s`: `ACTING_GRACE_S`, longer for a recipe whose own command can
        stand until its dead-man ends it): a plant's sensors can show SpotNav's own last writes a poll or two late; and
        while a snapshot is still held (a hand-back that failed), whose leftover command is SpotNav's own.
        A Deye's time-of-use table SpotNav owns (`tou.py`) is its own acting too: its grid charges and sales are no
        one else's behaviour."""
        now = dt_util.now()
        owner = self.tou_owner
        if owner is not None and owner.phase == "owning":
            return True
        for executor in (self.executor, self.export_executor):
            if executor is None:
                continue
            state = executor.state
            if state.phase in ("active", "restoring") or state.holds_snapshot:
                # A snapshot still held: a hand-back that could not write the plant back, whose command left standing
                # is SpotNav's own (as `export_inputs`' `sibling_active` counts it).
                return True
            grace_s = acting_grace_s(executor.control)
            if state.released_at is not None and 0 <= (now - state.released_at).total_seconds() < grace_s:
                return True
        return False

    def _export_executor(self) -> Executor | None:
        if self.export_executor is None:
            control = read_export_facts(self.hass, self.site.config)[2]
            if control is None:
                return None
            self.export_executor = Executor(control, watchdog_s=self._watchdog_s)
        return self.export_executor

    def _sell_now(self, now: datetime) -> float | None:
        if self._sell_source is not None:
            return self._sell_source(now)
        return self.site.battery_shadow.plan.sell_at(now)

    def export_inputs(
        self, now: datetime, control: BrandControl, *, stopping: str | None = None, action: str | None = None
    ) -> ExecInputs:
        """The export limit's look: the plant's facts and control, the site's measurement, the action (`action`, or
        from the sell price now), and the battery path's writes today (the cap is shared)."""
        self._follow_renames()
        facts, reads, _control = read_export_facts(self.hass, self.site.config)
        executor = self.export_executor
        if executor is not None:
            self._held_reads(executor, reads)
        result = self.site.result
        headrooms = [value for value in result.phase_headroom_a.values() if value is not None]
        battery = self.executor
        # SpotNav's own battery control on the same plant: its Remote EMS is not the plant's own management, also
        # while it hands back (Remote EMS goes off last) or keeps a snapshot it could not restore yet.
        sibling_active = battery is not None and battery.state.brand == control.brand and (
            battery.state.phase in ("active", "restoring") or battery.state.holds_snapshot
        )
        if action is None:
            action = ACTION_CURTAIL_EXPORT if curtails(self._sell_now(now)) else ACTION_SELF_CONSUME
        return ExecInputs(
            now=now,
            facts=self._with_outside(facts),
            reads=reads,
            action=action,
            measurement_ok=result.state not in UNHEALTHY_STATES and result.state != "not_configured",
            headroom_a=min(headrooms) if headrooms else None,
            volts_between_phases=stored_voltage_between_phases_v(self.site.config),
            stopping=stopping,
            failed=self._export_failed,
            timed_out=self._export_timed_out,
            other_writes_today=0 if battery is None or battery.state.day != now.date().isoformat()
            else battery.state.writes_today,
            grid_import_kw=self.export.grid_kw(),
            sibling_active=sibling_active,
            takeover=self.options().ai_takeover_ack,
            excused_import_kw=self.export.excused_kw(),
        )

    def _grid_import_kw(self) -> float | None:
        """The site's grid power (kW, + import) from its signed phase powers, `None` when one is not known."""
        signed = site_signed_w(self.site)
        if not signed or not all(value is not None and math.isfinite(value) for value in signed):
            return None
        return sum(signed) / 1000.0  # type: ignore[arg-type]

    def _reads(self, control: BrandControl) -> dict[str, RoleRead]:
        self._follow_renames()
        reads = read_role_reads(self.hass, self.site.config, control)
        executor = self.executor
        if executor is not None:
            self._held_reads(executor, reads)
        return reads

    def _held_reads(self, executor: Executor, reads: dict[str, RoleRead]) -> None:
        """Each control the executor holds is read by the entity it holds (`ExecState.entities`), which is the one it
        writes: after a restart also where the registry lookup finds nothing, and where the lookup finds another
        entity for the role (another plant of the brand chosen while the first is still held), so the first plant is
        never taken for handed back on the second one's reading."""
        for name, entity_id in executor.state.entities.items():
            found = reads.get(name)
            if found is not None and found.entity_id == entity_id:
                continue
            state = self.hass.states.get(entity_id)
            reads[name] = RoleRead(entity_id=entity_id, state=_state_of(executor.control, name, state),
                                   found=state is not None, enabled=state is not None,
                                   step=None if state is None else _float(state.attributes.get("step")),
                                   minimum=None if state is None else _float(state.attributes.get("min")),
                                   maximum=None if state is None else _float(state.attributes.get("max")),
                                   device_id=executor.state.device_id,
                                   answer_seen=_answer_seen(executor.control, name, state))

    def inputs(
        self, now: datetime, control: BrandControl, *, stopping: str | None = None, slot: Any = _UNSET,
        plan: bool | None = None,
    ) -> ExecInputs:
        """The battery's look with `slot` as the action (by default what control runs now). `plan`: the slot is the
        plan's (by default when none is given), whose grid charge may then be held where it cannot run
        (`_hold_allowed`)."""
        power_kw, age_s = self._battery_power()
        self.facts = facts = self._with_outside(read_battery_facts(self.hass, self.site.config, power_kw, self.found_states()))
        result = self.site.result
        headrooms = [value for value in result.phase_headroom_a.values() if value is not None]
        try:
            grid_import_kw = self._grid_import_kw()
        except Exception:  # noqa: BLE001 - unknown: the grid charge then counts none of its own import back
            self._look_failed("grid_import")
            grid_import_kw = None
        # What the house needs beyond the sun now (kW): the grid's import less what the battery takes from it, for
        # judging a discharge to the house.
        house_deficit_kw = (
            None if grid_import_kw is None or facts.power_kw is None else max(grid_import_kw - facts.power_kw, 0.0)
        )
        config = self.site.config
        options = self.options()
        if plan is None:
            plan = slot is _UNSET
        if slot is _UNSET:
            slot = self._control_slot(now, options)
        car_first, car_held = self._shedding(now, config)
        phase_caps: Phases | None = None
        hold_cap = 0.0
        hold_fallback = False
        # The plan's grid charge already held under the cap (`_control_slot`): the executor's dwell counts from it.
        shell_held = plan and slot is not None and slot[0] == ACTION_HOLD and self._plan_charge_held
        if slot is not None and slot[0] == ACTION_GRID_CHARGE:
            hold_fallback = plan and self._hold_allowed(options)
            # Where the charge cannot run: held where the plan may be (`ExecInputs.hold_fallback`), else handed back.
            stopped = (ACTION_HOLD if hold_fallback else ACTION_SELF_CONSUME, 0.0, slot[2])
            # The cap of the control that will run it, again: a slot capped for a charge per phase is never run as
            # the balanced one above the balanced cap (the control changes only while it holds nothing).
            cap, phase_caps = self._charge_limits(now, options, phased=control.phased)
            if cap is not None and slot[1] > cap:
                slot = (slot[0], cap, slot[2]) if cap >= gate.MIN_RATE_KW else stopped
                shell_held = slot[0] == ACTION_HOLD
                phase_caps = phase_caps if cap >= gate.MIN_RATE_KW else None
            soft = self._soft_charge_kw(now, grid_import_kw, facts.power_kw)
            if slot[0] == ACTION_GRID_CHARGE and soft is not None and slot[1] > soft:
                # Don't add's live guard (plan power_tariff_3_1_design §3.7): the grid charge never lifts the running
                # hour (or quarter) above the soft level; below the least rate it stops, as under the cap above.
                # A plant that charges at its own fixed rate cannot be lowered: it stops. Handed back, never held:
                # the battery then covers the house, which keeps the import under the level a hold would add to.
                runs = soft >= gate.MIN_RATE_KW and not control.fixed_charge
                slot = (slot[0], soft, slot[2]) if runs else (ACTION_SELF_CONSUME, 0.0, slot[2])
                if not runs:
                    phase_caps = None
                elif phase_caps is not None:
                    share = soft / max(sum(phase_caps), soft)
                    phase_caps = (phase_caps[0] * share, phase_caps[1] * share, phase_caps[2] * share)
        if slot is not None and control.hold_surplus is not None and (
            slot[0] == ACTION_HOLD or (slot[0] == ACTION_GRID_CHARGE and hold_fallback)
        ):
            # A hold that follows the sun leaves a charge limit standing, a grid charge once the sun goes: the
            # balanced grid charge's HA-down cap bounds it (none where the plant's import limit guards the fuse). Also
            # for the plan's grid charge, which the executor may hold (`hold_fallback`).
            cap, _caps = self._charge_limits(now, options, phased=False)
            hold_cap = math.inf if cap is None else cap
        # A recipe whose targets per phase are the grid's reads the plant's power per phase at its own point: the
        # load behind the point less the power at it.
        grid_phases = self._grid_phases()
        behind, point = grid_phases if grid_phases is not None else (None, None)
        spec = control.phase_control
        if spec is not None and spec.behind is not None and spec.point is not None:
            plant_phase_kw = None if behind is None or point is None else (
                behind[0] - point[0], behind[1] - point[1], behind[2] - point[2]
            )
        else:
            plant_phase_kw = self._plant_phase_kw(now)
        return ExecInputs(
            now=now,
            facts=facts,
            reads=self._reads(control),
            phase_caps_kw=phase_caps,
            hold_charge_cap_kw=hold_cap,
            hold_fallback=slot is not None and (
                (slot[0] == ACTION_GRID_CHARGE and hold_fallback) or (slot[0] == ACTION_HOLD and shell_held)
            ),
            phase_headroom_a=self._phase_headroom_a(),
            plant_phase_kw=plant_phase_kw,
            plant_phases_mapped=self._phases_mapped(),
            phase_behind_kw=behind,
            phase_point_kw=point,
            grid_phase_kw=self._grid_phase_kw() if result.state not in UNHEALTHY_STATES else None,
            action=None if slot is None else slot[0],
            rate_kw=0.0 if slot is None else slot[1],
            slot_end=None if slot is None else slot[2],
            battery_age_s=age_s,
            measurement_ok=result.state not in UNHEALTHY_STATES and result.state != "not_configured",
            headroom_a=min(headrooms) if headrooms else None,
            charge_margin_a=self.charge_margin_a(now),
            charge_phases=self._plant_phases(control),
            site_phases=site_phase_total(self.site),
            output_balanced=control.balanced_output,
            volts_between_phases=stored_voltage_between_phases_v(config),
            grid_import_kw=grid_import_kw,
            # The fast shedding order (`gate.battery_yields`): the battery's grid charge before the car, the car
            # first when its departure has room; "battery first" backs the car off first.
            car_first=car_first,
            car_held=car_held,
            house_deficit_kw=house_deficit_kw,
            stopping=stopping,
            failed=self._failed,
            timed_out=self._timed_out,
            other_writes_today=self._export_writes_today(now),
            takeover=options.ai_takeover_ack,
            own_import_a=self._own_import_a(control_for(self.facts.control_brand), live=True),
            plants=package_plants(self.hass, config, control),
            lease_lapsed=self._lease_lapsed(now, control),
        )

    def _hold_allowed(self, options: gate.Options) -> bool:
        """Whether the plan's grid charge may be held where it cannot run: the report allows a hold on this plant
        (`gate.allowed_actions`, the recipe's own, `_supported`) and the hold does not itself charge at the plant's
        fixed rate (`_hold_charges`)."""
        needs_charge, needs_sale = self._export_needs()
        allowed = self._supported(gate.allowed_actions(
            self.control_report(), options, export_needs_charge=needs_charge, export_needs_sale=needs_sale,
        ))
        return ACTION_HOLD in allowed and not self._hold_charges()

    def _soft_charge_kw(
        self, now: datetime, grid_import_kw: float | None, battery_kw: float | None
    ) -> float | None:
        """The most the battery's grid charge may take under don't add's soft level now (kW): what the rest of the
        period may still import on average (`SiteCapacityController.soft_level_rate_kw`) less what the site imports
        without the battery (the grid's import less the battery's own power, charging positive; a sun surplus leaves it
        more, so the sun's surplus may still be stored). `None` where the soft level holds nothing, or the grid or
        the battery is not read now (the fuse's caps alone then, as before)."""
        if grid_import_kw is None or battery_kw is None:
            return None
        try:
            rate = self.site.soft_level_rate_kw(now)
        except Exception:  # noqa: BLE001 - the soft level is money, never safety: no guard rather than no charge
            self._look_failed("soft_level")
            return None
        if rate is None:
            return None
        return max(0.0, rate - (grid_import_kw - battery_kw))

    def _shedding(self, now: datetime, config: dict[str, Any]) -> tuple[bool, bool]:
        """`(car_first, car_held)` for the executor: whether the battery's grid charge yields to a held car, and
        whether load balancing holds one back now. When the chargers cannot be read: the battery yields and no car
        counts as held (the cautious side: the grid charge never takes the car's room)."""
        try:
            held = [
                charger for charger in config.get(CONF_CHARGER_ENTRY_IDS) or []
                if self.site.load_balancing_limit(charger)[0] is not None
            ]
        except Exception:  # noqa: BLE001 - a part of the site that raises must not stop the battery's look
            self._look_failed("held_cars")
            return True, False
        car_first = solar_priority(config) == SOLAR_PRIORITY_CAR_FIRST
        room = False
        if held and car_first:
            try:
                room = self._held_cars_have_room(now, held)
            except Exception:  # noqa: BLE001 - no room known: the car is not shed first
                self._look_failed("held_cars_room")
        return gate.battery_yields(car_first, room), bool(held)

    def _hand_back_inputs(self, now: datetime, executor: Executor, stopping: str | None) -> ExecInputs:
        """The battery's look for a hand-back: the full one, or the fewest reads when a part of it raises (a hand-back
        must never wait for the rest of the site)."""
        try:
            return self.inputs(now, executor.control, stopping=stopping, slot=None)
        except Exception:  # noqa: BLE001 - handed back on what can still be read
            self._look_failed("hand_back_inputs")
            return self._minimal_inputs(now, executor, stopping)

    def _minimal_inputs(self, now: datetime, executor: Executor, stopping: str | None) -> ExecInputs:
        """The fewest reads a hand-back needs: the battery's facts (the last ones when they cannot be read), the
        controls' states and the reason; the site's measurement counts as unknown."""
        try:
            power_kw, age_s = self._battery_power()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("minimal_inputs: ignored failure", exc_info=True)
            power_kw, age_s = None, None
        try:
            self.facts = facts = self._with_outside(read_battery_facts(self.hass, self.site.config, power_kw, self.found_states()))
        except Exception:  # noqa: BLE001
            _LOGGER.debug("minimal_inputs: ignored failure", exc_info=True)
            facts = self.facts
        try:
            reads = self._reads(executor.control)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("minimal_inputs: ignored failure", exc_info=True)
            reads = stored_reads(self.hass, executor)
        try:
            takeover = self.options().ai_takeover_ack
        except Exception:  # noqa: BLE001
            _LOGGER.debug("minimal_inputs: ignored failure", exc_info=True)
            takeover = False
        return ExecInputs(
            now=now, facts=facts, reads=reads, battery_age_s=age_s, measurement_ok=False, stopping=stopping,
            failed=self._failed, timed_out=self._timed_out, takeover=takeover,
        )

    def _export_hand_back_inputs(self, now: datetime, executor: Executor, stopping: str | None) -> ExecInputs:
        """The export limit's look for a hand-back (no sell price needed), the fewest reads when a part raises."""
        try:
            return self.export_inputs(now, executor.control, stopping=stopping, action=ACTION_SELF_CONSUME)
        except Exception:  # noqa: BLE001 - handed back on what can still be read
            self._look_failed("export_hand_back_inputs")
        try:
            facts, reads, _control = read_export_facts(self.hass, self.site.config)
            facts = self._with_outside(facts)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("export_hand_back_inputs: ignored failure", exc_info=True)
            facts, reads = BatteryFacts(brand=executor.state.brand), {}
        reads = {**stored_reads(self.hass, executor), **reads}
        return ExecInputs(now=now, facts=facts, reads=reads, measurement_ok=False, stopping=stopping,
                          failed=self._export_failed, timed_out=self._export_timed_out)
