"""Home Assistant diagnostics for SpotNav charging control.

Redacts the webhook ID and never includes a webhook/pairing URL (derived from it), so a dump is
safe to attach to a public bug report. Everything else (entity IDs, reason codes, measurement
ages, controller state) is included in full.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from collections.abc import Callable
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CHARGER_ENTRY_IDS,
    CONF_ENTRY_TYPE,
    CONF_OCPP_CHARGE_POINT_ID,
    CONF_WEBHOOK_ID,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    ENTRY_TYPE_PRICE,
    ENTRY_TYPE_SITE,
)
from .heat.detect import heat_pump_diagnostics
from .pricing.price_repository import catalogue_summary, day_summary
from .pricing.price_source import price_source_for
from .runtime import (
    charger_data,
    controller_for,
    domain_data,
    entry_kind,
    executor_for,
    preview_for,
    price_data,
    site_controller_for,
)
from .site.assigned_current_follow import follow_diagnostics
from .site.flexible_loads import flexible_loads
from .site.import_target import stored_import_target_kw
from .site.regulator import rate_limit_margin_a, rate_limit_margin_active, RegulatorDecision
from .site.site_capacity import ChargerAllocation, site_activity, SiteCapacityResult
from .site.steady_reading import steady_readings
from .vehicles.capability import SiteCapabilitySnapshot
from .vehicles.vehicle_charge_start import charge_start_diagnostics
from .vehicles.vehicle_limit_raise import limit_raise_diagnostics
from .vehicles.vehicle_wake import wake_diagnostics


_LOGGER = logging.getLogger(__name__)

TO_REDACT = {CONF_WEBHOOK_ID, CONF_OCPP_CHARGE_POINT_ID, "charge_point_id"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for one SpotNav config entry.

    The site entry (or, with no site, the first charger entry) also carries the integration-wide
    debug bundle under `debug_bundle`, so Home Assistant's own "Download diagnostics" answers most
    support questions in one file.
    """
    diagnostics = entry_diagnostics(hass, entry)
    if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SITE:
        # What SpotNav detected for the site (`site/detected.py`): per kind the entity chosen, why, and the
        # near-misses with why they were not.
        diagnostics["detected"] = await _async_detected(hass, entry)
    if entry.entry_id == _bundle_carrier_id(hass):
        from .debug_bundle import async_build_debug_bundle

        diagnostics["debug_bundle"] = await async_build_debug_bundle(hass)
    return diagnostics


async def _async_detected(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any] | None:
    from .site.detected_hass import async_detected  # noqa: PLC0415 - reads the API's detection helpers

    try:
        return await async_detected(hass, entry)
    except Exception:  # noqa: BLE001 - diagnostics must never fail on one block
        _LOGGER.debug("SpotNav: what was detected could not be read", exc_info=True)
        return None


def entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """One entry's own diagnostics, without the installation-wide bundle."""
    if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SITE:
        return _site_diagnostics(hass, entry)
    if entry_kind(entry) == ENTRY_TYPE_PRICE:
        return _price_entry_diagnostics(hass, entry)
    return _charger_diagnostics(hass, entry)


def _price_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """An electricity price entry: its stored area and fees and its device's state. It holds no secret."""
    data = price_data(hass, entry.entry_id)
    return {
        "entry_type": ENTRY_TYPE_PRICE,
        "config": dict(entry.data),
        "price_data": _price_data(hass),
        "device": None if data is None else data.device.diagnostics(),
    }


def _bundle_carrier_id(hass: HomeAssistant) -> str | None:
    """The entry whose diagnostics carry the debug bundle: the first site, else the first charger, else the
    first entry of any kind."""
    entries = sorted(hass.config_entries.async_entries(DOMAIN), key=lambda entry: entry.entry_id)
    sites = [entry for entry in entries if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SITE]
    chargers = [entry for entry in entries if entry_kind(entry) == ENTRY_TYPE_CHARGER]
    chosen = sites or chargers or entries
    return chosen[0].entry_id if chosen else None


def _history_import(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    data = charger_data(hass, entry_id)
    importer = None if data is None else data.history_import
    return None if importer is None else importer.diagnostics()


def _identification(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    """Vehicle identification: how the car was decided and when, never a name, plate, place or entity."""
    data = charger_data(hass, entry_id)
    identifier = None if data is None else data.identifier
    return None if identifier is None else identifier.diagnostics()


def _soc(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    data = charger_data(hass, entry_id)
    reader = None if data is None else data.soc_reader
    return None if reader is None else reader.diagnostics()


def _push(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    data = charger_data(hass, entry_id)
    push = None if data is None else data.push
    return None if push is None else push.diagnostics()


def _outside_pauses(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    data = charger_data(hass, entry_id)
    notifier = None if data is None else data.notifier
    return None if notifier is None else notifier.outside_pauses


def _notices(hass: HomeAssistant, entry_id: str) -> list[dict[str, Any]] | None:
    data = charger_data(hass, entry_id)
    notifier = None if data is None else data.notifier
    return None if notifier is None else notifier.notices.as_list()


def _promises(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    data = charger_data(hass, entry_id)
    promises = None if data is None else data.promises
    return None if promises is None else promises.diagnostics()


def _price_source(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    source = price_source_for(hass, entry_id)
    return None if source is None else source.diagnostics()


def _rate_limit_margin(controller: Any) -> dict[str, Any]:
    from .core.electric import PHASE_V  # noqa: PLC0415

    last = controller.rate_limited_stop_at
    now = dt_util.utcnow()
    margin = rate_limit_margin_a(
        controller.adapter.policy.min_interval_s,
        last_stop_at=last,
        now=now,
        confirms_must_lower=getattr(controller.adapter.current, "confirms_must_lower", False) is True,
        phase_v=PHASE_V,
    )
    return {
        "last_rate_limited_stop": None if last is None else last.isoformat(),
        "active": rate_limit_margin_active(last, now) and margin > 0,
        "margin_a": round(margin, 2),
    }


def _charger_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    controller = controller_for(hass, entry.entry_id)
    resolved = controller.resolve_current() if controller else None
    return {
        "entry_type": "charger",
        "config": async_redact_data(dict(entry.data), TO_REDACT),
        "price_data": _price_data(hass),
        "auto_price": _auto_price(hass, entry),
        # Where the charger's price area and fees come from (`pricing/price_source.py`): the price entry, the area,
        # the revision of its area and fees, and how it was found; null when nothing names an area.
        "price_source": _price_source(hass, entry.entry_id),
        # The one-off import of charges from before the sessions feature: status, range, sessions and
        # how many hours were priced.
        "history_import": _history_import(hass, entry.entry_id),
        # The paired app's instant notifications: registered or not, the events, the last wake-up's
        # result and time. Never the relay ref.
        "push": _push(hass, entry.entry_id),
        # Pauses of the plan's charge SpotNav did not command, such as an aggregator's (Tibber Grid Rewards): kept
        # quiet, the plan kept (`notifications/outside_pause.py`). The open one, today's and the total since the
        # start, those that lasted too long (then told as trouble) and the last ten.
        "outside_pauses": _outside_pauses(hass, entry.entry_id),
        # The notices of the last seven days (at most 50): when, the event, its reason code and a few figures, sent
        # (to how many phones, how many failed) or why not. Never the words sent nor a phone's name
        # (`notifications/notice_log.py`).
        "notices": _notices(hass, entry.entry_id),
        # What must not happen at the charger, judged afterwards from what did (`execution/promises.py`): how often
        # per local day of the last 30 and the last ten in full. Counted only; null before the charger has started.
        "promises": _promises(hass, entry.entry_id),
        # An OCPP charger stopped because it went on drawing above a lowering it reported as taken
        # (`site/assigned_current_follow.py`): how often since the start and in the plug-in counted, the last, and
        # whether Repairs has offered its session current limit number.
        "assigned_current_follow": follow_diagnostics(hass, entry),
        "vehicle_identification": _identification(hass, entry.entry_id),
        # Each car's last wake for a reading (`vehicles/vehicle_wake.py`): when, through which integration, for which
        # charge end and its result, with whether the car has it turned on and its integration offers a wake now.
        "vehicle_wake": wake_diagnostics(hass),
        # Each car's last start of the charge in the car (`vehicles/vehicle_charge_start.py`): when, which switch, for
        # which plug-in and its result, the plug-in whose "the car takes no current" notice was told, and the car's
        # charge switch now (null: none, or unavailable).
        "vehicle_charge_start": charge_start_diagnostics(hass),
        # Each car's last raise of its own charge limit to a target above it (`vehicles/vehicle_limit_raise.py`): the
        # limit replaced, the value written, when, at which charger and plug-in, its result, whether it was let go and
        # how it was put back, with whether the car's limit can be written now.
        "vehicle_limit_raise": limit_raise_diagnostics(hass),
        # The state of charge's kept anchor and what the last reading's age was measured from: the car's own report
        # time, the state's `last_updated`, or the anchor's (a value Home Assistant only set again).
        "soc": _soc(hass, entry.entry_id),
        "controller": None
        if controller is None
        else {
            "charge_control": controller.charge_control,
            "current_limit": controller.current_limit,
            "charging": controller.charging,
            "requested_current_a": controller.requested_current_a,
            "setpoint_current_a": controller.setpoint_current_a,
            "resolved_current": None
            if resolved is None
            else {"amps": resolved.amps, "source": resolved.source},
            # A charger whose current cannot be set, only switched on and off: the current load balancing and the sun
            # reckon it at, and where it came from (`measured`, `site_step`, `charging_current` or `default`); null
            # for a charger whose current is set.
            "switched_current": controller.switched_current_snapshot(),
            # The room load balancing keeps free below the fuse with each write (`site/regulator.py`
            # `rate_limit_margin_a`): the last `safety_stop: rate_limited` (null: none), whether it is recent enough
            # for the margin, and the margin per phase now (0 when not active).
            "rate_limit_margin": _rate_limit_margin(controller),
            # What the delivered energy is counted with (`ChargingController.energy_count`): the charger's register,
            # the energy integrated from a smart plug's or the charger's own power, or nothing, with the entities.
            "energy_count": controller.energy_count(),
            # Where the charger's power sensor is a sum (a zappi's CTs, `execution/power_parts.py`): its parts, those
            # learnt to add up to it, and whether they stand in for it now; null elsewhere.
            "power_parts": None if controller.power_parts is None else controller.power_parts.snapshot(),
            # OCPP identity and role facts: which connector a write would go to, whether a unique
            # target exists, whether the station ceiling and session limit were found. Role facts,
            # not entity ids, so the redaction above stays the only place that knows what is private.
            "ocpp": controller.ocpp_control_facts(),
            # How the charger is driven and under which write policy (`execution/chargers/`), and
            # why a Start may have done nothing: the status and charge control as they read now,
            # each path's own state, the last current outcome, whether the charger can switch between one
            # and three phases (`phase_switch`) and the last 20 commands with the status around them.
            # Entity and device ids are included; secrets never are.
            "adapter": async_redact_data({
                **controller.adapter.diagnostics(controller.charge_control),
                "platform": controller.adapter.platform,
                "start_stop": controller.adapter.path.describe()["kind"],
                "current": controller.adapter.current.kind,
                "current_enabled": controller.adapter.current_enabled,
                "policy": controller.adapter.policy.as_dict(),
                "capabilities": controller.adapter.capabilities.as_dict(),
                "charger_disabled": controller.charger_disabled,
            }, TO_REDACT),
            "plan": asdict(controller.plan) if controller.plan else None,
            # A window's start that has not taken, sent again (`START_RETRY_AFTER_S`): whether a sequence runs, how
            # many retries went out of how many, and what the last one found.
            "window_start_retry": controller.window_start_retry,
            # A command owed to a charger that is not ready (offline or still loading): the wait, and the outage's count.
            "owed_wait": controller.owed_wait,
            # Phase switching for solar (`execution/phase_switching.py`): whether it is allowed now, whether the charger is
            # forced to one phase by us, the plug-in's switches, the last one, a settle, whether it was given up in this
            # plug-in and how many were given up since the start.
            "phase_switching": controller.phase_switching_facts(),
            # The charge-ownership core (`execution/session_runner.py`): what it counted, its session, and the last
            # events (no entity ids, no secrets), replayable by `core/replay.py`, and its tally per event kind kept
            # across restarts (`coverage`).
            "ownership": controller.session_runner.diagnostics(),
            # The car's plug sensor standing in for a charger that cannot tell under a person's Stop
            # (`execution/car_plug_fallback.py`): since when, which car and sensor, and the last unplug or plug-in it gave.
            "car_plug": controller.car_plug_facts(),
            # An unplug a charger that reports seldom never reported (`execution/controller/decide/missed_unplug.py`):
            # the per-session register watched for it, and the last one told with the signal that gave it away.
            "missed_unplug": controller.missed_unplug_facts(),
        },
    }


def _demand_diagnostics(hass: HomeAssistant, entry: ConfigEntry, controller: Any) -> dict[str, Any] | None:
    from .pricing.price_source import site_demand_components, site_power_level  # noqa: PLC0415

    try:
        found = controller.demand.diagnostics(
            site_demand_components(hass, entry.entry_id), import_target_kw=stored_import_target_kw(entry.data)
        )
        level = site_power_level(hass, entry.entry_id)
        # The price's power level and its exceedances over the rolling year (`SiteDemand.level_count`), with every
        # kept exceedance and the level it was measured against.
        found["power_level"] = None if level is None else {
            **level.as_dict(),
            "exceeded": [start.isoformat() for start in controller.demand.level_count(level).exceeded],
            "allowed": controller.demand.level_count(level).allowed,
            "kept": [
                [start.isoformat(), kw, level_kw]
                for start, (kw, level_kw) in sorted(controller.demand.archive.exceeded.items())
            ],
        }
        return found
    except Exception:  # noqa: BLE001 - diagnostics must never fail on one block
        _LOGGER.debug("demand_diagnostics: ignored failure (diagnostics must never fail on one block)", exc_info=True)
        return None


def _holiday_diagnostics(hass: HomeAssistant) -> dict[str, Any] | None:
    source = domain_data(hass).holidays
    return None if source is None else source.diagnostics()


def _load_forecast_diagnostics(controller: Any) -> dict[str, Any] | None:
    try:
        return controller.house_forecast.diagnostics()
    except Exception:  # noqa: BLE001 - diagnostics must never fail on one block
        _LOGGER.debug("load_forecast_diagnostics: ignored failure (diagnostics must never fail on one block)", exc_info=True)
        return None


def _heat_settings(hass: HomeAssistant, entry: ConfigEntry) -> Any:
    from .api.heat import heat_settings_diagnostics  # noqa: PLC0415 - the API imports this module's peers

    return heat_settings_diagnostics(hass, entry)


def _part_snapshot(snapshot: Callable[[], Any]) -> Any:
    """A part's snapshot, or `None` when it fails: diagnostics must never fail on one block."""
    try:
        return snapshot()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("part_snapshot: ignored failure", exc_info=True)
        return None


def _site_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    controller = site_controller_for(hass, entry.entry_id)
    return {
        "entry_type": "site",
        "config": async_redact_data(dict(entry.data), TO_REDACT),
        "price_data": _price_data(hass),
        "result": None if controller is None else _result_to_dict(controller.result),
        # `observing` in words: `measuring`, `balancing` (load balancing on) or `not_measuring`.
        "site_activity": None
        if controller is None
        else site_activity(controller.result.state, controller.active_control_enabled),
        "capability": None
        if controller is None
        else _capability_to_dict(controller.capability_snapshot),
        # The meter's total grid power (what solar and hybrid read on a direct site): where it is
        # configured, its value and age, and the export derived from it.
        "grid_power": None if controller is None else controller.grid_power_snapshot(),
        # Each clock hour's mean import this month, what each demand-charge component bills so far, the running hour
        # with its gaps, and the import target (`site/demand_tracker.py`).
        "demand": None if controller is None else _demand_diagnostics(hass, entry, controller),
        # The soft ceiling under the demand charge in shadow (`site/demand_ceiling.py`): per part λ and T with the
        # measured and predicted day peaks, per hour S_h and λ_h, and what the plans would cost against it.
        "demand_ceiling": None if controller is None else controller.demand_ceiling.as_dict(),
        # The public holidays the high-load windows leave out and where they come from (`site/holidays.py`).
        "holidays": _part_snapshot(lambda: _holiday_diagnostics(hass)),
        # The house load forecast (`site/house_forecast.py`): its sources (weather entity, holiday calendar), the last
        # forecast for the next 48 hours, and the log of each hour's first forecast with the daily reviews.
        "load_forecast": None if controller is None else _load_forecast_diagnostics(controller),
        # The nightly sun review of a site without a home battery (`site/sun_review.py`): its last run, the days kept
        # by basis, why days or runs were not reviewed (no meters, no short-term statistics) and the last week's days.
        "sun_review": None if controller is None else _part_snapshot(controller.sun_review.diagnostics),
        # The heat card's settings (`heat/config.py`) as stored and as read, and what its shadow rule would have done;
        # shadow only, nothing is controlled.
        "heat_settings": _part_snapshot(lambda: _heat_settings(hass, entry)),
        # What the import target does this hour (`SiteCapacityController.import_target_snapshot`): the hour's budget or
        # why it is not applied, per charger held, paused or free, and each hold, pause and release it made.
        "import_target": None if controller is None else controller.import_target_snapshot(),
        "membership_conflicts": []
        if controller is None
        else [
            {
                "charger_entry_id": conflict.charger_entry_id,
                "conflicting_site_entry_id": conflict.conflicting_site_entry_id,
                "conflicting_site_title": conflict.conflicting_site_title,
            }
            for conflict in controller.membership_conflicts
        ],
        # Best-effort load balancing (regulator): a separate, diagnostic-only computation
        # from "result" above, never sent to a charger.
        "regulator": {}
        if controller is None
        else {
            charger_entry_id: _regulator_decision_to_dict(decision)
            for charger_entry_id, decision in controller.regulator_decisions.items()
        },
        # What the regulator did, newest last, bounded: when, from and to amps, why, the limiting
        # phase, the battery's power and the measured currents. A plain list a bundle can read.
        "regulator_decision_log": [] if controller is None else controller.regulator_decision_log,
        # What solar and hybrid decided per member charger, newest last, bounded: when, the strategy, the
        # state from and to, the action and why, the current asked for and the energy balance it read.
        # Only changes and actions, never an unchanged hold.
        "solar_decision_log": _solar_decision_logs(hass, entry),
        # Who writes the sun's current to each member charger on solar or hybrid: `active_control` (the site's
        # damped write), `solar` (the sun's own write, where active control does not write that charger) or
        # `none` (its current cannot be set).
        "solar_current_writer": {}
        if controller is None
        else _solar_current_writers(hass, controller),
        # The battery-on-the-fuse probe per charger: state, last outcome and why, back-off left.
        "battery_probe": {} if controller is None else controller.battery_probe_snapshot,
        # Per member charger, the last yield-stepping verdict, solar surplus state and hybrid state (once
        # attributes of the site state sensor, which no longer carries what moves with each reading).
        "yield_stepping": {} if controller is None else controller.yield_stepping_snapshot,
        "solar_surplus": {} if controller is None else controller.solar_surplus_snapshot,
        "hybrid": {} if controller is None else controller.hybrid_snapshot,
        "start_credit": {} if controller is None else controller.start_credit_snapshot(),
        # Whether the grid reading's sign looks set the wrong way (`site/grid_sign.py`): per tested reading its
        # setting, the last counted charger steps and the warning, and the last step counted.
        "grid_sign": {} if controller is None else controller.grid_sign_snapshot(),
        # The main fuse exceeded for a while with load balancing off (`site/fuse_exceeded.py`): the notice standing, if
        # any, and when the last one began.
        "fuse_exceeded": None if controller is None else controller.fuse_exceeded.as_dict(),
        # The site's home battery (`battery/runtime.py`): its facts, who runs it, what could be written, and each
        # shadow part's decisions (what it would have written, or why not) and the kWh the battery gave the car.
        # Nothing is written to the battery.
        "battery": None if controller is None else _part_snapshot(controller.battery_shadow.snapshot),
        # SpotNav's battery and export-limit control (`battery/control/`) behind the site's gate: its options, state
        # and line, the verification report per firmware key and the actions it allows, the routine's progress, what
        # is missing, the notes, the executors' state, ledger and monitor, and the log (writes, refusals, would-do).
        "battery_control": None if controller is None else _part_snapshot(controller.battery_control.snapshot),
        # The heat pumps found by their integration (`heat/detect.py`): per pump its readings, which are missing and
        # why, its own price control (then SpotNav only watches) and the control paths it offers. Read only:
        # nothing is written to a heat pump.
        "heat_pump": _part_snapshot(lambda: heat_pump_diagnostics(hass)),
        # The site's switched load in shadow (`loads/runtime.py`): its settings, the cheapest quarter hours it would run
        # in and the deadlines of its rolling runtime, what it would do now and why, each day's runtime and cost beside
        # what the switch really did, and the log. `None` without a load. Nothing is switched.
        "switch_load": None if controller is None else _part_snapshot(controller.switch_load.snapshot),
        # The sun's forecast corrected in shadow (`site/solar_correction_shadow.py`): status, sources, what the guard
        # rails found, the factors, the next hours raw and corrected, and the log with its nightly reviews. The
        # Hybrid strategy reads the corrected forecast once it has learnt (which one a plan counted on is in `hybrid`).
        "solar_correction": None if controller is None else _part_snapshot(controller.solar_correction.snapshot),
        # The own solar forecast and the sun-position correction in shadow (`site/solar_shadow.py`): status, the
        # Open-Meteo fetch and its back-off, what is kept, the fitted planes, the learned factors, every candidate's
        # next hours, the last issues and the review (30-day summary per candidate and issue, the last week's days).
        # Nothing here feeds a plan.
        "solar_shadow": None if controller is None else _part_snapshot(controller.solar_shadow.snapshot),
        # Per member charger, the phase load balancing reckons it on and how that was decided: `chosen` in the
        # wiring, `measured` (an "Automatic" single-phase charger followed by its own measured current) or
        # `worst_case` (the phase with the least headroom).
        "charger_phase": {} if controller is None else controller.charger_phase_snapshot(),
        # The resumes of a balancing pause per charger, and the back-off left after too many in ten minutes.
        "balancing_resume": {} if controller is None else controller.balancing_resume_snapshot(),
        # How often load balancing held a charger at its minimum because the site's measurement was lost, when it
        # last did, and for how long the measurement has been lost per charger now.
        "measurement_lost": {} if controller is None else controller.measurement_lost_snapshot(),
        "meter_freeze": {} if controller is None else controller.meter_freeze_snapshot(),
        # Whether a three-phase site is held as single-phase because L2 and L3 read no supply, and since when.
        "dead_phases": {} if controller is None else controller.dead_phases_snapshot(),
        # How often each measurement entity reports (median of its recent `last_reported` gaps, `None`
        # until enough are seen), and which ones hold load balancing for reporting too seldom.
        "report_cadence": None
        if controller is None
        else {
            "interval_s": {
                entity_id: controller.report_interval_s(entity_id)
                for entity_id in controller.cadence_entity_ids()
            },
            "too_slow_for_load_balancing": sorted(controller.slow_meters),
            "load_balancing_held": sorted(controller.load_balancing_slow_meters),
            # The steady readings of an integration that writes only on change taken as current now on a heartbeat
            # (`site/steady_reading.py`): per entity its heartbeat, the heartbeat's age and the value's age.
            "steady_readings": steady_readings(hass, controller.cadence_entity_ids()),
        },
        # Every load the plan can move in one shape (`site/flexible_loads.py`): per load its goal, handles, hard
        # rules, give and choices. Descriptions only: nothing plans from them yet.
        "flexible_loads": None
        if controller is None
        else _part_snapshot(lambda: [load.as_dict() for load in flexible_loads(controller)]),
        # The shed order under the ceiling (`site/shed_order.py`): the steps taken (paused or would), the projection
        # they were taken on, what holds a step back, and its log.
        "shed_order": None if controller is None else _part_snapshot(controller.shed_order.snapshot),
        # The safety notices (`notifications/safety_notice.py`): the cases standing, a source that fails or has not
        # judged, and what no phone took.
        "safety_notice": None if controller is None else _part_snapshot(controller.safety_notice.diagnostics),
    }


def _solar_decision_logs(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, list[dict[str, Any]]]:
    """Each member charger's solar decision log (`SolarExecutionCoordinator.decision_log`), by entry id;
    a charger with no solar coordinator loaded is left out."""
    controller = site_controller_for(hass, entry.entry_id)
    config = controller.config if controller is not None else entry.data
    logs: dict[str, list[dict[str, Any]]] = {}
    for charger_entry_id in config.get(CONF_CHARGER_ENTRY_IDS) or []:
        data = charger_data(hass, charger_entry_id)
        if data is not None and data.solar is not None:
            logs[charger_entry_id] = data.solar.decision_log
    return logs


def _solar_current_writers(hass: HomeAssistant, controller: Any) -> dict[str, str]:
    """Each member charger's `SolarExecutionCoordinator.current_writer`, by entry id; a charger with no solar
    coordinator loaded is left out."""
    writers: dict[str, str] = {}
    for charger_entry_id in controller.config.get(CONF_CHARGER_ENTRY_IDS) or []:
        data = charger_data(hass, charger_entry_id)
        if data is not None and data.solar is not None:
            writers[charger_entry_id] = data.solar.current_writer(controller)
    return writers


def _regulator_decision_to_dict(decision: RegulatorDecision) -> dict[str, Any]:
    return {
        "proposed_current_a": decision.proposed_current_a,
        "reason": decision.reason,
        "limiting_phase": decision.limiting_phase,
        "basis": {phase: asdict(entry) for phase, entry in decision.basis.items()},
    }


def _result_to_dict(result: SiteCapacityResult) -> dict[str, Any]:
    return {
        "state": result.state,
        "reason": result.reason,
        "measurement_mode": result.measurement_mode,
        "confidence": result.confidence,
        "measured_phase_current_a": dict(result.measured_phase_current_a),
        "phase_age_s": dict(result.phase_age_s),
        # `phase_liveness` decides whether a value is accepted for the headroom calculation
        # (`fresh` and `confirmed_unchanged` are; a `confirmed_unchanged` phase comes off headroom
        # by `CONFIRMED_UNCHANGED_MARGIN_A`). See `classify_phase_liveness` in site/site_capacity.py.
        "phase_report_age_s": dict(result.phase_report_age_s),
        "phase_liveness": dict(result.phase_liveness),
        # Never a charging current: the signed active power in watts the regulator judges each phase's
        # direction on (derived mode's, or a direct site's confirmed signed current x 230 V; `None` when
        # unknown or unusable, with `phase_signed_active_power_reason` saying why). See
        # `_phase_signed_active_power`. `phase_direction_source` says where each direction comes from
        # (`active_power`, `signed_current` or `None`); `phase_signed_current_a` is a direct site's
        # current with its sign, confirmed or not.
        "phase_signed_active_power_w": dict(result.phase_signed_active_power_w),
        "phase_signed_active_power_age_s": dict(result.phase_signed_active_power_age_s),
        "phase_signed_active_power_reason": dict(result.phase_signed_active_power_reason),
        # A derived phase whose active power sat still but counts as fresh (`held_still`): the companion reading
        # (`voltage`, `reactive_power`, `apparent_power`) that changed meanwhile, and its age.
        "phase_signed_active_power_held_still": {
            phase: None if held is None else {"reason": "held_still", "companion": held[0], "companion_age_s": held[1]}
            for phase, held in result.phase_signed_active_power_held_still.items()
        },
        "phase_direction_source": dict(result.phase_direction_source),
        "phase_signed_current_a": dict(result.phase_signed_current_a),
        # How each phase's current was obtained (`measured`, `apparent`, `reactive` or `estimated`);
        # `current_estimated` is true when any phase is estimated from active power alone, which
        # assumes `estimated_power_factor` (see `estimate_current_from_power`).
        "phase_current_basis": dict(result.phase_current_basis),
        "current_estimated": result.current_estimated,
        "estimated_power_factor": result.estimated_power_factor,
        # Three distinct headroom numbers (see site/site_capacity.py). Only `phase_headroom_a`
        # feeds `allocations`; the other two are diagnostic.
        "phase_headroom_a": dict(result.phase_headroom_a),
        "measured_margin_a": dict(result.measured_margin_a),
        "calculated_headroom_after_ev_credit_a": dict(result.calculated_headroom_after_ev_credit_a),
        "estimated_headroom_if_battery_yields_a": dict(result.estimated_headroom_if_battery_yields_a),
        "battery_yield_basis": result.battery_yield_basis,
        "limiting_phase": result.limiting_phase,
        "max_age_s": result.max_age_s,
        "allocations": [_allocation_to_dict(allocation) for allocation in result.allocations],
    }


def _price_data(hass: HomeAssistant) -> dict[str, Any]:
    """The shared price manager and repository at dump time, compactly.

    Both are domain-scoped singletons, so every entry's dump describes the same one. Redaction is
    by construction: subscriber counts but no owner ids or tokens, the repository's own day
    summaries but no interval arrays, and no response body, listener, webhook id or exception text.
    Never raises; every lifecycle state yields an honest section.
    """
    manager = domain_data(hass).price_refresh
    repository = domain_data(hass).price_repository
    if manager is None and repository is None:
        return {"available": False, "reason": "not_set_up", **_entsoe_key(hass)}

    data: dict[str, Any] = {"available": True, **_entsoe_key(hass)}
    if manager is not None:
        snapshot = manager.manager_snapshot()
        data["running"] = snapshot.running
        data["shutdown"] = snapshot.shutdown
        data["subscribed_areas"] = len(snapshot.areas)
        data["areas"] = [
            {
                "area": area.area_id,
                "subscribers": area.subscriber_count,
                "state": area.state,
                "reason": area.reason,
                "today": area.today.isoformat(),
                "tomorrow": area.tomorrow.isoformat(),
                # Three-valued (the schedule and the provider's last answer): unknown is `unknown`, never
                # inferred by negating "waiting".
                "today_authority": area.today_authority,
                "tomorrow_authority": area.tomorrow_authority,
                "tomorrow_published": _tomorrow_published(area),
                "today_state": area.today_state,
                "tomorrow_state": area.tomorrow_state,
                "currency": None if area.catalogue is None else area.catalogue.currency,
                "major_unit": None if area.catalogue is None else area.catalogue.major_unit,
                "minor_unit": None if area.catalogue is None else area.catalogue.minor_unit,
                "timezone": None if area.catalogue is None else area.catalogue.tz,
                "fetched_at": _iso(area.fetched_at),
                "attempted_at": _iso(area.attempted_at),
                "next_attempt": _iso(area.next_attempt),
                "today_data": day_summary(area.today_snapshot),
                "tomorrow_data": day_summary(area.tomorrow_snapshot),
                # The history profile a dated departure weighs (window, weeks, coverage; no prices).
                "history_profile": manager.profile_summary(area.area_id),
                # Where the prices come from (`nordpool`, `entsoe`, `pvpc`, `octopus`, `zonneplan`, `omie`, `energyzero`, `easyenergy`, `tibber`, `price_sensor`, or
                # `null`
                # with no source) and the notice the person sees; never a key or a request.
                "price_source": manager.source_status(area.area_id).as_dict(),
                # Whether the price history's backfill waits for this area (a failure, and when it tries again).
                "history_backfill": manager.backfill_summary(area.area_id),
            }
            for area in snapshot.areas
        ]
        data["catalogue"] = catalogue_summary(snapshot.catalogue)
    if repository is not None and manager is None:
        data["catalogue"] = catalogue_summary(repository.catalogue_snapshot())
    return data


def _entsoe_key(hass: HomeAssistant) -> dict[str, Any]:
    """Whether the installation's ENTSO-E key is set and what is known of it; never the key itself."""
    store = domain_data(hass).price_store
    key_set = store is not None and store.entsoe_key_set
    return {
        "entsoe_key": "set" if key_set else "unset",
        "entsoe_key_state": store.entsoe_key_state if key_set and store is not None else None,
    }


def _auto_price(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """The Auto preview state for one entry, compactly and never raising.

    Answers "why is this charger not charging by itself" without leaking anything: it reads a frozen
    snapshot and copies fields by name (no intervals, documents, webhook id, pairing URL, entity or
    owner ids, exception text). A proposal restored from the store is marked `historical`. `live`
    says whether a preview controller is registered. An unexpected failure becomes
    `available: False` with a stable reason.
    """
    try:
        return _auto_price_section(hass, entry)
    except Exception as err:  # noqa: BLE001 - a dump must never fail the diagnostics call
        _LOGGER.warning("Auto diagnostics could not be produced: %s", type(err).__name__)
        return {"available": False, "reason": "unavailable"}


def _auto_price_section(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """The Auto preview state for one entry, from the snapshot and the store only."""
    controller = preview_for(hass, entry.entry_id)
    store = domain_data(hass).auto_store
    if controller is None and store is None:
        return {"available": False, "reason": "not_set_up"}
    # `live` distinguishes "no preview loaded right now" from "has one"; state and reason only
    # exist while a controller is registered.
    data: dict[str, Any] = {"available": True, "live": controller is not None}
    # Execution facts when a boundary is registered: an opaque identity, the two revisions behind
    # it, a pause flag and a stable error code; never the plan, a price document or a slot series.
    executor = executor_for(hass, entry.entry_id)
    if executor is not None:
        applied = executor.applied
        pending = executor.pending
        data.update(
            execution=executor.execution_state(),
            paused=executor.paused,
            applied_identity=None if applied is None else applied.identity,
            applied_settings_revision=None if applied is None else applied.settings_revision,
            applied_price_identity=None if applied is None else applied.price_identity,
            pending_identity=None if pending is None else pending.identity,
            pending_attempt=executor.pending_attempt,
            execution_error=executor.last_error,
        )

    if controller is not None:
        snapshot = controller.snapshot()
        data.update(
            state=snapshot.state,
            reason=snapshot.reason,
            settings_revision=snapshot.settings_revision,
            generation=snapshot.generation,
            area=snapshot.area_id,
            currency=snapshot.currency,
            major_unit=snapshot.major_unit,
            minor_unit=snapshot.minor_unit,
            timezone=snapshot.timezone,
            missing=list(snapshot.missing),
            price_state=snapshot.price_state,
            price_identity=snapshot.price_identity,
            today=snapshot.today,
            tomorrow=snapshot.tomorrow,
            calculated_at=_iso(snapshot.calculated_at),
            priced_slots=snapshot.priced_slots,
            unpriced_slots=snapshot.unpriced_slots,
            unpriced=snapshot.unpriced,
            applied=snapshot.applied,
            error_code=snapshot.last_error_code,
            # The last weighing of a dated departure against history: expected vs known price and the
            # margin (effective minor units per kWh), or null when nothing needed unpublished hours.
            history_wait=None if snapshot.history is None else snapshot.history.as_diagnostics(),
            # Which rule decided a plan that needed unpublished prices: `history`, `implicit` or null.
            wait_rule=snapshot.wait_rule,
            proposal=_proposal_summary(
                snapshot.proposal, historical=False, applied=snapshot.applied
            ),
            # The last look at an open window (expected and delivered kWh, and what was decided) and the power
            # the car is learned to draw (`planning/plan_watch.py`, `planning/learned_power.py`).
            plan_watch=controller.plan_watch_facts(),
            # What the last calculation made of the departure calendar (`planning/calendar_departure.py`), without
            # the event's title (it is the household's own text).
            departure_calendar=_calendar_diagnostics(controller.calendar_status()),
        )
    if store is not None:
        stored = store.proposal(entry.entry_id)
        departure_date = store.settings(entry.entry_id).departure_date
        data["departure_date"] = None if departure_date is None else departure_date.isoformat()
        data["departure_weekdays"] = ",".join(str(day) for day in store.settings(entry.entry_id).departure_weekdays)
        data["departure_calendar_chosen"] = store.settings(entry.entry_id).departure_calendar is not None
        if controller is None or data.get("proposal") is None:
            data["settings_revision"] = store.settings(entry.entry_id).revision
            data["proposal"] = (
                None if stored is None else {
                    "historical": True,
                    "applied": False,
                    "calculated_at": _iso(stored.calculated_at),
                    "state": stored.state,
                    "reason": stored.reason,
                    "settings_revision": stored.settings_revision,
                    "area": stored.area_id,
                    "slots_needed": stored.slots_needed,
                    "priced_slots": stored.priced_slots,
                    "unpriced_slots": stored.unpriced_slots,
                    "unpriced": stored.unpriced,
                    "delivered_kwh": stored.delivered_kwh,
                    "estimated_cost": stored.estimated_cost,
                    "distance_mil": stored.distance_mil,
                    "periods": [
                        [start, end]
                        for start, end in zip(stored.period_starts, stored.period_ends)
                    ],
                    "price_identity": stored.price_identity,
                }
            )
    return data


def _proposal_summary(
    proposal: Any, *, historical: bool, applied: bool = False
) -> dict[str, Any] | None:
    """A plan summarised for a dump: counts, money and period bounds, never the slots.

    `applied` is passed in so the summary and the `applied` beside it cannot disagree; a restored
    proposal keeps the default.
    """
    if proposal is None:
        return None
    return {
        "historical": historical,
        "applied": applied,
        "in_process": not historical,
        "slots_needed": proposal.slots_needed,
        "priced_slots": proposal.priced_slots,
        "unpriced_slots": proposal.unpriced_slots,
        "unpriced": proposal.unpriced,
        "power_kw": proposal.power_kw,
        "requested_kwh": proposal.requested_kwh,
        "delivered_kwh": proposal.delivered_kwh,
        "distance_mil": proposal.distance_mil,
        "estimated_cost": proposal.estimated_cost,
        "periods": [
            [_iso(start), _iso(end)] for start, end in proposal.periods
        ],
        # Whether the plan counted on the house's expected load per hour (`used`: its slots deliver different
        # energy), set it aside because the search would have been too large (`dropped_too_large`, the flat cap in
        # every hour), or had none to count on (null).
        "per_hour_caps": (
            "dropped_too_large"
            if getattr(proposal, "per_hour_caps_dropped", False)
            else "used" if getattr(proposal, "slot_kwh", ()) else None
        ),
    }


def _tomorrow_published(area: Any) -> bool | None:
    """Tomorrow's authority as `True`, `False` or `None` (nobody currently saying)."""
    if area.tomorrow_authority == "listed":
        return True
    if area.tomorrow_authority == "not_listed":
        return False
    return None


def _iso(moment: Any) -> str | None:
    return None if moment is None else moment.isoformat()


def _allocation_to_dict(allocation: ChargerAllocation) -> dict[str, Any]:
    return {
        "charger_entry_id": allocation.charger_entry_id,
        "requested_current_a": allocation.requested_current_a,
        "proposed_current_a": allocation.proposed_current_a,
        "limiting_phase": allocation.limiting_phase,
        "state": allocation.state,
        "reason": allocation.reason,
    }


def _capability_to_dict(snapshot: SiteCapabilitySnapshot) -> dict[str, Any]:
    return {
        "planning_available": snapshot.planning_available,
        "charger_control_available": snapshot.charger_control_available,
        "current_control_available": snapshot.current_control_available,
        "site_measurement": asdict(snapshot.site_measurement),
        "charger_measurement": {
            charger_entry_id: asdict(health)
            for charger_entry_id, health in snapshot.charger_measurement.items()
        },
        "load_balancing": asdict(snapshot.load_balancing),
        "solar_capable": snapshot.solar.capable,
        "solar_reason": snapshot.solar.reason,
    }


def _calendar_diagnostics(status: dict[str, Any] | None) -> dict[str, Any] | None:
    """The departure calendar's status with the event's title left out, and the calendar named only by its kind."""
    if status is None:
        return None
    return {key: value for key, value in status.items() if key not in ("summary", "entity_id")}
