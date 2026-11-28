"""Readings the charging controller validates: a current-limit entity's value and range, a stored current or percent,
the OCPP connector a charger's configuration names."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State

from ...const import (
    CONF_CHARGE_CONTROL,
    CONF_CURRENT_CONTROL,
    CONF_CURRENT_LIMIT_NONE,
    CONF_MODE,
    CONF_OCPP_CHARGE_POINT_ID,
    CONF_OCPP_CONNECTOR_ID,
    CONF_OCPP_TARGET_UNRESOLVED,
    CURRENT_CONTROL_CHANGE_CONFIGURATION,
    DEFAULT_MIN_CURRENT_A,
    MODE_OCPP,
)
from ...vehicles.ocpp_identity import OcppConnectorTarget, OcppCurrentControls, resolve_target
from .const import (
    ABSOLUTE_MAX_AMPS,
    ABSOLUTE_MIN_AMPS,
    CURRENT_RANGE_DEFAULT_MAX_A,
    CURRENT_RANGE_MIN_A,
    CURRENT_RANGE_SOURCE_CURRENT_LIMIT,
    CURRENT_RANGE_SOURCE_DEFAULT,
    CURRENT_RANGE_SOURCE_SESSION_LIMIT,
    CURRENT_RANGE_SOURCE_STATION_MAXIMUM,
    _AMPERE_UNITS,
)


# Parsing entity ids to find a connector lives in `ocpp_identity`: every OCPP path here
# is given an `OcppConnectorTarget` and none re-derives one from a current-slider entity id.


def ocpp_target_of(hass: HomeAssistant, config: Mapping[str, Any]) -> tuple[OcppConnectorTarget | None, str]:
    """The OCPP connector a charger's stored configuration commands, and where it came from (`stored`,
    the resolution's source, `unresolved`, or `""` for a charger that is not OCPP).

    Only OCPP entries (mode OCPP or the OCPP-only control strategy) need an identity; a generic charger
    keeps its `current_limit` model.
    """
    control = "" if config.get(CONF_CURRENT_LIMIT_NONE) else config.get(CONF_CURRENT_CONTROL) or ""
    if config.get(CONF_MODE) != MODE_OCPP and control != CURRENT_CONTROL_CHANGE_CONFIGURATION:
        return None, ""
    stored = _stored_ocpp_target(config)
    if stored is not None:
        return stored, "stored"
    if config.get(CONF_OCPP_TARGET_UNRESOLVED):
        return None, "unresolved"
    resolution = resolve_target(hass, charge_control=config[CONF_CHARGE_CONTROL])
    return resolution.target, resolution.source or "unresolved"


def _stored_ocpp_target(config: Mapping[str, Any]) -> OcppConnectorTarget | None:
    """The connector target the config entry stores, or `None` when none is usable.

    Trusted only in the exact shape this integration writes (non-empty charge point id, positive
    integer connector); a half-written target is treated as absent, since a guessed connector cannot be
    told from a correct one.
    """
    charge_point_id = config.get(CONF_OCPP_CHARGE_POINT_ID)
    connector_id = config.get(CONF_OCPP_CONNECTOR_ID)
    if not isinstance(charge_point_id, str) or not charge_point_id:
        return None
    if isinstance(connector_id, bool) or not isinstance(connector_id, int):
        return None
    if connector_id < 1:
        return None
    return OcppConnectorTarget(charge_point_id, connector_id)


def _safe_float(value: Any) -> float | None:
    """`value` as a finite float, or `None`: missing, non-numeric, `NaN`/`inf`, a string that
    raises `OverflowError`, or a `bool` (never a current reading).
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _validate_current_limit_state(state: State | None) -> int | None:
    """A current-limit entity's live state as validated whole amps, or `None`.

    The single source of truth for reading this entity. Accepted only when the entity exists and is not
    `unknown`/`unavailable`/empty, its unit is an explicit ampere unit, the state is a finite whole
    number (a fractional reading is rejected, never rounded), its parseable `min`/`max` attributes are
    respected, and the value is within `[ABSOLUTE_MIN_AMPS, ABSOLUTE_MAX_AMPS]`.
    """
    if state is None:
        return None
    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, "", None):
        return None
    unit = state.attributes.get("unit_of_measurement")
    if not unit or str(unit).strip().lower() not in _AMPERE_UNITS:
        return None
    value = _safe_float(state.state)
    if value is None:
        return None
    if value != int(value):
        return None
    amps = int(value)
    minimum = _safe_float(state.attributes.get("min"))
    maximum = _safe_float(state.attributes.get("max"))
    if minimum is not None and amps < minimum:
        return None
    if maximum is not None and amps > maximum:
        return None
    if not ABSOLUTE_MIN_AMPS <= amps <= ABSOLUTE_MAX_AMPS:
        return None
    return amps


async def power_start_retry_sleep(seconds: float) -> None:
    """The wait before a DC charger's session-start limit is written again (`_retry_power_start_write`); a test
    replaces it."""
    await asyncio.sleep(seconds)


def power_range(current: Any) -> dict[str, Any] | None:
    """`current_range` for a charger given a power (`sigenergy.PowerCurrent`), else `None`.

    Its bottom is the first whole ampere at or above the charger's lowest power (`PowerCurrent.min_a`: 2.17 A at
    400 V, so 3 A, 2.08 kW), not the 6 A pilot floor of an AC charger: the charging current a person sets is whole
    amperes in every transport, and every current at or above that one is a current the charger is written at. The
    top is never below the bottom."""
    from ..chargers.sigenergy import PowerCurrent  # noqa: PLC0415 - kept beside its only use

    if not isinstance(current, PowerCurrent):
        return None
    min_a = max(ABSOLUTE_MIN_AMPS, min(CURRENT_RANGE_MIN_A, math.ceil(current.min_a() - 1e-9)))
    maximum = current.max_a()
    if maximum is None:
        max_a, source = CURRENT_RANGE_DEFAULT_MAX_A, CURRENT_RANGE_SOURCE_DEFAULT
    else:
        max_a, source = max(min_a, min(int(ABSOLUTE_MAX_AMPS), maximum)), CURRENT_RANGE_SOURCE_CURRENT_LIMIT
    return {**current_range_dict(max_a, source), "min_a": min_a, "kw_per_a": round(current.kw_per_a(), 4)}


def current_range_dict(max_a: int, source: str) -> dict[str, Any]:
    """The dashboard's `current_range` block: `{min_a, max_a, source}`."""
    return {"min_a": CURRENT_RANGE_MIN_A, "max_a": max_a, "source": source}


def charger_current_range(
    hass: HomeAssistant,
    current_limit: str | None,
    controls: OcppCurrentControls | None,
    *,
    current_limit_none: bool = False,
) -> dict[str, Any]:
    """`ChargingController.current_range` from its parts: the lowest `max` stated by the current-limit
    number, the OCPP connector's session limit and the OCPP station maximum, else the everyday 32 A."""
    candidates: list[tuple[str | None, str]] = [(current_limit or None, CURRENT_RANGE_SOURCE_CURRENT_LIMIT)]
    if controls is not None:
        if not current_limit_none:
            candidates.append((controls.session_limit_entity, CURRENT_RANGE_SOURCE_SESSION_LIMIT))
        candidates.append((controls.station_maximum_entity, CURRENT_RANGE_SOURCE_STATION_MAXIMUM))
    lowest: tuple[int, str] | None = None
    for entity_id, source in candidates:
        if not entity_id:
            continue
        maximum = _charger_maximum_from_state(hass.states.get(entity_id))
        if maximum is not None and (lowest is None or maximum < lowest[0]):
            lowest = (maximum, source)
    if lowest is not None:
        return current_range_dict(*lowest)
    return current_range_dict(CURRENT_RANGE_DEFAULT_MAX_A, CURRENT_RANGE_SOURCE_DEFAULT)


def _charger_maximum_from_state(state: State | None) -> int | None:
    """The whole-amp ceiling a current entity states in its `max` attribute, or `None`.

    Same discipline as `_validate_current_limit_state` for the range (explicit ampere unit, finite,
    fractional maximum floored). The entity's value is not judged: an idle or unavailable entity still
    describes what it can be set to.
    """
    if state is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if not unit or str(unit).strip().lower() not in _AMPERE_UNITS:
        return None
    maximum = _safe_float(state.attributes.get("max"))
    if maximum is None:
        return None
    amps = int(math.floor(maximum))
    if not CURRENT_RANGE_MIN_A <= amps <= ABSOLUTE_MAX_AMPS:
        return None
    return amps


def _optional_percent(value: Any) -> float | None:
    """A stored percent (0..100) or `None`: storage is untrusted, anything else reads as not known."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= float(value) <= 100.0:
        return None
    return float(value)


def _validate_stored_amps(value: Any) -> int | float | None:
    """A value read back from storage as validated amps, or `None`: whole amps, or a DC charger's floor below the
    6 A of an AC charger, which need not be a whole ampere (`ChargingController.min_current_a`), kept to the
    hundredth. Any other fractional value is not one SpotNav writes, and is refused."""
    value = _safe_float(value)
    if value is None:
        return None
    if value != int(value) and not value < DEFAULT_MIN_CURRENT_A:
        return None
    amps: int | float = int(value) if value == int(value) else round(value, 2)
    if not ABSOLUTE_MIN_AMPS <= amps <= ABSOLUTE_MAX_AMPS:
        return None
    return amps
