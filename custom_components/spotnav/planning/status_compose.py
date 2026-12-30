"""One status, composed here, worded by each client.

Pure: no Home Assistant imports. `compose_status(StatusFacts)` returns

    {"tone": "normal" | "notice" | "blocking",
     "lines": [{"code": "<stable code>", "params": {<name>: <typed fact>}}, ...]}

`lines[0]` is the headline; the other lines are facts shown with it. Params are typed facts and
never text: instants are offset-bearing ISO strings (clients format them in the market's zone),
energies are kWh, money is `{amount_minor, currency}` (the minor unit, an integer), currents are A,
percents are percent, distances are Swedish mil, and a list is a list of stable codes. `tone`
replaces every client-side red/neutral judgement: a banner is red only when this says `blocking`.

Precedence (first match wins the headline; "add" rows append a fact line)
---------------------------------------------------------------------------
1. BLOCKING. Any blocking condition replaces the whole block: every blocking line, in this order,
   nothing else; the block's tone is that of its strongest line. charger_unavailable,
   charger_ignores_stop (under a person's Stop the charger kept charging after the stops SpotNav sent,
   and no more are sent), price_data_invalid, price_data_unavailable (no usable interval at all), settings_incomplete
   (tone `notice`: a charger still being set up is not a fault, so on its own it is not red),
   solar_unavailable, target_soc_unknown, price_horizon_missing, planning_unavailable,
   planning_error.
   Exception: when the charger is drawing current, one charging_now line follows them (the tone
   is unchanged).
2. paused{until, choice, action, ends} (headline), then charging_now(until=None) when the charger is
   drawing anyway (a person's Start). A person's Start or Stop pauses Auto for the plug-in session: choice
   `manual`, `action` the Start or the Stop, and `ends` what ends it: `unplug` (the plug-in the car is
   in), `next_plug_in` (a Stop given with no car plugged in: the unplug after the next plug-in) or
   `resume` (a charger that cannot say when a car is plugged in). A Start also ends when the car is full;
   clients say so. Every other pause carries `action` and `ends` as null. Under a person's Stop that the unplug
   would end, stop_unplug_unseen follows when nothing can see the unplug: the charger, which otherwise says when a
   car is plugged in, says nothing now (a Charge Amps connector turned off says `Unavailable`), and the car has no
   plug sensor that gave a fresh reading since (`execution/car_plug_fallback.py`). Clients say to press Start or
   Resume; it is never a notification.
3. Strategy headline when `strategy_state` exists (solar / hybrid), in place of 4. A solar that is off
   for want of a basis says why where it is known (solar_no_grid_power, solar_battery_unreadable) in
   place of solar_no_reading_*; then solar_charger_current_missing (it runs blind, at the minimum current)
   and solar_site_incomplete (the phases it runs without, on the total grid power) follow. A charge the
   car ended by itself is solar_vehicle_full (at its own limit) or solar_car_stopped{time} (tried again
   at `time`) in place of solar_waiting_for_sun, and so is an empty charger: solar_no_car_surplus while the surplus
   would start a car (`start_a`), else solar_no_car. A solar charge the sun switched to one phase
   (`ChargingController.switched_phases`) is solar_charging_one_phase{requested_a} in place of solar_charging, so
   the phase count and the power on one phase are told. With the car's target reached and the sun free to fill
   on up to the car's own known limit (`target_stop.sun_fill_limit_percent`), sun_past_target{percent} follows
   the solar headline, and under hybrid takes hybrid_satisfied's place. When planning
   is waiting on prices (waiting_for_history, waiting_for_publication, buying_before_publication)
   that plan line follows the strategy headline (normal tone, params as in 4), so the wait is
   never hidden by the strategy.
4. Plan headline, the card's `statusSentence` chain:
     charging_without_prices (+plan_energy) > topping_off{until} (the plan's last window ended with the
     car still drawing on a charge to its own limit: it charges until the car is full, at most until
     `until`) > left_on_full (the car ended a charge to its own limit by itself: the charger is left on for what
     it draws on its own, preconditioning or cell balancing, until the unplug, a person's Stop or the next plan's
     window) > car_ended_waiting{soc_percent, estimated} (the car ended the plan's charge by itself short of
     the target, at `soc_percent` from delivered energy or an older reading, and takes nothing now: no window
     starts it again until its level is read) > car_ended_done{until} (the car stopped taking the plan's charge by
     itself after it drew, with no level read to show room: no window starts it again before `until`, the local
     midnight, a level read that shows room or a plan for another need; Start charges it now) > charging_after_departure{target, level, until, kwh, requested_kwh}
     (the departure passed short of the plan's need and the car charges on at once, at most until `until`
     (`execution/catch_up.py`): a target's `target` and the car's `level`, or for an energy need `kwh` delivered
     toward it and `requested_kwh`, the others null; under a hybrid headline it takes that headline's place) >
     charging_now (+plan_energy +plan_cost) >
     balancing_paused{retry_at, cause} (+plan_energy +plan_cost; inside an installed period, load balancing
     paused the plan's charge because the house, or a home battery charging from the grid (`cause`), takes the
     whole fuse: it is tried again at `retry_at`, or as soon as there is room when that is null;
     import_target_paused{until, target_kw, house_over} in its place when the site's import target paused it to the next clock
     hour, `until`) >
     held_until_window{time} (+plan_energy +plan_cost +plan_distance, only while the proposal is the
     installed plan it waits for; a charge that started by itself outside the plan was stopped, or a car
     waits for the next window) >
     waiting_for_history > waiting_for_publication > buying_before_publication > auto_planned (+energy +cost +distance) >
     auto_installed > proposal_pending (+energy +cost +distance) > waiting_for_tomorrow > no_plan
   `nothing_to_charge` takes no_plan's place when the plan says there is nothing to charge, and
   waiting_for_vehicle_update takes it when that is because a target's charge delivered what the car's
   last reading needed and the car has not reported its new level yet.
   Nothing matched (a plan that exists but says nothing) leaves `lines` empty: idle.
5. Target facts, right after the headline (never in a blocking block):
     target_reached{soc_percent, basis: reading|estimate, reading_age_s, stopped_at} while the stop
     record is current: from the stop until it no longer describes the present (the controller owns that
     lifetime: a new schedule, any charge started or seen, an unplug, another car, a target raised above
     the stop level, or a level read after the stop below the target ends it; a cancel does not). Tone
     normal. `stopped_at` is when the stop was made (null for a record without one); `reading_age_s` is the
     age of the reading at the stop, kept for older clients, never the age of the stop. Never after a
     headline that says the car charges (solar_charging, solar_charging_one_phase, charging_now, min_soc_charging, topping_off,
     charging_without_prices), nor while the charger draws current: the stop is over then.
     target_unverifiable{reason: no_source|reading_unusable} while a plan with a target is
     enforced and no usable reading exists (no record then); tone notice, the target cannot be
     checked (the window still ends the charge). The record wins if both were ever present.
     soc_unreadable{basis, soc_percent, read_at, integration, problem} follows them while the car's level entity
     reads nothing and the car is not known to be away (tone notice): what the target was planned from, and the
     car integration's own login or start-up problem when a person can fix it. It takes target_unverifiable's
     place for an unusable reading. Never a blocking or settings line: nothing in Settings fixes it.
   HA always enforces a target; "this Home Assistant version won't stop at the target" is the
   app's own capability check, never said here.
   need_limited_by_room{kwh} (a manual need capped at the room left in the battery) and
   charging_to_vehicle_limit{percent} (a Start in effect for a plan that charges to the car's own
   limit, which the car ends itself) follow them; tone normal. Under "Fill" filling_to_limit{kwh} (the need
   is the room, `kwh` now) takes need_limited_by_room's place, and fill_room_unknown{kwh} (no level or no
   battery size, so the stored `kwh` is planned instead; tone notice) says the fallback. battery_size_learned{kwh}
   (tone normal) follows whenever the need was worked out with the battery size learned from charging, since
   nobody states one (`kwh`, whole kWh). Under a solar or hybrid headline a
   top-off is the fact line topping_off{until} after them, and a charger left on after a full car left_on_full. A catch-up after a missed departure that reached its end
   short of the need is the fact line not_reached_after_departure{target, level, kwh, requested_kwh} (params as
   charging_after_departure's) until the car is unplugged, the need reads met or another departure passes.
   `settings_suggested{fields}` (tone normal) follows the notices while first-run defaults
   (area, phases, amps) are unconfirmed; any settings edit clears it.
6. Notices appended after the headline (and after the target fact): departure_shortfall{kwh,
   requested_kwh, soc_percent, departure} (the need cannot be met by the departure, so every slot up to
   it is planned and charged, best effort: about `kwh` of `requested_kwh` kWh, a target's `soc_percent`
   or null for a manual need, by `departure`; not while paused), price_data_stale,
   price_data_degraded (usable rows exist, or degraded/incomplete), unpriced,
   hold_overridden (a person started the charge again after SpotNav held it, and it may go on),
   remaining_need_estimated (a manual need counted without the energy register: its last remainder
   kept, or the charger's recorded charges; not for `kept_recent`, a register that was read and is
   unread for less than half an hour, nor `rebased`, one that reads again),
   held_by_charger (the charger's own scheduler or load balancer holds the charge), car_start_made (the car took no
   current the charger offered and SpotNav started the charge in the car, `execution/car_start.py`; tone normal),
   car_refuses{soc_percent, target, since} (the car still takes none, or its start could not be made: the person starts
   the charge in the car's app; until the car draws or is unplugged; only for a car with a charge switch SpotNav knows),
   start_not_taken (a start went out and the car has not charged since, or a start could not be sent to a charger
   whose status says the charge is finished, `execution/start_not_taken.py`: the person checks the car's own charge
   timer, or unplugs and plugs in again; not beside car_start_made, car_refuses, held_by_charger or charger_disabled),
   charger_circuit_limited{limit_a}
   (while it charges, a limit outside SpotNav's reach caps it below the current SpotNav set: Easee's circuit dynamic
   limit, read only), charger_disabled
   (its own enable switch is off, so it cannot start), charger_own_mode (one per own mode of the charger
   that is on and works against SpotNav, charging or not), site_measurement_problem (the phases that
   make the site's measurement unusable and why; site_meter_unavailable in its place when the meter's
   sensors are unavailable together, as an inverter in standby leaves them, and site_current_negative
   when the meter reports export as a negative current on a site not set to read it signed; the capture
   gives these facts only once the measurement has been lost for a minute, so a meter that drops out for
   seconds shows nothing, except a negative current, at once), duplicate_charger (another entry is the same physical
   charger), fuse_exceeded_lb_off{phase, peak_a, fuse_a} (after the load balancing lines: load balancing is off and the
   meter read above the main fuse for two minutes or more; `site/fuse_exceeded.py`), load_balancing_limited (import_target_held{limit_a, target_kw, hour_kw} in its place, tone normal,
   when the site's import target holds the car, not the fuse), load_balancing_unavailable, then
   import_target_at_risk{departure, missing_kwh, target_kw} (notice: under the target the plan misses its
   departure, and the target may be set aside for it), import_target_released{target_kw, departure} (a charge a
   person set the target aside for, until its departure) and import_target_house_over{target_kw} (the house alone ends the hour above the target, while the
   car charges; a pause says it in its own line), both normal. Tone `notice` if any notice is present; otherwise `normal`. A proposal waiting for a window boundary is the normal line proposal_pending.

0b. While the car's minimum charge level charges it (`min_soc_percent`, its floor), min_soc_charging{percent}
   is the headline in place of the strategy's and the plan's (3 and 4), after the identification line; the plan's
   figures and notices follow. A pause wins: never while one holds.
0c. While a guest car is planned for (`vehicles/guest.py`): guest_planned{kwh, departure} (the guest's amount, and the
   departure it is for, null without one) goes ahead of the headline, after the identification line. Once its amount
   is delivered, guest_done (the charger waits for the guest car to be unplugged) is the headline in place of the
   strategy's and the plan's (3 and 4), and charging_now follows while the charger draws anyway (a Charge-now start);
   a pause wins, as everywhere. Tone normal.
0. While a plug-in's car is being identified (`identification` `waiting` or `asking`, two or more cars at the
   charger), identifying_vehicle or asking_vehicle goes ahead of every other line of a block that is not
   blocking and not starting_up; it is gone once the car is decided. Tone normal, no params.

Rules chosen where the card and the app differ
----------------------------------------------
* Charging inside an installed period is `charging_now{until}`; charging outside any period is
  `charging_now{until: None}` (no end is invented). charging_without_prices still wins.
* Several lines only for facts that hold together (headline + plan figures + notices); a
  headline is never doubled.
* Comparing the app's local plan with HA's is not an HA fact and stays in the app.
* A pause takes the headline (nothing a plan says is true while execution is suspended).
  Load balancing limiting is a notice fact, only in active mode and while charging.
* A finished/empty plan says `nothing_to_charge`, not "no plan".
* `plan_cost` is `amount_minor` (major units x100, rounded).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final

from ..util import aware_iso


TONE_NORMAL: Final = "normal"
TONE_NOTICE: Final = "notice"
TONE_BLOCKING: Final = "blocking"

_RANK: Final = {TONE_NORMAL: 0, TONE_NOTICE: 1, TONE_BLOCKING: 2}

# Planning reasons that are normal life: never a blocking planning_unavailable.
QUIET_PLANNING_REASONS: Final = frozenset(
    {
        "no_prices_yet",
        "price_data_stale",
        "ready",
        "unpriced",
        "publication_pending",
        "waiting_for_history",
        "buying_before_publication",
        "charging_without_prices",
        "already_at_target",
        "waiting_for_vehicle_update",
        "solar_covers_need",
        "shutdown",
        "solar_running",
    }
)

# Every status code, its tone and its param names; a test pins this table.
STATUS_CODES: Final[dict[str, tuple[str, tuple[str, ...]]]] = {
    # `problem` says why when the charge control is gone, disabled or unavailable for half an hour (`control_missing`,
    # `control_disabled`, `control_unavailable`), with its `entity`; both are `None` for any other reason.
    # The first minutes after start: what is not yet known is not answered with a fallback. Alone.
    "starting_up": (TONE_NORMAL, ()),
    # A plug-in's car is being identified: SpotNav looks at what the cars report (`waiting`), or the question
    # "which car is plugged in?" is open (`asking`). Ahead of the other lines until the car is decided.
    "identifying_vehicle": (TONE_NORMAL, ()),
    "asking_vehicle": (TONE_NORMAL, ()),
    # A guest car is planned for: its amount (`kwh`) by the departure (`departure`, null without one). Once that is
    # delivered the charger waits for the guest to be unplugged (`guest_done`).
    "guest_planned": (TONE_NORMAL, ("kwh", "departure")),
    "guest_done": (TONE_NORMAL, ()),
    "charger_unavailable": (TONE_BLOCKING, ("problem", "entity")),
    # Under a person's Stop the charger kept charging after the stops SpotNav sent; no more are sent.
    "charger_ignores_stop": (TONE_BLOCKING, ()),
    "price_data_invalid": (TONE_BLOCKING, ("reason",)),
    "price_data_unavailable": (TONE_BLOCKING, ("reason",)),
    # Informational, not red: a new charger that still needs a price area is being set up, not broken.
    "settings_incomplete": (TONE_NOTICE, ("reason", "missing")),
    "solar_unavailable": (TONE_BLOCKING, ()),
    "target_soc_unknown": (TONE_BLOCKING, ("missing",)),
    "price_horizon_missing": (TONE_BLOCKING, ()),
    "planning_unavailable": (TONE_BLOCKING, ("reason",)),
    "planning_error": (TONE_BLOCKING, ("reason",)),
    "paused": (TONE_NORMAL, ("until", "choice", "action", "ends")),
    # Under a person's Stop nothing can see the unplug that would end it: only Start or Resume does.
    "stop_unplug_unseen": (TONE_NORMAL, ()),
    # Under a person's Stop the charger rests in its own solar mode in place of a stop (a zappi that has learnt to
    # rest, `ChargingController.resting`): its own charging session stays open, and it may still charge on surplus.
    "stop_rests": (TONE_NORMAL, ()),
    # The car's known state of charge is below its minimum charge level (`percent`): SpotNav charges at once.
    "min_soc_charging": (TONE_NORMAL, ("percent",)),
    "charging_now": (TONE_NORMAL, ("until",)),
    # Inside an installed period load balancing paused the plan's charge: the house, or a home battery charging from
    # the grid (`cause`, as `load_balancing_limited`'s), takes the whole fuse. It is tried again at `retry_at` (a
    # battery probe's or a resume's back-off end), or as soon as there is room when that is null.
    "balancing_paused": (TONE_NORMAL, ("retry_at", "cause")),
    # In its place where the site's import target paused the plan's charge (`site/import_target.py`): the hour could
    # no longer end under `target_kw` (kW, an hourly mean) with the car at its minimum, so it waits for the next clock
    # hour, `until`. `house_over`: the house alone ends the hour above the target (said in place of "so the hour stays
    # under it", which it does not).
    # `releasable`, `release_until` and `release_peak_kw`, here and on the held and at-risk lines: the target may be set
    # aside for this charge (`spotnav/release_import_target`), until `release_until` (the plan's departure; `null`:
    # until the car is unplugged), and the hour's import may then reach `release_peak_kw` (kW, an estimate; `null`
    # when not known), for a client's confirmation.
    "import_target_paused": (
        TONE_NORMAL,
        ("until", "target_kw", "house_over", "set_kw", "releasable", "release_until", "release_peak_kw"),
    ),
    # The plan's last window ended with the car still drawing on a charge to its own limit: it goes on
    # until the car stops by itself, at most until `until` (an hour past the window, never past the
    # departure).
    "topping_off": (TONE_NORMAL, ("until",)),
    # The car ended a charge to its own limit by itself (it is full): the charger is left on rather than stopped, so
    # the car draws from the grid for its own needs (preconditioning, cell balancing), until it is unplugged, a person
    # stops it or the next plan's window takes it over (`execution/left_on.py`).
    "left_on_full": (TONE_NORMAL, ()),
    # The departure passed short of the plan's need and the car charges on at once, whatever the price, at most until
    # `until` (`execution/catch_up.py`): a target's `target` and the car's `level` (percent), or for an energy need
    # the energy delivered toward it (`kwh`) and the need (`requested_kwh`), the others null.
    "charging_after_departure": (TONE_NORMAL, ("target", "level", "until", "kwh", "requested_kwh")),
    # That charge reached its end with the need still not met, at `level` of `target` (or `kwh` of `requested_kwh`):
    # said until the car is unplugged. No notification.
    "not_reached_after_departure": (TONE_NORMAL, ("target", "level", "kwh", "requested_kwh")),
    "charging_without_prices": (TONE_NOTICE, ()),
    # `publication_at`: when the area's prices are due (its own time plus the margin); `None` once past.
    "waiting_for_publication": (TONE_NORMAL, ("publication_at",)),
    # A dated departure leaves the unpublished hours for later because the same weekday-hours were
    # `percent` % cheaper over the last `weeks` weeks; `weekday` is ISO 1 (Monday) .. 7 (Sunday).
    "waiting_for_history": (TONE_NORMAL, ("weekday", "percent", "weeks")),
    "buying_before_publication": (TONE_NORMAL, ("kwh",)),
    "auto_planned": (TONE_NORMAL, ("start",)),
    "auto_installed": (TONE_NORMAL, ("start",)),
    # `installs_at` is the end of the Auto window charging now, the boundary a newer proposal waits
    # for, with `waits_for: "window_end"`; both are null when it waits for nothing of the kind.
    "proposal_pending": (TONE_NORMAL, ("installs_at", "waits_for")),
    "waiting_for_tomorrow": (TONE_NORMAL, ()),
    "no_plan": (TONE_NORMAL, ()),
    "nothing_to_charge": (TONE_NORMAL, ()),
    # A target's charge delivered, by measurement, what the car's last reading needed, and the car has not
    # reported since: nothing is planned until it does (or is unplugged, or a departure needs the time).
    "waiting_for_vehicle_update": (TONE_NORMAL, ()),
    # The car ended the plan's charge by itself short of the target at `soc_percent` (null when no level was
    # known), `estimated` from delivered energy or a reading older than the end, and no window starts it again
    # until its level is read: a reading below the target charges it again, one at the target ends the plan.
    "car_ended_waiting": (TONE_NORMAL, ("soc_percent", "estimated")),
    # The car stopped taking the plan's charge by itself after it drew, and no level read shows room: no window starts
    # it again before `until` (the local midnight after the end), a level read that shows room, or a plan for another
    # need or departure. A person's Start charges it now; clients say so.
    "car_ended_done": (TONE_NORMAL, ("until",)),
    "plan_energy": (TONE_NORMAL, ("kwh",)),
    "plan_cost": (TONE_NORMAL, ("amount_minor", "currency")),
    # What the plan saves against charging the same energy now at full power (`amount_minor`, the minor unit,
    # in `currency`): beside plan_cost while nothing of the plan has started, and only from a 5 % difference.
    "plan_saving": (TONE_NORMAL, ("amount_minor", "currency")),
    "plan_distance": (TONE_NORMAL, ("mil",)),
    "solar_charging": (TONE_NORMAL, ("requested_a",)),
    # A solar charge the sun switched to one phase (`execution/phase_switching.py`), in place of solar_charging:
    # clients word the phase count and the power on one phase from `requested_a`.
    "solar_charging_one_phase": (TONE_NORMAL, ("requested_a",)),
    "solar_arming": (TONE_NORMAL, ()),
    "solar_disarming": (TONE_NORMAL, ()),
    "solar_no_reading_stopped": (TONE_NORMAL, ()),
    "solar_no_reading_waiting": (TONE_NORMAL, ()),
    "solar_waiting_for_sun": (TONE_NORMAL, ()),
    # The sun is handed to the charger's own solar regulation (`SolarConfig.own_regulation`), in place of
    # solar_charging: the charger follows the surplus by itself, charging or waiting for it.
    "solar_own_regulation": (TONE_NORMAL, ()),
    # That mode was selected more than once and the charger still reads another: it does not take it, as a charger
    # that wants a PIN or a charge card before each session of its own. SpotNav asks again, less and less often.
    "solar_own_regulation_refused": (TONE_NOTICE, ()),
    # The charger says no car is plugged in (`SolarController.car_absent`), in place of solar_waiting_for_sun:
    # with the surplus this moment enough to start a charge (`start_a`), solar_no_car_surplus (worded with
    # the surplus in `surplus_kw`, null when not known), else solar_no_car.
    "solar_no_car": (TONE_NORMAL, ()),
    "solar_no_car_surplus": (TONE_NORMAL, ("surplus_kw",)),
    # The car ended the charge by itself at its own limit: the sun starts nothing until it is plugged in
    # again (or its state of charge falls, or its limit or the target rises).
    "solar_vehicle_full": (TONE_NORMAL, ()),
    # The car ended the charge by itself short of its limit: the sun tries again at `time`.
    "solar_car_stopped": (TONE_NORMAL, ("time",)),
    # Solar has no basis because a direct site's total grid power is not set (`entity` null) or its
    # `entity` has no fresh reading; in place of solar_no_reading_waiting/_stopped.
    "solar_no_grid_power": (TONE_NOTICE, ("entity", "entity_name")),
    # Solar has no basis because the configured battery power `entity` has no fresh reading.
    "solar_battery_unreadable": (TONE_NOTICE, ("entity", "entity_name")),
    # The charger's own measured current is not set (`entity` null) or its `entity` does not read: solar
    # runs blind, starting only at the minimum current. A fact beside the solar headline. The unreadable
    # case is shown only while the charge is on or a start is pending: a charger that is not charging
    # (an OCPP connector Available/Preparing/Finishing/Suspended) reports no current by nature.
    # `entity_name` is the entity's friendly name (the id when it has none), `null` with `entity`. Not set, and
    # the charger's own integration has the sensors for it: `integration` and `sensors` name them ("Peblar",
    # "Current phase 1–3"), else both `null`.
    "solar_charger_current_missing": (TONE_NOTICE, ("entity", "entity_name", "integration", "sensors")),
    # The site's measurement is unusable on `phases` (L1/L2/L3), and solar runs on the total grid power
    # only. A fact beside the solar headline.
    "solar_site_incomplete": (TONE_NORMAL, ("phases",)),
    "solar_unknown": (TONE_NORMAL, ()),
    # The sun the site's forecast promises the car (`kwh`, as hybrid trusts a forecast) between `start` and `end`:
    # the rest of today, else tomorrow. Beside the solar headline, only where a forecast source is set.
    "solar_forecast": (TONE_NORMAL, ("kwh", "start", "end")),
    # `sun_start`/`sun_end`: when the credited sun is expected (null without a credit).
    "hybrid_grid": (TONE_NORMAL, ("grid_kwh", "credit_kwh", "window_start", "window_end", "sun_start", "sun_end")),
    "hybrid_no_forecast": (TONE_NORMAL, ()),
    "hybrid_no_price_data": (TONE_NORMAL, ()),
    "hybrid_satisfied": (TONE_NORMAL, ()),
    # The target is reached and the sun fills on up to the car's own limit (`percent`), never from the grid.
    "sun_past_target": (TONE_NORMAL, ("percent",)),
    "hybrid_unknown": (TONE_NORMAL, ()),
    "settings_suggested": (TONE_NORMAL, ("fields",)),
    "target_reached": (TONE_NORMAL, ("soc_percent", "basis", "reading_age_s", "stopped_at")),
    "target_unverifiable": (TONE_NOTICE, ("reason",)),
    # The car's level entity reads nothing now and the car is not known to be away: a target is planned from
    # `basis` (`estimate`: the last reading carried by the energy delivered since; `last_known`: the last reading,
    # made at `read_at`; `full_charge`: from empty to the target; null when no plan was made from it), `soc_percent`
    # the level it planned from (null for `full_charge` and with no basis). `problem` is `reauth` when the car's
    # integration (`integration`, its own name, never an entry's title) waits for a new login, `setup_error` when it failed to start
    # (both something a person can fix in Devices & services), else null with `integration`.
    "soc_unreadable": (TONE_NOTICE, ("basis", "soc_percent", "read_at", "integration", "problem")),
    "price_data_stale": (TONE_NOTICE, ("reason",)),
    "price_data_degraded": (TONE_NOTICE, ("reason",)),
    "unpriced": (TONE_NOTICE, ()),
    # `cause` names why where it is known: `battery_shares_fuse` (a home battery charging from the grid
    # shares the main fuse with the car) or `house_consumption`; `None` when it is not known.
    "load_balancing_limited": (TONE_NOTICE, ("limit_a", "phase", "cause")),
    # In its place where the site's import target, not the fuse, holds the car: to `limit_a` so the hour stays under
    # `target_kw`; `hour_kw` is the hour's mean import so far (kW).
    # `set_kw`, here and on the paused and at-risk lines: the import target as set; below `target_kw` where the
    # month's free level (a demand charge's peak already paid for) lifts it this hour.
    "import_target_held": (
        TONE_NORMAL,
        ("limit_a", "target_kw", "hour_kw", "set_kw", "releasable", "release_until", "release_peak_kw"),
    ),
    # The house alone, with no charger, ends this hour above the import target (`target_kw`), while the car charges
    # (a charge the target paused says it in its own line): SpotNav holds back nothing more than its chargers, and does
    # not claim the hour stays under it.
    "import_target_house_over": (TONE_NORMAL, ("target_kw", "set_kw")),
    # The import target (`target_kw`) is set aside for this charge until its departure (`departure`, an instant): by a
    # person, or by the plan's own choice (`automatic`, `if_not_ready` `release`) while holding would miss it.
    # `departure` is `null` for a set-aside with no departure ahead (a person's Start): until the car is unplugged.
    "import_target_released": (TONE_NORMAL, ("target_kw", "departure", "automatic")),
    # Under the import target (`target_kw`) the plan misses its departure (`departure`, an instant) by `missing_kwh`.
    # `releasable` (the plan's `if_not_ready` `ask`): a person may set the target aside for this charge until then
    # (`spotnav/release_import_target`); else (`hold`) it is only said.
    "import_target_at_risk": (
        TONE_NOTICE,
        ("departure", "missing_kwh", "target_kw", "releasable", "set_kw", "release_until", "release_peak_kw"),
    ),
    "load_balancing_unavailable": (TONE_NOTICE, ()),
    # Load balancing is off and the site's meter read `peak_a` on `phase`, above the main fuse as set (`fuse_a`), for
    # two minutes or more (`site/fuse_exceeded.py`): turn load balancing on, or check the fuse's setting. Clears itself.
    "fuse_exceeded_lb_off": (TONE_NOTICE, ("phase", "peak_a", "fuse_a")),
    # The charger's own scheduler, smart start or load balancer holds the charge (Easee): nothing is
    # wrong, and nothing SpotNav sends releases it.
    "held_by_charger": (TONE_NOTICE, ()),
    # The car took no current the charger offered, and SpotNav started the charge in the car (its charge switch,
    # `execution/car_start.py`): said while the car has not taken it yet.
    "car_start_made": (TONE_NORMAL, ()),
    # The car takes no current the charger offers at `soc_percent` though its target (capped by the car's own limit)
    # is `target`, and SpotNav could not start the charge in the car (or it did not help): the person starts it in the
    # car's app. Said until the car draws or is unplugged; told once per plug-in as `plan_stopped` (`car_refuses`).
    # `since`: when it was told, kept across a restart (an app tells it once by it); null when not known.
    "car_refuses": (TONE_NOTICE, ("soc_percent", "target", "since")),
    # A start SpotNav sent was not taken: the charger has not charged since (`NOT_TAKEN_AFTER_S`), or the start could
    # not be sent while the charger's status said the charge was finished (a Zaptec takes its switch away then). The
    # person checks the car's own charge timer, or unplugs and plugs in again (`execution/start_not_taken.py`). Said
    # until the car charges, is unplugged, or a stop or another start goes out.
    "start_not_taken": (TONE_NOTICE, ()),
    # The charger draws under a limit outside SpotNav's reach, below the current SpotNav set: Easee's circuit
    # dynamic limit (`limit_a`), shared by the circuit's chargers and set by Easee's Equalizer, its app or an
    # automation. SpotNav reads it and never writes it.
    "charger_circuit_limited": (TONE_NOTICE, ("limit_a",)),
    # The charger's own enable switch is off (Easee's `is_enabled`): it cannot start, whatever is sent.
    # `entity` is that switch, which an administrator may turn on from the card (`spotnav/fix_own_mode`);
    # `entity_name` its name as Home Assistant shows it (the id when it has none), `null` with `entity`.
    "charger_disabled": (TONE_NOTICE, ("entity", "entity_name")),
    # One of the charger's own modes is on and works against SpotNav (Peblar's smart charging other than
    # Default): `entity` reads `state`, `label` names the mode in the profile's words. `value` is the one
    # value that ends it (a select's option as the entity offers it, or `off`), which an administrator may
    # write from the card (`spotnav/fix_own_mode`); `null` where no single safe value can be told. In Home
    # Assistant's words, in its configured language, for a client without its frontend (the app): `entity_name`
    # the entity's name (the id when it has none), `state_name` and `value_name` the display names of `state` and
    # `value` (the raw value where the integration names none; `value_name` is `null` with `value`).
    "charger_own_mode": (
        TONE_NOTICE,
        ("entity", "label", "state", "value", "entity_name", "state_name", "value_name"),
    ),
    # A charge that started by itself outside every planned window was stopped (or a car waits): it
    # starts at `time`, the next window's start.
    "held_until_window": (TONE_NORMAL, ("time",)),
    # A person started the charge again after that stop: the plan is overridden and it may go on.
    "hold_overridden": (TONE_NOTICE, ()),
    # A person stopped the charge: the sun (solar, hybrid's sun) does not start it again until the car is
    # plugged in again, a person starts it, or a plan window begins. `ends` is `replug` for a charger
    # that says when a car is plugged in, else `start` (only a Start or a plan window ends it).
    # A manual need capped at the room left in the battery: `kwh` is that room (the car is almost full).
    "need_limited_by_room": (TONE_NORMAL, ("kwh",)),
    # "Fill": the need is the room left in the battery, `kwh` now, and the car ends the charge when full.
    "filling_to_limit": (TONE_NORMAL, ("kwh",)),
    # "Fill" without a level or a battery size: the stored amount, `kwh`, is planned instead.
    "fill_room_unknown": (TONE_NOTICE, ("kwh",)),
    # No battery size is stated (setting, the car's integration or its profile): the need was worked out with the
    # one learned from charging, about `kwh` (whole kWh).
    "battery_size_learned": (TONE_NORMAL, ("kwh",)),
    # A charge to the car's own limit (`percent`, 100 when it states none): the car ends it, not SpotNav.
    "charging_to_vehicle_limit": (TONE_NORMAL, ("percent",)),
    # A manual need counted without the energy register: `kwh` remains, `basis` says how it was told:
    # `kept` (the register cannot be read; its last remainder is kept) or `sessions` (no register; the
    # charger's recorded charges since the plug-in or the last departure).
    "remaining_need_estimated": (TONE_NOTICE, ("kwh", "basis")),
    # The site's measurement is unusable: `no_value_phases` (L1/L2/L3) read nothing usable, from
    # `no_value_entities`; `stale_phases` are older than `max_age_s`.
    "site_measurement_problem": (
        TONE_NOTICE,
        ("no_value_phases", "no_value_entities", "stale_phases", "max_age_s"),
    ),
    # In place of site_measurement_problem when the meter's sensors (`entities`) are unavailable together:
    # `cause` is `inverter_standby` for a known inverter integration's sensors (it may be in standby, as at
    # night), else `meter_unavailable` (every phase at once).
    # `entity_names` is the friendly names parallel to `entities` (an id when it has no name).
    "site_meter_unavailable": (TONE_NOTICE, ("entities", "cause", "entity_names")),
    # In place of site_measurement_problem when the meter reports a negative current on `phases` while the
    # site is not set to read a signed current: it reports export as negative, and "Grid current is
    # signed" is the fix.
    "site_current_negative": (TONE_NOTICE, ("phases",)),
    # Another SpotNav charger entry, titled `other`, is the same physical charger as this one.
    "duplicate_charger": (TONE_NOTICE, ("other",)),
    # The need cannot be met by the departure: every slot up to it is planned and charged (best effort).
    # About `kwh` of the `requested_kwh` the plan was asked for, which a target reads as `soc_percent`
    # (null for a manual need; clients show it as a whole percent rounded down), by `departure` (an instant).
    "departure_shortfall": (TONE_NOTICE, ("kwh", "requested_kwh", "soc_percent", "departure")),
}

STATUS_TONES: Final = (TONE_NORMAL, TONE_NOTICE, TONE_BLOCKING)


@dataclass(frozen=True, slots=True)
class PlanningFacts:
    state: str
    reason: str
    missing: tuple[str, ...] = ()
    publication_at: datetime | None = None
    must_buy_now_kwh: float | None = None
    #: `waiting_for_history` only: the weekday (ISO 1..7), whole percent and weeks of history behind the wait.
    history_weekday: int | None = None
    history_percent: int | None = None
    history_weeks: int | None = None
    #: `manual_kwh` only: how the remaining need was counted (`kept`, `sessions`, `register`,
    #: `requested`) and the need that remains, in kWh.
    energy_basis: str | None = None
    remaining_kwh: float | None = None
    #: `manual_kwh` only: the battery's room in kWh when the need was capped at it, else `None`.
    room_kwh: float | None = None
    #: `manual_kwh` under "Fill" only: `battery` (the need is the room) or `unknown_room` (the stored amount).
    fill: str | None = None
    #: The battery size learned from charging that the need was worked out with, since nobody states one.
    learned_capacity_kwh: float | None = None
    #: The departure the plan is for, and a target plan short of it: the state of charge it reaches.
    departure_at: datetime | None = None
    expected_soc_percent: float | None = None
    #: A target planned while the car's level cannot be read: `estimate`, `last_known` or `full_charge`, the level it
    #: planned from and when that level was read (`AutoSnapshot.soc_basis`).
    soc_basis: str | None = None
    soc_basis_percent: float | None = None
    soc_basis_read_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ProposalFacts:
    periods: tuple[tuple[datetime, datetime], ...]
    identity: str | None = None
    planned_kwh: float | None = None
    requested_kwh: float | None = None
    #: Major units, as the planner states it; the composer converts to the minor unit.
    cost: float | None = None
    currency: str | None = None
    distance_mil: float | None = None
    unpriced: bool | None = None
    #: The need cannot be met by the departure; the plan is every slot up to it (best effort).
    short_of_deadline: bool = False
    #: The same energy charged from now at full power, in the major unit (`PlanResult.now_cost`).
    now_cost: float | None = None
    #: When a plan that stops at its need is expected to have delivered it (`PlanResult.need_met_at`), else `None`.
    need_met_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SolarFacts:
    state: str
    reason: str | None = None
    requested_a: float | None = None
    #: Why solar has no basis (`grid_power_not_set`, `grid_power_unreadable`, `battery_unreadable`) and
    #: the entity concerned (`execution/solar_execution.py`'s `SolarBasis`).
    basis_problem: str | None = None
    basis_entity: str | None = None
    #: `not_set` or `unreadable` while the charger's own current is unknown, and its entity.
    charger_current: str | None = None
    charger_current_entity: str | None = None
    #: Friendly names of `basis_entity` and `charger_current_entity` (`None`: unnamed, the id shows).
    basis_entity_name: str | None = None
    charger_current_entity_name: str | None = None
    #: The charger's own current sensors `(integration, sensors)` while its current is not set, when known.
    own_sensors: tuple[str, str] | None = None
    #: The phases of an unusable site measurement solar runs without.
    site_incomplete_phases: tuple[str, ...] = ()
    #: When a car that stopped charging by itself (`car_stopped`) is tried again.
    retry_at: datetime | None = None
    #: The surplus the controller reckons for this charger, and the start minimum a charge starts at
    #: (`SolarController`'s `available_a`/`available_w`, `SolarConfig.start_a`); `None` when not known.
    available_a: float | None = None
    available_w: float | None = None
    start_a: float | None = None
    #: The sun switched the charge to one phase (`ChargingController.switched_phases == 1`).
    one_phase: bool = False
    #: What the site's forecast promises the car, and when (`api/dashboard.py:solar_forecast_window`).
    forecast_kwh: float | None = None
    forecast_start: datetime | None = None
    forecast_end: datetime | None = None


@dataclass(frozen=True, slots=True)
class HybridFacts:
    reason: str | None = None
    grid_kwh: float | None = None
    credit_kwh: float | None = None
    forecast_configured: bool = False
    #: When the credited sun is expected (`HybridResult.sun_start`/`sun_end`).
    sun_start: datetime | None = None
    sun_end: datetime | None = None


@dataclass(frozen=True, slots=True)
class OwnModeFacts:
    """One of the charger's own modes that is on (`charger_entities.FixableConflict`)."""

    entity: str
    label: str
    state: str
    value: str | None = None
    #: Home Assistant's words for the entity, its state and the value (`charger_own_mode`'s line).
    entity_name: str | None = None
    state_name: str | None = None
    value_name: str | None = None


@dataclass(frozen=True, slots=True)
class SocFacts:
    missing: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SocUnreadableFacts:
    """The car's level entity reads nothing now, the car is not known to be away, and it has been so long enough to
    say (or its integration needs a person at once): `integration` is the car integration's own name (never an entry's
    title, which can hold an e-mail address) and `problem`
    `reauth` or `setup_error` while that entry needs a person, else both `None`."""

    integration: str | None = None
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class TargetFacts:
    #: The current stop record (a charge that ended because its target was reached).
    stop_soc_percent: float | None = None
    stop_basis: str | None = None
    stop_reading_age_s: float | None = None
    #: With no record: why a plan's target cannot be checked right now (`no_source` or
    #: `reading_unusable`), else `None`.
    unverifiable_reason: str | None = None
    #: When the recorded stop was made.
    stopped_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class LoadBalancingFacts:
    state: str
    active_control_enabled: bool
    proposed_current_a: float | None = None
    limiting_phase: str | None = None
    #: Why load balancing holds the car below its plan, where known (see `load_balancing_limited`).
    cause: str | None = None
    #: Whether load balancing can set the charger's current; nothing limits one it can only pause.
    current_settable: bool = True


@dataclass(frozen=True, slots=True)
class FuseExceededFacts:
    """The main fuse exceeded with load balancing off (`site/fuse_exceeded.py`): the phase, its peak and the fuse."""

    phase: str
    peak_a: float
    fuse_a: float


@dataclass(frozen=True, slots=True)
class ImportTargetFacts:
    """What the site's import target does to this charger now (`SiteCapacityController.import_target_status`)."""

    target_kw: float
    hour_kw: float
    #: The import target as set (below `target_kw` where the month's free level lifts it), `None`: the same.
    set_kw: float | None = None
    #: The next hour's start while the target paused the charge, else `None`.
    paused_until: datetime | None = None
    #: The departure a person set the target aside until, else `None`.
    released_for: datetime | None = None
    house_over: bool = False
    #: The departure the target makes the plan miss, and by how much (kWh), else `None`.
    at_risk_departure: datetime | None = None
    missing_kwh: float | None = None
    #: The plan asks (`if_not_ready` `ask`): the target may be set aside from the status.
    releasable: bool = True
    #: The plan's own choice set it aside, not a person.
    released_automatically: bool = False
    #: Set aside with no departure ahead: until the car is unplugged (`released_for` is then `None`).
    released_until_unplug: bool = False
    #: What a release would mean (`ImportTargetStatus.release_until`, `release_peak_kw`).
    release_until: datetime | None = None
    release_peak_kw: float | None = None


@dataclass(frozen=True, slots=True)
class SiteMeasurementFacts:
    """Why the site's measurement is unusable: the phases with no usable value (and the entities they
    are read from) and the phases whose value is older than `max_age_s`."""

    no_value_phases: tuple[str, ...] = ()
    no_value_entities: tuple[str, ...] = ()
    stale_phases: tuple[str, ...] = ()
    max_age_s: float | None = None
    #: The meter's sensors that are unavailable together (`site/measurement_problem.py`), and whether
    #: they are a known inverter integration's.
    unavailable_entities: tuple[str, ...] = ()
    #: Friendly names parallel to `unavailable_entities` (`None`: unnamed, the id shows).
    unavailable_entity_names: tuple[str | None, ...] = ()
    inverter: bool = False
    #: The phases that read a negative current on a site not set to read a signed one.
    negative_phases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CatchUpFacts:
    """The catch-up after a missed departure (`execution/catch_up.py`): its end, a target's target and the car's
    level (percent), or an energy need's delivered and requested energy (kWh), and whether it ended short."""

    until: datetime
    target: float | None = None
    level: float | None = None
    kwh: float | None = None
    requested_kwh: float | None = None
    ended_short: bool = False


@dataclass(frozen=True, slots=True)
class StatusFacts:
    now: datetime
    charger_available: bool = True
    charger_problem: str | None = None
    charger_problem_entity: str | None = None
    #: A settings record exists (Auto is configured for this charger).
    has_settings: bool = False
    #: Settings filled in by first-run defaults (`area`, `phases`, `amps`) that no edit has confirmed.
    suggested: tuple[str, ...] = ()
    strategy: str | None = None
    departure_enabled: bool = False
    planning: PlanningFacts | None = None
    price_state: str | None = None
    price_reason: str | None = None
    usable_price_rows: int = 0
    waiting_for_tomorrow: bool | None = None
    prices_unpriced: bool | None = None
    charging: bool = False
    #: The charger itself reports that its own scheduler or load balancer holds the charge.
    held_by_charger: bool = False
    #: A limit outside SpotNav's reach that caps the charger below what SpotNav set (A), `None` when none does.
    circuit_limit_a: float | None = None
    #: The charger's own enable switch is off, so it cannot start; that switch, where it is known.
    charger_disabled: bool = False
    charger_disabled_entity: str | None = None
    charger_disabled_entity_name: str | None = None
    #: The charger's own modes that are on and work against SpotNav.
    own_modes: tuple[OwnModeFacts, ...] = ()
    #: Under a person's Stop the charger kept charging after the stops SpotNav sent; no more are sent.
    ignores_person_stop: bool = False
    #: The next window's start while a charge is held back for it (`ChargingController.hold_until`).
    hold_until: datetime | None = None
    #: A person started the charge again after the hold and it is allowed to continue.
    hold_overridden: bool = False
    #: The car refusing the offered current (`ChargingController.car_start_status`): `started` (SpotNav started the
    #: charge in the car) or `refuses` (the person is told), the level and the target it was told with; else `None`.
    car_start_state: str | None = None
    car_start_soc_percent: float | None = None
    car_start_target: float | None = None
    car_start_since: datetime | None = None
    #: A start that was not taken (`ChargingController.start_not_taken_since`).
    start_not_taken: bool = False
    #: Whether the charger says when a car is plugged in, so an unplug ends a person's manual pause.
    reports_plug_in: bool = True
    #: Under a person's Stop nothing can see the unplug (`ChargingController.stop_unplug_unseen`).
    stop_unplug_unseen: bool = False
    #: The charger rests in its own solar mode in place of a stop (`ChargingController.resting`).
    resting: bool = False
    #: A Start is in effect for a plan that charges to the car's own limit: that limit (100 when the car
    #: states none), else `None`.
    vehicle_limit_percent: float | None = None
    #: While the car finishes a charge to its own limit past the plan's last window, the latest that
    #: top-off may run to, else `None`.
    top_off_until: datetime | None = None
    #: The charger is left on after a charge to the car's own limit that the car ended by itself
    #: (`execution/left_on.py`): until the unplug, a person's Stop or the next plan's window.
    left_on: bool = False
    paused: bool = False
    pause_until: datetime | None = None
    pause_choice: str | None = None
    #: A manual pause's Start or Stop, and which plug-in it belongs to (`PauseIntent.action`, `.scope`).
    pause_action: str | None = None
    pause_scope: str | None = None
    installed_periods: tuple[tuple[datetime, datetime], ...] = ()
    proposal: ProposalFacts | None = None
    relation_applied: bool | None = None
    pending_identity: str | None = None
    solar: SolarFacts | None = None
    hybrid: HybridFacts | None = None
    soc: SocFacts | None = None
    #: The charger advertises load balancing, and its site summary.
    load_balancing_capable: bool = False
    load_balancing: LoadBalancingFacts | None = None
    #: The site's import target, while it is set and measured this hour.
    import_target: ImportTargetFacts | None = None
    #: The site's main fuse exceeded for a while with load balancing off, else `None`.
    fuse_exceeded: FuseExceededFacts | None = None
    target: TargetFacts | None = None
    #: The site's measurement problem, `None` while it is healthy or there is no site.
    site_measurement: SiteMeasurementFacts | None = None
    #: Titles of the other charger entries that are this same physical charger.
    duplicate_chargers: tuple[str, ...] = ()
    #: Right after the integration loaded and a source is still awaited (`startup.py`).
    starting_up: bool = False
    #: The identification block's `state` (`waiting`, `asking`, `decided`), `None` without one.
    identification: str | None = None
    #: The car's minimum charge level while its own charge runs (`min_soc_floor.py`), else `None`.
    min_soc_percent: float | None = None
    #: A guest car's amount while one is planned for (`vehicles/guest.py`), else `None`; and whether it is delivered
    #: (the core holds the charger until the unplug).
    guest_kwh: float | None = None
    guest_done: bool = False
    #: The car's own limit while its target is reached and the sun fills on up to it (Solar, Hybrid), else `None`.
    sun_fill_limit_percent: float | None = None
    #: The car ended the plan's charge short of the target and the plan waits for its level
    #: (`ChargingController.car_ended_wait`): the level it ended at (`None`: not known) and whether that was an
    #: estimate. `car_ended_waiting` says whether it waits at all.
    car_ended_waiting: bool = False
    car_ended_soc_percent: float | None = None
    car_ended_estimated: bool = False
    #: The car stopped taking the plan's charge by itself and the plan is done for the plug-in
    #: (`ChargingController.car_ended_done`): when windows charge it again at the latest, else `None`.
    car_ended_done_until: datetime | None = None
    #: Load balancing holds the charge back (`ChargingController.paused_by_balancing`): when it is tried again
    #: (`None`: as soon as there is room) and why there is no room (`SiteCapacityController.balancing_pause`).
    balancing_paused: bool = False
    balancing_retry_at: datetime | None = None
    balancing_cause: str | None = None
    #: A charge session is open (the charger was seen charging in it): a plan's saving against charging now is
    #: then not said.
    charge_started: bool = False
    #: The catch-up after a missed departure, while it runs or after it ended short of the need, else `None`.
    catch_up: CatchUpFacts | None = None
    #: The car's level cannot be read now and it is worth saying (`soc_unreadable`), else `None`.
    soc_unreadable: SocUnreadableFacts | None = None


def _line(code: str, **params: Any) -> dict[str, Any]:
    names = STATUS_CODES[code][1]
    assert set(params) <= set(names), (code, params)
    return {"code": code, "params": {name: params.get(name) for name in names}}


def _tone_of(line: dict[str, Any]) -> str:
    return STATUS_CODES[line["code"]][0]


def status_tone(lines: list[Any]) -> str:
    """The tone of a block of composed lines: its strongest line's, `normal` for none. A line whose code is not
    composed here (none is) counts as normal."""
    tone = TONE_NORMAL
    for line in lines:
        code = line.get("code") if isinstance(line, dict) else None
        found = STATUS_CODES.get(code, (TONE_NORMAL,))[0] if isinstance(code, str) else TONE_NORMAL
        if _RANK[found] > _RANK[tone]:
            tone = found
    return tone


def _fuse_exceeded_lines(facts: StatusFacts) -> list[dict[str, Any]]:
    """The main fuse exceeded with load balancing off (`site/fuse_exceeded.py`): a safety notice, said whatever
    else the status says (also beside a blocking line, such as settings not yet filled in)."""
    fuse, site = facts.fuse_exceeded, facts.load_balancing
    if fuse is None or site is None or site.active_control_enabled:
        return []
    return [_line("fuse_exceeded_lb_off", phase=fuse.phase, peak_a=fuse.peak_a, fuse_a=fuse.fuse_a)]


def _blocking_lines(facts: StatusFacts) -> list[dict[str, Any]]:
    """The card's `issuesFor` blocking branches, in its order."""
    lines: list[dict[str, Any]] = []
    planning = facts.planning
    if not facts.charger_available:
        lines.append(
            _line(
                "charger_unavailable",
                problem=facts.charger_problem,
                entity=facts.charger_problem_entity,
            )
        )
    if facts.ignores_person_stop:
        lines.append(_line("charger_ignores_stop"))
    if facts.has_settings:
        if facts.price_state == "invalid":
            lines.append(_line("price_data_invalid", reason=facts.price_reason))
        elif facts.price_state == "unavailable" and facts.usable_price_rows == 0:
            lines.append(_line("price_data_unavailable", reason=facts.price_reason))
    if planning is None:
        return lines
    if planning.state == "incomplete_settings":
        lines.append(
            _line(
                "settings_incomplete",
                reason=planning.reason,
                missing=[name for name in planning.missing if name],
            )
        )
    elif planning.state == "planning_unavailable":
        reason = planning.reason
        if facts.strategy == "solar" and reason == "solar_running":
            pass
        elif facts.strategy == "solar" and reason == "solar_execution_unavailable":
            lines.append(_line("solar_unavailable"))
        elif _normal_horizon_gap(facts):
            pass
        elif reason in QUIET_PLANNING_REASONS:
            pass
        elif reason in ("target_soc_unknown", "target_capacity_unknown"):
            lines.append(_line("target_soc_unknown", missing=_soc_missing(facts, reason)))
        elif reason == "insufficient_price_horizon":
            lines.append(_line("price_horizon_missing"))
        else:
            lines.append(_line("planning_unavailable", reason=reason))
    elif planning.state == "error":
        lines.append(_line("planning_error", reason=planning.reason))
    return lines


def _soc_missing(facts: StatusFacts, reason: str) -> list[str]:
    if facts.soc is not None:
        named = [name for name in facts.soc.missing if name in ("soc", "capacity")]
        if named:
            return named
    return ["capacity"] if reason == "target_capacity_unknown" else ["soc"]


def _normal_horizon_gap(facts: StatusFacts) -> bool:
    """The card's `isNormalHorizonGap`: tomorrow is only unpublished, nothing is wrong."""
    planning = facts.planning
    if planning is None or planning.reason != "insufficient_price_horizon":
        return False
    if not (facts.waiting_for_tomorrow is True or facts.price_state == "waiting_for_tomorrow"):
        return False
    unfinished = any(end > facts.now for _, end in facts.installed_periods)
    return unfinished or not facts.departure_enabled


#: The least difference against charging now that is worth saying, as a fraction of charging now.
SAVING_MIN_FRACTION: Final = 0.05


def _saving_minor(proposal: ProposalFacts) -> int | None:
    """What the plan saves against charging now, in the minor unit, when it is at least `SAVING_MIN_FRACTION`."""
    cost, now_cost = proposal.cost, proposal.now_cost
    if cost is None or now_cost is None or now_cost <= 0:
        return None
    saving = now_cost - cost
    if saving < SAVING_MIN_FRACTION * now_cost:
        return None
    return int(round(saving * 100))


def _at_room(proposal: ProposalFacts | None, planning: PlanningFacts | None) -> ProposalFacts | None:
    """A plan whose need is capped at the room in the car, its figures capped there too: the planner buys whole
    slots, but the car ends the charge when it is full, so the energy is the need and the cost, the cost of charging
    now and the distance are the slots' figures for that share of their energy."""
    if proposal is None or planning is None or planning.room_kwh is None or planning.room_kwh <= 0:
        return proposal
    planned = proposal.planned_kwh
    need = planning.room_kwh if proposal.requested_kwh is None else min(proposal.requested_kwh, planning.room_kwh)
    if proposal.short_of_deadline or planned is None or planned <= 0 or planned <= need + _ROOM_EPSILON_KWH:
        return proposal
    share = need / planned

    def scaled(value: float | None) -> float | None:
        return None if value is None else value * share

    return replace(
        proposal,
        planned_kwh=need,
        cost=scaled(proposal.cost),
        now_cost=scaled(proposal.now_cost),
        distance_mil=scaled(proposal.distance_mil),
    )


#: Less than this above the room is the same energy (float noise).
_ROOM_EPSILON_KWH: Final = 1e-6


def _plan_facts(
    proposal: ProposalFacts | None, *, energy: bool, cost: bool, distance: bool, saving: bool = False
) -> list[dict[str, Any]]:
    """The compound facts a headline may carry: what the proposal reported, never "unknown". `saving` adds what
    the plan saves against charging now, for a plan nothing of which has started."""
    if proposal is None:
        return []
    lines: list[dict[str, Any]] = []
    kwh = proposal.planned_kwh if proposal.planned_kwh is not None else proposal.requested_kwh
    if energy and kwh is not None:
        lines.append(_line("plan_energy", kwh=round(kwh, 3)))
    if cost and proposal.cost is not None and proposal.currency is not None:
        lines.append(
            _line(
                "plan_cost",
                amount_minor=int(round(proposal.cost * 100)),
                currency=proposal.currency,
            )
        )
        saved = _saving_minor(proposal) if saving else None
        if saved is not None:
            lines.append(_line("plan_saving", amount_minor=saved, currency=proposal.currency))
    if distance and proposal.distance_mil is not None:
        lines.append(_line("plan_distance", mil=round(proposal.distance_mil, 3)))
    return lines


def _named(entity: str | None, name: str | None) -> str | None:
    """The friendly name of an entity, its id when it has none, `None` with no entity."""
    return None if entity is None else (name or entity)


def _solar_basis_line(solar: SolarFacts) -> dict[str, Any] | None:
    """The specific reason solar has no basis, when one is known."""
    if solar.basis_problem in ("grid_power_not_set", "grid_power_unreadable"):
        entity = solar.basis_entity if solar.basis_problem == "grid_power_unreadable" else None
        return _line("solar_no_grid_power", entity=entity, entity_name=_named(entity, solar.basis_entity_name))
    if solar.basis_problem == "battery_unreadable":
        return _line(
            "solar_battery_unreadable",
            entity=solar.basis_entity,
            entity_name=_named(solar.basis_entity, solar.basis_entity_name),
        )
    return None


def _solar_lines(solar: SolarFacts, *, charging: bool) -> list[dict[str, Any]]:
    """The solar headline and the facts about its basis: the specific reason in place of "no usable
    reading" while solar is off for it (beside any other state), then the charger's own current missing and
    the site phases it runs without."""
    basis = _solar_basis_line(solar)
    lines: list[dict[str, Any]] = []
    if basis is not None and solar.state == "off" and solar.reason in ("no_basis_off", "no_basis_stopped"):
        lines.append(basis)
    else:
        lines.append(_solar_line(solar))
        if basis is not None:
            lines.append(basis)
    # Unreadable matters only with the charge on or a start pending; a charger that is not charging has
    # no current to report. Not set is a configuration fact, always shown.
    if solar.charger_current == "not_set" or (
        solar.charger_current == "unreadable" and (charging or solar.state == "arming")
    ):
        entity = solar.charger_current_entity if solar.charger_current == "unreadable" else None
        own = solar.own_sensors if entity is None else None
        lines.append(
            _line(
                "solar_charger_current_missing",
                entity=entity,
                entity_name=_named(entity, solar.charger_current_entity_name),
                integration=None if own is None else own[0],
                sensors=None if own is None else own[1],
            )
        )
    if solar.site_incomplete_phases:
        lines.append(_line("solar_site_incomplete", phases=list(solar.site_incomplete_phases)))
    if solar.forecast_kwh is not None and solar.forecast_start is not None and solar.forecast_end is not None:
        lines.append(
            _line(
                "solar_forecast",
                kwh=round(solar.forecast_kwh, 3),
                start=aware_iso(solar.forecast_start),
                end=aware_iso(solar.forecast_end),
            )
        )
    return lines


def _solar_line(solar: SolarFacts) -> dict[str, Any]:
    if solar.state == "on" and solar.reason == "own_regulation_refused":
        return _line("solar_own_regulation_refused")
    if solar.state == "on" and solar.reason in ("own_regulation", "own_regulation_start"):
        return _line("solar_own_regulation")
    if solar.state == "on":
        return _line("solar_charging_one_phase" if solar.one_phase else "solar_charging", requested_a=solar.requested_a)
    if solar.state == "arming":
        return _line("solar_arming")
    if solar.state == "disarming":
        return _line("solar_disarming")
    if solar.state == "off":
        if solar.reason == "vehicle_full":
            return _line("solar_vehicle_full")
        if solar.reason == "car_stopped":
            return _line("solar_car_stopped", time=None if solar.retry_at is None else aware_iso(solar.retry_at))
        if solar.reason == "no_basis_stopped":
            return _line("solar_no_reading_stopped")
        if solar.reason == "no_basis_off":
            return _line("solar_no_reading_waiting")
        if solar.reason == "no_car":
            return _no_car_line(solar)
        return _line("solar_waiting_for_sun")
    return _line("solar_unknown")


def _no_car_line(solar: SolarFacts) -> dict[str, Any]:
    """No car plugged in: whether the surplus this moment would start one, by the same start minimum arming uses.
    A surplus reckoned without a full basis is the last one known, not this moment's, and says nothing."""
    if (
        solar.basis_problem is None
        and solar.available_a is not None
        and solar.start_a is not None
        and solar.available_a >= solar.start_a
    ):
        surplus_kw = None if solar.available_w is None else round(solar.available_w / 1000.0, 2)
        return _line("solar_no_car_surplus", surplus_kw=surplus_kw)
    return _line("solar_no_car")


def _hybrid_line(hybrid: HybridFacts, proposal: ProposalFacts | None) -> dict[str, Any]:
    if hybrid.reason == "no_forecast_cheapest":
        return _line("hybrid_no_forecast")
    if hybrid.reason == "no_price_data":
        return _line("hybrid_no_price_data")
    if hybrid.reason == "satisfied_need_met":
        return _line("hybrid_satisfied")
    if hybrid.grid_kwh is None:
        return _line("hybrid_unknown")
    periods = () if proposal is None else proposal.periods
    credit = hybrid.credit_kwh if hybrid.credit_kwh is not None and hybrid.credit_kwh > 0 else None
    return _line(
        "hybrid_grid",
        grid_kwh=round(hybrid.grid_kwh, 3),
        credit_kwh=None if credit is None else round(credit, 3),
        window_start=aware_iso(periods[0][0]) if periods else None,
        window_end=aware_iso(periods[-1][1]) if periods else None,
        sun_start=aware_iso(hybrid.sun_start) if credit is not None and hybrid.sun_start is not None else None,
        sun_end=aware_iso(hybrid.sun_end) if credit is not None and hybrid.sun_end is not None else None,
    )


def _price_wait_line(facts: StatusFacts) -> dict[str, Any] | None:
    """The line for a plan that is waiting on prices, in the plan chain's order, else None."""
    planning = facts.planning
    if planning is None:
        return None
    if planning.reason == "waiting_for_history":
        return _line(
            "waiting_for_history",
            weekday=planning.history_weekday,
            percent=planning.history_percent,
            weeks=planning.history_weeks,
        )
    if planning.state == "waiting_for_publication":
        # A time already past is not when the prices are due: they may come any moment, so none is named.
        due = planning.publication_at
        return _line(
            "waiting_for_publication", publication_at=aware_iso(due) if due is not None and due > facts.now else None
        )
    if planning.reason == "buying_before_publication" and planning.must_buy_now_kwh is not None:
        return _line("buying_before_publication", kwh=round(planning.must_buy_now_kwh, 3))
    return None


def _price_wait_lines(facts: StatusFacts) -> list[dict[str, Any]]:
    wait = _price_wait_line(facts)
    return [] if wait is None else [wait]


def _charging_until(facts: StatusFacts, active: tuple[datetime, datetime]) -> datetime:
    """When the running window's charge ends: the window's end, or, inside the installed plan's last window, where
    its need is expected to be met (`ProposalFacts.need_met_at`), while that is still ahead."""
    proposal = facts.proposal
    met = None if proposal is None or facts.relation_applied is not True else proposal.need_met_at
    if met is not None and active[0] < met < active[1] and met > facts.now:
        return met
    return active[1]


def _import_target_paused_line(facts: StatusFacts) -> dict[str, Any] | None:
    """`import_target_paused` while the site's import target paused this charge to the next hour, else `None`."""
    target = facts.import_target
    if not facts.balancing_paused or target is None or target.paused_until is None:
        return None
    return _line(
        "import_target_paused",
        until=aware_iso(target.paused_until),
        target_kw=round(target.target_kw, 2),
        house_over=target.house_over,
        set_kw=round(target.target_kw if target.set_kw is None else target.set_kw, 2),
        **_release_params(target),
    )


def _catch_up_params(catch_up: CatchUpFacts) -> dict[str, Any]:
    energy = catch_up.target is None
    return {
        "target": None if energy else round(catch_up.target, 1),
        "level": None if energy or catch_up.level is None else round(catch_up.level, 1),
        "kwh": None if not energy or catch_up.kwh is None else round(catch_up.kwh, 2),
        "requested_kwh": None if not energy or catch_up.requested_kwh is None else round(catch_up.requested_kwh, 2),
    }


def _catch_up_line(facts: StatusFacts) -> dict[str, Any] | None:
    """`charging_after_departure` while the catch-up after a missed departure charges inside its period, else `None`."""
    catch_up = facts.catch_up
    if catch_up is None or catch_up.ended_short or not facts.charging or facts.paused:
        return None
    if not any(start <= facts.now < end for start, end in facts.installed_periods):
        return None
    return _line("charging_after_departure", until=aware_iso(catch_up.until), **_catch_up_params(catch_up))


def _plan_headline(facts: StatusFacts) -> list[dict[str, Any]]:
    """The card's `statusSentence` chain, with the compound facts as their own lines."""
    now = facts.now
    planning = facts.planning
    proposal = _at_room(facts.proposal, planning)
    installed = facts.installed_periods
    proposed = () if proposal is None else proposal.periods
    active = next((span for span in installed if span[0] <= now < span[1]), None)
    upcoming = next((span for span in installed if span[1] > now), None)
    # "Against charging now" means something only while nothing of the plan has started.
    fresh = not facts.charging and not facts.charge_started and not any(start <= now for start, _ in installed)

    if planning is not None and planning.reason == "charging_without_prices":
        return [_line("charging_without_prices"), *_plan_facts(proposal, energy=True, cost=False, distance=False)]
    if facts.top_off_until is not None:
        return [_line("topping_off", until=aware_iso(facts.top_off_until))]
    if facts.left_on and not facts.paused:
        # The car ended a charge to its own limit by itself: the charger stays on for what it draws on its own.
        return [_line("left_on_full")]
    if facts.car_ended_waiting:
        # The charge control may still be on in the window open when the car ended the charge: the car takes
        # nothing, and no window starts it again until its level is read.
        level = facts.car_ended_soc_percent
        return [
            _line(
                "car_ended_waiting",
                soc_percent=None if level is None else round(level, 1),
                estimated=facts.car_ended_estimated,
            )
        ]
    if facts.car_ended_done_until is not None:
        # The car ended the charge by itself and the plan is done for the plug-in: nothing starts it before `until`
        # unless its level shows room or the need changes; Start charges it now.
        return [_line("car_ended_done", until=aware_iso(facts.car_ended_done_until))]
    catch_up = _catch_up_line(facts)
    if catch_up is not None:
        return [catch_up]
    if facts.charging and active is not None:
        return [
            _line("charging_now", until=aware_iso(_charging_until(facts, active))),
            *_plan_facts(proposal, energy=True, cost=True, distance=False),
        ]
    if facts.charging:
        return [_line("charging_now", until=None)]
    paused_by_target = _import_target_paused_line(facts)
    if paused_by_target is not None:
        # A plan's charge or a person's Start alike: the target paused it to the next hour.
        return [
            paused_by_target,
            *(_plan_facts(proposal, energy=True, cost=True, distance=False) if active is not None else []),
        ]
    if facts.balancing_paused and active is not None:
        retry_at = facts.balancing_retry_at
        return [
            _line(
                "balancing_paused",
                retry_at=None if retry_at is None or retry_at <= now else aware_iso(retry_at),
                cause=facts.balancing_cause,
            ),
            *_plan_facts(proposal, energy=True, cost=True, distance=False),
        ]
    if facts.hold_until is not None:
        # The figures are the plan it waits for only while the proposal is that installed plan; a pending
        # proposal's are another plan's, so the line stands alone then.
        held = proposal if facts.relation_applied is True else None
        return [
            _line("held_until_window", time=aware_iso(facts.hold_until)),
            *_plan_facts(held, energy=True, cost=True, distance=True, saving=fresh),
        ]
    wait = _price_wait_line(facts)
    if wait is not None:
        return [wait]
    planned = None
    if proposal is not None:
        planned = proposal.planned_kwh if proposal.planned_kwh is not None else proposal.requested_kwh
    if facts.relation_applied is True and proposed and planned is not None:
        return [
            _line("auto_planned", start=aware_iso(proposed[0][0])),
            *_plan_facts(proposal, energy=True, cost=True, distance=True, saving=fresh),
        ]
    if installed:
        return [_line("auto_installed", start=aware_iso((upcoming or installed[0])[0]))]
    if facts.relation_applied is False and proposed:
        return [
            _line("proposal_pending", installs_at=None, waits_for=None),
            *_plan_facts(proposal, energy=True, cost=True, distance=True, saving=fresh),
        ]
    if facts.waiting_for_tomorrow is True:
        return [_line("waiting_for_tomorrow")]
    if not proposed and not installed:
        if planning is not None and planning.state == "nothing_to_charge":
            if planning.reason == "waiting_for_vehicle_update":
                return [_line("waiting_for_vehicle_update")]
            return [_line("nothing_to_charge")]
        return [_line("no_plan")]
    return []


def _notices(facts: StatusFacts) -> list[dict[str, Any]]:
    """The card's degraded issues that are facts beside a headline (not the pending proposal)."""
    lines: list[dict[str, Any]] = []
    shortfall = _shortfall_line(facts)
    if shortfall is not None:
        lines.append(shortfall)
    if facts.has_settings:
        if facts.price_state == "stale":
            lines.append(_line("price_data_stale", reason=facts.price_reason))
        elif facts.price_state in ("degraded", "incomplete") or (
            facts.price_state == "unavailable" and facts.usable_price_rows > 0
        ):
            lines.append(_line("price_data_degraded", reason=facts.price_reason))
    planning = facts.planning
    proposal = facts.proposal
    if not (planning is not None and planning.reason == "charging_without_prices") and (
        facts.prices_unpriced is True
        or (proposal is not None and proposal.unpriced is True)
    ):
        lines.append(_line("unpriced"))
    if facts.hold_overridden and facts.charging:
        lines.append(_line("hold_overridden"))
    if (
        planning is not None
        and planning.energy_basis in ("kept", "sessions")
        and planning.remaining_kwh is not None
        and planning.fill != "battery"
        and not facts.paused
    ):
        lines.append(
            _line("remaining_need_estimated", kwh=round(planning.remaining_kwh, 1), basis=planning.energy_basis)
        )
    if facts.held_by_charger and not facts.charging:
        lines.append(_line("held_by_charger"))
    if facts.car_start_state == "started":
        lines.append(_line("car_start_made"))
    elif facts.car_start_state == "refuses":
        lines.append(
            _line(
                "car_refuses",
                soc_percent=None if facts.car_start_soc_percent is None else round(facts.car_start_soc_percent, 1),
                target=None if facts.car_start_target is None else round(facts.car_start_target, 1),
                since=None if facts.car_start_since is None else aware_iso(facts.car_start_since),
            )
        )
    if (
        facts.start_not_taken
        and not facts.charging
        and facts.car_start_state is None
        and not facts.held_by_charger
        and not facts.charger_disabled
    ):
        lines.append(_line("start_not_taken"))
    if facts.circuit_limit_a is not None and facts.charging:
        lines.append(_line("charger_circuit_limited", limit_a=round(facts.circuit_limit_a, 1)))
    if facts.charger_disabled and not facts.charging:
        lines.append(
            _line(
                "charger_disabled",
                entity=facts.charger_disabled_entity,
                entity_name=_named(facts.charger_disabled_entity, facts.charger_disabled_entity_name),
            )
        )
    for mode in facts.own_modes:
        lines.append(
            _line(
                "charger_own_mode",
                entity=mode.entity,
                label=mode.label,
                state=mode.state,
                value=mode.value,
                entity_name=mode.entity_name or mode.entity,
                state_name=mode.state_name or mode.state,
                value_name=None if mode.value is None else (mode.value_name or mode.value),
            )
        )
    measurement = facts.site_measurement
    if measurement is not None and measurement.negative_phases:
        lines.append(_line("site_current_negative", phases=list(measurement.negative_phases)))
    elif measurement is not None and measurement.unavailable_entities:
        lines.append(
            _line(
                "site_meter_unavailable",
                entities=list(measurement.unavailable_entities),
                cause="inverter_standby" if measurement.inverter else "meter_unavailable",
                entity_names=[
                    (measurement.unavailable_entity_names[i] if i < len(measurement.unavailable_entity_names) else None)
                    or entity
                    for i, entity in enumerate(measurement.unavailable_entities)
                ],
            )
        )
    elif measurement is not None and (measurement.no_value_phases or measurement.stale_phases):
        lines.append(
            _line(
                "site_measurement_problem",
                no_value_phases=list(measurement.no_value_phases),
                no_value_entities=list(measurement.no_value_entities),
                stale_phases=list(measurement.stale_phases),
                max_age_s=measurement.max_age_s,
            )
        )
    for title in facts.duplicate_chargers:
        lines.append(_line("duplicate_charger", other=title))
    site = facts.load_balancing
    if site is not None:
        if (
            (site.state == "capacity_limited" or site.cause is not None)
            and site.active_control_enabled
            and site.current_settable
            and facts.charging
        ):
            target = facts.import_target
            if site.cause == "import_target" and target is not None:
                lines.append(
                    _line(
                        "import_target_held",
                        limit_a=site.proposed_current_a,
                        target_kw=round(target.target_kw, 2),
                        hour_kw=round(target.hour_kw, 2),
                        set_kw=round(target.target_kw if target.set_kw is None else target.set_kw, 2),
                        **_release_params(target),
                    )
                )
            else:
                lines.append(
                    _line(
                        "load_balancing_limited",
                        limit_a=site.proposed_current_a,
                        phase=site.limiting_phase,
                        cause=site.cause,
                    )
                )
    elif facts.load_balancing_capable:
        lines.append(_line("load_balancing_unavailable"))
    lines.extend(_fuse_exceeded_lines(facts))
    target = facts.import_target
    if target is not None and target.at_risk_departure is not None and target.missing_kwh is not None:
        lines.append(
            _line(
                "import_target_at_risk",
                departure=aware_iso(target.at_risk_departure),
                missing_kwh=round(target.missing_kwh, 1),
                target_kw=round(target.target_kw, 2),
                set_kw=round(target.target_kw if target.set_kw is None else target.set_kw, 2),
                **{**_release_params(target), "releasable": target.releasable},
            )
        )
    if target is not None and (target.released_for is not None or target.released_until_unplug) and facts.charging:
        lines.append(
            _line(
                "import_target_released",
                target_kw=round(target.target_kw, 2),
                departure=aware_iso(target.released_for),
                automatic=target.released_automatically,
            )
        )
    if target is not None and target.house_over and facts.charging:
        lines.append(
            _line(
                "import_target_house_over",
                target_kw=round(target.target_kw, 2),
                set_kw=round(target.target_kw if target.set_kw is None else target.set_kw, 2),
            )
        )
    return lines


def _release_params(target: ImportTargetFacts) -> dict[str, Any]:
    """The release a held or paused line offers: always, as the one way past the target (see `STATUS_CODES`)."""
    return {
        "releasable": True,
        "release_until": None if target.release_until is None else aware_iso(target.release_until),
        "release_peak_kw": target.release_peak_kw,
    }


def _shortfall_line(facts: StatusFacts) -> dict[str, Any] | None:
    """The best-effort plan's warning: what the car is expected to have by the departure."""
    proposal = facts.proposal
    if proposal is None or not proposal.short_of_deadline or facts.paused:
        return None
    planning = facts.planning
    departure = None if planning is None else planning.departure_at
    if departure is None and proposal.periods:
        departure = proposal.periods[-1][1]
    soc = None if planning is None else planning.expected_soc_percent
    return _line(
        "departure_shortfall",
        kwh=None if proposal.planned_kwh is None else round(proposal.planned_kwh, 2),
        requested_kwh=None if proposal.requested_kwh is None else round(proposal.requested_kwh, 2),
        soc_percent=None if soc is None else round(soc, 1),
        departure=None if departure is None else aware_iso(departure),
    )


def _vehicle_limit_lines(facts: StatusFacts) -> list[dict[str, Any]]:
    """The facts of a charge the car ends itself: a manual need capped at the battery's room, and a Start
    in effect for a plan that charges to the car's own limit."""
    lines: list[dict[str, Any]] = []
    planning = facts.planning
    if planning is not None and planning.room_kwh is not None and planning.room_kwh > 0:
        code = "filling_to_limit" if planning.fill == "battery" else "need_limited_by_room"
        lines.append(_line(code, kwh=round(planning.room_kwh, 1)))
    if planning is not None and planning.fill == "unknown_room" and planning.remaining_kwh is not None:
        lines.append(_line("fill_room_unknown", kwh=round(planning.remaining_kwh, 1)))
    if planning is not None and planning.learned_capacity_kwh is not None and planning.learned_capacity_kwh > 0:
        lines.append(_line("battery_size_learned", kwh=round(planning.learned_capacity_kwh)))
    if facts.vehicle_limit_percent is not None and not facts.paused:
        lines.append(_line("charging_to_vehicle_limit", percent=round(facts.vehicle_limit_percent)))
    if facts.top_off_until is not None and not facts.paused and (facts.solar is not None or facts.hybrid is not None):
        # The plan chain says it in its headline; a strategy headline keeps its place, so it is said here.
        lines.append(_line("topping_off", until=aware_iso(facts.top_off_until)))
    if facts.left_on and not facts.paused and (facts.solar is not None or facts.hybrid is not None):
        lines.append(_line("left_on_full"))
    if facts.catch_up is not None and facts.catch_up.ended_short:
        lines.append(_line("not_reached_after_departure", **_catch_up_params(facts.catch_up)))
    return lines


#: Headlines that say the car charges now: a target's stop told after one would contradict it.
CHARGING_HEADLINES: Final = frozenset(
    {
        "solar_charging",
        "solar_charging_one_phase",
        "charging_now",
        "min_soc_charging",
        "topping_off",
        "charging_after_departure",
        "charging_without_prices",
    }
)


def _target_lines(facts: StatusFacts, *, charging_told: bool) -> list[dict[str, Any]]:
    target = facts.target
    if target is None:
        return []
    if target.stop_soc_percent is not None:
        if charging_told or facts.charging:
            # A charge is on: the stop is over, whatever the record still says.
            return []
        age = target.stop_reading_age_s
        return [
            _line(
                "target_reached",
                soc_percent=round(target.stop_soc_percent, 1),
                basis="estimate" if target.stop_basis == "estimate" else "reading",
                reading_age_s=None if age is None else round(max(age, 0.0)),
                stopped_at=aware_iso(target.stopped_at),
            )
        ]
    if target.unverifiable_reason is not None:
        if target.unverifiable_reason == "reading_unusable" and facts.soc_unreadable is not None:
            # `soc_unreadable` says it, with what the plan was made from.
            return []
        return [_line("target_unverifiable", reason=target.unverifiable_reason)]
    return []


def _soc_unreadable_lines(facts: StatusFacts) -> list[dict[str, Any]]:
    """The car's level cannot be read: what the target was planned from, and the car integration's own problem when a
    person can fix it. Nothing while the level reads or the car is away (the capture decides)."""
    unreadable = facts.soc_unreadable
    if unreadable is None:
        return []
    planning = facts.planning
    basis = None if planning is None else planning.soc_basis
    percent = None if planning is None or basis is None else planning.soc_basis_percent
    read_at = None if planning is None or basis is None else planning.soc_basis_read_at
    return [
        _line(
            "soc_unreadable",
            basis=basis,
            soc_percent=None if percent is None else round(percent, 1),
            read_at=aware_iso(read_at) if basis == "last_known" else None,
            integration=unreadable.integration if unreadable.problem is not None else None,
            problem=unreadable.problem,
        )
    ]


def _pending_proposal(facts: StatusFacts) -> bool:
    """This very proposal is queued for a window boundary (a new plan never cuts a charging window short; a settings
    change answered by a wait stops the plan's own charge instead, `AutoExecutor._reconcile_locked`)."""
    proposal = facts.proposal
    return (
        facts.relation_applied is False
        and proposal is not None
        and proposal.identity is not None
        and facts.pending_identity == proposal.identity
        and bool(proposal.periods)
    )


def _pending_line(facts: StatusFacts) -> dict[str, Any]:
    """A normal line: the queued proposal and, when a window is open, the end it installs at.

    The same fact Auto's `window_charging_now` uses: the installed plan's window that contains now.
    """
    active = next((span for span in facts.installed_periods if span[0] <= facts.now < span[1]), None)
    if active is None:
        return _line("proposal_pending", installs_at=None, waits_for=None)
    return _line("proposal_pending", installs_at=aware_iso(active[1]), waits_for="window_end")


def _paused_line(facts: StatusFacts) -> dict[str, Any]:
    """The pause headline; a manual pause also says whose action it was and what ends it."""
    action = ends = None
    if facts.pause_choice == "manual":
        action = facts.pause_action
        if not facts.reports_plug_in:
            ends = "resume"
        elif facts.pause_scope == "next_plug_in":
            ends = "next_plug_in"
        else:
            ends = "unplug"
    return _line(
        "paused", until=aware_iso(facts.pause_until), choice=facts.pause_choice, action=action, ends=ends
    )


def compose_status(facts: StatusFacts) -> dict[str, Any]:
    """The whole status block for one moment, from typed facts only."""
    if facts.starting_up:
        return {"tone": TONE_NORMAL, "lines": [_line("starting_up")]}
    blocking = _blocking_lines(facts)
    if blocking:
        # A charging car is always shown, even when something else blocks planning:
        # one `charging_now` line (end from an active installed period, else null).
        if facts.charging:
            active = next(
                (span for span in facts.installed_periods if span[0] <= facts.now < span[1]), None
            )
            blocking.append(_line("charging_now", until=None if active is None else aware_iso(active[1])))
        blocking.extend(_fuse_exceeded_lines(facts))
        # The block's tone is its strongest line: missing settings alone read as setup, not as a fault.
        tone = TONE_NOTICE
        for line in blocking:
            if _RANK[_tone_of(line)] > _RANK[tone]:
                tone = _tone_of(line)
        return {"tone": tone, "lines": blocking}

    lines: list[dict[str, Any]] = []
    if facts.identification == "waiting":
        lines.append(_line("identifying_vehicle"))
    elif facts.identification == "asking":
        lines.append(_line("asking_vehicle"))
    if facts.guest_kwh is not None and not facts.guest_done:
        departure = None if facts.planning is None or not facts.departure_enabled else facts.planning.departure_at
        lines.append(_line("guest_planned", kwh=round(facts.guest_kwh, 1), departure=aware_iso(departure)))
    if facts.paused:
        lines.append(_paused_line(facts))
        if (
            facts.stop_unplug_unseen
            and facts.pause_choice == "manual"
            and facts.pause_action == "stop"
            and facts.reports_plug_in
        ):
            lines.append(_line("stop_unplug_unseen"))
        if facts.resting and facts.pause_choice == "manual" and facts.pause_action == "stop":
            # The Stop did not end the charger's own session: said, since the charger may still take the sun.
            lines.append(_line("stop_rests"))
        if facts.charging:
            lines.append(_line("charging_now", until=None))
        elif facts.pause_choice == "manual" and facts.pause_action == "start":
            # A person's Start the import target paused to the next hour: said, with the release, as for a plan.
            paused_by_target = _import_target_paused_line(facts)
            if paused_by_target is not None:
                lines.append(paused_by_target)
    elif facts.guest_kwh is not None and facts.guest_done:
        lines.append(_line("guest_done"))
        if facts.charging:
            lines.append(_line("charging_now", until=None))
    elif facts.min_soc_percent is not None:
        lines.append(_line("min_soc_charging", percent=round(facts.min_soc_percent)))
    elif facts.solar is not None:
        lines.extend(_solar_lines(facts.solar, charging=facts.charging))
        if facts.sun_fill_limit_percent is not None and facts.solar.reason != "vehicle_full":
            lines.append(_line("sun_past_target", percent=round(facts.sun_fill_limit_percent)))
        lines.extend(_price_wait_lines(facts))
    elif facts.hybrid is not None:
        catch_up = _catch_up_line(facts)
        if catch_up is not None:
            # The catch-up is the plan's grid charge: it says what runs, in the hybrid line's place.
            lines.append(catch_up)
        elif facts.hybrid.reason == "satisfied_need_met" and facts.sun_fill_limit_percent is not None:
            lines.append(_line("sun_past_target", percent=round(facts.sun_fill_limit_percent)))
        else:
            lines.append(_hybrid_line(facts.hybrid, facts.proposal))
        lines.extend(_price_wait_lines(facts))
    else:
        lines.extend(_plan_headline(facts))
    if _pending_proposal(facts) and not any(line["code"] == "proposal_pending" for line in lines):
        lines.append(_pending_line(facts))
    lines.extend(_target_lines(facts, charging_told=any(line["code"] in CHARGING_HEADLINES for line in lines)))
    lines.extend(_soc_unreadable_lines(facts))
    lines.extend(_vehicle_limit_lines(facts))
    lines.extend(_notices(facts))
    if facts.suggested:
        lines.append(_line("settings_suggested", fields=list(facts.suggested)))

    tone = TONE_NORMAL
    for line in lines:
        if _RANK[_tone_of(line)] > _RANK[tone]:
            tone = _tone_of(line)
    return {"tone": tone, "lines": lines}
