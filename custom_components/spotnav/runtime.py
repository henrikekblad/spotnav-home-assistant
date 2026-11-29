"""What a loaded SpotNav installation holds, typed, and how the rest of the code reaches it.

* A charger entry owns a `ChargerData` on `entry.runtime_data` (controller, authority boundary,
  Auto preview, market display observation, solar coordinator, state-of-charge reader ...).
* A site entry owns a `SiteData` (its capacity controller).
* A price entry owns a `PriceData` (its `PriceDevice`, `price_device.py`).
* The installation owns one `SpotNavData` under `DATA_KEY`: everything that belongs to no entry
  (settings store, price repository and manager, decision store, pairing register ...). Created
  by `async_setup`, before any entry, and outlives every entry.

Everything an entry starts is stopped with `entry.async_on_unload` where it is started.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_CHARGER, ENTRY_TYPE_PRICE, ENTRY_TYPE_SITE


if TYPE_CHECKING:
    from .beta import Beta
    from .debug_day import ChargerDay
    from .execution.promises_runtime import ChargerPromises
    from .log_buffer import SpotNavLogBuffer
    from .planning.auto_controller import AutoPlannerController
    from .execution.auto_execution import AutoExecutor
    from .planning.auto_settings import AutoSettingsStore
    from .execution.controller import ChargingController
    from .vehicles.discovery_decisions import DiscoveryDecisionStore
    from .execution.hybrid_execution import HybridChargerState, ReplanMemory
    from .pricing.market_observation import MarketObservation
    from .price_device import PriceDevice
    from .api.pairing import PairingRegister
    from .pricing.fx_rates import FxRates
    from .pricing.price_refresh import PriceRefreshManager
    from .pricing.price_repository import PriceRepository
    from .pricing.price_store import PriceSourceStore
    from .site.holidays import HolidaySource
    from .site.site_capacity_controller import SiteCapacityController
    from .vehicles.soc_estimate import SocReader
    from .execution.solar_execution import SolarExecutionCoordinator
    from .execution.min_soc_floor import MinSocFloor
    from .vehicles.vehicle_charge_limit import VehicleChargeLimitLimiter
    from .vehicles.vehicle_refresh import VehicleRefreshLimiter
    from .sessions.history_import import HistoryImporter
    from .sessions.recorder import SessionRecorder
    from .sessions.store import SessionStore
    from .notifications.notifier import ChargerNotifier
    from .notifications.phone_store import PhoneStore
    from .notifications.push import ChargerPush
    from .vehicles.identification import VehicleIdentifier
    from .vehicles.camera_identification import CameraIdentification
    from .year_review.runtime import SiteYearReview


@dataclass
class ChargerData:
    """One charger entry's live objects. Filled as setup progresses; `None` until then."""

    controller: ChargingController
    soc_reader: SocReader
    executor: AutoExecutor | None = None
    preview: AutoPlannerController | None = None
    observation: MarketObservation | None = None
    solar: SolarExecutionCoordinator | None = None
    hybrid_state: HybridChargerState | None = None
    hybrid_memory: ReplanMemory | None = None
    sessions: SessionRecorder | None = None
    history_import: HistoryImporter | None = None
    notifier: ChargerNotifier | None = None
    #: Which car is plugged in, at a charger more than one vehicle can charge at.
    identifier: VehicleIdentifier | None = None
    #: The charger's camera for identification: its reference pictures and the AI Task query.
    camera: CameraIdentification | None = None
    #: The paired app's instant-notification registration (`notifications/push.py`).
    push: ChargerPush | None = None
    #: The car's minimum charge level at this charger (`execution/min_soc_floor.py`).
    min_soc: MinSocFloor | None = None
    #: The debug bundle's last plug-ins and, in no site, minute rows, kept across restarts (`debug_day.py`).
    debug_day: ChargerDay | None = None
    #: What must not happen at the charger, counted for the diagnostics (`execution/promises_runtime.py`).
    promises: ChargerPromises | None = None


@dataclass
class SiteData:
    """One site entry's live objects."""

    controller: SiteCapacityController
    #: The year's review (`year_review/runtime.py`), set once the site has started.
    year_review: SiteYearReview | None = None


@dataclass
class PriceData:
    """One electricity price entry's live object."""

    device: PriceDevice


@dataclass
class SpotNavData:
    """The installation-wide singletons: nothing here belongs to one config entry."""

    auto_store: AutoSettingsStore | None = None
    price_repository: PriceRepository | None = None
    price_refresh: PriceRefreshManager | None = None
    #: The ECB reference rates (`pricing/fx_rates.py`), for the days a provider without the relay builds.
    fx_rates: FxRates | None = None
    #: The price entries' migration marker, same-area duplicates and wire revision ledger (`pricing/price_store.py`).
    price_store: PriceSourceStore | None = None
    #: Held while a price entry is being created for the installation (first install, migration, a card write).
    price_setup_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    decision_store: DiscoveryDecisionStore | None = None
    pairing: PairingRegister | None = None
    #: The installation's phones and what each hears (`notifications/phone_store.py`).
    phones: PhoneStore | None = None
    refresh_limiter: VehicleRefreshLimiter | None = None
    charge_limit_limiter: VehicleChargeLimitLimiter | None = None
    forecast_platforms: dict[str, Callable] | None = None
    session_store: SessionStore | None = None
    resync_cancel: Callable[[], None] | None = None
    card_served: bool = False
    #: The bundle hash in the card URL Home Assistant hands the browsers (`card_asset.py`), `None` until served.
    card_served_digest: str | None = None
    log_buffer: SpotNavLogBuffer | None = None
    #: The beta tester mode (`beta.py`), set up with the domain.
    beta: Beta | None = None
    #: The public holidays the high-load windows leave out (`site/holidays.py`), read with the domain.
    holidays: HolidaySource | None = None
    #: When the integration loaded; the start-up grace (`startup.py`) counts from here.
    started_at: datetime = field(default_factory=dt_util.utcnow)
    #: Entry id -> the webhook id registered for it now, chargers and sites alike (`api/webhook.py`,
    #: `api/site_entry_webhook.py`); what an unload, a removal and "Disconnect all phones" unregister.
    webhook_ids: dict[str, str] = field(default_factory=dict)
    #: Charger entry id -> when it asked `get_site_access` within the last window (`api/site_access.py`).
    site_access_asks: dict[str, deque[float]] = field(default_factory=dict)
    #: Held while "Make a home of this" makes a home (`api/make_home.py`), so two presses cannot make two.
    make_home_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


DATA_KEY: HassKey[SpotNavData] = HassKey(DOMAIN)

type ChargerConfigEntry = ConfigEntry[ChargerData]
type SiteConfigEntry = ConfigEntry[SiteData]
type PriceConfigEntry = ConfigEntry[PriceData]


def domain_data(hass: HomeAssistant) -> SpotNavData:
    """The installation's singletons. Created by `async_setup`; created here if a caller runs first."""
    data = hass.data.get(DATA_KEY)
    if data is None:
        data = hass.data[DATA_KEY] = SpotNavData()
    return data


def entry_task(
    hass: HomeAssistant, entry_id: str | None, target: Coroutine[Any, Any, Any], name: str, *, eager_start: bool = True
) -> asyncio.Task[Any]:
    """A background task tied to the entry: cancelled when it unloads, never holding up the start or the stop. Without
    a loaded entry (a test's bare object, an entry going away) a plain background task."""
    entry = None if entry_id is None else hass.config_entries.async_get_entry(entry_id)
    if entry is None:
        return hass.async_create_background_task(target, name, eager_start)
    return entry.async_create_background_task(hass, target, name, eager_start)


def holiday_dates(hass: HomeAssistant) -> frozenset[date]:
    """The public holidays the high-load windows leave out (`site/holidays.py`); none without a source."""
    source = domain_data(hass).holidays
    return frozenset() if source is None else source.dates


def entry_kind(entry: ConfigEntry) -> str:
    """`site`, `price` or `charger`: what a SpotNav entry is. An entry that names neither of the first two
    is a charger, as it always was."""
    kind = entry.data.get(CONF_ENTRY_TYPE)
    return kind if kind in (ENTRY_TYPE_SITE, ENTRY_TYPE_PRICE) else ENTRY_TYPE_CHARGER


def _entry_data(hass: HomeAssistant, entry_id: str, *, kind: str) -> ChargerData | SiteData | PriceData | None:
    """The runtime data of a loaded entry of the wanted kind, or `None`."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        return None
    if entry_kind(entry) != kind:
        return None
    return getattr(entry, "runtime_data", None)


def charger_data(hass: HomeAssistant, entry_id: str) -> ChargerData | None:
    """A loaded charger entry's runtime data, or `None` (unknown id, a site or price entry, not set up yet)."""
    return _entry_data(hass, entry_id, kind=ENTRY_TYPE_CHARGER)  # type: ignore[return-value]


def site_data(hass: HomeAssistant, entry_id: str) -> SiteData | None:
    """A loaded site entry's runtime data, or `None`."""
    return _entry_data(hass, entry_id, kind=ENTRY_TYPE_SITE)  # type: ignore[return-value]


def price_data(hass: HomeAssistant, entry_id: str) -> PriceData | None:
    """A loaded electricity price entry's runtime data, or `None`."""
    return _entry_data(hass, entry_id, kind=ENTRY_TYPE_PRICE)  # type: ignore[return-value]


def controller_for(hass: HomeAssistant, entry_id: str) -> ChargingController | None:
    """A charger entry's controller, if that entry has one."""
    data = charger_data(hass, entry_id)
    return None if data is None else data.controller


def site_controller_for(hass: HomeAssistant, entry_id: str) -> SiteCapacityController | None:
    """A site entry's controller, if that entry has one."""
    data = site_data(hass, entry_id)
    return None if data is None else data.controller


def preview_for(hass: HomeAssistant, entry_id: str) -> AutoPlannerController | None:
    """A charger entry's Auto preview controller, if it has one."""
    data = charger_data(hass, entry_id)
    return None if data is None else data.preview


def executor_for(hass: HomeAssistant, entry_id: str) -> AutoExecutor | None:
    """A charger entry's authority boundary, if it has one."""
    data = charger_data(hass, entry_id)
    return None if data is None else data.executor
