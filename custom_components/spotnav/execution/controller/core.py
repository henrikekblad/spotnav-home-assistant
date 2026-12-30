"""The charging controller itself: one charger's state and the read-only views of the core's session. What it does
lives in the mixins beside it, each on this one state."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from ...const import (
    CONF_CHARGE_CONTROL,
    CONF_CURRENT_CONTROL,
    CONF_CURRENT_LIMIT_NONE,
    CONF_CURRENT_LIMIT,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_ENERGY_REGISTER_NONE,
    CONF_IDLE_POWER_W,
    CONF_PHASE_SWITCHING,
    CONF_POWER_ENTITY,
    DEFAULT_IDLE_POWER_W,
    DOMAIN,
)
from ...repairs import CoreFailureRepairs
from ...vehicles.ocpp_identity import energy_register_entity_for, OcppConnectorTarget
from ..car_plug_fallback import CarPlugFallback, plan_vehicle
from ..power_energy import integrated_energy_unique_id
from ..chargers.adapter import build_adapter, ChargerAdapter
from ..charge_progress import ChargeProgressObserver
from ..phase_switching import PhaseSwitchState
from ..plan_car_ended import PlanChargeWatch
from ..car_start import CarRefusalWatch, CarStartMemory
from ..start_not_taken import StartNotTakenWatch
from ..switched_current import SwitchedCurrent
from ..target_stop import EstimateCheck, SocReading
from ..window_hold import WindowHold
from ..ownership_state import BalancingMemory, CarEndedRecord, HoldState, PersonHoldStops, SafetyHold
from ...core.ownership import CarFacts, NO_CAR_FACTS, owner_as_sent, spotnav_owned
from ...core.session import ChargeSession
from ..ownership_coverage import OwnershipCoverage, STORE_VERSION as COVERAGE_STORE_VERSION, store_key as coverage_key
from ..session_runner import SessionRunner
from .const import STORE_VERSION, _CORE_OWNER_ORIGIN
from .decide.missed_unplug import RegisterFall
from .plan_record import ChargingPlan
from .records import _record_view, store_key
from .results import AutomaticGate
from .values import ocpp_target_of
from .balancing import Balancing
from .car_ended import CarEnded
from .car_refusal import CarRefusal
from .limit_raise import LimitRaise
from .connection import Connection
from .core_feed import CoreFeed
from .current import Current
from .diagnostics import Diagnostics
from .holds import Holds
from .install import Install
from ...planning.phases import PhaseObserver
from .lifecycle import Lifecycle
from .person_hold import PersonHold
from .observation import Observation
from .phases import Phases
from .readings import Readings
from .record import Record
from .retries import Retries
from .solar import Solar
from .start import Start
from .stop import Stop
from .target import Target
from .topping_off import TopOff
from .windows import Windows

if TYPE_CHECKING:
    from ...debug_day import ChargerDay


class ChargingController(
    Lifecycle, Record, Readings, Observation, Connection, CarEnded, CarRefusal, LimitRaise, Install, Windows, Holds, Start, Stop,
    Current, Balancing, Phases, Solar, Retries, Target, TopOff, CoreFeed, Diagnostics,
):
    """Control one Home Assistant charger from SpotNav commands.

    A plan may carry a target state of charge, so the charge must also stop when the car reaches it
    (decision in `execution/target_stop.py`). The reading arrives as an injected callable; a controller
    built without one enforces nothing.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        config: dict[str, Any],
        *,
        soc_reader: Callable[[str | None], SocReading | None] | None = None,
        end_window_guard: Callable[[], bool] | None = None,
        vehicle_limit_reader: Callable[[str | None], float | None] | None = None,
        charger_power_entity_id: str | None = None,
        own_power_entity_id: str | None = None,
        power_parts: Any = None,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        # Hybrid mode's one hook into window-end handling (see `set_end_window_guard` and
        # `_async_end_callback`); `None` is inert.
        self._end_window_guard = end_window_guard
        # The one hook that tells the hold of a charge that starts by itself outside a window (`self._hold`, below)
        # something else owns the charger.
        self._hold_guard: Callable[[], bool] | None = None
        # Whether Auto waits for prices still to be published and has no plan yet (`set_price_wait_probe`): a charge
        # the charger begins by itself then is held as one outside a plan's windows is. `None`: no Auto, no wait.
        self._price_wait_probe: Callable[[], bool] | None = None
        # Whether the hold stopped a charge for Auto's wait for prices (no plan then): released by a start when the wait
        # ends with no plan (`release_price_wait_hold`). In memory only: a restart forgets it, and the hold stays.
        self._price_wait_held = False
        # The execution boundary every automatic decision asks first (`set_automatic_gate`); `None`
        # (a controller without one) lets every decision act.
        self._automatic_gate: AutomaticGate | None = None
        # What the site lets a start give the car (`set_start_cap`); `None` means no cap applies.
        self._start_cap: Callable[[], float | None] | None = None
        # Where a capped start says how much it took, so another start on the site in the same tick is given
        # only what is left (`set_start_cap`); `None` when nothing is reserved.
        self._start_reserve: Callable[[float | None], None] | None = None
        # Where a current written outside the site's regulator is told to the site (`set_start_cap`), so its
        # damper and step guard measure the next decision against what is really on the charger.
        self._site_record: Callable[[float, str], None] | None = None
        # The site's hold of its chargers during a person's hardware test (`set_test_hold`): while it holds, no start
        # of any kind goes out, and the site is told of each one refused.
        self._test_hold: Callable[[], bool] | None = None
        self._test_hold_refused: Callable[[], None] | None = None
        # Whether the car was last seen discharging through the charger (`hands_off`, `_observe_hands_off`): its start
        # and end are logged once each.
        self._hands_off_seen = False
        self._last_connected: bool | None = None
        # The charge clock (`charging_seconds`): seconds counted while charging, and since when it runs.
        self._charge_clock_s = 0.0
        self._charge_clock_since: datetime | None = None
        #: When a vehicle was last seen plugged in (known unplugged, then known plugged in). Persisted: a
        #: charge counted per plug-in must not start counting again after a restart.
        self._plugged_in_at: datetime | None = None
        # Whether this controller saw that plug-in itself (a change from known unplugged), and when it first
        # knew of a car connected without seeing it arrive (the first connection known after a restart, or
        # one that became known later): what `plugged_in_since` and `plugged_in_for_count` answer from.
        self._plug_in_seen = False
        self._first_known_connected_at: datetime | None = None
        # The connection went unknown while a car was known connected (`_observe_connection`).
        self._connection_gap = False
        # Who is told about a plug-in or an unplug (`set_connection_handler`); it answers whether it
        # takes care of starting an open window itself (Auto replans first).
        self._connection_handler: Callable[[str], bool] | None = None
        # Who hears of a plug-in, an unplug, or the first connection known after a restart, with the
        # connection before it (`set_connection_observer`): the execution boundary, whose manual pause ends
        # with the plug-in session.
        self._connection_observer: Callable[[bool | None, bool], None] | None = None
        # The plan's charge in an open window, watched for the car ending it by itself (`_look_at_plan_charge`), and
        # who is told when it did: the car whose level is read, and whether it is full (`set_car_ended_observer`).
        self._plan_watch = PlanChargeWatch()
        self._plan_watch_cancel: Callable[[], None] | None = None
        self._car_ended_observer: Callable[[str | None, bool], None] | None = None
        # The car refusing the current the charger offers in a charge SpotNav runs (`execution/car_start.py`): since
        # when, and this plug-in's start of the charge in the car and notice (`_look_at_car_start`); who names the car
        # and its target outside the plan's charge (`set_car_start_target`).
        self._car_refusal = CarRefusalWatch()
        self._car_start = CarStartMemory()
        # A start the car did not take, for the card (`execution/start_not_taken.py`).
        self._start_not_taken = StartNotTakenWatch()
        self._car_start_target: Callable[[], tuple[str | None, float | None]] | None = None
        # A notice told before this start of Home Assistant is looked for once, while the car is still connected
        # (`_restore_car_refuses`); never after an unplug seen here.
        self._car_refuses_restore_pending = True
        # When the plan's watch last saw the car end the plan's charge by itself, with the plug-in's generation
        # (`_async_plan_car_ended`): a car stopped at its own limit has it raised only soon after, in that plug-in
        # (`_limit_raise_charge_runs`). Memory only: after a restart nothing is raised on it.
        self._plan_car_ended: tuple[int, datetime] | None = None
        # The plug-in (its generation), the car and the target for which no raise came by `RAISE_AFTER_PLAN_END_S` after
        # the car ended the plan's charge (`_look_at_limit_raise_give_up`): no raise is expected for that target any
        # more, and the car's own limit caps it. Another target or car, a person's Start or a new plug-in expects a
        # raise again. Memory only, as `_plan_car_ended`: after a restart a raise is expected again until the car ends a
        # charge of the plan's once more.
        self._limit_raise_given_up: tuple[int, str, float] | None = None
        # When a person last pressed Start (`clear_limit_raise_given_up`): the give-up counts only a car's end of the
        # plan's charge after it, so a Start keeps it dropped for the plug-in until the car ends a charge again.
        # Memory only, as `_limit_raise_given_up`.
        self._limit_raise_started_at: datetime | None = None
        # Asks the car's integration for a fresh reading of a car (`set_reading_asker`); answers whether it could.
        self._reading_asker: Callable[[str | None], bool] | None = None
        # The car Auto plans for, for a plan that names none (`set_planned_car`).
        self._planned_car: Callable[[], str | None] | None = None
        # The car asked for a fresh reading because an estimate reached the target (`_confirm_estimate`), and the
        # timer that looks again when the wait for its answer is over. In memory: a restart asks again.
        self._estimate_check: EstimateCheck | None = None
        self._estimate_check_cancel: Callable[[], None] | None = None
        # While a plan is installed: the target stop record of the plan it replaces (`_install_locked`), so a new
        # plan the same stop already satisfies ends without a second completion (`_enforce_target_locked`).
        self._replaced_target_stop: dict[str, Any] | None = None
        # The look again at a charge a person's Stop holds off once the gap after the last stop is over (C7, the core's
        # `hold_stop_*`).
        self._person_hold_retry_cancel: Callable[[], None] | None = None
        # The task of such a stop: whether one is running (from its spawn), and when the last one ended. An observation
        # of this controller's own task, read as the fact `hold_stop_overdue` (`_hold_stop_overdue`).
        self._person_hold_task_running = False
        self._person_hold_task_ended_at: datetime | None = None
        # Whether the task that ends a boost under a person's Stop runs (`PersonHold._async_end_boost`): one at a time.
        self._boost_end_task_running = False
        # The stops under a person's Stop (`person_hold.py`): it keeps its state here, above.
        self._person_hold = PersonHold(self)
        # Counts plug-in sessions that ended (an unplug, a first report of no car): a command's failure branch
        # that would put back what was held for a session compares it, so an unplug while the command was on
        # its way wins (`_session_unchanged`).
        self._session_generation = 0
        # The appointment at which an automatic stop the charger's control did not execute is decided again
        # (`_automatic_stop_locked`), or `None`.
        self._stop_retry_cancel: Callable[[], None] | None = None
        # The look at an automatic stop that went out (`STOP_CHECK_S`): its timer, the stop it is for, and how many
        # times the decision was taken again while the charge was never seen off.
        self._stop_check_cancel: Callable[[], None] | None = None
        self._stop_check_sent_at: datetime | None = None
        self._stop_check_what = "the stop"
        # Whether `balancing_current` said it reckons the running charge at an assumed current.
        self._assumed_told = False
        self._stop_check_tries = 0
        # A command not sent because the charger was not ready (`_owe`): since when, whether a start or stop decision
        # and whether a session's current is owed, and the watch that takes them up again once it is.
        self._owed_since: datetime | None = None
        # When the last wait ended, and the waits of the outage logged last (`OWED_OUTAGE_GAP_S`).
        self._owed_ended_at: datetime | None = None
        self._owed_waits = 0
        # When this controller started (a start of Home Assistant, or a reload): a charger offline soon after it is
        # reconnecting, told at info level (`OWED_START_GRACE_S`).
        self._started_at: datetime | None = datetime.now(UTC)
        self._owed_command = False
        self._owed_current = False
        self._owed_settling = False
        self._owed_cancel: Callable[[], None] | None = None
        # A changed charging current the charger's write policy held back (`_apply_setting_current_locked`): owed, and
        # the appointment that writes it once the policy allows. In memory only: a restart's next start writes it.
        self._setting_write_owed = False
        self._setting_retry_cancel: Callable[[], None] | None = None
        # A window's start that has not taken is decided again (`START_RETRY_AFTER_S`): when the start was, the end of
        # the window it opened, how many retries went out, the appointment of the next, and a generation that a new
        # start or a cancel moves on (a retry decided under an older one sends nothing more). In memory only.
        self._start_retry_since: datetime | None = None
        # A start sent to a charger that read its stop option, watched for what becomes of it
        # (`_look_at_stop_exit`), and the refusals seen in a row: a charger that may learn to rest.
        self._stop_exit_sent_at: datetime | None = None
        # Whether the control was seen off its stop option since that start (the mode asked for showed).
        self._stop_exit_left = False
        self._stop_exit_refusals = 0
        self._stop_exit_refused_at: datetime | None = None
        # The starts out of its stop a charger that has learnt to rest took in a row, and whether the one watched
        # counts as one (`stop_exit.counts_as_taken`: not one sent just after a plug-in).
        self._stop_exit_taken = 0
        self._stop_exit_counts = True
        self._start_retry_window_end: datetime | None = None
        self._start_retry_count = 0
        self._start_retry_generation = 0
        self._start_retry_cancel: Callable[[], None] | None = None
        self._start_retry_last: dict[str, Any] | None = None
        # The look at a charge load balancing stopped in an open window (`UNHELD_CHECK_S`): its appointment and how
        # many times it found a command of ours still on its way. In memory only.
        self._unheld_check_cancel: Callable[[], None] | None = None
        self._unheld_check_tries = 0
        # Whether the look found the charger still reading on and looked once more; and the end of the window whose
        # start it decided again (once per window). In memory only.
        self._unheld_check_relooked = False
        self._unheld_restart_window_end: datetime | None = None
        # A person's Stop as an older release stored it (`person_stopped`), read once at the restore for
        # the execution boundary to take over as its manual pause (`take_legacy_person_stop`).
        self._legacy_person_stopped = False
        # What the record last saved of the facts below that change outside a plan's own saves (a balancing
        # pause and the charge it held, the hold's session, who started the charge, the adapter's memory):
        # a change is saved soon (`_save_memory_soon`), so a restart does not forget it.
        self._saved_memory: tuple[Any, ...] | None = None
        # Solar's battery-credit back-off (`site/solar_surplus.py`): until when a charging battery is not
        # counted, and how long the next back-off is. Kept here, and persisted, so neither a restart nor a
        # rebuilt solar controller forgets it.
        self._credit_backoff_until: datetime | None = None
        self._credit_backoff_next_s: float | None = None
        # Solar's wait after a charge the car ended by itself (`car_stopped`, `vehicle_full`): a plain record
        # the solar coordinator writes and reads (`SolarExecutionCoordinator._keep_ended`), persisted for the
        # same reason as the back-off above. `None` when there is nothing to keep.
        self._solar_car_ended: dict[str, Any] | None = None
        # Whether `async_initialize` has restored the saved state: until then what this controller says
        # about a charge (its origin, a person's Stop) is not yet known.
        self._restored = False
        # Whether the plan's timers were armed once since the restore (`_reschedule_locked`): the restore arms only
        # what nothing armed before it (`async_initialize(arm=False)`, then a plan installed by the first calculation).
        self._armed = False
        # When this controller last sent a stop, until the charger is seen to stop: a charge still
        # running then is one being stopped, not one the charger began by itself.
        self._stop_sent_at: datetime | None = None
        # When the last stop went out, while it settles (`_stop_settling`): cleared by a start of ours sent after it
        # and by the charger seen charging again after it was seen not to. `_seen_charging` is the last report.
        self._stop_settle_since: datetime | None = None
        # When load balancing's last safety stop went out, while it is still the stop settling (`_stop_settle_since`
        # the same): the regulator's next passes are that stop on its way (`_safety_stop_settling`).
        self._safety_stop_since: datetime | None = None
        # Whether the charger's "the car finished" (`charger_connection.FINISHED`) came without a stop of ours behind
        # it, as seen when it began (`_observe_finished`); `None` while it does not say so, or since a restart.
        self._finished_by_car: bool | None = None
        # The plan (`_finished_key`) a window's start was already tried for while the car had finished, and the car's
        # level then: one try per plan, again when the car's level has dropped since (`_finished_repeat`).
        self._finished_tried: tuple[Any, ...] | None = None
        self._finished_tried_soc: float | None = None
        self._seen_charging: bool | None = None
        # Whether the last `_stop_locked` sent nothing because a stop of ours still settled.
        self._stop_settled = False
        # The stop last carried out was a rest in the charger's own solar mode (`_stop_locked`), for its result.
        self._stop_rested = False
        # When a stop last ended a boost of the charger's own, at rest in that mode (`_stop_locked`).
        self._boost_stop_at: datetime | None = None
        # Whether a boost that began under a person's Stop was ended in this plug-in (`PersonHold._async_end_boost`):
        # the one ending, so a boost that begins after it is the person's and stays. Until the unplug
        # (`_connection_changed`). In memory only, as the stops under a person's Stop and their give-up are (the
        # core's `TRANSIENT_FIELDS`): after a restart a boost seen under the Stop is ended once more. That is the side
        # the Stop is on; the other, a boost that charges from the grid under a Stop because a record said one was
        # ended (in a plug-in that may be over, unseen), is not.
        self._boost_ended_under_stop = False
        # The plan whose end was last left to the car (`async_end_plan_need_met`), so that is said once per plan.
        self._left_to_car: ChargingPlan | None = None
        # A stop command on its way to the charger: the regulator writes no current meanwhile, since on
        # some chargers (Easee) a current written while the stop lands lifts it again.
        self._stop_in_flight = False
        # Load balancing's stop (`_regulated_stop`) between its decision and its result: the watches of a person's and
        # the plan's charge read the charger turned off then as balancing's pause, never as the car ending the charge.
        self._balancing_stop_in_flight = False
        # A start of ours on its way (`_start_locked`, from the moment the charge is SpotNav's until the start
        # returns): an observation of the command, not ownership. The hold counts such a charge SpotNav's
        # (`_spotnav_owned`) before the start's result gives the session its owner.
        self._start_in_flight = False
        # Shut down (`async_shutdown`): a regulator step that still holds this controller (the entry unloaded
        # while the step waited) sends the charger nothing more.
        self._shut_down = False
        # Set once the charger was handed back at its entry's disable (`retire_record`): nothing saves over the
        # record the hand-back left.
        self._record_retired = False
        # The owner as the two owner fields when readers were last told (`_notify`): a decision that changes it after
        # the feed's own `_notify` ran tells them again (`_owner_settled`).
        self._owner_told: tuple[str | None, bool] = (None, False)
        # A start (`start`) or a stop (`stop`) of ours that went out in the feed still open, whose result the core
        # decides at that feed's end. Until then the owner reads as that command makes it (the start's owner the core
        # awaits, nobody's after a stop), so what the feed tells its readers meanwhile (the site's regulator, the sun) is
        # not the owner before it, and a save meanwhile writes it so. An observation of the command in flight, as
        # `_start_in_flight`; cleared where the feed is over.
        self._command_unfed: str | None = None
        self.charge_control: str = config[CONF_CHARGE_CONTROL]
        # "None" in the card: no current entity, no current control and no automatic session-limit lookup.
        self.current_limit_none: bool = bool(config.get(CONF_CURRENT_LIMIT_NONE))
        self.current_limit: str | None = (
            None if self.current_limit_none else config.get(CONF_CURRENT_LIMIT) or None
        )
        # How this charger's current may be set. Absent or empty records the request without
        # applying it; the explicit opt-in is the only value that changes behaviour (see const.py).
        self.current_control: str = "" if self.current_limit_none else config.get(CONF_CURRENT_CONTROL) or ""
        # OCPP control identity: which connector of which charge point every OCPP write is about.
        self.ocpp_target: OcppConnectorTarget | None
        self.ocpp_target, self.ocpp_target_source = ocpp_target_of(hass, config)
        # `manual_kwh` delivered-energy accounting: the stored override if any, otherwise the same
        # connector's cumulative `Energy.Active.Import.Register` sensor, found through the
        # registries and the entity's key (`ocpp_identity.energy_register_entity_for`), never by
        # constructing an entity id.
        # A person's "none" (`CONF_ENERGY_REGISTER_NONE`) switches the automatic lookup off.
        self.energy_register_entity_id: str | None = config.get(CONF_ENERGY_REGISTER_ENTITY) or None
        if (
            self.energy_register_entity_id is None
            and self.ocpp_target is not None
            and not config.get(CONF_ENERGY_REGISTER_NONE)
        ):
            self.energy_register_entity_id = energy_register_entity_for(hass, self.ocpp_target)
        # A charger behind a smart plug: its power sensor. With no energy register of its own, SpotNav's
        # integrated-energy sensor (`sensor.py`) stands in for one once it exists.
        self.power_entity_id: str | None = config.get(CONF_POWER_ENTITY) or None
        self.idle_power_w: float = float(config.get(CONF_IDLE_POWER_W) or DEFAULT_IDLE_POWER_W)
        # The power sensor the integrated energy is counted from: the smart plug's, else, for a detected charger
        # whose integration has no lifetime register, the charger's own (`energy_register.charger_power_counted`).
        # The charger's own is read for nothing else: it is no smart plug.
        self.energy_power_entity_id: str | None = (
            None if self.energy_register_entity_id is not None else self.power_entity_id or charger_power_entity_id
        )
        self.energy_from_power: bool = self.energy_power_entity_id is not None
        # The charger's own power sensor, whatever its energy is counted from: what it is read drawing where the site
        # reads no current for it (`solar_execution.charger_draw_w`), a measurement only.
        self.own_power_entity_id: str | None = own_power_entity_id or charger_power_entity_id
        # The parts that stand in for that sensor while it cannot be read, where it is a sum (a zappi's CTs,
        # `execution/power_parts.py`); `None` elsewhere.
        self.power_parts: Any = power_parts
        if self.energy_from_power:
            self.energy_register_entity_id = er.async_get(hass).async_get_entity_id(
                "sensor", DOMAIN, integrated_energy_unique_id(entry_id)
            )
        # How this charger is started, stopped, read and given a current (`chargers/adapter.py`):
        # the OCPP `ChangeConfiguration` path and the generic switch are two of its parts. The
        # target is read through a getter, so the OCPP part always sees the controller's own.
        self.adapter: ChargerAdapter = build_adapter(
            hass,
            config,
            ocpp_target=lambda: self.ocpp_target,
            energy_entity_id=self.energy_register_entity_id,
            delegates_solar=lambda: self.own_solar_regulation,
        )
        # While a person's Stop holds and the charger's own reading says nothing, the car's plug sensor stands in for
        # it (`car_plug_fallback.py`): the controller arms it (`_watch_car_plug`), the adapter reads it.
        self._car_plug = CarPlugFallback(
            hass, vehicle=lambda: plan_vehicle(hass, entry_id), on_update=self._on_car_plug_update
        )
        self.adapter.connection_fallback = self._car_plug.reading
        self._car_plug_ticks = 0
        # The last connection stated came from the car's plug sensor, and the charger has said nothing since.
        self._plugged_by_car = False
        # The charger's per-session energy register, at a charger whose profile says it falls back to zero at a plug-in
        # only (`_arm_session_register`), and its watch: a fall while the charger reads connected is an unplug it never
        # reported (`decide/missed_unplug.py`). The fall kept until its report has settled, with its timer.
        self._session_register_entity: str | None = None
        self._session_register_cancel: Callable[[], None] | None = None
        self._register_fall: RegisterFall | None = None
        self._register_fall_cancel: Callable[[], None] | None = None
        # While such an unplug and the plug-in after it are told (`_tell_missed_unplug`): the signal that gave it away
        # and the earliest the unplug can have been. The last one told, for the diagnostics. In memory only.
        self._missed_unplug: str | None = None
        self._missed_unplug_not_before: datetime | None = None
        self._last_missed_unplug: dict[str, Any] | None = None
        self.plan: ChargingPlan | None = None
        # How this controller reads a vehicle's state of charge, or `None` when it enforces no
        # target.
        self._soc_reader = soc_reader
        # The vehicle's own charge limit (`SocReader.vehicle_max_percent`), or `None` when unknown.
        self._vehicle_limit_reader = vehicle_limit_reader
        # The record of the last target stop, persisted with the plan (see `_async_save`).
        # Written only by the target-stop path.
        self._target_stop: dict[str, Any] | None = None
        # True from when a reached target is about to stop the charge until the stop completes.
        self._target_stopping = False
        # The last time a charge ended because its plan was done (`completion_record`). In memory only:
        # a restart is not a completion.
        self._completion: dict[str, Any] | None = None
        # While the car finishes a charge to its own limit past the plan's last window (`top_off.py`):
        # the latest it may run to (persisted, so a restart resumes or ends it), since when the car has
        # drawn nothing (in memory: a restart looks afresh), and the top-off's own timers.
        self._top_off_until: datetime | None = None
        self._top_off_idle_since: datetime | None = None
        # Since when the car has drawn nothing with the charge on, at every report and plan watch (`_observe_car_idle`):
        # the last window's end leaves on only a car idle `top_off.IDLE_S` in a row. In memory only.
        self._car_idle_since: datetime | None = None
        self._top_off_cancels: list[Callable[[], None]] = []
        # The one state-change subscription, alive while a plan with a target is (see
        # `_async_reschedule`).
        self._state_listener_cancel: Callable[[], None] | None = None
        # The last amps SpotNav explicitly asked for; distinct from `plan.amps` (a manual start
        # with no schedule sets it too) and from `setpoint_current_a` (the entity's live value,
        # which can drift).
        self._requested_current_a: int | None = None
        # The current this charger draws when its current cannot be set, only switched on and off
        # (`execution/switched_current.py`): learned by the site from its readings, kept across a restart.
        self._switched = SwitchedCurrent()
        # The last start or stop command sent to the charge control, and when: a site step is learned only from an
        # edge SpotNav made (`SwitchedCurrent.begin_edge`).
        self._last_switch_command: tuple[str, datetime] | None = None
        # Whether that command was the sun's start on, or a stop out of, the charger's own solar regulation: the site's
        # step at such an edge is the surplus the charger took, never its switched current.
        self._last_switch_own_solar = False
        # Whether the last start (`_start_locked`) was held back by load balancing for want of room below the floor:
        # what that start's result says (`balancing_held`), read where the start returns. Not ownership: an
        # observation of the start itself, so it reads the same whether or not the core keeps load balancing's memory.
        self._start_held_back = False
        # Whether that hold was for a current that could not be written (`_hold_start_unlimited`), and whether it has
        # been said since a start last went out: the regulator's resume backs off on the first, the log on the second.
        self._start_unwritten = False
        self._start_unwritten_told = False
        # Whether load balancing's stop for an overload was the last command that went out in this plug-in
        # (`_regulated_stop`): until a start goes out, the charger's own solar mode is selected only with room for its
        # whole switched current (`_start_command_locked`). Saved (`OVERLOAD_STOPPED_STORE_KEY`), only while it holds:
        # a restart must not let that mode back with room for the minimum, should a new plan end what load balancing
        # holds back before its resume.
        self._overload_stopped = False
        # When a Start this controller accepted was sent to the charge control while the charger
        # has not reported it on yet, else `None`.
        self._start_sent_at: datetime | None = None
        # When (monotonic s) the charger was last read not drawing, by what only measures
        # (`solar_execution._held_idle_draw`): a dropout of its entities soon after still counts as nothing.
        self.idle_seen_at: float | None = None
        # The site's net grid power (W) when that dropout was first read (`_held_idle_draw`): a jump in the import
        # since ends the hold early (the charger may be charging on its own while it is away).
        self.idle_unread_grid_w: float | None = None
        # Who asked for the Start that was last accepted and when, for the charge session record.
        self._start_cause: tuple[str, datetime] | None = None
        #: A session start found its current's target unavailable (a number that exists only while
        #: a session runs): written once that target reports.
        self._start_write_pending = False
        # The vehicle-side observation (`charge_progress.py`): one passive value plus the grace
        # timer. Built with this controller as its host, hence a protocol rather than an import.
        self._charge_progress = ChargeProgressObserver(self)
        # The one state-change subscription the observation needs, armed for this controller's
        # life (see `_async_arm_progress_listener`).
        self._progress_listener_cancel: Callable[[], None] | None = None
        # What a running charge shows about the phases it uses (`planning/phases.py`), sampled on a timer.
        self._phase_observer = PhaseObserver()
        self._phase_timer_cancel: Callable[[], None] | None = None
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(entry_id))
        # Whether the charger's stopped state is one SpotNav made itself (a plan waiting, the sun, a balancing pause, a
        # target reached, the hold): only such a stop is undone when the charger is handed back
        # (`charger_handback.py`). Cleared by any start, a person's Stop or pause, and a charge or an "on" control seen
        # with no stop of ours on its way. Saved (`OWN_STOP_STORE_KEY`).
        self._own_stop = False
        # When load balancing last stopped this charger's charge because the charger would not take the lower current
        # yet (`safety_stop: rate_limited`): for the next days each write keeps room free below the fuse
        # (`site/regulator.py` `rate_limit_margin_a`). Saved (`RATE_LIMITED_STOP_STORE_KEY`), only once there was one.
        self._rate_limited_stop_at: datetime | None = None
        # `_handback_facts` as last saved.
        self._saved_handback: tuple[Any, ...] | None = None
        self._timer_cancels: list[Callable[[], None]] = []
        self._listeners: set[Callable[[], None]] = set()
        # Who wants to know what Home Assistant reports for the charge control, as opposed to what
        # this integration asked for.
        self._charge_state_listeners: set[Callable[[], None]] = set()
        self._charge_state_cancel: Callable[[], None] | None = None
        # The one operation lock for the plan, its timers and its persisted record.
        self._lock = asyncio.Lock()
        # Serialises every `AssignedCurrent` read-modify-write (the site regulator's, a Start's and
        # the active-control restore's).
        self._assign_lock = asyncio.Lock()
        # The charge-ownership core's runner (`session_runner.py`), fed at every happening that may change who owns the
        # charge or which person intent holds: the car-ended facts the last decision read, and the sun's part of the
        # hold guard.
        self._core_car_facts: CarFacts = NO_CAR_FACTS
        self._core_unobserved = False
        self._solar_hold_probe: Callable[[], bool] | None = None
        # The charge control's last readable state, which the hold of a charge that starts by itself outside a window is
        # decided from (`window_hold.py`). The hold and its memory are the core's.
        self._hold = WindowHold()
        # Phase switching for solar (`phase_switching.py`): the charger's option (`CONF_PHASE_SWITCHING`, off unless its
        # entry data says true), what the switching of this plug-in has come to (persisted with the record), the timer
        # that gives up a switch the read-back never confirmed, and whether that was said in this plug-in.
        self._phase_switching_config: bool = config.get(CONF_PHASE_SWITCHING) is True
        # The site's say on the sun handed to the charger's own solar regulation (`set_own_solar_gate`).
        self._own_solar_gate: Callable[[], bool] | None = None
        self._phases = PhaseSwitchState()
        # The debug bundle's keeper of this charger's plug-ins (`set_debug_day`), `None` until setup gives it.
        self._debug_day: ChargerDay | None = None
        self._phase_confirm_cancel: Callable[[], None] | None = None
        self._phase_warned = False
        # Three phases were tried back once after switching was given up in this plug-in (`_restore_three_phases_locked`).
        self._phase_restore_tried = False
        # The pause around a switch (`PhaseSwitchState.pause_step`): its next look's timer, and whether the last switch
        # the sun asked for waited because the charger had no pause left in its budget (`phase_switch_deferred`).
        self._phase_pause_cancel: Callable[[], None] | None = None
        self._phase_switch_deferred = False
        self._core_report_verdict: frozenset[tuple[str, str]] | None = None
        # The manual pause the core decided for the plug-in or unplug being told (`core_connection_manual`).
        self._core_connection_manual: Any = ...
        self._core_hold_verdict: frozenset[tuple[str, str]] | None = None
        # The core's session as last saved (`SESSION_STORE_KEY`), and the debounced save of a change (`_persist_session`).
        # One writer: every save (`_async_save`) writes the record with the rest of the charger's state.
        self._session_saved: ChargeSession | None = None
        self._session_dirty_since: datetime | None = None
        # A Repairs issue when the core's decisions keep failing while it drives (`SessionRunner.failed`).
        self._failure_repairs = CoreFailureRepairs(hass, entry_id, self._repairs_name)
        self._runner = SessionRunner(
            persist=self._persist_session,
            settled=self._owner_settled,
            # What the core has seen per event kind, kept across restarts in a store of its own (read back at the
            # restore, removed with the entry).
            coverage=OwnershipCoverage(store=Store(hass, COVERAGE_STORE_VERSION, coverage_key(entry_id))),
            name=entry_id,
            on_failure=self._failure_repairs.failed,
            # The person intent the execution boundary keeps, which the session's must equal after the boundary wrote it.
            intent=self._boundary_intent,
        )

    # One read path for ownership. The charge session is the truth: the owner, load balancing's memory, the safety
    # hold, C7's stops, the car-ended record, the hold's memory and the known connection are read from it through these
    # accessors, in the shapes the controller reads them (`ownership_state.py`), and only the core's decisions change
    # them. `tests/test_ownership_access.py` keeps every other method off the session's fields.

    @property
    def _core_owner(self) -> tuple[str | None, bool]:
        """The session's owner as the two owner fields readers name (`_CORE_OWNER_ORIGIN`: nobody's
        and the charger's own are `(None, False)`); a start or a stop of ours that went out in the feed still open
        reads as the owner it makes (`core.ownership.owner_as_sent`)."""
        return _CORE_OWNER_ORIGIN.get(owner_as_sent(self._runner.session, self._command_unfed), (None, False))

    @property
    def _owner_origin(self) -> str | None:
        """Who started the charge that is running (`charge_origin`), or `None`: only the core's decisions change it (a
        start's result, a stop's, a report of the charger off, a hand-over with no command, a restart)."""
        return self._core_owner[0]

    @property
    def _is_plan_charge(self) -> bool:
        """Whether the charge that runs is the plan's: the session's owner is `plan` or `top_off`."""
        return self._core_owner[1]

    @property
    def _balancing(self) -> BalancingMemory:
        """Load balancing's memory: its pause was the last thing done, and the charge it holds back, whose was it
        (today's origin and plan flag of the core's owner, `_CORE_OWNER_ORIGIN`; nobody's is `(None, False)`). The
        core decides it (`BalancingPause`'s result, a start and its result, a stop's result, a plug-in, an unplug, a
        new plan, `BalancingDropped`, a restart)."""
        session = self._runner.session
        if not session.balancing_paused:
            return BalancingMemory(paused=False, charge=None)
        return BalancingMemory(paused=True, charge=_CORE_OWNER_ORIGIN.get(session.paused_origin or "", (None, False)))

    @property
    def _safety(self) -> SafetyHold:
        """The safety hold of the charge load balancing holds, and its last safety stop (`BalancingPause`'s result, a
        resume, a plug-in, an unplug)."""
        session = self._runner.session
        return SafetyHold(held=session.held_for_safety, stopped_at=session.safety_stopped_at)

    @property
    def _c7(self) -> PersonHoldStops:
        """C7: the stops of a charge the charger began by itself under a person's Stop (a report's or a timer's C7, the
        task's `Recheck` and its result, a person's Stop or Start, a plug-in, an unplug)."""
        session = self._runner.session
        return PersonHoldStops(
            stop_pending=session.hold_stop_pending,
            stop_times=list(session.hold_stop_times),
            tried_at=session.hold_tried_at,
            gave_up=session.hold_gave_up,
        )

    @property
    def _car_ended(self) -> CarEndedRecord:
        """The car-ended record of this plug-in (`CarEnded`, `CarLevelRead`, a plug-in, an unplug, a person's Start, a
        restart)."""
        return _record_view(self._runner.session.car_ended)

    @property
    def _hold_state(self) -> HoldState:
        """The hold's memory (`held`, `overridden`: a report's hold or override, the re-arm's stop and its result, a
        window's start, a plug-in, an unplug), and whether the charge is SpotNav's (`_spotnav_owned`)."""
        session = self._runner.session
        return HoldState(held=session.held, overridden=session.overridden, owned=self._spotnav_owned())

    def _spotnav_owned(self) -> bool:
        """Whether the charge is SpotNav's, as the hold reads it: the session's owner is one of SpotNav's or a start of
        SpotNav's for one awaits its result (`core.ownership.spotnav_owned`), or a start of ours is on its way and its
        result not fed yet."""
        return spotnav_owned(self._runner.session) or self._start_in_flight

    @property
    def _plugged(self) -> bool | None:
        """The last connection the charger reported in so many words: a plug-in or an unplug is decided where its
        feed begins (`PlugIn`, `Unplug`), and a restart clears it."""
        return self._runner.session.plugged

    def _repairs_name(self) -> str:
        """What a Repairs issue calls this charger: its entry's title, read when the issue is raised."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        return entry.title if entry is not None and entry.title else self.entry_id
