"""A steady reading of an integration that writes a state only when it changes, kept current by a heartbeat.

Home Assistant stamps `last_reported` on every state write, changed or not, and SpotNav takes a reading whose value
sat still as current while that stamp keeps moving (`site_capacity.classify_phase_liveness`'s `confirmed_unchanged`,
the battery's age in `battery/control/exec_inputs.py`). An integration that writes only when what it shows changed
leaves both stamps alone while a value holds steady, although it polls on: a battery held at exactly 0 W, or a grid
current that sits on the same hundredth of an ampere for a minute, then looks as old as a lost link and is handed
back or blocks load balancing.

`WRITES_ON_CHANGE_ONLY` lists such integrations (EcoFlow up to 2.14.2: from 2.14.3 it writes on every poll, and a
release that cannot be read keeps the heartbeat, `writes_on_change_only`). For their entities `report_age_s`, the one helper the site's and the
battery's readings both take their report age from (`site/measurement_source.py`, the site controller's
`Readings._report_age_s`), counts a steady reading as reported as recently as its heartbeat, when

* the integration's config entry is loaded, and the reading itself is available (not `unavailable` or `unknown`: the
  integration writes `unavailable` on a failed poll and on a reading its own checks distrust);
* its value is no older than `STEADY_CAP_S`, so a register stuck on one value still ends as stale; except the
  battery's own power (`_UNCAPPED_KEYS`), which a hold keeps at exactly 0 W for hours, and the plant's own solar power
  (`_NIGHT_ZERO_KEYS`) at exactly 0 while the sun is below the horizon at the home (`sun_below_horizon`: Home
  Assistant's location, the sun's elevation under 0; not known, the cap stands), which a night keeps at 0 W for hours.
  Fuse safety rests on the site meter, which keeps the cap and the frozen-meter rule; the battery's power feeds no
  fuse reading, and a battery that does not follow a charge or a sale is still taken for frozen
  (`battery/power_freeze.py`); the plant's solar power feeds no fuse reading either, only the hardware test's house
  where the site's grid power is not read (`battery/control/verify_driver.py`) and the Now tab's sun;
* a heartbeat of it is available: an entity of the same config entry read in the same poll from the same source whose
  value moves on nearly every poll (`_HEARTBEAT_KEYS`), found by its unique id. Its newest report, if newer than the
  reading's own, is the reading's report age.

A heartbeat counts only while the site controller listens to it (`listen_heartbeats`): the frozen-reading rules
count its reports from that listener, so one resolved later (the integration re-added under a new config entry, a
heartbeat enabled after SpotNav started) vouches for nothing until SpotNav is reloaded, and the reading ages as it
would without one.

Only the report age changes, never the value age: a site phase accepted this way is `confirmed_unchanged` with its
headroom discount (`site_capacity.CONFIRMED_UNCHANGED_MARGIN_A`), never `fresh`. The frozen-meter and frozen-battery
rules (`site/meter_freeze.py`, `battery/power_freeze.py`) count the heartbeat's reports as the reading's
(`heartbeat_entity_ids`), so a reading that holds still while SpotNav's own loads move is still taken for frozen. No
heartbeat (none enabled, or none that moved within the site's maximum age): today's rule, the reading goes stale.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Callable, Iterable
from typing import Any, Final

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import IntegrationNotLoaded, async_get_loaded_integration
from homeassistant.util import dt as dt_util

from ..battery.integration_versions import ecoflow_fixed
from .sun_geometry import sun

#: Integrations (by domain) whose entities write their state only when what they show changed, so a steady value
#: is never re-reported although the integration polls on. `ef_powerocean_tcpmodbus` (EF-PowerOcean-TcpModbus,
#: up to 2.14.2): its `entity.py` `_async_write_if_changed`. Not `site_detection.UPDATE_BEHAVIOUR`'s change-only
#: list, whose integrations have no heartbeat and are never accepted for load balancing.
WRITES_ON_CHANGE_ONLY: Final[frozenset[str]] = frozenset({"ef_powerocean_tcpmodbus"})

#: Per domain in `WRITES_ON_CHANGE_ONLY`: whether a loaded release (its version, `None` when it cannot be read)
#: writes on every poll, so it needs no heartbeat. EcoFlow from 2.14.3 (upstream PR #306); a version not read keeps
#: the heartbeat (today's rule).
_WRITES_EVERY_POLL: Final[dict[str, Callable[[str | None], bool]]] = {
    "ef_powerocean_tcpmodbus": ecoflow_fixed,
}


def _integration_version(hass: HomeAssistant, domain: str) -> str | None:
    """The loaded integration's version; `None` when it is not loaded (yet) or has none."""
    try:
        version = async_get_loaded_integration(hass, domain).version
    except (IntegrationNotLoaded, KeyError):  # not loaded (yet): the version is unknown
        return None
    return None if version is None else str(version)


def writes_on_change_only(hass: HomeAssistant, platform: str) -> bool:
    """Whether `platform`'s loaded release writes only on change (see `WRITES_ON_CHANGE_ONLY`): a listed integration
    whose release does not, or cannot be read to, write on every poll."""
    if platform not in WRITES_ON_CHANGE_ONLY:
        return False
    every_poll = _WRITES_EVERY_POLL.get(platform)
    return every_poll is None or not every_poll(_integration_version(hass, platform))

#: The longest a value may sit still and still count as current on its heartbeat (s): a stuck register ends as stale.
STEADY_CAP_S: Final = 900.0

#: Per domain: the keys of the battery's own power, kept current on a heartbeat however long they hold still (see the
#: module). Only these: every reading the site's measurement is made of keeps `STEADY_CAP_S`.
_UNCAPPED_KEYS: Final[dict[str, frozenset[str]]] = {
    "ef_powerocean_tcpmodbus": frozenset({"battery_power"}),
}

#: Per domain: the keys of the plant's own solar power, kept current on a heartbeat however long they hold still, but
#: only at exactly 0 and while the sun is below the horizon at the home (see the module): EcoFlow's `solar_power`
#: (40523), the hardware test's sun after dark. In daylight, or at any other value, `STEADY_CAP_S` stands.
_NIGHT_ZERO_KEYS: Final[dict[str, frozenset[str]]] = {
    "ef_powerocean_tcpmodbus": frozenset({"solar_power"}),
}

#: Per domain: for a reading's key (its unique id after `<config entry id>_`), the keys of its heartbeats. A key in
#: the first part of a row takes that row's heartbeats; any other key takes the `None` row's. EcoFlow: the AC
#: voltages, in 0.01 V, which the integration's own frozen-reading check holds to move on every poll of a live
#: inverter. The external meter's grid currents beat with that meter's own voltages (the same register block, the
#: same meter), every other reading with the inverter's.
_HEARTBEAT_KEYS: Final[dict[str, tuple[tuple[frozenset[str] | None, tuple[str, ...]], ...]]] = {
    "ef_powerocean_tcpmodbus": (
        (
            frozenset({"grid_current_l1", "grid_current_l2", "grid_current_l3"}),
            ("grid_voltage_l1", "grid_voltage_l2", "grid_voltage_l3"),
        ),
        (None, ("voltage_l1", "voltage_l2", "voltage_l3")),
    ),
}


#: `hass.data` key: per owner (a site's config entry id), the heartbeat entities its listener is subscribed to.
_LISTENED_KEY: Final = "spotnav_steady_heartbeats_listened"


def listen_heartbeats(hass: HomeAssistant, owner: str, entity_ids: Iterable[str]) -> Callable[[], None]:
    """Note that `owner`'s listener is subscribed to `entity_ids` (see the module); the returned callable forgets
    them again, with the listener."""
    listened: dict[str, frozenset[str]] = hass.data.setdefault(_LISTENED_KEY, {})
    ids = frozenset(entity_ids)
    listened[owner] = ids

    def _forget() -> None:
        if listened.get(owner) is ids:
            del listened[owner]

    return _forget


def _listened(hass: HomeAssistant) -> frozenset[str]:
    listened: dict[str, frozenset[str]] = hass.data.get(_LISTENED_KEY) or {}
    return frozenset().union(*listened.values())


@dataclass(frozen=True, slots=True)
class SteadyHeartbeat:
    """The heartbeat a steady reading was taken as current on: its entity and its newest report."""

    entity_id: str
    reported: datetime


def _unusable(state: Any) -> bool:
    return state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def _heartbeat_keys(platform: str, key: str) -> tuple[str, ...]:
    for keys, heartbeats in _HEARTBEAT_KEYS.get(platform, ()):
        if keys is None or key in keys:
            return heartbeats
    return ()


def _key(entry: er.RegistryEntry) -> str | None:
    """The integration's key of a registry entry: its unique id after `<config entry id>_`, else `None`."""
    prefix = f"{entry.config_entry_id}_"
    if not entry.config_entry_id or not entry.unique_id.startswith(prefix):
        return None
    return entry.unique_id[len(prefix):]


def sun_below_horizon(hass: HomeAssistant, now: datetime) -> bool:
    """Whether the sun is below the horizon at Home Assistant's location now (its elevation under 0,
    `sun_geometry.sun`); false when the location is not known, so a reading that needs the night keeps its cap."""
    lat, lon = hass.config.latitude, hass.config.longitude
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or isinstance(lat, bool) or (
        isinstance(lon, bool) or not math.isfinite(lat) or not math.isfinite(lon)
    ):
        return False
    cos_zenith, _azimuth = sun(now, float(lat), float(lon))
    return cos_zenith < 0.0


def _exactly_zero(state: Any) -> bool:
    try:
        return float(state.state) == 0.0
    except (TypeError, ValueError):  # not a number: never exactly 0
        return False


def _capped(hass: HomeAssistant, state: Any, now: datetime) -> bool:
    """Whether a steady reading `state` counts as current only up to `STEADY_CAP_S`: all but the keys in
    `_UNCAPPED_KEYS`, and those in `_NIGHT_ZERO_KEYS` at exactly 0 after sunset (and anything unknown)."""
    entry = er.async_get(hass).async_get(state.entity_id)
    if entry is None:
        return True
    key = _key(entry)
    if key in _UNCAPPED_KEYS.get(entry.platform, frozenset()):
        return False
    night_zero = key in _NIGHT_ZERO_KEYS.get(entry.platform, frozenset())
    return not (night_zero and _exactly_zero(state) and sun_below_horizon(hass, now))


def heartbeat_entity_ids(hass: HomeAssistant, entity_id: str) -> tuple[str, ...]:
    """The heartbeat entities of `entity_id` (see the module): none unless its integration is in
    `WRITES_ON_CHANGE_ONLY`, its loaded release writes only on change (`writes_on_change_only`) and a heartbeat of
    it is registered."""
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    if entry is None or not entry.config_entry_id or not writes_on_change_only(hass, entry.platform):
        return ()
    prefix = f"{entry.config_entry_id}_"
    if not entry.unique_id.startswith(prefix):
        return ()
    found: list[str] = []
    for key in _heartbeat_keys(entry.platform, entry.unique_id[len(prefix):]):
        heartbeat = registry.async_get_entity_id(entry.domain, entry.platform, prefix + key)
        if heartbeat is not None and heartbeat != entity_id:
            found.append(heartbeat)
    return tuple(found)


def steady_heartbeat(hass: HomeAssistant, state: Any, now: datetime | None = None) -> SteadyHeartbeat | None:
    """The heartbeat that keeps `state` current (see the module), `None` when none does: the newest-reported
    available one a listener is subscribed to (`listen_heartbeats`), only when it reported after the reading itself
    last did."""
    if _unusable(state):
        return None
    now = now or dt_util.utcnow()
    if (now - state.last_updated).total_seconds() > STEADY_CAP_S and _capped(hass, state, now):
        return None
    listened = _listened(hass)
    heartbeats = [entity_id for entity_id in heartbeat_entity_ids(hass, state.entity_id) if entity_id in listened]
    if not heartbeats:
        return None
    entry = er.async_get(hass).async_get(state.entity_id)
    config_entry = None if entry is None or not entry.config_entry_id else (
        hass.config_entries.async_get_entry(entry.config_entry_id)
    )
    if config_entry is None or config_entry.state is not ConfigEntryState.LOADED:
        return None
    own = getattr(state, "last_reported", None) or state.last_updated
    best: SteadyHeartbeat | None = None
    for heartbeat_id in heartbeats:
        beat = hass.states.get(heartbeat_id)
        if beat is None or _unusable(beat):
            continue
        reported = getattr(beat, "last_reported", None) or beat.last_updated
        if reported > own and reported <= now and (best is None or reported > best.reported):
            best = SteadyHeartbeat(heartbeat_id, reported)
    return best


def report_age_s(hass: HomeAssistant, state: Any, now: datetime | None = None) -> float | None:
    """Seconds since Home Assistant last heard from the entity of `state`, changed or not (`last_reported`), or for a
    steady reading of an integration in `WRITES_ON_CHANGE_ONLY` since its heartbeat last moved (see the module);
    `None` when the core does not stamp `last_reported`. The one report age the site and the battery judge by."""
    last_reported = getattr(state, "last_reported", None)
    if last_reported is None:
        return None
    now = now or dt_util.utcnow()
    age = (now - last_reported).total_seconds()
    heartbeat = steady_heartbeat(hass, state, now)
    if heartbeat is None:
        return age
    return min(age, (now - heartbeat.reported).total_seconds())


def steady_readings(hass: HomeAssistant, entity_ids: list[str], now: datetime | None = None) -> dict[str, Any]:
    """For the diagnostics: each of `entity_ids` that counts as current on a heartbeat now, with the heartbeat, its
    age and the reading's value age (s)."""
    now = now or dt_util.utcnow()
    found: dict[str, Any] = {}
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        heartbeat = steady_heartbeat(hass, state, now)
        if heartbeat is None or state is None:
            continue
        found[entity_id] = {
            "heartbeat": heartbeat.entity_id,
            "heartbeat_age_s": round((now - heartbeat.reported).total_seconds(), 1),
            "value_age_s": round((now - state.last_updated).total_seconds(), 1),
        }
    return found
