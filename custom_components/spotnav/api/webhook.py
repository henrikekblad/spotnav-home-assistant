"""The charger webhook: one POST endpoint per charger entry, one handler per action.

The transport for callers that cannot open a WebSocket. It is bound to its charger entry (a
`charger_id` in the body is never read) and every action shares a WebSocket command's core,
validation and envelope.

`ACTIONS` is the dispatch table. A handler returns a finished `web.Response` or the extra fields
of the shared `{"ok": true, "action": ...}` answer; refusals are exceptions, answered in
`async_handle_webhook`.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any, Final

from aiohttp import web
from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from ..const import CONF_WEBHOOK_ID, DOMAIN, GUEST_VEHICLE_ID
from ..setup_checklist import async_note_app_used
from ..notifications.push import ERROR_INVALID_PUSH, parse_push_register, PushRegisterError
from ..execution.auto_execution import (
    ACTION_RESUME,
    ACTION_STOP,
    AutoControlCommitted,
    AutoControlError,
    EXECUTION_RECONCILE_FAILED,
)
from ..execution.controller import ABSOLUTE_MAX_AMPS, ABSOLUTE_MIN_AMPS, ChargingExecutionError
from ..planning.auto_settings import AutoSettingsError, MAX_PERIODS
from ..planning.status_compose import status_tone
from ..runtime import ChargerConfigEntry, domain_data
from ..vehicles.vehicle_charge_limit import async_set_charge_limit, VehicleChargeLimitLimited
from ..vehicles.vehicle_refresh import async_refresh_vehicle, VehicleRefreshLimited
from .common import ERROR_UNSUPPORTED_VERSION
from .dashboard import async_webhook_dashboard, DashboardFailure
from .entity_config import (
    async_webhook_update_charger_priority,
    async_webhook_update_phase_switching,
    async_webhook_update_vehicle,
)
from .notification_phones import WEBHOOK_ACTION as NOTIFICATION_PHONES_ACTION, webhook_phone_notifications
from .import_target import webhook_later_departure, webhook_release_import_target, webhook_take_what_fits
from .power_month import webhook_get_power_month
from .strings import WEBHOOK_ACTION as STRINGS_ACTION, async_webhook_strings
from .target_suggestion import webhook_suggest_import_target
from .own_mode import webhook_fix_own_mode
from .plan_preview import async_webhook_plan_preview
from .setup import webhook_dismiss_setup_item
from .price_days import webhook_price_days
from .grid_tariff import (
    async_webhook_update_grid_tariff,
    FEE_BAND_KEYS,
    POWER_LEVEL_KEYS,
    READS_FEE_BANDS,
    READS_POWER_LEVEL,
    READS_DEMAND_PLANS,
    DEMAND_PLANS,
)
from .price_source import async_webhook_answer_price_duplicate, async_webhook_choose_price_source
from .camera import WEBHOOK_ACTIONS as CAMERA_ACTIONS
from .identification import webhook_choose_vehicle_identification, webhook_identify_vehicle, webhook_update_guest
from .sessions import async_request_savings, SESSIONS_API_VERSION, sessions_answer, SessionsRefusal
from .site_access import ACTION as SITE_ACCESS_ACTION, webhook_get_site_access
from .site_webhook import SITE_ACTIONS
from .settings import (
    async_update_settings,
    settings_answer,
    settings_failure,
    settings_failure_answer,
    settings_version_of,
    SettingsNotCommitted,
    SettingsReconcileError,
    SettingsRefusal,
)
from .site_settings import async_webhook_update_site_settings


_LOGGER = logging.getLogger(__name__)

#: A handler's answer: a finished response, or the extra fields of the shared success body.
type Outcome = web.Response | dict[str, Any] | None
type Handler = Callable[[HomeAssistant, ChargerConfigEntry, dict[str, Any]], Awaitable[Outcome]]

#: Warning-level log budget for rejected commands; the rest are debug lines.
_REJECTED_WARNING_INTERVAL_S: Final = 60.0
_last_rejected_warning: float | None = None
_last_failure_traceback: float | None = None


#: Settings fields the paired Android app does not read yet. Its decoder refuses a settings record
#: with an unknown field, and with it the whole dashboard, so the webhook leaves them out until an
#: app that reads them is out. A request opts in per field with a top-level `reads` list. A
#: replacement without one keeps the stored value (`fiscal_included` is read-only and never stored).
APP_UNREAD_SETTINGS: Final = (
    "departure_date", "departure_weekdays", "fiscal_included", "notifications", "fill_to_limit", "vehicle_ids",
    "identify_mode", "identify_camera", "users_change_plan", "if_not_ready", "departure_calendar",
    "departure_calendar_only",
)


#: Status lines an app released before them words as "see Home Assistant" in place of the real status: left out of
#: the webhook's status block unless the request reads `APP_READS_IDENTIFICATION_STATUS`.
APP_UNREAD_STATUS_CODES: Final = ("identifying_vehicle", "asking_vehicle")
APP_READS_IDENTIFICATION_STATUS: Final = "identification_status"
#: The solar lines for an empty charger: an app that does not read `APP_READS_SOLAR_NO_CAR_STATUS` gets the line it
#: said before them, `solar_waiting_for_sun`, in their place.
APP_UNREAD_SOLAR_NO_CAR_CODES: Final = ("solar_no_car", "solar_no_car_surplus")
APP_READS_SOLAR_NO_CAR_STATUS: Final = "solar_no_car_status"
#: The solar line of a charger on its own solar regulation: an app that does not read `APP_READS_OWN_SOLAR` gets
#: `solar_waiting_for_sun` in its place (it charges or waits by the charger's own reckoning, and says no current).
APP_UNREAD_OWN_SOLAR_CODES: Final = ("solar_own_regulation", "solar_own_regulation_refused")
APP_READS_OWN_SOLAR: Final = "own_solar_regulation"
#: The car's minimum charge level: an app that does not read `APP_READS_MIN_SOC` gets the ordinary charging line in
#: place of `min_soc_charging`, and vehicle rows without `min_percent` (its settings row is never offered).
APP_UNREAD_MIN_SOC_CODES: Final = ("min_soc_charging",)
APP_READS_MIN_SOC: Final = "min_soc"
#: The charge after a missed departure (`execution/catch_up.py`): an app that does not read
#: `APP_READS_CHARGING_AFTER_DEPARTURE` gets the ordinary charging line, to the same end, in place of
#: `charging_after_departure`, and nothing for `not_reached_after_departure` (its tone is `normal`).
APP_UNREAD_CATCH_UP_CODES: Final = ("charging_after_departure", "not_reached_after_departure")
APP_READS_CHARGING_AFTER_DEPARTURE: Final = "charging_after_departure"
#: Automatic charge periods (`max_periods` null): an app that does not read `APP_READS_AUTO_PERIODS` gets the
#: effective number, `MAX_PERIODS`, in its place, and its replacement echoing that number keeps automatic.
APP_READS_AUTO_PERIODS: Final = "auto_periods"
#: The plan's charge load balancing paused inside its window: an app that does not read `APP_READS_BALANCING_PAUSED`
#: gets the line it already words in its place, load balancing limiting the car to nothing, for the same cause.
APP_UNREAD_BALANCING_PAUSED_CODES: Final = ("balancing_paused",)
APP_READS_BALANCING_PAUSED: Final = "balancing_paused"
#: The plan waiting for the car's level after the car ended its charge short of the target: an app that does not read
#: `APP_READS_CAR_ENDED_WAITING` gets the line it already words for a wait for the car's level in its place.
APP_UNREAD_CAR_ENDED_CODES: Final = ("car_ended_waiting",)
APP_READS_CAR_ENDED_WAITING: Final = "car_ended_waiting"
#: The plan done for the plug-in after the car stopped taking its charge by itself: an app that does not read
#: `APP_READS_CAR_ENDED_DONE` gets the line it already words for a plan that waits for the car in its place.
APP_UNREAD_CAR_ENDED_DONE_CODES: Final = ("car_ended_done",)
APP_READS_CAR_ENDED_DONE: Final = "car_ended_done"
#: A solar charge the sun switched to one phase: an app that does not read `APP_READS_SOLAR_ONE_PHASE` gets the
#: ordinary solar charging line, with the same current, in its place.
APP_UNREAD_SOLAR_ONE_PHASE_CODES: Final = ("solar_charging_one_phase",)
#: The plan's saving against charging now and the solar forecast beside the solar headline: left out for an app that
#: does not read `APP_READS_PLAN_FACTS`, and hybrid's line goes to it without when the sun is expected
#: (`sun_start`, `sun_end`).
APP_UNREAD_PLAN_FACT_CODES: Final = ("plan_saving", "solar_forecast")
APP_UNREAD_HYBRID_SUN_PARAMS: Final = ("sun_start", "sun_end")
APP_READS_PLAN_FACTS: Final = "plan_facts"
APP_READS_SOLAR_ONE_PHASE: Final = "solar_one_phase"
#: The target reached and the sun filling on to the car's limit: an app that does not read `APP_READS_SUN_PAST_TARGET`
#: gets hybrid's need-met line in its place, and under a solar headline nothing (the headline says the rest).
APP_UNREAD_SUN_PAST_TARGET_CODES: Final = ("sun_past_target",)
APP_READS_SUN_PAST_TARGET: Final = "sun_past_target"
#: The charger's own mode working against SpotNav: left out for an app that does not read `APP_READS_OWN_MODE_STATUS`
#: (it would word it as "see Home Assistant"), and the block's tone is then its strongest line left.
APP_UNREAD_OWN_MODE_CODES: Final = ("charger_own_mode",)
APP_READS_OWN_MODE_STATUS: Final = "own_mode_status"
#: The site's import target: an app that does not read `APP_READS_IMPORT_TARGET_STATUS` gets the load-balancing line it
#: already words in place of `import_target_held` (the same amps, cause `import_target`) and of `import_target_paused`
#: (`balancing_paused` where it reads that, else a limit of nothing), and nothing for the facts beside them.
APP_UNREAD_IMPORT_TARGET_FACT_CODES: Final = (
    "import_target_house_over",
    "import_target_released",
    "import_target_at_risk",
)
APP_READS_IMPORT_TARGET_STATUS: Final = "import_target_status"
#: Waking the car for a reading: an app that does not read `APP_READS_WAKE_FOR_READING` gets vehicle rows without
#: `wake_for_reading` (its settings row is never offered).
APP_READS_WAKE_FOR_READING: Final = "wake_for_reading"
#: Where the charger's electricity price lives: the dashboard's `price_source` block is left out for an app that does
#: not read `APP_READS_PRICE_SOURCE` (its decoder refuses a dashboard with an unknown key).
APP_READS_PRICE_SOURCE: Final = "price_source"
#: Phase switching for solar: the webhook dashboard's `phase_switching` block is left out for an app that does not
#: read `APP_READS_PHASE_SWITCHING` (its decoder refuses a dashboard with an unknown key).
APP_READS_PHASE_SWITCHING: Final = "phase_switching"
#: What is still left to set up (`setup_checklist.py`): the dashboard's `setup` block is left out for an app that
#: does not read `APP_READS_SETUP` (its decoder refuses a dashboard with an unknown key).
APP_READS_SETUP: Final = "setup"
#: The price entry's grid tariff (`api/grid_tariff.py`): the dashboard's `grid_tariff` block is left out for an app
#: that does not read `APP_READS_GRID_TARIFF` (its decoder refuses a dashboard with an unknown key).
APP_READS_GRID_TARIFF: Final = "grid_tariff"
#: The guest car (`vehicles/guest.py`): an app that does not read `APP_READS_GUEST` gets no `guest` block, no guest status
#: lines (`APP_UNREAD_GUEST_CODES`), no question at a one-car charger, and no vehicle (`null`) where the guest car
#: stands in the settings' target and the identification block (its decoder knows no such car).
APP_READS_GUEST: Final = "guest"
APP_UNREAD_GUEST_CODES: Final = ("guest_planned", "guest_done")
#: Under a person's Stop nothing can see the unplug that would end it (`stop_unplug_unseen`): left out for an app that
#: does not read `APP_READS_STOP_UNPLUG_UNSEEN` (it would word it as "see Home Assistant"). Its tone is `normal`, so the
#: block's tone stays as it was.
APP_UNREAD_STOP_UNPLUG_UNSEEN_CODES: Final = ("stop_unplug_unseen",)
APP_READS_STOP_UNPLUG_UNSEEN: Final = "stop_unplug_unseen"
#: Under a person's Stop the charger rests in its own solar mode (`stop_rests`): left out for an app that does not
#: read `APP_READS_STOP_RESTS`, as the line above is.
APP_UNREAD_STOP_RESTS_CODES: Final = ("stop_rests",)
APP_READS_STOP_RESTS: Final = "stop_rests"
#: A limit outside SpotNav's reach caps the charge (`charger_circuit_limited`, Easee's circuit dynamic limit): left out
#: for an app that does not read `APP_READS_CIRCUIT_LIMITED`. It is a notice, so the block's tone is worked out again.
APP_UNREAD_CIRCUIT_LIMITED_CODES: Final = ("charger_circuit_limited",)
APP_READS_CIRCUIT_LIMITED: Final = "circuit_limited"
#: The car refusing the offered current (`execution/car_start.py`): SpotNav started the charge in the car
#: (`car_start_made`), or the person is to start it in the car's app (`car_refuses`): left out for an app that does not
#: read `APP_READS_CAR_START`. `car_refuses` is a notice, so the block's tone is worked out again.
APP_UNREAD_CAR_START_CODES: Final = ("car_start_made", "car_refuses")
APP_READS_CAR_START: Final = "car_start"
#: A start the car did not take (`execution/start_not_taken.py`): left out for an app that does not read
#: `APP_READS_START_NOT_TAKEN`. It is a notice, so the block's tone is worked out again.
APP_UNREAD_START_NOT_TAKEN_CODES: Final = ("start_not_taken",)
APP_READS_START_NOT_TAKEN: Final = "start_not_taken"
#: The departure calendar (`planning/calendar_departure.py`): the dashboard's `departure_calendar` block is left out for
#: an app that does not read `APP_READS_DEPARTURE_CALENDAR`, as is the settings field of the same name (a replacement
#: without it keeps the stored calendar).
APP_READS_DEPARTURE_CALENDAR: Final = "departure_calendar"
#: The sun for the price chart (`api/sun.py`): the dashboard's `sun` block is left out for an app that does not read
#: `APP_READS_SUN`.
APP_READS_SUN: Final = "sun"
#: A planned charge that does not fit under the ceiling by its departure (`site/does_not_fit.py`): the dashboard's
#: `does_not_fit` block is left out for an app that does not read `APP_READS_DOES_NOT_FIT`.
APP_READS_DOES_NOT_FIT: Final = "does_not_fit"
#: Each optional top-level dashboard block an app released before it does not read, with the `reads` name that opts
#: into it.
APP_DASHBOARD_BLOCK_READS: Final = {
    "price_source": APP_READS_PRICE_SOURCE,
    "phase_switching": APP_READS_PHASE_SWITCHING,
    "setup": APP_READS_SETUP,
    "grid_tariff": APP_READS_GRID_TARIFF,
    "guest": APP_READS_GUEST,
    "departure_calendar": APP_READS_DEPARTURE_CALENDAR,
    "sun": APP_READS_SUN,
    "does_not_fit": APP_READS_DOES_NOT_FIT,
}
#: Where the area's prices come from and what to do when it has no source of its own: the dashboard's
#: `prices.provider` is left out for an app that does not read `APP_READS_PRICE_PROVIDER`.
APP_READS_PRICE_PROVIDER: Final = "price_provider"
#: A charger given a power (Sigenergy's DC charger): `current_range.kw_per_a`, the kW one ampere per phase is written
#: as, is left out for an app that does not read `APP_READS_POWER_CHARGER` (its decoder refuses a range with an unknown
#: key); such an app shows the planned current in amperes.
APP_READS_POWER_CHARGER: Final = "power_charger"
#: Each optional key inside a dashboard block an app released before it does not read, as `(block, key)`, with the
#: `reads` name that opts into it.
APP_DASHBOARD_NESTED_READS: Final = {
    ("prices", "provider"): APP_READS_PRICE_PROVIDER,
    ("current_range", "kw_per_a"): APP_READS_POWER_CHARGER,
}
#: The level the running hour is held under (`grid_tariff.demand.effective_target_kw`): left out for an app that does
#: not read `APP_READS_EFFECTIVE_TARGET` (its decoder refuses a demand block with an unknown key), in the dashboard
#: and in `update_grid_tariff`'s answer.
APP_READS_EFFECTIVE_TARGET: Final = "effective_target"
#: The supplier's markup, what a sold kWh earns beyond spot and whether anything is sold (`grid_tariff.supplier_markup`,
#: `.sell_adjustment`, `.sells`):
#: left out for an app that does not read `APP_READS_SUPPLIER_FEES` (its decoder refuses a block with an unknown key),
#: in the dashboard and in `update_grid_tariff`'s answer. Its write without them keeps the stored figures.
APP_READS_SUPPLIER_FEES: Final = "supplier_fees"
APP_UNREAD_SUPPLIER_FEE_KEYS: Final = ("supplier_markup", "sell_adjustment", "sells")
#: The fixed sell price and the grid fee by time band (`grid_tariff.sell_fixed`, `.fee_bands`): left out for an app that
#: does not read `APP_READS_FEE_BANDS` (its decoder refuses a block with an unknown key), in the dashboard and in
#: `update_grid_tariff`'s answer. Its write without them keeps the stored ones.
APP_READS_FEE_BANDS: Final = READS_FEE_BANDS
APP_UNREAD_FEE_BAND_KEYS: Final = FEE_BAND_KEYS
#: The price entry's power level and its count (`grid_tariff.demand.power_level`, `.level_count`): left out for an app
#: that does not read `APP_READS_POWER_LEVEL` (its decoder refuses a demand block with an unknown key), in the
#: dashboard and in `update_grid_tariff`'s answer. Its write without `power_level` keeps the stored one.
APP_READS_POWER_LEVEL: Final = READS_POWER_LEVEL
APP_UNREAD_POWER_LEVEL_KEYS: Final = POWER_LEVEL_KEYS
#: What the plans do with the demand charge (`grid_tariff.demand.plans`): left out for an app that does not read
#: `APP_READS_DEMAND_PLANS` (its decoder refuses a demand block with an unknown key).
APP_READS_DEMAND_PLANS: Final = READS_DEMAND_PLANS
#: What SpotNav saved against charging at once on plug-in (`plug_in_saving` on the `sessions` answer's summaries and
#: sessions, `api/sessions.py`): left out for an app that does not read `APP_READS_PLUG_IN_SAVING` (its decoder
#: refuses a session with an unknown key).
APP_READS_PLUG_IN_SAVING: Final = "plug_in_saving"
#: Each vehicle-row field an app released before it does not read, with the `reads` name that opts into it.
APP_VEHICLE_FIELD_READS: Final = {"min_percent": APP_READS_MIN_SOC, "wake_for_reading": APP_READS_WAKE_FOR_READING}


def _status_for_app(line: Any, opted_in: set[str], *, under_solar: bool = False) -> Any:
    """One status line as the app reads it: unchanged, replaced by the line an older app knows, or `None` (left out).
    `under_solar`: the block has a solar headline."""
    if not isinstance(line, dict):
        return line
    code = line.get("code")
    if code in APP_UNREAD_SUN_PAST_TARGET_CODES and APP_READS_SUN_PAST_TARGET not in opted_in:
        return None if under_solar else {"code": "hybrid_satisfied", "params": {}}
    if code in APP_UNREAD_STATUS_CODES and APP_READS_IDENTIFICATION_STATUS not in opted_in:
        return None
    if code in APP_UNREAD_SOLAR_NO_CAR_CODES and APP_READS_SOLAR_NO_CAR_STATUS not in opted_in:
        return {"code": "solar_waiting_for_sun", "params": {}}
    if code in APP_UNREAD_OWN_SOLAR_CODES and APP_READS_OWN_SOLAR not in opted_in:
        return {"code": "solar_waiting_for_sun", "params": {}}
    if code in APP_UNREAD_MIN_SOC_CODES and APP_READS_MIN_SOC not in opted_in:
        return {"code": "charging_now", "params": {"until": None}}
    if code in APP_UNREAD_CATCH_UP_CODES and APP_READS_CHARGING_AFTER_DEPARTURE not in opted_in:
        if code == "charging_after_departure":
            params = line.get("params") if isinstance(line.get("params"), dict) else {}
            return {"code": "charging_now", "params": {"until": params.get("until")}}
        return None
    if code in APP_UNREAD_BALANCING_PAUSED_CODES and APP_READS_BALANCING_PAUSED not in opted_in:
        params = line.get("params") if isinstance(line.get("params"), dict) else {}
        return {"code": "load_balancing_limited", "params": {"limit_a": 0, "phase": None, "cause": params.get("cause")}}
    if code in APP_UNREAD_CAR_ENDED_CODES and APP_READS_CAR_ENDED_WAITING not in opted_in:
        return {"code": "waiting_for_vehicle_update", "params": {}}
    if code in APP_UNREAD_CAR_ENDED_DONE_CODES and APP_READS_CAR_ENDED_DONE not in opted_in:
        return {"code": "waiting_for_vehicle_update", "params": {}}
    if code in APP_UNREAD_SOLAR_ONE_PHASE_CODES and APP_READS_SOLAR_ONE_PHASE not in opted_in:
        params = line.get("params") if isinstance(line.get("params"), dict) else {}
        return {"code": "solar_charging", "params": {"requested_a": params.get("requested_a")}}
    if code in APP_UNREAD_PLAN_FACT_CODES and APP_READS_PLAN_FACTS not in opted_in:
        return None
    if code in APP_UNREAD_OWN_MODE_CODES and APP_READS_OWN_MODE_STATUS not in opted_in:
        return None
    if code in APP_UNREAD_GUEST_CODES and APP_READS_GUEST not in opted_in:
        return None
    if code in APP_UNREAD_STOP_UNPLUG_UNSEEN_CODES and APP_READS_STOP_UNPLUG_UNSEEN not in opted_in:
        return None
    if code in APP_UNREAD_STOP_RESTS_CODES and APP_READS_STOP_RESTS not in opted_in:
        return None
    if code in APP_UNREAD_CIRCUIT_LIMITED_CODES and APP_READS_CIRCUIT_LIMITED not in opted_in:
        return None
    if code in APP_UNREAD_CAR_START_CODES and APP_READS_CAR_START not in opted_in:
        return None
    if code in APP_UNREAD_START_NOT_TAKEN_CODES and APP_READS_START_NOT_TAKEN not in opted_in:
        return None
    if APP_READS_IMPORT_TARGET_STATUS not in opted_in:
        params = line.get("params") if isinstance(line.get("params"), dict) else {}
        if code in APP_UNREAD_IMPORT_TARGET_FACT_CODES:
            return None
        if code == "import_target_held":
            return {
                "code": "load_balancing_limited",
                "params": {"limit_a": params.get("limit_a"), "phase": None, "cause": "import_target"},
            }
        if code == "import_target_paused":
            if APP_READS_BALANCING_PAUSED in opted_in:
                return {"code": "balancing_paused", "params": {"retry_at": params.get("until"), "cause": "import_target"}}
            return {"code": "load_balancing_limited", "params": {"limit_a": 0, "phase": None, "cause": "import_target"}}
    if code == "hybrid_grid" and APP_READS_PLAN_FACTS not in opted_in and isinstance(line.get("params"), dict):
        params = {key: value for key, value in line["params"].items() if key not in APP_UNREAD_HYBRID_SUN_PARAMS}
        return {**line, "params": params}
    return line


def _status_block_for_app(status: dict[str, Any], opted_in: set[str]) -> dict[str, Any]:
    """A status block (`{tone, lines}`) with each line as the app reads it (`_status_for_app`)."""
    under_solar = any(
        isinstance(line, dict) and str(line.get("code") or "").startswith("solar_") for line in status["lines"]
    )
    lines = [
        kept
        for kept in (_status_for_app(line, opted_in, under_solar=under_solar) for line in status["lines"])
        if kept is not None
    ]
    shown = {**status, "lines": lines}
    if any(
        isinstance(line, dict)
        and line.get("code")
        in (
            *APP_UNREAD_OWN_MODE_CODES,
            *APP_UNREAD_GUEST_CODES,
            *APP_UNREAD_CIRCUIT_LIMITED_CODES,
            *APP_UNREAD_CAR_START_CODES,
            *APP_UNREAD_START_NOT_TAKEN_CODES,
        )
        for line in status["lines"]
    ):
        # A notice left out may have been the only one: the tone is the strongest line the app still gets.
        shown["tone"] = status_tone(lines)
    return shown


def _opted_in(payload: dict[str, Any]) -> set[str]:
    reads = payload.get("reads")
    return {name for name in reads if isinstance(name, str)} if isinstance(reads, list) else set()


def _identification_for_app(block: Any, opted_in: set[str]) -> Any:
    """The identification block as an app that does not read the guest car reads it: none for a one-car charger, and
    no vehicle where the guest car stands."""
    if APP_READS_GUEST in opted_in or not isinstance(block, dict):
        return block
    candidates = block.get("candidates")
    if isinstance(candidates, list) and len(candidates) < 2:
        return None
    if block.get("vehicle_id") == GUEST_VEHICLE_ID:
        return {**block, "vehicle_id": None}
    return block


def _vehicle_for_app(row: Any, opted_in: set[str]) -> Any:
    """One vehicle row as the app reads it: without the fields it has not opted into."""
    if not isinstance(row, dict):
        return row
    withheld = {field for field, read in APP_VEHICLE_FIELD_READS.items() if read not in opted_in}
    return {key: value for key, value in row.items() if key not in withheld} if withheld else row


def _vehicle_answer_for_app(body: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """`update_vehicle`'s answer with its `vehicle` row as the app reads it (`_vehicle_for_app`)."""
    if not isinstance(body.get("vehicle"), dict):
        return body
    return {**body, "vehicle": _vehicle_for_app(body["vehicle"], _opted_in(payload))}


def _grid_tariff_for_app(block: Any, opted_in: set[str]) -> Any:
    """A `grid_tariff` block as the app reads it: without `demand.effective_target_kw`, without the power level
    (`demand.power_level`, `demand.level_count`), without the supplier's figures and without the fixed sell price and
    the fee bands unless it opted in to each."""
    if not isinstance(block, dict):
        return block
    if APP_READS_SUPPLIER_FEES not in opted_in and any(key in block for key in APP_UNREAD_SUPPLIER_FEE_KEYS):
        block = {key: value for key, value in block.items() if key not in APP_UNREAD_SUPPLIER_FEE_KEYS}
    if APP_READS_FEE_BANDS not in opted_in and any(key in block for key in APP_UNREAD_FEE_BAND_KEYS):
        block = {key: value for key, value in block.items() if key not in APP_UNREAD_FEE_BAND_KEYS}
    withheld = set()
    if APP_READS_EFFECTIVE_TARGET not in opted_in:
        withheld.add("effective_target_kw")
    if APP_READS_POWER_LEVEL not in opted_in:
        withheld.update(APP_UNREAD_POWER_LEVEL_KEYS)
    if APP_READS_DEMAND_PLANS not in opted_in:
        withheld.add(DEMAND_PLANS)
    demand = block.get("demand")
    if not isinstance(demand, dict) or not withheld & set(demand):
        return block
    return {**block, "demand": {key: value for key, value in demand.items() if key not in withheld}}


def _grid_tariff_answer_for_app(answer: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """`update_grid_tariff`'s answer with its block as the app reads it (`_grid_tariff_for_app`)."""
    if "grid_tariff" not in answer:
        return answer
    return {**answer, "grid_tariff": _grid_tariff_for_app(answer["grid_tariff"], _opted_in(payload))}


def _for_app(body: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """`body` with what the app cannot read yet taken out: fields of its settings record, and status lines.

    A request opts in per field with a top-level `reads` list (`identification_status` for the identification's
    status lines, `solar_no_car_status` for the solar lines of an empty charger,
    `own_solar_regulation` for the solar line of a charger on its own solar regulation, `min_soc` for the car's minimum
    charge level: its status line and the vehicle rows' `min_percent`; `auto_periods` for a `max_periods` of
    null; `balancing_paused` for the plan's charge load balancing paused; `car_ended_waiting` for the plan waiting for
    the car's level after the car ended its charge; `car_ended_done` for the plan done for the plug-in after the car
    stopped taking its charge by itself; `charging_after_departure` for the status lines of the charge after
    a missed departure; `wake_for_reading` for the vehicle rows' `wake_for_reading`; `solar_one_phase` for a solar charge the sun
    switched to one phase; `price_source` for the dashboard's `price_source` block; `phase_switching` for its
    `phase_switching` block; `grid_tariff` for its `grid_tariff` block; `price_provider` for `prices.provider`; `setup` for its `setup` block; `plan_facts` for the status lines
    `plan_saving` and `solar_forecast` and hybrid's `sun_start`/`sun_end`; `own_mode_status` for the status line
    `charger_own_mode`; `sun_past_target` for the status line `sun_past_target`; `import_target_status` for the import
    target's five status lines; `effective_target` for `grid_tariff.demand.effective_target_kw`; `power_level` for
    `grid_tariff.demand.power_level` and `.level_count`; `supplier_fees` for
    `grid_tariff.supplier_markup`, `.sell_adjustment` and `.sells`; `fee_bands` for `grid_tariff.sell_fixed` and
    `.fee_bands`; `guest` for the guest
    car: the `guest` block, its status lines, a one-car charger's question and the guest standing as the vehicle;
    `stop_unplug_unseen` for the status line of a person's Stop nothing can see end; `stop_rests` for the one of a
    person's Stop that rests the charger in its own solar mode; `car_start` for the status lines
    of the car refusing the offered current (`car_start_made`, `car_refuses`); `departure_calendar` for the
    dashboard's `departure_calendar` block and the settings field; `power_charger` for `current_range.kw_per_a`);
    anything else in it, or a `reads` that is not a list, is ignored.
    """
    opted_in = _opted_in(payload)
    withheld_blocks = {block for block, read in APP_DASHBOARD_BLOCK_READS.items() if read not in opted_in}
    if withheld_blocks & set(body):
        body = {key: value for key, value in body.items() if key not in withheld_blocks}
    if "grid_tariff" in body:
        body = {**body, "grid_tariff": _grid_tariff_for_app(body["grid_tariff"], opted_in)}
    for (block, field), read in APP_DASHBOARD_NESTED_READS.items():
        inner = body.get(block)
        if read not in opted_in and isinstance(inner, dict) and field in inner:
            body = {**body, block: {key: value for key, value in inner.items() if key != field}}
    if isinstance(body.get("vehicles"), list):
        body = {**body, "vehicles": [_vehicle_for_app(row, opted_in) for row in body["vehicles"]]}
    if "identification" in body:
        body = {**body, "identification": _identification_for_app(body["identification"], opted_in)}
    status = body.get("status")
    if isinstance(status, dict) and isinstance(status.get("lines"), list):
        body = {**body, "status": _status_block_for_app(status, opted_in)}
    settings = body.get("settings")
    if not isinstance(settings, dict):
        return body
    withheld = set(APP_UNREAD_SETTINGS) - opted_in
    shown = {key: value for key, value in settings.items() if key not in withheld}
    target = shown.get("target")
    if APP_READS_GUEST not in opted_in and isinstance(target, dict) and target.get("vehicle_id") == GUEST_VEHICLE_ID:
        # The guest stays when the app writes this back (`api/settings.py`).
        shown["target"] = {**target, "vehicle_id": None}
    if APP_READS_AUTO_PERIODS not in opted_in and "max_periods" in shown and shown["max_periods"] is None:
        shown["max_periods"] = MAX_PERIODS
    return {**body, "settings": shown}


def _log_rejected(error: Exception) -> None:
    global _last_rejected_warning  # noqa: PLW0603 - one process-wide rate limit
    now = time.monotonic()
    if _last_rejected_warning is None or now - _last_rejected_warning >= _REJECTED_WARNING_INTERVAL_S:
        _last_rejected_warning = now
        _LOGGER.warning("Rejected SpotNav webhook command: %s", error)
    else:
        _LOGGER.debug("Rejected SpotNav webhook command: %s", error)


def _log_failure(error: Exception) -> None:
    """An unexpected failure: the traceback once per interval, the rest as one debug line."""
    global _last_failure_traceback  # noqa: PLW0603 - one process-wide rate limit
    now = time.monotonic()
    if _last_failure_traceback is None or now - _last_failure_traceback >= _REJECTED_WARNING_INTERVAL_S:
        _last_failure_traceback = now
        _LOGGER.error("SpotNav charger command failed", exc_info=error)
    else:
        _LOGGER.debug("SpotNav charger command failed: %r", error)


async def async_manual_action(
    entry: ChargerConfigEntry,
    action: str,
    *,
    amps: int | None = None,
    choice: str | None = None,
) -> None:
    """Route a manual charger action through the charger's one authority boundary.

    The boundary keeps a button press or webhook `cancel` from interleaving with an Auto
    installation, and a cancel's notification from reinstalling the plan it cancelled. `start`, `stop` and
    `cancel` are a person's Start or Stop: they pause Auto for the plug-in session (`manual`); `follow` ends
    that pause and follows the plan.

    `stop` with a typed `choice` is a pause and `resume` clears it; both go to the planner controller
    because they concern automatic execution. A `stop` without a choice is the immediate stop.
    A choice or action the boundary cannot honour is refused by its own code before anything changes.
    """
    data = entry.runtime_data
    executor = data.executor
    if executor is None:
        raise RuntimeError("this charger has no authority boundary")
    if action == "start":
        await executor.async_manual_start(amps)
    elif action == "stop" and choice is None:
        await executor.async_manual_stop()
    elif action in ("stop", "resume"):
        if data.preview is None:
            raise RuntimeError("this charger has no automatic planner to pause")
        if action == "stop":
            await data.preview.async_manual_action(ACTION_STOP, choice)
        else:
            await data.preview.async_manual_action(ACTION_RESUME, None)
    elif action == "cancel":
        await executor.async_manual_cancel()
    else:
        await executor.async_manual_follow()



async def _executed_command(entry: ChargerConfigEntry, action: str, **kwargs: Any) -> Outcome:
    """A person's Start or immediate Stop: the charger command decides. One the charger executed whose pause
    could not be saved (`reconcile_failed`: it holds in memory and the save is retried) is a success with
    an additive `warning`, never a conflict that says nothing moved."""
    try:
        await async_manual_action(entry, action, **kwargs)
    except AutoControlCommitted as committed:
        if committed.code != EXECUTION_RECONCILE_FAILED:
            raise
        _LOGGER.warning("SpotNav charger %s: done, but its pause could not be saved yet", action)
        return {"warning": EXECUTION_RECONCILE_FAILED}
    return None


ERROR_INVALID_AMPS: Final = "invalid_amps"


def _start_amps(payload: dict[str, Any]) -> int | None:
    """The `amps` of a start: absent, or a whole number inside the supported range, else a stable refusal before
    anything changes (a bool, a float, `inf` and a number out of range are all refused)."""
    if "amps" not in payload or payload["amps"] is None:
        return None
    amps = payload["amps"]
    if isinstance(amps, float) and amps.is_integer():
        amps = int(amps)
    if isinstance(amps, bool) or not isinstance(amps, int) or not ABSOLUTE_MIN_AMPS <= amps <= ABSOLUTE_MAX_AMPS:
        raise ValueError(ERROR_INVALID_AMPS)
    return amps


async def _start(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
    """A human deciding to charge; a reading at or above the target does not veto it."""
    amps = _start_amps(payload)
    return await _executed_command(entry, "start", amps=amps)


async def _stop(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
    """With a `choice` it is Auto's pause; without one, the immediate stop."""
    choice = payload.get("choice")
    if choice is None:
        return await _executed_command(entry, "stop")
    await async_manual_action(entry, "stop", choice=choice)
    return None


async def _resume(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
    """Clearing the typed pause is the whole act; a charger with no stored pause is still accepted."""
    await async_manual_action(entry, "resume")
    return None


async def _refresh_vehicle(
    hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]
) -> Outcome:
    """Ask Home Assistant to re-read the vehicle's own entities, never waking the car.

    The answer carries a count, not readings: the dashboard reports those.
    """
    return {"entity_count": await async_refresh_vehicle(hass, payload.get("vehicle_id"))}


async def _set_charge_limit(
    hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]
) -> Outcome:
    """Write the vehicle's own charge-limit entity; `ok` means the write happened."""
    await async_set_charge_limit(hass, payload.get("vehicle_id"), payload["percent"])
    return None


async def _dashboard(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
    """The one read: the dashboard payload the card reads over the WebSocket, for this charger."""
    dashboard = await async_webhook_dashboard(hass, entry, payload.get("api_version"))
    if isinstance(dashboard, DashboardFailure):
        return web.json_response(
            {"ok": False, "error": dashboard.code, "action": "dashboard"}, status=400
        )
    return web.json_response(_for_app({"ok": True, "action": "dashboard", **dashboard}, payload))


async def _sessions(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
    """A read twinning `spotnav/get_sessions`: the same request fields (`month`, `format`, `limit`, `from`,
    `to`) and the same answer, with the routing `action` beside it. `plug_in_saving` (on each summary and session)
    only for a request that reads it (`reads: ["plug_in_saving"]`)."""
    version = payload.get("api_version", SESSIONS_API_VERSION)
    if type(version) is not int or version != SESSIONS_API_VERSION:
        return web.json_response(
            {"ok": False, "error": ERROR_UNSUPPORTED_VERSION, "action": "sessions"}, status=400
        )
    try:
        savings = None
        if APP_READS_PLUG_IN_SAVING in _opted_in(payload):
            savings = await async_request_savings(hass, entry.entry_id, payload)
        answer = sessions_answer(hass, entry.entry_id, payload, savings)
    except SessionsRefusal as refusal:
        return web.json_response({"ok": False, "error": refusal.code, "action": "sessions"}, status=400)
    return web.json_response({"ok": True, "action": "sessions", **answer})


async def _settings(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
    """A full replacement at a revision the caller names, via the WebSocket command's function.

    The answer is the canonical settings envelope plus the routing `action`. HTTP separates a bad
    request (400), a conflict (409) and a server failure (500); inside the last, the stable code
    separates "nothing written" from "written but not recalculated".
    """
    action = "settings"
    if "api_version" in payload and settings_version_of(payload["api_version"]) is None:
        return web.json_response(
            {"ok": False, "error": ERROR_UNSUPPORTED_VERSION, "action": action}, status=400
        )
    try:
        committed = await async_update_settings(
            hass,
            entry.entry_id,
            expected_revision=payload.get("expected_revision"),
            replacement=payload.get("settings"),
            from_app=True,
            reads_auto_periods=APP_READS_AUTO_PERIODS in _opted_in(payload),
        )
    except SettingsRefusal as refusal:
        return web.json_response(_for_app({**settings_failure(refusal.code, None), "action": action}, payload), status=400)
    except (SettingsReconcileError, SettingsNotCommitted) as failure:
        # Valid request, resolvable charger: our follow-up or persistence failed (502 here means
        # the charger's own command failed).
        return web.json_response(
            _for_app({**settings_failure_answer(hass, entry.entry_id, failure.code, failure.settings), "action": action}, payload), status=500
        )
    except AutoSettingsError as refusal:
        store = domain_data(hass).auto_store
        current = None if store is None else store.settings(entry.entry_id)
        return web.json_response(
            _for_app({**settings_failure_answer(hass, entry.entry_id, refusal.code, current), "action": action}, payload),
            status=409 if refusal.code == "revision_conflict" else 400,
        )
    return web.json_response(_for_app({**settings_answer(hass, entry.entry_id, committed), "action": action}, payload))


async def _plan_preview(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
    """What a `settings` replacement of this body would plan, with nothing saved (`api/plan_preview.py`): the
    command's envelope with the routing `action`, its status lines as the app reads the dashboard's (`reads`)."""
    action = "plan_preview"
    opted_in = _opted_in(payload)
    status, answer = await async_webhook_plan_preview(
        hass, entry, payload, reads_auto_periods=APP_READS_AUTO_PERIODS in opted_in
    )
    preview = answer.get("preview")
    if isinstance(preview, dict) and isinstance(preview.get("status"), dict):
        answer = {**answer, "preview": {**preview, "status": _status_block_for_app(preview["status"], opted_in)}}
    headers = {"Retry-After": str(answer["retry_after_s"])} if "retry_after_s" in answer else None
    return web.json_response({**answer, "action": action}, status=status, headers=headers)


async def _push_register(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
    """An app from before the per-phone settings: its relay `push_ref` and the events it wants woken for, or `null`
    to stop, applied to its phone (`notifications/phones.apply_push_register`); the ref is never logged."""
    action = "push_register"
    try:
        registration = parse_push_register(payload)
    except PushRegisterError as refusal:
        _log_rejected(refusal)
        return web.json_response({"ok": False, "error": ERROR_INVALID_PUSH, "action": action}, status=400)
    push = entry.runtime_data.push
    if push is None:
        raise RuntimeError("this charger has no push registration")
    await push.async_register(registration)
    return None


def _bounded_write(
    write: Callable[[HomeAssistant, ChargerConfigEntry, dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]],
    action: str,
    for_app: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
) -> Handler:
    """A write twinning a WebSocket command: its own envelope (with what the app has not opted into taken out,
    `for_app`), the routing `action` beside it."""

    async def handler(hass: HomeAssistant, entry: ChargerConfigEntry, payload: dict[str, Any]) -> Outcome:
        status, envelope = await write(hass, entry, payload)
        if for_app is not None:
            envelope = for_app(envelope, payload)
        return web.json_response({**envelope, "action": action}, status=status)

    return handler


#: Every action the webhook answers. `dashboard`, `sessions`, `price_days`, `get_power_month`,
#: `suggest_import_target` and the site's reads (`api/site_webhook.py`: `get_house`, `get_house_now`,
#: `get_house_history`, `get_house_loads`, `get_heat`, `get_heat_history`, `get_site_settings_view` and
#: `battery_control` without `changes`) are the reads.
ACTIONS: Final[dict[str, Handler]] = {
    "start": _start,
    "stop": _stop,
    "resume": _resume,
    "refresh_vehicle": _refresh_vehicle,
    "set_charge_limit": _set_charge_limit,
    "dashboard": _dashboard,
    "sessions": _sessions,
    "price_days": webhook_price_days,
    "settings": _settings,
    "plan_preview": _plan_preview,
    "update_vehicle": _bounded_write(async_webhook_update_vehicle, "update_vehicle", _vehicle_answer_for_app),
    "update_site_settings": _bounded_write(async_webhook_update_site_settings, "update_site_settings"),
    "update_charger_priority": _bounded_write(
        async_webhook_update_charger_priority, "update_charger_priority"
    ),
    "update_phase_switching": _bounded_write(async_webhook_update_phase_switching, "update_phase_switching"),
    "choose_price_source": _bounded_write(async_webhook_choose_price_source, "choose_price_source"),
    "answer_price_duplicate": _bounded_write(async_webhook_answer_price_duplicate, "answer_price_duplicate"),
    "update_grid_tariff": _bounded_write(
        async_webhook_update_grid_tariff, "update_grid_tariff", _grid_tariff_answer_for_app
    ),
    "push_register": _push_register,
    NOTIFICATION_PHONES_ACTION: webhook_phone_notifications,
    "identify_vehicle": webhook_identify_vehicle,
    "choose_vehicle_identification": webhook_choose_vehicle_identification,
    "update_guest": webhook_update_guest,
    "fix_own_mode": webhook_fix_own_mode,
    "release_import_target": webhook_release_import_target,
    "take_what_fits": webhook_take_what_fits,
    "later_departure": webhook_later_departure,
    "get_power_month": webhook_get_power_month,
    "suggest_import_target": webhook_suggest_import_target,
    "dismiss_setup_item": webhook_dismiss_setup_item,
    SITE_ACCESS_ACTION: webhook_get_site_access,
    STRINGS_ACTION: async_webhook_strings,
    **CAMERA_ACTIONS,
    **SITE_ACTIONS,
}



#: What a carrier makes of one action: the call that answers it, or `None` for an action it does not answer.
type Call = Callable[[], Awaitable[Outcome]]
type Resolver = Callable[[str, dict[str, Any]], Call | None]


async def async_answer_webhook(hass: HomeAssistant, request: web.Request, resolve: Resolver) -> web.Response:
    """One webhook request, for every carrier (the charger webhook, the site webhook): the envelope (`version: 1`, a
    JSON object, a known `action`), the app's first use noted, and every refusal mapped to its HTTP status and stable
    code. `resolve(action, payload)` is the carrier's binding."""
    try:
        payload: dict[str, Any] = await request.json()
        if not isinstance(payload, dict):
            # A list, string or number is a bad request with a stable code, not a failure.
            return web.json_response({"ok": False, "error": "payload_not_object"}, status=400)
        if payload.get("version") != 1:
            raise ValueError("Unsupported payload version")
        action = payload.get("action")
        call = resolve(action, payload) if isinstance(action, str) else None
        if call is None:
            raise ValueError("Unsupported action")
        # Only the SpotNav app speaks to this webhook: once it has, "Pair the app" is done for good.
        await async_note_app_used(hass)
        outcome = await call()
        if isinstance(outcome, web.Response):
            return outcome
        return web.json_response({"ok": True, "action": action, **(outcome or {})})
    except (VehicleRefreshLimited, VehicleChargeLimitLimited) as limited:
        # Well-formed and the vehicle exists, but cannot be asked yet: 429 with Retry-After.
        retry_after_s = math.ceil(limited.retry_after_s)
        _LOGGER.debug("Refused a per-vehicle request: retry in %d s", retry_after_s)
        return web.json_response(
            {"ok": False, "error": str(limited), "retry_after_s": retry_after_s},
            status=429,
            headers={"Retry-After": str(retry_after_s)},
        )
    except (KeyError, TypeError, ValueError) as error:
        _log_rejected(error)
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    except AutoControlError as refusal:
        # The boundary's own answer to a pause/resume: not admissible (nothing moved), or
        # committed with a failed follow-up. The stable code is the content.
        _LOGGER.debug("Refused a SpotNav webhook action: %s", refusal.code)
        return web.json_response({"ok": False, "error": refusal.code}, status=409)
    except ChargingExecutionError as failure:
        # The charger could not be brought to it (a stop its control did not take): the stable code.
        _LOGGER.warning("SpotNav charger command failed: %s", failure.code)
        return web.json_response({"ok": False, "error": failure.code}, status=502)
    except Exception as error:  # noqa: BLE001 - the last net, on the same budget as a rejection
        _log_failure(error)
        return web.json_response({"ok": False, "error": "Charger command failed"}, status=502)


def charger_call(hass: HomeAssistant, entry: ChargerConfigEntry, action: str, payload: dict[str, Any]) -> Call | None:
    """The charger webhook's binding of one action to its charger (`ACTIONS`), `None` for one it does not answer."""
    handler = ACTIONS.get(action)
    if handler is None:
        return None
    return lambda: handler(hass, entry, payload)


def _handler_for(entry: ChargerConfigEntry) -> Callable[..., Awaitable[web.Response]]:
    async def async_handle_webhook(
        hass: HomeAssistant, _webhook_id: str, request: web.Request
    ) -> web.Response:
        return await async_answer_webhook(
            hass, request, lambda action, payload: charger_call(hass, entry, action, payload)
        )

    return async_handle_webhook


def async_register_entry_webhook(
    hass: HomeAssistant, entry: ConfigEntry, name: str, handler: Callable[..., Awaitable[web.Response]]
) -> None:
    """Register an entry's webhook under the id its data holds now, record it (`SpotNavData.webhook_ids`), and
    unregister the id recorded then when the entry unloads or fails to set up (`api/phones.py` may have moved it to a
    new id in between, also while the setup was still running)."""
    webhook_id = entry.data[CONF_WEBHOOK_ID]
    webhook.async_register(hass, DOMAIN, name, webhook_id, handler, local_only=False, allowed_methods=("POST",))
    domain_data(hass).webhook_ids[entry.entry_id] = webhook_id

    def _unregister() -> None:
        registered = domain_data(hass).webhook_ids.pop(entry.entry_id, None)
        if registered is not None:
            webhook.async_unregister(hass, registered)

    entry.async_on_unload(_unregister)


def async_move_charger_webhook(hass: HomeAssistant, entry: ChargerConfigEntry) -> None:
    """The charger's id in its data was replaced (`api/phones.py`): where a webhook is registered for it now (loaded,
    or set up far enough), answer at the new id only. Where none is, the setup registers the id the data holds."""
    registered = domain_data(hass).webhook_ids.get(entry.entry_id)
    new = entry.data[CONF_WEBHOOK_ID]
    if registered is None or registered == new:
        return
    webhook.async_unregister(hass, registered)
    webhook.async_register(
        hass, DOMAIN, CHARGER_WEBHOOK_NAME, new, _handler_for(entry), local_only=False, allowed_methods=("POST",)
    )
    domain_data(hass).webhook_ids[entry.entry_id] = new


#: The name Home Assistant lists the charger webhook by.
CHARGER_WEBHOOK_NAME: Final = "SpotNav charging control"


def async_register_charger_webhook(hass: HomeAssistant, entry: ChargerConfigEntry) -> None:
    """Register this charger's webhook, and unregister it when the entry unloads or fails to set up."""
    async_register_entry_webhook(hass, entry, CHARGER_WEBHOOK_NAME, _handler_for(entry))
