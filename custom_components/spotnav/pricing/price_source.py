"""Where a charger's price area and fees come from: one answer every reader asks for.

`price_source_for(hass, charger_id)` names the source, in this order:

1. the charger entry's own pointer (`CONF_PRICE_ENTRY_ID` in its entry data) to an electricity price entry;
2. else its site entry's pointer;
3. else the only electricity price entry, when there is exactly one;
4. else the charger's own Auto settings, as before there were price entries: its `area_id` and that area's
   override row, with no entry id. `None` when those name no area (the "area" an Auto plan misses).

A pointer to an entry that is gone, disabled or has no area is passed over, never an error. An entry counts while
it is enabled and its setup has not failed; it need not be loaded yet, so a charger set up before its price entry
at start-up prices with the right fees from its first calculation. The area and fees are read from the entry's
data, never from its live device.

`effective_settings` is what readers use: the charger's settings with `area_id` and that area's override row taken
from the source, every other row (the fees of areas the charger used before, which price its old sessions) as
stored. With no price entry it is the stored record itself, so nothing changes for an installation without one.

`PriceSource.revision` names the source's area and fees (a digest, so equal fees are equal revisions across a
restart). A price entry's revision enters a plan's identity and the executor's checks (`plan_revision`), so a fee
change on the price entry replans every charger that uses it; the charger's own fees are already covered by its
settings revision, so the fallback adds nothing there and every identity stays what it was.

A price entry that is added, changed, disabled or removed is announced with `SIGNAL_PRICE_SOURCES` (and its own
`signal_price_source(entry_id)`); a consumer resolves again and acts when its source moved.

Writes: `async_write_price_entry` is the one way the area and fees of a price entry change (the settings writes
routed from a charger, the price device's own entities, its options flow). It updates the entry in place, never
reloads it, and counts the write (`PriceSource.write_revision`, a counter that only grows). The settings record a
charger answers with carries its own revision plus that counter (`wire_revision`), so a body read before a fee
change made anywhere else is stale when it comes back (`api/settings.py`). When the charger's source moves, the
sum could fall; the installation's ledger then lifts it above every revision answered before
(`pricing/price_store.py`), so the wire revision only grows.
"""

from __future__ import annotations

import logging
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import date
from typing import TYPE_CHECKING, Any, Final

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import callback, HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send

from ..const import (
    CONF_CHARGER_ENTRY_IDS,
    CONF_ENTRY_TYPE,
    CONF_PRICE_AREA,
    CONF_PRICE_ENTRY_ID,
    CONF_PRICE_WRITE_REVISION,
    DOMAIN,
    ENTRY_TYPE_PRICE,
    ENTRY_TYPE_SITE,
)
from ..planning.auto_settings import (
    AreaAutoSettings,
    AutoSettings,
    AutoSettingsError,
    DEMAND_COMPONENTS,
    FEE_BANDS,
    DemandComponent,
    FiscalOverride,
    GRID_TARIFF_FEES,
    GridTariff,
    POWER_LEVEL,
    PowerLevel,
    SELL_FIXED,
    SUPPLIER_FEES,
)
from ..runtime import domain_data, holiday_dates
from .relay_contract import AreaEntry

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..planning.planner import FiscalChoice


#: How a source was found: the charger's pointer, its site's, the only price entry, or the charger's own settings.
VIA_CHARGER: Final = "charger"
VIA_SITE: Final = "site"
VIA_ONLY: Final = "only"
VIA_OWN: Final = "own"
#: An electricity price entry read by its id (`price_entry_source`), not as any charger's source.
VIA_ENTRY: Final = "entry"

#: Sent with the price entry's id whenever any electricity price entry is added, changed, disabled or removed.
SIGNAL_PRICE_SOURCES: Final = f"{DOMAIN}_price_sources"

#: A price entry's own fees, as a price entry stores them.
FEE_COMPONENTS: Final = ("vat", "tax", "transfer")

#: The grid tariff's high-load fee, a figure in the area's minor unit (`planning/auto_settings.py:GridTariff`).
HIGH_FEE: Final = GRID_TARIFF_FEES[1]

#: States in which an entry's data is not to be trusted as a price source.
_FAILED_STATES: Final = (
    ConfigEntryState.SETUP_ERROR,
    ConfigEntryState.MIGRATION_ERROR,
    ConfigEntryState.FAILED_UNLOAD,
)


def signal_price_source(entry_id: str) -> str:
    """The signal one price entry's own change is sent on."""
    return f"{DOMAIN}_price_source_{entry_id}"


@callback
def async_price_sources_changed(hass: HomeAssistant, entry_id: str) -> None:
    """Tell every consumer that this price entry was added, changed, disabled or removed."""
    async_dispatcher_send(hass, signal_price_source(entry_id), entry_id)
    async_dispatcher_send(hass, SIGNAL_PRICE_SOURCES, entry_id)


@dataclass(frozen=True, slots=True)
class PriceSource:
    """One charger's price area and fees, and where they come from."""

    #: The electricity price entry, or `None` for the charger's own settings.
    entry_id: str | None
    via: str
    area_id: str
    #: The source's fees, as one area's override row (`fee figures in the area's minor unit`).
    overrides: AreaAutoSettings
    #: The area's catalogue entry, or `None` while the catalogue does not list it.
    area: AreaEntry | None
    revision: str
    #: How many times the price entry's area or fees were written in place; 0 for the charger's own settings.
    write_revision: int = 0
    #: The public holidays the high-load window leaves out (`site/holidays.py`), as read when the source was.
    holidays: frozenset[date] = frozenset()
    #: Whether the area's prices come from a sensor the person picked (`pricing/providers/price_sensor.py`).
    price_sensor: bool = False

    @property
    def fiscal(self) -> FiscalChoice | None:
        """The fees resolved for the area exactly as a plan resolves them, or `None` when they cannot be.

        A picked price sensor without VAT on top is taken as all-in (a household pays VAT): its price says nothing of
        what a sold kWh earns (`FiscalChoice.spot_price`), as for an area whose `included` holds something."""
        if self.area is None:
            return None
        from ..planning.auto_controller import fiscal_choice_for  # noqa: PLC0415 - the planner imports this module

        fiscal = fiscal_choice_for(
            AutoSettings(area_id=self.area_id, overrides=(self.overrides,)), self.area, self.holidays
        )
        if fiscal is not None and self.price_sensor and not fiscal.vat_enabled:
            return replace(fiscal, spot_price=False)
        return fiscal

    @property
    def currency(self) -> str | None:
        return None if self.area is None else self.area.currency

    @property
    def major_unit(self) -> str | None:
        return None if self.area is None else self.area.major_unit

    @property
    def minor_unit(self) -> str | None:
        return None if self.area is None else self.area.minor_unit

    @property
    def plan_revision(self) -> str | None:
        """What a plan's identity carries: a price entry's revision, `None` for the charger's own settings (its
        settings revision already covers them)."""
        return None if self.entry_id is None else self.revision

    def diagnostics(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "area_id": self.area_id,
            "revision": self.revision,
            "write_revision": self.write_revision,
            "via": self.via,
        }


def source_revision(overrides: AreaAutoSettings) -> str:
    """A digest of an area and its fees: equal for equal fees, different when the area or a fee moves.

    The grid tariff joins the digest only while one is stored, so an entry without one keeps the revision it had;
    its demand-charge components only while there are any, so a tariff without them keeps its revision too (its power
    level likewise only while one is set); the
    supplier's two figures and the fixed sell price likewise only while one is stored (off with no figure is none), and
    the fee bands only while there are any.
    """
    body = overrides.as_dict()
    if overrides.grid_tariff is not None:
        tariff = overrides.grid_tariff.as_dict()
        if not overrides.grid_tariff.demand:
            del tariff[DEMAND_COMPONENTS]
        if overrides.grid_tariff.power_level is None:
            del tariff[POWER_LEVEL]
        if overrides.grid_tariff.fee_bands is None:
            del tariff[FEE_BANDS]
        for name in (*SUPPLIER_FEES, SELL_FIXED):
            if getattr(overrides.grid_tariff, name) == FiscalOverride():
                del tariff[name]
        body = {**body, "grid_tariff": tariff}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def fees_from_data(area_id: str, data: Any) -> AreaAutoSettings:
    """A price entry's stored fees as one area's override row. A missing or unreadable fee is off.

    The row carries the entry's grid tariff (`GridTariff`) while one is stored, `None` otherwise: an entry without
    one reads exactly as it did before there was a grid tariff.
    """
    fees: dict[str, FiscalOverride] = {}
    for component in FEE_COMPONENTS:
        try:
            fees[component] = FiscalOverride.from_stored(data.get(component), component)
        except Exception:  # noqa: BLE001 - a stored fee that cannot be read adds nothing
            _LOGGER.debug("fees_from_data: ignored failure (a stored fee that cannot be read adds nothing)", exc_info=True)
            fees[component] = FiscalOverride()
    try:
        tariff: GridTariff | None = GridTariff.from_data(data)
    except Exception:  # noqa: BLE001 - a stored tariff that cannot be read adds nothing
        _LOGGER.debug("fees_from_data: ignored failure (a stored tariff that cannot be read adds nothing)", exc_info=True)
        tariff = None
    return AreaAutoSettings(area_id=area_id, **fees, grid_tariff=None if tariff is None or tariff.empty else tariff)


def _usable(entry: ConfigEntry | None) -> bool:
    """An electricity price entry that may be a source: enabled, not failed, with an area."""
    return (
        entry is not None
        and entry.domain == DOMAIN
        and entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_PRICE
        and entry.disabled_by is None
        and entry.state not in _FAILED_STATES
        and bool(entry.data.get(CONF_PRICE_AREA))
    )


def price_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Every electricity price entry that may be a source."""
    return [entry for entry in hass.config_entries.async_entries(DOMAIN) if _usable(entry)]


def _pointed(hass: HomeAssistant, entry: ConfigEntry | None) -> ConfigEntry | None:
    pointer = None if entry is None else entry.data.get(CONF_PRICE_ENTRY_ID)
    if not isinstance(pointer, str) or not pointer:
        return None
    target = hass.config_entries.async_get_entry(pointer)
    return target if _usable(target) else None


def _site_of(hass: HomeAssistant, charger_id: str) -> ConfigEntry | None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SITE and charger_id in (
            entry.data.get(CONF_CHARGER_ENTRY_IDS) or []
        ):
            return entry
    return None


def _area(hass: HomeAssistant, area_id: str) -> AreaEntry | None:
    repository = domain_data(hass).price_repository
    return None if repository is None else repository.catalogue_snapshot().area(area_id)


def _sensor_picked(hass: HomeAssistant, area_id: str) -> bool:
    store = domain_data(hass).price_store
    return store is not None and store.price_sensor(area_id) is not None


def _from_entry(hass: HomeAssistant, entry: ConfigEntry, via: str) -> PriceSource:
    area_id = str(entry.data[CONF_PRICE_AREA])
    overrides = fees_from_data(area_id, entry.data)
    return PriceSource(
        entry_id=entry.entry_id,
        via=via,
        area_id=area_id,
        overrides=overrides,
        area=_area(hass, area_id),
        revision=source_revision(overrides),
        write_revision=price_write_revision(entry),
        holidays=holiday_dates(hass),
        price_sensor=_sensor_picked(hass, area_id),
    )


def price_entry_source(hass: HomeAssistant, entry_id: str) -> PriceSource | None:
    """The electricity price entry's own area and fees, or `None` while it may not be a source."""
    entry = hass.config_entries.async_get_entry(entry_id)
    return _from_entry(hass, entry, VIA_ENTRY) if entry is not None and _usable(entry) else None


def entry_source_for(hass: HomeAssistant, charger_id: str) -> PriceSource | None:
    """The electricity price entry the charger prices with (its pointer, its site's, the only entry), or `None`
    when none applies and its own settings decide."""
    charger = hass.config_entries.async_get_entry(charger_id)
    pointed = _pointed(hass, charger)
    if pointed is not None:
        return _from_entry(hass, pointed, VIA_CHARGER)
    pointed = _pointed(hass, _site_of(hass, charger_id))
    if pointed is not None:
        return _from_entry(hass, pointed, VIA_SITE)
    entries = price_entries(hass)
    if len(entries) == 1:
        return _from_entry(hass, entries[0], VIA_ONLY)
    return None


def site_price_source(hass: HomeAssistant, site_entry_id: str) -> PriceSource | None:
    """The electricity price entry a site's demand charge is read from: the site's own pointer, else the only
    entry, else the first member charger's, or `None` when none applies (the site then has no demand charge)."""
    site = hass.config_entries.async_get_entry(site_entry_id)
    pointed = _pointed(hass, site)
    if pointed is not None:
        return _from_entry(hass, pointed, VIA_SITE)
    entries = price_entries(hass)
    if len(entries) == 1:
        return _from_entry(hass, entries[0], VIA_ONLY)
    for charger_id in [] if site is None else site.data.get(CONF_CHARGER_ENTRY_IDS) or []:
        source = entry_source_for(hass, charger_id)
        if source is not None:
            return source
    return None


def site_demand_components(hass: HomeAssistant, site_entry_id: str) -> tuple[DemandComponent, ...]:
    """The demand-charge components of the electricity price the site measures for (none without one), each window
    with the installation's public holidays (`site/holidays.py`): a holiday hour no window part counts."""
    source = site_price_source(hass, site_entry_id)
    tariff = None if source is None else source.overrides.grid_tariff
    if tariff is None:
        return ()
    return tuple(
        component
        if component.window is None
        else replace(component, window=replace(component.window, holidays=source.holidays))
        for component in tariff.demand
    )


def site_power_level(hass: HomeAssistant, site_entry_id: str) -> PowerLevel | None:
    """The power level of the electricity price the site measures for (`None` without one), its window with the
    installation's public holidays as the demand-charge parts' (`site_demand_components`)."""
    source = site_price_source(hass, site_entry_id)
    tariff = None if source is None else source.overrides.grid_tariff
    level = None if tariff is None else tariff.power_level
    if level is None or level.window is None:
        return level
    return replace(level, window=replace(level.window, holidays=source.holidays))


def price_source_for(
    hass: HomeAssistant, charger_id: str, settings: AutoSettings | None = None
) -> PriceSource | None:
    """The charger's price source (see the module), or `None` when nothing names an area.

    `settings` is the charger's own record when the caller holds it already (the fallback reads it); otherwise the
    settings store's.
    """
    source = entry_source_for(hass, charger_id)
    if source is not None:
        return source
    if settings is None:
        store = domain_data(hass).auto_store
        settings = None if store is None else store.settings(charger_id)
    if settings is None or not settings.area_id:
        return None
    overrides = settings.override_for(settings.area_id)
    return PriceSource(
        entry_id=None,
        via=VIA_OWN,
        area_id=settings.area_id,
        overrides=overrides,
        area=_area(hass, settings.area_id),
        revision=source_revision(overrides),
        holidays=holiday_dates(hass),
        price_sensor=_sensor_picked(hass, settings.area_id),
    )


def with_source(settings: AutoSettings, source: PriceSource | None) -> AutoSettings:
    """`settings` with the source's area and that area's fees; every other area's row as stored.

    The charger's own settings (or none) leave the record exactly as it is.
    """
    if source is None or source.entry_id is None:
        return settings
    rows = tuple(row for row in settings.overrides if row.area_id != source.area_id) + (source.overrides,)
    return replace(settings, area_id=source.area_id, overrides=tuple(sorted(rows, key=lambda row: row.area_id)))


def effective_settings(hass: HomeAssistant, charger_id: str, settings: AutoSettings) -> AutoSettings:
    """The charger's settings as every reader of area and fees must see them (see the module)."""
    return with_source(settings, entry_source_for(hass, charger_id))


def plan_revision_for(hass: HomeAssistant, charger_id: str) -> str | None:
    """The price revision a plan for this charger is built on now (`PriceSource.plan_revision`)."""
    source = entry_source_for(hass, charger_id)
    return None if source is None else source.plan_revision


def wire_offset(hass: HomeAssistant, charger_id: str, settings_revision: int) -> int:
    """What the charger's wire revision adds to its own revision: its price entry's write counter and the phones'
    changes of its `notifications` view, plus the offset the installation's ledger keeps for it since its source last
    moved (`pricing/price_store.py`)."""
    source = entry_source_for(hass, charger_id)
    source_id = None if source is None else source.entry_id
    write = 0 if source is None else source.write_revision
    # The phones' changes of what an older client reads as this charger's `notifications`: a body read before one is
    # a conflict (`notifications/phone_store.view_revision`).
    phones = domain_data(hass).phones
    if phones is not None:
        write += phones.view_revision(charger_id)
    store = domain_data(hass).price_store
    if store is None:
        return write
    return store.wire_offset(charger_id, source_id, settings_revision, write)


def wire_revision(hass: HomeAssistant, charger_id: str, settings_revision: int) -> int:
    """The `revision` a charger's settings record carries on the wire: its own, plus its price entry's write
    counter, plus an offset set when its source moves. Each part only grows while the source stays, and a new
    source starts above every revision answered before, so the sum never goes back."""
    return settings_revision + wire_offset(hass, charger_id, settings_revision)


def price_write_revision(entry: ConfigEntry) -> int:
    """How many times this price entry's area or fees were written in place (0 for one never written)."""
    value = entry.data.get(CONF_PRICE_WRITE_REVISION)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def default_price_title(area_id: str) -> str:
    """The name SpotNav gives an electricity price entry: it follows the area while nobody renamed it."""
    return f"Electricity price {area_id}"


@callback
def async_write_price_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    overrides: AreaAutoSettings,
    *,
    expected_write_revision: int | None = None,
) -> None:
    """Store a price entry's area and fees in place (no reload) and count the write.

    `overrides` names the area and its fees. The write merges: every other key of the entry stays as stored, so a
    writer that knows only the three fees (an older card or app's settings write) leaves the grid tariff alone.
    The grid tariff is written only when `overrides.grid_tariff` carries one that differs from the stored one; an
    area change without one switches the high-load fee off and keeps its figure (it is in the old area's unit).
    `expected_write_revision` is a compare-and-set against the entry's write counter: a write built on an older one
    is refused (`revision_conflict`) and nothing changes. The entry's update listener moves its live device and
    tells every consumer (`async_price_sources_changed`).
    """
    current = price_write_revision(entry)
    if expected_write_revision is not None and current != expected_write_revision:
        raise AutoSettingsError(
            "revision_conflict",
            f"the electricity price is at write {current}, not {expected_write_revision}",
        )
    overrides = overrides.validated()
    # A row read from the entry carries its stored tariff back unchanged: only a tariff that moves is written.
    tariff = overrides.grid_tariff
    if tariff is not None and tariff == fees_from_data(overrides.area_id, entry.data).grid_tariff:
        tariff = None
    tariff = None if tariff is None else tariff.validated()
    previous_area = entry.data.get(CONF_PRICE_AREA)
    title = entry.title
    if previous_area and title == default_price_title(str(previous_area)):
        # A name SpotNav gave follows the area; a name the person gave stays.
        title = default_price_title(overrides.area_id)
    data = {
        **entry.data,
        CONF_PRICE_AREA: overrides.area_id,
        **{component: getattr(overrides, component).as_dict() for component in FEE_COMPONENTS},
        CONF_PRICE_WRITE_REVISION: current + 1,
    }
    if tariff is not None:
        data.update(tariff.as_dict())
    elif previous_area and previous_area != overrides.area_id:
        # The high-load fee and the supplier's two figures are in the old area's unit: another area starts with them
        # off, each figure kept so switching it on again is one step. The percentage and the window carry no unit and
        # stay.
        stored = fees_from_data(str(previous_area), entry.data).grid_tariff
        for name in (HIGH_FEE, *SUPPLIER_FEES, SELL_FIXED):
            if name in data:
                kept = None if stored is None else getattr(stored, name).value
                data[name] = FiscalOverride(enabled=False, value=kept).as_dict()
        # The fee bands' fees are in the old area's unit and its operator's hours: another area starts without them.
        if data.get(FEE_BANDS) is not None:
            data[FEE_BANDS] = None
    hass.config_entries.async_update_entry(entry, data=data, title=title)
