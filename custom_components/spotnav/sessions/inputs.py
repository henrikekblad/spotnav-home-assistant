"""What a session recorder reads from a live charger: its facts and the prices around now.

The price book is the repository's held day documents for the charger's market, as raw spot intervals
(`costing.spot_intervals`): a session keeps the energy and those raw prices, and its cost is made when it is
read, with the fiscal choice the plan itself uses (`auto_controller.fiscal_choice_for`) as the person has it
then (`current_fiscal`). Yesterday is included so a session that runs past midnight keeps pricing.

The market and its fees are the charger's price source's (`pricing/price_source.py`). A session in the source's
area is priced with the source's fees; a session in an area the source does not cover (one the charger used
before) with the charger's own stored row for that area, as always.

A charger with no status sensor is seen charging by its charge control alone; while that control is unavailable
(its integration loaded, the charger's side gone: a Zaptec switch, which Zaptec takes away when no command is valid)
nothing says it (`ChargerAdapter.charging_observation` is `None`), and the session would stay open for hours
(`recorder.UNREADABLE_CLOSE_S`). The charger's own measured current, or its power, read idle then is the charge seen
stopped (`charging_observation`): the session ends as any stopped charge does.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .. import time_zones
from ..const import GUEST_VEHICLE_ID
from ..execution.chargers.base import entities_offline
from ..execution.controller import ChargingController
from ..execution.power_energy import read_power_w
from ..execution.solar_execution import solar_execution_state, SolarExecutionState
from ..planning.auto_controller import fiscal_choice_for
from ..planning.auto_settings import AutoSettings, STRATEGY_HYBRID, STRATEGY_SOLAR
from ..planning.grid_voltage import voltage_between_phases_v
from ..planning.planner import FiscalChoice, power_kw
from ..pricing.price_repository import PriceRepository
from ..pricing.price_source import effective_settings
from ..runtime import charger_data, domain_data, holiday_dates
from ..planning.phases import charger_wiring, charging_phases
from ..site.phase_detection import async_detect_phases
from ..notifications.messages import identify_text
from ..texts import language_of
from ..vehicles.guest import is_guest
from ..vehicles.vehicle_discovery import resolve_target_vehicle
from .costing import spot_intervals
from .recorder import PauseFacts, PriceBook, SessionFacts

#: Days around today whose prices a session may need.
DAYS_BEFORE: int = 1
DAYS_AFTER: int = 1


def solar_share_of(hass: HomeAssistant, charger_id: str, strategy: str | None) -> float | None:
    """The fraction of the car's power the surplus covers now, or `None` when the solar executor does not
    know it (another strategy, no verdict yet, a plan window holding the charger, no car power)."""
    if strategy not in (STRATEGY_SOLAR, STRATEGY_HYBRID):
        return None
    state = solar_execution_state(hass, charger_id)
    if state is None or state.held_by_plan or state.state not in ("on", "arming", "disarming"):
        return None
    if state.car_w is None or state.available_w is None or state.car_w <= 0:
        return None
    return min(1.0, max(0.0, state.available_w) / state.car_w)


#: Why the sun holds a charger off while it waits for surplus to charge again (`site/solar_surplus.py`'s
#: `SolarReason`): too little surplus, a start delay, no basis or no measurement for a while, a stop it made for want of
#: surplus. Not the car ending the charge (`vehicle_full`, `car_stopped`), something else ending it
#: (`charger_stopped`), no car, a pause of Auto, a strategy left or a hybrid need met.
SOLAR_WAITING_REASONS: Final = frozenset(
    {
        "no_basis_off",
        "no_basis_grace",
        "no_basis_stopped",
        "charger_measurement_missing",
        "unmeasured_arming",
        "off_no_surplus",
        "arming_delay",
        "arming_min_off_wait",
        "arming_dip",
        "battery_credit_false",
        "stop_after_delay",
        # The sun handed to the charger's own solar regulation: the charger pauses and resumes by itself.
        "own_regulation",
        "own_regulation_start",
        "own_regulation_refused",
    }
)


def pause_facts(
    controller: ChargingController,
    settings: AutoSettings | None,
    solar: SolarExecutionState | None,
) -> PauseFacts:
    """Whether a stop now is SpotNav's own pause of the charge, read where the card's status reads it: the
    controller's public facts (load balancing's pause, a phase switch's settle, the plan, the car ending a charge),
    the stored pause of Auto, and the sun's last verdict."""
    plan = controller.plan
    try:
        windows = () if plan is None else tuple(plan.windows)
    except ValueError:
        windows = ()
    strategy = None if settings is None else settings.strategy
    return PauseFacts(
        balancing_paused=controller.paused_by_balancing,
        phase_switch_settling=controller.phase_switch_settling,
        solar_waiting=(
            strategy in (STRATEGY_SOLAR, STRATEGY_HYBRID)
            and solar is not None
            and not solar.held_by_plan
            and solar.reason in SOLAR_WAITING_REASONS
        ),
        auto_paused=settings is not None and settings.pause.admitted,
        plan_windows=windows,
        car_ended_at=controller.car_ended_at,
    )


#: At or below this the charger's measured current (A, its highest phase) or power (W) is no charge: the card's own
#: idle marks (`api/charge_bar.py`).
IDLE_CURRENT_A: Final = 0.5
IDLE_POWER_W: Final = 100.0


def _reads_idle(hass: HomeAssistant, controller: ChargingController) -> bool:
    """Whether the charger's own measured current (every one of its sensors reading a number) or, without any, its
    power reads idle now."""
    adapter = controller.adapter
    if adapter.current_entity_ids:
        # One per phase, each must read; otherwise the highest that reads.
        phases = adapter.measured_phase_currents_a()
        if phases is not None:
            return all(value is not None and value <= IDLE_CURRENT_A for value in phases)
        highest = adapter.measured_current_a()
        return highest is not None and highest <= IDLE_CURRENT_A
    for entity_id in (controller.own_power_entity_id, controller.power_entity_id):
        power = read_power_w(hass, entity_id)
        if power is not None:
            return power <= IDLE_POWER_W
    return False


def charging_observation(hass: HomeAssistant, controller: ChargingController) -> bool | None:
    """Whether the charger is charging for the session record (`ChargerAdapter.charging_observation`), and, for a
    charger with no status sensor whose charge control is unavailable while its integration is loaded, `False` when
    its measured current or power reads idle (see the module)."""
    adapter = controller.adapter
    observed = adapter.charging_observation()
    if observed is not None or adapter.status_entity_id:
        return observed
    if not entities_offline(hass, tuple(adapter.path.entity_ids())):
        return None
    return False if _reads_idle(hass, controller) else None


def session_facts(hass: HomeAssistant, controller: ChargingController) -> SessionFacts:
    charger_id = controller.entry_id
    store = domain_data(hass).auto_store
    settings = None if store is None else store.settings(charger_id)
    adapter = controller.adapter
    amps = controller.requested_current_a
    if amps is None and controller.plan is not None:
        amps = controller.plan.amps
    if amps is None and settings is not None:
        amps = settings.amps
    # The charger's wiring, else what its entities suggest, held to the planned car's onboard charger.
    phases = charger_wiring(hass, charger_id)
    if phases is None:
        phases = async_detect_phases(hass, controller.charge_control).detected_phases
    car_phases = charging_phases(hass, charger_id).vehicle
    if phases is not None and car_phases is not None:
        phases = min(phases, car_phases)
    estimate_kw = (
        power_kw(amps, phases, voltage_between_phases_v(hass, charger_id))
        if amps and phases in (1, 3)
        else None
    )
    vehicle_id = vehicle_name = None
    if is_guest(settings):
        # A guest car's charge is the guest's, named in Home Assistant's language (`vehicles/guest.py`).
        vehicle_id, vehicle_name = GUEST_VEHICLE_ID, identify_text(language_of(hass.config.language), "guest")
    elif settings is not None:
        vehicle_id, candidates = resolve_target_vehicle(hass, settings.target.vehicle_id, settings.vehicle_ids)
        vehicle_name = next((item.name for item in candidates if item.id == vehicle_id), None)
    strategy = None if settings is None else settings.strategy
    data = charger_data(hass, charger_id)
    identifier = None if data is None else data.identifier
    return SessionFacts(
        charging=charging_observation(hass, controller),
        connected=adapter.vehicle_connected(),
        register_kwh=adapter.energy_register_kwh(),
        register_integrated=controller.energy_from_power,
        register_entity=adapter.energy_entity_id,
        estimate_kw=estimate_kw,
        strategy=strategy,
        vehicle_id=vehicle_id,
        vehicle_name=vehicle_name,
        solar_share=solar_share_of(hass, charger_id, strategy),
        vehicle_decided_by=None if identifier is None else identifier.method,
        pause=pause_facts(controller, settings, solar_execution_state(hass, charger_id)),
        plugged_in_at=controller.plugged_in_at if adapter.vehicle_connected() is True else None,
    )


def soc_percent_now(hass: HomeAssistant, charger_id: str) -> float | None:
    """The planned car's level now as the `soc` block states it (a fresh reading, else the estimate), or
    `None`: read once when a session opens, so the running charge's bar can say where it began."""
    data = charger_data(hass, charger_id)
    store = domain_data(hass).auto_store
    reader = None if data is None else data.soc_reader
    if reader is None or store is None:
        return None
    settings = store.settings(charger_id)
    vehicle_id, _ = resolve_target_vehicle(hass, settings.target.vehicle_id, settings.vehicle_ids)
    reading = reader.read(vehicle_id)
    return None if reading is None else reading.soc_percent


@dataclass(frozen=True, slots=True)
class PriceMarket:
    """The charger's market as the effective price is made from it: the repository, the area and its
    zone, and the person's fiscal choice as currently set (`None` when it cannot be read)."""

    repository: PriceRepository
    area_id: str
    area: Any
    zone: Any
    fiscal: Any

    def book(self, documents: Sequence[Any]) -> PriceBook:
        """The raw spot prices of these day documents (a cost is made from them when it is read)."""
        if self.zone is None:
            return PriceBook((), self.area_id, self.area.currency, self.area.major_unit, self.area.minor_unit)
        return PriceBook(
            spot_intervals(documents, self.area.currency),
            self.area_id,
            self.area.currency,
            self.area.major_unit,
            self.area.minor_unit,
        )


def price_market(hass: HomeAssistant, charger_id: str) -> PriceMarket | None:
    """The charger's market, or `None` with no market or settings."""
    data = domain_data(hass)
    store, repository = data.auto_store, data.price_repository
    if store is None or repository is None:
        return None
    settings = effective_settings(hass, charger_id, store.settings(charger_id))
    area_id = settings.area_id
    area = None if area_id is None else repository.catalogue_snapshot().area(area_id)
    if area is None:
        return None
    return PriceMarket(
        repository, area_id, area, time_zones.zone(area.tz), fiscal_choice_for(settings, area, holiday_dates(hass))
    )


def price_book_for(hass: HomeAssistant, charger_id: str, now: datetime) -> PriceBook | None:
    """The effective prices of the charger's market around `now`, or `None` with no market or settings."""
    market = price_market(hass, charger_id)
    if market is None:
        return None
    if market.zone is None:
        return market.book(())
    today = now.astimezone(market.zone).date()
    documents = []
    for offset in range(-DAYS_BEFORE, DAYS_AFTER + 1):
        document = market.repository.day_snapshot(market.area_id, today + timedelta(days=offset)).document
        if document is not None:
            documents.append(document)
    return market.book(documents)


def local_zone(hass: HomeAssistant):
    """Home Assistant's own time zone, the one days and months are counted in."""
    return time_zones.zone(hass.config.time_zone) or dt_util.UTC


def sessions_block(hass: HomeAssistant, charger_id: str, now: datetime) -> dict | None:
    """The dashboard's additive `sessions_summary`: this month and last month, or `None` with no record."""
    store = domain_data(hass).session_store
    if store is None:
        return None
    return store.sessions_summary(charger_id, local_zone(hass), now)


def current_fiscal(hass: HomeAssistant, charger_id: str, area_id: str | None = None) -> FiscalChoice | None:
    """The person's fiscal settings as they are now, for a charger's market (or, with `area_id`, that
    market's), resolved as the plan resolves them; `None` when they cannot be."""
    data = domain_data(hass)
    store, repository = data.auto_store, data.price_repository
    if store is None or repository is None:
        return None
    settings = effective_settings(hass, charger_id, store.settings(charger_id))
    chosen = area_id or settings.area_id
    area = None if chosen is None else repository.catalogue_snapshot().area(chosen)
    return None if area is None else fiscal_choice_for(settings, area, holiday_dates(hass))
