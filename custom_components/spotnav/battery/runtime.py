"""The home battery's shell: reads the site's battery from Home Assistant and runs the shadow parts on it.

One per site, owned by its `SiteCapacityController`. Every `TICK_S` it reads the battery's facts (`facts.py`), the
site's chargers charging from the grid (`execution/grid_charge.py`), the brand's control roles (`commands.py`, as the
write path reads them) and the site's own measurement, steps each part (`hold.py`, whose would-be writes are the
executor's own via `executor.preview`) and logs the decisions in the shadow book (`shadow.py`), which is kept in the
site's store. The
confirmed-write ledger and the control-failure monitor run beside the hold as dry runs (`dry_run.py` says what they
can and cannot tell in shadow); their state is kept in the book's sections. The house battery plan runs beside them
as a shadow and a benchmark (`plan_runtime.py`), and so does the export-limit rule (`export_curtail.py`: no export
while the sell price is below zero), which logs what the executor's export control would write and counts what it
would have saved, with or without a battery. The outside-control watch (`outside_control.py`) looks at the same
readings: a battery another system drives is marked `externally_controlled` for every part (the plan stays a
benchmark). Each occurrence is logged once at INFO when it starts and once when it ends, and kept in the diagnostics
and in what SpotNav detected. Only where SpotNav's battery control is on and the person may clear the verdict (changes
another system made, "It was me – clear") is it said in Repairs, until SpotNav takes the battery again
(`_tell_outside`); an integration or a planner the person set up is never told.

Nothing here writes to a battery, an inverter or any other device: no service is called. The results are shown in
the site's diagnostics (and so in the debug bundle) only. The write path (`control/`), behind the site's gate, takes
the hold's decision as a request (`hold_requested`) and runs it through the executor.
"""

from __future__ import annotations

import contextlib
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .. import time_zones
from ..core.electric import TN_VOLTS_BETWEEN_PHASES
from ..device_facts import device_above, device_fact, main_device
from ..const import (
    BATTERY_OUTSIDE_CONTROL_ISSUE,
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_BATTERY_POWER_INVERTED,
    CONF_CHARGER_ENTRY_IDS,
    CONF_GRID_POWER_SOURCE,
    DOMAIN,
)
from ..planning.grid_voltage import stored_voltage_between_phases_v
from ..site.measurement_problem import UNHEALTHY_STATES
from .commands import (
    ACTION_CURTAIL_EXPORT, EXPORT_CONTROLS, EXPORT_LIMIT_TABLE, BrandControl, control_for, export_control_for,
    export_table,
)
from .dry_run import SECTION_LEDGER, SECTION_MONITOR, HoldDryRun
from .emaldo_mqtt import mirror as emaldo_mirror
from .executor import ExecInputs, RoleRead, preview, role_reads
from .export_curtail import CurtailLook, CurtailShadow, curtails
from .adapters import Adapter, Match, PackageScope, package_of
from .facts import BatteryFacts, EntityFact, battery_facts, device_firmware, find_entity, with_outside_control
from .mirrored import MIRROR_PLATFORM, MirrorMatch, match_adapter, mirrored_facts, remote_of
from .hold import HoldDecision, HoldInputs, HoldMemory, requested_action, restart, step
from .ledger import Ledger
from .monitor import Monitor
from .outside_control import Observation, OutsideControlWatch
from .plan_model import ACTION_HOLD
from .plan_runtime import BatteryPlanShadow
from .plausibility import BatterySanity
from .tick import TICK_S
from .shadow import PART_EXPORT_CURTAIL, PART_HOLD_FOR_CAR, ShadowBook, ShadowEntry

if TYPE_CHECKING:
    from ..site.site_capacity_controller import SiteCapacityController

_LOGGER = logging.getLogger(__name__)

#: The start-up wait: for this long after Home Assistant has fully started and SpotNav's site is set up (the later of
#: the two), a planner or an integration that is not there yet does not end a standing outside-control verdict (one
#: kept from before the restart holds), and SpotNav's write path and its verification do not start (only hand-backs are
#: written). A battery planner outside Home Assistant's own start publishes its states only once it runs again:
#: Predbat (AppDaemon or its add-on) was seen five minutes after a restart, and its cycle is five minutes. Ten minutes
#: is twice what was seen; until then two controllers could otherwise write the same battery. Measured on Home
#: Assistant's loop clock (`_monotonic`), so a step of the wall clock (NTP) neither ends it early nor stretches it. It
#: counts from the run's first start (`_RUN_START_KEY`): a reload of SpotNav's site neither starts it again nor
#: lengthens it, since a planner's states do not vanish when SpotNav reloads; one late in a run is past it.
START_GRACE: Final = timedelta(minutes=10)
#: The start-up wait on a site where no battery planner was ever seen (`OutsideControlWatch.planner_known`) and no
#: outside-control verdict stands: nothing there may come back late, so the wait only lets the plant's integration and
#: the site's readings come up after Home Assistant's start (each write still needs its controls found and the site's
#: readings fresh, `executor.rules`). Ten minutes there left a battery planned to charge in plain self-consumption for
#: ten minutes after every restart. A planner seen or a verdict found during it lengthens it to `START_GRACE`.
START_GRACE_NO_PLANNER: Final = timedelta(minutes=2)
#: `hass.data` key: the loop-clock time the first battery wait of this Home Assistant run began (gone at a restart).
_RUN_START_KEY: Final = f"{DOMAIN}_battery_run_start"


def _monotonic(hass: HomeAssistant) -> float:
    """Seconds on Home Assistant's loop clock: monotonic, so a wall-clock step moves no wait. Tests replace it."""
    return hass.loop.time()
#: The book's section that keeps the outside-control watch.
SECTION_OUTSIDE: Final = "outside_control"
#: The book's section that keeps the export-limit rule's shadow (`export_curtail.CurtailShadow`).
SECTION_CURTAIL: Final = "export_curtail"
#: The issue-id prefix of the Repairs notice an earlier version raised (retired: deleted at start).
OUTSIDE_CONTROL_ISSUE: Final = BATTERY_OUTSIDE_CONTROL_ISSUE
STORE_VERSION: Final = 1
_SAVE_DELAY_S: Final = 30.0


def _without_count_time(memory: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in memory.items() if key != "counted_at"}


def site_phase_total(site: Any) -> int:
    """How many phases the site has: 1 on a single-phase site (`SiteCapacityController.site_phases`: its meter
    measures L1 alone, or L2 and L3 have no supply), else 3; 3 as well for a site that does not say."""
    phases = getattr(site, "site_phases", None)
    return 1 if isinstance(phases, tuple) and len(phases) == 1 else 3


def site_signed_w(site: Any) -> list[float | None]:
    """The site meter's signed power on each phase the site has (W, + import, `None` where one is not known): all the
    result holds on a three-phase site, L1's alone on a single-phase one (`site_phase_total`), whose L2 and L3 read
    nothing and are no part of the grid's power, its export or its fuse."""
    signed = site.result.phase_signed_active_power_w
    if site_phase_total(site) == 1:
        return [signed.get(phase) for phase in site.site_phases]
    return list(signed.values())


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.battery_shadow.{entry_id}"


def outside_control_issue_id(entry_id: str) -> str:
    return f"{OUTSIDE_CONTROL_ISSUE}_{entry_id}"


def _entity_fact(entry: er.RegistryEntry, hass: HomeAssistant) -> EntityFact:
    state = hass.states.get(entry.entity_id)
    return EntityFact(
        entity_id=entry.entity_id,
        platform=entry.platform,
        unique_id=str(entry.unique_id or ""),
        device_id=entry.device_id,
        config_entry_id=entry.config_entry_id,
        disabled=entry.disabled_by is not None,
        device_class=(state.attributes.get("device_class") if state is not None else None)
        or entry.device_class
        or entry.original_device_class,
        state=None if state is None else state.state,
        unit=None if state is None else state.attributes.get("unit_of_measurement"),
        step=_step(None if state is None else state.attributes.get("step")),
        attributes={} if state is None else state.attributes,
    )


def _step(value: Any) -> float | None:
    """A number entity's `step` attribute, when it is a positive number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


#: Predbat's read-only switch, as it names it with its default prefix `predbat` (the same prefix its `predbat.*` states
#: carry, which is how it is found): on, it plans and writes nothing to the inverter. Its Monitor mode is not read:
#: Predbat may still write in it (the inverter's balancing).
PREDBAT_READ_ONLY: Final = "switch.predbat_set_read_only"
#: How long read-only must read `on` without a break before Predbat counts as not controlling. Predbat writes a reset
#: to the inverter when the switch is changed, turned on included, so controlling counts at once and watch-only only
#: after this.
PREDBAT_READ_ONLY_HOLD: Final = timedelta(minutes=10)
#: `hass.data` key: the read-only switch's `last_changed` and the loop-clock time it was first seen `on` with it.
_READ_ONLY_SEEN_KEY: Final = f"{DOMAIN}_predbat_read_only_seen"


def _predbat_read_only_since(hass: HomeAssistant) -> float | None:
    """How long (s) Predbat's read-only switch has read `on` without a break, the shorter of its own `last_changed`
    and the loop clock since SpotNav first saw it so (a wall-clock step cannot shorten it); `None` when it is not
    `on` (off, unknown, unavailable or missing)."""
    state = hass.states.get(PREDBAT_READ_ONLY)
    if state is None or state.state != "on":
        hass.data.pop(_READ_ONLY_SEEN_KEY, None)
        return None
    now = _monotonic(hass)
    seen = hass.data.get(_READ_ONLY_SEEN_KEY)
    if not isinstance(seen, tuple) or seen[0] != state.last_changed:
        seen = (state.last_changed, now)
        hass.data[_READ_ONLY_SEEN_KEY] = seen
    wall_s = (dt_util.utcnow() - state.last_changed).total_seconds()
    return max(0.0, min(wall_s, now - seen[1]))


def predbat_watch_only(hass: HomeAssistant) -> bool:
    """Whether Predbat says itself that it does not control the battery: read-only has read `on` for
    `PREDBAT_READ_ONLY_HOLD` without a break. Anything else, `off`, `unknown`, `unavailable`, no such entity or `on` for
    less, is controlling."""
    since = _predbat_read_only_since(hass)
    return since is not None and since >= PREDBAT_READ_ONLY_HOLD.total_seconds()


def watched_planner(hass: HomeAssistant) -> dict[str, Any] | None:
    """For the diagnostics: Predbat runs here with its read-only switch on, watched and, once that has held for
    `PREDBAT_READ_ONLY_HOLD`, not counted as outside control (`watched_not_controlling`; before, `read_only_pending`,
    still controlling); `None` when Predbat does not run or read-only is not on."""
    if not hass.states.async_entity_ids("predbat"):
        return None
    since = _predbat_read_only_since(hass)
    if since is None:
        return None
    watched = since >= PREDBAT_READ_ONLY_HOLD.total_seconds()
    return {
        "reason": "planner:predbat",
        "read_only": True,
        "read_only_s": round(since),
        "state": "watched_not_controlling" if watched else "read_only_pending",
    }


def planner_present(hass: HomeAssistant) -> bool:
    """Whether a battery planner's states are there now, controlling or only watched (`external_planner`,
    `watched_planner`): Predbat's `predbat.*` or EMHASS's battery forecast."""
    return bool(hass.states.async_entity_ids("predbat")) or hass.states.get("sensor.p_batt_forecast") is not None


def external_planner(hass: HomeAssistant) -> str | None:
    """A battery planner that runs here and controls the battery: Predbat (its `predbat.*` states), unless it says it
    does not (`predbat_watch_only`: read-only on for `PREDBAT_READ_ONLY_HOLD`), or EMHASS (its battery forecast)."""
    if hass.states.async_entity_ids("predbat") and not predbat_watch_only(hass):
        return "predbat"
    if hass.states.get("sensor.p_batt_forecast") is not None:
        return "emhass"
    return None


def _device_sw_version(devices: dr.DeviceRegistry, device: dr.DeviceEntry | None) -> str | None:
    """The software version of the battery's device, else of the device it sits under (a battery pack's device under
    its inverter): the firmware where the brand has no firmware entity (`facts.device_firmware`)."""
    device = main_device(devices, device)
    if device is None:
        return None
    own = device_firmware(device_fact(devices, device, "sw_version"))
    above = device_above(device)
    if own is not None or above is None:
        return own
    return device_firmware(device_fact(devices, devices.async_get(above), "sw_version"))


#: `hass.data` key: the last mirrored battery's adapter match, by battery entity id, with what it was made from.
_MIRROR_MATCH_KEY: Final = f"{DOMAIN}_battery_mirror_match"
#: Remote Home-Assistant's option that prefixes every mirrored object id.
_MIRROR_PREFIX_OPTION: Final = "entity_prefix"


def _mirror_prefix(hass: HomeAssistant, remote: str | None) -> str:
    """The `entity_prefix` of the Remote Home-Assistant entry the mirrored entities come from (its unique id is the
    remote's uuid, of which the entities carry the first 16 characters); `""` when none is set or found."""
    entries = hass.config_entries.async_entries(MIRROR_PLATFORM)
    for entry in entries:
        if remote is not None and str(entry.unique_id or "")[:16].lower() == remote:
            return str(entry.options.get(_MIRROR_PREFIX_OPTION) or "")
    # Only one remote: its prefix, whatever the ids say.
    if len(entries) == 1 and remote is None:
        return str(entries[0].options.get(_MIRROR_PREFIX_OPTION) or "")
    return ""


def _read_mirrored_facts(
    hass: HomeAssistant, config: dict[str, Any], battery_entry: er.RegistryEntry, power_kw: float | None
) -> BatteryFacts:
    """A battery mirrored by Remote Home-Assistant: read only, by the adapter its remote's entities match
    (`mirrored.py`). The match is made again only when the set, a unit or a device class changes."""
    registry = er.async_get(hass)
    remote = remote_of(str(battery_entry.unique_id or ""))
    entries = [
        entry for entry in registry.entities.values()
        if entry.platform == MIRROR_PLATFORM and (remote is None or remote_of(str(entry.unique_id or "")) == remote)
    ]
    prefix = _mirror_prefix(hass, remote)
    battery = _entity_fact(battery_entry, hass)
    entities = [_entity_fact(entry, hass) for entry in entries]
    shape = (prefix, battery.unit, battery.device_class, tuple(sorted(
        (entity.entity_id, entity.unit, entity.device_class) for entity in entities
    )))
    cache: dict[str, tuple[Any, MirrorMatch]] = hass.data.setdefault(_MIRROR_MATCH_KEY, {})
    cached = cache.get(battery.entity_id)
    if cached is not None and cached[0] == shape:
        match = cached[1]
    else:
        match = match_adapter(battery, entities, prefix)
        cache[battery.entity_id] = (shape, match)
    inverted = config.get(CONF_BATTERY_POWER_INVERTED)
    return mirrored_facts(
        battery, entities, prefix=prefix, power_kw=power_kw,
        power_inverted=inverted if isinstance(inverted, bool) else None,
        external_planner=external_planner(hass), match=match,
    )


def read_battery_facts(
    hass: HomeAssistant, config: dict[str, Any], power_kw: float | None, found: Mapping[str, str] | None = None
) -> BatteryFacts:
    """The facts of the site's battery entity, from its integration's entities in the registry. `found`: the states
    SpotNav's control found before it first wrote, by entity id (`Executor.found_states`)."""
    entity_id = config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)
    registry = er.async_get(hass)
    battery_entry = registry.async_get(entity_id) if isinstance(entity_id, str) and entity_id else None
    if battery_entry is None:
        return battery_facts(None, [], power_kw=power_kw)
    if battery_entry.platform == MIRROR_PLATFORM:
        return _read_mirrored_facts(hass, config, battery_entry, power_kw)
    package = package_of(battery_entry.platform, str(battery_entry.unique_id or ""))
    if package is not None and battery_entry.config_entry_id is None and battery_entry.device_id is None:
        # A YAML package (Sungrow's): its entities have no config entry and no device, so they are the registry's
        # entities of the package's platforms with the inverter's suffix.
        scope, suffix = package
        entries = [
            entry for entry in registry.entities.values()
            if scope.admits(entry.platform, str(entry.unique_id or ""), suffix)
        ]
    elif battery_entry.config_entry_id is not None:
        entries = er.async_entries_for_config_entry(registry, battery_entry.config_entry_id)
    elif battery_entry.device_id is not None:
        entries = er.async_entries_for_device(registry, battery_entry.device_id, include_disabled_entities=True)
    else:
        entries = [battery_entry]
    if package is None:
        entries = [entry for entry in entries if entry.platform == battery_entry.platform]
    entities = [_entity_fact(entry, hass) for entry in entries]
    devices = dr.async_get(hass)
    device = None if battery_entry.device_id is None else devices.async_get(battery_entry.device_id)
    return battery_facts(
        _entity_fact(battery_entry, hass),
        entities,
        manufacturer=device_fact(devices, device, "manufacturer"),
        power_kw=power_kw,
        external_planner=external_planner(hass),
        found_states=found,
        sw_version=_device_sw_version(devices, device),
        device_version=lambda device_id: _device_sw_version(devices, devices.async_get(device_id)),
    )


def _plant_entities(
    hass: HomeAssistant, config: dict[str, Any]
) -> tuple[list[EntityFact], EntityFact] | None:
    """The battery integration's entities and the battery's own entity, where the controls are looked for: the
    battery's config entry (its platform's entities), or for a YAML package (Sungrow's: no config entry and no device)
    the registry's entities of the package's platforms with the battery's inverter suffix, as `read_battery_facts`
    reads them. `None` without either."""
    registry = er.async_get(hass)
    entity_id = config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)
    battery_entry = registry.async_get(entity_id) if isinstance(entity_id, str) and entity_id else None
    if battery_entry is None:
        return None
    package = package_of(battery_entry.platform, str(battery_entry.unique_id or ""))
    if package is not None and battery_entry.config_entry_id is None and battery_entry.device_id is None:
        scope, suffix = package
        entries = [
            entry for entry in registry.entities.values()
            if scope.admits(entry.platform, str(entry.unique_id or ""), suffix)
        ]
        return [_entity_fact(entry, hass) for entry in entries], _entity_fact(battery_entry, hass)
    if battery_entry.config_entry_id is None:
        return None
    entries = er.async_entries_for_config_entry(registry, battery_entry.config_entry_id)
    entities = [_entity_fact(entry, hass) for entry in entries if entry.platform == battery_entry.platform]
    return entities, _entity_fact(battery_entry, hass)


def package_plants(hass: HomeAssistant, config: dict[str, Any], control: BrandControl | None) -> int:
    """How many plants of a YAML package the registry holds a control of `control`'s for (one per inverter suffix,
    `_inv_<n>`, the single-inverter file's none among them), when the site's battery is such a package's; 1 for
    every other battery. More than one: the package's other inverters would answer what SpotNav commands one of them,
    and the plan knows only that one's battery (`executor`'s `several_plants`)."""
    if control is None:
        return 1
    registry = er.async_get(hass)
    entity_id = config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)
    battery_entry = registry.async_get(entity_id) if isinstance(entity_id, str) and entity_id else None
    if battery_entry is None or battery_entry.config_entry_id is not None or battery_entry.device_id is not None:
        return 1
    package = package_of(battery_entry.platform, str(battery_entry.unique_id or ""))
    if package is None:
        return 1
    scope = package[0]
    written = [role.match for role in control.roles if role.method != "sensor"]
    suffixes: set[str] = set()
    for entry in registry.entities.values():
        unique_id = str(entry.unique_id or "")
        suffix = scope.suffix(unique_id) if entry.platform in scope.platforms else None
        if suffix is not None and any(match.matches(entry.domain, unique_id) for match in written):
            suffixes.add(suffix)
    return max(len(suffixes), 1)


def read_role_reads(hass: HomeAssistant, config: dict[str, Any], control: BrandControl | None) -> dict[str, RoleRead]:
    """Each of the brand's control roles (`commands.py`) as found among the battery integration's entities
    (`_plant_entities`); none without them."""
    if control is None:
        return {}
    found = _plant_entities(hass, config)
    if found is None:
        return {}
    if any(role.mirror is not None for role in control.roles):
        # An Emaldo box's table and guards are read from its MQTT topics (`emaldo_mqtt.py`).
        emaldo_mirror(hass)
    entities, battery = found
    return role_reads(control, entities, battery)


def read_plant_entity(hass: HomeAssistant, config: dict[str, Any], match: Match | None) -> str | None:
    """The state of the battery integration's entity `match` names (`facts.find_entity`), `None` when there is none
    or it reads nothing."""
    found = _plant_entity(hass, config, match)
    if found is None or found.disabled or found.state in (None, "", "unavailable", "unknown"):
        return None
    return found.state


def plant_entity_id(hass: HomeAssistant, config: dict[str, Any], match: Match | None) -> str | None:
    """The entity id of the battery integration's entity `match` names, disabled or not (for a line that sends the
    person to it); `None` when there is none."""
    found = _plant_entity(hass, config, match)
    return None if found is None else found.entity_id


def _plant_entity(hass: HomeAssistant, config: dict[str, Any], match: Match | None) -> EntityFact | None:
    if match is None:
        return None
    found = _plant_entities(hass, config)
    if found is None:
        return None
    entities, battery = found
    return find_entity(match, entities, battery)


def _export_package(entry: er.RegistryEntry) -> tuple[Adapter, PackageScope, str] | None:
    """For an entity of a YAML package (no config entry, no device) that a brand with an export control is read
    through (Sungrow's): its adapter, the package's scope and the inverter's suffix; `None` for every other entity."""
    if entry.config_entry_id is not None or entry.device_id is not None:
        return None
    unique_id = str(entry.unique_id or "")
    for control in EXPORT_CONTROLS:
        scope = control.adapter.package
        suffix = None if scope is None or entry.platform not in scope.platforms else scope.suffix(unique_id)
        if scope is not None and suffix is not None:
            return control.adapter, scope, suffix
    return None


def _export_anchor(hass: HomeAssistant, config: dict[str, Any]) -> er.RegistryEntry | None:
    """The site entity the plant's export limit is found from: the battery's, else the grid meter's, when it belongs to
    an integration with an export control (`commands.EXPORT_CONTROLS`) or is an entity of such a brand's YAML package
    (`_export_package`). A site without a battery is in scope."""
    registry = er.async_get(hass)
    candidates: list[Any] = [config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)]
    grid = config.get(CONF_GRID_POWER_SOURCE)
    if isinstance(grid, dict):
        candidates += [grid.get("power"), grid.get("power_export")]
    platforms = {
        platform for control in EXPORT_CONTROLS if control.adapter.package is None
        for platform in control.adapter.platforms
    }
    for entity_id in candidates:
        entry = registry.async_get(entity_id) if isinstance(entity_id, str) and entity_id else None
        if entry is None:
            continue
        if entry.config_entry_id is not None and entry.platform in platforms:
            return entry
        if _export_package(entry) is not None:
            return entry
    return None


def read_export_facts(
    hass: HomeAssistant, config: dict[str, Any]
) -> tuple[BatteryFacts, dict[str, RoleRead], BrandControl | None]:
    """The plant's facts (its management above all), its export control and that control's role read, as found from
    `_export_anchor`; empty facts and no control when the site has none."""
    anchor = _export_anchor(hass, config)
    if anchor is None:
        return BatteryFacts(), {}, None
    registry = er.async_get(hass)
    anchor_fact = _entity_fact(anchor, hass)
    package = _export_package(anchor)
    if package is not None:
        # A YAML package: the registry's entities of the package's platforms with the inverter's suffix, read as
        # the adapter's own platform whichever of them the site's entity is (its template sensors too).
        adapter, scope, suffix = package
        entries = [
            entry for entry in registry.entities.values()
            if scope.admits(entry.platform, str(entry.unique_id or ""), suffix)
        ]
        if anchor_fact.platform not in adapter.platforms:
            anchor_fact = replace(anchor_fact, platform=adapter.platforms[0])
        entities = [_entity_fact(entry, hass) for entry in entries]
    elif anchor.config_entry_id is None:
        return BatteryFacts(), {}, None
    else:
        entries = er.async_entries_for_config_entry(registry, anchor.config_entry_id)
        entities = [_entity_fact(entry, hass) for entry in entries if entry.platform == anchor.platform]
    devices = dr.async_get(hass)
    device = None if anchor.device_id is None else devices.async_get(anchor.device_id)
    facts = battery_facts(
        anchor_fact, entities, manufacturer=device_fact(devices, device, "manufacturer"),
        external_planner=external_planner(hass),
    )
    control = export_control_for(facts.control_brand)
    return facts, ({} if control is None else role_reads(control, entities, anchor_fact)), control


def export_control_found(reads: Mapping[str, RoleRead], control: BrandControl | None) -> bool:
    """Whether the site has an export limit SpotNav could run: the brand has a control and its limit's entity is in
    Home Assistant (enabled or not: a disabled one is the person's to enable)."""
    read = None if control is None else reads.get("export_limit")
    return read is not None and read.found


class BatteryShadow:
    """The site's battery parts in shadow."""

    def __init__(self, hass: HomeAssistant, site: SiteCapacityController) -> None:
        self.hass = hass
        self.site = site
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(site.entry_id))
        self.book = ShadowBook()
        self.facts: BatteryFacts = BatteryFacts()
        self.dry_run = HoldDryRun(Ledger(), Monitor())
        self.outside = OutsideControlWatch()
        #: The battery's last good level and power (`plausibility.py`): a reading no battery can have is never fed to
        #: the plan, the hold or the write path, which all read the facts through `plausible`.
        self.sanity = BatterySanity()
        #: Whether SpotNav's own write path (`control/`) acts on the battery now, and whether the person let it take
        #: the plant over from its own optimiser (`battery_control_ai_takeover_ack`); set by that path.
        self.spotnav_acting: Callable[[], bool] = lambda: False
        #: The states SpotNav's control found before it first wrote, by entity id (`Executor.found_states`): a floor
        #: it set for a hold is read as the one found, so the plan never takes SpotNav's own floor for the battery's.
        self.found_states: Callable[[], Mapping[str, str]] = dict
        self.takeover: Callable[[], bool] = lambda: False
        #: The hold variant the write path would run (`gate.hold_variant_to_run`), set by that path.
        self.hold_variant: Callable[[], str | None] = lambda: None
        self._timer_cancel: Callable[[], None] | None = None
        self._loaded = False
        #: Whether a write of the book waits (`_save`): the ticks go on, and must not keep putting it off.
        self._save_pending = False
        #: The kinds of look that failed since the start (`_look_failed`), each logged once.
        self._failed_looks: set[str] = set()
        self.plan = BatteryPlanShadow(hass, site)
        self.curtail = CurtailShadow()
        #: The sell price now (minor per kWh) and the export control found, as at the last look (shown only).
        self.curtail_sell: float | None = None
        self.curtail_brand: str | None = None
        #: When the start-up wait began counting (`START_GRACE`), on the loop clock (`_monotonic`): the later of
        #: SpotNav's first start in this Home Assistant run and Home Assistant's fully started; `None` before both.
        self._wait_from: float | None = None
        self._unsub_started: Callable[[], None] | None = None
        #: Whether a planner was last seen watched, not controlling (`watched_planner`), for its log line on a change.
        self._planner_watched: bool | None = None
        # Whether the let-go battery's Repairs notice is raised now (`_tell_outside`).
        self._outside_told = False

    @property
    def _hold(self) -> HoldMemory:
        return HoldMemory.from_dict(self.book.memory(PART_HOLD_FOR_CAR))

    def hold_requested(self) -> bool:
        """Whether the hold for the car asks for the executor's `hold` now (`hold.requested_action`), for the write
        path to merge with the plan's slot."""
        return requested_action(self._hold) == ACTION_HOLD

    def start_wait(self) -> bool:
        """Whether the start-up wait still runs: before Home Assistant has fully started and SpotNav's site has
        started, and for the wait's length (`_start_grace_s`) after the later of the two (on the loop clock)."""
        return self._wait_from is None or _monotonic(self.hass) - self._wait_from < self._start_grace_s()

    def _start_grace_s(self) -> float:
        """`START_GRACE` where a battery planner was ever seen or an outside-control verdict stands (also one found
        during the wait), or before the stored outside-control watch is read; `START_GRACE_NO_PLANNER` otherwise."""
        outside: OutsideControlWatch | None = getattr(self, "outside", None) if getattr(self, "_loaded", False) else None
        if outside is None or outside.verdict.active or outside.planner_known:
            return START_GRACE.total_seconds()
        return START_GRACE_NO_PLANNER.total_seconds()

    def _begin_wait(self) -> None:
        """The wait counts from the run's first start (now, at the first): a reload goes on with the wait that runs,
        and one in a run up longer than `START_GRACE` has none."""
        self._wait_from = self.hass.data.setdefault(_RUN_START_KEY, _monotonic(self.hass))

    @callback
    def _ha_started(self, _hass: HomeAssistant | None = None) -> None:
        self._unsub_started = None
        self._begin_wait()

    async def async_start(self) -> None:
        """Load the book, restore a hold a restart found (in shadow: log it), then look every `TICK_S`."""
        now = dt_util.now()
        # The start-up wait counts from now, or from Home Assistant's fully started when that comes later.
        if self.hass.state is CoreState.running:
            self._begin_wait()
        else:
            self._unsub_started = async_at_started(self.hass, self._ha_started)
        try:
            stored = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a broken store starts an empty book
            _LOGGER.warning("The battery shadow log could not be read; starting a new one")
            stored = None
        try:
            self._restore(stored, now)
        except Exception:  # noqa: BLE001 - a record SpotNav cannot read must not stop the site; it starts again
            _LOGGER.warning("The battery shadow log could not be read; starting a new one", exc_info=True)
            try:
                self._restore(None, now)
            except Exception:  # noqa: BLE001 - the battery's facts are read again at each look
                _LOGGER.debug("SpotNav battery shadow: the start's first look failed", exc_info=True)
        self._loaded = True
        # The notice of a let-go battery is raised again by the first look that still finds it (`_tell_outside`).
        ir.async_delete_issue(self.hass, DOMAIN, outside_control_issue_id(self.site.entry_id))
        self._outside_told = False
        try:
            await self.plan.async_start(now)
        except Exception:  # noqa: BLE001 - the plan must never stop the site; it starts without its record
            _LOGGER.warning("SpotNav battery plan: the start failed", exc_info=True)
        self._timer_cancel = async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=TICK_S))

    def _restore(self, stored: Any, now: datetime) -> None:
        """The book and its parts from the stored record (`None`: a new one), then the restart's look at the hold."""
        self.book = ShadowBook.from_dict(stored, now)
        self.dry_run = HoldDryRun(
            Ledger.from_dict(self.book.section(SECTION_LEDGER)), Monitor.from_dict(self.book.section(SECTION_MONITOR))
        )
        self.outside = OutsideControlWatch.from_dict(self.book.section(SECTION_OUTSIDE))
        self.curtail = CurtailShadow.from_dict(self.book.section(SECTION_CURTAIL))
        self.facts = self._read_facts()
        memory, decision = restart(self._hold, self.facts, now)
        self._apply(PART_HOLD_FOR_CAR, memory, decision, now)

    @callback
    def halt(self) -> None:
        """The site shuts down: no tick and no plan solve from here (the book is saved by `async_shutdown`)."""
        if self._unsub_started is not None:
            self._unsub_started()
            self._unsub_started = None
        if self._timer_cancel is not None:
            self._timer_cancel()
            self._timer_cancel = None
        self.plan.halt()

    async def async_shutdown(self) -> None:
        if self._unsub_started is not None:
            self._unsub_started()
            self._unsub_started = None
        if self._timer_cancel is not None:
            self._timer_cancel()
            self._timer_cancel = None
        if self._loaded:
            await self._store.async_save(self.book.as_dict())
        await self.plan.async_shutdown()
        # The notice says SpotNav takes the battery back: an unloaded site does not, so it goes with it.
        if self._outside_told:
            self._outside_told = False
            with contextlib.suppress(Exception):
                ir.async_delete_issue(self.hass, DOMAIN, outside_control_issue_id(self.site.entry_id))

    @staticmethod
    async def async_remove_stored(hass: HomeAssistant, entry_id: str) -> None:
        await Store(hass, STORE_VERSION, store_key(entry_id)).async_remove()
        await BatteryPlanShadow.async_remove_stored(hass, entry_id)
        ir.async_delete_issue(hass, DOMAIN, outside_control_issue_id(entry_id))

    def _battery_power(self) -> tuple[float | None, float | None]:
        """The site's signed battery reading (kW, + charging) and how old the last word on it is (s)."""
        reading = self.site.battery_aggregate_power()
        if reading is None or reading.value is None:
            return None, None
        ages = [age for age in (reading.age_s, reading.report_age_s) if age is not None]
        return reading.value / 1000.0, min(ages) if ages else None

    def _read_facts(self) -> BatteryFacts:
        power_kw, _age = self._battery_power()
        return self.with_outside(self.plausible(read_battery_facts(self.hass, self.site.config, power_kw, self._found())))

    def plausible(self, facts: BatteryFacts) -> BatteryFacts:
        """The facts with a level or power no battery can have replaced by the last good one, then unknown
        (`plausibility.BatterySanity`)."""
        return self.sanity.check(facts, dt_util.utcnow())

    def _found(self) -> Mapping[str, str]:
        try:
            return self.found_states()
        except Exception:  # noqa: BLE001 - without the write path's answer the entities are read as they are
            _LOGGER.debug("found: ignored failure (without the write path's answer the entities are read as they are)", exc_info=True)
            return {}

    def with_outside(self, facts: BatteryFacts) -> BatteryFacts:
        """The facts with the outside-control verdict applied (`facts.with_outside_control`)."""
        verdict = self.outside.verdict
        return with_outside_control(facts, verdict.active, verdict.reason)

    def clear_outside_by_person(self, now: datetime) -> bool:
        """An administrator's "it was me" (`OutsideControlWatch.clear_by_person`): the verdict from the battery's
        settings or behaviour ends now, logged and kept; `False` when there is none a person may clear."""
        event = self.outside.clear_by_person(now)
        if event is None:
            return False
        _LOGGER.info(
            "SpotNav battery: an administrator cleared the outside-control verdict (%s); SpotNav may control the "
            "battery again", event.get("reason"),
        )
        self.book.set_section(SECTION_OUTSIDE, self.outside.as_dict())
        self._save()
        self.facts = self._read_facts()
        return True

    def _foreign_command(self, facts: BatteryFacts) -> bool:
        """Whether a command SpotNav did not write stands on the plant: for a recipe that holds its whole command in
        one place (`commands.BrandControl.command_role`), one of its own command states (`own_states`), and for a
        recipe that names them, one of its `foreign_states` (Sungrow's Forced mode, a VPP mode), read while SpotNav
        acts on nothing (`outside_control.REASON_FOREIGN_COMMAND`)."""
        control = control_for(facts.brand)
        if control is None or self.spotnav_acting():
            return False
        settings = facts.management.settings
        marks = [*(control.own_states.items() if control.command_role is not None else ()),
                 *control.foreign_states.items()]
        return any(settings.get(label) in states for label, states in marks)

    def _top_up_reserve_pct(self, facts: BatteryFacts) -> float | None:
        """The reserve (%) the plant tops itself up to from the grid, where its recipe declares such a top-up
        (`commands.AutonomousImport`, trigger `below_reserve`): read where the plant shows it, else the facts' own
        reserve; `None` for every other recipe."""
        control = control_for(facts.control_brand)
        spec = None if control is None else control.autonomous_import
        if spec is None or spec.trigger != "below_reserve":
            return None
        if spec.reserve is not None:
            try:
                value = float(read_plant_entity(self.hass, self.site.config, spec.reserve) or "nan")
            except ValueError:
                value = math.nan
            if math.isfinite(value):
                return value
        return facts.reserve_soc_pct

    def _grid_kw(self) -> float | None:
        """The site's grid power (kW, + import) from its signed phase powers, `None` when one is not known."""
        signed = site_signed_w(self.site)
        if not signed or not all(value is not None and math.isfinite(value) for value in signed):
            return None
        return sum(signed) / 1000.0  # type: ignore[arg-type]

    def _observe_outside(self, inputs: HoldInputs) -> HoldInputs:
        """One look of the outside-control watch on the raw facts; the inputs with its verdict applied."""
        facts = inputs.facts
        controls = {
            control.entity_id: control.current
            for control in (facts.hold, facts.grid_charge)
            if control is not None and control.entity_id is not None
        }
        if planner_present(self.hass):
            self.outside.note_planner(inputs.now)
        planner = watched_planner(self.hass)
        watched = planner is not None and planner["state"] == "watched_not_controlling"
        if watched != self._planner_watched:
            if watched or self._planner_watched is not None:
                _LOGGER.info(
                    "SpotNav battery: Predbat %s",
                    "has been read-only for ten minutes: watched, not counted as controlling the battery" if watched
                    else "is no longer read-only: counted as controlling the battery",
                )
            self._planner_watched = watched
        events = self.outside.observe(
            Observation(
                now=inputs.now,
                management=facts.management.state,
                modes=dict(facts.management.settings),
                controls=controls,
                power_kw=facts.power_kw,
                grid_kw=self._grid_kw(),
                soc_pct=facts.soc_pct,
                reserve_soc_pct=facts.reserve_soc_pct,
                top_up_reserve_pct=self._top_up_reserve_pct(facts),
                battery_age_s=inputs.battery_age_s,
                on_grid=facts.on_grid,
                measurement_ok=inputs.measurement_ok,
                integrations=frozenset(self.hass.config_entries.async_domains()),
                planner=external_planner(self.hass),
                spotnav_acting=self.spotnav_acting(),
                starting=self.start_wait(),
                foreign_command=self._foreign_command(facts),
            )
        )
        for event in events:
            if event.get("after_start_wait"):
                _LOGGER.info(
                    "SpotNav battery: outside control ended after start-up wait (%s did not come back within %d "
                    "minutes of the start)", event.get("source") or event.get("reason"),
                    int(START_GRACE.total_seconds() // 60),
                )
                continue
            _LOGGER.info(
                "SpotNav battery: something outside SpotNav %s the battery (%s%s); SpotNav only watches it",
                "drives" if event["kind"] == "started" else "no longer drives",
                event.get("reason"),
                "" if event.get("source") is None else f", likely {event['source']}",
            )
        self._tell_outside()
        return replace(inputs, facts=self.with_outside(facts))

    def _tell_outside(self) -> None:
        """A Repairs notice while SpotNav, its battery control on, has let the battery go because of changes another
        system made that the person may clear (`OutsideControlWatch.clearable`, news only: `Verdict.told`). It says
        SpotNav takes the battery again by itself, or at once on "It was me – clear", and goes once it has. An
        integration or a planner the person set up is never told: nothing there is for the person to do."""
        verdict = self.outside.verdict
        control_on = False
        with contextlib.suppress(Exception):  # words only: no control read, nothing told
            options = self.site.battery_control.options()
            # Shadow only writes nothing and takes nothing back: nothing to tell.
            control_on = bool(options.enabled) and not bool(options.shadow_only)
        wanted = control_on and verdict.told and self.outside.clearable
        if wanted == self._outside_told:
            return
        self._outside_told = wanted
        issue_id = outside_control_issue_id(self.site.entry_id)
        if not wanted:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        entry = self.hass.config_entries.async_get_entry(self.site.entry_id)
        ir.async_create_issue(
            self.hass, DOMAIN, issue_id, is_fixable=False, is_persistent=False, severity=ir.IssueSeverity.WARNING,
            translation_key=OUTSIDE_CONTROL_ISSUE,
            translation_placeholders={"site": entry.title if entry is not None else self.site.entry_id},
        )

    def grid_charging(self) -> tuple[tuple[str, ...], float | None]:
        """The site's chargers charging from the grid, and what they draw together (kW, `None` when unknown)."""
        from ..execution.grid_charge import grid_charge  # noqa: PLC0415 - the charger side imports the site
        from ..runtime import controller_for  # noqa: PLC0415

        active: list[str] = []
        total_w = 0.0
        known = True
        for charger_entry_id in self.site.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            charger = controller_for(self.hass, charger_entry_id)
            if charger is None:
                continue
            reading = grid_charge(self.hass, charger_entry_id, charger)
            if not reading.on:
                continue
            active.append(charger_entry_id)
            if reading.power_w is None:
                known = False
            else:
                total_w += reading.power_w
        return tuple(active), (total_w / 1000.0 if known and active else None)

    def inputs(self, now: datetime) -> HoldInputs:
        power_kw, age_s = self._battery_power()
        facts = self.plausible(read_battery_facts(self.hass, self.site.config, power_kw, self._found()))
        chargers, car_kw = self.grid_charging()
        result = self.site.result
        headrooms = [value for value in result.phase_headroom_a.values() if value is not None]
        return HoldInputs(
            now=now,
            grid_charging=bool(chargers),
            facts=facts,
            battery_age_s=age_s,
            measurement_ok=result.state not in UNHEALTHY_STATES and result.state != "not_configured",
            headroom_a=min(headrooms) if headrooms else None,
            volts_between_phases=stored_voltage_between_phases_v(self.site.config),
            charger_ids=chargers,
            car_kw=car_kw,
            reads=read_role_reads(self.hass, self.site.config, control_for(facts.control_brand)),
            takeover=self._takeover(),
            variant=self._hold_variant(),
        )

    def _hold_variant(self) -> str | None:
        try:
            return self.hold_variant()
        except Exception:  # noqa: BLE001 - without the write path's answer the brand's first variant is shown
            _LOGGER.debug("hold_variant: ignored failure (without the write path's answer the brand's first variant is shown)", exc_info=True)
            return None

    def _takeover(self) -> bool:
        try:
            return bool(self.takeover())
        except Exception:  # noqa: BLE001 - without the site's answer a plant in its own optimiser is only watched
            _LOGGER.debug("takeover: ignored failure (without the site's answer a plant in its own optimiser is only watched)", exc_info=True)
            return False

    @callback
    def _async_tick(self, _now: datetime) -> None:
        self.tick(dt_util.now())

    def tick(self, now: datetime) -> None:
        """One look: the hold, the plan and the export limit, each on its own. Never raises into the site."""
        inputs: HoldInputs | None = None
        try:
            inputs = self._observe_outside(self.inputs(now))
            self.facts = inputs.facts
            memory, decision = step(self._hold, inputs)
            self._apply(
                PART_HOLD_FOR_CAR, memory, decision, now, reads=inputs.reads,
                age_s=inputs.battery_age_s, headroom_a=inputs.headroom_a, volts=inputs.volts_between_phases,
            )
        except Exception:  # noqa: BLE001 - the battery's shadow must never disturb the site
            self._look_failed("hold")
        try:
            self.plan.tick(now, self.facts)
        except Exception:  # noqa: BLE001
            self._look_failed("plan")
        if inputs is None:
            return
        try:
            self._curtail_tick(now, inputs)
        except Exception:  # noqa: BLE001 - the rule's shadow must never disturb the site
            self._look_failed("export limit")

    def _look_failed(self, kind: str) -> None:
        """A failed look, logged with its traceback the first time for each kind and quietly after."""
        if kind in self._failed_looks:
            _LOGGER.debug("SpotNav battery shadow: the %s look failed again", kind, exc_info=True)
            return
        self._failed_looks.add(kind)
        _LOGGER.warning("SpotNav battery shadow: the %s look failed; it is tried again at each look", kind, exc_info=True)

    def _curtail_tick(self, now: datetime, inputs: HoldInputs) -> None:
        """One look of the export-limit rule in shadow (`export_curtail.py`): in a curtail slot, what the executor's
        export control would write (`executor.preview`) or why not; the export counted either way."""
        from ..execution.solar_execution import site_net_grid_w  # noqa: PLC0415 - it imports the site

        sell = self.curtail_sell = self.plan.sell_at(now)
        shown = None
        blocker: str | None = None
        grid_w = site_net_grid_w(self.site)
        if curtails(sell):
            facts, reads, control = read_export_facts(self.hass, self.site.config)
            self.curtail_brand = None if control is None else control.brand
            if control is None:
                blocker = "no_export_control"
            else:
                shown = preview(
                    control,
                    ExecInputs(
                        now=now, facts=self.with_outside(facts), reads=reads, action=ACTION_CURTAIL_EXPORT,
                        measurement_ok=inputs.measurement_ok, headroom_a=inputs.headroom_a,
                        volts_between_phases=inputs.volts_between_phases,
                        grid_import_kw=None if grid_w is None else grid_w / 1000.0,
                    ),
                )
                blocker = shown.blocker
        day = now.astimezone(time_zones.require_zone(self.plan._tz)).date().isoformat()
        restore = dict(self.curtail.restore)
        before = self.curtail.as_dict()
        edge = self.curtail.step(CurtailLook(now, day, sell, None if grid_w is None else grid_w / 1000.0, blocker))
        entry: ShadowEntry | None = None
        detail: dict[str, Any] = {"sell": None if sell is None else round(sell, 2)}
        if edge == "enter" and shown is not None and shown.blocker is None:
            self.curtail.restore = {op.role: op.value for op in shown.restores}
            write = shown.writes[0] if shown.writes else None
            entry = ShadowEntry(
                at=now, part=PART_EXPORT_CURTAIL, action="would_write" if write is not None else "left_alone",
                reason="sell_below_zero" if write is not None else "already_at_zero",
                entity_id=None if write is None else write.entity_id, value=None if write is None else write.value,
                detail=detail | {"writes": [op.as_dict() for op in shown.writes],
                                 "restores": [op.as_dict() for op in shown.restores], "snapshot": dict(shown.snapshot)},
                read=next(iter(shown.snapshot.values()), None),
            )
        elif edge == "enter":
            entry = ShadowEntry(at=now, part=PART_EXPORT_CURTAIL, action="not_possible", reason=blocker or "", detail=detail)
        elif edge == "leave":
            entry = ShadowEntry(
                at=now, part=PART_EXPORT_CURTAIL, action="would_restore" if restore else "left_alone",
                reason="sell_not_below_zero", detail=detail | {"restore": restore},
            )
        if entry is not None:
            self.book.record(entry)
            _LOGGER.debug("SpotNav export limit in shadow: %s (%s)", entry.action, entry.reason)
        after = self.curtail.as_dict()
        if entry is not None or after != before:
            self.book.set_section(SECTION_CURTAIL, after)
            self._save()

    def _apply(
        self, part: str, memory: HoldMemory, decision: HoldDecision | None, now: datetime, *,
        reads: Mapping[str, RoleRead] | None = None, age_s: float | None = None, headroom_a: float | None = None,
        volts: float = TN_VOLTS_BETWEEN_PHASES,
    ) -> None:
        # When the hold last counted changes at every look: alone it is no change worth a write.
        changed = _without_count_time(memory.as_dict()) != _without_count_time(self.book.memory(part))
        self.book.set_memory(part, memory.as_dict())
        entries: list[ShadowEntry] = []
        if decision is not None:
            decision, judged = self.dry_run.decided(decision, self.facts, now, self._hold_variant())
            # Shadow only: the decision is logged, never written (`ShadowBook.writes` is off in this release).
            entries += [
                ShadowEntry(
                    at=now,
                    part=part,
                    action=decision.action,
                    reason=decision.reason,
                    entity_id=decision.entity_id,
                    value=decision.value,
                    detail=decision.detail,
                    read=decision.read,
                ),
                *judged,
            ]
        entries += self.dry_run.observe(
            self.facts, reads or {}, memory.held, now, age_s=age_s, headroom_a=headroom_a, volts_between_phases=volts
        )
        for entry in entries:
            self.book.record(entry)
            _LOGGER.debug("Battery %s in shadow: %s (%s)", entry.part, entry.action, entry.reason)
        sections = {
            SECTION_LEDGER: self.dry_run.ledger.as_dict(),
            SECTION_MONITOR: self.dry_run.monitor.as_dict(),
            SECTION_OUTSIDE: self.outside.as_dict(),
        }
        for name, data in sections.items():
            if data != self.book.section(name):
                self.book.set_section(name, data)
                changed = True
        if changed or entries:
            self._save()

    def _save(self) -> None:
        """Write the book within `_SAVE_DELAY_S`: a write already waiting is not put off by a later change."""
        if self._save_pending:
            return
        self._save_pending = True
        self._store.async_delay_save(self._data_to_save, _SAVE_DELAY_S)

    def _data_to_save(self) -> dict[str, Any]:
        self._save_pending = False
        return self.book.as_dict()

    def _dry_run_snapshot(self) -> dict[str, Any]:
        """The ledger's and the monitor's state and today's counters; in shadow nothing is written, so their real
        counters stay at zero and only the dry-run ones move."""
        today = dt_util.now().date().isoformat()
        ledger, monitor = self.dry_run.ledger, self.dry_run.monitor
        return {
            "ledger": {"claims": ledger.as_dict()["claims"], "today": ledger.counters(today)},
            "monitor": {
                "watch": None if monitor.watch is None else monitor.watch.as_dict(),
                "today": monitor.counters(today),
            },
        }

    def snapshot(self) -> dict[str, Any]:
        """The battery's facts, the parts' states, the hold's memory, the kWh it gave the car and the log."""
        hold = self._hold
        return {
            "facts": self.facts.as_dict(),
            # Readings no battery can have, rejected (`plausibility.py`): counted, never shown.
            "plausibility": self.sanity.as_dict(),
            "parts": {part: self.book.state(part) for part in (PART_HOLD_FOR_CAR, PART_EXPORT_CURTAIL)},
            "hold_for_car": {
                "held_in_shadow": hold.held,
                "held_since": None if hold.held_since is None else hold.held_since.isoformat(),
                # What the executor's hold would hand back, per role (it writes nothing in shadow).
                "snapshot": dict(hold.snapshot),
                "restore": dict(hold.restore),
                "writes_today": hold.writes_today,
                "battery_gave_car_kwh": {day: round(kwh, 3) for day, kwh in sorted(hold.gave_car_kwh.items())},
            },
            "dry_run": self._dry_run_snapshot(),
            # Another system driving the battery (`outside_control.py`): the verdict now, the signals counted, the
            # setting changes within the day and the last occurrences.
            # Predbat with its read-only switch on: watched; once on for `PREDBAT_READ_ONLY_HOLD` not outside control,
            # so the shadow plan can be compared with it.
            "outside_control": self.outside.as_dict() | {"watched_planner": watched_planner(self.hass)},
            "log": [entry.as_dict() for entry in self.book.entries],
            "plan": self.plan.snapshot(),
            # No export while the sell price is below zero (`export_curtail.py`), in shadow: the slot now, the export
            # control found, and per day the kWh exported in curtail slots and what they cost (the would-be saving;
            # `blocked_*` the part the control could not have stopped).
            "export_curtail": {
                "sell_now": None if self.curtail_sell is None else round(self.curtail_sell, 2),
                "control": self.curtail_brand,
                **self.curtail.as_dict(),
                "totals": self.curtail.totals(),
                "commands": export_table(),
                # Every brand looked at for a local export limit, mapped or not, with its verdict.
                "brands": [dict(row) for row in EXPORT_LIMIT_TABLE],
            },
        }
