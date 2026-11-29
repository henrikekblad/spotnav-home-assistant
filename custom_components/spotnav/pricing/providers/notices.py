"""What an area's price source is, and the one thing the person can do when it has none they can keep.

The choice itself is [choose_provider] (`providers/__init__.py`): Home Assistant's PVPC integration for Spain's
PVPC, the Octopus Energy integration's rates for a Great Britain region, the Zonneplan integration's tariff for
the Zonneplan area, Home Assistant's Nord Pool integration for an area Nord Pool trades, Home Assistant's OMIE
integration for Spain's and Portugal's day-ahead areas, the person's ENTSO-E key for an area the platform publishes. An area that
gets none of these has no source: nothing is fetched for it (the SpotNav relay delivers no prices since 2.0), so it
carries a **notice** naming the action that gives it one ([source_notice]). Nothing else is a notice: a source
that is there but failing (Nord Pool unreachable, ENTSO-E asking to wait) stays what it is today, `stale` or
`degraded`, because there is nothing to do but wait.

| Area | State | Notice |
|---|---|---|
| any | a price sensor picked for it, there or not | none |
| PVPC | a `pvpc_hourly_pricing` entry loaded | none |
| PVPC | an entry, not loaded | `pvpc_not_loaded` |
| PVPC | no entry | `add_pvpc` |
| GB region | an import meter in the region | none |
| GB region | an import meter in one other region, read for it | `octopus_region_mismatch` `{region}` |
| GB region | an `octopus_energy` entry, not loaded | `octopus_not_loaded` |
| GB region | the integration loaded, no import meter for the region | `octopus_no_agile` |
| GB region | no entry | `add_octopus` |
| Zonneplan | a `zonneplan_one` entry loaded, its tariff sensor there | none |
| Zonneplan | an entry, not loaded | `zonneplan_not_loaded` |
| Zonneplan | the integration loaded, no enabled tariff sensor | `zonneplan_no_tariff` |
| Zonneplan | no entry | `add_zonneplan` |
| another area of Zonneplan's country (NL) | a source of its own, a `zonneplan_one` entry loaded | `zonneplan_area` |
| Nord Pool area | a `nordpool` entry loaded with the `get_prices_for_date` action, or a usable ENTSO-E key | none |
| Nord Pool area | a `nordpool` entry loaded without the action (Nord Pool from HACS), no usable key | `nordpool_custom` |
| Nord Pool area | a `nordpool` entry, not loaded | `nordpool_not_loaded` |
| Nord Pool area | no entry, or the HACS one, the ENTSO-E key rejected | `entsoe_key_rejected` |
| Nord Pool area | no entry, no key | `add_nordpool` |
| OMIE area (ES, PT) | an `omie` entry loaded with its `get_prices_for_date` action | none |
| OMIE area (ES, PT) | otherwise | as an ENTSO-E area |
| a supplier's own tariff area (`NL-EASYENERGY`, the Tibber areas) | its integration loaded with its price action (Tibber: a home priced in the area's currency) | none |
| a supplier's own tariff area | no entry of its integration | `add_supplier` `{integration, domain}` |
| a supplier's own tariff area | an entry, not loaded or without what SpotNav reads | `supplier_not_ready` `{integration, domain}` |
| NL | an `energyzero` entry loaded with its `get_energy_prices` action (Home Assistant 2026.10 on) | none |
| ENTSO-E area | a usable key | none |
| ENTSO-E area | the key rejected | `entsoe_key_rejected` |
| ENTSO-E area | no key | `add_entsoe_key` |
| any other | | `source_missing` |

`zonneplan_area` is a hint beside a source: Zonneplan is set up, so the person likely pays its tariff, and the area
that holds it (`NL-ZONNEPLAN`) is a choice away. It shows only while NL has a working source of its own (no notice
of its own); without one NL's own notice comes first (`add_nordpool`, ...), the action that gives it prices and the
one its Repairs issue points to. It goes with the integration.

The notice shows as soon as the area has no source, also while it still holds today's prices (kept from before
2.0); only the Repairs issue waits for prices to have stopped (`price_device.py`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, Literal

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

#: A config entry of an integration a provider reads: loaded, there but not loaded (failed, disabled, still
#: starting), or none. `custom` is only for `nordpool`: an entry is loaded but the integration is not Home
#: Assistant's own (Nord Pool from HACS has the same domain and no `get_prices_for_date` action).
EntryState = Literal["loaded", "not_loaded", "none", "custom"]

#: The action SpotNav reads Nord Pool's prices through; Home Assistant's own integration registers it.
NORDPOOL_DOMAIN: Final = "nordpool"
NORDPOOL_ACTION: Final = "get_prices_for_date"

#: An ENTSO-E key: none stored, or the stored key's state.
KeyState = Literal["none", "ok", "unchecked", "rejected"]

#: Every notice code, in the order of the table above.
NOTICE_CODES: Final = (
    "pvpc_not_loaded",
    "add_pvpc",
    "octopus_region_mismatch",
    "octopus_not_loaded",
    "octopus_no_agile",
    "add_octopus",
    "zonneplan_not_loaded",
    "zonneplan_no_tariff",
    "add_zonneplan",
    "zonneplan_area",
    "add_supplier",
    "supplier_not_ready",
    "nordpool_not_loaded",
    "nordpool_custom",
    "entsoe_key_rejected",
    "add_nordpool",
    "add_entsoe_key",
    "source_missing",
)
#: The notices that name their integration themselves (`params`), for a supplier's own tariff area.
SUPPLIER_NOTICES: Final = frozenset({"add_supplier", "supplier_not_ready"})
NoticeCode = Literal[
    "pvpc_not_loaded",
    "add_pvpc",
    "octopus_region_mismatch",
    "octopus_not_loaded",
    "octopus_no_agile",
    "add_octopus",
    "zonneplan_not_loaded",
    "zonneplan_no_tariff",
    "add_zonneplan",
    "zonneplan_area",
    "add_supplier",
    "supplier_not_ready",
    "nordpool_not_loaded",
    "nordpool_custom",
    "entsoe_key_rejected",
    "add_nordpool",
    "add_entsoe_key",
    "source_missing",
]


@dataclass(frozen=True, slots=True)
class SourceFacts:
    """What decides an area's source and notice, read at one moment."""

    nordpool_route: bool = False
    nordpool_entry: EntryState = "none"
    entsoe_route: bool = False
    entsoe_key: KeyState = "none"
    pvpc_route: bool = False
    pvpc_entry: EntryState = "none"
    octopus_route: bool = False
    octopus_entry: EntryState = "none"
    #: Whether an import meter's rates are read for the area (its own region's, or the only region's).
    octopus_meter: bool = False
    #: The meter's region when it is not the area's own.
    octopus_region: str | None = None
    zonneplan_route: bool = False
    zonneplan_entry: EntryState = "none"
    #: Whether a loaded entry's enabled tariff sensor is there for the area.
    zonneplan_tariff: bool = False
    #: Whether the area is another area of Zonneplan's country while a `zonneplan_one` entry is loaded.
    zonneplan_elsewhere: bool = False
    #: Whether the area is priced by OMIE (ES, PT), and whether Home Assistant's OMIE is there to ask.
    omie_route: bool = False
    omie_ready: bool = False
    #: Whether Home Assistant's EnergyZero is there to ask for the area (NL).
    energyzero_ready: bool = False
    #: The supplier's integration where the area is its own tariff, read through that integration's action
    #: (easyEnergy's, Tibber's): its name and domain, its entry, and whether it is there to ask.
    supplier: tuple[str, str] | None = None
    supplier_entry: EntryState = "none"
    supplier_ready: bool = False
    #: Whether the person picked a sensor for the area.
    price_sensor: bool = False


@dataclass(frozen=True, slots=True)
class ProviderNotice:
    """One notice: a stable code and its parameters (plain strings)."""

    code: NoticeCode
    params: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "params": dict(self.params)}


@dataclass(frozen=True, slots=True)
class SourceStatus:
    """An area's price source now: the provider's key, name and address (`None` with no source at all), and the
    notice (`None` when there is nothing to do)."""

    key: str | None
    name: str | None
    url: str | None
    notice: ProviderNotice | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "url": self.url,
            "notice": None if self.notice is None else self.notice.as_dict(),
        }


def source_notice(facts: SourceFacts) -> ProviderNotice | None:
    """The table of the module, row by row: the area's own notice, else the Zonneplan hint."""
    own = _own_notice(facts)
    if own is None and facts.zonneplan_elsewhere:
        return ProviderNotice("zonneplan_area")
    return own


def _own_notice(facts: SourceFacts) -> ProviderNotice | None:
    """The notice that gives the area a source of its own, `None` when it has one."""
    if facts.price_sensor:
        return None
    if facts.pvpc_route:
        if facts.pvpc_entry == "loaded":
            return None
        return ProviderNotice("pvpc_not_loaded" if facts.pvpc_entry == "not_loaded" else "add_pvpc")
    if facts.octopus_route:
        if facts.octopus_meter:
            if facts.octopus_region is None:
                return None
            return ProviderNotice("octopus_region_mismatch", MappingProxyType({"region": facts.octopus_region}))
        if facts.octopus_entry == "not_loaded":
            return ProviderNotice("octopus_not_loaded")
        if facts.octopus_entry == "loaded":
            return ProviderNotice("octopus_no_agile")
        return ProviderNotice("add_octopus")
    if facts.zonneplan_route:
        if facts.zonneplan_tariff:
            return None
        if facts.zonneplan_entry == "not_loaded":
            return ProviderNotice("zonneplan_not_loaded")
        if facts.zonneplan_entry == "loaded":
            return ProviderNotice("zonneplan_no_tariff")
        return ProviderNotice("add_zonneplan")
    if facts.supplier is not None:
        if facts.supplier_ready:
            return None
        name, domain = facts.supplier
        return ProviderNotice(
            "add_supplier" if facts.supplier_entry == "none" else "supplier_not_ready",
            MappingProxyType({"integration": name, "domain": domain}),
        )
    if (facts.omie_route and facts.omie_ready) or facts.energyzero_ready:
        return None
    key_usable = facts.entsoe_route and facts.entsoe_key in ("ok", "unchecked")
    if facts.nordpool_route:
        if facts.nordpool_entry == "loaded" or key_usable:
            return None
        if facts.nordpool_entry == "not_loaded":
            return ProviderNotice("nordpool_not_loaded")
        if facts.entsoe_route and facts.entsoe_key == "rejected":
            return ProviderNotice("entsoe_key_rejected")
        if facts.nordpool_entry == "custom":
            return ProviderNotice("nordpool_custom")
        return ProviderNotice("add_nordpool")
    if facts.entsoe_route:
        if key_usable:
            return None
        return ProviderNotice("entsoe_key_rejected" if facts.entsoe_key == "rejected" else "add_entsoe_key")
    return ProviderNotice("source_missing")


def entry_state(hass: HomeAssistant | None, domain: str) -> EntryState:
    """Whether an integration has a loaded config entry, one that is not loaded, or none. A loaded `nordpool` entry
    without its `get_prices_for_date` action is `custom`: Nord Pool from HACS, which replaces Home Assistant's."""
    if hass is None:
        return "none"
    entries = hass.config_entries.async_entries(domain)
    if not entries:
        return "none"
    if not any(entry.state is ConfigEntryState.LOADED for entry in entries):
        return "not_loaded"
    if domain == NORDPOOL_DOMAIN and not hass.services.has_service(NORDPOOL_DOMAIN, NORDPOOL_ACTION):
        return "custom"
    return "loaded"


def nordpool_loaded(hass: HomeAssistant) -> bool:
    """Whether Home Assistant's own Nord Pool counts as there: an entry loaded and its action registered."""
    return entry_state(hass, NORDPOOL_DOMAIN) == "loaded"
