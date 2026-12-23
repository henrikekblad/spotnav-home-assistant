"""The site controller's readings: the entities it reads and how often each reports, the site calculated once per
reading (its measurement, the battery's estimate, the derived and direct phases and their values), the chargers'
measured currents, the grid's total power, the battery's power, the measurement's problem, and each phase's direction
history and confirmed current sign."""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from datetime import datetime
from typing import Any, TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ...const import (
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_BATTERY_DISCHARGE_POWER_ENTITY,
    CONF_BATTERY_PER_PHASE_SOURCE,
    CONF_BATTERY_POWER_INVERTED,
    CONF_CHARGER_ENTRY_IDS,
    CONF_DERIVED_ENTITIES,
    CONF_DIRECT_ENTITIES,
    CONF_GRID_POWER_INVERTED,
    CONF_GRID_POWER_SOURCE,
    CONF_MAIN_FUSE_A,
    CONF_MAX_AGE_S,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_MEASUREMENT_MODE,
    CONF_PHASE_WIRING,
    CONF_SITE_CURRENT_SIGNED,
    CONF_SITE_CURRENT_SOURCE,
    DEFAULT_MAX_AGE_S,
    MEASUREMENT_MODE_DERIVED,
    MEASUREMENT_MODE_DIRECT,
)
from ...core.electric import PHASE_V, stored_safety_margin_a
from ...planning.grid_voltage import stored_voltage_between_phases_v
from ...runtime import controller_for
from ..measurement_problem import measurement_problem, MeasurementProblem, UNHEALTHY_STATES
from ..meter_cadence import solar_liveness
from ..meter_freeze import MeterLook, NEAR_ZERO_A
from ..site_detection import UPDATE_BEHAVIOUR
from ..steady_reading import heartbeat_entity_ids, report_age_s
from ..measurement_source import (
    combine_power_pair,
    grid_power_source_from_dict,
    negative_phases,
    PhaseMeasurementSource,
    read_phase_measurement,
    source_from_dict,
)
from ..step_guard import CATCH_UP_S
from ..regulator import classify_direction, DEFAULT_ZERO_MARGIN_W, MEASUREMENT_LOST_GRACE_S
from ..site_capacity import (
    BatteryYieldEstimate,
    calculate_site_capacity,
    classify_apparent_power,
    classify_current,
    classify_phase_liveness,
    classify_power,
    classify_signed_current,
    classify_voltage,
    DerivedPhaseInput,
    DerivedPhaseMeasurement,
    DirectPhaseMeasurement,
    implausible_power,
    PhaseName,
    PHASES,
    PhaseValue,
    SiteCalculationConfig,
    SiteCapacityResult,
)
from .const import CALCULATION_REUSE_S, FREEZE_WARN_REPEAT_S
from .helpers import _source_entity_ids


if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class Readings(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _observe_reports(self) -> None:
        # The chargers' own readings too, only for the frozen meter's episodes (`_meter_freeze_detail`): never judged
        # for load balancing's cadence.
        charger_ids = [entity_id for ids in self._charger_reading_entity_ids().values() for entity_id in ids]
        for entity_id in {*self.cadence_entity_ids(), *charger_ids, *self.heartbeat_entity_ids()}:
            state = self.hass.states.get(entity_id)
            if state is not None:
                self._cadence.observe(entity_id, getattr(state, "last_reported", None) or state.last_updated)

    def heartbeat_entity_ids(self) -> list[str]:
        """The heartbeats of the meter's and the battery's readings (`site/steady_reading.py`): their reports count as
        the readings' for the frozen-reading rules (`_heard_reports`)."""
        return sorted({
            heartbeat
            for entity_id in self.cadence_entity_ids()
            for heartbeat in heartbeat_entity_ids(self.hass, entity_id)
        })

    def _heard_reports(self, entity_id: str) -> list[datetime]:
        """The instants Home Assistant heard from `entity_id` (`last_reported`, from the cadence), with those of its
        heartbeats where its integration writes only on change (`site/steady_reading.py`): a steady reading counts as
        current on them, so a frozen one must be judged on them too (`meter_freeze.heard_after`)."""
        reports = self._cadence.reports(entity_id)
        for heartbeat in heartbeat_entity_ids(self.hass, entity_id):
            reports.extend(self._cadence.reports(heartbeat))
        return reports

    def _charger_reading_entity_ids(self) -> dict[str, list[str]]:
        """Per charger, the entities its measured current is read from (none configured: no row)."""
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        out: dict[str, list[str]] = {}
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            source = source_from_dict((phase_wiring.get(charger_entry_id) or {}).get(CONF_MEASURED_CURRENT_SOURCE))
            if source is not None:
                out[charger_entry_id] = sorted(_source_entity_ids(source))
        return out

    def meter_entity_ids(self) -> list[str]:
        """Every entity the site's meter is read from: load balancing's (each phase's, with the voltage and the
        reactive or apparent power a derived site reads) and the total grid power's."""
        entity_ids = set(self.load_balancing_entity_ids())
        grid_total = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        if grid_total is not None:
            entity_ids.update(grid_total.entity_ids)
        return sorted(entity_ids)

    def _own_power_look(self) -> tuple[float | None, tuple[Any, ...]]:
        """SpotNav's own measured power now (W, + draw) for the frozen-meter rule (`site/meter_freeze.py`), and
        which readings it is made of: each charger's measured current over the phases it reads a value on, plus the
        home battery's charge power. `None` when a charger has no reading configured, reads no phase, or reads one
        that is invalid, and when a battery is set up whose power cannot be read: no balance without them."""
        total = 0.0
        shape: list[Any] = []
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            measured = self.charger_measured_current(charger_entry_id)
            if measured is None:
                return None, ()
            read: list[str] = []
            for phase in PHASES:
                value = measured.get(phase)
                if value.problem == "invalid":
                    return None, ()
                if value.value is None or value.problem is not None:
                    continue
                total += abs(value.value) * PHASE_V
                read.append(phase)
            if not read:
                return None, ()
            shape.append((charger_entry_id, tuple(read)))
        battery = self.battery_aggregate_power()
        if battery is not None:
            if battery.value is None or battery.problem is not None or not math.isfinite(battery.value):
                return None, ()
            total += battery.value
            shape.append("battery")
        return total, tuple(shape)

    def _meter_power_w(self) -> float | None:
        """The meter's reading now as power (W, + import) for a late echo (`meter_freeze.ECHO_S`): the total grid
        power where it reads, else the site's phases (a direct site's currents times the phase voltage, a derived
        site's active powers). `None` where a phase reads nothing."""
        total = self.grid_total_power()
        if total is not None and total.value is not None and total.problem is None:
            return total.value
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        values: list[float | None]
        if mode == MEASUREMENT_MODE_DIRECT:
            direct = self._read_direct_entities()
            values = [
                None if direct.get(phase).value is None else direct.get(phase).value * PHASE_V  # type: ignore[operator]
                for phase in self.site_phases
            ]
        elif mode == MEASUREMENT_MODE_DERIVED:
            derived = self._read_derived_entities()
            values = [derived.get(phase).active_power_w.value for phase in self.site_phases]
        else:
            return None
        if not values or any(value is None or not math.isfinite(value) for value in values):
            return None
        return float(sum(value for value in values if value is not None))

    def _meter_look(self) -> MeterLook:
        """What the frozen-meter rule reads of the meter now (`MeterLook`)."""
        changed: list[datetime] = []
        reports: dict[str, list[datetime]] = {}
        missing = False
        for entity_id in self.meter_entity_ids():
            state = self.hass.states.get(entity_id)
            if state is None:
                missing = True
                continue
            changed.append(state.last_updated)
            reports[entity_id] = self._heard_reports(entity_id)
        own_w, shape = self._own_power_look()
        currents = [
            value for phase, value in self.result.measured_phase_current_a.items() if phase in self.site_phases
        ]
        held_looking = bool(currents) and all(value is not None and abs(value) <= NEAR_ZERO_A for value in currents)
        voltage_read = self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DERIVED and any(
            (phase_entities or {}).get("voltage")
            for phase, phase_entities in (self.config.get(CONF_DERIVED_ENTITIES) or {}).items()
            if phase in self.site_phases
        )
        return MeterLook(
            changed_at=None if missing or not changed else max(changed),
            reports=reports,
            own_w=own_w,
            own_shape=shape,
            judgeable=voltage_read or not held_looking,
            meter_w=self._meter_power_w(),
        )

    def _observe_meter_freeze(self) -> None:
        """Feed the frozen-meter rule (`site/meter_freeze.py`) one look; say when the meter is taken for frozen and
        when it changes again. A site that does not measure is never judged. One without chargers is judged on the
        home battery's move alone (its grid charge is capped by this meter), and one with neither never moves."""
        watch = self._meter_freeze
        if self.config.get(CONF_MEASUREMENT_MODE) not in (MEASUREMENT_MODE_DIRECT, MEASUREMENT_MODE_DERIVED):
            return
        was = watch.frozen
        episodes = watch.episodes
        now = dt_util.utcnow()
        watch.observe(now, self._meter_look())
        if watch.frozen and not was:
            watch.log.note(self._meter_freeze_detail())
            # Once per episode; a meter taken for frozen again and again is told at most every `FREEZE_WARN_REPEAT_S`.
            last = self._meter_freeze_warned_at
            loud = last is None or (now - last).total_seconds() >= FREEZE_WARN_REPEAT_S
            if loud:
                self._meter_freeze_warned_at = now
            _LOGGER.log(
                logging.WARNING if loud else logging.DEBUG,
                "SpotNav site %s: the grid meter's readings (%s) have not changed while SpotNav's own loads moved by "
                "%.0f W; they are taken as stale until they change (episode %d)",
                self.entry_id,
                ", ".join(self.meter_entity_ids()),
                watch.step_w,
                episodes + 1,
            )
        elif was and not watch.frozen:
            _LOGGER.info(
                "SpotNav site %s: the grid meter's readings change again after %.0f s; used again",
                self.entry_id,
                watch.last_duration_s or 0.0,
            )

    def _meter_freeze_detail(self) -> dict[str, Any]:
        """What an episode keeps of the meter (field data for false positives): each entity's state as it stood
        and its report interval, the site's mode, and whether its voltage is read."""
        entities: dict[str, Any] = {}
        for entity_id in self.meter_entity_ids():
            state = self.hass.states.get(entity_id)
            interval = self._cadence.interval_s(entity_id)
            entities[entity_id] = {
                "state": None if state is None else state.state,
                "interval_s": None if interval is None else round(interval, 1),
            }
        chargers: dict[str, Any] = {}
        for charger_entry_id, entity_ids in self._charger_reading_entity_ids().items():
            for entity_id in entity_ids:
                state = self.hass.states.get(entity_id)
                interval = self._cadence.interval_s(entity_id)
                chargers[entity_id] = {
                    "charger": charger_entry_id,
                    "state": None if state is None else state.state,
                    "last_updated": None if state is None else state.last_updated.isoformat(),
                    "interval_s": None if interval is None else round(interval, 1),
                }
        battery = self.battery_aggregate_power()
        return {
            "entities": entities,
            "charger_readings": chargers,
            "mode": self.config.get(CONF_MEASUREMENT_MODE),
            "battery_w": None if battery is None or battery.value is None else round(battery.value),
            "chargers": len(self.config.get(CONF_CHARGER_ENTRY_IDS) or []),
        }

    def reading_instants(self, entity_ids: list[str]) -> tuple[datetime | None, dict[str, list[datetime]]]:
        """For a frozen-reading rule: the newest `last_updated` of `entity_ids` (`None` when one has no state or
        there are none) and the instants Home Assistant heard from them (`last_reported`, from the cadence, with their
        heartbeats', `_heard_reports`)."""
        changed: list[datetime] = []
        reports: dict[str, list[datetime]] = {}
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None:
                return None, {}
            changed.append(state.last_updated)
            reports[entity_id] = self._heard_reports(entity_id)
        return (max(changed) if changed else None), reports

    def meter_freeze_snapshot(self) -> dict[str, Any]:
        """The frozen-meter rule's state, for the diagnostics."""
        return self._meter_freeze.snapshot()

    def load_balancing_entity_ids(self) -> list[str]:
        """The entities load balancing reads the site's phases from: the direct source's, or every
        per-phase entity of a derived site."""
        entity_ids: set[str] = set()
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DIRECT:
            site_source = self._resolve_site_current_source()
            if site_source is not None:
                entity_ids.update(_source_entity_ids(site_source))
        elif mode == MEASUREMENT_MODE_DERIVED:
            for phase_entities in (self.config.get(CONF_DERIVED_ENTITIES) or {}).values():
                entity_ids.update(value for value in (phase_entities or {}).values() if value)
        return sorted(entity_ids)

    def cadence_entity_ids(self) -> list[str]:
        """The measurement entities whose update interval is watched: load balancing's, the total grid
        power's and the home battery's."""
        entity_ids = set(self.meter_entity_ids())
        entity_ids.update(self.battery_entity_ids())
        return sorted(entity_ids)

    def battery_entity_ids(self) -> list[str]:
        return [
            entity_id
            for entity_id in (
                self.config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY),
                self.config.get(CONF_BATTERY_DISCHARGE_POWER_ENTITY),
            )
            if entity_id
        ]

    def report_interval_s(self, entity_id: str) -> float | None:
        """The median interval between `entity_id`'s reports, once enough are seen."""
        return self._cadence.interval_s(entity_id)

    @property
    def slow_meters(self) -> dict[str, float]:
        """The measurement entities that update too seldom for load balancing, with their interval."""
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        return self._cadence.slow(self.cadence_entity_ids(), max_age_s)

    @property
    def load_balancing_slow_meters(self) -> dict[str, float]:
        """The entities load balancing reads that update too seldom for it: it is held while any is."""
        lb = set(self.load_balancing_entity_ids())
        return {entity_id: interval for entity_id, interval in self.slow_meters.items() if entity_id in lb}

    def _change_only_alive(self, entity_id: str) -> bool:
        """Whether `entity_id` is from an integration that writes only on change, is available, and its
        integration's entry is loaded: silent, but not dead."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return False
        behaviour = UPDATE_BEHAVIOUR.get(entry.platform)
        if behaviour is None or not behaviour.on_change_only:
            return False
        config_entry = (
            self.hass.config_entries.async_get_entry(entry.config_entry_id) if entry.config_entry_id else None
        )
        return config_entry is not None and config_entry.state is ConfigEntryState.LOADED

    def solar_accepts(self, value: PhaseValue | None, entity_ids: list[str]) -> bool:
        """Whether solar may use `value`, read from `entity_ids`: usable, and live by solar's age limit
        for the slowest of them (`site/meter_cadence.py`)."""
        if value is None or value.problem is not None or value.value is None or not entity_ids:
            return False
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        intervals = [self._cadence.interval_s(entity_id) for entity_id in entity_ids]
        known = [interval for interval in intervals if interval is not None]
        liveness = solar_liveness(
            value.age_s,
            value.report_age_s,
            max_age_s=max_age_s,
            # The slowest half decides, and only when every half's interval is known.
            interval_s=max(known) if len(known) == len(entity_ids) else None,
            change_only_alive=all(self._change_only_alive(entity_id) for entity_id in entity_ids),
        )
        return liveness in ("fresh", "confirmed_unchanged") and value.age_s is not None

    def _tracked_entity_ids(self) -> list[str]:
        """Entities whose state change triggers a recompute: the site's measurement entities for its
        mode, plus each charger's charge-control and current-limit entities. Computed once; config
        changes reload the entry.
        """
        entity_ids: set[str] = set()
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DIRECT:
            site_source = self._resolve_site_current_source()
            if site_source is not None:
                entity_ids.update(_source_entity_ids(site_source))
        elif mode == MEASUREMENT_MODE_DERIVED:
            for phase_entities in (self.config.get(CONF_DERIVED_ENTITIES) or {}).values():
                entity_ids.update(value for value in (phase_entities or {}).values() if value)
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            charger_controller = controller_for(self.hass, charger_entry_id)
            if charger_controller is not None:
                entity_ids.add(charger_controller.charge_control)
                if charger_controller.current_limit:
                    entity_ids.add(charger_controller.current_limit)
            measured_source = source_from_dict(
                (phase_wiring.get(charger_entry_id) or {}).get(CONF_MEASURED_CURRENT_SOURCE)
            )
            if measured_source is not None:
                entity_ids.update(_source_entity_ids(measured_source))
        grid_total = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        if grid_total is not None:
            entity_ids.update(grid_total.entity_ids)
        battery_source = source_from_dict(self.config.get(CONF_BATTERY_PER_PHASE_SOURCE))
        if battery_source is not None:
            entity_ids.update(_source_entity_ids(battery_source))
        for battery_key in (CONF_BATTERY_AGGREGATE_POWER_ENTITY, CONF_BATTERY_DISCHARGE_POWER_ENTITY):
            battery_entity_id = self.config.get(battery_key)
            if battery_entity_id:
                entity_ids.add(battery_entity_id)
        return sorted(entity_ids)

    def _calculate(self) -> SiteCapacityResult:
        """The site's figures on the latest readings, calculated once per reading: a recompute, the apply pass it
        queues, a start's allowance and its reservation all read the same readings, so the result is reused while
        no reading changed (`_readings_key`) and for at most `CALCULATION_REUSE_S`, over which a reading's age would
        drift."""
        key = (
            self._readings_key(),
            self._single_phase_conflict(),
            self._split_phase(),
            self._inverter_meter(),
            self._unmeasured_phase(),
            self.site_phases,
            self._meter_freeze.frozen,
            tuple(self._charger_key(charger_entry_id) for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []),
        )
        now = dt_util.utcnow()
        cached = self._calculation
        if (
            cached is not None
            and cached[0] == key
            and 0.0 <= (now - cached[1]).total_seconds() <= CALCULATION_REUSE_S
        ):
            return cached[2]
        # The site's own figures never rest on a credit (which is read from them). An "Automatic" charger not
        # followed to a phase is reckoned on the worst phase of the figures being calculated, not the last ones.
        result = calculate_site_capacity(
            self._build_config(), self._build_requests(credit=False, resolve=False)
        )
        self._calculation = (key, now, result)
        return result

    def measurement_entity_ids(self) -> list[str]:
        """Every entity the site's measurement, its chargers' measured currents and its battery's power are read
        from, by the configuration alone (whatever their states are now): the ones `measurement_result`,
        `charger_measured_current` and `battery_live_w` read. For the house's per-phase peaks read back from the
        recorder, which fetches their history."""
        entity_ids: set[str] = set()
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DIRECT:
            site_source = self._resolve_site_current_source()
            if site_source is not None:
                entity_ids.update(_source_entity_ids(site_source))
        elif mode == MEASUREMENT_MODE_DERIVED:
            for phase_entities in (self.config.get(CONF_DERIVED_ENTITIES) or {}).values():
                entity_ids.update(value for value in (phase_entities or {}).values() if value)
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            measured_source = source_from_dict(
                (phase_wiring.get(charger_entry_id) or {}).get(CONF_MEASURED_CURRENT_SOURCE)
            )
            if measured_source is not None:
                entity_ids.update(_source_entity_ids(measured_source))
        battery_source = source_from_dict(self.config.get(CONF_BATTERY_PER_PHASE_SOURCE))
        if battery_source is not None:
            entity_ids.update(_source_entity_ids(battery_source))
        entity_ids.update(self.battery_entity_ids())
        return sorted(entity_id for entity_id in entity_ids if isinstance(entity_id, str) and entity_id)

    def measurement_result(self) -> SiteCapacityResult:
        """The site's measurement alone on the states it reads, no charger asking for anything: what `result` says
        of each phase's current, its direction and whether the measurement is usable, calculated afresh and kept
        nowhere. For the house's per-phase peaks read back from the recorder (`site/phase_backfill.py`), which run
        this on the states of a past moment."""
        return calculate_site_capacity(self._build_config(), ())

    def _readings_key(self) -> tuple[Any, ...]:
        """What `_calculate` reads, by its readings' timestamps: each measurement entity's state with its
        `last_updated` and `last_reported`, each charger's requested current and priority, and the phases whose
        current sign is confirmed. `_calculate` adds each charger's own state (`_charger_key`)."""
        if self._reading_entities is None:
            self._reading_entities = tuple(self._tracked_entity_ids())
        states = []
        for entity_id in self._reading_entities:
            state = self.hass.states.get(entity_id)
            states.append(
                None
                if state is None
                else (state.state, state.last_updated, getattr(state, "last_reported", None), id(state))
            )
        charger_entry_ids = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        return (
            id(self.config),
            tuple(states),
            tuple(self._charger_requested_current(charger_entry_id) for charger_entry_id in charger_entry_ids),
            tuple(self.charger_priority(charger_entry_id) for charger_entry_id in charger_entry_ids),
            self._current_sign.confirmed,
        )

    def _charger_key(self, charger_entry_id: str) -> tuple[Any, ...]:
        """The charger's state `_build_requests` reads beyond its entities and its request (`_readings_key`): the
        phases it is reckoned on (a phase switch), whether it charges and whether a start is on its way. An
        "Automatic" charger's followed phase is not in it: it moves only with a reading (in the key) or with its
        settle time, far longer than the reuse."""
        charger_controller = controller_for(self.hass, charger_entry_id)
        if charger_controller is None:
            return (self.reckoned_phases(charger_entry_id), None, None)
        return (
            self.reckoned_phases(charger_entry_id),
            bool(charger_controller.charging),
            bool(charger_controller.start_pending),
        )

    def _build_config(self) -> SiteCalculationConfig:
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        main_fuse_a = self.config.get(CONF_MAIN_FUSE_A)
        direct = self._read_direct_entities() if mode == MEASUREMENT_MODE_DIRECT else None
        derived = self._read_derived_entities() if mode == MEASUREMENT_MODE_DERIVED else None
        direct_signed = self._read_direct_signed_entities() if mode == MEASUREMENT_MODE_DIRECT else None
        return SiteCalculationConfig(
            main_fuse_a=float(main_fuse_a) if main_fuse_a is not None else None,
            safety_margin_a=stored_safety_margin_a(self.config),
            measurement_mode=mode if mode in (MEASUREMENT_MODE_DIRECT, MEASUREMENT_MODE_DERIVED) else "unavailable",
            max_age_s=float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S)),
            direct=direct,
            derived=derived,
            battery=self._read_battery_estimate(),
            direct_signed=direct_signed,
            direct_sign_confirmed=self._current_sign.confirmed if direct_signed is not None else (),
            phases=self.site_phases,
            phase_conflict=self._single_phase_conflict(),
            meter_frozen=self._meter_freeze.frozen,
            split_phase=self._split_phase(),
            inverter_meter=bool(self._inverter_meter()),
            unmeasured_phase=self._unmeasured_phase(),
        )

    def _read_battery_estimate(self) -> BatteryYieldEstimate | None:
        """Optional diagnostic home-battery input (`site/site_capacity.py`); `None` when neither a
        per-phase source nor an aggregate power entity is configured.
        """
        per_phase_source = source_from_dict(self.config.get(CONF_BATTERY_PER_PHASE_SOURCE))
        per_phase_current = None
        if per_phase_source is not None:
            values = read_phase_measurement(self.hass, per_phase_source, classify_current)
            per_phase_current = DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"])

        aggregate_power = self.battery_aggregate_power()

        # A per-phase current magnitude alone never implies charging; it needs a fresh signed
        # direction reading. The aggregate power entity serves as that signal when both are
        # configured.
        if per_phase_current is None and aggregate_power is None:
            return None
        return BatteryYieldEstimate(
            per_phase_charge_current_a=per_phase_current,
            direction_confirmation_power_w=aggregate_power,
            aggregate_charge_power_w=aggregate_power,
        )

    def _active_power_last_reported(self, phase: PhaseName) -> datetime | None:
        """The `last_reported` timestamp of this phase's active-power entity, read directly off
        `hass.states`.

        On a direct site it is the phase's current entity (the one entity of a source carrying all three).
        `None` when it cannot be determined: neither mode, no entity configured, no state yet, or no
        `last_reported` support.
        """
        if self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DIRECT:
            entity_id = self.phase_entities().get(phase)
            state = self._state_or_none(entity_id)
            return getattr(state, "last_reported", None) if state is not None else None
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DERIVED:
            return None
        entities: dict[str, dict[str, str]] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        phase_entities = entities.get(phase) or {}
        # An import/export pair reports new data whenever either half does.
        reported = [
            getattr(state, "last_reported", None)
            for state in (
                self._state_or_none(phase_entities.get("power")),
                self._state_or_none(phase_entities.get("power_export")),
            )
            if state is not None
        ]
        reported = [value for value in reported if value is not None]
        return max(reported) if reported else None

    def _update_direction_history(self) -> None:
        """Append each phase's direction classification to its history, only when a new report has
        arrived, and on a direct site feed that report to the current-sign check (`_update_current_sign`).

        Recomputes fire far more often than the entity reports (timer, charger listeners, charge-
        control changes), so counting each one would satisfy the consecutive-confirmation
        requirement through the passage of time alone. A new report is detected by comparing the
        active-power entity's own absolute `last_reported` with the last one seen: a recompute-
        relative age is fooled by irregular recompute gaps, and the combined P/Q/V age would let a
        slow Q or V sensor mask a fresh P reading. Whether the reading is usable is gated separately
        by `max_age_s`.

        If `last_reported` is unavailable the history is left as is, and the stored timestamp is
        never overwritten with `None`. A new HA report is still not proof of a new physical
        measurement, so this makes confirmation harder to satisfy by accident, not airtight.
        """
        any_new_report = False
        for phase in PHASES:
            last_reported = self._active_power_last_reported(phase)
            previous = self._last_seen_active_power_report_at.get(phase)
            is_new_report = last_reported is not None and (
                previous is None or last_reported > previous
            )
            if last_reported is not None:
                self._last_seen_active_power_report_at[phase] = last_reported
            if not is_new_report:
                continue
            any_new_report = True
            signed_w = self.result.phase_signed_active_power_w.get(phase)
            self._direction_history[phase].append(classify_direction(signed_w, DEFAULT_ZERO_MARGIN_W))
        if any_new_report:
            self._update_current_sign()

    def _update_current_sign(self) -> None:
        """Feed a direct site's new signed reading and the meter's total to `CurrentSignCheck`; only fresh,
        usable values count. Takes effect from the next calculation."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DIRECT:
            return
        signed = self._read_direct_signed_entities()
        if signed is None:
            return
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))

        def fresh(value: PhaseValue | None) -> float | None:
            if value is None or value.value is None or value.problem is not None:
                return None
            if value.age_s is None or value.age_s > max_age_s:
                return None
            return value.value

        self._current_sign.observe(
            {phase: fresh(signed.get(phase)) for phase in PHASES}, fresh(self.grid_total_power()), self.site_phases
        )

    def charger_measured_current(self, charger_entry_id: str) -> DirectPhaseMeasurement | None:
        """One associated charger's raw measured current, for entities and diagnostics."""
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        return self._read_charger_measured_current(phase_wiring.get(charger_entry_id) or {})

    def grid_total_power(self) -> PhaseValue | None:
        """The meter's total grid power, live: signed (positive = import) with its freshness.

        `None` only when no total is configured (`CONF_GRID_POWER_SOURCE`); a configured one always
        returns a `PhaseValue`, even if currently unusable. An import/export pair is import minus
        export, and a missing or invalid half makes the whole value missing or invalid, never zero.
        `CONF_GRID_POWER_INVERTED` negates it for an export-positive meter. A total beyond what the main
        fuse could carry on all the site's phases is invalid (`implausible_power`). Used by the solar
        executor and diagnostics, and on a direct site only to confirm the sign of its per-phase currents
        (`site/current_sign.py`); never as amps by the fuse protection, which stays per phase on the
        measured currents.
        """
        source = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        if source is None:
            return None
        total = combine_power_pair(
            self._power_phase_value(source.power),
            self._power_phase_value(source.power_export) if source.power_export else None,
            invert=bool(self.config.get(CONF_GRID_POWER_INVERTED, False)),
        )
        main_fuse_a = self.config.get(CONF_MAIN_FUSE_A)
        if total.value is not None and implausible_power(
            total.value, float(main_fuse_a) if main_fuse_a is not None else None, len(self.site_phases)
        ):
            return PhaseValue(None, total.age_s, "invalid", report_age_s=total.report_age_s)
        return total

    def grid_total_reading(self) -> tuple[float | None, str]:
        """`(watts, state)` of the meter's total grid power, signed (positive = import).

        `state` is `not_configured`, `missing`, `invalid`, `stale` or, for a usable reading, `fresh` or
        `confirmed_unchanged` (as `classify_phase_liveness` grades the phases: a value Home Assistant
        stopped updating but keeps hearing from is accepted). A meter that reports too seldom for load
        balancing, or only on change, is accepted for longer (`solar_accepts`): solar and the dashboard
        read this, never the fuse protection. Watts only for a usable reading, so a stale or missing
        total is unknown, never zero export.
        """
        total = self.grid_total_power()
        if total is None:
            return None, "not_configured"
        if self._meter_freeze.frozen:
            # Its values no longer change while SpotNav's own loads moved (`site/meter_freeze.py`).
            return None, "stale"
        if total.problem == "invalid":
            return None, "invalid"
        if total.problem is not None or total.value is None:
            return None, "missing"
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        source = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        if source is not None and self.solar_accepts(total, list(source.entity_ids)):
            # Graded at the maximum age for the state's name: `fresh` within it, else accepted as
            # unchanged (a slow or change-only meter, see `site/meter_cadence.py`).
            liveness = classify_phase_liveness(total.age_s, total.report_age_s, max_age_s)
            return total.value, "fresh" if liveness == "fresh" else "confirmed_unchanged"
        return None, "stale"

    def grid_power_snapshot(self) -> dict[str, Any]:
        """The total grid power's diagnostics for the site sensor and the diagnostics dump: whether
        and where it is configured, its value and age, and the export derived from it.

        The age is the freshest of the meter's entities: the total changes whenever either half of an
        import/export pair does, and the half that sits at 0 W for hours (export at night) says nothing
        of how old the reading is."""
        source = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        total = self.grid_total_power()
        value_w, state = self.grid_total_reading()
        age_s = None if total is None else total.age_s
        if source is not None:
            ages = [
                self._power_phase_value(entity_id).age_s for entity_id in (source.power, source.power_export) if entity_id
            ]
            known = [age for age in ages if age is not None]
            if known:
                age_s = min(known)
        return {
            "configured": source is not None,
            "power_entity_id": None if source is None else source.power,
            "power_export_entity_id": None if source is None else source.power_export,
            "inverted": bool(self.config.get(CONF_GRID_POWER_INVERTED, False)),
            "state": state,
            "value_w": value_w,
            "age_s": age_s,
            "export_w": None if value_w is None else max(0.0, -value_w),
            "used_for_surplus": source is not None
            and self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DIRECT,
        }

    def battery_aggregate_power(self) -> PhaseValue | None:
        """This site's `battery_aggregate_power_entity` reading, live: signed (positive = charging)
        with its freshness.

        `None` only when no aggregate entity is configured; a configured one always returns a
        `PhaseValue`, even if currently unusable. Used by the solar controller; this controller's
        own calculation goes through `_read_battery_estimate`.
        """
        aggregate_entity_id = self.config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)
        if not aggregate_entity_id:
            return None
        discharge_entity_id = self.config.get(CONF_BATTERY_DISCHARGE_POWER_ENTITY)
        return combine_power_pair(
            self._power_phase_value(aggregate_entity_id),
            self._power_phase_value(discharge_entity_id) if discharge_entity_id else None,
            invert=bool(self.config.get(CONF_BATTERY_POWER_INVERTED, False)),
        )

    def _read_charger_measured_current(
        self, wiring: dict[str, Any]
    ) -> DirectPhaseMeasurement | None:
        """One charger's optional measured per-phase current. `None` when not configured, which is
        treated as crediting nothing. Any device can be mapped via the generic
        `PhaseMeasurementSource`.
        """
        source = source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE))
        if source is None:
            return None
        if source.kind == "power":
            # A DC charger's output power is spread over three phases at the site's voltage as it is now, never at
            # the copy stored with the source (a site corrected from 230 V to 400 V would read 1.74 times too high).
            source = replace(source, voltage_between_phases_v=stored_voltage_between_phases_v(self.config))
        values = read_phase_measurement(self.hass, source, classify_current)
        return DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"])

    def _stopped_charger_reading(
        self, charger_entry_id: str, wiring: dict[str, Any]
    ) -> DirectPhaseMeasurement | None:
        """A stopped charger's own reading, as the resume and the battery probe judge whether the car draws: a phase
        read before the last write to the charger (its pause, or the probe's start) shows the current before that
        write, and one not reported for longer than the site's maximum age says nothing of now. Both read 0 A. An
        OCPP charger sends no meter values while no transaction runs, so its current reads its last value, the car's
        draw before the pause, until it charges again: 6.02 A all night on 2026-11-01, which kept the paused charge
        from ever being resumed or probed (a reading frozen at 0 A, the night of 2026-10-09, did not).

        After a pause the charger is given `CATCH_UP_S` to stop, as after any write (`charger_above_written`): a phase
        reported within that of the pause is the charge before it. An OCPP charger sends one last meter value with the
        stop, a few seconds after it and still showing the car's current (8.07 A at 10:19:05 on 2026-11-01, the pause
        at 10:19:02), and then nothing: taken as the car drawing, it held the resume back until it was too old to use,
        two minutes."""
        delivered = self._read_charger_measured_current(wiring)
        if delivered is None:
            return None
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        written_at = self._written_at.get(charger_entry_id)
        if written_at is not None:
            damper = self._dampers.get(charger_entry_id)
            if damper is not None and damper.last_written_a == 0.0:
                written_at += CATCH_UP_S
        now = dt_util.utcnow().timestamp()

        def idle(value: PhaseValue) -> PhaseValue:
            if value.value is None or value.age_s is None:
                return value
            # The charger's last word on it: a value sent again unchanged after the write still holds.
            reported_age_s = value.age_s if value.report_age_s is None else min(value.age_s, value.report_age_s)
            before_write = written_at is not None and now - reported_age_s <= written_at
            # Stale as the charger's own reports say: a flat reading it keeps sending is alive.
            if before_write or reported_age_s > max_age_s:
                return replace(value, value=0.0)
            return value

        return DirectPhaseMeasurement(l1=idle(delivered.l1), l2=idle(delivered.l2), l3=idle(delivered.l3))

    def _resolve_site_current_source(self) -> PhaseMeasurementSource | None:
        """The site's current measurement source: `CONF_SITE_CURRENT_SOURCE` if stored, else adapted
        from `CONF_DIRECT_ENTITIES` (separate entities with L1/L2/L3 keys). `None` when neither is
        configured.
        """
        signed = bool(self.config.get(CONF_SITE_CURRENT_SIGNED, False))
        stored = source_from_dict(self.config.get(CONF_SITE_CURRENT_SOURCE))
        if stored is not None:
            return replace(stored, signed_current=True) if signed else stored
        entities: dict[str, str] = self.config.get(CONF_DIRECT_ENTITIES) or {}
        if not entities:
            return None
        return PhaseMeasurementSource(
            kind="separate_entities", entity_ids=dict(entities), signed_current=signed
        )

    def phase_entities(self) -> dict[PhaseName, str | None]:
        """The entity each phase's measurement is read from, for naming the one that fails: the
        phase's own sensor in direct mode, its current (else apparent, else active power) sensor in
        derived mode, the one entity of a source that carries all three phases.
        """
        found: dict[PhaseName, str | None] = {"L1": None, "L2": None, "L3": None}
        if self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DERIVED:
            entities: dict[str, dict[str, str]] = self.config.get(CONF_DERIVED_ENTITIES) or {}
            for phase in found:
                phase_entities = entities.get(phase) or {}
                found[phase] = (
                    phase_entities.get("current")
                    or phase_entities.get("apparent_power")
                    or phase_entities.get("power")
                    or None
                )
            return found
        source = self._resolve_site_current_source()
        if source is None:
            return found
        for phase in found:
            if source.kind == "attributes":
                found[phase] = source.entity_id
            else:
                found[phase] = (source.entity_ids or {}).get(phase)
        return found

    @property
    def measurement_problem(self) -> MeasurementProblem | None:
        """The phases that make the site's measurement unusable right now (`site/measurement_problem.py`)."""
        if self.result.state not in UNHEALTHY_STATES:
            return None
        entities = self.phase_entities()
        named = {entity_id for entity_id in entities.values() if entity_id}
        unavailable: set[str] = set()
        platforms: dict[str, str] = {}
        registry = er.async_get(self.hass)
        for entity_id in named:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                unavailable.add(entity_id)
            entry = registry.async_get(entity_id)
            if entry is not None:
                platforms[entity_id] = entry.platform
        negative: tuple[PhaseName, ...] = ()
        if self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DIRECT:
            negative = negative_phases(self.hass, self._resolve_site_current_source())
        return measurement_problem(
            self.result, entities, unavailable=unavailable, platforms=platforms, negative=negative
        )

    @property
    def lasting_measurement_problem(self) -> MeasurementProblem | None:
        """`measurement_problem` for the card's status: only once the measurement has been unhealthy for
        `MEASUREMENT_LOST_GRACE_S`, the grace the regulator waits before it steps a charger down, so a meter that
        drops out for a few seconds (a Shelly reconnecting) shows nothing; at once when a phase reads a negative
        current on an unsigned site, a setting the person can change; gone as soon as the reading is back."""
        problem = self.measurement_problem
        if problem is None or problem.negative_phases:
            return problem
        since = self._measurement_unhealthy_since
        if since is None or self._yield_now() - since < MEASUREMENT_LOST_GRACE_S:
            return None
        return problem

    def _read_direct_entities(self) -> DirectPhaseMeasurement:
        source = self._resolve_site_current_source()
        if source is None:
            return DirectPhaseMeasurement(
                l1=PhaseValue(None, None, problem="missing"),
                l2=PhaseValue(None, None, problem="missing"),
                l3=PhaseValue(None, None, problem="missing"),
            )
        values = read_phase_measurement(self.hass, source, classify_current)
        return DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"])

    def _read_direct_signed_entities(self) -> DirectPhaseMeasurement | None:
        """The site's per-phase current with its sign (+ import, - export), or `None` unless the source is
        `site_current_signed`. Only a direction once `CurrentSignCheck` confirms a phase."""
        if not bool(self.config.get(CONF_SITE_CURRENT_SIGNED, False)):
            return None
        source = self._resolve_site_current_source()
        if source is None:
            return None
        values = read_phase_measurement(self.hass, replace(source, signed_current=False), classify_signed_current)
        return DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"])

    def _read_derived_entities(self) -> DerivedPhaseMeasurement:
        entities: dict[str, dict[str, str]] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        invert = bool(self.config.get(CONF_GRID_POWER_INVERTED, False))
        signed_current = bool(self.config.get(CONF_SITE_CURRENT_SIGNED, False))
        nominal_phase_voltage_v = stored_voltage_between_phases_v(self.config) / math.sqrt(3)

        def build(phase: str) -> DerivedPhaseInput:
            phase_entities = entities.get(phase) or {}
            export_id = phase_entities.get("power_export")
            reactive_id = phase_entities.get("reactive_power")
            apparent_id = phase_entities.get("apparent_power")
            current_id = phase_entities.get("current")
            voltage_id = phase_entities.get("voltage")
            # A phase with its own current needs no voltage entity (a delta meter has none): the site's
            # nominal phase voltage stands in, fresh by definition.
            nominal = not voltage_id and bool(current_id)
            return DerivedPhaseInput(
                active_power_w=combine_power_pair(
                    self._power_phase_value(phase_entities.get("power")),
                    self._power_phase_value(export_id) if export_id else None,
                    invert=invert,
                ),
                # Reactive power keeps the grid meter's sign convention, like active power.
                reactive_power_var=(
                    combine_power_pair(self._power_phase_value(reactive_id), invert=invert)
                    if reactive_id
                    else None
                ),
                voltage_v=(
                    PhaseValue(nominal_phase_voltage_v, 0.0, report_age_s=0.0)
                    if nominal
                    else self._voltage_phase_value(voltage_id)
                ),
                voltage_nominal=nominal,
                apparent_power_va=(
                    self._apparent_phase_value(apparent_id) if apparent_id else None
                ),
                current_a=(
                    self._current_phase_value(current_id, signed=signed_current)
                    if current_id
                    else None
                ),
            )

        return DerivedPhaseMeasurement(l1=build("L1"), l2=build("L2"), l3=build("L3"))

    def _power_phase_value(self, entity_id: str | None) -> PhaseValue:
        state = self._state_or_none(entity_id)
        if state is None:
            return PhaseValue(None, None, problem="missing")
        value, problem = classify_power(state.state, state.attributes.get("unit_of_measurement"))
        return PhaseValue(value, self._age_s(state), problem, report_age_s=self._report_age_s(state))

    def _apparent_phase_value(self, entity_id: str | None) -> PhaseValue:
        state = self._state_or_none(entity_id)
        if state is None:
            return PhaseValue(None, None, problem="missing")
        value, problem = classify_apparent_power(
            state.state, state.attributes.get("unit_of_measurement")
        )
        return PhaseValue(value, self._age_s(state), problem, report_age_s=self._report_age_s(state))

    def _current_phase_value(self, entity_id: str | None, *, signed: bool) -> PhaseValue:
        state = self._state_or_none(entity_id)
        if state is None:
            return PhaseValue(None, None, problem="missing")
        value, problem = classify_current(
            state.state, state.attributes.get("unit_of_measurement"), signed=signed
        )
        return PhaseValue(value, self._age_s(state), problem, report_age_s=self._report_age_s(state))

    def _voltage_phase_value(self, entity_id: str | None) -> PhaseValue:
        state = self._state_or_none(entity_id)
        if state is None:
            return PhaseValue(None, None, problem="missing")
        value, problem = classify_voltage(state.state, state.attributes.get("unit_of_measurement"))
        return PhaseValue(value, self._age_s(state), problem, report_age_s=self._report_age_s(state))

    def _state_or_none(self, entity_id: str | None):
        if not entity_id:
            return None
        return self.hass.states.get(entity_id)

    def _age_s(self, state: Any) -> float:
        return (dt_util.utcnow() - state.last_updated).total_seconds()

    def _report_age_s(self, state: Any) -> float | None:
        """Seconds since HA last heard from this entity, changed or not (`last_reported`), or from the heartbeat of a
        steady reading of an integration that writes only on change (`site/steady_reading.py`); `None` if
        unsupported. Feeds `site_capacity.classify_phase_liveness` and the battery's reading age."""
        return report_age_s(self.hass, state)
