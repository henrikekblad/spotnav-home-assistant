"""What the charging controller reads of its charger and says about it: the current requested and set, the energy
count, the vehicle-side observation's facts, whether a Start is in effect or awaited, the charger's floor and
whether it can only be switched."""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ...const import CURRENT_CONTROL_CHANGE_CONFIGURATION, DEFAULT_MIN_CURRENT_A
from ...vehicles.ocpp_identity import connector_sensor_entity_id, CURRENT_IMPORT_KEY, STATUS_CONNECTOR_KEY
from ..charger_entities import (
    boosts_on_own_solar,
    charger_conflicts,
    charger_is_disabled,
    FixableConflict,
    full_on_own_solar,
)
from ..power_energy import CHARGER_POWER_MAX_AGE_S, read_power_w
from ..charge_progress import (
    ChargeProgress,
    ChargeProgressFacts,
    connector_current,
    connector_status,
    START_ACK_TIMEOUT_S,
    START_HANDSHAKE_TIMEOUT_S,
)

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object


class Readings(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    @property
    def requested_current_a(self) -> int | None:
        """The last amps SpotNav explicitly asked this charger to use (manual start, schedule
        start callback, or, when nothing else is known, the current-limit entity's live value; see
        `async_start`). `None` means unknown and is never presented as a measured current.
        """
        return self._requested_current_a

    @property
    def setpoint_current_a(self) -> int | None:
        """The current-limit entity's configured value, read live: independent of what SpotNav
        last asked for and never a measured charging current. `None` if no entity is configured or
        its state is unusable (see `_validate_current_limit_state`).
        """
        return self._current_limit_entity_value()

    @callback
    def use_found_energy_register(self, entity_id: str) -> None:
        """A lifetime register found after setup (`energy_register.async_watch_for_register`) is this
        charger's register from now on. Whatever counts with it starts from its first reading: a session
        or a requested-energy count begun without a register is never credited with energy from before.
        """
        if self.energy_register_entity_id == entity_id:
            return
        # A register of the charger's own replaces the energy counted from its power.
        self.energy_from_power = False
        self.energy_power_entity_id = None
        self.energy_register_entity_id = entity_id
        self.adapter.energy_entity_id = entity_id
        if self.plan is not None and self.plan.target_soc_percent is not None:
            # The stopping estimate moves with the register: watch it beside the reading.
            self._async_arm_target_listener()

    def energy_count(self) -> dict[str, Any]:
        """What the delivered energy is counted with: `source` is `register` (an energy register, the charger's own
        or one chosen), `smart_plug_power` or `charger_power` (energy integrated from that power sensor), or `none`;
        with the register read and the power sensor integrated, as entity ids."""
        if self.energy_from_power:
            source = "smart_plug_power" if self.power_entity_id is not None else "charger_power"
        else:
            source = "register" if self.energy_register_entity_id is not None else "none"
        return {
            "source": source,
            "register": self.energy_register_entity_id,
            "power": self.energy_power_entity_id if self.energy_from_power else None,
        }

    def energy_count_reports(self) -> bool:
        """Whether the delivered energy count can move: a register, or a power sensor that reports a power now (one
        that never reports integrates nothing, so it ends no charge)."""
        if not self.energy_from_power or read_power_w(self.hass, self.energy_power_entity_id) is not None:
            return True
        parts = getattr(self, "power_parts", None)
        return parts is not None and parts.power_w(dt_util.utcnow(), CHARGER_POWER_MAX_AGE_S) is not None

    @callback
    def set_integrated_energy_entity(self, entity_id: str) -> None:
        """The integrated-energy sensor was added: it is this charger's energy register, unless the
        person set one (then it is only an extra sensor and nothing reads it as the register).
        """
        if not self.energy_from_power:
            return
        self.energy_register_entity_id = entity_id
        self.adapter.energy_entity_id = entity_id

    @property
    def charge_progress(self) -> ChargeProgress:
        """What is known about whether the vehicle is taking the charge (`charge_progress.py`).

        Recomputed from current facts at every observation point, never derived by a caller.
        """
        return self._charge_progress.progress

    @property
    def charge_expected_now(self) -> bool:
        """Whether SpotNav expects this charger to be charging now: the charge control reports
        itself on (an accepted manual or scheduled Start), or the installed plan covers this
        instant. A plan whose stored instants cannot be read answers `False` rather than raising.
        """
        if (self._control_on and not self.resting) or self.top_off_until is not None:
            # A charger at rest in its own solar mode reads on, and nothing is expected of it.
            return True
        plan = self.plan
        if plan is None:
            return False
        try:
            windows = plan.windows
        except ValueError:
            return False
        now = dt_util.utcnow()
        return any(start <= now < end for start, end in windows)

    @property
    def completion_record(self) -> dict[str, Any] | None:
        """The last charge that ended because its plan was done, or `None`: `at` (ISO instant),
        `reason` (`target` reached, requested `energy` delivered, `plan_done`: the plan's last window, or
        the top-off after it, ended while it charged, or `vehicle_full`: the car stopped drawing by itself
        during the top-off) and, for a target, `target_soc_percent` and `soc_percent`.
        """
        return self._completion

    def _record_completion(self, reason: str, **facts: Any) -> None:
        self._completion = {"at": dt_util.utcnow().isoformat(), "reason": reason, **facts}

    @property
    def start_pending(self) -> bool:
        """Whether an accepted Start is still awaiting the charger's acknowledgement.

        Bounded: after `START_ACK_TIMEOUT_S` it is `False` again, since an unanswered command differs from
        a started charge the car is not taking. A pure read: the start is forgotten as answered where the charger's
        state is observed (`_observe_start_answered`), so a start once seen answered stays answered. While the charger
        reads its start handshake (`in_start_handshake`) and nothing was sent since the start, it stays pending up to
        `START_HANDSHAKE_TIMEOUT_S`: the charge it begins then is that start's, never one begun by itself.
        """
        sent_at = self._start_sent_at
        if sent_at is None or self._start_answered():
            return False
        elapsed = (dt_util.utcnow() - sent_at).total_seconds()
        if elapsed < START_ACK_TIMEOUT_S:
            return True
        return (
            elapsed < START_HANDSHAKE_TIMEOUT_S
            and self._last_switch_command == ("on", sent_at)
            and self.adapter.in_start_handshake()
        )

    def _start_answered(self) -> bool:
        """Whether the charger answers a start: it charges, it says its own scheduler holds the charge, or, on its
        own solar regulation, it holds the car back for want of surplus (the sun's start there is answered by the mode
        it selected, long before a charge)."""
        return self.charging or self.adapter.held_by_charger() or self.adapter.waits_in_own_solar()

    def _observe_start_answered(self) -> None:
        """At an observation of the charger's state (`_async_progress_state_changed`, `_notify`): a start of ours the
        charger answers is no longer on its way, even once the charge stops again before `START_ACK_TIMEOUT_S`."""
        if self._start_sent_at is not None and self._start_answered():
            self._start_sent_at = None

    @property
    def held_by_charger(self) -> bool:
        """Whether the charger's own scheduler or load balancer holds the charge."""
        return self.adapter.held_by_charger()

    @property
    def circuit_limit_a(self) -> float | None:
        """A limit outside SpotNav's reach that caps the charger below what SpotNav set (Easee's circuit dynamic
        limit), `None` when none is read or it does not cap. Read only."""
        return self.adapter.circuit_limit_a()

    def connection(self) -> tuple[str, str | None]:
        """The charger's connection state and the entity it came from (`charger_connection.py`)."""
        return self.adapter.connection()

    @property
    def states_unreported(self) -> bool:
        """Whether the charger has not yet reported anything usable: its status sensor (when one is
        configured) is missing, unavailable or unknown, and so is its charge control. Right after a
        restart this is every charger, and the card then says it is starting up rather than "off".
        """
        if self.adapter.status_readable():
            return False
        state = self.hass.states.get(self.charge_control)
        return state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    @property
    def charger_disabled(self) -> bool:
        """Whether the charger's own enable switch is off (Easee's `is_enabled`): it cannot start while
        it is, and SpotNav never writes that switch on its own (only a person's "Turn on" does).
        """
        return charger_is_disabled(self.hass, self.charge_control, self.adapter.platform)

    @property
    def charger_conflicts(self) -> list[FixableConflict]:
        """The charger's own modes that work against SpotNav now, and its own enable switch when it is off,
        each with the one write that would end it (`charger_entities.charger_conflicts`). Read, never written.
        """
        return charger_conflicts(
            self.hass, self.charge_control, self.adapter.platform, own_solar=self.own_solar_in_effect
        )

    @property
    def boosts_on_own_solar(self) -> bool:
        """Whether the charger, in its own solar mode for SpotNav (`own_solar_in_effect`), runs a mode of its own
        that takes the grid now (a zappi's boost timer in Eco+, `charger_entities.boosts_on_own_solar`): a charge
        that begins then is not the sun's."""
        return self.own_solar_in_effect and boosts_on_own_solar(
            self.hass, self.charge_control, self.adapter.platform
        )

    @property
    def car_full_on_own_solar(self) -> bool:
        """Whether the charger, on its own solar regulation, says the car is full (a zappi's status Completed,
        `charger_entities.full_on_own_solar`): it holds the car back for no want of surplus then, and the charge has
        ended as a full car ends any."""
        return self.on_own_solar and full_on_own_solar(self.hass, self.charge_control, self.adapter.platform)

    @property
    def charge_progress_subject(self) -> str:
        """The observation's subject: this connector, plan and charge control."""
        target = self.ocpp_target
        connected = "none" if target is None else f"{target.devid}:{target.connector_id}"
        plan = self.plan
        identity = "none" if plan is None else f"{plan.start}|{plan.end}|{plan.amps}"
        return f"{self.entry_id}|{self.charge_control}|{connected}|{identity}"

    def charge_progress_facts(self) -> ChargeProgressFacts:
        """One captured instant for the vehicle-side observation (`charge_progress.py`).

        Synchronous, read-only, and the only place those entity states are read: the connector's status
        sensor and current-import main state for the connector the target names (never the station-wide
        ceiling), this controller's expectation, and whether a Start is unanswered.
        """
        target = self.ocpp_target
        status: str | None = None
        current: float | None = None
        if target is None and not self.adapter.is_ocpp:
            # A charger that is not OCPP: the adapter's status sensor and measured current.
            status = self.adapter.progress_status()
            current = self.adapter.measured_current_a()
        if target is not None:
            states = self.hass.states
            status = connector_status(
                states.get(
                    connector_sensor_entity_id(self.hass, target, STATUS_CONNECTOR_KEY)
                )
            )
            current = connector_current(
                states.get(
                    connector_sensor_entity_id(self.hass, target, CURRENT_IMPORT_KEY)
                )
            )
        # A charger with a power sensor and no status sensor is judged by its power.
        power_mode = (
            target is None
            and not self.adapter.is_ocpp
            and not self.adapter.status_entity_id
            and self.power_entity_id is not None
        )
        return ChargeProgressFacts(
            expected=self.charge_expected_now,
            start_pending=self.start_pending,
            connector_status=status,
            current_import_a=current,
            subject=self.charge_progress_subject,
            power_mode=power_mode,
            power_w=read_power_w(self.hass, self.power_entity_id) if power_mode else None,
            idle_power_w=self.idle_power_w,
        )

    def measured_current_a(self) -> float | None:
        """The current the charger itself measures now, in A (its highest phase), or `None`.

        An OCPP connector's current-import main state for the connector the target names; else the
        adapter's measured-current sensors (`charger_profiles.current_sensor_keys`). Read-only; a
        setpoint is never a measurement.
        """
        target = self.ocpp_target
        if target is not None:
            return connector_current(
                self.hass.states.get(connector_sensor_entity_id(self.hass, target, CURRENT_IMPORT_KEY))
            )
        if self.adapter.is_ocpp:
            return None
        return self.adapter.measured_current_a()

    def measured_power_w(self) -> float | None:
        """The power a smart plug's power sensor measures now, in W, or `None` without one."""
        return read_power_w(self.hass, self.power_entity_id)

    @callback
    def charge_progress_changed(self) -> None:
        """The observation's grace period expired: tell the readers."""
        self._notify()

    @property
    def charge_origin(self) -> str | None:
        """Who started the running charge (`manual`, `solar`, `plan_window`, `other`, `min_soc`), or `None`."""
        return self._owner_origin

    @property
    def charging(self) -> bool:
        """Whether the charger is charging: its status sensor when one is configured and readable,
        else the charge control (the switch is on), exactly as before for a charger without one.
        """
        return self.adapter.charging_state()

    @property
    def _control_on(self) -> bool:
        """Whether a Start is in effect: charging, or the charge control enabled as commanded.

        A charger that reports what it is doing separately from whether it is enabled (its switch
        means not paused, its status says waiting for the car) must not be started again, and
        must still be stopped while enabled. For a plain switch the two are one fact.

        A charger whose start and stop have no state of their own to read (`enabled_state` `None`: Easee's resume and
        pause) would read on only while it charges, so a car that ends the charge itself (Easee's `completed`, the
        connector `SuspendedEV`) would read as the charge control turned off: the core heard the charger reported off,
        the plan lost its charge and the stop was counted as an outside pause, and the car's end of the plan's charge
        (`PlanChargeWatch`) never came. There SpotNav's own last command stands for the control while the car has
        finished (`_car_finished`): a resume of ours not followed by a pause of ours, an unplug or a plug-in
        (`resumed_by_us`) is on. Without one (a plug-in, a restart, a charge the charger or a person began) it reads off
        as before.
        """
        if self.charging or self.adapter.enabled_state() is True:
            return True
        return self._finished_with_control_on()

    @property
    def _plan_start_in_effect(self) -> bool:
        """`_control_on` as a plan window's start reads it: a charger on its own solar regulation, which the sun is
        handed, has a start in effect that is not the window's (`ChargerAdapter.in_other_start_mode`), so the
        window's start, at a plug-in or as a retry, is still to be sent."""
        return self._control_on and not self.adapter.in_other_start_mode(own_solar=False)

    def _finished_with_control_on(self) -> bool:
        """`_control_on`'s case of a charger without an enabled state whose car has finished the charge itself: on
        while SpotNav's last command was a resume of its own (`resumed_by_us`)."""
        if self.adapter.enabled_state() is not None or not self._car_finished():
            return False
        resumed = getattr(self.adapter.path, "resumed_by_us", None)
        return callable(resumed) and resumed() is True

    @property
    def charge_control_on(self) -> bool:
        """Whether a Start is in effect (`_control_on`): charging, or the charge control enabled."""
        return self._control_on

    @property
    def control_confirmed_off(self) -> bool:
        """Whether the charger reads stopped now: its charge control readable and off, and no status says it charges
        (`_control_observation` false). Unreadable is not stopped."""
        return self._control_observation is False and not self.charging

    @property
    def hands_off(self) -> bool:
        """Whether the car discharges through the charger (`ChargerAdapter.discharging`): SpotNav sends it nothing and
        decides nothing from what it reports until the discharge ends, as for a charge control it cannot read."""
        return self.adapter.discharging()

    @property
    def _control_observation(self) -> bool | None:
        """`_control_on` as an observation: `None` while the charge control cannot be read
        (missing, unavailable or unknown) and no status says the charger is charging, so a charge
        already running is never mistaken for one that just started (`window_hold.py`). A path whose
        enabled state is another entity (`StartStopPath.control_entity_id`) is read on that one.
        `None` too while the car discharges through the charger (`hands_off`): neither a charge that ended nor one
        that began.
        """
        if self.hands_off:
            return None
        if not self.charging:
            state = self.hass.states.get(self.adapter.path.control_entity_id or self.charge_control)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                return None
        return self._control_on

    @property
    def _stop_needed(self) -> bool:
        """Whether a Stop has anything to do: charging, or not known to be disabled. A button pair
        cannot say, so it is always pressed; a plain switch is turned off only while it is on.
        """
        return self.charging or self.adapter.enabled_state() is not False

    @property
    def _writes_current_at_start(self) -> bool:
        """Whether a session start writes the current through a non-OCPP path: the person opted in
        and the adapter can set one. OCPP's own opt-in is handled beside it, unchanged.
        """
        return (
            self.current_control != CURRENT_CONTROL_CHANGE_CONFIGURATION
            and self.adapter.capabilities.set_current
        )

    @property
    def is_commandable(self) -> bool:
        """Whether active control may act on this charger: OCPP's opt-in as ever, or an opted-in
        adapter that can set a current. A flash-stored one counts: the regulator cannot write it, but
        it can stop the charge when the fuse needs a lower current than that setting allows.
        """
        if self.current_control == CURRENT_CONTROL_CHANGE_CONFIGURATION:
            return True
        return self.adapter.capabilities.set_current

    @property
    def min_current_a(self) -> float:
        """The charger's floor, the lowest current it is written and below which a write is a pause: 6 A for an AC
        charger, the lowest power as a current per phase for a charger given a power (2.17 A for a DC charger at
        400 V, `execution/chargers/sigenergy.py`). Never read from a test double without an adapter floor: 6 A."""
        floor = getattr(self.adapter, "min_current_a", None)
        return floor if isinstance(floor, (int, float)) and not isinstance(floor, bool) else DEFAULT_MIN_CURRENT_A

    @property
    def running_min_current_a(self) -> float:
        """The floor for a write to a charge that is already running (the regulator's, the sun's): `min_current_a`,
        except for a DC charger while its status reads charging (`adapter.observed_charging`) with its running minimum recorded (`adapter.run_min_current_a`,
        `sigenergy.EVDC_RUN_MIN_CONFIRMED`), which may be lower. Never above `min_current_a`; a start always reckons
        with `min_current_a`."""
        floor = self.min_current_a
        # Only a reading that says charging (`charging_observation`): an unreadable status keeps the start floor.
        observed = getattr(self.adapter, "observed_charging", None)
        if not callable(observed) or observed() is not True:
            return floor
        run = getattr(self.adapter, "run_min_current_a", None)
        if isinstance(run, (int, float)) and not isinstance(run, bool) and 0.0 < run < floor:
            return float(run)
        return floor

    @property
    def is_switch_only(self) -> bool:
        """Whether this charger can only be switched on and off: SpotNav can start and stop it but not set its
        current (`is_commandable` is not). Load balancing and the sun reckon it at its switched current
        (`switched_current`) and pause or start it whole."""
        return not self.is_commandable and self.adapter.capabilities.start_stop
