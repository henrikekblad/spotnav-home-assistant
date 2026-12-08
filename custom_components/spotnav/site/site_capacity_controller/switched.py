"""Chargers that can only be switched on and off: their own draw, their draw per phase where the site does not measure
them, and their switched current learnt from their reading or from the site's step on an edge SpotNav made."""

from __future__ import annotations

from typing import Any, cast, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import CONF_CHARGER_ENTRY_IDS, CONF_MAIN_FUSE_A, CONF_MAX_AGE_S, CONF_PHASE_WIRING, DEFAULT_MAX_AGE_S
from ...execution.switched_current import measured_amps
from ...runtime import controller_for
from ..site_capacity import DirectPhaseMeasurement, PhaseName, PHASES, PhaseValue
from .const import SWITCH_EDGE_COMMAND_S, SWITCHED_FALLBACK_MAXIMUM_A


if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object


class Switched(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    @staticmethod
    def _on_own_solar(charger_controller: Any, *, edge: bool = False) -> bool:
        """Whether the charger is on its own solar regulation, where what it draws is the surplus and never its
        switched current; with `edge`, whether its last start or stop selected or left that mode
        (`ChargingController.last_switch_own_solar`). Nothing is learnt from either."""
        return bool(charger_controller.last_switch_own_solar if edge else charger_controller.on_own_solar)

    def _switched_own_reading(self, charger_controller: Any, phases: int) -> tuple[float, float] | None:
        """`(amps, age_s)` of a switch-only charger's own draw: its current sensors' highest phase, else its smart
        plug's power over its phases at the nominal voltage; `None` with neither. The age is the oldest report of
        the entities read (taken as fresh where the charger's own path names none, an OCPP connector's)."""
        now = dt_util.utcnow()
        amps = charger_controller.measured_current_a()
        entity_ids: tuple[str, ...] = ()
        if amps is not None:
            adapter = charger_controller.adapter
            entity_ids = () if adapter.is_ocpp else tuple(getattr(adapter, "current_entity_ids", ()) or ())
        elif charger_controller.power_entity_id:
            amps, _source = measured_amps(current_a=None, power_w=charger_controller.measured_power_w(), phases=phases)
            entity_ids = (charger_controller.power_entity_id,)
        if amps is None:
            return None
        ages: list[float] = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None:
                return None
            ages.append(max(0.0, (now - state.last_reported).total_seconds()))
        return float(amps), max(ages, default=0.0)

    def _switched_measurement(
        self, charger_controller: Any, phases: int, phase: PhaseName | None, switched_a: float
    ) -> DirectPhaseMeasurement:
        """A switch-only charger's draw per phase where the site has no measured-current source for it: its own
        reading (`_switched_own_reading`), else, with nothing that reads it, its whole switched current while it
        charges and nothing while it does not (the safe side: on, it is taken to draw all of it). A single-phase
        charger on a chosen phase draws there alone; otherwise every phase it may use carries the draw."""
        reading = self._switched_own_reading(charger_controller, phases)
        if reading is None:
            amps, age_s = (switched_a if charger_controller.charging else 0.0), 0.0
        else:
            amps, age_s = reading
        drawn = PhaseValue(amps, age_s=age_s, report_age_s=age_s)
        idle = PhaseValue(0.0, age_s=age_s, report_age_s=age_s)
        if phases == 1 and phase is not None:
            return DirectPhaseMeasurement(
                l1=drawn if phase == "L1" else idle,
                l2=drawn if phase == "L2" else idle,
                l3=drawn if phase == "L3" else idle,
            )
        return DirectPhaseMeasurement(l1=drawn, l2=drawn, l3=drawn)

    def _switched_draw_a(self, charger_controller: Any, wiring: dict[str, Any], phases: int) -> float | None:
        """A switch-only charger's own draw now, in amps (its highest phase): the site's measured-current source for
        it on a fresh reading, else its own reading; `None` when nothing measures it."""
        delivered = self._read_charger_measured_current(wiring)
        if delivered is not None:
            max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
            values = [
                value.value
                for value in (delivered.get(p) for p in PHASES)
                if value.value is not None and value.problem is None and value.age_s is not None and value.age_s <= max_age_s
            ]
            return max(values) if values else None
        reading = self._switched_own_reading(charger_controller, phases)
        return None if reading is None else reading[0]

    def _net_site_a(self, charger_entry_id: str) -> dict[PhaseName, float | None]:
        """The site's measured phase currents less what the other chargers' own readings show them drawing."""
        net: dict[PhaseName, float | None] = dict(self.result.measured_phase_current_a)
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        for other in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            if other == charger_entry_id:
                continue
            delivered = self._read_charger_measured_current(phase_wiring.get(other) or {})
            if delivered is None:
                continue
            for phase in PHASES:
                value = delivered.get(phase).value
                if value is not None and net.get(phase) is not None:
                    net[phase] = cast(float, net[phase]) - value
        return net

    def _switched_maximum_a(self, charger_controller: Any) -> float:
        """The most a switch-only charger may be learned to draw from a site step: its current setting's upper bound
        (the current-limit entity's `max`), else the main fuse, else `SWITCHED_FALLBACK_MAXIMUM_A`."""
        entity_id = getattr(charger_controller, "current_limit", None)
        state = self.hass.states.get(entity_id) if entity_id else None
        maximum = None if state is None else state.attributes.get("max")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool) and maximum > 0:
            return float(maximum)
        fuse = self.config.get(CONF_MAIN_FUSE_A)
        if isinstance(fuse, (int, float)) and not isinstance(fuse, bool) and fuse > 0:
            return float(fuse)
        return SWITCHED_FALLBACK_MAXIMUM_A

    def _learn_switched_currents(self) -> None:
        """Feed each switch-only charger's learner (`SwitchedCurrent`) on this recompute: its own draw while it
        charges, or, with nothing that measures it, the site's step on an edge SpotNav made (a start or stop sent
        within `SWITCH_EDGE_COMMAND_S` before the charger was seen to change), from the net site reading of the
        recompute before the edge."""
        now = self._yield_now()
        utc_now = dt_util.utcnow()
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            charger_controller = controller_for(self.hass, charger_entry_id)
            if not self._is_switch_only_charger(charger_controller):
                self._switched_seen_charging.pop(charger_entry_id, None)
                self._switched_net_site.pop(charger_entry_id, None)
                continue
            learner = charger_controller.switched_current_learner
            phases, phase = self.reckoned_phases(charger_entry_id)
            charging = bool(charger_controller.charging)
            own = self._switched_draw_a(charger_controller, phase_wiring.get(charger_entry_id) or {}, phases)
            if own is not None:
                if charging and not self._on_own_solar(charger_controller):
                    learner.observe_draw(own)
                charger_controller.switched_current_observed()
                continue
            net = self._net_site_a(charger_entry_id)
            was = self._switched_seen_charging.get(charger_entry_id)
            before = self._switched_net_site.get(charger_entry_id)
            self._switched_seen_charging[charger_entry_id] = charging
            self._switched_net_site[charger_entry_id] = net
            wired: tuple[PhaseName, ...] = PHASES if phases == 3 else (() if phase is None else (phase,))
            command = charger_controller.last_switch_command
            if was is not None and was != charging and before is not None and wired and command is not None:
                kind = "on" if charging else "off"
                sent_s = (utc_now - command[1]).total_seconds()
                own_solar = self._on_own_solar(charger_controller, edge=True)
                if command[0] == kind and 0.0 <= sent_s <= SWITCH_EDGE_COMMAND_S and not own_solar:
                    learner.begin_edge(
                        kind,
                        now=now,
                        phases=wired,
                        baseline=before,
                        maximum_a=self._switched_maximum_a(charger_controller),
                    )
            learner.observe_site(net, now=now)
            charger_controller.switched_current_observed()
