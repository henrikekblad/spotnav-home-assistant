"""Constants for SpotNav charging control."""

DOMAIN = "spotnav"

#: The Repairs issue of an electricity price whose area has no price source and whose prices have stopped (translation
#: key under `issues`, and the issue id's prefix before the price entry's id; `price_device.py`).
PRICE_SOURCE_MISSING_ISSUE = "price_source_missing"
#: A hardware test left an OCPP charger out of service and could not set it back (`site/charger_test_hold.py`).
HARDWARE_TEST_OUT_OF_SERVICE_ISSUE = "hardware_test_out_of_service"
#: Repairs: a site turned off while SpotNav still held its home battery's settings (`battery/control/by_hand.py`).
BATTERY_SET_BY_HAND_ISSUE = "battery_set_back_by_hand"
#: Repairs: the battery control has waited long for the site's phase readings (`battery/control/readings_wait.py`).
BATTERY_READINGS_MISSING_ISSUE = "battery_readings_missing"
# A site set up as single-phase whose charger is measured drawing on more than one phase (one issue per site).
SINGLE_PHASE_SITE_CONFLICT_ISSUE = "single_phase_site_charger_on_several_phases"
#: A site whose legs read 120 V (North American split-phase), not supported yet (`site_capacity_controller/split_phase.py`).
SPLIT_PHASE_SITE_ISSUE = "split_phase_not_supported"
#: A site whose fuse is measured on an inverter's own sensors, not the grid meter (`site/inverter_meter.py`).
INVERTER_METER_SITE_ISSUE = "inverter_sensor_as_grid_meter"
#: A site on 230 V between phases whose meter does not measure one line's current (a two-element meter on a network
#: without neutral, `site_capacity_controller/unmeasured_phase.py`). The issue's text where a charger shows it is
#: `<this>_charger` (the same issue id).
UNMEASURED_PHASE_SITE_ISSUE = "unmeasured_phase"
#: A charger whose own current reading cannot be used while it charges (one issue per charger, raised and deleted by
#: its site: `site/site_capacity_controller/unread.py`).
CHARGER_CURRENT_UNREAD_ISSUE = "charger_current_unread"
#: An OCPP charger that did not lower its current when AssignedCurrent was lowered, so its charge was stopped for the
#: fuse more than once in one plug-in (one fixable issue per charger: `site/assigned_current_follow.py`).
ASSIGNED_CURRENT_NOT_FOLLOWED_ISSUE = "assigned_current_not_followed"
#: A charger entry's flag: the switch to its session current limit number has been offered in Repairs once, and is
#: never offered again (`site/assigned_current_follow.py`).
CONF_SESSION_NUMBER_OFFERED = "session_number_offered"
#: The id prefix of the Repairs notice an earlier version raised for a home battery another system drives (retired:
#: `battery/runtime.py` and the setup sync delete a left-over one).
BATTERY_OUTSIDE_CONTROL_ISSUE = "battery_outside_control"

CONF_MODE = "mode"
CONF_CHARGE_CONTROL = "charge_control"
CONF_CURRENT_LIMIT = "current_limit"
# Optional per charger: how its current may be set (see CURRENT_CONTROL_CHANGE_CONFIGURATION).
CONF_CURRENT_CONTROL = "current_control"
# Set when the person chose "None" for the current limit in the card: SpotNav sets no current and
# does not fall back to the OCPP session limit it would otherwise find by itself. Stored only while
# true, so a charger that never chose it keeps exactly its old data.
CONF_CURRENT_LIMIT_NONE = "current_limit_none"
# A charger's choice of an earlier release between the charge-ownership core and the logic before it. The core decides
# for every charger now; the key is only read at setup, to drop it from the entry's data (`__init__.py`).
CONF_CORE_OWNERSHIP = "core_ownership"
# Per charger, off unless a charger's entry data says `true` (no card or flow sets it yet): the solar controller may
# switch the charge between one and three phases, where the charger's integration can (`execution/phase_switching.py`).
# Off, nothing about phases is ever sent and every charge is reckoned on its wiring, exactly as before.
CONF_PHASE_SWITCHING = "phase_switching"
# Optional per charger: a `sensor` with the charger's cumulative energy register (kWh). When set,
# energy already delivered toward the departure is subtracted from `requested_kwh`, so a replan
# does not buy it twice (baseline: `auto_settings.EnergyBaseline`).
CONF_ENERGY_REGISTER_ENTITY = "energy_register_entity"
CONF_WEBHOOK_ID = "webhook_id"
# Optional per charger: a `sensor` with device class power (W or kW), for a charger behind a smart
# plug. SpotNav integrates it to energy itself (`execution/power_energy.py`) when no energy register
# is set, and with no status sensor reads "not drawing" from it (`charge_progress.py`).
CONF_POWER_ENTITY = "power_entity"
# Optional per charger: the power (W) below which a charger with a power sensor and no status sensor
# counts as not drawing. Absent means `DEFAULT_IDLE_POWER_W`.
CONF_IDLE_POWER_W = "idle_power_w"
DEFAULT_IDLE_POWER_W = 100.0
MODE_OCPP = "ocpp"
MODE_GENERIC = "generic"
# A charger found from its device: the integration's entities are matched by platform and key
# (`execution/charger_profiles.py`, `config_flow/charger_detection.py`).
MODE_DETECTED = "detected"

# Per charger, written by the detected flow and editable later: the integration (`platform`) the
# charger belongs to, how it is started and stopped, which sensor says it is charging and with which
# values, and the sensors that measure its current. All optional; a charger without them behaves
# exactly as before (the switch is the charging state, nothing is read from the charger).
CONF_CHARGER_PLATFORM = "charger_platform"
# `{"kind": "switch"|"select"|"buttons"|"easee", ...}`, see `execution/chargers/`.
CONF_CONTROL_PATH = "control_path"
# `{"entity_id": "sensor....", "charging_values": ["charging", ...]}`.
CONF_CHARGING_STATE = "charging_state"
# One entity with L1/L2/L3 attributes, or up to three phase sensors, in A or mA.
CONF_CHARGER_CURRENT_ENTITIES = "charger_current_entities"
# The charger's phases (1 or 3), read from its entities or answered in the flow; first-run defaults use it
# when no site wiring says.
CONF_CHARGER_PHASES = "charger_phases"
# Whether the energy register is a per-session one (it resets), chosen knowingly.
CONF_ENERGY_REGISTER_IS_SESSION = "energy_register_is_session"
#: A person chose this charger's energy register entity (the entity editor, the options flow, or the flow with
#: another entity than detection suggested): kept as it is, even where detection would now take another
#: (`energy_register.py`). Absent for one detection suggested or found, and for every entry older than 2.2.
CONF_ENERGY_REGISTER_CHOSEN = "energy_register_chosen"
#: A person chose "no energy register" (the card's None, or a suggested or stored register cleared): nothing
#: is looked up or detected for this charger until an entity or Automatic is chosen again.
CONF_ENERGY_REGISTER_NONE = "energy_register_none"

# OCPP control identity (charge point id and connector number), derived once from the Charge
# Control entity (`ocpp_identity.resolve_target`) and persisted, so a renamed entity cannot
# silently redirect writes. Nothing else may parse an entity id to pick a connector.
CONF_OCPP_CHARGE_POINT_ID = "ocpp_charge_point_id"
CONF_OCPP_CONNECTOR_ID = "ocpp_connector_id"
# Set when no unique target could be established: data is kept, the current is recorded but
# not applied, nothing is guessed.
CONF_OCPP_TARGET_UNRESOLVED = "ocpp_target_unresolved"

CONFIG_ENTRY_VERSION = 1
#: Minor 2 (SpotNav 3.0): every site entry holds its own webhook id (`CONF_WEBHOOK_ID`, the site webhook,
#: `api/site_entry_webhook.py`). A minor bump: Home Assistant refuses only a higher major version, so a downgrade to a
#: release that knows minor 1 loads the entry and ignores the extra key.
CONFIG_ENTRY_MINOR_VERSION = 2
#: The webhook secret's randomness (`secrets.token_urlsafe`): 32 bytes, 256 bits, for chargers and sites alike.
WEBHOOK_ID_BYTES = 32
# The one `CONF_CURRENT_CONTROL` value that changes behaviour: set the current through the OCPP
# `configure` service (`ChangeConfiguration` on `AssignedCurrent`), with no charging profile.
# Chosen explicitly per charger, never inferred; absent means record the request, never apply it.
CURRENT_CONTROL_CHANGE_CONFIGURATION = "change_configuration"
# Set the current through `number.set_value` on the charger's current-limit number, under the
# platform's write policy (`execution/charger_profiles.py`). Explicit opt-in, like the one above.
CURRENT_CONTROL_NUMBER = "number"
# Set the current through Easee's own services (`easee.set_charger_dynamic_limit`).
CURRENT_CONTROL_EASEE = "easee_dynamic_limit"
# Set a power, not a current: a number in kW (Sigenergy's DC charger, `execution/chargers/sigenergy.py`). SpotNav's
# current per phase is turned into the power three phases carry at the site's voltage, so the plan, load balancing
# and the sun keep reckoning in amperes.
CURRENT_CONTROL_POWER = "power"
PLATFORMS = ["binary_sensor", "button", "date", "event", "number", "select", "sensor", "switch", "time"]

MAX_SCHEDULE_PERIODS = 8

# Every config entry is a charger (the default kind), a site capacity group or an electricity price.
CONF_ENTRY_TYPE = "entry_type"
ENTRY_TYPE_CHARGER = "charger"
ENTRY_TYPE_SITE = "site"
# An electricity price for automations that are not about a charger (`price_device.py`): one area and
# its fees, independent of chargers and sites.
ENTRY_TYPE_PRICE = "price"
# Not a stored entry kind: resolves or dismisses a vehicle whose state of charge detection
# refuses to guess, records the decision in the discovery-decision store, and finishes.
ENTRY_TYPE_RESOLVE_VEHICLE = "resolve_vehicle"

# Keys a site's entry data no longer has a use for, dropped from it at setup: the former on/off switch
# for the site's calculation (a site now always calculates once it has a measurement; the calculation
# only reads), and the former settings for load balancing's damping and yield stepping's ceiling, now
# fixed (`REGULATOR_DEADBAND_A`, `REGULATOR_DWELL_S`, `yield_ceiling_a`).
LEGACY_SITE_KEYS = ("site_enabled", "regulator_deadband_a", "regulator_dwell_s", "yield_ceiling_a")
# Site config keys (config/options flow only).
# Per-site opt-in for writing a charger from the regulator's decisions. Off by default and
# separate from `ACTIVE_CONTROL_READY` in `site/site_capacity.py`; both must hold before any write.
CONF_ACTIVE_CONTROL_ENABLED = "active_control_enabled"
CONF_MAIN_FUSE_A = "main_fuse_a"
# The voltage between two phases, on the site entry (or, for a charger with no site, on the charger
# entry): 400 V on a TN network (the default), 230 V on an IT network (much of Norway). Three-phase power
# is sqrt(3) x this x the line current.
CONF_VOLTAGE_BETWEEN_PHASES_V = "voltage_between_phases_v"
VOLTAGE_BETWEEN_PHASES_TN_V = 400
VOLTAGE_BETWEEN_PHASES_IT_V = 230
VOLTAGE_BETWEEN_PHASES_CHOICES = (VOLTAGE_BETWEEN_PHASES_TN_V, VOLTAGE_BETWEEN_PHASES_IT_V)
DEFAULT_VOLTAGE_BETWEEN_PHASES_V = VOLTAGE_BETWEEN_PHASES_TN_V
CONF_SAFETY_MARGIN_A = "safety_margin_a"
#: The safety margin (A per phase) a new site starts on, and what a site whose entry holds none runs with
#: (`core/electric.stored_safety_margin_a`).
DEFAULT_SAFETY_MARGIN_A = 1.0
#: The site's import target (kW, an hourly mean of net import; absent is none). Measured and shown against the
#: running hour (`site/demand_tracker.py`); nothing holds a charger for it yet.
CONF_IMPORT_TARGET_KW = "import_target_kw"
#: The heat pump's electricity meter (a power or energy sensor; absent or "" is none): only where SpotNav cannot find
#: it by itself (`site/heat_meter.py`). Shown in the house card; nothing controls the heat pump.
CONF_HEAT_METER_ENTITY = "heat_meter_entity"
#: The heat card's settings (`heat/config.py`): the wanted temperature, home or away, the cooler night, the sensors,
#: the control paths and the zones. Shadow only: nothing is written to any heating device.
CONF_HEAT = "heat"
#: The household's own value of the stored heat-curve offset SpotNav steers (`heat/control.py`): `{entity id: value}`.
#: Kept in the entry, not in the heat control's store, so a lost or old store still knows what to put back. Set when
#: the path is first seen, and changed only when the offset changes while SpotNav holds nothing on it.
CONF_HEAT_OFFSET_HOME = "heat_offset_home"
#: Where an Energy dashboard individual device the house pie cannot tie to a load belongs, as the household chose
#: (`site/house_loads.py`): `{statistic id: "heat" | "car" | "none"}`; absent is the house.
CONF_METER_BELONGS = "meter_belongs"
CONF_MEASUREMENT_MODE = "measurement_mode"
CONF_CHARGER_ENTRY_IDS = "charger_entry_ids"
# A charger's place in its site's allocation order, on the charger entry: "first" is served before
# "normal" (the default), "last" after it. Chargers of one rank keep the site's own charger order. Read only while
# the site stores no `priority` list (`site/priority.py`); no longer written.
CONF_CHARGER_PRIORITY = "charger_priority"
CHARGER_PRIORITY_FIRST = "first"
CHARGER_PRIORITY_NORMAL = "normal"
CHARGER_PRIORITY_LAST = "last"
CHARGER_PRIORITIES = (CHARGER_PRIORITY_FIRST, CHARGER_PRIORITY_NORMAL, CHARGER_PRIORITY_LAST)
DEFAULT_CHARGER_PRIORITY = CHARGER_PRIORITY_NORMAL
CONF_PHASE_WIRING = "phase_wiring"  # {charger_entry_id: {"phases": 1|3, "phase": "L1"|"L2"|"L3"|None}}
CONF_DIRECT_ENTITIES = "direct_entities"  # {"L1": entity_id, "L2": ..., "L3": ...}
# {"L1": {"power": id, "voltage": id (optional on a phase with "current": the site's nominal voltage stands in), optional "power_export": id (P = power - power_export, for a
# meter that reports import and export as two entities), optional "reactive_power", "apparent_power"
# and "current": id}, ...}. Without any of the last three the phase current is estimated from power.
CONF_DERIVED_ENTITIES = "derived_entities"
# The site's grid current is reported signed (export negative): the fuse carries |I|, so read it as
# a magnitude instead of rejecting it. Applies to `CONF_DIRECT_ENTITIES`, the stored current source
# and derived mode's optional current entities.
CONF_SITE_CURRENT_SIGNED = "site_current_signed"
# The grid power entities are export-positive (Huawei, SolarEdge Modbus, GoodWe ...): negate them so
# the site sees import positive.
CONF_GRID_POWER_INVERTED = "grid_power_inverted"
# The meter's total grid power, `{"power": entity_id, optional "power_export": entity_id}`: one signed
# entity (import positive, or export positive with `CONF_GRID_POWER_INVERTED`), or an import/export pair
# combined as import minus export. It lets a site whose phases report current only (direct mode) run
# solar and hybrid; a derived site keeps its per-phase signed power and ignores it for the surplus.
CONF_GRID_POWER_SOURCE = "grid_power_source"
# The site's total current as a serialized `measurement_source.PhaseMeasurementSource`; takes
# precedence over `CONF_DIRECT_ENTITIES` (a plain {"L1": entity_id, ...} dict the entity picker writes).
CONF_SITE_CURRENT_SOURCE = "site_current_source"
CONF_MAX_AGE_S = "max_age_s"

# Per-charger sub-key of `CONF_PHASE_WIRING`: an optional measured per-phase current source,
# serialized like `CONF_SITE_CURRENT_SOURCE`. Absent is normal and credits nothing to headroom.
CONF_MEASURED_CURRENT_SOURCE = "measured_current_source"

# Optional, purely diagnostic home-battery input (`BatteryYieldEstimate`), never a safe limit.
# The aggregate power entity has a verified sign (positive = charging); the per-phase source has
# only a magnitude, so it is used only alongside the aggregate as a direction confirmation.
CONF_BATTERY_PER_PHASE_SOURCE = "battery_per_phase_source"
CONF_BATTERY_AGGREGATE_POWER_ENTITY = "battery_aggregate_power_entity"
# A second, non-negative entity for a battery that reports charge and discharge separately (SMA,
# Growatt cloud): the aggregate entity is then the charge power and this one the discharge power.
CONF_BATTERY_DISCHARGE_POWER_ENTITY = "battery_discharge_power_entity"
# The battery's aggregate power is discharge-positive (Tesla, Fronius, Enphase, GoodWe ...): negate it
# so positive means charging.
CONF_BATTERY_POWER_INVERTED = "battery_power_inverted"

MEASUREMENT_MODE_DIRECT = "direct_phase_current"
MEASUREMENT_MODE_DERIVED = "derived_phase_current"

# Minimum change, in amps, before the charger is rewritten; wider than one step to stop dithering
# (see `site/regulator_damping.py`). Fixed: no longer a setting.
REGULATOR_DEADBAND_A = 2.0

# Seconds a change must be continuously justified before it is written; longer than the 30 s
# recompute interval, so a value surviving one recompute is never written. Fixed: no longer a setting.
REGULATOR_DWELL_S = 60.0
# Remaining uncredited margin (A) at or below which a reduction is protection (`site/regulator_damping.py`), written at
# once; one amp is the smallest step the regulator can express.
PROTECTION_BAND_A = 1.0

DEFAULT_MAX_AGE_S = 120.0

# Commonly the AC EVSE floor; overridable per charger (see `ChargerRequest`).
DEFAULT_MIN_CURRENT_A = 6.0

SITE_RECOMPUTE_INTERVAL_S = 30

SITE_PLATFORMS = ["binary_sensor", "sensor", "switch"]

PRICE_PLATFORMS = ["binary_sensor", "number", "select", "sensor"]
# A price entry's data: the area, and each fee as a charger's settings store it
# (`auto_settings.FiscalOverride.as_dict`: `{"enabled": bool, "value": float | None}`).
CONF_PRICE_AREA = "area_id"
# How many times the area or fees were written in place (`pricing/price_source.py:async_write_price_entry`): a
# counter that only grows, folded into the settings record's `revision` so a body read before a change is stale.
CONF_PRICE_WRITE_REVISION = "write_revision"
# On a charger entry or a site entry: the electricity price entry whose area and fees the charger (or every
# charger on the site) uses (`pricing/price_source.py`). Absent, the site's pointer, then the only price entry,
# then the charger's own Auto settings decide.
CONF_PRICE_ENTRY_ID = "price_entry_id"

# Opt-in per site: whether `execution/yield_stepping.py`'s `YieldStepper` is consulted when applying.
CONF_YIELD_STEPPING_ENABLED = "yield_stepping_enabled"
DEFAULT_YIELD_STEPPING_ENABLED = False

# Hard ceiling for a yield step or probe once the battery's yield is verified on the site, as a multiple of
# the main fuse; until then the ceiling is the main fuse itself (`YieldConfig.unverified_ceiling_a`). Fixed
# (no longer a setting), and below 1.25 x In, a gG fuse's conventional non-fusing current.
YIELD_CEILING_FUSE_FACTOR = 1.15


# The site's one priority list (`site/priority.py`, since 3.0): load ids, top = gets energy first and gives way last.
# It replaces `solar_priority` and each charger's `charger_priority`, which are read only while no list is stored.
CONF_PRIORITY = "priority"
# The old `charger_priority` an older app last wrote per member charger (`{entry id: "first" | "normal" | "last"}`),
# kept beside the list only so the app reads back what it wrote; the list's order (sorted by these classes on each
# such write) is what counts. Dropped when the list itself is saved.
CONF_PRIORITY_CLASSES = "priority_classes"

# Per-site solar priority: `car_first` (default) or `battery_first`. Read only while no `priority` list is stored
# (`site/priority.py` derives it from the list otherwise); no longer written.
CONF_SOLAR_PRIORITY = "solar_priority"
SOLAR_PRIORITY_CAR_FIRST = "car_first"
SOLAR_PRIORITY_BATTERY_FIRST = "battery_first"
SOLAR_PRIORITY_CHOICES = (SOLAR_PRIORITY_CAR_FIRST, SOLAR_PRIORITY_BATTERY_FIRST)
DEFAULT_SOLAR_PRIORITY = SOLAR_PRIORITY_CAR_FIRST


# Per-site config-entry ids that hybrid's forecast adapter (`planning/hybrid_forecast.py`) reads an
# hourly PV forecast from (entries implementing the Energy dashboard's `async_get_solar_forecast`).
# Absent or empty means no forecast, and hybrid is exactly cheapest.
CONF_SOLAR_FORECAST_ENTRIES = "solar_forecast_entries"
# Stored in `CONF_SOLAR_FORECAST_ENTRIES` like an entry id: SpotNav's own solar forecast (`site/solar_shadow.py`,
# `own_hours`), offered on a solar-capable site. Read only where no provider entry was read (never summed with one:
# that would count the sun twice), as made, never corrected, at the raw trust.
SOLAR_FORECAST_OWN = "spotnav_own"
SOLAR_FORECAST_OWN_TITLE = "SpotNav (own)"

# A charger's target vehicle while it plans for a guest car (`vehicles/guest.py`): no vehicle at all. Never a device
# id (those are 32 hex digits).
GUEST_VEHICLE_ID = "guest"


def yield_ceiling_a(main_fuse_a: float) -> float:
    """Yield stepping's hard ceiling for a site with this main fuse (`YIELD_CEILING_FUSE_FACTOR`)."""
    return main_fuse_a * YIELD_CEILING_FUSE_FACTOR


#: The lowest current the card offers and a charger's range starts at (the J1772 pilot
#: floor), the fallback ceiling when the charger states none, and where a ceiling came from.
CURRENT_RANGE_MIN_A = 6
CURRENT_RANGE_DEFAULT_MAX_A = 32
CURRENT_RANGE_SOURCE_CURRENT_LIMIT = "current_limit"
CURRENT_RANGE_SOURCE_SESSION_LIMIT = "session_limit"
CURRENT_RANGE_SOURCE_STATION_MAXIMUM = "station_maximum"
CURRENT_RANGE_SOURCE_DEFAULT = "default"
