"""Waking a car for a reading: the one opt-in exception to "never wake the car" (`vehicle_refresh.py`).

A car's integration often answers `homeassistant.update_entity` from its cloud's cache, and a sleeping car's cache
can be hours old (an EV6 on kia_uvo read 86 % for a car that had been full at 100 % for hours). A person may turn
on "Wake the car for a reading" for one car (`vehicle_properties.KEY_WAKE`, off by default); SpotNav then asks the
car itself to report, through its integration's own wake, at the two moments a charge's end waits for the car's
level: the target's confirmation (only an estimate says the target is reached) and a plan charge the car ended by
itself (`car_ended_waiting`); and when a plan's window the car took nothing in rests on a level read before it
(`planning/no_draw_wake.py`, once per plug-in). Never on a person's own Refresh, never anywhere else.

Which integrations: only those whose wake was read in their own source (`WAKE_METHODS`). An integration not in it
offers no wake, and the car's settings show no row for it, unless it has a fresh read (below).

How often: at most once per occasion (one charge's end) and never within `WAKE_MIN_INTERVAL_S` of the last wake of
the same car, whatever the result. The last wake is stored (`DECISION_DOMAIN_VEHICLE_WAKE`) before the call is
made, so a restart, or a restart loop, cannot wake the car again inside the interval. It is also what diagnostics
show: when, through which integration, and the result.

Never an error: a wake that fails, times out or cannot be made is logged and noted; SpotNav's own decisions go on
from whatever reading comes (the estimate with its margin, as without a wake).

**The fresh read at a plug-in** (`async_fresh_read`) goes under the same setting. A car just plugged in is told by
its own plug sensor, and an integration that polls seldom answers `homeassistant.update_entity` from what it has
inside its interval (tesla_custom: 660 s), so the sensor that would decide is minutes old and the question goes to
the phone. Where the integration has a fresh read of its own (`FRESH_READ_METHODS`) the identification asks it at a
plug-in the charger reported (`identification.py`), once per car per plug-in and inside the same
`WAKE_MIN_INTERVAL_S`, kept in the same record as a wake, so a wake and a fresh read space each other. That read
wakes a car that sleeps, so who is asked is decided by the setting (`fresh_read_skip`): a car that opted in is
asked whatever it reads; a car that did not is asked only while its asleep sensor reads awake from a change SpotNav
saw happen since Home Assistant started (`identification_changes`), so an "awake" that is only left over from
before never wakes it.

The same read is asked once more in a plug-in when the car that was chosen says itself that its plug went out
(`OCCASION_PLUG_OUT`, `identification.chosen_car_out`): the charger reported nothing then, the car did. The same
rules hold: who is asked, one read per occasion, and `WAKE_MIN_INTERVAL_S` since the car's last wake or read.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..runtime import domain_data
from .discovery_decisions import DECISION_DOMAIN_VEHICLE_WAKE
from .vehicle_discovery import vehicle_reading_entity_ids, vehicle_soc_entity_id
from .vehicle_properties import stored_properties


_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WakeMethod:
    """How one integration wakes a car: a service called with the car's `device_id`, or the car's own wake
    button (`button.press` on the device's button whose translation key is `button_key`, or whose unique id ends in
    it)."""

    service: tuple[str, str] | None = None
    button_key: str | None = None


#: The integrations whose wake was read in their source, and nothing else:
#: * `kia_uvo` (Hyundai-Kia-Connect/kia_uvo, `services.yaml` and `services.py` at v3.17.0): `force_update` with an
#:   optional `device_id`, which picks the account's coordinator and asks the cars of that account to report
#:   (`force_refresh_all_vehicles_states`), then publishes the answer.
#: * `tesla_fleet`, `teslemetry`, `tessie` (Home Assistant core, `button.py`): a "wake" button per car
#:   (unique id `<vin>-wake`, translation key `wake`) that wakes the car; the integration's next read of the car
#:   (asked straight after, `vehicle_refresh`) then reports it awake.
#: * `tesla_custom` (alandtse/tesla, `button.py` at v3.28.2): the car's "Force data update" button, which is its
#:   fresh read at a plug-in too (`FRESH_READ_METHODS`, where its source is told). It wakes a car that sleeps and
#:   reads it, so the one button serves both and the setting means for this car what it means for the others.
WAKE_METHODS: Final[dict[str, WakeMethod]] = {
    "kia_uvo": WakeMethod(service=("kia_uvo", "force_update")),
    "tesla_fleet": WakeMethod(button_key="wake"),
    "teslemetry": WakeMethod(button_key="wake"),
    "tessie": WakeMethod(button_key="wake"),
    "tesla_custom": WakeMethod(button_key="force_data_update"),
}


@dataclass(frozen=True, slots=True)
class FreshReadMethod:
    """How one integration reads a car now, between its own polls: the car's button (`button.press` on the device's
    button with the key `button_key`), and the car's binary sensors that say whether that read would wake it:
    `asleep_key` (on: the car sleeps) and, where the integration has one, `online_key` (on: the car answers; a car
    that reads neither asleep nor online is out of reach, which is not awake)."""

    button_key: str
    asleep_key: str
    online_key: str | None = None


#: The integrations whose own fresh read was read in their source, and nothing else:
#: * `tesla_custom` (alandtse/tesla, `button.py`, `binary_sensor.py` and `base.py` at v3.28.2): a "Force data
#:   update" button per car (unique id `<vin>_force_data_update`, no translation key) that calls
#:   `update_controller(wake_if_asleep=True, force=True)`: it reads the car now, and wakes one that sleeps. Its
#:   `asleep` binary sensor is on while the car's state is "asleep" and its `online` one while it is "online"; a car
#:   out of reach ("offline") reads off on both.
FRESH_READ_METHODS: Final[dict[str, FreshReadMethod]] = {
    "tesla_custom": FreshReadMethod(button_key="force_data_update", asleep_key="asleep", online_key="online"),
}

#: Minimum time between two wakes of one car, whatever started them and whatever they answered. A charge's end
#: needs one answer; half an hour keeps a target's re-asks, a car ending the charge shortly after and a restart
#: from waking it again, and stays far inside the makers' daily request limits (kia_uvo: some 30 a day in Europe).
WAKE_MIN_INTERVAL_S: Final = 30 * 60.0

#: How long a wake is waited for before it counts as timed out. A car answers in one to three minutes; five keeps
#: the re-read that follows inside the target's wait for an asked reading (`target_stop.ESTIMATE_CONFIRM_WAIT_S`,
#: ten minutes), so a woken car's level still decides the stop.
WAKE_TIMEOUT_S: Final = 5 * 60.0

#: Results, as stored and shown in diagnostics.
RESULT_ASKED: Final = "asked"  # the call was made and has not answered (or Home Assistant stopped meanwhile)
RESULT_OK: Final = "ok"
RESULT_FAILED: Final = "failed"
RESULT_TIMEOUT: Final = "timeout"
#: Results of a wake not made (not stored).
SKIP_OFF: Final = "off"
SKIP_UNSUPPORTED: Final = "unsupported"
SKIP_TOO_SOON: Final = "too_soon"
SKIP_SAME_OCCASION: Final = "same_occasion"
SKIP_BUSY: Final = "busy"
#: Results of a fresh read at a plug-in not asked (`fresh_read_skip`; not stored).
SKIP_NOT_REPORTED: Final = "not_reported"  # the plug-in was not the charger's own report
SKIP_NOT_AWAKE: Final = "not_awake"  # the car did not opt in and does not read awake
SKIP_STALE_AWAKE: Final = "stale_awake"  # it reads awake, but from no change seen since Home Assistant started

#: The occasion's prefix of a fresh read at a plug-in (`plug_in:<plugged in at>`), as the diagnostics show it.
OCCASION_PLUG_IN: Final = "plug_in"
#: And of the one asked when the car chosen at a plug-in reports its own plug out (`plug_out:<when it went out>`).
OCCASION_PLUG_OUT: Final = "plug_out"

_IN_FLIGHT: Final = "spotnav_vehicle_wake_in_flight"


@dataclass(frozen=True, slots=True)
class WakeTarget:
    """One car's wake as it would be made now: the integration, and the service call."""

    integration: str
    domain: str
    service: str
    data: dict[str, Any]


def _integration_of(hass: HomeAssistant, vehicle_id: str) -> str | None:
    """The integration the car's level comes from: its state-of-charge entity's platform, else that of the first of
    its reading entities owned by an integration in `WAKE_METHODS`."""
    registry = er.async_get(hass)
    soc = vehicle_soc_entity_id(hass, vehicle_id)
    entry = None if soc is None else registry.async_get(soc)
    if entry is not None:
        return entry.platform
    for entity_id in vehicle_reading_entity_ids(hass, vehicle_id) or ():
        other = registry.async_get(entity_id)
        if other is not None and other.platform in WAKE_METHODS:
            return other.platform
    return None


def wake_target(hass: HomeAssistant, vehicle_id: object) -> WakeTarget | None:
    """How this car would be woken, or `None` when its integration offers no wake SpotNav knows."""
    if not isinstance(vehicle_id, str) or not vehicle_id or dr.async_get(hass).async_get(vehicle_id) is None:
        return None
    integration = _integration_of(hass, vehicle_id)
    method = None if integration is None else WAKE_METHODS.get(integration)
    if integration is None or method is None:
        return None
    if method.service is not None:
        return WakeTarget(integration, method.service[0], method.service[1], {"device_id": vehicle_id})
    button = None if method.button_key is None else _car_entity(hass, vehicle_id, integration, "button", method.button_key)
    return None if button is None else WakeTarget(integration, "button", "press", {"entity_id": button})


def wake_supported(hass: HomeAssistant, vehicle_id: object) -> bool:
    """Whether this car's integration offers a wake or a fresh read SpotNav knows (the setting's row is shown only
    then). A car with a fresh read and no wake can opt in for the read at a plug-in; a charge's end wakes nothing
    through it (`wake_skip_reason`). No integration is so now: tesla_custom's read is its wake too."""
    return wake_target(hass, vehicle_id) is not None or fresh_read_target(hass, vehicle_id) is not None


def last_wake(hass: HomeAssistant, vehicle_id: str) -> dict[str, Any] | None:
    """The last wake of this car as stored: `{"at", "integration", "occasion", "result"}`, or `None`."""
    store = domain_data(hass).decision_store
    return None if store is None else store.confirmed_payload(DECISION_DOMAIN_VEHICLE_WAKE, vehicle_id)


def _last_at(record: dict[str, Any] | None) -> datetime | None:
    at = None if record is None else record.get("at")
    return dt_util.parse_datetime(at) if isinstance(at, str) else None


def wake_skip_reason(hass: HomeAssistant, vehicle_id: str, occasion: str) -> str | None:
    """Why this car is not woken for `occasion` now, or `None` when it may be."""
    if not stored_properties(hass, vehicle_id).wake_for_reading:
        return SKIP_OFF
    if wake_target(hass, vehicle_id) is None:
        return SKIP_UNSUPPORTED
    if vehicle_id in hass.data.setdefault(_IN_FLIGHT, set()):
        return SKIP_BUSY
    record = last_wake(hass, vehicle_id)
    if record is not None and record.get("occasion") == occasion:
        return SKIP_SAME_OCCASION
    last = _last_at(record)
    if last is not None and (dt_util.utcnow() - last).total_seconds() < WAKE_MIN_INTERVAL_S:
        return SKIP_TOO_SOON
    return None


async def _note(hass: HomeAssistant, vehicle_id: str, record: dict[str, Any]) -> None:
    store = domain_data(hass).decision_store
    if store is not None:
        await store.async_confirm(DECISION_DOMAIN_VEHICLE_WAKE, vehicle_id, record)


async def async_wake_vehicle(hass: HomeAssistant, vehicle_id: str, occasion: str) -> str:
    """Ask the car itself to report, when it may be (`wake_skip_reason`); return the result or the reason it was not.

    Never raises. The record is stored before the call so an interrupted wake still counts against the interval.
    """

    def decide() -> tuple[str | None, WakeTarget | None]:
        reason = wake_skip_reason(hass, vehicle_id, occasion)
        if reason is not None:
            if reason not in (SKIP_OFF, SKIP_UNSUPPORTED):
                _LOGGER.debug("Not waking a car for a reading: %s", reason)
            return reason, None
        return None, wake_target(hass, vehicle_id)

    return await _async_ask_car(hass, vehicle_id, occasion, decide, "Waking a car for a reading")


async def _async_ask_car(
    hass: HomeAssistant,
    vehicle_id: str,
    occasion: str,
    decide: Callable[[], tuple[str | None, WakeTarget | None]],
    what: str,
) -> str:
    """A wake or a fresh read (`what`, for the log): `decide` says why it is not made, or the call to make. Then the
    record is stored, the call made and its result stored. Never raises; returns the result or the reason."""
    try:
        reason, target = decide()
        if reason is not None:
            return reason
        assert target is not None
        in_flight: set[str] = hass.data.setdefault(_IN_FLIGHT, set())
        in_flight.add(vehicle_id)
    except Exception as err:  # noqa: BLE001 - a wake is never SpotNav's error
        _LOGGER.debug("%s could not be decided on: %s", what, type(err).__name__)
        return RESULT_FAILED
    record = {
        "at": dt_util.utcnow().isoformat(),
        "integration": target.integration,
        "occasion": occasion,
        "result": RESULT_ASKED,
    }
    try:
        await _note(hass, vehicle_id, record)
        _LOGGER.info("%s through %s", what, target.integration)
        try:
            async with asyncio.timeout(WAKE_TIMEOUT_S):
                await hass.services.async_call(target.domain, target.service, dict(target.data), blocking=True)
            result = RESULT_OK
        except TimeoutError:
            result = RESULT_TIMEOUT
        except Exception as err:  # noqa: BLE001 - another integration's failure is not ours to raise
            _LOGGER.info("%s through %s failed: %s", what, target.integration, type(err).__name__)
            result = RESULT_FAILED
        await _note(hass, vehicle_id, {**record, "result": result})
    except Exception as err:  # noqa: BLE001 - a wake is never SpotNav's error
        _LOGGER.debug("%s failed: %s", what, type(err).__name__)
        result = RESULT_FAILED
    finally:
        in_flight.discard(vehicle_id)
    if result == RESULT_TIMEOUT:
        _LOGGER.info("%s through %s did not answer within %.0f s", what, target.integration, WAKE_TIMEOUT_S)
    return result


# --------------------------------------------------------------------------- the fresh read at a plug-in


@dataclass(frozen=True, slots=True)
class FreshReadTarget:
    """One car's fresh read as it would be asked now: the integration, its button, and the car's asleep and online
    sensors (`None`: the car has none, or it is disabled)."""

    integration: str
    button: str
    asleep: str | None
    online: str | None


def _car_entity(hass: HomeAssistant, vehicle_id: str, integration: str, domain: str, key: str) -> str | None:
    """The car's own enabled entity of `integration` in `domain` whose translation key is `key`, or whose unique id
    ends in it (`<vin>-wake`, `<vin>_force_data_update`)."""
    for entry in er.async_entries_for_device(er.async_get(hass), vehicle_id):
        if (
            entry.domain == domain
            and entry.platform == integration
            and entry.disabled_by is None
            and (entry.translation_key == key or entry.unique_id.endswith((f"_{key}", f"-{key}")))
        ):
            return entry.entity_id
    return None


def fresh_read_target(
    hass: HomeAssistant, vehicle_id: object, integration: str | None = None
) -> FreshReadTarget | None:
    """How this car would be read afresh, or `None` when no integration of its device offers a fresh read SpotNav
    knows. With `integration`: only through that one (the one the car's plug sensor comes from, since the read is
    asked for that sensor)."""
    if not isinstance(vehicle_id, str) or not vehicle_id or dr.async_get(hass).async_get(vehicle_id) is None:
        return None
    for name, method in FRESH_READ_METHODS.items():
        if integration is not None and name != integration:
            continue
        button = _car_entity(hass, vehicle_id, name, "button", method.button_key)
        if button is None:
            continue
        online = method.online_key
        return FreshReadTarget(
            name,
            button,
            _car_entity(hass, vehicle_id, name, "binary_sensor", method.asleep_key),
            None if online is None else _car_entity(hass, vehicle_id, name, "binary_sensor", online),
        )
    return None


def reads_awake(asleep: str | None, online: str | None, *, has_online: bool) -> bool:
    """Whether a car reads awake by its integration's sensors (their states; `None`: no such entity): the asleep
    sensor says off and, for an integration that has an online sensor (`has_online`), that one says on. Anything
    else is not awake: asleep, out of reach, unavailable, or not known."""
    return asleep == STATE_OFF and (not has_online or online == STATE_ON)


def fresh_read_skip(
    *,
    reported: bool,
    supported: bool,
    opted_in: bool,
    awake: bool,
    awake_seen: bool,
    busy: bool,
    same_occasion: bool,
    since_last_s: float | None,
) -> str | None:
    """Why a car is not read afresh at a plug-in, or `None` when it may be (pure).

    * `reported`: the plug-in is the charger's own report. One seen at a restart, or made up for an unplug the
      charger never reported, asks nothing. The chosen car's own report that its plug went out counts as reported
      (`OCCASION_PLUG_OUT`).
    * `supported`: the car's plug sensor comes from an integration with a fresh read (`FRESH_READ_METHODS`), and the
      car has its button.
    * `opted_in`: "Wake the car for a reading" is on for the car. Then the read may wake it, as its wakes do.
    * A car that did not opt in is asked only when it reads `awake` (`reads_awake`) and `awake_seen`: its asleep
      sensor went to that reading in a change seen since Home Assistant started. A reading that was there at the
      start, or was written anew, may be a sleeping car's old one.
    * For every car: not while a wake or a read of it is under way (`busy`), once per plug-in (`same_occasion`), and
      never within `WAKE_MIN_INTERVAL_S` of its last wake or fresh read (`since_last_s`; `None`: there was none).
    """
    if not reported:
        return SKIP_NOT_REPORTED
    if not supported:
        return SKIP_UNSUPPORTED
    if not opted_in:
        if not awake:
            return SKIP_NOT_AWAKE
        if not awake_seen:
            return SKIP_STALE_AWAKE
    if busy:
        return SKIP_BUSY
    if same_occasion:
        return SKIP_SAME_OCCASION
    if since_last_s is not None and since_last_s < WAKE_MIN_INTERVAL_S:
        return SKIP_TOO_SOON
    return None


async def async_fresh_read(
    hass: HomeAssistant,
    vehicle_id: str,
    occasion: str,
    *,
    integration: str | None,
    reported: bool,
    changed: Callable[[State | None], datetime | None],
) -> str:
    """Ask the car's own integration to read the car now, at a plug-in or when the chosen car says its plug went
    out, when it may be (`fresh_read_skip`); return the result or the reason it was not asked.

    `integration`: the one the car's plug sensor comes from. `changed`: when an entity went to the value it holds,
    as seen happen since Home Assistant started, else `None` (`identification_changes.SourceChanges.changed`).

    Never raises. The record is a wake's (`last_wake`), stored before the call, so the read and the car's wakes keep
    `WAKE_MIN_INTERVAL_S` between them, across a restart too.
    """

    def decide() -> tuple[str | None, WakeTarget | None]:
        target = None if integration is None else fresh_read_target(hass, vehicle_id, integration)
        method = None if target is None else FRESH_READ_METHODS[target.integration]
        asleep = None if target is None or target.asleep is None else hass.states.get(target.asleep)
        online = None if target is None or target.online is None else hass.states.get(target.online)
        record = last_wake(hass, vehicle_id)
        last = _last_at(record)
        reason = fresh_read_skip(
            reported=reported,
            supported=target is not None,
            opted_in=stored_properties(hass, vehicle_id).wake_for_reading,
            awake=reads_awake(
                None if asleep is None else asleep.state,
                None if online is None else online.state,
                has_online=method is not None and method.online_key is not None,
            ),
            awake_seen=changed(asleep) is not None,
            busy=vehicle_id in hass.data.setdefault(_IN_FLIGHT, set()),
            same_occasion=record is not None and record.get("occasion") == occasion,
            since_last_s=None if last is None else (dt_util.utcnow() - last).total_seconds(),
        )
        if reason is not None:
            if reason not in (SKIP_NOT_REPORTED, SKIP_UNSUPPORTED):
                _LOGGER.debug("Not reading a car afresh at a plug-in: %s", reason)
            return reason, None
        assert target is not None
        return None, WakeTarget(target.integration, "button", "press", {"entity_id": target.button})

    return await _async_ask_car(hass, vehicle_id, occasion, decide, "Reading a car afresh at a plug-in")


def wake_diagnostics(hass: HomeAssistant) -> dict[str, Any]:
    """Every car's last wake, by vehicle id, with whether it is turned on and supported now. A fresh read at a
    plug-in is kept as the car's last wake too (its occasion begins with `OCCASION_PLUG_IN` or `OCCASION_PLUG_OUT`)."""
    store = domain_data(hass).decision_store
    if store is None:
        return {}
    out: dict[str, Any] = {}
    for vehicle_id in store.confirmed_ids(DECISION_DOMAIN_VEHICLE_WAKE):
        out[vehicle_id] = {
            "last": last_wake(hass, vehicle_id),
            "enabled": stored_properties(hass, vehicle_id).wake_for_reading,
            "supported": wake_supported(hass, vehicle_id),
        }
    return out
