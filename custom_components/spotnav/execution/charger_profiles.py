"""What is known, per Home Assistant integration, about driving a charger from outside.

Pure data, read from each integration's own source: which
entities start and stop it, which one takes a current, which sensor says it is charging and with
which values, where its lifetime energy register and its measured current are, which of its own
modes fight an external controller, and the **write policy** that keeps SpotNav from harming it.

Entities are matched by platform plus `translation_key` or the tail of the `unique_id`, never by
entity id or friendly name (`config_flow/charger_detection.py`). An integration that is not listed is
still usable through the generic flow; it then gets `DEFAULT_POLICY`, the conservative one.

`WritePolicy` is what the adapter enforces (`execution/chargers/`):

* `min_interval_s`: the least time between two writes of the current (cloud APIs answer 429 or get
  abused; Zaptec asks for minutes);
* `max_writes_per_minute`: a sliding window on top of it (Easee: 20 setting changes a minute);
* `flash_stored`: the setting lives in flash (or a schedule/parameter store), so it is written at a
  session start at most and **never from the regulator loop**;
* `zero_pauses`: writing 0 A pauses the charge, so SpotNav never writes below the 6 A floor and uses
  its stop instead;
* `ignored_while_paused`: a write while the charger is paused only stores the value (Peblar) or, for
  Easee, a limit above 0 would resume it, so the current is written after the start, never before,
  and not while paused;
* `installation_wide`: the number caps every charger of an installation (Zaptec), so it is used only
  when the installation has a single charger;
* `resend_after_plug_in`: the charger forgets the limit on plug-in and reboot (Easee), so it is sent
  again;
* `state_is_not_setpoint`: the number's state is not what the charger applies (OpenEVSE reads its stored
  soft maximum while a write is a per-session claim), so "the number already shows the target" never
  skips a write, and the setpoint is what was last written;
* `max_pauses_per_10min`: the vendor's relay-protection budget for pausing (Peblar: three in a rolling
  ten minutes); a stop beyond it lowers the current to the floor instead;
* `session_bound`: the number exists only for a running session (OCPP's session limit): it is
  unavailable before the transaction and `unknown` after it starts until the first write, so `unknown`
  is writable and a write that found it unavailable is retried once the session is there.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

#: What the platform is to SpotNav.
ROLE_CHARGER: Final = "charger"
#: Another controller owns the charger (evcc, openWB): warn, never pre-select.
ROLE_EXTERNAL_CONTROLLER: Final = "external_controller"
#: Not a charger at all.
ROLE_EXCLUDED: Final = "excluded"
#: A charger with nothing to command; usable only as a measurement and energy source.
ROLE_MEASUREMENT_ONLY: Final = "measurement_only"
#: A charger SpotNav cannot drive (read only, lock only).
ROLE_UNSUPPORTED: Final = "unsupported"

PATH_SWITCH: Final = "switch"
PATH_SELECT: Final = "select"
PATH_BUTTONS: Final = "buttons"
PATH_EASEE: Final = "easee"
#: A select whose Start puts back the mode the person had before SpotNav's Stop (SmartEVSE).
PATH_SELECT_RESTORE: Final = "select_restore"
#: A charge is paused by writing 0 A to the current number, and started by writing the current (ABB).
PATH_NUMBER_PAUSE: Final = "number_pause"
#: Buttons whose Start needs the register toggled 0 then 1 (Webasto Next).
PATH_BUTTONS_TOGGLE: Final = "buttons_toggle"
#: A select whose Start first presses the integration's approve button while the charger waits for
#: an approval (Ohme).
PATH_SELECT_APPROVE: Final = "select_approve"
#: A switch whose pauses are counted against the vendor's relay-protection budget (Peblar).
PATH_SWITCH_BUDGET: Final = "switch_budget"
#: A switch whose state is assumed for a while after each command, read from the charger's status meanwhile
#: (NexBlue).
PATH_SWITCH_ASSUMED: Final = "switch_assumed"


@dataclass(frozen=True, slots=True)
class WritePolicy:
    """How often and when a charger's current may be written. See the module docstring."""

    min_interval_s: float = 0.0
    max_writes_per_minute: int | None = None
    flash_stored: bool = False
    zero_pauses: bool = False
    ignored_while_paused: bool = False
    installation_wide: bool = False
    resend_after_plug_in: bool = False
    session_bound: bool = False
    state_is_not_setpoint: bool = False
    max_pauses_per_10min: int | None = None
    #: How long one service call to the charger may take before it is given up on (a cloud
    #: round trip is allowed longer).
    call_timeout_s: float = 30.0

    @property
    def regulator_writes(self) -> bool:
        """Whether the regulator loop may write the current during a session."""
        return not self.flash_stored

    def as_dict(self) -> dict[str, Any]:
        return {
            "min_interval_s": self.min_interval_s,
            "max_writes_per_minute": self.max_writes_per_minute,
            "flash_stored": self.flash_stored,
            "regulator_writes": self.regulator_writes,
            "zero_pauses": self.zero_pauses,
            "ignored_while_paused": self.ignored_while_paused,
            "installation_wide": self.installation_wide,
            "resend_after_plug_in": self.resend_after_plug_in,
        }


#: A platform nobody described: assume a cloud round trip, and that 0 A may pause it.
DEFAULT_POLICY: Final = WritePolicy(min_interval_s=90.0, zero_pauses=True)
#: OCPP's `ChangeConfiguration` path: a local round trip, so the regulator's and the sun's writes only keep a
#: budget of six a minute (a charge point is never re-sent the same value pass after pass). A lowering the fuse
#: needs is never held by it (`execution/chargers/ocpp.py`): it is read back instead, and a charge whose
#: current is not confirmed is stopped.
OCPP_POLICY: Final = WritePolicy(max_writes_per_minute=6)

#: An OCPP charger whose current is set through its session-limit number: like other local chargers,
#: and a zero does not pause it (the pilot floor is 6 A).
OCPP_NUMBER_POLICY: Final = WritePolicy(min_interval_s=10.0, session_bound=True)

_LOCAL = WritePolicy(min_interval_s=10.0)
_LOCAL_ZERO_PAUSES = WritePolicy(min_interval_s=10.0, zero_pauses=True)
_CLOUD = WritePolicy(min_interval_s=60.0, call_timeout_s=45.0)


@dataclass(frozen=True, slots=True)
class OwnModeRule:
    """One of the charger's own controllers: active while the entity reads anything but one of
    `inactive_values`, or, where `active_values` is given, while it reads one of those (compared lower-case; an
    unreadable state never counts as active).
    """

    domain: str
    keys: tuple[str, ...]
    inactive_values: tuple[str, ...]
    #: Short name shown to the person ("Eco-Smart", "load balancing").
    label: str
    #: Entities whose `unique_id` contains any of these are other entities that end in the same key
    #: (Hypervolt's per-schedule-session charge modes) and are not this rule's.
    exclude: tuple[str, ...] = ()
    #: Given, the rule is active only while the entity reads one of these and `inactive_values` is then ignored:
    #: for an entity whose other states are not all known (a status sensor).
    active_values: tuple[str, ...] = ()
    #: The rule counts only while the sun is handed to the charger's own solar regulation and its control reads that
    #: mode: what is the charger's ordinary work in any other mode (a zappi's status reads
    #: Boosting in Fast) works against SpotNav in this one (its boost timer charges from the grid in Eco+).
    only_on_own_solar: bool = False
    #: Values that are no conflict while the charger's own solar mode is one of SpotNav's modes for it: that mode
    #: itself, on an entity beside the charge control that carries it (a Peblar's smart charging on Pure solar).
    own_solar_values: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class StartStop:
    """How a platform starts and stops a charge."""

    kind: str
    #: switch: the entity keys; `inverted` when on means paused (V2C).
    keys: tuple[str, ...] = ()
    inverted: bool = False
    #: select: acceptable option names for start and stop, matched lower-case against the entity's
    #: `options`.
    start_options: tuple[str, ...] = ()
    stop_options: tuple[str, ...] = ()
    #: select: option names of the charger's own solar regulation (a zappi's Eco+), in which the charger follows the
    #: surplus by itself. A charger added with one is handed the sun under Solar and Hybrid, with no setting for it:
    #: switched whole it would start on the sun only at a surplus a house seldom has (a three-phase zappi's 11 kW).
    #: Empty where the select has none SpotNav hands the sun to, or the regulation is untried.
    #: switch: the same, on the charger's own mode select beside the switch (`own_solar_select_keys`).
    own_solar_options: tuple[str, ...] = ()
    #: switch: the charger's own mode select that carries its own solar regulation (a Peblar's smart charging), and
    #: the option of it that charges as commanded (Default), which a start that is not the sun's puts back from the
    #: solar option. The sun's start selects the solar option there and turns the switch on; a stop turns the switch
    #: off and leaves the select as it is. Any other option of it stays the person's (an own mode, `own_modes`).
    own_solar_select_keys: tuple[str, ...] = ()
    own_solar_off_options: tuple[str, ...] = ()
    #: select or switch: the charger's own phase setting, and its states in which that regulation starts a charge on
    #: one phase (a zappi set to one phase or to automatic, a Peblar forced to one phase). The sun a plan counts on
    #: then starts at one phase's minimum.
    own_solar_phase_keys: tuple[str, ...] = ()
    own_solar_one_phase_values: tuple[str, ...] = ()
    #: select: the integration's own service (`domain.service`) that ends a boost of the charger's own and leaves its
    #: mode as it is, called on the select with no data (a zappi's manual, smart or timer boost, which runs in Eco+
    #: too, from the grid). A stop of a charger at rest in its own solar mode ends such a boost with it: the mode
    #: alone would let the boost run on. Empty where the integration has none.
    boost_stop_service: str = ""
    #: buttons: the entity keys of the start and the stop button.
    start_keys: tuple[str, ...] = ()
    stop_keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PlatformProfile:
    """Everything one integration's detection and write policy needs."""

    platform: str
    name: str
    role: str = ROLE_CHARGER
    start_stop: StartStop | None = None
    #: The number that takes the current (`number.set_value`), or `None`: a current cannot be set
    #: through a number. Easee sets it through its own services instead (`easee_current`).
    current_keys: tuple[str, ...] = ()
    easee_current: bool = False
    policy: WritePolicy = DEFAULT_POLICY
    #: Lifetime (`total_increasing`) register keys, in order of preference, and per-session ones.
    energy_keys: tuple[str, ...] = ()
    session_energy_keys: tuple[str, ...] = ()
    #: The state classes a lifetime register named in `energy_keys` may have. Only `total_increasing`
    #: is accepted for one that is merely found on the device; a register the profile names itself may
    #: be `total` (DEFA's meter reading), which is still a lifetime counter. Every reading of the register
    #: takes the same classes (`lifetime_register_state_classes`), so what detection offers is read.
    energy_state_classes: tuple[str, ...] = ("total_increasing",)
    #: The per-session register (`session_energy_keys`) falls back to zero when another car is plugged in and at no
    #: other time while a car stays connected: not at a new charge within the plug-in, nor at a new session with an
    #: operator. A fall to zero while the status still reads connected is then an unplug the charger never reported,
    #: its plug moved to another car between two of its reports (`controller/decide/missed_unplug.py`), and is told as
    #: an unplug followed by a plug-in. Stated only where it was seen on the hardware, for a charger that reports
    #: seldom enough to miss an unplug; `False` elsewhere, where nothing is read from the register's fall.
    session_register_falls_at_plug_in_only: bool = False
    #: The charger reports its plug status seldom enough (a zappi: once a minute) that a plug moved from one car to
    #: another between two of its reports reads as no unplug. Only then does a car's own plug sensor going to "not
    #: plugged in" count against the car chosen for the plug-in (`vehicles/identification.py` `chosen_car_out`).
    #: Elsewhere the charger reports an unplug itself, so a car's own "not plugged in" while the charger still reads
    #: connected is that car's integration (a sleeping car's cloud reading), not a move, and is not asked about.
    plug_moves_unreported: bool = False
    #: Energy sensors of the integration that are neither its lifetime register nor a per-session one (a daily
    #: counter, one phase of three, an estimate): never taken for a register and never offered.
    excluded_energy_keys: tuple[str, ...] = ()
    #: The integration has no lifetime register: the charger's own power sensor (W or kW; these keys, in order of
    #: preference) is integrated into one instead (`sensor.py`'s integrated energy), and no other energy sensor on
    #: the device is taken for a register.
    energy_power_keys: tuple[str, ...] = ()
    #: The power key is a generic word (Ohme's `power`): only the entity whose unique id is the device's own
    #: identifier and the key (`<serial>_power`) is the charger's power, never another one ending in it.
    energy_power_exact: bool = False
    #: The power sensor is a sum of other sensors of the device, whose unique ids match this pattern: those that are
    #: learnt to add up to it stand in while it cannot be read (`execution/power_parts.py`).
    energy_power_parts: str | None = None
    #: The sensor that says what the charger is doing, the values meaning "charging" and the values
    #: meaning "a vehicle is connected but asks for no current" (the `SuspendedEV` of OCPP).
    status_keys: tuple[str, ...] = ()
    charging_values: tuple[str, ...] = ()
    vehicle_idle_values: tuple[str, ...] = ()
    #: The status values that say the charger offers current and the car refuses it, read only to start the charge in
    #: the car (`execution/car_start.py`). Narrower than `vehicle_idle_values`, which also holds states where the
    #: charger itself does not offer (no pilot signal, waiting for approval): filled only where verified, empty
    #: elsewhere (no start in the car, no notice). OCPP's `SuspendedEV` is read from the connector, not from here.
    car_refuses_values: tuple[str, ...] = ()
    #: Status values meaning no vehicle is connected, so a move out of one is a plug-in (the point after
    #: which a charger that forgets its limit is told it again, `WritePolicy.resend_after_plug_in`).
    disconnected_values: tuple[str, ...] = ()
    #: Sensors measuring the current, per phase (A or mA).
    current_sensor_keys: tuple[str, ...] = ()
    #: One sensor that carries the three phase currents as attributes (Easee's `current`): its entity
    #: key, the attribute names of L1, L2 and L3 on a TN network, and on an IT network (230 V between
    #: phases) when the terminals map differently. The unit of those attributes is amperes.
    current_attribute_sensor_key: str = ""
    current_attributes: tuple[str, ...] = ()
    current_attributes_it: tuple[str, ...] = ()
    own_modes: tuple[OwnModeRule, ...] = ()
    #: The charger's own "enabled" switch when SpotNav does not use it as its start/stop control (Easee's
    #: `is_enabled`: a stored setting that is never written). While it reads one of
    #: `enable_switch_off_values` the charger cannot start, whatever SpotNav sends.
    enable_switch_keys: tuple[str, ...] = ()
    enable_switch_off_values: tuple[str, ...] = ("off",)
    #: The lowest current a charge is started (and re-sent after a plug-in) at, when that is above the
    #: 6 A floor the regulator may still go down to while it runs. `None`: no such minimum.
    min_start_current_a: float | None = None
    #: Statuses in which the charger's own scheduler or load balancer holds the charge: a Start was
    #: taken, and nothing SpotNav sends will release it.
    held_values: tuple[str, ...] = ()
    #: Statuses in which the charger works through a start before it charges (Sigenergy's DC charger: its
    #: communication and insulation checks, 30 to 60 s): a Start of ours is still on its way there, past the usual
    #: acknowledgement (`charge_progress.START_HANDSHAKE_TIMEOUT_S`). Filled only where seen on the hardware.
    handshake_values: tuple[str, ...] = ()
    #: Statuses in which a charger on its own solar regulation holds the car back for want of surplus: the car is
    #: plugged in and neither it nor a fault ended the charge. Read only while the sun is handed to the charger.
    own_solar_waiting_values: tuple[str, ...] = ()
    #: number: the least share of a charge on the charger's own solar regulation that is surplus, in percent, and the
    #: charger's word for it (a zappi's Minimum Green Level). Below 100 the charger takes the rest from the grid,
    #: which a site's import target counts: said in the charger's settings then (`own_solar_grid_share`).
    own_solar_share_keys: tuple[str, ...] = ()
    own_solar_share_label: str = ""
    #: What says the car is full while the charger is on its own solar regulation, where the status SpotNav reads
    #: for it says no more than a car that waits (a zappi's status reads Completed while its plug status reads EV
    #: Connected, as it does waiting for surplus): an entity and its values that say so.
    own_solar_full: OwnModeRule | None = None
    #: The integration puts the entity key first in the `unique_id` (`<key>-<serial>`).
    key_first: bool = False
    #: The Home Assistant version whose integration added the start/stop entity, for a platform whose older
    #: versions have none (NexBlue's `charging` switch came in 2026.10). Without that entity the charger is
    #: read only, as a `ROLE_MEASUREMENT_ONLY` profile is. `""`: every version has it.
    start_stop_since: str = ""
    note: str = ""
    #: How phase switching for solar switches this platform's chargers between one and three phases, in the words
    #: `docs/supported.md` uses (the entity and what it needs), or `""` where it cannot. Matches the platforms that
    #: register a `PhaseSwitch` (`execution/chargers/registry.py`).
    phase_switching: str = ""
    #: SpotNav's Stop writes a setting the charger keeps by itself and that holds every later session off as well:
    #: neither the car, a new plug-in nor the charger's own logic begins a charge until something writes it back, so
    #: a charger stopped this way stays stopped when Home Assistant stops. Read by the hardware test's hold
    #: (`site/charger_test_hold.py`), which counts such a charger, held stopped and read as stopped, at 0 A in the
    #: home battery's HA-down grid charge cap. Stated only where the stop is the charger's stored mode (Charge Amps'
    #: Off and GARO's Always off by their notes, myenergi's Stopped charge mode). Not for a stop that ends or pauses the
    #: session only (OCPP's remote stop, Easee's pause, start/stop buttons, a pause switch, 0 A): the next plug-in,
    #: or the car itself, can begin a charge there with nobody to stop it, and go-e returns its force state to
    #: neutral at the unplug.
    stop_kept_without_ha: bool = False

    #: A charger given a power, not a current (`CURRENT_CONTROL_POWER`): the number that takes it, in kW or W.
    #: SpotNav's current per phase is written as the power three phases carry at the site's voltage
    #: (`execution/chargers/sigenergy.py`).
    power_keys: tuple[str, ...] = ()
    #: The sensor of what such a charger delivers now (kW or W), read as its draw spread over three phases, and the
    #: sensor of the most it can deliver (its rating).
    output_power_keys: tuple[str, ...] = ()
    rated_power_keys: tuple[str, ...] = ()
    #: The integration's devices are not all chargers (Sigenergy's plant, inverters and battery share the platform):
    #: a device is offered and detected as a charger only when it carries an entity of one of these keys. `()`: every
    #: device of the platform may be one.
    device_keys: tuple[str, ...] = ()
    #: Status values in which the charger's own reading of the car's state of charge is live. Outside them it reads
    #: something that is not the car's level (Sigenergy's DC charger reads 0 % before a session), so it is taken as
    #: unknown. `()`: the charger's reading is live whenever it has one.
    soc_live_values: tuple[str, ...] = ()
    #: Status values in which the charger discharges the car into the house (a bidirectional DC charger's V2H, started
    #: at the charger or its own integration). SpotNav has no discharge of its own and keeps its hands off the charger
    #: meanwhile (`ChargerAdapter.discharging`): no start, stop or write, and load balancing leaves it alone. `()`: the
    #: charger cannot discharge a car.
    discharge_values: tuple[str, ...] = ()
    #: What SpotNav stores and looks the profile up by (`CONF_CHARGER_PLATFORM`) when that is not the platform: a
    #: second kind of charger on a platform that already has one (Sigenergy's AC charger, `sigen_ac`, beside its DC
    #: charger, `sigen`). Its device is told apart by `device_keys` (`device_profile`). `""`: the platform.
    key: str = ""

    @property
    def profile_key(self) -> str:
        """The name the profile is stored and looked up by: its `key`, else its platform."""
        return self.key or self.platform

    @property
    def can_set_current(self) -> bool:
        return bool(self.current_keys) or self.easee_current or bool(self.power_keys)

    @property
    def power_controlled(self) -> bool:
        """Whether the charger is given a power rather than a current (a DC charger)."""
        return bool(self.power_keys)


def _switch(*keys: str, inverted: bool = False) -> StartStop:
    return StartStop(PATH_SWITCH, keys=keys, inverted=inverted)


def _select(
    keys: tuple[str, ...],
    start: tuple[str, ...],
    stop: tuple[str, ...],
    own_solar: tuple[str, ...] = (),
    own_solar_phase_keys: tuple[str, ...] = (),
    own_solar_one_phase_values: tuple[str, ...] = (),
    boost_stop_service: str = "",
) -> StartStop:
    return StartStop(
        PATH_SELECT,
        keys=keys,
        start_options=start,
        stop_options=stop,
        own_solar_options=own_solar,
        own_solar_phase_keys=own_solar_phase_keys,
        own_solar_one_phase_values=own_solar_one_phase_values,
        boost_stop_service=boost_stop_service,
    )


def _buttons(start: tuple[str, ...], stop: tuple[str, ...]) -> StartStop:
    return StartStop(PATH_BUTTONS, start_keys=start, stop_keys=stop)


def _rule(
    domain: str,
    keys: tuple[str, ...],
    inactive: tuple[str, ...],
    label: str,
    exclude: tuple[str, ...] = (),
    *,
    active: tuple[str, ...] = (),
    only_on_own_solar: bool = False,
    own_solar_values: tuple[str, ...] = (),
) -> OwnModeRule:
    return OwnModeRule(domain, keys, inactive, label, exclude, active, only_on_own_solar, own_solar_values)


_PROFILES: Final[tuple[PlatformProfile, ...]] = (
    PlatformProfile(
        platform="easee",
        name="Easee",
        start_stop=StartStop(PATH_EASEE),
        easee_current=True,
        policy=WritePolicy(
            max_writes_per_minute=20, resend_after_plug_in=True, ignored_while_paused=True, call_timeout_s=45.0
        ),
        energy_keys=("lifetime_energy",),
        session_energy_keys=("session_energy",),
        status_keys=("status", "easee_status"),
        charging_values=("charging",),
        vehicle_idle_values=("ready_to_charge", "completed"),
        # Verified in the field (plans/cases/2026-11-24-...-SN-F8PZ.md): a Tesla stopped from its own side read
        # `completed` and `ready_to_charge` at 0 A while the Easee offered current; a start in the car cleared it.
        car_refuses_values=("ready_to_charge", "completed"),
        disconnected_values=("disconnected",),
        current_sensor_keys=("current",),
        # Easee reports the input terminals, not phases: T2 is the neutral on a TN network and T3, T4,
        # T5 are L1, L2, L3; on an IT network there is no neutral and T2, T3, T4
        # are L1, L2, L3 (Easee's output phase configurations, e.g. P2_T2_T3_T4_IT = L1+L2, L2+L3).
        current_attribute_sensor_key="current",
        current_attributes=("state_inCurrentT3", "state_inCurrentT4", "state_inCurrentT5"),
        current_attributes_it=("state_inCurrentT2", "state_inCurrentT3", "state_inCurrentT4"),
        own_modes=(
            _rule("switch", ("smart_charging",), ("off",), "smart charging"),
        ),
        enable_switch_keys=("is_enabled",),
        min_start_current_a=7.0,
        held_values=(
            "awaiting_scheduled_start",
            "awaiting_smart_start",
            "awaiting_load_balancing",
            "paused_due_to_equalizer",
        ),
        note="Start and stop (resume and pause) and the dynamic limit go through Easee's own services; "
        "the max-limit services are never used (flash). A charge starts at 7 A or more, since the "
        "firmware delays a 6 A start by about five minutes. Enable the disabled \"Dynamic charger limit\" "
        "sensor for confirmed writes, and the disabled \"Current\" sensor: its terminal attributes are the "
        "charger's measured current per phase, which the site reads for the regulator and solar (T3, T4, T5 "
        "are L1, L2, L3 on a TN network; T2, T3, T4 on an IT network).",
        phase_switching="Easee's set charger phase mode service, only before a solar start while the charger does "
        "not charge, and only while it is the one Easee charger on its circuit",
    ),
    PlatformProfile(
        platform="wallbox",
        name="Wallbox",
        start_stop=_switch("pause_resume"),
        current_keys=("maximum_charging_current",),
        policy=WritePolicy(min_interval_s=90.0, call_timeout_s=45.0),
        session_energy_keys=("added_energy",),
        status_keys=("status_description",),
        charging_values=("charging",),
        vehicle_idle_values=("waiting for car demand",),
        disconnected_values=("disconnected",),
        own_modes=(_rule("select", ("ecosmart", "eco_smart"), ("off", "disabled"), "Eco-Smart"),),
        held_values=(
            "waiting in queue by power sharing",
            "waiting in queue by power boost",
            "waiting in queue by eco-smart",
        ),
        key_first=True,
        note="Cloud: at most one current write every 90 s. Pause and resume end the charger's own schedule "
        "until its Resume schedule button is pressed; a charger in Ready cannot be started from Home "
        "Assistant. The integration has no entity for Power Boost, Power Sharing or the app's schedule, so "
        "only Eco-Smart is shown as a conflict, and a charge held in a Power Sharing, Power Boost or "
        "Eco-Smart queue is reported as held by the charger.",
    ),
    PlatformProfile(
        platform="zaptec",
        name="Zaptec",
        start_stop=_switch("charger_operation_mode", "charging"),
        current_keys=("available_current",),
        policy=WritePolicy(
            min_interval_s=900.0, zero_pauses=True, installation_wide=True, call_timeout_s=45.0
        ),
        energy_keys=("signed_meter_value_kwh", "signed_meter_value"),
        status_keys=("charger_operation_mode", "charger_mode"),
        charging_values=("connected_charging",),
        vehicle_idle_values=("connected_finished",),
        disconnected_values=("disconnected",),
        current_sensor_keys=("current_phase1", "current_phase2", "current_phase3"),
        # The Installation device above the charger shares the platform and carries the limit, never a charger's own
        # status or switch: only a device with one of these is offered and detected as a charger.
        device_keys=("charger_operation_mode", "charger_mode"),
        note="The limit is installation-wide: used only for a single-charger installation, "
        "and at most every 15 minutes.",
    ),
    PlatformProfile(
        platform="goecharger_api2",
        name="go-e Charger (API v2)",
        start_stop=_select(("frc",), ("charge", "2"), ("don't charge", "dont_charge", "dont charge", "1")),
        current_keys=("amp",),
        policy=_LOCAL,
        energy_keys=("eto",),
        status_keys=("car", "car_value"),
        charging_values=("charging", "2", "laden"),
        current_sensor_keys=("nrg_4", "nrg_5", "nrg_6"),
        own_modes=(
            _rule("select", ("lmo",), ("3", "default", "default mode"), "charging mode"),
            _rule("switch", ("fup",), ("off",), "PV surplus"),
        ),
        note="The raw `car` sensor is disabled by default; the enabled `car_value` sensor reports the "
        "state in Home Assistant's language, so the German word is accepted as well. The charger "
        "returns the force state to neutral on unplug.",
        phase_switching="the Phase Switch-Mode select (one or three phases, never Auto)",
    ),
    PlatformProfile(
        platform="goecharger_mqtt",
        name="go-e Charger (MQTT)",
        start_stop=_select(("frc",), ("charge", "2"), ("dont_charge", "don't charge", "dont charge", "1")),
        current_keys=("amp",),
        policy=_LOCAL,
        energy_keys=("eto",),
        status_keys=("car",),
        charging_values=("charging", "2"),
        current_sensor_keys=("nrg_4", "nrg_5", "nrg_6"),
        own_modes=(
            _rule("select", ("lmo",), ("3", "default", "default mode"), "charging mode"),
            _rule("switch", ("fup",), ("off",), "PV surplus"),
        ),
        phase_switching="the Phase switch mode select (one or three phases, never Auto)",
    ),
    PlatformProfile(
        platform="goecharger",
        name="go-e Charger (legacy)",
        start_stop=_switch("allow_charging", "alw"),
        energy_keys=("energy_total", "energy_total_corrected"),
        session_energy_keys=("current_session_charged_energy", "current_session_charged_energy_corrected"),
        status_keys=("car_status",),
        charging_values=("charging",),
        vehicle_idle_values=("waiting for vehicle",),
        note="Current is only reachable through a service: switched on and off whole, at the current SpotNav learns it draws. The switch means "
        "charging is allowed, so the status sensor decides whether it is charging.",
    ),
    PlatformProfile(
        platform="wattpilot",
        name="Fronius Wattpilot",
        start_stop=_buttons(("frc2",), ("frc1",)),
        current_keys=("amp", "amp_22kw"),
        policy=_LOCAL,
        # `eto` is the lifetime register (state class `total`); `wh` counts since the car was connected.
        energy_keys=("eto",),
        session_energy_keys=("wh",),
        energy_state_classes=("total", "total_increasing"),
        status_keys=("car", "car_state"),
        charging_values=("charging",),
        vehicle_idle_values=("wait car",),
        own_modes=(_rule("select", ("lmo",), ("3", "default", "default mode"), "charging mode"),),
        phase_switching="the Phase Switch select (1 Phase or 3 Phases, never Auto), only before a solar start while "
        "the charger does not charge",
    ),
    PlatformProfile(
        platform="peblar",
        name="Peblar",
        # Pure solar is the Peblar's own regulation on the surplus alone (the library's PureSolar); Smart solar and Fast
        # solar take part of the charge from the grid. The core integration offers the solar modes only where the
        # charger has a power meter configured (`solar_charging_allowed`). No phase setting is named for it: Force
        # single phase is said to take effect only while smart charging is Default, so a charge on Pure solar is
        # counted at three phases' minimum, the side that never counts on more sun than the charger takes.
        start_stop=StartStop(
            PATH_SWITCH_BUDGET,
            keys=("charge",),
            own_solar_options=("pure_solar",),
            own_solar_select_keys=("smart_charging",),
            own_solar_off_options=("default",),
        ),
        current_keys=("charge_current_limit",),
        policy=WritePolicy(min_interval_s=10.0, zero_pauses=True, max_pauses_per_10min=3),
        energy_keys=("energy_total",),
        session_energy_keys=("energy_session",),
        status_keys=("cp_state",),
        charging_values=("charging",),
        vehicle_idle_values=("suspended",),
        current_sensor_keys=("current_phase_1", "current_phase_2", "current_phase_3"),
        # IEC 61851 state B: the car is connected and the charger offers nothing, as in Pure solar without surplus. A
        # full car reads the same, so nothing says full on its own solar regulation.
        own_solar_waiting_values=("suspended",),
        own_modes=(
            _rule("select", ("smart_charging",), ("default",), "smart charging", own_solar_values=("pure_solar",)),
        ),
        note="The switch and the current share one register. While paused a current written to the number "
        "is only stored, so the current is written before the switch is turned on, never after. Peblar "
        "allows at most three pauses in ten minutes (relay protection): beyond that a stop holds the "
        "charge at 6 A instead. SpotNav does not take that for a stop: it says so, load balancing counts "
        "the 6 A, and the stop is tried again until a pause is allowed. "
        "Under Solar and Hybrid the sun's charge runs on the Peblar's own Pure solar, on a site without a home "
        "battery, where the Peblar has a power meter configured (it offers its solar modes only then): SpotNav "
        "selects Pure solar and turns the charge on, and selects Default again for a planned period. A Peblar "
        "already added gets this when it is added again. Charging on the surplus in Pure solar is untested on real "
        "hardware.",
        phase_switching="the Force single phase switch; needs the smart charging strategy Default. A running "
        "charge is paused around a switch, which spends one of the three pauses; with none left the switch waits",
    ),
    PlatformProfile(
        platform="nrgkick",
        name="NRGkick",
        start_stop=_switch("charging_enabled"),
        current_keys=("current_set",),
        policy=WritePolicy(min_interval_s=30.0),
        energy_keys=("total_charged_energy",),
        session_energy_keys=("charged_energy",),
        status_keys=("status",),
        charging_values=("charging",),
        current_sensor_keys=("l1_current", "l2_current", "l3_current"),
        phase_switching="the phase count number (1 or 3; not with a single-phase connector; phase switching must be "
        "allowed in the NRGkick app), only before a solar start while the charger does not charge",
    ),
    PlatformProfile(
        platform="v2c",
        name="V2C Trydan",
        start_stop=_switch("paused", inverted=True),
        current_keys=("intensity",),
        policy=_LOCAL,
        session_energy_keys=("charge_energy",),
        own_modes=(_rule("switch", ("dynamic",), ("off",), "dynamic mode"),),
        note="The switch means paused: on stops the charge.",
    ),
    PlatformProfile(
        platform="hypervolt_charger",
        name="Hypervolt",
        start_stop=_switch("charging"),
        current_keys=("max_current",),
        policy=_CLOUD,
        # No lifetime register: both energy sensors count the session (unique ids end in their names).
        session_energy_keys=("session_energy_total_increasing", "session_energy"),
        energy_power_keys=("session_power", "ev_power"),
        own_modes=(
            _rule("select", ("activation_mode",), ("plug and charge",), "activation mode"),
            _rule(
                "select",
                ("charge_mode",),
                ("boost",),
                "charge mode",
                exclude=("schedule_session",),
            ),
        ),
        note="Stop sets the charger's force-stop flag and Start only clears it, so a Start does nothing "
        "while the activation mode is Schedule or Octopus or the charge mode is Eco or Super Eco.",
    ),
    PlatformProfile(
        platform="chargeamps",
        name="Charge Amps",
        start_stop=_switch("enable"),
        current_keys=("max_current",),
        policy=_CLOUD,
        energy_keys=("total_energy",),
        status_keys=("status", "charge_point_status"),
        charging_values=("charging",),
        vehicle_idle_values=("suspendedev",),
        current_sensor_keys=("l1_current", "l2_current", "l3_current"),
        own_modes=(_rule("switch", ("schedule",), ("off",), "schedule"),),
        # Stop writes a stored mode (the note): it holds every later session off.
        stop_kept_without_ha=True,
        note="The enable switch writes the connector's stored mode: Stop sets Off and replaces the "
        "schedule, and Start does nothing while the mode is Schedule. Stop may not end a running "
        "session on a unit with OCPP enabled.",
    ),
    PlatformProfile(
        platform="lektrico",
        name="Lektrico",
        start_stop=_buttons(("charge_start",), ("charge_stop",)),
        current_keys=("dynamic_limit",),
        policy=_LOCAL_ZERO_PAUSES,
        energy_keys=("lifetime_energy",),
        session_energy_keys=("energy",),
        status_keys=("state",),
        charging_values=("charging",),
        current_sensor_keys=("current_l1", "current_l2", "current_l3"),
        own_modes=(_rule("select", ("load_balancing_mode",), ("disabled", "none", "off"), "load balancing"),),
        phase_switching="the Force single phase switch (three-phase models); a running charge is paused around "
        "a switch",
    ),
    PlatformProfile(
        platform="openevse",
        name="OpenEVSE",
        start_stop=_select(("override_state",), ("active",), ("disabled",)),
        current_keys=("charge_rate",),
        policy=WritePolicy(min_interval_s=10.0, state_is_not_setpoint=True, resend_after_plug_in=True),
        energy_keys=("usage_total",),
        session_energy_keys=("usage_session",),
        status_keys=("status", "state"),
        charging_values=("charging",),
        vehicle_idle_values=("connected",),
        disconnected_values=("not_connected",),
        own_modes=(
            _rule("switch", ("solar_pv_divert", "divert"), ("off",), "solar divert"),
            _rule("switch", ("current_shaper",), ("off",), "current shaper"),
        ),
        note="A current is written as a claim for the running session (firmware 4.1.2 or newer), not as "
        "the stored limit. The number shows the stored maximum, which a claim never changes, so it is "
        "never trusted as what is applied, and the claim is sent again after a plug-in.",
    ),
    PlatformProfile(
        platform="alfen_wallbox",
        name="Alfen (Wallbox)",
        current_keys=("main_normal_max_current_socket_1", "main_normal_max_current"),
        policy=WritePolicy(min_interval_s=60.0, flash_stored=True, zero_pauses=True),
        note="The current is a stored setting: written at a session start, never from the regulator.",
    ),
    PlatformProfile(
        platform="alfen_modbus",
        name="Alfen (Modbus)",
        start_stop=_switch("charger_enabled", "charger_enabled_socket"),
        current_keys=("max_current_limit", "max_current_limit_socket"),
        policy=WritePolicy(min_interval_s=10.0, zero_pauses=True, ignored_while_paused=True),
        energy_keys=("real_energy_delivered_sum", "real_energy_delivered_sum_socket"),
        session_energy_keys=("current_session_wh", "current_session_wh_socket"),
        # One phase each, and the energy fed back: never the charger's count.
        excluded_energy_keys=(
            "real_energy_delivered_l1",
            "real_energy_delivered_l2",
            "real_energy_delivered_l3",
            "real_energy_delivered_l1_socket",
            "real_energy_delivered_l2_socket",
            "real_energy_delivered_l3_socket",
            "real_energy_consumed_l1",
            "real_energy_consumed_l2",
            "real_energy_consumed_l3",
            "real_energy_consumed_sum",
            "real_energy_consumed_l1_socket",
            "real_energy_consumed_l2_socket",
            "real_energy_consumed_l3_socket",
            "real_energy_consumed_sum_socket",
        ),
        status_keys=("mode_3_state", "mode_3_state_socket"),
        charging_values=("c2", "d2"),
        vehicle_idle_values=("b1", "b2", "c1", "d1"),
        note="The switch and the current share one register: a current written while the charge is "
        "stopped would start it again, so the current is written after a start only.",
    ),
    PlatformProfile(
        platform="heidelberg_energy_control",
        name="Heidelberg Energy Control",
        start_stop=_switch("virtual_enable"),
        current_keys=("virtual_current",),
        policy=_LOCAL_ZERO_PAUSES,
        energy_keys=("total_energy", "mid_energy_forward"),
        session_energy_keys=("session_energy",),
        # Counts since the charger was powered on, and the MID meter's energy fed back.
        excluded_energy_keys=("energy_since_power_on", "mid_energy_reverse"),
        status_keys=("charging_state",),
        charging_values=("c",),
        vehicle_idle_values=("b",),
    ),
    PlatformProfile(
        platform="garo_wallbox",
        name="GARO",
        start_stop=_select(("sensor", "mode"), ("always_on",), ("always_off",)),
        current_keys=("current_limit",),
        policy=WritePolicy(min_interval_s=60.0, flash_stored=True),
        energy_keys=("acc_energy",),
        session_energy_keys=("acc_session_energy",),
        status_keys=("status",),
        charging_values=("charging",),
        vehicle_idle_values=("charging_paused", "charging_finished"),
        own_modes=(_rule("select", ("sensor", "mode"), ("always_on", "always_off"), "schedule"),),
        # Stop writes a stored mode (the note): it holds every later session off.
        stop_kept_without_ha=True,
        note="Writing the current replaces the user's reduced-current schedule with one all-day interval "
        "and needs the Charge Limiter switch on, so it is written at a session start only. Start "
        "replaces the Schedule mode with Always on and Stop leaves Always off.",
    ),
    PlatformProfile(
        platform="smaev",
        name="SMA EV Charger",
        start_stop=_select(("operating_mode_of_charge_session",), ("boost_charging",), ("charge_stop",)),
        current_keys=("charge_current_limit",),
        policy=WritePolicy(min_interval_s=60.0, flash_stored=True),
        energy_keys=("charging_station_meter_reading",),
        session_energy_keys=("charging_session_energy",),
        status_keys=("charging_session_status",),
        charging_values=("active_mode",),
        vehicle_idle_values=("sleep_mode",),
        note="Optimised charging is PV-surplus charging and is never taken as a stop. The limit is a "
        "stored parameter that needs an installer login and is disabled by default: written at a "
        "session start only.",
    ),
    PlatformProfile(
        platform="smartevse",
        name="SmartEVSE",
        start_stop=StartStop(
            PATH_SELECT_RESTORE,
            keys=("smartevse_mode_id",),
            start_options=("normal",),
            stop_options=("pause", "off"),
        ),
        current_keys=("override_current",),
        policy=_LOCAL,
        energy_keys=("smartevse_ev_total_kwh",),
        session_energy_keys=("smartevse_ev_charged_kwh",),
        status_keys=("smartevse_state", "state"),
        charging_values=("charging",),
        vehicle_idle_values=("connected to ev",),
        note="Start puts back the mode the charger was in before SpotNav's Stop (Smart or Solar), and "
        "Normal when that is not known. The charger keeps a written current in RAM only, accepts it in "
        "Normal and Smart mode only, and the Home Assistant number stops at 16 A.",
    ),
    PlatformProfile(
        platform="defa_power",
        name="DEFA Power",
        start_stop=_buttons(("start_charging",), ("stop_charging",)),
        current_keys=("ampere",),
        policy=_CLOUD,
        energy_keys=("meter_value",),
        session_energy_keys=("transaction_meter_value",),
        energy_state_classes=("total", "total_increasing"),
        status_keys=("charging_state",),
        charging_values=("charging",),
        vehicle_idle_values=("suspended_ev", "ev_connected"),
        own_modes=(_rule("switch", ("eco_mode_active",), ("off",), "eco mode"),),
        note="The buttons exist only in some states: Start while the vehicle is connected, Stop while "
        "charging, and neither while the charger's eco mode or a manual schedule has paused it.",
    ),
    PlatformProfile(
        platform="webasto_next_modbus",
        name="Webasto Next",
        start_stop=StartStop(PATH_BUTTONS_TOGGLE, start_keys=("start_session",), stop_keys=("stop_session",)),
        current_keys=("set_current_a",),
        policy=_LOCAL,
        status_keys=("charging_state", "charge_point_state"),
        charging_values=("charging",),
        note="Register 5006 starts a session only when its value changes, so Start sends a cancel first "
        "unless the last command was one. Stop cancels the session. The current number is write-only "
        "and shows the last value written.",
    ),
    PlatformProfile(
        platform="abb_terra_ac",
        name="ABB Terra AC",
        start_stop=StartStop(PATH_NUMBER_PAUSE, keys=("current_limit",), start_keys=("start_charging",)),
        current_keys=("current_limit",),
        # Current changes under about 15 s apart can freeze or reset the charger; the integration's
        # maintainer advises about 30 s.
        policy=WritePolicy(min_interval_s=30.0, ignored_while_paused=True),
        # `energy_delivered` is the session's (register 401E, reset at every session): no lifetime register.
        session_energy_keys=("energy_delivered",),
        energy_power_keys=("active_power",),
        status_keys=("charging_state",),
        charging_values=("state c2 - charging",),
        vehicle_idle_values=("state c1 - ev ready for charge", "state b2 - ev plug in, charging complete"),
        note="ABB's Stop button ends the session and asks for a new badge, so a pause is 0 A written to "
        "the current limit (below 6 A pauses and keeps the session) and a start writes the current. "
        "The start button is pressed only while the charger waits for authorization.",
    ),
    PlatformProfile(
        platform="myenergi",
        name="myenergi zappi",
        # Eco+ is the zappi's own regulation on the surplus alone; Eco also takes from the grid to hold its minimum.
        # Its phase setting is matched by the unique id's tail: ha-myenergi gives the charge mode select the
        # translation key `phase_setting` too. On `auto` the zappi starts on one phase and goes to three by itself.
        # ha-myenergi's stop-boost service is an entity service of that select: it ends a manual and a smart boost
        # and leaves the mode in Eco+ (seen on a zappi v2.1; a timer boost was not tried).
        start_stop=_select(
            ("charge_mode",),
            ("fast",),
            ("stopped",),
            own_solar=("eco+",),
            own_solar_phase_keys=("phase_setting_select",),
            own_solar_one_phase_values=("1", "auto"),
            boost_stop_service="myenergi.myenergi_stop_boost",
        ),
        # No lifetime register: `charge_added` counts the session, the others (and every CT's energy) the day.
        session_energy_keys=("charge_added",),
        # The zappi reports once a minute, so a plug moved from one car to the other within that minute never reads
        # EV Disconnected. Over ten days on one zappi `charge_added` fell back to zero fifteen times, each at a plug
        # going in: nine times with a plug-in or an unplug the zappi reported, and at each of the six moves it did not
        # report (four from one car to the other, two of the same car taken out and put back). It fell at no start
        # of a charge with the plug left in.
        session_register_falls_at_plug_in_only=True,
        # The same once-a-minute report: a plug moved within it is seen by the car that was left, not by the zappi.
        plug_moves_unreported=True,
        excluded_energy_keys=("energy_total", "energy_green"),
        # The power of every CT named Internal Load added up (pymyenergi's `ct_groups`): what the zappi charges, all
        # phases of a three-phase one. CT1 alone would be one phase of those.
        energy_power_keys=("power-ct_internal_load",),
        # That sum is made only when the integration starts and the CT names came through ("None CT1" after one
        # restart: no sum at all); the CTs themselves (`<entry>-<serial>-ctN.power`) still report.
        energy_power_parts=r"-ct\d+\.power$",
        # The plug status is pymyenergi's `PLUG_STATES`, the pilot's IEC 61851 state in words: A `EV Disconnected`, B1
        # `EV Connected`, B2 `Waiting for EV`, C1 `EV ready to charge`, C2 `Charging`, F `Fault`. Its `status` sensor
        # (Paused, Charging, Boosting, Completed) says nothing of the plug, so it is not read.
        status_keys=("plug_status",),
        charging_values=("charging",),
        vehicle_idle_values=("ev connected", "waiting for ev"),
        disconnected_values=("ev disconnected",),
        # In Eco+ without surplus the zappi does not offer a charge: the pilot stays at B1.
        own_solar_waiting_values=("ev connected",),
        # Below 100 % the zappi starts in Eco+ on less surplus than its minimum power and takes the rest from the grid.
        own_solar_share_keys=("minimum_green_level",),
        own_solar_share_label="Minimum Green Level",
        # A full car reads EV Connected on the plug status, as a car waiting for surplus does: the status says it.
        own_solar_full=_rule("sensor", ("status",), (), "full", ("plug_status",), active=("completed",)),
        # The zappi's boost timers and its manual boost run in Eco+ too, at full power from the grid. The integration
        # has no entity for them; its status reads Boosting then, and Charging on the surplus.
        # The plug status ends in the same key as the status.
        own_modes=(
            _rule("sensor", ("status",), (), "boost", ("plug_status",), active=("boosting",), only_on_own_solar=True),
        ),
        # Stop selects the zappi's Stopped charge mode, which it keeps until another mode is chosen.
        stop_kept_without_ha=True,
        note="No current control: a planned period switches it on and off whole (Fast and Stopped), at the current "
        "SpotNav learns it draws. Under Solar and Hybrid the sun's charge runs on the zappi's own Eco+, from its "
        "lowest power up, on a site without a home battery. A zappi that needs a PIN or a charge card for each "
        "session (on OCPP, say) leaves Stopped for no command: SpotNav learns that from two refused starts and then "
        "rests it in Eco+ in place of Stopped. Beside a home battery such a zappi needs its storage CT fitted, or "
        "Eco+ may drain the house battery into the car. "
        "Turn off the zappi's boost timers: in Eco+ they charge from the grid. A zappi already added gets this "
        "when it is added again. The zappi reports once a minute, so a plug moved from one car to another within "
        "that minute never reads as unplugged: SpotNav takes its session's energy falling back to zero, while it "
        "still reads connected, as that unplug and the plug-in after it. "
        "Its power is ha-myenergi's sum of the CTs named Internal Load, which it makes only when the CT names came "
        "through at its start: SpotNav learns which CTs add up to that sum, and counts them while the sum is missing. "
        "What its modes and statuses read was checked on a zappi v2.1 (on OCPP, with a "
        "PIN); charging on the surplus in Eco+ is untested on real hardware.",
    ),
    PlatformProfile(
        platform="ohme",
        name="Ohme",
        start_stop=StartStop(
            PATH_SELECT_APPROVE, keys=("charge_mode",), start_options=("max_charge",), stop_options=("paused",)
        ),
        # No lifetime register: the `energy` sensor the integration had until Home Assistant 2026.8 counted the
        # session, and its registry entry can outlive it.
        excluded_energy_keys=("energy",),
        energy_power_keys=("power",),
        energy_power_exact=True,
        status_keys=("status",),
        charging_values=("charging",),
        vehicle_idle_values=("plugged_in", "finished", "pending_approval"),
        own_modes=(
            _rule("switch", ("price_cap",), ("off",), "price cap"),
            _rule("switch", ("solar_boost",), ("off",), "solar boost"),
        ),
        note="No current control. The integration offers no resume call: a charge waiting for approval "
        "is approved with its button before max charge is selected. Ohme's own smart schedule may fight "
        "external control and its cloud has blocked pausing before.",
    ),
    PlatformProfile(
        platform="monta",
        name="Monta",
        start_stop=_switch("start_stop", "charger"),
        energy_keys=("charger_lastmeterreadingkwh",),
        status_keys=("charger_state",),
        charging_values=("busy-charging",),
        vehicle_idle_values=("busy-non-charging",),
        note="No current control: switched on and off whole, at the current SpotNav learns it draws.",
    ),
    PlatformProfile(
        platform="pod_point",
        name="Pod Point",
        role=ROLE_UNSUPPORTED,
        note="Its switch replaces the stored weekly schedule with one-second windows and is unavailable "
        "in manual mode, and the integration no longer works with the new Pod Home app.",
    ),
    PlatformProfile(
        platform="chargepoint",
        name="ChargePoint",
        start_stop=_buttons(("start_charging_session",), ("stop_charging_session",)),
        # No lifetime register: `session_energy_kwh` counts the session.
        session_energy_keys=("session_energy_kwh",),
        energy_power_keys=("session_power_kw",),
        note="Its current limit is a select: switched on and off whole, at the current SpotNav learns it draws. Stop ends the session and Start may stay "
        "refused until the cable is replugged.",
    ),
    PlatformProfile(
        platform="tesla_wall_connector",
        name="Tesla Wall Connector",
        role=ROLE_MEASUREMENT_ONLY,
        energy_keys=("energy_kwh",),
        current_sensor_keys=("current_a_a", "current_b_a", "current_c_a"),
        note="Read only: the car is the actuator.",
    ),
    # NexBlue (core `nexblue`; `<serial>_<key>` unique ids). It has no number to set the current in any version.
    # Home Assistant 2026.9 is sensors only, so there it is read only; 2026.10 adds a `charging` switch, whose
    # state is the cloud status polled once a minute and assumed for up to 20 s after each command, so it is
    # read from the status meanwhile (`execution/chargers/nexblue.py`). The status sensor's values are the
    # integration's `CHARGING_STATE_MAP`: `idle` (no cable), `connected` (ready, not started), `charging`,
    # `finished`, `error`, `lb_waiting` (its own load balancing holds it), `delay_waiting` (its schedule holds
    # it) and `ev_waiting` (started, the car draws nothing). The lifetime register is `lifetime_energy`; the
    # session's `energy` is left out because its key is also the tail of that one. The phase currents are
    # `current_1` to `current_3` (all three share the translation key `current`).
    PlatformProfile(
        platform="nexblue",
        name="NexBlue",
        start_stop=StartStop(PATH_SWITCH_ASSUMED, keys=("charging",)),
        policy=_CLOUD,
        energy_keys=("lifetime_energy",),
        status_keys=("charging_state",),
        charging_values=("charging",),
        vehicle_idle_values=("ev_waiting", "finished"),
        held_values=("lb_waiting", "delay_waiting"),
        current_sensor_keys=("current_1", "current_2", "current_3"),
        start_stop_since="2026.10",
        note="Start and stop only; read only on older Home Assistant. No current control: switched on and off "
        "whole, at the current SpotNav learns it draws. The switch's state is assumed for up to 20 s after a "
        "command, so SpotNav reads the charger's status meanwhile.",
    ),
    # Sigenergy's DC charger (EVDC) on its hybrid inverter, through the TypQxQ "Sigenergy ESS" integration (2.0.3,
    # `sigen`): device "<inverter> DC Charger", model "DC Charger". The platform also carries the plant, the
    # inverters, the battery and an AC charger, so only a device with the DC charger's start button is one
    # (`device_keys`). Start and Stop write register 41000; the power limit (kW, 41002) is what SpotNav sets.
    # The running state (Modbus v2.8, appendix 14) says whether a car is there; `ended` says nothing either way
    # (`charger_connection.py`). The lifetime register is `total` (protected against resets by the integration).
    PlatformProfile(
        platform="sigen",
        name="Sigenergy DC charger",
        start_stop=_buttons(("dc_charger_start",), ("dc_charger_stop",)),
        power_keys=("dc_charger_max_charging_power_limit",),
        output_power_keys=("dc_charger_output_power",),
        rated_power_keys=("dc_charger_rated_charging_power",),
        device_keys=("dc_charger_start",),
        # A pause is the Stop button until the tester has said whether a 0 kW limit pauses it; never faster than
        # every 10 s (`execution/chargers/sigenergy.py` adds a settle time before a raise).
        policy=WritePolicy(min_interval_s=10.0, zero_pauses=True),
        energy_keys=("dc_charger_total_charging_capacity",),
        energy_state_classes=("total_increasing", "total"),
        session_energy_keys=("dc_charger_current_charging_capacity",),
        excluded_energy_keys=(
            "dc_charger_total_discharging_capacity",
            "dc_charger_current_discharging_capacity",
        ),
        status_keys=("dc_charger_running_state",),
        charging_values=("charging",),
        # A start goes through its communication and insulation checks first, about 40 s on site: still our start.
        handshake_values=("preparing_comm", "preparing_insulation"),
        soc_live_values=("charging", "discharging"),
        discharge_values=("discharging",),
        note="A DC charger given a power (kW), not a current: SpotNav's current per phase is written as the power "
        "three phases carry at the site's voltage (16 A is 11.1 kW at 400 V), within the charger's rating. It "
        "draws through the inverter, from the battery, the sun or the grid, so load balancing reads the site's "
        "grid meter and the charger's own output power. A pause presses Stop. The car's level is read from the "
        "charger only while it charges; before a session it reads 0 %, which is taken as unknown, and a car "
        "integration is preferred where there is one.",
    ),
    # Sigenergy's AC charger (EVAC, 7, 11 or 22 kW) through the same integration (TypQxQ 2.0.4b2 read; `sigen`):
    # device "<name>" (default "Sigen AC Charger"), model "AC Charger", reached through the inverter's Modbus with its
    # own slave address. Stored as `sigen_ac` and told from the DC charger by its own start button (`device_keys`).
    # Start and Stop write the write-only register 42000 (0 start, 1 stop), so the buttons have no state and the
    # system state (Modbus v2.9, appendix 7, IEC 61851: A, B1, B2, C1, C2, F, E) says whether it charges; the
    # integration offers the buttons only while a car is there (a state other than init and A). The output current
    # (42001, U32, gain 100) takes 6 A up to the lower of the rated current and the input breaker's; the number is
    # disabled by default and unavailable while either rating is unreadable. No phase current sensors.
    PlatformProfile(
        platform="sigen",
        key="sigen_ac",
        name="Sigenergy AC charger",
        start_stop=_buttons(("ac_charger_start",), ("ac_charger_stop",)),
        current_keys=("ac_charger_output_current",),
        device_keys=("ac_charger_start", "ac_charger_output_current"),
        # Modbus through the inverter, which asks for at least a second between requests: never faster than every 10 s.
        # The number refuses less than 6 A, so a pause presses Stop.
        policy=WritePolicy(min_interval_s=10.0, zero_pauses=True),
        energy_keys=("ac_charger_total_energy_consumed",),
        status_keys=("ac_charger_system_state",),
        charging_values=("charging",),
        # B2: the charger offers a current and the car takes none.
        vehicle_idle_values=("preparing",),
        disconnected_values=("not_connected",),
        note="Start and stop buttons and the output current number of the Sigenergy integration; the number is "
        "disabled by default and SpotNav offers to enable it. Zero amps is refused, so SpotNav stops it instead, and "
        "at most one current write every 10 s. The charger's system state says whether it charges.",
    ),
    PlatformProfile(platform="evcc_intg", name="evcc", role=ROLE_EXTERNAL_CONTROLLER),
    PlatformProfile(platform="openwb2mqtt", name="openWB", role=ROLE_EXTERNAL_CONTROLLER),
    PlatformProfile(platform="andersen_ev", name="Andersen", role=ROLE_UNSUPPORTED, note="Lock only."),
    PlatformProfile(platform="ctek_nanogrid_air", name="CTEK Nanogrid Air", role=ROLE_UNSUPPORTED),
    PlatformProfile(platform="elli_charger_ha", name="Elli", role=ROLE_UNSUPPORTED),
    PlatformProfile(platform="blue_current", name="Blue Current", role=ROLE_UNSUPPORTED, note="Stop only."),
    PlatformProfile(platform="webastoconnect", name="Webasto ThermoConnect", role=ROLE_EXCLUDED),
    PlatformProfile(platform="webel_gctrl", name="GARO G-CTRL", role=ROLE_EXCLUDED),
    PlatformProfile(platform="juicenet", name="JuiceNet", role=ROLE_EXCLUDED),
    PlatformProfile(platform="smappee", name="Smappee", role=ROLE_EXCLUDED),
)

PROFILES: Final[dict[str, PlatformProfile]] = {profile.profile_key: profile for profile in _PROFILES}

def detectable_platforms() -> tuple[str, ...]:
    """Platforms the detected flow offers a device of: everything that is not excluded."""
    return tuple(dict.fromkeys(p.platform for p in _PROFILES if p.role != ROLE_EXCLUDED))


def profile_for(platform: str | None) -> PlatformProfile | None:
    """The profile stored under `platform` (a `profile_key`); for a bare platform, its first charger's."""
    return PROFILES.get(platform or "")


def platform_profiles(platform: str | None) -> tuple[PlatformProfile, ...]:
    """Every profile of one Home Assistant platform: one, or more where it carries several kinds of charger."""
    return tuple(profile for profile in _PROFILES if profile.platform == (platform or ""))


def device_profile(platform: str | None, entries: Iterable[Any]) -> PlatformProfile | None:
    """The profile of a device of `platform`, from its registry entries: the one of the platform's other kinds of
    charger (`PlatformProfile.key`) whose `device_keys` one of its entities carries, else the platform's own."""
    entries = list(entries)
    for profile in platform_profiles(platform):
        if profile.key and any(
            getattr(entry, "platform", None) == profile.platform
            and entity_matches_keys(
                translation_key=getattr(entry, "translation_key", None),
                unique_id=getattr(entry, "unique_id", None),
                keys=profile.device_keys,
            )
            for entry in entries
        ):
            return profile
    return profile_for(platform)


def policy_for(platform: str | None) -> WritePolicy:
    """The write policy of a platform; `DEFAULT_POLICY` for one nobody described."""
    profile = profile_for(platform)
    return profile.policy if profile is not None else DEFAULT_POLICY


def register_owner(profile: PlatformProfile, *, translation_key: str | None, unique_id: str | None) -> str | None:
    """Which list an energy sensor belongs to, `"lifetime"`, `"session"` or `"excluded"`, by the longest of the
    profile's keys it matches. A key can be the tail of another (Lektrico's `energy` ends
    `lifetime_energy`; DEFA's `meter_value` ends `transaction_meter_value`), and the longer one is
    what the entity is.
    """
    best_length = 0
    owner: str | None = None
    for name, keys in (
        ("lifetime", profile.energy_keys),
        ("session", profile.session_energy_keys),
        ("excluded", profile.excluded_energy_keys),
    ):
        for key in keys:
            if len(key) > best_length and entity_matches_keys(
                translation_key=translation_key,
                unique_id=unique_id,
                keys=(key,),
                key_first=profile.key_first,
            ):
                best_length = len(key)
                owner = name
    return owner


def lifetime_register_state_classes(
    platform: str | None, *, translation_key: str | None, unique_id: str | None
) -> tuple[str, ...]:
    """The state classes a lifetime energy register may have: `total_increasing`, and for the register a
    platform's profile names as its lifetime one, the classes that profile allows (DEFA's `meter_value` is
    `total`). Detection and every reading of the register ask this one table, so they agree.
    """
    profile = profile_for(platform)
    if profile is None or register_owner(profile, translation_key=translation_key, unique_id=unique_id) != "lifetime":
        return ("total_increasing",)
    return profile.energy_state_classes


def entity_matches_keys(
    *,
    translation_key: str | None,
    unique_id: str | None,
    keys: tuple[str, ...],
    key_first: bool = False,
) -> bool:
    """Whether a registry entry is one of `keys`: by `translation_key`, else by the tail of its
    `unique_id` (`<serial>_<key>`, `<serial>-<key>`, `<platform>.<...>_<key>`), or its head for an
    integration that puts the key first (`<key>-<serial>`). Never the entity id.
    """
    if not keys:
        return False
    wanted = tuple(key.lower() for key in keys)
    if translation_key and translation_key.lower() in wanted:
        return True
    if not unique_id:
        return False
    uid = unique_id.lower()
    for key in wanted:
        if uid == key or uid.endswith((f"_{key}", f"-{key}", f".{key}", f":{key}")):
            return True
        if key_first and uid.startswith((f"{key}-", f"{key}_")):
            return True
    return False

