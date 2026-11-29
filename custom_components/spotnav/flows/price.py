"""Adding and editing an electricity price: its area, then its three fees.

The fees mean what a charger's mean (`pricing/price_points.py`): nothing, the area's suggestion, or a
figure of the person's own, stored as `FiscalOverride`. A fee the area's published price already holds
is not asked for and is stored off. The area list is the relay catalogue the chargers use.

An electricity price's Configure also holds the installation's one ENTSO-E key (an optional password field, for the
whole installation, not this entry): left empty it keeps what is stored; a new key is checked with one request
before the fees step (`pricing/entsoe_key.py`) and a rejected one keeps the form open; with a key stored, a box
removes it. The key is never shown back, never put in the entry's data or options, and never logged.

Its fees step also holds the area's price sensor (an optional field), so it is the one of the area just chosen and
its VAT and fees, on or off by what its price holds, are answered beside it. It is stored with the fees when the flow
ends, never before: a flow left half-way changes nothing. A new sensor must be one that may be picked (`sensor_allowed`); the
one already picked is kept without a check, as it may only be down for now.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, selector
from homeassistant.setup import async_setup_component

from ..const import CONF_ENTRY_TYPE, CONF_PRICE_AREA, DOMAIN, ENTRY_TYPE_PRICE
from ..planning.auto_settings import AutoSettingsError, FiscalOverride
from ..planning.first_run import suggest_area
from ..pricing.entsoe_key import async_save_entsoe_key, ERROR_KEY_REJECTED
from ..pricing.price_points import (
    default_fee_mode,
    FEE_MANUAL,
    FEE_MODES,
    FEE_OFF,
    FEE_SUGGESTED,
    fee_mode,
    fee_override,
    included,
    overrides_from_data,
    suggestion,
)
from ..pricing.price_source import async_write_price_entry, default_price_title, FEE_COMPONENTS
from ..pricing.price_store import async_setup_price_store
from ..pricing.providers.price_sensor import readable
from ..pricing.relay_contract import AreaCatalogue, AreaEntry
from ..runtime import domain_data


_LOGGER = logging.getLogger(__name__)

#: The options form's fields for the installation's ENTSO-E key.
CONF_ENTSOE_KEY = "entsoe_key"
CONF_ENTSOE_KEY_REMOVE = "entsoe_key_remove"
#: The options form's field for a sensor whose attributes hold the area's prices (`pricing/providers/price_sensor.py`).
CONF_PRICE_SENSOR = "price_sensor"
ERROR_PRICE_SENSOR_UNREADABLE = "price_sensor_unreadable"

#: The largest fee a form accepts, in the area's minor unit per kWh (the charger's number allows the same).
MAX_FEE = 10000.0


def default_title(area_id: str) -> str:
    return default_price_title(area_id)


async def async_price_catalogue(hass: HomeAssistant) -> AreaCatalogue | None:
    """The relay's area list, fetched once if it is not held yet, or `None` when there is none.

    An electricity price can be the installation's first SpotNav entry, before the integration's own
    setup has created the price manager: that setup runs first (once; it is what any entry would start).
    """
    if domain_data(hass).price_refresh is None:
        await async_setup_component(hass, DOMAIN, {})
    manager = domain_data(hass).price_refresh
    if manager is None:
        return None
    try:
        await manager.async_ensure_catalogue()
    except Exception as err:  # noqa: BLE001 - no list is a reason to stop the flow, not to fail it
        _LOGGER.debug("The price area list could not be read: %s", err)
    return manager.catalogue_snapshot().catalogue


def area_schema(catalogue: AreaCatalogue, default: str | None) -> vol.Schema:
    options = [
        selector.SelectOptionDict(value=area.id, label=f"{area.id} – {area.name}") for area in catalogue.areas
    ]
    field = vol.Required(CONF_PRICE_AREA, default=default) if default else vol.Required(CONF_PRICE_AREA)
    return vol.Schema(
        {
            field: selector.SelectSelector(
                selector.SelectSelectorConfig(options=options, mode=selector.SelectSelectorMode.DROPDOWN)
            )
        }
    )


def price_init_schema(catalogue: AreaCatalogue, default: str | None, *, key_set: bool) -> vol.Schema:
    """The area, the optional ENTSO-E key (never prefilled) and, with a key stored, the box that removes it."""
    fields: dict[Any, Any] = dict(area_schema(catalogue, default).schema)
    fields[vol.Optional(CONF_ENTSOE_KEY)] = selector.TextSelector(
        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD, autocomplete="off")
    )
    if key_set:
        fields[vol.Optional(CONF_ENTSOE_KEY_REMOVE, default=False)] = selector.BooleanSelector()
    return vol.Schema(fields)


def _unit(area: AreaEntry, component: str) -> str:
    return "%" if component == "vat" else f"{area.minor_unit}/kWh"


def fee_placeholders(area: AreaEntry) -> dict[str, str]:
    """The area and each fee's suggestion as text for the form's description ("–" where there is none)."""
    placeholders = {"area": f"{area.id} – {area.name}"}
    for component in FEE_COMPONENTS:
        value = suggestion(area, component)
        if included(area, component):
            text = "✓"
        elif value is None:
            text = "–"
        else:
            text = f"{value:g} {_unit(area, component)}"
        placeholders[f"{component}_suggestion"] = text
    return placeholders


def fee_defaults(area: AreaEntry, stored: dict[str, Any] | None) -> dict[str, tuple[str, float | None]]:
    """Each fee's mode and figure to show: what is stored for this area, else the area's suggestion."""
    if stored is not None and stored.get(CONF_PRICE_AREA) == area.id:
        overrides = overrides_from_data(area.id, stored)
        return {
            component: (fee_mode(getattr(overrides, component)), getattr(overrides, component).value)
            for component in FEE_COMPONENTS
        }
    return {component: (default_fee_mode(area, component), None) for component in FEE_COMPONENTS}


def fees_schema(area: AreaEntry, defaults: dict[str, tuple[str, float | None]]) -> vol.Schema:
    fields: dict[Any, Any] = {}
    for component in FEE_COMPONENTS:
        if included(area, component):
            continue
        mode, value = defaults[component]
        fields[vol.Required(f"{component}_mode", default=mode)] = selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(FEE_MODES), translation_key="fee_mode", mode=selector.SelectSelectorMode.DROPDOWN
            )
        )
        key = vol.Optional(f"{component}_value", description={"suggested_value": value}) if value is not None else (
            vol.Optional(f"{component}_value")
        )
        fields[key] = selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=0,
                max=100 if component == "vat" else MAX_FEE,
                step="any",
                mode=selector.NumberSelectorMode.BOX,
                unit_of_measurement=_unit(area, component),
            )
        )
    return vol.Schema(fields)


def options_fees_schema(
    area: AreaEntry, defaults: dict[str, tuple[str, float | None]], sensor: Any
) -> vol.Schema:
    """The optional price sensor of the area, prefilled with [sensor], then its fees."""
    field = vol.Optional(CONF_PRICE_SENSOR, description={"suggested_value": sensor})
    picker = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
    return vol.Schema({field: picker, **fees_schema(area, defaults).schema})


def sensor_allowed(hass: HomeAssistant, entity_id: str, area: AreaEntry) -> bool:
    """Whether a sensor may be picked for the area: readable, and not one of SpotNav's own, which show the prices
    SpotNav holds and would wait for themselves."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and entry.platform == DOMAIN:
        return False
    return readable(hass.states.get(entity_id), area)


def parse_fees(area: AreaEntry, user_input: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """The stored fees from one form, or the errors that keep it open."""
    data: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for component in FEE_COMPONENTS:
        if included(area, component):
            data[component] = fee_override(FEE_OFF, None).as_dict()
            continue
        mode = user_input.get(f"{component}_mode", FEE_OFF)
        value = user_input.get(f"{component}_value")
        if mode == FEE_MANUAL and value is None:
            errors[f"{component}_value"] = "fee_value_required"
        elif mode == FEE_SUGGESTED and suggestion(area, component) is None:
            errors[f"{component}_mode"] = "fee_no_suggestion"
        data[component] = fee_override(mode, value).as_dict()
    return data, errors


def import_fees(area: AreaEntry, data: dict[str, Any]) -> dict[str, Any] | None:
    """The stored fees of an imported electricity price, judged as the form judges them, or `None` when one cannot
    be stored: unreadable, a suggestion the area lacks, or a figure outside the form's range. A fee the area's
    price already holds is stored off; an off fee keeps no figure (the form keeps none)."""
    fees: dict[str, Any] = {}
    for component in FEE_COMPONENTS:
        if included(area, component):
            fees[component] = fee_override(FEE_OFF, None).as_dict()
            continue
        try:
            stored = FiscalOverride.from_stored(data.get(component, fee_override(FEE_OFF, None).as_dict()), component)
        except AutoSettingsError:
            return None
        mode = fee_mode(stored)
        if mode == FEE_SUGGESTED and suggestion(area, component) is None:
            return None
        if mode == FEE_MANUAL and stored.value is not None and stored.value > (100 if component == "vat" else MAX_FEE):
            return None
        fees[component] = fee_override(mode, stored.value).as_dict()
    return fees


class PriceConfigSteps:
    """The config flow's steps for a new electricity price (mixed into the integration's config flow): the two the
    person answers, and the import SpotNav itself starts (`pricing/price_setup.py`)."""

    hass: HomeAssistant
    _price_catalogue: AreaCatalogue | None = None
    _price_area: AreaEntry | None = None

    async def async_step_price(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Which price area."""
        catalogue = self._price_catalogue = await async_price_catalogue(self.hass)
        if catalogue is None or not catalogue.areas:
            return self.async_abort(reason="no_price_areas")  # type: ignore[attr-defined]
        if user_input is not None:
            self._price_area = catalogue.area(user_input[CONF_PRICE_AREA])
            if self._price_area is not None:
                return await self.async_step_price_fees()
        config = self.hass.config
        default = suggest_area(catalogue, config.country, config.latitude, config.longitude)
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="price", data_schema=area_schema(catalogue, default)
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """An electricity price SpotNav adds itself, from `{area_id, vat, tax, transfer}` (each fee as stored),
        judged as the form judges it and named as the form names it, or by an optional `title` (the migration names
        a second price for an area after who uses it). No question is asked.

        Started only by the integration once it is set up: Home Assistant's setup of the integration waits for an
        import flow, so this step never sets it up itself (no price manager is an abort)."""
        if domain_data(self.hass).price_refresh is None:
            return self.async_abort(reason="no_price_areas")  # type: ignore[attr-defined]
        catalogue = await async_price_catalogue(self.hass)
        if catalogue is None or not catalogue.areas:
            return self.async_abort(reason="no_price_areas")  # type: ignore[attr-defined]
        area_id = import_data.get(CONF_PRICE_AREA)
        area = catalogue.area(area_id) if isinstance(area_id, str) else None
        if area is None:
            return self.async_abort(reason="unknown_price_area")  # type: ignore[attr-defined]
        fees = import_fees(area, import_data)
        if fees is None:
            return self.async_abort(reason="invalid_price_fees")  # type: ignore[attr-defined]
        title = import_data.get("title")
        return self.async_create_entry(  # type: ignore[attr-defined]
            title=title if isinstance(title, str) and title.strip() else default_title(area.id),
            data={CONF_ENTRY_TYPE: ENTRY_TYPE_PRICE, CONF_PRICE_AREA: area.id, **fees},
        )

    async def async_step_price_fees(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The three fees for that area."""
        area = self._price_area
        if area is None:
            return await self.async_step_price()
        errors: dict[str, str] = {}
        if user_input is not None:
            fees, errors = parse_fees(area, user_input)
            if not errors:
                return self.async_create_entry(  # type: ignore[attr-defined]
                    title=default_title(area.id),
                    data={CONF_ENTRY_TYPE: ENTRY_TYPE_PRICE, CONF_PRICE_AREA: area.id, **fees},
                )
        schema = fees_schema(area, fee_defaults(area, None))
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)  # type: ignore[attr-defined]
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="price_fees",
            data_schema=schema,
            errors=errors,
            description_placeholders=fee_placeholders(area),
        )


class PriceOptionsFlow(config_entries.OptionsFlow):
    """Change an electricity price's area and fees. Saving updates the entry in place (`async_write_price_entry`):
    its device prices again at once and its sensors never go unavailable."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        self._entry = config_entry
        self._area: AreaEntry | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Options steps share one namespace of texts with the charger's (`init`): this flow's are `price_*`."""
        return await self.async_step_price_init(user_input)

    async def async_step_price_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        catalogue = await async_price_catalogue(self.hass)
        if catalogue is None or not catalogue.areas:
            return self.async_abort(reason="no_price_areas")
        store = await async_setup_price_store(self.hass)
        errors: dict[str, str] = {}
        if user_input is not None:
            area = catalogue.area(user_input[CONF_PRICE_AREA])
            errors = await self._async_entsoe_key(user_input, None if area is None else area.id)
            self._area = area
            if self._area is not None and not errors:
                return await self.async_step_price_fees()
        default = self._entry.data.get(CONF_PRICE_AREA)
        if user_input is not None and isinstance(user_input.get(CONF_PRICE_AREA), str):
            default = user_input[CONF_PRICE_AREA]
        return self.async_show_form(
            step_id="price_init",
            data_schema=price_init_schema(catalogue, default, key_set=store.entsoe_key_set),
            errors=errors,
        )

    async def _async_entsoe_key(self, user_input: dict[str, Any], area_id: str | None) -> dict[str, str]:
        """Store, check or remove the installation's ENTSO-E key from the form; the errors that keep it open."""
        if user_input.get(CONF_ENTSOE_KEY_REMOVE):
            await async_save_entsoe_key(self.hass, None)
            return {}
        value = user_input.get(CONF_ENTSOE_KEY)
        if not isinstance(value, str) or not value.strip():
            return {}
        saved = await async_save_entsoe_key(self.hass, value, area_id=area_id)
        if saved.error == ERROR_KEY_REJECTED:
            return {CONF_ENTSOE_KEY: ERROR_KEY_REJECTED}
        # Stored; when the platform could not be asked, as unchecked (the first day it asks for proves it).
        return {}

    async def async_step_price_fees(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        area = self._area
        if area is None:
            return await self.async_step_price_init()
        store = await async_setup_price_store(self.hass)
        picked = store.price_sensor(area.id)
        sensor = picked
        errors: dict[str, str] = {}
        if user_input is not None:
            # An empty field drops the sensor (also where the form comes back with an error).
            sensor = user_input.get(CONF_PRICE_SENSOR) or None
            fees, errors = parse_fees(area, user_input)
            if sensor not in (None, picked) and not sensor_allowed(self.hass, sensor, area):
                errors[CONF_PRICE_SENSOR] = ERROR_PRICE_SENSOR_UNREADABLE
            if not errors:
                async_write_price_entry(self.hass, self._entry, overrides_from_data(area.id, fees))
                await store.async_set_price_sensor(area.id, sensor)
                return self.async_create_entry(title="", data={})
        schema = options_fees_schema(area, fee_defaults(area, dict(self._entry.data)), sensor)
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="price_fees", data_schema=schema, errors=errors, description_placeholders=fee_placeholders(area)
        )
