"""SpotNav charging control integration.

Three kinds of config entry (a charger, a site and an electricity price) plus an installation-wide layer. Everything an
entry starts is stopped by `entry.async_on_unload` where it is started; live objects are on
`entry.runtime_data` (see `runtime.py`).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from functools import partial
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, Event, HassJob, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .api.dashboard import async_setup_dashboard_api
from .api.house import async_car_kwh_by_hour
from .entry_migration import async_migrate_entry  # noqa: F401 - Home Assistant's hook, found by name
from .api.blueprints import async_setup_blueprints_api
from .api.site_view import async_setup_site_view_api
from .api.notification_phones import async_setup_notification_phones_api
from .api.phones import async_setup_phones_api
from .api.make_home import async_setup_make_home_api
from .api.beta import async_setup_beta_api
from .api.debug import async_setup_debug_api
from .beta import Beta
from .hardware_test import HardwareTest
from .site.charger_test_hold import ChargerTestHold
from .blueprint_install import async_install_blueprints
from .api.entity_config import async_setup_entity_config_api
from .api.camera import async_setup_camera_api
from .api.charge_limit import async_setup_charge_limit_api
from .api.identification import async_setup_identification_api
from .api.manual_action import async_setup_manual_action_api
from .api.import_target import async_setup_import_target_api
from .api.detected import async_setup_detected_api
from .api.heat import async_setup_heat_api, forget_cached_heat
from .api.pool_spa import async_setup_pool_spa_api
from .api.heat_history import async_setup_heat_history_api, forget_cached_heat_history
from .api.house import async_setup_house_api, forget_cached_flow
from .api.plan import async_setup_plan_api
from .api.house_now import async_setup_house_now_api
from .api.house_history import async_setup_house_history_api, forget_cached_history
from .api.year_review import async_setup_year_review_api
from .api.saving import forget_cached_savings
from .api.house_loads import async_setup_house_loads_api, forget_cached_loads
from .api.power_month import async_setup_power_month_api
from .api.strings import async_setup_strings_api
from .api.target_suggestion import async_setup_target_suggestion_api
from .api.own_mode import async_setup_own_mode_api
from .api.plan_preview import async_setup_plan_preview_api
from .api.market import async_setup_market_api
from .api.region import async_setup_region_api
from .api.setup import async_setup_setup_api
from .api.pairing import async_register_pairing
from .api.sessions import async_setup_sessions_api
from .api.settings import async_setup_settings_api
from .api.entsoe_key import async_setup_entsoe_key_api
from .api.grid_tariff import async_setup_grid_tariff_api
from .api.price_source import async_setup_price_source_api
from .api.site_price import async_setup_site_price_api
from .api.site_settings import async_setup_site_settings_api
from .api.webhook import async_register_charger_webhook
from .api.site_entry_webhook import async_drop_site_webhook, async_ensure_site_webhook, async_register_site_webhooks
from .card_asset import async_setup_card_asset
from .const import (
    CONF_CHARGER_ENTRY_IDS,
    CONF_CORE_OWNERSHIP,
    CONF_ENTRY_TYPE,
    CONF_PRICE_AREA,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    ENTRY_TYPE_PRICE,
    ENTRY_TYPE_SITE,
    LEGACY_SITE_KEYS,
    PLATFORMS,
    PRICE_PLATFORMS,
    SITE_PLATFORMS,
)
from .execution.connector_currents import async_move_to_own_connector, async_repair_charger_entities
from .energy_register import (
    async_store_detected_register,
    async_watch_for_register,
    charger_own_power,
    charger_power_parts,
    charger_power_counted,
)
from .entity_renames import async_setup_entity_renames
from .day_export import remove_archive
from .debug_day import ChargerDay
from .log_buffer import attach_log_buffer
from .execution.charger_handback import async_forget_handed_back, async_hand_back_charger
from .execution.auto_execution import AutoExecutor, pause_blocks_execution
from .execution.controller import async_remove_controller_store, ChargingController
from .execution.promises_runtime import ChargerPromises, read_facts
from .execution.min_soc_floor import FloorInputs, MinSocFloor
from .execution.solar_execution import (
    async_rebind_solar_execution,
    async_setup_solar_execution,
    async_unbind_solar_execution,
    solar_execution_state,
    sun_runs_charger,
)
from .execution.target_stop import (
    charger_soc_live,
    choose_soc_reading,
    resolve_charger_soc_reading,
    resolve_soc_reading,
    SOC_FRESH_MAX_AGE_S,
    SocReading,
)
from .planning.auto_controller import (
    async_remove_auto_state,
    AutoPlannerController,
    live_vehicle_facts,
    LiveVehicleFacts,
)
from .planning.auto_settings import async_setup_auto_settings, DRIVER_TARGET_SOC
from .planning.first_run import async_seed_first_run
from .planning.learned_energy import LearnedEnergyStore
from .planning.learned_power import LearnedPowerStore
from .planning.phases import async_migrate_settings_phases
from .pricing.market_observation import MarketObservation
from .pricing.price_refresh import async_setup_price_refresh
from .pricing.price_setup import async_drop_pointers, async_ensure_first_price_entry, async_start_price_migration
from .pricing.price_source import async_price_sources_changed, price_source_for
from .pricing.price_store import async_setup_price_store
from .pricing.price_repository import async_setup_price_repository
from .repairs import async_arm_resolution_sync, async_sync_resolution_repairs
from .price_device import PriceDevice
from .runtime import (
    charger_data,
    ChargerConfigEntry,
    ChargerData,
    domain_data,
    entry_kind,
    PriceConfigEntry,
    PriceData,
    SiteConfigEntry,
    SiteData,
    site_data,
)
from .services import async_register_services
from .notifications.notifier import ChargerNotifier
from .notifications.phone_store import async_setup_phones
from .notifications.push import ChargerPush
from .execution.ownership_coverage import OwnershipCoverage
from .vehicles.camera_identification import CameraIdentification
from .vehicles.camera_pictures import ReferenceStore
from .vehicles.guest import is_guest
from .vehicles.identification import VehicleIdentifier
from .vehicles.vehicle_target import async_adopt as async_adopt_vehicle_target, async_setup_vehicle_targets
from .sessions.inputs import current_fiscal, price_book_for, session_facts, soc_percent_now
from .sessions.history_import import HistoryImporter, START_DELAY_S as HISTORY_IMPORT_DELAY_S
from .sessions.recorder import SessionRecorder
from .sessions.store import SessionStore
from .site.site_join import (
    async_apply_site_join,
    async_leave_sites,
    async_reload_sites_of,
    backfill_profile_measured_sources,
    balanced_members,
    prune_missing_members,
)
from .battery.control import BatteryControl
from .battery.emaldo_mqtt import release as release_emaldo_mirror
from .battery.runtime import BatteryShadow
from .loads.runtime import SwitchLoadShadow
from .site.solar_correction_shadow import SiteSolarCorrection
from .site.solar_shadow import SiteSolarShadow
from .pool.runtime import PoolSpaShadow
from .notifications.safety_notice import SafetyNotice
from .pool.control import PoolSpaControl
from .heat.control import HeatControl
from .heat.runtime import HeatShadow
from .site.site_capacity_controller.phases import async_delete_phase_conflict_issue
from .site.site_capacity_controller.inverter_meter import async_delete_inverter_meter_issue
from .site.site_capacity_controller.split_phase import async_delete_split_phase_issue
from .site.site_capacity_controller.unmeasured_phase import async_delete_unmeasured_phase_issue
from .site.site_capacity_controller import (
    async_release_held_charges,
    async_wait_for_shutdown,
    SiteCapacityController,
)
from .site.decision_recorder import DecisionRecorder
from .site.site_history import charger_alone_values, SiteHistory
from .site.sun_review import SiteSunReview
from .year_review.runtime import SiteYearReview
from .site.phase_peaks import SitePhasePeaks
from .site.demand_tracker import SiteDemand
from .site.house_forecast import SiteHouseForecast
from .site.holidays import HolidaySource
from .texts import async_load as async_load_texts
from .vehicles.discovery_decisions import async_setup_decisions
from .vehicles.soc_estimate import SocReader
from .vehicles.vehicle_refresh import async_ask_vehicle_update
from .vehicles.vehicle_discovery import (
    charger_vehicle_ids,
    resolve_target_vehicle,
    vehicle_reading_entity_ids,
    vehicle_soc_entity_id,
)
from .vehicles.vehicle_properties import consumption_kwh_per_10km, stored_capacity_kwh, stored_properties


_LOGGER = logging.getLogger(__name__)
#: By when (s after Home Assistant's stop began) every site's hand-back (hardware test, home battery, heat path) is
#: done; the sites hand back side by side, and what is not handed back by then is at the next start.
SITE_STOP_HAND_BACK_S = 45.0
#: The longest Home Assistant's stop waits for all the sites' shutdowns (hand-back and saves) together (s): well
#: inside Home Assistant's 100 s stop stage, leaving room for the stores flushed after them.
SITE_STOP_TOTAL_S = 60.0
#: The longest a site's setup waits for the copy before it (a reload, a retried setup) to finish its hand-back (s);
#: longer than any hand-back's own bounds. Past it the setup is retried later.
SITE_SHUTDOWN_WAIT_S = 180.0
#: The longest SpotNav's shutdown job waits for the sites' hand-back (s): inside the 20 s Home Assistant gives all
#: shutdown jobs together, before it cancels the background tasks. A hand-back still running then goes on (its task is
#: not a background task) and the stop listener waits for the rest (`SITE_STOP_TOTAL_S`).
SHUTDOWN_JOB_WAIT_S = 17.0


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Integration-wide setup: the singletons, their services, and the reads.

    Runs once, before any entry; `async_setup_entry` runs per entry and would register services
    repeatedly.
    """
    data = domain_data(hass)
    # SpotNav's own words (`i18n/<lang>.json`), read once off the event loop.
    await async_load_texts(hass)
    # Keep SpotNav's own recent log records for the debug bundle. The SpotNav logger reports INFO at least whatever
    # level it is set to, and hands records to Home Assistant's log only at the level the person set (`log_buffer.py`).
    data.log_buffer = attach_log_buffer()
    # Its warnings of the last 24 hours are kept across restarts (`log_buffer.py`).
    await data.log_buffer.async_attach_store(hass)
    await async_setup_decisions(hass)
    # Every outstanding decision becomes one fixable Repairs issue (see repairs.py), re-synced on
    # every mutation. Domain setup is never unloaded, so the cancel callable is kept, not called.
    await async_sync_resolution_repairs(hass)
    data.resync_cancel = await async_arm_resolution_sync(hass)
    # An entity renamed in Home Assistant is renamed in the entries that store it.
    async_setup_entity_renames(hass)
    # One price repository and one refresh manager for the installation. Setup only constructs them;
    # the manager polls nothing until an area has a subscriber and stops with Home Assistant.
    repository = await async_setup_price_repository(hass)
    await async_setup_price_refresh(hass, repository)
    # The sites hand back what they hold in a shutdown job, before Home Assistant cancels the background tasks: a
    # plant integration that writes through a queue of its own (a background task) still sends the hand-back then.
    # The stop listener below stays as the backstop (a site's shutdown runs once; it waits for the same run).
    if hasattr(hass, "async_add_shutdown_job"):
        hass.async_add_shutdown_job(HassJob(partial(_async_stop_hand_back, hass), "spotnav hand-back at stop"))
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, partial(_async_stop, hass))
    # The beta tester mode (off by default): its state and, while on, the nightly report's timer.
    data.beta = Beta(hass)
    await data.beta.async_load()
    # The public holidays the grid fee's and the demand charge's windows leave out (no setting).
    data.holidays = HolidaySource(hass)
    data.holidays.async_start()
    await async_setup_auto_settings(hass)
    # The price entries' marker, duplicates and revision ledger, before any entry answers a settings record.
    await async_setup_price_store(hass)
    # The installation's phones, migrated once from the chargers' and the heat card's choices, before any entry sends.
    await async_setup_phones(hass)
    # A car's target is the car's at every charger (`vehicles/vehicle_target.py`).
    async_setup_vehicle_targets(hass)
    # The charge sessions' record, loaded before any charger entry starts recording into it.
    data.session_store = SessionStore(hass)
    data.session_store.set_fiscal_resolver(lambda charger_id, area_id: current_fiscal(hass, charger_id, area_id))
    await data.session_store.async_load()
    async_register_services(hass)
    async_setup_dashboard_api(hass)
    async_setup_sessions_api(hass)
    async_setup_market_api(hass)
    async_setup_region_api(hass)
    async_setup_settings_api(hass)
    async_setup_plan_preview_api(hass)
    async_setup_manual_action_api(hass)
    async_setup_site_settings_api(hass)
    async_setup_price_source_api(hass)
    async_setup_grid_tariff_api(hass)
    async_setup_site_price_api(hass)
    async_setup_entsoe_key_api(hass)
    async_setup_setup_api(hass)
    async_setup_entity_config_api(hass)
    async_setup_identification_api(hass)
    async_setup_charge_limit_api(hass)
    async_setup_own_mode_api(hass)
    async_setup_import_target_api(hass)
    async_setup_power_month_api(hass)
    async_setup_strings_api(hass)
    async_setup_house_api(hass)
    async_setup_plan_api(hass)
    async_setup_house_now_api(hass)
    async_setup_heat_api(hass)
    async_setup_pool_spa_api(hass)
    async_setup_house_history_api(hass)
    async_setup_year_review_api(hass)
    async_setup_house_loads_api(hass)
    async_setup_heat_history_api(hass)
    async_setup_detected_api(hass)
    async_setup_target_suggestion_api(hass)
    async_setup_camera_api(hass)
    async_setup_debug_api(hass)
    async_setup_beta_api(hass)
    async_setup_blueprints_api(hass)
    async_setup_site_view_api(hass)
    async_setup_phones_api(hass)
    async_setup_notification_phones_api(hass)
    async_setup_make_home_api(hass)
    # Static route for the bundled card asset, versioned by the manifest.
    await async_setup_card_asset(hass)
    async_register_pairing(hass)
    async_register_site_webhooks(hass)
    # SpotNav's automation blueprints, copied to blueprints/automation/spotnav/ when they differ and were not edited
    # (`blueprint_install.py`).
    hass.async_create_background_task(async_install_blueprints(hass), "spotnav blueprints")
    # Once Home Assistant has started (every entry known), the chargers' own area and fees move to electricity
    # price entries, once per installation (`pricing/price_setup.py`).
    async_at_started(hass, _async_at_started_migration)
    return True


async def _async_at_started_migration(hass: HomeAssistant) -> None:
    hass.async_create_task(async_start_price_migration(hass), "spotnav price migration")


@callback
def _async_first_price_entry(hass: HomeAssistant) -> None:
    """A charger or site was set up: the installation's first electricity price entry, if it has none yet."""
    hass.async_create_task(async_ensure_first_price_entry(hass), "spotnav first price entry")


def _loaded_sites(hass: HomeAssistant) -> list[Any]:
    return [
        site for entry in hass.config_entries.async_entries(DOMAIN) if (site := site_data(hass, entry.entry_id)) is not None
    ]


async def _async_stop_hand_back(hass: HomeAssistant) -> None:
    """Home Assistant's shutdown job (its first stop stage, before the background tasks are cancelled): every site
    shuts down at once, handing back its hardware test, home battery, export limit and heat path by
    `SITE_STOP_HAND_BACK_S` from now, as the stop listener would.

    Waited for at most `SHUTDOWN_JOB_WAIT_S`; a site's shutdown is never cancelled with this wait and the stop
    listener (`_async_stop`) waits for what is left. The chargers have no hand-back of their own at a stop (stopping
    Home Assistant does not stop a charge); their sessions are saved by the stop listener."""
    sites = _loaded_sites(hass)
    if not sites:
        return
    deadline = asyncio.get_running_loop().time() + SITE_STOP_HAND_BACK_S
    try:
        async with asyncio.timeout(SHUTDOWN_JOB_WAIT_S):
            results = await asyncio.gather(
                *(site.controller.async_shutdown(deadline) for site in sites), return_exceptions=True
            )
    except TimeoutError:
        _LOGGER.info(
            "SpotNav: the sites' hand-back runs on past Home Assistant's shutdown jobs (%ss); the stop waits for it",
            SHUTDOWN_JOB_WAIT_S,
        )
        return
    for site, result in zip(sites, results, strict=True):
        if isinstance(result, BaseException):
            # Logged in full by the stop listener, which awaits the same shutdown.
            _LOGGER.debug("SpotNav site %s: the hand-back at stop failed", site.controller.entry_id, exc_info=result)


async def _async_stop(hass: HomeAssistant, _event: Event | None = None) -> None:
    """Home Assistant is stopping: silence the sites' load balancing, the boundaries and previews, then the
    price manager.

    Settings and installed plans are left alone; stopping Home Assistant is not an instruction to
    stop charging. A site's controller is shut down as its unload would (no entry is unloaded): its timers and
    listeners end, and no apply pass of it reaches a charger while Home Assistant stops.

    The chargers' sessions are saved first, then every site shuts down at once: each hands back its hardware test,
    home battery and heat path by `SITE_STOP_HAND_BACK_S`, then saves, all of them within `SITE_STOP_TOTAL_S` (what
    is not handed back stays stored and is handed back at the next start, and is logged), so a slow plant neither
    costs the sessions nor holds Home Assistant's stop.
    """
    loaded = [
        data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if (data := charger_data(hass, entry.entry_id)) is not None
    ]
    for data in loaded:
        try:
            await data.controller.async_flush_session()
        except Exception:  # noqa: BLE001 - saved again below; the battery's hand-back must still run
            _LOGGER.warning("SpotNav: saving a charge session at stop failed", exc_info=True)
    if (sessions := getattr(domain_data(hass), "session_store", None)) is not None:
        # Saved before the sites too: their shutdown may use up the stop's time.
        try:
            await sessions.async_flush()
        except Exception:  # noqa: BLE001 - flushed again at the end
            _LOGGER.warning("SpotNav: saving the sessions at stop failed", exc_info=True)
    sites = _loaded_sites(hass)
    # Already started by the shutdown job (`_async_stop_hand_back`) where Home Assistant ran it: this waits for it.
    deadline = asyncio.get_running_loop().time() + SITE_STOP_HAND_BACK_S
    try:
        async with asyncio.timeout(SITE_STOP_TOTAL_S):
            results = await asyncio.gather(
                *(site.controller.async_shutdown(deadline) for site in sites), return_exceptions=True
            )
        for site, result in zip(sites, results, strict=True):
            if isinstance(result, BaseException):
                _LOGGER.warning("SpotNav site %s: the shutdown at stop failed", site.controller.entry_id, exc_info=result)
    except TimeoutError:
        _LOGGER.warning(
            "SpotNav: the sites' shutdown did not finish within %ss of the stop; what they still hold is handed back at"
            " the next start", SITE_STOP_TOTAL_S,
        )
    for data in loaded:
        if data.executor is not None:
            await data.executor.async_shutdown()
    for data in loaded:
        # No entry is unloaded, so no controller's shutdown saves what the charge-ownership core still has unsaved.
        await data.controller.async_flush_session()
        # Nor what the debug bundle keeps of its plug-ins (Home Assistant's final write would, a little later).
        if (day := getattr(data, "debug_day", None)) is not None:
            await day.async_flush()
    for data in loaded:
        if data.preview is not None:
            await data.preview.async_shutdown()
    manager = domain_data(hass).price_refresh
    if manager is not None:
        await manager.async_shutdown()
        domain_data(hass).price_refresh = None
    repository = domain_data(hass).price_repository
    if repository is not None:
        repository.stop_following_providers()
    fx_rates = domain_data(hass).fx_rates
    if fx_rates is not None:
        await fx_rates.async_stop()
    if (buffer := getattr(domain_data(hass), "log_buffer", None)) is not None:
        await buffer.async_flush()
    if (beta := getattr(domain_data(hass), "beta", None)) is not None:
        await beta.async_stop()
    if (holidays := getattr(domain_data(hass), "holidays", None)) is not None:
        holidays.async_stop()
    if (sessions := getattr(domain_data(hass), "session_store", None)) is not None:
        # Both session stores current at a clean stop.
        await sessions.async_flush()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry_kind(entry) == ENTRY_TYPE_PRICE:
        # An electricity price is neither a charger nor a site: nothing it does can be a Repairs issue.
        return await _async_setup_price_entry(hass, entry)
    if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SITE:
        loaded = await _async_setup_site_entry(hass, entry)
    else:
        loaded = await _async_setup_charger_entry(hass, entry)
    if loaded:
        # An entry that arrives or changes can make two chargers one, or give a site its first charger.
        await async_sync_resolution_repairs(hass)
    return loaded


def _drop_core_ownership_choice(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """An earlier release let a charger keep the logic before the charge-ownership core (`CONF_CORE_OWNERSHIP` false).
    That logic is gone: the key is dropped from the entry's data once, before the controller reads it. A charger has no
    update listener, so this reloads nothing. A charger that had kept the previous logic says so once in the log."""
    if CONF_CORE_OWNERSHIP not in entry.data:
        return
    data = dict(entry.data)
    previous = data.pop(CONF_CORE_OWNERSHIP) is False
    hass.config_entries.async_update_entry(entry, data=data)
    if previous:
        _LOGGER.info(
            "SpotNav charger %s: the previous logic is no longer available; this charger uses the current logic",
            entry.title or entry.entry_id,
        )


async def _async_setup_charger_entry(hass: HomeAssistant, entry: ChargerConfigEntry) -> bool:
    """One charger: its controller, its authority boundary, solar, Auto, its webhook, its entities."""
    _drop_core_ownership_choice(hass, entry)

    def _read_soc(vehicle_id: str | None) -> SocReading | None:
        """Read the state of charge a plan's target is enforced against.

        The charger-side source is preferred while live; the vehicle reading is the fallback, resolved
        by `vehicle_discovery` so the reported and the enforced value are the same number. A sleeping
        car yields a reading with no usable value, not "no vehicle".
        """
        charger_reading = resolve_charger_soc_reading(hass, controller.charge_control)
        live = charger_soc_live(hass, dict(entry.data))
        if live is None and charger_reading is not None and charger_reading.soc_percent is not None:
            return charger_reading
        return choose_soc_reading(
            charger_reading,
            resolve_soc_reading(hass, vehicle_id=vehicle_id, entity_id=vehicle_soc_entity_id(hass, vehicle_id)),
            charger_live=live,
        )

    # A detected charger stored without its lifetime register gets the one detection finds now, before
    # the controller reads its config (`energy_register.py`).
    async_store_detected_register(hass, entry)
    # A charger on a charge point with several connectors reads its own connector's currents (`connector_currents.py`).
    async_move_to_own_connector(hass, entry)
    # A stored measured current that is a setting is never read as one, and a missing status sensor is filled in where
    # the charger's own device has exactly one (`connector_currents.py`).
    async_repair_charger_entities(hass, entry)
    # With no register at all, a detected charger whose integration has none counts the energy from its own power.
    charger_power = charger_power_counted(hass, dict(entry.data))
    own_power = charger_own_power(hass, dict(entry.data))
    def _learned_kwh_per_percent(vehicle_id: str | None, capacity: float | None) -> float | None:
        # The planner's learned figure for the car it plans for, once trusted, or standing in for a battery size
        # nobody states (`planning/learned_energy.py`); the preview is made after the reader, so nothing is learned
        # before it exists.
        preview = data.preview
        return None if preview is None else preview.learned_energy(vehicle_id, capacity).kwh_per_percent_for(capacity)

    # The one state-of-charge source both the planner and the stop decision read.
    soc_reader = SocReader(
        hass,
        entry.entry_id,
        raw_reader=_read_soc,
        register_entity_id=lambda: controller.energy_register_entity_id,
        charge_control=lambda: controller.charge_control,
        remembered_capacity=lambda vehicle_id: stored_capacity_kwh(hass, vehicle_id),
        plugged_in_since=lambda: controller.plugged_in_since,
        learned_kwh_per_percent=lambda vehicle_id, capacity: _learned_kwh_per_percent(vehicle_id, capacity),
        charging=lambda: controller.charging,
    )
    await soc_reader.async_load()
    entry.async_on_unload(soc_reader.async_shutdown)
    controller = ChargingController(
        hass,
        entry.entry_id,
        dict(entry.data),
        soc_reader=soc_reader.read,
        vehicle_limit_reader=soc_reader.vehicle_max_percent,
        charger_power_entity_id=charger_power,
        own_power_entity_id=own_power,
        power_parts=charger_power_parts(hass, dict(entry.data), charger_power or own_power),
    )
    data = entry.runtime_data = ChargerData(controller=controller, soc_reader=soc_reader)
    entry.async_on_unload(controller.async_shutdown)
    await _async_start_debug_day(hass, entry, data, controller)

    settings_store = domain_data(hass).auto_store
    price_manager = domain_data(hass).price_refresh
    if settings_store is not None:
        # An older release's settings `phases` moves to the vehicle or the charger before anything plans.
        await async_migrate_settings_phases(hass, entry.entry_id)
        # The boundary comes first so the preview can apply on the first calculation of a reload.
        executor = data.executor = AutoExecutor(hass, controller, settings_store)
        entry.async_on_unload(executor.async_shutdown)
        await executor.async_start()
        # Solar execution needs only the executor, controller and settings store.
        solar = data.solar = async_setup_solar_execution(
            hass, entry.entry_id, controller, executor, settings_store
        )
        entry.async_on_unload(solar.async_stop)
        if data.debug_day is not None:
            solar.decision_listener = data.debug_day.note_solar
        # A strategy change to `solar` hands a charge the sun keeps over to it instead of stopping it.
        executor.set_sun_keeps_probe(solar.sun_keeps_charge)
        entry.async_on_unload(lambda: executor.set_sun_keeps_probe(None))
        # Hybrid window-end handoff: inert for a charger not on `solar`/`hybrid`
        # (the coordinator reports `state=None`).
        controller.set_end_window_guard(solar.carries_past_window)
        # A charge that starts by itself outside a window is held back, except while Auto is paused
        # by the person (an Auto plan only) or solar execution is running the charger.
        controller.set_hold_guard(
            lambda: (
                (plan := controller.plan) is not None
                and plan.auto_owned
                and pause_blocks_execution(settings_store.settings(entry.entry_id))
            )
            or sun_runs_charger(solar_execution_state(hass, entry.entry_id))
        )
        # The same guard's sun's part on its own, for the charge-ownership core (which decides the pause's part).
        controller.set_solar_hold_probe(lambda: sun_runs_charger(solar_execution_state(hass, entry.entry_id)))
        if price_manager is not None:
            # The charger's record is read back before the first calculation, its plan not armed yet: the calculation
            # then reconciles with the plan and the charge as they were before the restart (the same plan is kept, a
            # window charging now is not cut short), and a plan it installs never saves over a record not read yet.
            await controller.async_initialize(arm=False)
            await _async_setup_auto_preview(hass, entry, data, settings_store, price_manager)

    # Before the webhook, whose `push_register` writes it.
    push = data.push = ChargerPush(hass, entry.entry_id)
    await push.async_load()
    async_register_charger_webhook(hass, entry)
    await async_restore_execution(controller, data.executor, data.preview)
    if data.debug_day is not None:
        # A car plugged in before this release kept plug-ins: its plug-in is the first one kept.
        data.debug_day.ensure_session(
            controller.plugged_in_at if controller.adapter.vehicle_connected() is True else None
        )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # After the platforms, so a smart plug's integrated-energy sensor already stands in for the register.
    _async_start_session_recorder(hass, entry, data, controller)
    # Still no register: take the charger's own as soon as its integration registers or reports one.
    async_watch_for_register(hass, entry, controller)
    await _async_start_promises(hass, entry, data)
    await _async_start_notifier(hass, entry, data, controller)
    await _async_start_identifier(hass, entry, data, controller)
    # A charger the flow was asked to add to the site joins it now that its entry id exists.
    await async_apply_site_join(hass, entry)
    # Enabled again: a site that left it alone while it was disabled takes it on again.
    async_reload_sites_of(hass, entry.entry_id, governed=False)
    # After the join, so the site's wiring and fuse are known to the defaults.
    await async_seed_first_run(hass, entry, controller, data.preview)
    # No electricity price yet: the first one, from Home Assistant's location (`pricing/price_setup.py`).
    _async_first_price_entry(hass)
    # A target stored before targets were the car's becomes its car's.
    await async_adopt_vehicle_target(hass, entry.entry_id)
    if (
        price_manager is not None
        and settings_store is not None
        and settings_store.settings(entry.entry_id).area_id is None
        and settings_store.suggested(entry.entry_id)
    ):
        # No area list was there when the defaults were written, so the area is empty: suggest it when the
        # list first answers, then stop listening.
        remove_listener: list[Any] = []

        @callback
        def _on_catalogue(snapshot) -> None:
            if snapshot.catalogue is None:
                return
            for remove in remove_listener:
                remove()
            remove_listener.clear()
            hass.async_create_task(async_seed_first_run(hass, entry, controller, data.preview))
            _async_first_price_entry(hass)

        remove_listener.append(price_manager.add_catalogue_listener(_on_catalogue))
        entry.async_on_unload(lambda: [remove() for remove in remove_listener])
    return True


async def async_restore_execution(
    controller: ChargingController, executor: AutoExecutor | None, preview: AutoPlannerController | None
) -> None:
    """Bring a charger's saved state back and arm its plan, after the preview's first calculation, and decide the
    restored plan against that calculation's answer before anything else can start it.

    The record itself is read before the first calculation (`async_initialize(arm=False)` in the setup), so the
    calculation reconciles with the restored plan: the same plan is kept, and one it installs replaces it (armed by its
    install). Here the plan is armed, unless an install armed it already; a window open now is started through its
    checks, which ask the execution boundary whether the plan is superseded by a wait
    (`AutoExecutor.superseded_by_wait`, from the first calculation's answer): such a plan starts nothing. A restored plan
    is reconciled with a calculation of its own right after, which clears a superseded plan (and stops its own charge),
    and publishes the restored plan's execution facts (`applied_identity`). A controller not restored yet (no preview)
    is restored and armed here."""
    await controller.async_initialize()
    if executor is None:
        return
    # The restored record may carry an older release's person's Stop, and a manual Start's charge is watched again.
    await executor.async_after_restore()
    if preview is None or controller.plan is None:
        return
    try:
        await preview.async_recalculate()
    except Exception as err:  # noqa: BLE001 - the next calculation (a price, a reading, a timer) decides it
        _LOGGER.warning("Deciding the restored plan failed: %s", type(err).__name__)


def _async_start_session_recorder(
    hass: HomeAssistant, entry: ChargerConfigEntry, data: ChargerData, controller: ChargingController
) -> None:
    """The charger's charge-session recorder: it watches the charge and keeps the record."""
    session_store = domain_data(hass).session_store
    if session_store is None:
        return
    recorder = data.sessions = SessionRecorder(
        hass,
        entry.entry_id,
        session_store,
        facts=lambda: session_facts(hass, controller),
        prices=lambda now: price_book_for(hass, entry.entry_id, now),
        consume_cause=controller.consume_start_cause,
        subscribe=controller.add_charge_state_listener,
        start_soc=lambda: soc_percent_now(hass, entry.entry_id),
    )
    entry.async_on_unload(recorder.async_shutdown)
    recorder.async_start()
    _async_schedule_history_import(hass, entry, data, controller, session_store)


async def _async_start_notifier(
    hass: HomeAssistant, entry: ChargerConfigEntry, data: ChargerData, controller: ChargingController
) -> None:
    """The charger's notifier: the chosen events to the chosen phones (`notifications/notifier.py`)."""
    store = domain_data(hass).auto_store
    if store is None:
        return

    def _currency() -> str | None:
        source = price_source_for(hass, entry.entry_id)
        return None if source is None else source.currency

    notifier = data.notifier = ChargerNotifier(
        hass,
        entry.entry_id,
        name=lambda: entry.title,
        controller=controller,
        store=store,
        sessions=domain_data(hass).session_store,
        currency=_currency,
        push=data.push,
    )
    await notifier.async_load()
    entry.async_on_unload(notifier.async_shutdown)
    notifier.async_start(data.preview)


async def _async_start_promises(hass: HomeAssistant, entry: ChargerConfigEntry, data: ChargerData) -> None:
    """What must not happen at the charger, counted for the diagnostics (`execution/promises_runtime.py`)."""
    promises = data.promises = ChargerPromises(hass, entry.entry_id, lambda now: read_facts(data, now))
    entry.async_on_unload(promises.async_shutdown)
    await promises.async_start()


async def _async_start_debug_day(
    hass: HomeAssistant, entry: ChargerConfigEntry, data: ChargerData, controller: ChargingController
) -> None:
    """The debug bundle's last plug-ins of this charger and, while it is in no site, its minute rows, kept across
    restarts (`debug_day.py`). Read before the controller starts, so the plug-in it sees first finds them."""

    def _strategy() -> str | None:
        store = domain_data(hass).auto_store
        return None if store is None else store.settings(entry.entry_id).strategy

    def _vehicle(plugged_in_at: str | None) -> dict[str, Any] | None:
        identifier = data.identifier
        last = None if identifier is None else identifier.last_plug_in()
        if last is None or not last.get("vehicle_id"):
            return None
        # Only a car identified at this plug-in (its identification began at most a minute before it was seen).
        began = dt_util.parse_datetime(last.get("plugged_in_at") or "")
        plugged = dt_util.parse_datetime(plugged_in_at or "")
        if began is None or (plugged is not None and began < plugged - timedelta(minutes=1)):
            return None
        return {"vehicle_id": last["vehicle_id"], "method": last.get("method")}

    day = data.debug_day = ChargerDay(
        hass,
        entry.entry_id,
        strategy=_strategy,
        vehicle=_vehicle,
        row=lambda: charger_alone_values(hass, entry.entry_id),
    )
    await day.async_load()
    controller.set_debug_day(day)
    day.start()

    async def _stop() -> None:
        controller.set_debug_day(None)
        if data.solar is not None:
            data.solar.decision_listener = None
        await day.async_shutdown()

    entry.async_on_unload(_stop)


async def _async_start_identifier(
    hass: HomeAssistant, entry: ChargerConfigEntry, data: ChargerData, controller: ChargingController
) -> None:
    """Which car is plugged in, when more than one can charge here (`vehicles/identification.py`)."""
    store = domain_data(hass).auto_store
    if store is None:
        return
    camera = data.camera = CameraIdentification(hass, entry.entry_id, store)
    await camera.async_load()
    identifier = data.identifier = VehicleIdentifier(
        hass, entry.entry_id, controller=controller, store=store, notifier=data.notifier, camera=camera
    )
    entry.async_on_unload(identifier.async_shutdown)
    await identifier.async_load()
    identifier.async_start(data.preview)


def _async_schedule_history_import(
    hass: HomeAssistant,
    entry: ChargerConfigEntry,
    data: ChargerData,
    controller: ChargingController,
    session_store: SessionStore,
) -> None:
    """Import the charges from before the sessions feature, once, in the background after start-up."""
    importer = data.history_import = HistoryImporter(
        hass,
        entry.entry_id,
        session_store,
        register_entity=lambda: controller.energy_register_entity_id,
        energy_from_power=lambda: controller.energy_from_power,
    )

    async def _import(_now: datetime) -> None:
        await importer.async_run()

    @callback
    def _begin(_hass: HomeAssistant) -> None:
        entry.async_on_unload(async_call_later(hass, HISTORY_IMPORT_DELAY_S, _import))

    entry.async_on_unload(async_at_started(hass, _begin))
    # The same re-price once a night, so a long-running HA prices late-arriving history without a restart.
    entry.async_on_unload(importer.schedule_daily())


async def _async_setup_auto_preview(
    hass: HomeAssistant,
    entry: ChargerConfigEntry,
    data: ChargerData,
    settings_store,
    price_manager,
) -> None:
    """The charger's market display observation and Auto preview, beside its controller."""
    entry_id = entry.entry_id
    assert data.executor is not None

    def _live_vehicle_facts(vehicle_id: str) -> LiveVehicleFacts | None:
        return live_vehicle_facts(hass, data.soc_reader, vehicle_id, charger_vehicle_ids(hass, entry_id))

    def _vehicle_update(vehicle_id: str, ask: bool) -> None:
        # A target waits for the car's new level: hear of the next reading, and ask the car's integration
        # to read it again once per charge (`refresh_vehicle`'s own call and interval, never a wake-up).
        data.soc_reader.notify_next_reading()
        if ask:
            entry.async_create_background_task(
                hass, async_ask_vehicle_update(hass, vehicle_id), f"{entry_id} vehicle refresh"
            )

    def _fresh(vehicle_id: str) -> Callable[[], bool]:
        # A reading the car reported lately (not estimated forward): nothing to wake the car for.
        def fresh() -> bool:
            reading = data.soc_reader.read(vehicle_id)
            return (
                reading is not None
                and not reading.estimated
                and reading.soc_percent is not None
                and reading.age_s is not None
                and reading.age_s <= SOC_FRESH_MAX_AGE_S
            )

        return fresh

    async def _reading_wake(vehicle_id: str, occasion: str) -> None:
        # A plan's window the car drew nothing in, on a level read before it (`planning/no_draw_wake.py`): hear of
        # the next reading, ask the car's integration to read it again, and wake the car once for this plug-in when
        # its wake is turned on and the re-read brings nothing fresh (`vehicle_wake`).
        data.soc_reader.notify_next_reading()
        await async_ask_vehicle_update(hass, vehicle_id, wake_occasion=occasion, fresh=_fresh(vehicle_id))

    def _consumption(vehicle_id: str) -> float | None:
        return consumption_kwh_per_10km(
            hass, resolve_target_vehicle(hass, vehicle_id or None, charger_vehicle_ids(hass, entry_id))[0]
        )

    # The display need for the market is independent of execution; shared with the preview's
    # per-area stream and released on this entry's unload.
    observation = data.observation = MarketObservation(hass, entry_id, settings_store, price_manager)
    entry.async_on_unload(observation.async_close)
    # The power the car really draws, learned from the plan's own charges (`planning/learned_power.py`).
    learned = LearnedPowerStore(hass, entry_id)
    await learned.async_load()
    # The wall energy one percent of the car's battery takes, learned the same way (`planning/learned_energy.py`).
    learned_energy = LearnedEnergyStore(hass, entry_id)
    await learned_energy.async_load()
    preview = data.preview = AutoPlannerController(
        hass,
        entry_id,
        settings_store,
        price_manager,
        executor=data.executor,
        vehicle_reader=_live_vehicle_facts,
        consumption_reader=_consumption,
        observation=observation,
        vehicle_update=_vehicle_update,
        reading_wake=_reading_wake,
        learned=learned,
        learned_energy=learned_energy,
    )
    entry.async_on_unload(preview.async_shutdown)

    # Before the first plan: it arms what listens to the car (`_async_arm_target_listener`).
    def _planned_car() -> str | None:
        # The car Auto plans for: none for a guest's (`resolve_target_vehicle`).
        return resolve_target_vehicle(
            hass, settings_store.settings(entry_id).target.vehicle_id, charger_vehicle_ids(hass, entry_id)
        )[0]

    data.controller.set_planned_car(_planned_car)
    entry.async_on_unload(lambda: data.controller.set_planned_car(None))
    await preview.async_start()

    def _soc_moved() -> None:
        # New session or real progress, or the car's battery size or limit became known or changed: plan again from
        # what is known now. A target's need and "Fill"'s room both follow the car's level and battery size. Not
        # while the charger says the car is unplugged: a car driving reports a lower level every few minutes, and
        # each plan for it was installed and armed for nothing (27 November: some 50 plans in six hours away);
        # the plug-in plans again from the latest level (`AutoPlannerController.note_connection`).
        if data.controller.known_connected is False:
            return
        settings = settings_store.settings(entry_id)
        # A kWh need is counted, not read, but it follows the battery's room while that caps it, and from a car's own
        # end in this plug-in, when its plan may be cleared (`async_end_plan_car_full`): each lower level or raised
        # limit gives more room. Asked of the end too, since a snapshot is published only after its plan is applied:
        # room that comes while a plan is being cleared would be missed on the snapshot alone.
        room = data.controller.car_ended_at is not None or preview.snapshot().room_limited
        if settings.driver == DRIVER_TARGET_SOC or settings.fill_to_limit or room:
            entry.async_create_task(hass, preview.async_recalculate(), f"{entry_id} recalculate")
        data.controller.note_car_level()

    data.soc_reader.set_on_reading(_soc_moved)

    def _car_ended(vehicle_id: str | None, _full: bool) -> None:
        # The car stopped taking the plan's charge by itself: hear of its next reading, ask its integration once to
        # read it again (`refresh_vehicle`'s own call and interval), and plan again from what is known now (a car
        # full by the estimate, or a stale reading the charge already covered, waits for that reading instead of
        # being planned again). While the plan waits for the car's level, or is done for the plug-in with no level read
        # (a kWh plan, say; never for a guest's car, which is not the one known here), a car whose wake is turned on is
        # woken once for this end when the re-read brings nothing fresh (`vehicle_wake`).
        data.soc_reader.notify_next_reading()
        car = vehicle_id or resolve_target_vehicle(
            hass, settings_store.settings(entry_id).target.vehicle_id, charger_vehicle_ids(hass, entry_id)
        )[0]
        if car:
            ended_at = data.controller.car_ended_at
            done = data.controller.car_ended_done is not None and not is_guest(settings_store.settings(entry_id))
            occasion = (
                f"car_ended:{ended_at.isoformat()}"
                if ended_at is not None and (data.controller.car_ended_wait is not None or done)
                else None
            )
            # What it reads plans again (`_soc_moved`, a kWh need too once the car ended its charge): the plan's last
            # window may have ended meanwhile, and the kWh left been planned without it.
            entry.async_create_background_task(
                hass,
                async_ask_vehicle_update(hass, car, wake_occasion=occasion, fresh=_fresh(car)),
                f"{entry_id} vehicle refresh",
            )
        entry.async_create_task(hass, preview.async_recalculate(), f"{entry_id} recalculate")

    data.controller.set_car_ended_observer(_car_ended)
    entry.async_on_unload(lambda: data.controller.set_car_ended_observer(None))

    def _ask_reading(vehicle_id: str | None) -> bool:
        # Only an estimate says the target is reached: ask the car's integration to read it again (its own
        # interval), and hear of the answer however little it moved. A car with nothing to re-read offers no
        # refresh, and the estimate decides with its margin. A car whose wake is turned on is woken once for this
        # plug-in when the re-read brings nothing fresh (`vehicle_wake`), inside the same wait for the answer.
        if not vehicle_id or not vehicle_reading_entity_ids(hass, vehicle_id):
            return False
        data.soc_reader.notify_next_reading()
        plugged_in_at = data.controller.plugged_in_at
        occasion = f"target:{'' if plugged_in_at is None else plugged_in_at.isoformat()}"
        entry.async_create_background_task(
            hass,
            async_ask_vehicle_update(hass, vehicle_id, wake_occasion=occasion, fresh=_fresh(vehicle_id)),
            f"{entry.entry_id} vehicle refresh for the target",
        )
        return True

    data.controller.set_reading_asker(_ask_reading)
    entry.async_on_unload(lambda: data.controller.set_reading_asker(None))

    def _car_start_target() -> tuple[str | None, float | None]:
        # The car the charger plans for and its target, as the settings name them, for the car refusing the offered
        # current outside the plan's charge (`execution/car_start.py`).
        settings = settings_store.settings(entry_id)
        vehicle_id, _ = resolve_target_vehicle(hass, settings.target.vehicle_id, charger_vehicle_ids(hass, entry_id))
        return vehicle_id, settings.target.target_percent if settings.driver == DRIVER_TARGET_SOC else None

    data.controller.set_car_start_target(_car_start_target)
    entry.async_on_unload(lambda: data.controller.set_car_start_target(None))

    def _floor_inputs() -> FloorInputs | None:
        # The car the charger plans for, read as the planner reads it, with no side effect on the planner's wait.
        settings = settings_store.settings(entry_id)
        vehicle_id, _ = resolve_target_vehicle(hass, settings.target.vehicle_id, charger_vehicle_ids(hass, entry_id))
        if vehicle_id is None:
            return None
        floor = stored_properties(hass, vehicle_id).min_percent
        if floor is None:
            return FloorInputs(min_percent=None, target_percent=None, vehicle_max_percent=None, soc_percent=None)
        data.soc_reader.ensure_watch(vehicle_id)
        reading = data.soc_reader.read(vehicle_id)
        return FloorInputs(
            min_percent=floor,
            target_percent=settings.target.target_percent if settings.driver == DRIVER_TARGET_SOC else None,
            vehicle_max_percent=data.soc_reader.vehicle_max_percent(vehicle_id),
            soc_percent=None if reading is None else reading.soc_percent,
            soc_estimated=bool(reading is not None and reading.estimated),
            soc_age_s=None if reading is None else reading.age_s,
        )

    # The car's minimum charge level: decided again at every change of the charger, every calculation (a new
    # reading plans again) and every half minute.
    floor = data.min_soc = MinSocFloor(hass, entry_id, data.executor, settings_store, _floor_inputs)
    floor.async_start()
    entry.async_on_unload(floor.async_stop)
    entry.async_on_unload(preview.add_listener(floor.async_poke))

    def _on_connection(event: str) -> bool:
        # A plug-in or an unplug: plan again (the need counted afresh for a new plug-in), and let Auto
        # start a window open now once it has, for a plan it owns.
        handled = preview.note_connection(event)
        plan = data.controller.plan
        return handled and (plan is None or plan.auto_owned)

    data.controller.set_connection_handler(_on_connection)
    entry.async_on_unload(lambda: data.controller.set_connection_handler(None))
    # One shared market fetch per installation; awaited so entities exist when setup returns.
    await price_manager.async_ensure_catalogue()
    # The boundary reads the live price identity from the preview and publishes through it.
    data.executor.attach_preview(preview)


async def _async_setup_site_entry(hass: HomeAssistant, entry: SiteConfigEntry) -> bool:
    """Set up a site (a home: load balancing, house, battery, heat) entry, and its webhook."""
    # Registered whatever the load state (a new or just migrated site here; every known one at the integration's
    # setup) and kept across unloads: a site not loaded answers `spotnav_site_unloaded`, never "gone".
    async_ensure_site_webhook(hass, entry)
    # A copy of this site before (a reload, a setup retried after a failure) hands back and saves first: the two
    # never write to the plant at once, and the old one never saves over what this one reads and writes.
    if not await async_wait_for_shutdown(hass, entry.entry_id, SITE_SHUTDOWN_WAIT_S):
        raise ConfigEntryNotReady("the site's previous run is still handing its devices back")
    if hass.state is not CoreState.running:
        # At boot every entry is known once Home Assistant has started: then drop members a former
        # version left behind when their charger was deleted, and reload if any were.
        # Not tied to the entry's unload: a once-listener that has fired cannot be removed again.
        async def _prune(_event: Event) -> None:
            if entry.state is ConfigEntryState.LOADED and prune_missing_members(hass, entry):
                await hass.config_entries.async_reload(entry.entry_id)

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _prune)
    # Former settings, now fixed (`LEGACY_SITE_KEYS`): a site always calculates, also one stored "off", and
    # damps and caps yield steps by the fixed values, whatever it had stored.
    if any(key in entry.data for key in LEGACY_SITE_KEYS):
        hass.config_entries.async_update_entry(
            entry, data={key: value for key, value in entry.data.items() if key not in LEGACY_SITE_KEYS}
        )
    # A member charger whose platform names its own measured current (Easee) gets that source without
    # redoing the site; what a person set stays.
    filled = backfill_profile_measured_sources(hass, entry)
    if filled is not None:
        hass.config_entries.async_update_entry(entry, data=filled)
    # A member whose charger entry is disabled was handed back and is left to itself (`balanced_members`).
    members = list(entry.data.get(CONF_CHARGER_ENTRY_IDS) or [])
    controller = SiteCapacityController(
        hass, entry.entry_id, {**entry.data, CONF_CHARGER_ENTRY_IDS: balanced_members(hass, members)}
    )
    entry.runtime_data = SiteData(controller)
    # The cars' energy per hour for the house forecast's hours filled from the statistics (the site never imports
    # the API, so the setup wires it).
    controller.house_forecast.car_kwh_by_hour = partial(async_car_kwh_by_hour, hass, controller)
    # The shutdown runs from `async_unload_entry`, awaited in full; these two only clean up a setup that failed
    # (the shutdown runs once, whoever asks). Unbound first (unload callbacks run last first): no member charger's
    # sun reads this controller once it is going.
    entry.async_on_unload(controller.async_shutdown)
    entry.async_on_unload(partial(async_unbind_solar_execution, hass, controller))
    entry.async_on_unload(partial(forget_cached_flow, hass, entry.entry_id))
    entry.async_on_unload(partial(forget_cached_heat, hass, entry.entry_id))
    entry.async_on_unload(partial(forget_cached_history, hass, entry.entry_id))
    entry.async_on_unload(partial(forget_cached_savings, hass, entry.entry_id))
    entry.async_on_unload(partial(forget_cached_loads, hass, entry.entry_id))
    entry.async_on_unload(partial(forget_cached_heat_history, hass, entry.entry_id))
    await controller.async_initialize()
    # The year's review (`year_review/runtime.py`): its store, the fuse's episode count and the nightly run.
    year_review = SiteYearReview(hass, entry.entry_id, controller)
    entry.async_on_unload(year_review.async_close)
    await year_review.async_start()
    entry.runtime_data.year_review = year_review
    # Entry load order is not guaranteed: rebind every member charger's solar coordinator now
    # that this controller exists (also covers this site reloading).
    async_rebind_solar_execution(hass, list(entry.data.get(CONF_CHARGER_ENTRY_IDS) or []))
    await hass.config_entries.async_forward_entry_setups(entry, SITE_PLATFORMS)
    # No electricity price yet: the first one, from Home Assistant's location (`pricing/price_setup.py`).
    _async_first_price_entry(hass)
    return True


async def _async_setup_price_entry(hass: HomeAssistant, entry: PriceConfigEntry) -> bool:
    """An electricity price: its area's prices with fees, through the shared price manager (`price_device.py`)."""
    manager = domain_data(hass).price_refresh
    if manager is None:
        # Domain setup creates the manager before any entry; without it there is nothing to price with.
        return False
    device = PriceDevice(hass, entry.entry_id, entry.data, manager, title=entry.title)
    entry.runtime_data = PriceData(device)
    entry.async_on_unload(device.async_stop)
    await device.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PRICE_PLATFORMS)
    # The chargers that price with this entry resolve their source again (`pricing/price_source.py`): when it
    # arrives, when its area or fees are saved, and when it goes (unloaded, disabled; removal is announced from
    # `async_remove_entry`, once the entry is gone).
    entry.async_on_unload(entry.add_update_listener(_async_price_entry_updated))
    entry.async_on_unload(lambda: async_price_sources_changed(hass, entry.entry_id))
    async_price_sources_changed(hass, entry.entry_id)
    return True


async def _async_price_entry_updated(hass: HomeAssistant, entry: PriceConfigEntry) -> None:
    """The entry's area, fees or name were saved (`async_write_price_entry`): its device takes them in place, the
    device keeps the entry's name, and every charger that prices with it is told."""
    entry.runtime_data.device.update_data(entry.data)
    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier((DOMAIN, entry.entry_id), entry.entry_id)
    if device is not None and device.name != entry.title:
        registry.async_update_device(device.id, name=entry.title)
    async_price_sources_changed(hass, entry.entry_id)


def _platforms_for(entry: ConfigEntry) -> list[str]:
    kind = entry_kind(entry)
    if kind == ENTRY_TYPE_SITE:
        return SITE_PLATFORMS
    return PRICE_PLATFORMS if kind == ENTRY_TYPE_PRICE else PLATFORMS


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a SpotNav entry.

    A site shuts down here, after its platforms: Home Assistant awaits this in full (an `async_on_unload` task only
    about ten seconds), so its hardware test, home battery and heat path are handed back and its stores saved before
    a reload sets it up again or a removal forgets its stores. Its platforms go first: one that fails to unload
    leaves the entry FAILED_UNLOAD, which cannot be reloaded, and the site then keeps running (load balancing, the
    chargers' start cap) rather than stand shut down until Home Assistant restarts. Inside the shutdown the site's
    own timers still stop before anything is handed back. Everything else stops through `async_on_unload`. An
    unload is not an instruction to stop charging.
    """
    unloaded = await hass.config_entries.async_unload_platforms(entry, _platforms_for(entry))
    if unloaded and entry_kind(entry) == ENTRY_TYPE_SITE and (site := site_data(hass, entry.entry_id)) is not None:
        # No member charger's sun reads the controller once it is going.
        async_unbind_solar_execution(hass, site.controller)
        await site.controller.async_shutdown()
        if not any(
            other.entry_id != entry.entry_id and entry_kind(other) == ENTRY_TYPE_SITE
            and other.state is ConfigEntryState.LOADED
            for other in hass.config_entries.async_entries(DOMAIN)
        ):
            # The last site's battery is handed back: an Emaldo box's MQTT subscriptions end with it.
            release_emaldo_mirror(hass)
        if entry.disabled_by is not None:
            # A disabled site does not come back by itself: as at a removal, a charge its load balancing held back is
            # given back or forgotten, since no regulator resumes it, and its single-phase conflict issue goes.
            await async_release_held_charges(hass, entry.data.get(CONF_CHARGER_ENTRY_IDS) or [])
            async_delete_phase_conflict_issue(hass, entry.entry_id)
            async_delete_split_phase_issue(hass, entry.entry_id)
            async_delete_inverter_meter_issue(hass, entry.entry_id)
            async_delete_unmeasured_phase_issue(hass, entry.entry_id)
    elif (
        unloaded
        and entry.disabled_by is not None
        and entry_kind(entry) == ENTRY_TYPE_CHARGER
        and (data := charger_data(hass, entry.entry_id)) is not None
    ):
        # A disabled charger does not come back by itself: it is handed back as at a removal, once its controller
        # has stopped and saved what the hand-back reads (its `async_on_unload` shutdown then finds nothing left).
        await data.controller.async_shutdown()
        data.controller.retire_record()
        await async_hand_back_charger(hass, entry, why="disabled")
        # Enabled again, it starts afresh: no stop or balancing pause of before is taken up again.
        await async_forget_handed_back(hass, entry.entry_id)
        # Its site leaves it alone while it is disabled.
        async_reload_sites_of(hass, entry.entry_id, governed=True)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """An entry was deleted for good: hand its charger back, take it out of its site and remove its own Auto
    state.

    Unload does not come here (a reload must find its settings). Charger entries only; a site entry
    never writes settings, and an electricity price keeps nothing but its entry (its numbers' last values
    are Home Assistant's restore state) and, while it is its area's last, the area's price sensor; the pointers to a
    removed electricity price are dropped.
    """
    if entry_kind(entry) == ENTRY_TYPE_PRICE:
        # No site or charger keeps a pointer to an entry that is gone.
        async_drop_pointers(hass, entry.entry_id)
        # The area's price sensor goes with its last price (a disabled one still counts): the area added again starts
        # with its usual source.
        area_id = entry.data.get(CONF_PRICE_AREA)
        others = [other for other in hass.config_entries.async_entries(DOMAIN) if other.entry_id != entry.entry_id]
        if area_id and all(
            entry_kind(other) != ENTRY_TYPE_PRICE or other.data.get(CONF_PRICE_AREA) != area_id for other in others
        ):
            await (await async_setup_price_store(hass)).async_set_price_sensor(area_id, None)
        async_price_sources_changed(hass, entry.entry_id)
        return
    if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SITE:
        # Its door closes for good, before anything here awaits: the id answers nothing any more.
        async_drop_site_webhook(hass, entry.entry_id)
    await async_sync_resolution_repairs(hass, (entry.entry_id,))
    if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SITE:
        # Its last run has handed back and saved (its unload awaited that; a setup that failed may still be at it):
        # the stores below are read and removed after it, never written again by it.
        if not await async_wait_for_shutdown(hass, entry.entry_id, SITE_SHUTDOWN_WAIT_S):
            _LOGGER.warning("SpotNav site %s: removed while its last run was still handing back", entry.entry_id)
        # Its load balancing is gone with it: a charge it held back is given back or forgotten.
        await async_release_held_charges(hass, entry.data.get(CONF_CHARGER_ENTRY_IDS) or [])
        # Its single-phase conflict issue too (the unload before this left it, as for a reload).
        async_delete_phase_conflict_issue(hass, entry.entry_id)
        async_delete_split_phase_issue(hass, entry.entry_id)
        async_delete_inverter_meter_issue(hass, entry.entry_id)
        async_delete_unmeasured_phase_issue(hass, entry.entry_id)
        await SiteHistory.async_remove_stored(hass, entry.entry_id)
        await DecisionRecorder.async_remove_stored(hass, entry.entry_id)
        await hass.async_add_executor_job(remove_archive, hass.config.config_dir, entry.entry_id)
        await SitePhasePeaks.async_remove_stored(hass, entry.entry_id)
        await SiteDemand.async_remove_stored(hass, entry.entry_id)
        await SiteHouseForecast.async_remove_stored(hass, entry.entry_id)
        await SiteSunReview.async_remove_stored(hass, entry.entry_id)
        await SiteYearReview.async_remove_stored(hass, entry.entry_id)
        await SiteCapacityController.async_remove_released(hass, entry.entry_id)
        from .site.demand_ceiling import SiteDemandCeiling  # noqa: PLC0415

        await SiteDemandCeiling.async_remove_stored(hass, entry.entry_id)
        await BatteryShadow.async_remove_stored(hass, entry.entry_id)
        await BatteryControl.async_remove_stored(hass, entry.entry_id, dict(entry.data))
        await SwitchLoadShadow.async_remove_stored(hass, entry.entry_id)
        await SiteSolarCorrection.async_remove_stored(hass, entry.entry_id)
        await SiteSolarShadow.async_remove_stored(hass, entry.entry_id)
        await HeatShadow.async_remove_stored(hass, entry.entry_id)
        await HeatControl.async_remove_stored(hass, entry.entry_id)
        await PoolSpaShadow.async_remove_stored(hass, entry.entry_id)
        await PoolSpaControl.async_remove_stored(hass, entry.entry_id)
        await SafetyNotice.async_remove_stored(hass, entry.entry_id)
        await HardwareTest.async_remove_stored(hass, entry.entry_id)
        await ChargerTestHold.async_remove_stored(hass, entry.entry_id)
        return
    # The charger is given back as SpotNav found it, as far as SpotNav knows: the current it had before SpotNav,
    # and a stop of SpotNav's own undone. Read before the stores below go (it is kept in the controller's).
    await async_hand_back_charger(hass, entry)
    await async_remove_controller_store(hass, entry.entry_id)
    async_leave_sites(hass, entry.entry_id)
    if (price_store := domain_data(hass).price_store) is not None:
        price_store.forget(entry.entry_id)
    await async_remove_auto_state(hass, entry.entry_id)
    await SocReader.async_remove_stored(hass, entry.entry_id)
    await ChargerPush.async_remove_stored(hass, entry.entry_id)
    if (phones := domain_data(hass).phones) is not None:
        await phones.async_forget_charger(entry.entry_id)
    await VehicleIdentifier.async_remove_stored(hass, entry.entry_id)
    await ReferenceStore.async_remove_stored(hass, entry.entry_id)
    await ChargerNotifier.async_remove_stored(hass, entry.entry_id)
    await OwnershipCoverage.async_remove_stored(hass, entry.entry_id)
    await ChargerDay.async_remove_stored(hass, entry.entry_id)
    await ChargerPromises.async_remove_stored(hass, entry.entry_id)
    await LearnedPowerStore.async_remove_stored(hass, entry.entry_id)
    await LearnedEnergyStore.async_remove_stored(hass, entry.entry_id)
    session_store = domain_data(hass).session_store
    if session_store is not None:
        await session_store.async_remove_charger(entry.entry_id)
        if not any(
            other.entry_id != entry.entry_id and entry_kind(other) == ENTRY_TYPE_CHARGER
            for other in hass.config_entries.async_entries(DOMAIN)
        ):
            # The last charger went: the record of charge sessions goes with it (both files).
            await session_store.async_remove_stores()
