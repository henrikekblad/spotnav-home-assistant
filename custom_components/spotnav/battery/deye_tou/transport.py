"""The time-of-use path's reads and writes through `solarman`'s own services (`solarman.read_holding_registers`,
`solarman.write_multiple_registers`: FC3 and FC16 on the inverter the device id names; ha-solarman `services.py`,
read 2026-12-03). The services are registered when the integration loads, the read answers `{address: value}`
(keys may come back as strings), and neither compares before writing: `owner.py` does that. Only `solarman`: the
kellerza add-on's MQTT entities have no raw register service and its single phase definitions no weekday bits, so a
plant read through it is refused (`needs_solarman`)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .owner import TouIOError

DOMAIN: Final = "solarman"
READ_SERVICE: Final = "read_holding_registers"
WRITE_SERVICE: Final = "write_multiple_registers"
#: The longest one call may take (s): the logger is a small device on Wi-Fi.
CALL_TIMEOUT_S: Final = 20.0


def solarman_device(hass: HomeAssistant, entity_id: str | None) -> tuple[str | None, str | None]:
    """The device id behind a battery entity read through `solarman`, or why there is none (`needs_solarman`: an
    entity of another integration, the kellerza add-on's MQTT; `device_unknown`)."""
    if entity_id is None:
        return None, "device_unknown"
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.device_id is None:
        return None, "device_unknown"
    if entry.platform != DOMAIN:
        return None, "needs_solarman"
    if dr.async_get(hass).async_get(entry.device_id) is None:
        return None, "device_unknown"
    if not hass.services.has_service(DOMAIN, WRITE_SERVICE) or not hass.services.has_service(DOMAIN, READ_SERVICE):
        return None, "solarman_services_missing"
    return entry.device_id, None


def _words(response: Any, address: int, count: int) -> dict[int, int]:
    """The service's answer as `{register: word}`: a mapping keyed by address (int or text), possibly inside a
    `response` key; every register asked for must be there."""
    if isinstance(response, Mapping) and isinstance(response.get("response"), Mapping):
        response = response["response"]
    if not isinstance(response, Mapping):
        raise TouIOError("no answer")
    out: dict[int, int] = {}
    for key, value in response.items():
        try:
            register, word = int(key), int(value)
        except (TypeError, ValueError):
            continue
        out[register] = word & 0xFFFF
    missing = [register for register in range(address, address + count) if register not in out]
    if missing:
        raise TouIOError(f"registers missing: {missing[:3]}")
    return out


class SolarmanTransport:
    """`owner.Transport` over `solarman`'s services for one device."""

    def __init__(self, hass: HomeAssistant, device_id: str) -> None:
        self.hass = hass
        self.device_id = device_id

    async def read(self, address: int, count: int) -> dict[int, int]:
        try:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                response = await self.hass.services.async_call(
                    DOMAIN, READ_SERVICE, {"device": self.device_id, "address": address, "count": count},
                    blocking=True, return_response=True,
                )
        except Exception as err:  # noqa: BLE001 - every failure of the call is a read not made
            raise TouIOError(f"read {address}+{count}: {type(err).__name__}") from err
        return _words(response, address, count)

    async def write(self, address: int, values: tuple[int, ...]) -> None:
        try:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                await self.hass.services.async_call(
                    DOMAIN, WRITE_SERVICE, {"device": self.device_id, "address": address, "values": list(values)},
                    blocking=True,
                )
        except Exception as err:  # noqa: BLE001 - every failure of the call is a write not made
            raise TouIOError(f"write {address}: {type(err).__name__}") from err

