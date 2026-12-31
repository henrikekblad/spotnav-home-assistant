// Runtime decoder for the `spotnav/get_dashboard` API v1.
//
// A WebSocket answer is untrusted: this module turns `unknown` into typed, immutable values (parsed
// instants included) so the model and chart read fields without assertions.
//
// What the card depends on must be present and right. The top level is exact-key (an extra field means
// the document is not fully known); the price sections stay additive-tolerant. A wrong `api_version`
// is `unsupported`; anything else that does not fit is `malformed`. Neither failure carries payload
// text or an exception message.

import { localDayKey } from "./chart";
import { decodeSettingsRecord } from "./settings";
import { hasUnknownKeys } from "./contract";
import { doesNotFitOrNull, type DoesNotFit } from "./does-not-fit";
import {
  ACTION_PAUSE,
  ACTION_RESUME,
  ACTION_START,
  ACTION_STOP,
  API_VERSION,
  SETTINGS_API_VERSION,
  CHARGE_PROGRESS_STATES,
  CONNECTION_SHOWN_STATES,
  CONNECTION_STATES,
  type ConnectionState,
  type ConnectionShownName,
  type ConnectionStateName,
  type ChargeProgressState,
  type ChargeProgress,
  type SettingsRecord,
} from "./types";
import { bad, isRecord, record, textAt as text, textOrNullAt as textOrNull, numberAt as numberValue, numberOrNullAt as numberOrNull, flagAt as booleanValue, listAt as arrayValue } from "./decode-primitives";

export interface ChargerCapabilities {
  auto_price: boolean;
  current_limit: boolean;
  set_current: boolean;
  regulated_current: boolean;
  target_soc: boolean;
  load_balancing: boolean;
  refresh_vehicle: boolean;
  set_charge_limit: boolean;
  target_stop: boolean;
}

export interface DashboardCharger {
  charger_id: string;
  charger_name: string | null;
  available: boolean;
  capabilities: ChargerCapabilities;
}

export interface FiscalComponent {
  policy: string;
  effective: number | null;
  unit: string | null;
}

export interface Fiscal {
  vat: FiscalComponent;
  tax: FiscalComponent;
  transfer: FiscalComponent;
}

export interface Planning {
  state: string | null;
  reason: string | null;
  settings_revision: number | null;
  price_state: string | null;
  execution_state: string | null;
  execution_reason: string | null;
  execution_paused: boolean | null;
  applied: boolean | null;
  missing: string[] | null;
  today: string | null;
  tomorrow: string | null;
  price_wait: string | null;
  publication_at: string | null;
  must_buy_now_kwh: number | null;
}

export interface DashboardMarket {
  catalogue_state: string | null;
  area_id: string | null;
  area_name: string | null;
  countries: string[] | null;
  timezone: string | null;
  currency: string | null;
  major_unit: string | null;
  minor_unit: string | null;
  suggested_vat_percent: number | null;
  /** Relay contract v2, additive: where the prices come from, `null` when the relay states none. */
  source: { name: string; url: string } | null;
}

export interface PriceInterval {
  start: string;
  startMs: number;
  end: string;
  endMs: number;
  day: string;
  duration_minutes: number;
  raw_price: number | null;
  effective_price: number | null;
  proposal_planned: boolean;
  installed_planned: boolean;
}

/**
 * Where the area's prices come from (`prices.provider`, additive): the provider's key, name and address (`null`
 * with no source at all), and the one thing an administrator can do when the area has no source of its own.
 */
export interface PriceProvider {
  key: string | null;
  name: string | null;
  url: string | null;
  notice: { code: string; params: Record<string, string> } | null;
}

export interface Prices {
  /** `null` without an area, from an older backend, or unreadable. */
  provider: PriceProvider | null;
  state: string | null;
  reason: string | null;
  waiting_for_tomorrow: boolean | null;
  unpriced: boolean | null;
  interval_count: number;
  priced_slots: number | null;
  unpriced_slots: number | null;
  resolution_minutes: number | null;
  resolutions_minutes: number[];
  intervals: PriceInterval[];
}

export interface Period {
  start: string;
  startMs: number;
  end: string;
  endMs: number;
}

export interface Proposal {
  identity: string | null;
  settings_revision: number | null;
  periods: Period[];
  amps: number | null;
  phases: number | null;
  unpriced: boolean;
  unpriced_slots: number | null;
  priced_slots: number | null;
  planned_kwh: number | null;
  requested_kwh: number | null;
  cost: { value: number; currency: string | null } | null;
  distance_mil: number | null;
  power_kw: number | null;
}

export interface Installed {
  identity: string | null;
  periods: Period[];
  amps: number | null;
  phases: number | null;
  power_kw: number | null;
  active_period_index: number | null;
}

export interface Relation {
  applied: boolean | null;
  applied_identity: string | null;
  pending_identity: string | null;
}

export interface Plan {
  proposal: Proposal | null;
  installed: Installed | null;
  relation: Relation;
  delivered_kwh: number | null;
  remaining_kwh: number | null;
}

export interface Live {
  charging: boolean | null;
  schedule_active: boolean | null;
  requested_current_a: number | null;
  setpoint_current_a: number | null;
  measured_current_a: number | null;
}

/**
 * /**
 * The `strategy_state`: what the selected strategy is doing now, in that strategy's own shape; `null`
 * for `cheapest` and for a charger with no settings record.
 *
 * `state` and `reason` are read as free text: a value the card does not recognise is still a real
 * observation, and `model.ts` falls back to a generic sentence (never the raw code) for it.
 *
 */
export interface SolarStrategyState {
  kind: "solar";
  state: string;
  reason: string | null;
  available_w: number | null;
  requested_a: number | null;
  priority_effective: string | null;
}

export interface HybridStrategyState {
  kind: "hybrid";
  state: string;
  reason: string | null;
  grid_kwh: number | null;
  credit_kwh: number | null;
  slack_kwh: number | null;
  plan_window_active: boolean;
  forecast_configured: boolean;
}

export type StrategyState = SolarStrategyState | HybridStrategyState;

export interface SolarForecastChoice {
  id: string;
  title: string;
}

/**
 * The `site`: site-wide facts and choices behind `spotnav/update_site_settings`, or `null` without a
 * resolved site. `writable` is whether *this connection* may call that command; it is not derived
 * from `control.can_act`.
 */
/** `use_power`: the meter's per-phase power gives the direction; `magnitude`: the meter's current has none. */
export type DirectionHint = "use_power" | "magnitude";
export const DIRECTION_HINTS: readonly DirectionHint[] = ["use_power", "magnitude"];

export interface Site {
  name: string;
  charger_count: number;
  solar_priority: "car_first" | "battery_first";
  solar_forecast: {
    selected: string[];
    choices: SolarForecastChoice[];
  };
  active_control: {
    available: boolean;
    enabled: boolean;
    reason: string | null;
    /** With `site_direction_unknown`: what the card says about it (`null`: the general advice). */
    direction_hint: DirectionHint | null;
    writable: boolean;
  };
  writable: boolean;
}

/**
 * The dashboard as this card reads it: one version, every section always present (`null` or not).
 *
 * `charge_progress` and `current_range` are read independently: an unreadable block only hides that
 * feature. `soc` is decoded strictly: a document that misstates the vehicle's charge is refused whole.
 */
export interface Dashboard {
  api_version: 1;
  generated_at: string | null;
  charger: DashboardCharger;
  settings: SettingsRecord | null;
  fiscal: Fiscal | null;
  planning: Planning | null;
  market: DashboardMarket | null;
  prices: Prices;
  plan: Plan;
  live: Live;
  strategy: Strategy;
  strategy_options: string[];
  strategy_state: StrategyState | null;
  control: Control;
  charge_progress: ChargeProgress | null;
  site: Site | null;
  current_range: ChargerCurrentRange | null;
  soc: Soc | null;
  vehicles: Vehicle[];
  target_vehicle_id: string | null;
  /** The phases a charge uses and what limits them; `null` when the backend leaves it out. */
  charging_phases: ChargingPhases | null;
  detected_phases: number | null;
  phase_detection: PhaseDetection;
  chargers: Array<{ id: string; name: string }>;
  status: Status;
  /** The charger's connection state; `null` when the backend leaves it out or the block is unreadable. */
  connection: ConnectionState | null;
  /** The start-up grace: `null` when the backend says nothing (an older one). */
  starting_up: StartingUp | null;
  /** The charger's place in its site's allocation order; `null` without a site or when unreadable. */
  charger_priority: ChargerPriority | null;
  /** Which car is plugged in, while a plug-in is identified; `null` otherwise, on an older backend or unreadable. */
  identification: Identification | null;
  /** Every detected car, at this charger or not: what "the cars at this charger" tick from (empty from an older backend). */
  vehicle_choices: Array<{ id: string; name: string | null }>;
  /** The running charge's progress as Home Assistant decided it; `null` with no charge, or from an older backend. */
  progress: ChargeBarBlock | null;
  /**
   * The camera for identification: what can be chosen and each car's reference pictures. `null` where Home
   * Assistant offers no camera and AI Task entity, from an older backend, or unreadable.
   */
  camera_identification: CameraIdentification | null;
  /** The departure calendar: what to choose from and what the plan made of it; `null` without one, or unreadable. */
  departure_calendar: DepartureCalendarBlock | null;
  /**
   * The electricity price entry the charger uses, where its area and fees live. `null` while the charger prices
   * with its own settings, from an older backend, or unreadable.
   */
  price_source: PriceSourceBlock | null;
  /**
   * The electricity price entry's grid tariff (a grid fee as a percentage of spot, a fee in high-load hours and
   * their window). `null` exactly where `price_source` is, from an older backend, or unreadable.
   */
  grid_tariff: GridTariffBlock | null;
  /** What is still left to set up for this charger, the "Get started" rows; `null` from an older backend or unreadable. */
  setup: SetupBlock | null;
  /** The guest car (a visitor's car planned by kWh); `null` from an older backend or unreadable. */
  guest: GuestBlock | null;
  /** The sun for the price chart; `null` without a solar forecast, from an older backend, or unreadable. */
  sun: SunBlock | null;
  /**
   * The planned charge does not fit under the ceiling that acts now by its departure, with the person's choices
   * (`site/does_not_fit.py`); `null` while it fits, from an older backend, or unreadable.
   */
  does_not_fit: DoesNotFit | null;
}

/**
 * The dashboard's `sun` block: the sun's mean power per hour of today and tomorrow in kW, the measured production
 * before the running hour and the corrected forecast the plan uses from it on. An hour with no figure is left out.
 */
export interface SunBlock {
  hours: Array<{ startMs: number; kw: number; measured: boolean }>;
  /** Today's measured mean power per quarter hour up to now, finer than the hours; empty from an older backend. */
  quarters: Array<{ startMs: number; kw: number }>;
  /** The site's peak production (the most one hour has produced) in kW the sun is scaled against; `null` where unknown or from an older backend. */
  peakKw: number | null;
}

/** The dashboard's `guest` block: a guest car planned for now, the amount the next one starts from, and its place
 * in the open question. */
export interface GuestBlock {
  /** This charger plans for a guest car now (a person said so). */
  active: boolean;
  /** The guest amount (kWh) the next guest plan starts from: the Guest tab's value. */
  amount_kwh: number;
  /** "Guest car" goes first among the question's answers: every car is ruled out, or the camera saw none. */
  first: boolean;
}

/** The answer a guest car is chosen by (`spotnav/identify_vehicle`), and the target vehicle of a guest plan. */
export const GUEST_VEHICLE_ID = "guest";
/** The guest amount's range (kWh), as the backend takes it (`vehicles/guest.py`). */
export const GUEST_KWH_MIN = 1;
export const GUEST_KWH_MAX = 150;

/** One "Get started" row the backend says is still left (`setup`). */
export interface SetupBlockItem {
  id: string;
  dismissible: boolean;
  /** A grid sign row's one site option its button writes, and the value it writes; absent on every other row. */
  write?: { field: string; value: boolean } | null;
}

/** The dashboard's `setup` block. */
export interface SetupBlock {
  items: SetupBlockItem[];
}

/** The electricity price entry a charger uses (`price_source`). */
export interface PriceSourceBlock {
  entry_id: string;
  title: string;
  /** How many chargers use this entry. */
  charger_count: number;
  /** Every electricity price entry, only when there is more than one. */
  choices: Array<{ entry_id: string; title: string }>;
  writable: boolean;
  /**
   * Same-area entries with different fees, not asked about yet (an administrator's question). `fees` is aligned
   * with `entry_ids`: each entry's fees in the `fiscal` block's shape, or `null` where they cannot be read.
   */
  duplicate: { area_id: string; entry_ids: string[]; titles: string[]; fees: Array<Fiscal | null> } | null;
}

/** One fee of the grid tariff (`grid_tariff.transfer_percent` or `.transfer_high`). */
export interface GridTariffFee {
  /** `included`: the area's published price already holds the grid fee; locked, nothing added. */
  policy: "off" | "manual" | "included";
  /** What is stored (kept while off). */
  explicit_value: number | null;
  /** What is added: `null` while off or included. */
  effective_value: number | null;
  /** `%` for the percentage, the area's minor unit per kWh for the high-load fee; `null` while the area is not listed. */
  unit: string | null;
}

/** The days of the week a high-load window applies on. */
export const HIGH_LOAD_DAYS = ["all", "weekdays", "mon_sat"] as const;
export type HighLoadDays = (typeof HIGH_LOAD_DAYS)[number];

/**
 * The hours the high-load fee applies in, on the area's clock: on `days` (`weekdays` is Monday to Friday), from
 * `from_month` to `to_month` (1-12, both included, wrapping over the new year), whole hours `from_hour` 0-23 to
 * `to_hour` 1-24, wrapping over midnight when `from_hour` is after `to_hour` (never equal). A night's hours belong
 * to the day they start on.
 */
export interface HighLoadWindow {
  days: HighLoadDays;
  from_month: number;
  to_month: number;
  from_hour: number;
  to_hour: number;
}

/** How many of the month's highest hourly means a demand-charge component bills the mean of, each on its own day. */
export const DEMAND_TOP_N = [1, 3, 5] as const;
export type DemandTopN = (typeof DEMAND_TOP_N)[number];
/** The most components a demand charge may have. */
export const MAX_DEMAND_COMPONENTS = 3;

/**
 * One part of a demand charge, as a write states it: the mean of the month's `top_n` highest hourly means on
 * different days, counted in all hours (`window` `null`) or only in its own window; the price per kW in winter
 * (November to March) and summer, each `null` while unknown.
 */
export interface DemandComponent {
  window: HighLoadWindow | null;
  top_n: DemandTopN;
  price_per_kw: { winter: number | null; summer: number | null };
  /**
   * The grid company's peak rules, present only where they differ from an hourly peak billed as measured: the period
   * (60 or 15 minutes), the least kW billed, and the kW above which the price is `step_factor` times itself. Not
   * edited here: kept as it came on every write.
   */
  peak?: DemandPeakRule;
}

export interface DemandPeakRule {
  period_min: 60 | 15;
  min_kw: number;
  step_kw: number | null;
  step_factor: number;
}

/**
 * The grid company's power level, as a write states it: the hourly mean of import not to exceed (kW) in its hours,
 * all hours (`window` `null`), the window's hours, or with `outside` the hours the window does not count.
 */
export interface PowerLevel {
  level_kw: number;
  window: HighLoadWindow | null;
  outside: boolean;
  /** Present only for a level measured over the quarter hour (15); kept as it came on every write. */
  period_min?: 15;
}

/** What the site counted of the power level: its exceedances in the rolling 12 months and when it holds. */
export interface LevelCount {
  used: number;
  allowed: number;
  /** The exceeding hours' starts, oldest first. */
  exceeded: string[];
  counts_now: boolean;
  /** The next hour the level holds in within two days (the running one while `counts_now`), else `null`. */
  next_counted_start: string | null;
}

/** A day's highest counted hour: the day it counts under, the hour's start and its mean import. */
export interface DemandPeak {
  date: string;
  start: string;
  kw: number;
}

/** What one component bills so far this month, on the site's meter. */
export interface DemandMonth {
  bar_kw: number | null;
  free_kw: number | null;
  price_per_kw: number | null;
  days_counted: number;
  peaks: DemandPeak[];
}

/** The `grid_tariff.demand` block: the components, what the site measured for them, and the import target. */
export interface DemandBlock {
  components: DemandComponent[];
  available: boolean;
  /** Why the site cannot measure: `no_site`, `needs_total_grid_power`; `null` while it can. */
  reason: string | null;
  /** The area's major unit per kW ("kr/kW"); `null` while the area is not listed. */
  price_unit: string | null;
  /** Aligned with `components` while the site measures, else empty. */
  per_component: DemandMonth[];
  /** The clock hour running now: its start, the mean import over the time measured so far, the energy so far. */
  hour: { start: string; kw_so_far: number; kwh_so_far: number } | null;
  import_target_kw: number | null;
  /**
   * The level the running hour is held under: the target lifted to the month's peak where a demand-charge part counts
   * the hour, else the target; `null` without a target (and from a backend before it was stated).
   */
  effective_target_kw: number | null;
  /** The power level; `undefined` from a backend before it (the card then writes the tariff without it). */
  power_level?: PowerLevel | null;
  /** What the site counted of it, `null` without a level or where it cannot measure. */
  level_count?: LevelCount | null;
  /** What the plans do with the demand charge; `undefined` from a backend before it, `null` where nothing is measured. */
  plans?: DemandPlans | null;
}

/** The `grid_tariff.demand.plans` block: whether the plans keep the month's peaks low, and under what per part. */
export interface DemandPlans {
  /** `acting`, or `shadow`: the figures are shown only. */
  state: "acting" | "shadow";
  /** Why only shown: `no_ceiling`, `top_one`, `new_price`, `learning`; `null` while acting. */
  reason: string | null;
  /** When the plans start keeping the peaks low at the earliest, `null` without a priced part. */
  acts_from: string | null;
  /** Aligned with `components`: the level each part's counted hours are kept under this month. */
  keep_under_kw: (number | null)[];
}

/** The dashboard's `grid_tariff` block. */
export interface GridTariffBlock {
  entry_id: string;
  /** The electricity price's write counter, which a write names. */
  write_revision: number;
  transfer_percent: GridTariffFee;
  transfer_high: GridTariffFee;
  high_load_window: HighLoadWindow | null;
  /** `null` from a backend before the demand charge: the card then writes the tariff without it. */
  demand: DemandBlock | null;
  /**
   * The electricity supplier's markup on each bought kWh, before VAT (never `included`); `null` from a backend
   * before it, and the card then writes the tariff without it.
   */
  supplier_markup: GridTariffFee | null;
  /** What a sold kWh earns beyond spot, as paid out (no VAT, may be negative); `null` as `supplier_markup`. */
  sell_adjustment: GridTariffFee | null;
  /**
   * Whether anything is sold on this price (a site on it has a battery, a solar source or a measured export); `null`
   * when the backend does not say, which shows the sale figure as before.
   */
  sells: boolean | null;
  /** A fixed price for each sold kWh (a feed-in tariff, no VAT), in place of spot and the sale figure; `null` from a
   * backend before it, and the card then writes the tariff without it. */
  sell_fixed: GridTariffFee | null;
  /** The grid fee by time band (`null` for none, and from a backend before it): shown, not edited, by the card. */
  fee_bands: FeeBand[] | null;
  writable: boolean;
}

/** The days a fee band may name. */
export const FEE_BAND_DAYS = ["all", "weekdays", "mon_sat", "weekends", "saturday", "sunday"] as const;
export type FeeBandDays = (typeof FEE_BAND_DAYS)[number];

/** One band of the grid fee by time band (`pricing/tariff_schedule.py`): quarter hours "HH:MM" of the area's clock. */
export interface FeeBand {
  name: string;
  days: FeeBandDays;
  from_month: number;
  to_month: number;
  start: string;
  end: string;
  /** The grid fee in the band, the area's minor unit per kWh before VAT. */
  fee: number;
}

/** A camera or AI Task entity that can be chosen. */
export interface EntityChoice {
  entity_id: string;
  name: string;
  /** An AI Task entity's model, when Home Assistant names one (`null` otherwise, and for a camera). */
  model: string | null;
}

/** One of a car's reference pictures, as listed (never the picture itself). */
export interface ReferencePicture {
  kind: "day" | "night";
  taken_at: string;
  colour: boolean;
}

/** A car's reference pictures as Home Assistant lists them; an entry that is not one is left out. */
export function referencePictures(list: readonly unknown[]): ReferencePicture[] {
  return list.flatMap((entry) => {
    if (!isRecord(entry) || (entry.kind !== "day" && entry.kind !== "night") || typeof entry.taken_at !== "string") {
      return [];
    }
    return [{ kind: entry.kind, taken_at: entry.taken_at, colour: entry.colour === true }];
  });
}

/** What the plan made of the departure calendar (`state`); see `DepartureCalendarBlock`. */
export const DEPARTURE_CALENDAR_STATES = ["used", "daily", "date", "unavailable", "no_event", "off"] as const;
export type DepartureCalendarState = (typeof DEPARTURE_CALENDAR_STATES)[number];

/**
 * The `departure_calendar` block: the calendars Home Assistant has, and what the last calculation made of the chosen
 * one. `state` `null`: none chosen, or not calculated yet.
 */
export interface DepartureCalendarBlock {
  calendars: Array<{ entity_id: string; name: string }>;
  entity_id: string | null;
  state: DepartureCalendarState | null;
  /** The departure the calendar made the plan's (an instant), while `used`. */
  departure: string | null;
  /** The event's title, or `null` when an event only moved the daily departure to its next day. */
  summary: string | null;
  all_day: boolean;
  target_percent: number | null;
  target_kwh: number | null;
  /** Which of the event's targets the plan uses. */
  target_used: "percent" | "kwh" | null;
}

export interface CameraIdentification {
  cameras: EntityChoice[];
  ai_tasks: EntityChoice[];
  /** Per car at this charger, its reference pictures from the chosen camera, day first. */
  references: Record<string, ReferencePicture[]>;
}

/** The `identification` block: the open question (or how it was settled) and the candidates, likeliest first. */
export interface Identification {
  state: "waiting" | "asking" | "decided";
  method: string | null;
  vehicle_id: string | null;
  since: string | null;
  candidates: Array<{ vehicle_id: string; name: string; likely: boolean }>;
  /** What each car was judged by at the last look; only the verdict is read here (empty from an older backend). */
  evidence: Array<{ vehicle_id: string; verdict: string | null }>;
}

/** One of a car's identification sources: what is read (`null`: none, or not chosen yet) and what can be chosen. */
export interface IdentificationSource {
  entity_id: string | null;
  name: string | null;
  /** A person chose it; a chosen `null` is "none". */
  chosen: boolean;
  candidates: SourceChoice[];
  /** The plug source only: the car's other sensors a person may choose too (absent from an older backend). */
  others: SourceChoice[];
  /** The plug source only: what the read entity says now (`null`: none, or an older backend). */
  reading: SourceReading | null;
}

export interface SourceChoice {
  entity_id: string;
  name: string | null;
  /** The entity's current state text (`null`: not known, or an older backend). */
  state: string | null;
}

export type SourceReading = "plugged" | "unplugged" | "nothing";

export interface VehicleSources {
  plug: IdentificationSource;
  location: IdentificationSource;
}

export const CHARGE_BAR_BASES = ["target", "energy", "vehicle_limit", "open"] as const;
export type ChargeBarBasis = (typeof CHARGE_BAR_BASES)[number];

/**
 * The `progress` block (`api/charge_bar.py`): the share done (`percent`, `null` for the open bar), the
 * expected end, the power the charge runs at, and whether current flows (`moving`). Read leniently: a
 * key it does not know is ignored.
 */
export interface ChargeBarBlock {
  basis: ChargeBarBasis;
  percent: number | null;
  ends_at_ms: number | null;
  power_kw: number | null;
  power_source: string | null;
  moving: boolean;
  start_soc_percent: number | null;
  started_at_ms: number | null;
  delivered_kwh: number | null;
}

/** The `charger_priority` block: the selected priority, the choices and whether it can be written. */
export interface ChargerPriority {
  value: string;
  choices: string[];
  writable: boolean;
}

/**
 * `phases` is the smaller of `charger` (the wiring) and `vehicle` (the planned vehicle's onboard charger,
 * `null` with no vehicle); `limited_by` is `"vehicle"` when the car, not the wiring, sets it.
 */
export interface ChargingPhases {
  phases: 1 | 3;
  charger: 1 | 3;
  vehicle: 1 | 3 | null;
  limited_by: "vehicle" | null;
}

export interface PhaseDetection {
  source: string;
  confidence: string;
}

export interface Vehicle {
  id: string;
  name: string | null;
  soc_entity_id: string | null;
  capacity_kwh: number | null;
  capacity_source: "reported" | "stored" | null;
  consumption_kwh_per_10km: number | null;
  max_percent: number | null;
  soc_percent: number | null;
  /** The onboard charger's phases: 1 or 3 (three until told). */
  onboard_phases: 1 | 3;
  /** `1` when charges suggest the onboard charger is single-phase and nobody has answered yet. */
  suggested_onboard_phases: 1 | null;
  /** The car's plug sensor and tracker for identification; absent on an older backend. */
  identification?: VehicleSources;
  /** The car's own target percent, the same at every charger (`null`: never set); absent on an older backend. */
  target_percent?: number | null;
  /** The car's minimum charge level, 10-80 in steps of 5 (`null`: off); absent on an older backend. */
  min_percent?: number | null;
  /** What the car's own limit can be written to (`null`: unknown); absent on an older backend. */
  charge_limit_range?: ChargeLimitRange | null;
  /**
   * Whether SpotNav wakes the car for a reading at a charge's end (`null`: its integration offers no wake, so the
   * setting is not offered); absent on an older backend.
   */
  wake_for_reading?: boolean | null;
  /**
   * The battery size learned from charging while nobody states one (`null`: none, or a size is stated): a hint for
   * the battery size setting, never its value; absent on an older backend.
   */
  learned_capacity_kwh?: number | null;
}

/** The percents a car's own charge limit takes: `min`..`max` in steps of `step`. */
export interface ChargeLimitRange {
  min: number;
  max: number;
  step: number;
}

export interface Soc {
  value: number | null;
  age_s: number | null;
  source: "charger" | "vehicle" | null;
  estimated: boolean;
  target_percent: number | null;
  need_kwh: number | null;
  capacity_kwh: number | null;
  vehicle_name: string | null;
  vehicle_id: string | null;
  vehicles: Array<{ id: string; name: string }>;
  vehicle_max_percent: number | null;
  /** The limit the stored target is planned to: the car's own, or the target SpotNav raises it to. */
  target_max_percent: number | null;
  /** The highest SpotNav raises the car's own limit to for a target above it; `null` when it raises nothing. */
  raise_max_percent: number | null;
  /** The wall energy the battery still has room for (to the car's own limit, else 100 %), when known. */
  room_kwh: number | null;
  efficiency: number;
  missing: Array<"capacity" | "soc" | "vehicle">;
}

export interface ChargerCurrentRange {
  min_a: number;
  max_a: number;
  source: string;
  /** A charger given a power (a DC charger): the kW one ampere per phase is written as; absent for any other. */
  kw_per_a?: number;
}

export type DecodeFailure = "unsupported" | "malformed";

/**
 * The persisted pause record: three facts that must agree. Nothing is derived from the clock; whether
 * a pause is in force is the backend's control fact, not this object's expiry (an elapsed but
 * uncleared pause must stay showable).
 */
export interface Pause {
  choice: string | null;
  admitted_at: string | null;
  admitted_at_ms: number | null;
  expires_at: string | null;
  expires_at_ms: number | null;
  /** A manual pause (a person's Start or Stop): `start` or `stop`; `null` for every other pause. */
  action: string | null;
  /** A manual pause's plug-in: `plug_in` (the one the car is in) or `next_plug_in`; else `null`. */
  scope: string | null;
}

export interface StrategyRow {
  strategy: string;
  available: boolean;
  reason: string | null;
}

export interface Strategy {
  selected: string | null;
  rows: StrategyRow[];
}

/**
 * What the backend allows right now, on two independent axes; the card renders this and derives
 * nothing.
 *
 * `immediate` is a command to the charger (Start now / Stop); `automatic` is Auto's own execution
 * (pause / resume). `pause_choices` belongs only to the automatic `pause`. A single folded action
 * cannot express both, and deriving either from `live.charging`, plan rows or pause instants would
 * be a second rule disagreeing with the execution boundary.
 */
export interface Control {
  immediate_action: string;
  immediate_action_reason: string | null;
  automatic_action: string;
  automatic_action_reason: string | null;
  pause_choices: string[];
  pause: Pause | null;
  pause_blocks_execution: boolean;
  execution_error: string | null;
  can_act: boolean;
}

export type DecodeResult =
  | { ok: true; value: Dashboard }
  | { ok: false; failure: DecodeFailure };

/**
 * Whether the serializer emitted this key at all. An explicit `null` is a stated fact; an absent key
 * means the payload is not this contract, so every field the card reads must be present. Unknown
 * extra keys stay allowed (additive v1 fields).
 */
function has(source: Record<string, unknown>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(source, key);
}

function required(source: Record<string, unknown>, key: string): unknown {
  return has(source, key) ? source[key] : bad();
}

/** An ISO-8601 instant must state its offset; a naive timestamp describes no instant. */
const OFFSET_SUFFIX = /(?:Z|[+-]\d{2}:?\d{2})$/;

export const DURATION_TOLERANCE_MS = 1_000;

function booleanOrNull(source: Record<string, unknown>, key: string): boolean | null {
  const value = required(source, key);
  if (value === null) {
    return null;
  }
  return typeof value === "boolean" ? value : bad();
}

function stringListOrNull(source: Record<string, unknown>, key: string): string[] | null {
  const value = required(source, key);
  if (value === null) {
    return null;
  }
  if (!Array.isArray(value)) {
    return bad();
  }
  return value.map((entry) => (typeof entry === "string" ? entry : bad()));
}

function sectionOrNull<T>(
  source: Record<string, unknown>,
  key: string,
  decode: (value: Record<string, unknown>) => T,
): T | null {
  const value = required(source, key);
  return value === null ? null : decode(record(value));
}

function numberList(source: Record<string, unknown>, key: string): number[] {
  return arrayValue(source, key).map((entry) =>
    typeof entry === "number" && Number.isFinite(entry) ? entry : bad(),
  );
}

function instantMs(value: unknown): number {
  if (typeof value !== "string" || !OFFSET_SUFFIX.test(value)) {
    return bad();
  }
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : bad();
}

function instant(source: Record<string, unknown>, key: string): { text: string; ms: number } {
  const value = source[key];
  const ms = instantMs(value);
  return { text: value as string, ms };
}

export function isValidTimeZone(timeZone: string): boolean {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone });
    return true;
  } catch {
    return false;
  }
}

/**
 * Key guard: every key of the contract present; a key outside it is ignored (rejected only in the
 * tests' strict mode, see `contract.ts`).
 */
function exactKeys(source: Record<string, unknown>, keys: readonly string[]): void {
  presentKeys(source, keys);
  if (hasUnknownKeys(source, keys)) {
    bad();
  }
}

function presentKeys(source: Record<string, unknown>, keys: readonly string[]): void {
  for (const key of keys) {
    required(source, key);
  }
}


function decodeCapabilities(source: Record<string, unknown>): ChargerCapabilities {
  return {
    auto_price: booleanValue(source, "auto_price"),
    current_limit: booleanValue(source, "current_limit"),
    set_current: booleanValue(source, "set_current"),
    regulated_current: booleanValue(source, "regulated_current"),
    target_soc: booleanValue(source, "target_soc"),
    load_balancing: booleanValue(source, "load_balancing"),
    refresh_vehicle: booleanValue(source, "refresh_vehicle"),
    set_charge_limit: booleanValue(source, "set_charge_limit"),
    target_stop: booleanValue(source, "target_stop"),
  };
}

function decodeCharger(source: Record<string, unknown>): DashboardCharger {
  return {
    charger_id: text(source, "charger_id"),
    charger_name: textOrNull(source, "charger_name"),
    available: booleanValue(source, "available"),
    capabilities: decodeCapabilities(record(source.capabilities)),
  };
}

/**
 * Display-only here (the editor reads the canonical record), so an unreadable fiscal section
 * degrades to "no figures" instead of refusing the dashboard.
 */
export function decodeFiscal(raw: unknown): Fiscal | null {
  if (!isRecord(raw)) {
    return null;
  }
  const component = (value: unknown): FiscalComponent | null => {
    if (!isRecord(value) || typeof value["policy"] !== "string") {
      return null;
    }
    const effective = value["effective_value"];
    const unit = value["unit"];
    return {
      policy: value["policy"],
      effective: typeof effective === "number" && Number.isFinite(effective) ? effective : null,
      unit: typeof unit === "string" ? unit : null,
    };
  };
  const vat = component(raw["vat"]);
  const tax = component(raw["tax"]);
  const transfer = component(raw["transfer"]);
  return vat === null || tax === null || transfer === null ? null : { vat, tax, transfer };
}

const PLANNING_KEYS = [
  "state",
  "reason",
  "settings_revision",
  "generation",
  "calculated_at",
  "historical",
  "missing",
  "price_state",
  "price_identity",
  "today",
  "tomorrow",
  "execution_state",
  "execution_reason",
  "applied",
  "applied_identity",
  "pending_identity",
  "pending_attempt",
  "execution_paused",
  "price_wait",
  "publication_at",
  "must_buy_now_kwh",
] as const;

function decodePlanning(source: Record<string, unknown>): Planning {
  presentKeys(source, PLANNING_KEYS);
  return {
    state: textOrNull(source, "state"),
    reason: textOrNull(source, "reason"),
    settings_revision: numberOrNull(source, "settings_revision"),
    price_state: textOrNull(source, "price_state"),
    execution_state: textOrNull(source, "execution_state"),
    execution_reason: textOrNull(source, "execution_reason"),
    execution_paused: booleanOrNull(source, "execution_paused"),
    applied: booleanOrNull(source, "applied"),
    missing: stringListOrNull(source, "missing"),
    today: textOrNull(source, "today"),
    tomorrow: textOrNull(source, "tomorrow"),
    price_wait: textOrNull(source, "price_wait"),
    publication_at: textOrNull(source, "publication_at"),
    must_buy_now_kwh: numberOrNull(source, "must_buy_now_kwh"),
  };
}

const MARKET_KEYS = [
  "catalogue_state",
  "catalogue_fetched_at",
  "catalogue_attempt_error",
  "area_id",
  "area_name",
  "countries",
  "timezone",
  "currency",
  "major_unit",
  "minor_unit",
  "suggested_vat_percent",
  "suggested_tax",
  "suggested_grid_fee",
] as const;

function decodeMarket(source: Record<string, unknown>): DashboardMarket {
  presentKeys(source, MARKET_KEYS);
  const timezone = textOrNull(source, "timezone");
  if (timezone !== null && !isValidTimeZone(timezone)) {
    bad();
  }
  return {
    catalogue_state: textOrNull(source, "catalogue_state"),
    area_id: textOrNull(source, "area_id"),
    area_name: textOrNull(source, "area_name"),
    countries: stringListOrNull(source, "countries"),
    timezone,
    currency: textOrNull(source, "currency"),
    major_unit: textOrNull(source, "major_unit"),
    minor_unit: textOrNull(source, "minor_unit"),
    suggested_vat_percent: numberOrNull(source, "suggested_vat_percent"),
    source: priceSource(source["source"]),
  };
}

/**
 * An attribution, or `null`: display-only, so anything that is not a name and an http(s) address is
 * dropped rather than refusing the dashboard. A link the card renders must not be able to run anything.
 */
export function priceSource(raw: unknown): { name: string; url: string } | null {
  if (!isRecord(raw)) {
    return null;
  }
  const name = raw["name"];
  const url = raw["url"];
  if (typeof name !== "string" || name.trim() === "" || typeof url !== "string") {
    return null;
  }
  try {
    const parsed = new URL(url);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? { name, url } : null;
  } catch {
    return null;
  }
}

function decodeInterval(
  raw: unknown,
  timeZone: string | null,
  previous: PriceInterval | null,
): PriceInterval {
  const source = record(raw);
  const start = instant(source, "start");
  const end = instant(source, "end");
  const day = text(source, "day");
  const duration = numberValue(source, "duration_minutes");
  if (end.ms <= start.ms) {
    bad(); // an interval that does not advance is not an interval
  }
  if (!(duration > 0)) {
    bad();
  }
  if (Math.abs(end.ms - start.ms - duration * 60_000) > DURATION_TOLERANCE_MS) {
    bad(); // the stated resolution must describe the stated span
  }
  if (timeZone !== null && localDayKey(start.ms, timeZone) !== day) {
    bad(); // a row that claims another local day than its own start
  }
  if (previous !== null && start.ms <= previous.startMs) {
    bad(); // unique, chronological starts
  }
  if (previous !== null && start.ms < previous.endMs) {
    bad(); // and no overlap
  }
  return {
    start: start.text,
    startMs: start.ms,
    end: end.text,
    endMs: end.ms,
    day,
    duration_minutes: duration,
    raw_price: numberOrNull(source, "raw_price"),
    effective_price: numberOrNull(source, "effective_price"),
    proposal_planned: booleanValue(source, "proposal_planned"),
    installed_planned: booleanValue(source, "installed_planned"),
  };
}

const PRICES_KEYS = [
  "area_id",
  "state",
  "reason",
  "today",
  "tomorrow",
  "today_state",
  "tomorrow_state",
  "today_source",
  "tomorrow_source",
  "today_fetched_at",
  "tomorrow_fetched_at",
  "today_attempt_at",
  "tomorrow_attempt_at",
  "today_attempt_error",
  "tomorrow_attempt_error",
  "index_state",
  "index_revision",
  "waiting_for_tomorrow",
  "resolution_minutes",
  "resolutions_minutes",
  "priced_slots",
  "unpriced_slots",
  "unpriced",
  "interval_count",
  "intervals",
] as const;

function decodePrices(source: Record<string, unknown>, timeZone: string | null): Prices {
  presentKeys(source, PRICES_KEYS);
  const intervals: PriceInterval[] = [];
  let previous: PriceInterval | null = null;
  for (const raw of arrayValue(source, "intervals")) {
    const next = decodeInterval(raw, timeZone, previous);
    intervals.push(next);
    previous = next;
  }
  return {
    provider: priceProviderOrNull(source["provider"]),
    state: textOrNull(source, "state"),
    reason: textOrNull(source, "reason"),
    waiting_for_tomorrow: booleanOrNull(source, "waiting_for_tomorrow"),
    unpriced: booleanOrNull(source, "unpriced"),
    interval_count: numberValue(source, "interval_count"),
    priced_slots: numberOrNull(source, "priced_slots"),
    unpriced_slots: numberOrNull(source, "unpriced_slots"),
    resolution_minutes: numberOrNull(source, "resolution_minutes"),
    resolutions_minutes: numberList(source, "resolutions_minutes"),
    intervals,
  };
}

/**
 * `prices.provider`, read leniently: anything that is not the contract's shape is `null` (the section shows no
 * source line and no notice) rather than refusing the dashboard. The address is kept only when it is http(s).
 */
export function priceProviderOrNull(raw: unknown): PriceProvider | null {
  if (!isRecord(raw)) {
    return null;
  }
  try {
    exactKeys(raw, ["key", "name", "url", "notice"]);
    const key = textOrNull(raw, "key");
    const name = textOrNull(raw, "name");
    const url = textOrNull(raw, "url");
    const rawNotice = raw["notice"];
    let notice: PriceProvider["notice"] = null;
    if (rawNotice !== null) {
      const item = record(rawNotice);
      exactKeys(item, ["code", "params"]);
      const params: Record<string, string> = {};
      for (const [param, value] of Object.entries(record(item["params"]))) {
        params[param] = typeof value === "string" ? value : bad();
      }
      notice = { code: text(item, "code"), params };
    }
    const attribution = name !== null && url !== null ? priceSource({ name, url }) : null;
    return { key, name, url: attribution?.url ?? null, notice };
  } catch {
    return null;
  }
}

function decodePeriods(source: Record<string, unknown>): Period[] {
  const periods: Period[] = [];
  for (const raw of arrayValue(source, "periods")) {
    const entry = record(raw);
    const start = instant(entry, "start");
    const end = instant(entry, "end");
    if (end.ms <= start.ms) {
      bad();
    }
    periods.push({ start: start.text, startMs: start.ms, end: end.text, endMs: end.ms });
  }
  return periods.sort((left, right) => left.startMs - right.startMs);
}

function decodeProposal(source: Record<string, unknown>): Proposal {
  presentKeys(source, [
    "identity",
    "settings_revision",
    "periods",
    "amps",
    "phases",
    "power_kw",
    "requested_kwh",
    "planned_kwh",
    "cost",
    "distance_mil",
    "unpriced",
    "unpriced_slots",
    "priced_slots",
  ]);
  const cost = required(source, "cost");
  return {
    identity: textOrNull(source, "identity"),
    settings_revision: numberOrNull(source, "settings_revision"),
    periods: decodePeriods(source),
    amps: numberOrNull(source, "amps"),
    phases: numberOrNull(source, "phases"),
    unpriced: booleanValue(source, "unpriced"),
    unpriced_slots: numberOrNull(source, "unpriced_slots"),
    priced_slots: numberOrNull(source, "priced_slots"),
    planned_kwh: numberOrNull(source, "planned_kwh"),
    requested_kwh: numberOrNull(source, "requested_kwh"),
    cost:
      cost === null
        ? null
        : {
            value: numberValue(record(cost), "value"),
            currency: textOrNull(record(cost), "currency"),
          },
    distance_mil: numberOrNull(source, "distance_mil"),
    power_kw: numberOrNull(source, "power_kw"),
  };
}

function decodeInstalled(source: Record<string, unknown>): Installed {
  return {
    identity: textOrNull(source, "identity"),
    periods: decodePeriods(source),
    amps: numberOrNull(source, "amps"),
    phases: numberOrNull(source, "phases"),
    power_kw: numberOrNull(source, "power_kw"),
    active_period_index: numberOrNull(source, "active_period_index"),
  };
}

function decodeRelation(source: Record<string, unknown>): Relation {
  presentKeys(source, ["applied", "applied_identity", "pending_identity"]);
  return {
    applied: booleanOrNull(source, "applied"),
    applied_identity: textOrNull(source, "applied_identity"),
    pending_identity: textOrNull(source, "pending_identity"),
  };
}

/**
 * `serialize_plan()` always emits these keys. `proposal` and `installed` are nullable but required:
 * read through `required()` so a missing key is not mistaken for a real `null`.
 */
const PLAN_KEYS = [
  "proposal",
  "installed",
  "relation",
  "delivered_kwh",
  "remaining_kwh",
] as const;

function decodePlan(source: Record<string, unknown>): Plan {
  presentKeys(source, PLAN_KEYS);
  const proposal = required(source, "proposal");
  const installed = required(source, "installed");
  return {
    proposal: proposal === null ? null : decodeProposal(record(proposal)),
    installed: installed === null ? null : decodeInstalled(record(installed)),
    relation: decodeRelation(record(required(source, "relation"))),
    delivered_kwh: numberOrNull(source, "delivered_kwh"),
    remaining_kwh: numberOrNull(source, "remaining_kwh"),
  };
}

function decodeLive(source: Record<string, unknown>): Live {
  return {
    charging: booleanOrNull(source, "charging"),
    schedule_active: booleanOrNull(source, "schedule_active"),
    requested_current_a: numberOrNull(source, "requested_current_a"),
    setpoint_current_a: numberOrNull(source, "setpoint_current_a"),
    measured_current_a: numberOrNull(source, "measured_current_a"),
  };
}

const PAUSE_CHOICES = ["next_period", "until_tomorrow", "until_resumed"] as const;
/** Every choice a stored pause may carry: the ones a person picks, and `manual` (a person's Start or Stop). */
export const STORED_PAUSE_CHOICES = [...PAUSE_CHOICES, "manual"] as const;
const MANUAL_ACTIONS = ["start", "stop"] as const;
const MANUAL_SCOPES = ["plug_in", "next_plug_in"] as const;

const STRATEGIES = ["cheapest", "solar", "hybrid"] as const;
const UNAVAILABLE_STRATEGIES = ["solar", "hybrid"] as const;

/**
 * Closed set of reasons the two capability placeholders may carry; an unknown one is malformed
 * because the card could not translate it.
 */
const STRATEGY_REASONS = [
  "needs_solar_surplus_measurement",
  "needs_solar_and_price_control",
  "needs_total_grid_power",
] as const;

/**
 * Closed vocabularies of the two axes. The immediate axis knows no pause; the automatic axis never
 * names start/stop. Separate sets so one axis's word on the other is malformed rather than a button
 * the boundary would refuse.
 */
const IMMEDIATE_ACTIONS = [ACTION_START, ACTION_STOP, "none"] as const;
const AUTOMATIC_ACTIONS = [ACTION_PAUSE, ACTION_RESUME, "none"] as const;

/**
 * Reasons each axis may carry when it has no action. The immediate axis is blind to planning; the
 * automatic axis speaks the planning record's whole vocabulary. A reason from the wrong axis is
 * malformed.
 */
const IMMEDIATE_REASONS = ["no_settings", "action_pending"] as const;
const AUTOMATIC_REASONS = [
  "no_settings",
  "pause_unsettled",
  "pause_clear_failed",
  "action_pending",
] as const;

function instantOrNull(source: Record<string, unknown>, key: string): [string | null, number | null] {
  const value = required(source, key);
  if (value === null) {
    return [null, null];
  }
  if (typeof value !== "string" || !OFFSET_SUFFIX.test(value)) {
    return bad();
  }
  const milliseconds = Date.parse(value);
  if (Number.isNaN(milliseconds)) {
    return bad();
  }
  return [value, milliseconds];
}

function enumOrNull<T extends string>(
  source: Record<string, unknown>,
  key: string,
  allowed: readonly T[],
): T | null {
  const value = required(source, key);
  if (value === null) {
    return null;
  }
  if (typeof value !== "string" || !(allowed as readonly string[]).includes(value)) {
    return bad();
  }
  return value as T;
}

/**
 * One pause observation: exactly three keys, in a combination that could describe a real intent.
 * Mirrors the store's `PauseIntent` validation: no pause is three nulls, `until_resumed` has no
 * expiry, a timed choice carries one. Whether it is paused is the control block's answer, not
 * `expires_at`.
 */
function decodePause(source: Record<string, unknown>): Pause {
  const manual = source["choice"] === "manual";
  exactKeys(source, manual ? ["choice", "admitted_at", "expires_at", "action", "scope"] : ["choice", "admitted_at", "expires_at"]);
  const choice = enumOrNull(source, "choice", STORED_PAUSE_CHOICES);
  const action = manual ? enumOrNull(source, "action", MANUAL_ACTIONS) : null;
  const scope = manual ? enumOrNull(source, "scope", MANUAL_SCOPES) : null;
  if (manual && (action === null || scope === null)) {
    return bad();
  }
  const [admittedAt, admittedAtMs] = instantOrNull(source, "admitted_at");
  const [expiresAt, expiresAtMs] = instantOrNull(source, "expires_at");
  if (choice === null) {
    if (admittedAt !== null || expiresAt !== null) {
      return bad();
    }
    return {
      choice,
      admitted_at: null,
      admitted_at_ms: null,
      expires_at: null,
      expires_at_ms: null,
      action: null,
      scope: null,
    };
  }
  // The admission instant is optional: a pause may exist without a known start, and the browser must
  // not invent one. A timed pause needs an end instant, and cannot end before it was admitted.
  // Until resumed and a manual pause have no expiry (the plug-in session ends a manual one).
  if (choice === "until_resumed" || manual ? expiresAt !== null : expiresAt === null) {
    return bad();
  }
  if (admittedAtMs !== null && expiresAtMs !== null && expiresAtMs <= admittedAtMs) {
    return bad();
  }
  return {
    choice,
    admitted_at: admittedAt,
    admitted_at_ms: admittedAtMs,
    expires_at: expiresAt,
    expires_at_ms: expiresAtMs,
    action,
    scope,
  };
}

function decodeStrategyRow(source: Record<string, unknown>): StrategyRow {
  exactKeys(source, ["strategy", "available", "reason"]);
  const strategy = enumOrNull(source, "strategy", STRATEGIES);
  const available = booleanValue(source, "available");
  const reason = textOrNull(source, "reason");
  if (strategy === null) {
    return bad();
  }
  // A row is either on with nothing to explain, or a placeholder that is off and says why.
  // A reason goes with "not available", except the one that says this site cannot tell import from export.
  if (available && reason !== null && reason !== "site_direction_unknown") {
    return bad();
  }
  if (
    !available &&
    (reason === null ||
      !(STRATEGY_REASONS as readonly string[]).includes(reason) ||
      !(UNAVAILABLE_STRATEGIES as readonly string[]).includes(strategy))
  ) {
    return bad();
  }
  return { strategy, available, reason };
}

function decodeStrategy(source: Record<string, unknown>): Strategy {
  exactKeys(source, ["selected", "available"]);
  const selected = enumOrNull(source, "selected", STRATEGIES);
  const rows = arrayValue(source, "available").map((row) => decodeStrategyRow(record(row)));
  const seen = new Set<string>();
  for (const row of rows) {
    if (seen.has(row.strategy)) {
      return bad();
    }
    seen.add(row.strategy);
  }
  // The selected strategy's row must say it is on. Several rows may be available at once, so only
  // that `selected` is one of them is checked, and nothing may claim availability when nothing is
  // selected.
  const enabled = rows.filter((row) => row.available).map((row) => row.strategy);
  if (selected === null ? enabled.length !== 0 : !enabled.includes(selected)) {
    return bad();
  }
  return { selected, rows };
}

function decodeControl(source: Record<string, unknown>): Control {
  exactKeys(source, [
    "immediate_action",
    "immediate_action_reason",
    "automatic_action",
    "automatic_action_reason",
    "pause_choices",
    "pause",
    "pause_blocks_execution",
    "execution_error",
    "can_act",
  ]);
  const immediate = enumOrNull(source, "immediate_action", IMMEDIATE_ACTIONS);
  const automatic = enumOrNull(source, "automatic_action", AUTOMATIC_ACTIONS);
  if (immediate === null || automatic === null) {
    return bad();
  }
  const immediateReason = enumOrNull(source, "immediate_action_reason", IMMEDIATE_REASONS);
  const automaticReason = enumOrNull(source, "automatic_action_reason", AUTOMATIC_REASONS);
  // An actionable axis has no reason, and `none` always has one.
  if (immediate === "none" ? immediateReason === null : immediateReason !== null) {
    return bad();
  }
  if (automatic === "none" ? automaticReason === null : automaticReason !== null) {
    return bad();
  }
  const choices: string[] = arrayValue(source, "pause_choices").map((value) => {
    if (typeof value !== "string" || !(PAUSE_CHOICES as readonly string[]).includes(value)) {
      return bad();
    }
    return value;
  });
  if (new Set(choices).size !== choices.length) {
    return bad();
  }
  // Only the automatic pause offers choices; an immediate `stop` carries none.
  if (automatic !== ACTION_PAUSE && choices.length > 0) {
    return bad();
  }
  const blocks = booleanValue(source, "pause_blocks_execution");
  const rawPause = required(source, "pause");
  const pause = rawPause === null ? null : decodePause(record(rawPause));
  if (pause === null) {
    // Missing observation is itself the fact only in the no-settings state: neither axis names an
    // action, nothing is blocked or to choose, and there is no execution failure.
    if (
      immediate !== "none" ||
      immediateReason !== "no_settings" ||
      automatic !== "none" ||
      automaticReason !== "no_settings" ||
      blocks ||
      choices.length > 0
    ) {
      return bad();
    }
  } else if (blocks !== (pause.choice !== null)) {
    // The gate and the record are two views of `pause.admitted`: they must agree.
    return bad();
  }
  if (automaticReason === "pause_clear_failed" && (pause === null || pause.choice === null)) {
    // An elapsed-but-uncleared pause is a persisted pause whose clearing write failed; without one
    // there is nothing that failed.
    return bad();
  }
  return {
    immediate_action: immediate,
    immediate_action_reason: immediateReason,
    automatic_action: automatic,
    automatic_action_reason: automaticReason,
    pause_choices: choices,
    pause,
    pause_blocks_execution: blocks,
    execution_error: textOrNull(source, "execution_error"),
    can_act: booleanValue(source, "can_act"),
  };
}

const SOLAR_STRATEGY_STATE_KEYS = [
  "state",
  "reason",
  "available_w",
  "requested_a",
  "priority_effective",
] as const;

const HYBRID_STRATEGY_STATE_KEYS = [
  "state",
  "reason",
  "grid_kwh",
  "credit_kwh",
  "slack_kwh",
  "plan_window_active",
  "forecast_configured",
] as const;

/**
 * The `strategy_state`, checked against the sibling `selected` strategy.
 *
 * The wire has no discriminant: the value's shape must agree with `selected` (`null` for `cheapest`
 * and no settings record, solar shape for `solar`, hybrid shape for `hybrid`). Any disagreement is
 * refused like every other cross-field contradiction.
 */
function decodeStrategyState(
  root: Record<string, unknown>,
  selected: string | null,
): StrategyState | null {
  const raw = required(root, "strategy_state");
  if (selected !== "solar" && selected !== "hybrid") {
    return raw === null ? null : bad();
  }
  if (raw === null) {
    return bad();
  }
  const value = record(raw);
  if (selected === "solar") {
    exactKeys(value, SOLAR_STRATEGY_STATE_KEYS);
    return {
      kind: "solar",
      state: text(value, "state"),
      reason: textOrNull(value, "reason"),
      available_w: numberOrNull(value, "available_w"),
      requested_a: numberOrNull(value, "requested_a"),
      priority_effective: textOrNull(value, "priority_effective"),
    };
  }
  exactKeys(value, HYBRID_STRATEGY_STATE_KEYS);
  return {
    kind: "hybrid",
    state: text(value, "state"),
    reason: textOrNull(value, "reason"),
    grid_kwh: numberOrNull(value, "grid_kwh"),
    credit_kwh: numberOrNull(value, "credit_kwh"),
    slack_kwh: numberOrNull(value, "slack_kwh"),
    plan_window_active: booleanValue(value, "plan_window_active"),
    forecast_configured: booleanValue(value, "forecast_configured"),
  };
}

const SOLAR_PRIORITIES = ["car_first", "battery_first"] as const;

function decodeSolarForecastChoice(source: Record<string, unknown>): SolarForecastChoice {
  exactKeys(source, ["id", "title"]);
  return { id: text(source, "id"), title: text(source, "title") };
}

/**
 * The `site` section beside `load_balancing`. Exact keys throughout; ids and titles are opaque wire
 * text the card never interprets.
 */
/**
 * Exported for `site-settings.ts`: `spotnav/update_site_settings` answers with the same `site` shape,
 * so one decoder serves both.
 */
export function decodeSite(source: Record<string, unknown>): Site {
  exactKeys(source, [
    "name",
    "charger_count",
    "solar_priority",
    "solar_forecast",
    "active_control",
    "writable",
  ]);
  const priority = enumOrNull(source, "solar_priority", SOLAR_PRIORITIES);
  if (priority === null) {
    return bad();
  }
  const forecast = record(required(source, "solar_forecast"));
  exactKeys(forecast, ["selected", "choices"]);
  const selectedIds = arrayValue(forecast, "selected").map((entry) =>
    typeof entry === "string" ? entry : bad(),
  );
  const choices = arrayValue(forecast, "choices").map((entry) => decodeSolarForecastChoice(record(entry)));
  const choiceIds = new Set(choices.map((choice) => choice.id));
  if (new Set(choiceIds).size !== choices.length || selectedIds.some((id) => !choiceIds.has(id))) {
    return bad();
  }
  const activeControl = record(required(source, "active_control"));
  exactKeys(activeControl, ["available", "enabled", "reason", "direction_hint", "writable"]);
  const available = booleanValue(activeControl, "available");
  const reason = textOrNull(activeControl, "reason");
  const directionHint = enumOrNull(activeControl, "direction_hint", DIRECTION_HINTS);
  // A hint only goes with the reason it refines.
  if (directionHint !== null && reason !== "site_direction_unknown") {
    return bad();
  }
  // A reason goes with "not available", except the one that says this site cannot tell import from export.
  if (available && reason !== null && reason !== "site_direction_unknown") {
    return bad();
  }
  return {
    name: text(source, "name"),
    charger_count: numberValue(source, "charger_count"),
    solar_priority: priority,
    solar_forecast: { selected: selectedIds, choices },
    active_control: {
      available,
      enabled: booleanValue(activeControl, "enabled"),
      reason,
      direction_hint: directionHint,
      writable: booleanValue(activeControl, "writable"),
    },
    writable: booleanValue(source, "writable"),
  };
}


export type StatusTone = "normal" | "notice" | "blocking";
export const STATUS_TONES: readonly StatusTone[] = ["normal", "notice", "blocking"];

export type StatusParam = string | number | boolean | string[] | null;

type StatusParamKind =
  "text" | "textOrNull" | "instant" | "instantOrNull" | "number" | "numberOrNull" | "int" | "boolean" | "codes" | "choiceOrNull";

/**
 * Every status code Home Assistant composes (`status_compose.STATUS_CODES`), with its tone and typed
 * params. `test/issue-codes.test.ts` holds this table to the backend's emitted-codes fixture; a code
 * outside it is refused by the decoder.
 */
export const STATUS_CODE_TABLE = {
  starting_up: ["normal", {}],
  identifying_vehicle: ["normal", {}],
  asking_vehicle: ["normal", {}],
  guest_planned: ["normal", { kwh: "number", departure: "instantOrNull" }],
  guest_done: ["normal", {}],
  charger_unavailable: ["blocking", { problem: "textOrNull", entity: "textOrNull" }],
  charger_ignores_stop: ["blocking", {}],
  price_data_invalid: ["blocking", { reason: "textOrNull" }],
  price_data_unavailable: ["blocking", { reason: "textOrNull" }],
  settings_incomplete: ["notice", { reason: "textOrNull", missing: "codes" }],
  solar_unavailable: ["blocking", {}],
  target_soc_unknown: ["blocking", { missing: "codes" }],
  price_horizon_missing: ["blocking", {}],
  planning_unavailable: ["blocking", { reason: "textOrNull" }],
  planning_error: ["blocking", { reason: "textOrNull" }],
  paused: ["normal", { until: "instantOrNull", choice: "choiceOrNull", action: "textOrNull", ends: "textOrNull" }],
  stop_unplug_unseen: ["normal", {}],
  stop_rests: ["normal", {}],
  charging_now: ["normal", { until: "instantOrNull" }],
  topping_off: ["normal", { until: "instant" }],
  left_on_full: ["normal", {}],
  charging_after_departure: [
    "normal",
    { target: "numberOrNull", level: "numberOrNull", until: "instant", kwh: "numberOrNull", requested_kwh: "numberOrNull" },
  ],
  not_reached_after_departure: [
    "normal",
    { target: "numberOrNull", level: "numberOrNull", kwh: "numberOrNull", requested_kwh: "numberOrNull" },
  ],
  charging_without_prices: ["notice", {}],
  waiting_for_publication: ["normal", { publication_at: "instantOrNull" }],
  waiting_for_history: ["normal", { weekday: "int", percent: "int", weeks: "int" }],
  buying_before_publication: ["normal", { kwh: "number" }],
  auto_planned: ["normal", { start: "instant" }],
  auto_installed: ["normal", { start: "instant" }],
  proposal_pending: ["normal", { installs_at: "instantOrNull", waits_for: "textOrNull" }],
  waiting_for_tomorrow: ["normal", {}],
  no_plan: ["normal", {}],
  nothing_to_charge: ["normal", {}],
  waiting_for_vehicle_update: ["normal", {}],
  car_ended_waiting: ["normal", { soc_percent: "numberOrNull", estimated: "boolean" }],
  car_ended_done: ["normal", { until: "instant" }],
  plan_energy: ["normal", { kwh: "number" }],
  plan_cost: ["normal", { amount_minor: "int", currency: "text" }],
  plan_saving: ["normal", { amount_minor: "int", currency: "text" }],
  plan_distance: ["normal", { mil: "number" }],
  solar_charging: ["normal", { requested_a: "numberOrNull" }],
  solar_charging_one_phase: ["normal", { requested_a: "numberOrNull" }],
  solar_arming: ["normal", {}],
  solar_disarming: ["normal", {}],
  solar_no_reading_stopped: ["normal", {}],
  solar_no_reading_waiting: ["normal", {}],
  solar_waiting_for_sun: ["normal", {}],
  solar_own_regulation: ["normal", {}],
  solar_own_regulation_refused: ["notice", {}],
  solar_vehicle_full: ["normal", {}],
  solar_no_car: ["normal", {}],
  solar_no_car_surplus: ["normal", { surplus_kw: "numberOrNull" }],
  solar_car_stopped: ["normal", { time: "instantOrNull" }],
  solar_no_grid_power: ["notice", { entity: "textOrNull", entity_name: "textOrNull" }],
  solar_battery_unreadable: ["notice", { entity: "textOrNull", entity_name: "textOrNull" }],
  solar_charger_current_missing: [
    "notice",
    { entity: "textOrNull", entity_name: "textOrNull", integration: "textOrNull", sensors: "textOrNull" },
  ],
  solar_site_incomplete: ["normal", { phases: "codes" }],
  solar_unknown: ["normal", {}],
  solar_forecast: ["normal", { kwh: "number", start: "instant", end: "instant" }],
  hybrid_grid: [
    "normal",
    {
      grid_kwh: "number",
      credit_kwh: "numberOrNull",
      window_start: "instantOrNull",
      window_end: "instantOrNull",
      sun_start: "instantOrNull",
      sun_end: "instantOrNull",
    },
  ],
  hybrid_no_forecast: ["normal", {}],
  hybrid_no_price_data: ["normal", {}],
  hybrid_satisfied: ["normal", {}],
  sun_past_target: ["normal", { percent: "number" }],
  hybrid_unknown: ["normal", {}],
  settings_suggested: ["normal", { fields: "codes" }],
  target_reached: [
    "normal",
    { soc_percent: "number", basis: "text", reading_age_s: "numberOrNull", stopped_at: "instantOrNull" },
  ],
  target_unverifiable: ["notice", { reason: "text" }],
  soc_unreadable: [
    "notice",
    {
      basis: "textOrNull",
      soc_percent: "numberOrNull",
      read_at: "instantOrNull",
      integration: "textOrNull",
      problem: "textOrNull",
    },
  ],
  price_data_stale: ["notice", { reason: "textOrNull" }],
  price_data_degraded: ["notice", { reason: "textOrNull" }],
  unpriced: ["notice", {}],
  balancing_paused: ["normal", { retry_at: "instantOrNull", cause: "textOrNull" }],
  import_target_paused: [
    "normal",
    {
      until: "instant",
      target_kw: "number",
      house_over: "boolean",
      set_kw: "number",
      releasable: "boolean", release_until: "instantOrNull", release_peak_kw: "numberOrNull",
    },
  ],
  import_target_held: [
    "normal",
    {
      limit_a: "numberOrNull",
      target_kw: "number",
      hour_kw: "number",
      set_kw: "number",
      releasable: "boolean", release_until: "instantOrNull", release_peak_kw: "numberOrNull",
    },
  ],
  import_target_house_over: ["normal", { target_kw: "number", set_kw: "number" }],
  import_target_released: ["normal", { target_kw: "number", departure: "instantOrNull", automatic: "boolean" }],
  import_target_at_risk: [
    "notice",
    {
      departure: "instant",
      missing_kwh: "number",
      target_kw: "number",
      set_kw: "number",
      releasable: "boolean", release_until: "instantOrNull", release_peak_kw: "numberOrNull",
    },
  ],
  load_balancing_limited: ["notice", { limit_a: "numberOrNull", phase: "textOrNull", cause: "textOrNull" }],
  load_balancing_unavailable: ["notice", {}],
  fuse_exceeded_lb_off: ["notice", { phase: "text", peak_a: "number", fuse_a: "number" }],
  held_by_charger: ["notice", {}],
  car_start_made: ["normal", {}],
  car_refuses: ["notice", { soc_percent: "numberOrNull", target: "numberOrNull", since: "instantOrNull" }],
  start_not_taken: ["notice", {}],
  charger_circuit_limited: ["notice", { limit_a: "number" }],
  charger_disabled: ["notice", { entity: "textOrNull", entity_name: "textOrNull" }],
  charger_own_mode: [
    "notice",
    {
      entity: "text",
      label: "text",
      state: "text",
      value: "textOrNull",
      entity_name: "text",
      state_name: "text",
      value_name: "textOrNull",
    },
  ],
  held_until_window: ["normal", { time: "instant" }],
  hold_overridden: ["notice", {}],
  need_limited_by_room: ["normal", { kwh: "number" }],
  filling_to_limit: ["normal", { kwh: "number" }],
  fill_room_unknown: ["notice", { kwh: "number" }],
  battery_size_learned: ["normal", { kwh: "number" }],
  charging_to_vehicle_limit: ["normal", { percent: "number" }],
  min_soc_charging: ["normal", { percent: "number" }],
  remaining_need_estimated: ["notice", { kwh: "number", basis: "text" }],
  site_measurement_problem: [
    "notice",
    { no_value_phases: "codes", no_value_entities: "codes", stale_phases: "codes", max_age_s: "numberOrNull" },
  ],
  site_meter_unavailable: ["notice", { entities: "codes", cause: "text", entity_names: "codes" }],
  site_current_negative: ["notice", { phases: "codes" }],
  duplicate_charger: ["notice", { other: "text" }],
  departure_shortfall: [
    "notice",
    { kwh: "numberOrNull", requested_kwh: "numberOrNull", soc_percent: "numberOrNull", departure: "instantOrNull" },
  ],
} as const satisfies Record<string, readonly [StatusTone, Record<string, StatusParamKind>]>;

export type StatusCode = keyof typeof STATUS_CODE_TABLE;

export interface StatusLine {
  code: StatusCode;
  params: Readonly<Record<string, StatusParam>>;
}

/** The `starting_up` block: what is still awaited right after the integration loaded. */
export interface StartingUp {
  active: boolean;
  until: string | null;
  waiting_for: string[];
}

export interface Status {
  tone: StatusTone;
  lines: StatusLine[];
}

function decodeStatusParam(source: Record<string, unknown>, key: string, kind: StatusParamKind): StatusParam {
  switch (kind) {
    case "text":
      return text(source, key);
    case "textOrNull":
      return textOrNull(source, key);
    case "instant": {
      const [iso] = instantOrNull(source, key);
      return iso ?? bad();
    }
    case "instantOrNull":
      return instantOrNull(source, key)[0];
    case "number":
      return numberValue(source, key);
    case "numberOrNull":
      return numberOrNull(source, key);
    case "int": {
      const value = numberValue(source, key);
      return Number.isInteger(value) ? value : bad();
    }
    case "boolean":
      return booleanValue(source, key);
    case "choiceOrNull":
      return enumOrNull(source, key, STORED_PAUSE_CHOICES);
    case "codes":
      return arrayValue(source, key).map((entry) => (typeof entry === "string" ? entry : bad()));
  }
}

function decodeStatus(source: Record<string, unknown>): Status {
  exactKeys(source, ["tone", "lines"]);
  const tone = text(source, "tone");
  if (!(STATUS_TONES as readonly string[]).includes(tone)) {
    return bad();
  }
  let blocking = false;
  const lines = arrayValue(source, "lines").map((raw): StatusLine => {
    const line = record(raw);
    exactKeys(line, ["code", "params"]);
    const code = text(line, "code");
    if (!Object.prototype.hasOwnProperty.call(STATUS_CODE_TABLE, code)) {
      return bad();
    }
    const [lineTone, kinds] = STATUS_CODE_TABLE[code as StatusCode] as readonly [StatusTone, Record<string, StatusParamKind>];
    const params = record(line.params);
    exactKeys(params, Object.keys(kinds));
    blocking ||= lineTone === "blocking";
    return {
      code: code as StatusCode,
      params: Object.fromEntries(
        Object.entries(kinds).map(([key, kind]) => [key, decodeStatusParam(params, key, kind)]),
      ),
    };
  });
  // A blocking line under any other tone contradicts itself: refused, not reconciled.
  if (blocking !== (tone === "blocking")) {
    return bad();
  }
  return { tone: tone as StatusTone, lines };
}

/**
 * Decode one dashboard answer. A wrong `api_version` is `unsupported`; anything else that does not
 * fit is `malformed`. Neither carries payload text or an exception message.
 */
export function decodeDashboard(raw: unknown): DecodeResult {
  try {
    const root = isRecord(raw) ? raw : bad();
    const version = root.api_version;
    if (typeof version !== "number" || !Number.isFinite(version)) {
      return { ok: false, failure: "malformed" };
    }
    if (version !== API_VERSION) {
      return { ok: false, failure: "unsupported" };
    }
    exactKeys(
      Object.fromEntries(Object.entries(root).filter(([key]) => !(OPTIONAL_DASHBOARD_KEYS as readonly string[]).includes(key))),
      DASHBOARD_KEYS,
    );
    const market = sectionOrNull(root, "market", decodeMarket);
    const timeZone = market?.timezone ?? null;
    const strategy = decodeStrategy(record(required(root, "strategy")));
    const settings = required(root, "settings");
    return {
      ok: true,
      value: {
        api_version: 1,
        generated_at: textOrNull(root, "generated_at"),
        charger: decodeCharger(record(root.charger)),
        settings: settings === null ? null : decodeSettingsRecord(settings),
        fiscal: decodeFiscal(root["fiscal"]),
        planning: sectionOrNull(root, "planning", decodePlanning),
        market,
        prices: decodePrices(record(required(root, "prices")), timeZone),
        plan: decodePlan(record(required(root, "plan"))),
        live: decodeLive(record(required(root, "live"))),
        strategy,
        strategy_options: strategyOptions(root),
        strategy_state: decodeStrategyState(root, strategy.selected),
        control: decodeControl(record(required(root, "control"))),
        charge_progress: progressOrNull(root),
        site: sectionOrNull(root, "site", decodeSite),
        current_range: currentRangeOrNull(root),
        soc: socOrNull(root),
        vehicles: arrayValue(root, "vehicles").map(decodeVehicle),
        target_vehicle_id: textOrNull(root, "target_vehicle_id"),
        charging_phases: sectionOrNull(root, "charging_phases", decodeChargingPhases),
        detected_phases: detectedPhases(root),
        phase_detection: decodePhaseDetection(record(required(root, "phase_detection"))),
        chargers: arrayValue(root, "chargers").map((entry) => {
          const item = record(entry);
          exactKeys(item, ["id", "name"]);
          return { id: text(item, "id"), name: text(item, "name") };
        }),
        status: decodeStatus(record(required(root, "status"))),
        connection: connectionOrNull(root),
        starting_up: startingUpOrNull(root),
        charger_priority: chargerPriorityOrNull(root),
        identification: identificationOrNull(root),
        vehicle_choices: vehicleChoicesOf(root),
        progress: chargeBarOrNull(root),
        camera_identification: cameraIdentificationOrNull(root),
        departure_calendar: departureCalendarOrNull(root.departure_calendar),
        price_source: priceSourceOrNull(root),
        grid_tariff: gridTariffOrNull(root),
        setup: setupOrNull(root),
        guest: guestOrNull(root.guest),
        sun: sunOrNull(root.sun),
        does_not_fit: doesNotFitOrNull(root.does_not_fit),
      },
    };
  } catch {
    return { ok: false, failure: "malformed" };
  }
}

const DASHBOARD_KEYS = [
  "api_version",
  "generated_at",
  "charger",
  "settings",
  "fiscal",
  "planning",
  "market",
  "prices",
  "plan",
  "live",
  "strategy",
  "strategy_options",
  "strategy_state",
  "control",
  "charge_progress",
  "site",
  "current_range",
  "soc",
  "vehicles",
  "target_vehicle_id",
  "charging_phases",
  "detected_phases",
  "phase_detection",
  "chargers",
  "status",
  // The setup in words, for a client other than this card (which builds the same lines from the
  // entity configuration); accepted and not read.
  "summary",
] as const;

/**
 * Keys a client may find on the dashboard that a backend of the same version may also leave out:
 * `sessions_summary` (this and last month's charge sessions, for a client that wants them there)
 * is accepted and never read (the card's History view asks `spotnav/get_sessions`). `charger_priority`
 * is read tolerantly for the settings overview; the card edits it in the entity configuration.
 */
const OPTIONAL_DASHBOARD_KEYS = [
  "sessions_summary",
  "connection",
  "starting_up",
  "charger_priority",
  "progress",
  "identification",
  "vehicle_choices",
  "camera_identification",
  "departure_calendar",
  // The notifier's count of the plans it told, for the app's background check: accepted and never read.
  "plan_notice",
  "price_source",
  "setup",
  "grid_tariff",
  "guest",
  "sun",
  "does_not_fit",
] as const;

/** The `sun` block, or `null` when it is missing or unreadable: the chart then draws no sun and offers no choice. */
export function sunOrNull(value: unknown): SunBlock | null {
  if (!isRecord(value)) {
    return null;
  }
  try {
    exactKeys(value, ["hours", ...("quarters" in value ? ["quarters"] : []), ...("peak_kw" in value ? ["peak_kw"] : [])]);
    const peakKw = "peak_kw" in value ? numberValue(value, "peak_kw") : null;
    if (peakKw !== null && peakKw <= 0) {
      return bad();
    }
    const quarters = ("quarters" in value ? arrayValue(value, "quarters") : []).map((entry) => {
      const item = record(entry);
      exactKeys(item, ["start", "kw"]);
      const kw = numberValue(item, "kw");
      if (kw < 0) {
        return bad();
      }
      return { startMs: instantMs(item["start"]), kw };
    });
    if (quarters.length > 96) {
      return bad();
    }
    const hours = arrayValue(value, "hours").map((entry) => {
      const item = record(entry);
      exactKeys(item, ["start", "kw", "measured"]);
      const kw = numberValue(item, "kw");
      if (kw < 0) {
        return bad();
      }
      return { startMs: instantMs(item["start"]), kw, measured: booleanValue(item, "measured") };
    });
    return {
      hours: hours.sort((left, right) => left.startMs - right.startMs),
      quarters: quarters.sort((left, right) => left.startMs - right.startMs),
      peakKw,
    };
  } catch {
    return null;
  }
}

/** A `guest` block (the dashboard's, or `spotnav/update_guest`'s answer), or `null` when it is missing or unreadable:
 * the card then offers no guest car. */
export function guestOrNull(value: unknown): GuestBlock | null {
  if (!isRecord(value)) {
    return null;
  }
  try {
    exactKeys(value, ["active", "amount_kwh", "first"]);
    const amount = value.amount_kwh;
    if (typeof amount !== "number" || !Number.isFinite(amount) || amount <= 0) {
      return bad();
    }
    return { active: booleanValue(value, "active"), amount_kwh: amount, first: booleanValue(value, "first") };
  } catch {
    return null;
  }
}

/** The `setup` block, or `null` when it is missing or unreadable: the card then lists nothing to set up. */
function setupOrNull(root: Record<string, unknown>): SetupBlock | null {
  const value = root.setup;
  if (!isRecord(value)) {
    return null;
  }
  try {
    exactKeys(value, ["items"]);
    const items = arrayValue(value, "items").map((entry) => {
      const item = record(entry);
      const writes = "field" in item || "value" in item;
      exactKeys(item, writes ? ["id", "dismissible", "field", "value"] : ["id", "dismissible"]);
      const row = { id: text(item, "id"), dismissible: booleanValue(item, "dismissible") };
      return writes ? { ...row, write: { field: text(item, "field"), value: booleanValue(item, "value") } } : row;
    });
    return { items };
  } catch {
    return null;
  }
}

/** The `price_source` block, or `null` when it is missing or unreadable: the price section shows no source. */
export function priceSourceOrNull(root: Record<string, unknown>): PriceSourceBlock | null {
  const value = root.price_source;
  if (!isRecord(value)) {
    return null;
  }
  try {
    exactKeys(value, ["entry_id", "title", "charger_count", "choices", "writable", "duplicate"]);
    const count = value.charger_count;
    if (typeof count !== "number" || !Number.isInteger(count) || count < 0 || typeof value.writable !== "boolean") {
      return bad();
    }
    const choices = arrayValue(value, "choices").map((entry) => {
      const item = record(entry);
      exactKeys(item, ["entry_id", "title"]);
      return { entry_id: text(item, "entry_id"), title: text(item, "title") };
    });
    let duplicate: PriceSourceBlock["duplicate"] = null;
    if (value.duplicate !== null) {
      const item = record(value.duplicate);
      exactKeys(item, ["area_id", "entry_ids", "titles", "fees"]);
      const ids = arrayValue(item, "entry_ids").map((id) => (typeof id === "string" && id !== "" ? id : bad()));
      const titles = arrayValue(item, "titles").map((title) => (typeof title === "string" ? title : bad()));
      const fees = arrayValue(item, "fees").map((fee) => (fee === null ? null : (decodeFiscal(fee) ?? bad())));
      if (ids.length < 2 || ids.length !== titles.length || ids.length !== fees.length) {
        return bad();
      }
      duplicate = { area_id: text(item, "area_id"), entry_ids: ids, titles, fees };
    }
    return {
      entry_id: text(value, "entry_id"),
      title: text(value, "title"),
      charger_count: count,
      choices,
      writable: value.writable,
      duplicate,
    };
  } catch {
    return null;
  }
}

const GRID_TARIFF_POLICIES = ["off", "manual", "included"] as const;

function wholeNumber(source: Record<string, unknown>, key: string, min: number, max: number): number {
  const value = source[key];
  return typeof value === "number" && Number.isInteger(value) && value >= min && value <= max ? value : bad();
}

function gridTariffFee(raw: unknown): GridTariffFee {
  const item = record(raw);
  exactKeys(item, ["policy", "explicit_value", "effective_value", "unit"]);
  const policy = GRID_TARIFF_POLICIES.find((known) => known === item.policy) ?? bad();
  const effective = numberOrNull(item, "effective_value");
  if ((policy === "manual") !== (effective !== null)) {
    return bad();
  }
  return {
    policy,
    explicit_value: numberOrNull(item, "explicit_value"),
    effective_value: effective,
    unit: textOrNull(item, "unit"),
  };
}

const CLOCK = /^([01][0-9]|2[0-4]):[0-5][0-9]$/;

function feeBand(raw: unknown): FeeBand {
  const item = record(raw);
  exactKeys(item, ["name", "days", "from_month", "to_month", "start", "end", "fee"]);
  const days = FEE_BAND_DAYS.find((known) => known === item.days) ?? bad();
  const start = text(item, "start");
  const end = text(item, "end");
  const fee = item.fee;
  if (!CLOCK.test(start) || !CLOCK.test(end) || typeof fee !== "number" || !Number.isFinite(fee)) {
    return bad();
  }
  return {
    name: text(item, "name"),
    days,
    from_month: wholeNumber(item, "from_month", 1, 12),
    to_month: wholeNumber(item, "to_month", 1, 12),
    start,
    end,
    fee,
  };
}

/** A high-load window as the backend states it, or malformed. */
export function decodeHighLoadWindow(raw: unknown): HighLoadWindow {
  const item = record(raw);
  exactKeys(item, ["days", "from_month", "to_month", "from_hour", "to_hour"]);
  const days = item.days;
  if (!HIGH_LOAD_DAYS.some((known) => known === days)) {
    return bad();
  }
  const from = wholeNumber(item, "from_hour", 0, 23);
  const to = wholeNumber(item, "to_hour", 1, 24);
  if (to === from) {
    return bad();
  }
  return {
    days: days as HighLoadDays,
    from_month: wholeNumber(item, "from_month", 1, 12),
    to_month: wholeNumber(item, "to_month", 1, 12),
    from_hour: from,
    to_hour: to,
  };
}

/** A number that is never negative (a price, a power), or `null`. */
function nonNegativeOrNull(source: Record<string, unknown>, key: string): number | null {
  const value = numberOrNull(source, key);
  return value !== null && value < 0 ? bad() : value;
}

/** A demand-charge component as the backend states it (and a write sends it), or malformed. */
export function decodeDemandComponent(raw: unknown): DemandComponent {
  const item = record(raw);
  exactKeys(item, "peak" in item ? ["window", "top_n", "price_per_kw", "peak"] : ["window", "top_n", "price_per_kw"]);
  const topN = DEMAND_TOP_N.find((known) => known === item.top_n) ?? bad();
  const prices = record(item.price_per_kw);
  exactKeys(prices, ["winter", "summer"]);
  const component: DemandComponent = {
    window: item.window === null ? null : decodeHighLoadWindow(item.window),
    top_n: topN,
    price_per_kw: { winter: nonNegativeOrNull(prices, "winter"), summer: nonNegativeOrNull(prices, "summer") },
  };
  if ("peak" in item) {
    component.peak = decodeDemandPeakRule(item.peak);
  }
  return component;
}

function decodeDemandPeakRule(raw: unknown): DemandPeakRule {
  const item = record(raw);
  exactKeys(item, ["period_min", "min_kw", "step_kw", "step_factor"]);
  const period = item.period_min === 60 || item.period_min === 15 ? item.period_min : bad();
  const minKw = numberValue(item, "min_kw");
  const stepKw = nonNegativeOrNull(item, "step_kw");
  const factor = numberValue(item, "step_factor");
  return minKw < 0 || factor < 1 ? bad() : { period_min: period, min_kw: minKw, step_kw: stepKw, step_factor: factor };
}

/** A power level as the backend states it (and a write sends it), or malformed. */
export function decodePowerLevel(raw: unknown): PowerLevel {
  const item = record(raw);
  exactKeys(item, "period_min" in item ? ["level_kw", "window", "outside", "period_min"] : ["level_kw", "window", "outside"]);
  const kw = numberValue(item, "level_kw");
  const window = item.window === null ? null : decodeHighLoadWindow(item.window);
  const outside = booleanValue(item, "outside");
  if (kw <= 0 || (outside && window === null)) {
    return bad();
  }
  if ("period_min" in item) {
    return item.period_min === 15 ? { level_kw: kw, window, outside, period_min: 15 } : bad();
  }
  return { level_kw: kw, window, outside };
}

function levelCount(raw: unknown): LevelCount {
  const item = record(raw);
  exactKeys(item, ["used", "allowed", "exceeded", "counts_now", "next_counted_start"]);
  return {
    used: wholeNumber(item, "used", 0, 100000),
    allowed: wholeNumber(item, "allowed", 0, 1000),
    exceeded: arrayValue(item, "exceeded").map((entry) => (typeof entry === "string" ? entry : bad())),
    counts_now: booleanValue(item, "counts_now"),
    next_counted_start: textOrNull(item, "next_counted_start"),
  };
}

function demandMonth(raw: unknown): DemandMonth {
  const item = record(raw);
  exactKeys(item, ["bar_kw", "free_kw", "price_per_kw", "days_counted", "peaks"]);
  return {
    bar_kw: nonNegativeOrNull(item, "bar_kw"),
    free_kw: nonNegativeOrNull(item, "free_kw"),
    price_per_kw: nonNegativeOrNull(item, "price_per_kw"),
    days_counted: wholeNumber(item, "days_counted", 0, 31),
    peaks: arrayValue(item, "peaks").map((entry) => {
      const peak = record(entry);
      exactKeys(peak, ["date", "start", "kw"]);
      const kw = numberValue(peak, "kw");
      return kw < 0 ? bad() : { date: text(peak, "date"), start: text(peak, "start"), kw };
    }),
  };
}

/** The `grid_tariff.demand` block, strictly: exactly its keys, or malformed. */
export function decodeDemand(raw: unknown): DemandBlock {
  const value = record(raw);
  const keys = ["components", "available", "reason", "price_unit", "per_component", "hour", "import_target_kw"];
  // Stated since the import target's lift is shown: absent from an earlier 2.3 backend.
  if ("effective_target_kw" in value) {
    keys.push("effective_target_kw");
  }
  // The power level and its count, together: absent from a backend before it.
  const level = "power_level" in value;
  if (level) {
    keys.push("power_level", "level_count");
  }
  // What the plans do with it: absent from a backend before it.
  const plans = "plans" in value;
  if (plans) {
    keys.push("plans");
  }
  exactKeys(value, keys);
  const components = arrayValue(value, "components").map(decodeDemandComponent);
  if (components.length > MAX_DEMAND_COMPONENTS) {
    return bad();
  }
  const perComponent = arrayValue(value, "per_component").map(demandMonth);
  if (perComponent.length !== 0 && perComponent.length !== components.length) {
    return bad();
  }
  let hour: DemandBlock["hour"] = null;
  if (value.hour !== null) {
    const item = record(value.hour);
    exactKeys(item, ["start", "kw_so_far", "kwh_so_far"]);
    hour = { start: text(item, "start"), kw_so_far: numberValue(item, "kw_so_far"), kwh_so_far: numberValue(item, "kwh_so_far") };
  }
  const target = nonNegativeOrNull(value, "import_target_kw");
  return {
    components,
    available: booleanValue(value, "available"),
    reason: textOrNull(value, "reason"),
    price_unit: textOrNull(value, "price_unit"),
    per_component: perComponent,
    hour,
    import_target_kw: target,
    effective_target_kw: "effective_target_kw" in value ? nonNegativeOrNull(value, "effective_target_kw") : null,
    ...(level
      ? {
          power_level: value.power_level === null ? null : decodePowerLevel(value.power_level),
          level_count: value.level_count === null ? null : levelCount(value.level_count),
        }
      : {}),
    ...(plans ? { plans: value.plans === null ? null : decodeDemandPlans(value.plans) } : {}),
  };
}

function decodeDemandPlans(raw: unknown): DemandPlans {
  const item = record(raw);
  exactKeys(item, ["state", "reason", "acts_from", "keep_under_kw"]);
  const state = text(item, "state");
  if (state !== "acting" && state !== "shadow") {
    return bad();
  }
  const keep = arrayValue(item, "keep_under_kw").map((entry) => {
    if (entry === null) {
      return null;
    }
    return typeof entry === "number" && Number.isFinite(entry) && entry >= 0 ? entry : bad();
  });
  // Aligned with the components as the backend read them; a write in between may have changed them, so a row
  // without a figure shows none rather than the whole block refused.
  return { state, reason: textOrNull(item, "reason"), acts_from: textOrNull(item, "acts_from"), keep_under_kw: keep };
}

/**
 * A `grid_tariff` block, strictly: exactly its keys (`demand`, and the supplier's two figures together, may be absent,
 * from an older backend), or malformed.
 */
export function decodeGridTariff(raw: unknown): GridTariffBlock {
  const value = record(raw);
  const keys = ["entry_id", "write_revision", "transfer_percent", "transfer_high", "high_load_window", "writable"];
  if (value.demand !== undefined) {
    keys.push("demand");
  }
  const supplier = value.supplier_markup !== undefined || value.sell_adjustment !== undefined;
  if (supplier) {
    keys.push("supplier_markup", "sell_adjustment");
  }
  const sells = value.sells !== undefined;
  if (sells) {
    keys.push("sells");
  }
  // The fixed sell price and the fee bands come together, from a backend that has them.
  const bands = value.sell_fixed !== undefined || value.fee_bands !== undefined;
  if (bands) {
    keys.push("sell_fixed", "fee_bands");
  }
  exactKeys(value, keys);
  const entryId = text(value, "entry_id");
  if (entryId === "") {
    return bad();
  }
  return {
    entry_id: entryId,
    write_revision: wholeNumber(value, "write_revision", 0, Number.MAX_SAFE_INTEGER),
    transfer_percent: gridTariffFee(value.transfer_percent),
    transfer_high: gridTariffFee(value.transfer_high),
    high_load_window: value.high_load_window === null ? null : decodeHighLoadWindow(value.high_load_window),
    demand: value.demand === undefined ? null : decodeDemand(value.demand),
    supplier_markup: supplier ? gridTariffFee(value.supplier_markup) : null,
    sell_adjustment: supplier ? gridTariffFee(value.sell_adjustment) : null,
    sells: sells ? booleanValue(value, "sells") : null,
    sell_fixed: bands ? gridTariffFee(value.sell_fixed) : null,
    fee_bands: bands && value.fee_bands !== null ? arrayValue(value, "fee_bands").map(feeBand) : null,
    writable: booleanValue(value, "writable"),
  };
}

/** The `grid_tariff` block, or `null` when it is missing or unreadable: the price section shows no tariff rows. */
function gridTariffOrNull(root: Record<string, unknown>): GridTariffBlock | null {
  if (root.grid_tariff === undefined || root.grid_tariff === null) {
    return null;
  }
  try {
    return decodeGridTariff(root.grid_tariff);
  } catch {
    return null;
  }
}

/** The `departure_calendar` block, or `null` when it is missing or unreadable: the Plan dialog offers no calendar. */
export function departureCalendarOrNull(value: unknown): DepartureCalendarBlock | null {
  if (!isRecord(value)) {
    return null;
  }
  try {
    exactKeys(value, [
      "calendars",
      "entity_id",
      "state",
      "departure",
      "summary",
      "all_day",
      "target_percent",
      "target_kwh",
      "target_used",
    ]);
    const calendars = arrayValue(value, "calendars").map((entry) => {
      const item = record(entry);
      exactKeys(item, ["entity_id", "name"]);
      return { entity_id: text(item, "entity_id"), name: text(item, "name") };
    });
    const state = value.state;
    if (state !== null && !(DEPARTURE_CALENDAR_STATES as readonly unknown[]).includes(state)) {
      return bad();
    }
    const used = value.target_used;
    if (used !== null && used !== "percent" && used !== "kwh") {
      return bad();
    }
    return {
      calendars,
      entity_id: textOrNull(value, "entity_id"),
      state: state as DepartureCalendarState | null,
      departure: textOrNull(value, "departure"),
      summary: textOrNull(value, "summary"),
      all_day: booleanValue(value, "all_day"),
      target_percent: numberOrNull(value, "target_percent"),
      target_kwh: numberOrNull(value, "target_kwh"),
      target_used: used,
    };
  } catch {
    return null;
  }
}

/** The `camera_identification` block, or `null` when it is missing or unreadable: the camera rows are hidden. */
function cameraIdentificationOrNull(root: Record<string, unknown>): CameraIdentification | null {
  const value = root.camera_identification;
  if (!isRecord(value)) {
    return null;
  }
  try {
    const choices = (key: string): EntityChoice[] =>
      arrayValue(value, key).map((entry) => {
        const item = record(entry);
        return {
          entity_id: text(item, "entity_id"),
          name: text(item, "name"),
          model: typeof item.model === "string" && item.model !== "" ? item.model : null,
        };
      });
    const references: Record<string, ReferencePicture[]> = {};
    for (const [vehicleId, pictures] of Object.entries(record(value.references))) {
      references[vehicleId] = referencePictures(Array.isArray(pictures) ? pictures : bad());
    }
    return { cameras: choices("cameras"), ai_tasks: choices("ai_tasks"), references };
  } catch {
    return null;
  }
}

/** `vehicle_choices`, read leniently: an entry it cannot read is left out. */
function vehicleChoicesOf(root: Record<string, unknown>): Array<{ id: string; name: string | null }> {
  const value = root.vehicle_choices;
  if (!Array.isArray(value)) {
    return [];
  }
  return value.flatMap((entry) =>
    isRecord(entry) && typeof entry.id === "string" && entry.id !== ""
      ? [{ id: entry.id, name: typeof entry.name === "string" ? entry.name : null }]
      : [],
  );
}

const IDENTIFICATION_STATES = ["waiting", "asking", "decided"] as const;

/** The `identification` block, or `null` when it is missing, null or unreadable: only the question is hidden. */
function identificationOrNull(root: Record<string, unknown>): Identification | null {
  const value = root.identification;
  if (!isRecord(value)) {
    return null;
  }
  try {
    // `evidence` (each car's entities and what they said) is for a field report: accepted, not read.
    const optional = Object.prototype.hasOwnProperty.call(value, "evidence") ? ["evidence"] : [];
    exactKeys(value, ["state", "method", "vehicle_id", "since", "candidates", ...optional]);
    return {
      state: oneOfValues(text(value, "state"), IDENTIFICATION_STATES),
      method: textOrNull(value, "method"),
      vehicle_id: textOrNull(value, "vehicle_id"),
      since: textOrNull(value, "since"),
      candidates: arrayValue(value, "candidates").map((entry) => {
        const item = record(entry);
        exactKeys(item, ["vehicle_id", "name", "likely"]);
        if (typeof item.likely !== "boolean") {
          return bad();
        }
        return { vehicle_id: text(item, "vehicle_id"), name: text(item, "name"), likely: item.likely };
      }),
      evidence: Array.isArray(value.evidence)
        ? value.evidence.flatMap((entry) =>
            isRecord(entry) && typeof entry.vehicle_id === "string"
              ? [{ vehicle_id: entry.vehicle_id, verdict: typeof entry.verdict === "string" ? entry.verdict : null }]
              : [],
          )
        : [],
    };
  } catch {
    return null;
  }
}

/**
 * The `progress` block, or `null` when it is missing, null or unreadable: the card then draws no bar and
 * shows the connection line as before. Independent like `connection`; extra keys are ignored.
 */
function chargeBarOrNull(root: Record<string, unknown>): ChargeBarBlock | null {
  const value = root.progress;
  if (!isRecord(value)) {
    return null;
  }
  try {
    const basis = text(value, "basis");
    if (!(CHARGE_BAR_BASES as readonly string[]).includes(basis)) {
      return null;
    }
    const percent = numberOrNull(value, "percent");
    if (percent !== null && (!Number.isInteger(percent) || percent < 0 || percent > 100)) {
      return null;
    }
    if ((basis === "open") !== (percent === null)) {
      return null;
    }
    const moment = (key: string): number | null => (required(value, key) === null ? null : instantMs(value[key]));
    const positive = (key: string): number | null => {
      const number = numberOrNull(value, key);
      return number === null || number < 0 ? null : number;
    };
    return {
      basis: basis as ChargeBarBasis,
      percent,
      ends_at_ms: moment("ends_at"),
      power_kw: positive("power_kw"),
      power_source: textOrNull(value, "power_source"),
      moving: booleanValue(value, "moving"),
      start_soc_percent: positive("start_soc_percent"),
      started_at_ms: moment("started_at"),
      delivered_kwh: positive("delivered_kwh"),
    };
  } catch {
    return null;
  }
}

function oneOfValues<T extends string>(value: string, allowed: readonly T[]): T {
  return (allowed as readonly string[]).includes(value) ? (value as T) : bad();
}

function decodeSource(raw: unknown): IdentificationSource {
  const source = record(raw);
  presentKeys(source, ["entity_id", "name", "chosen", "candidates"]);
  if (hasUnknownKeys(source, ["entity_id", "name", "chosen", "candidates", "others", "reading"])) {
    bad();
  }
  if (typeof source.chosen !== "boolean") {
    return bad();
  }
  const choices = (key: string): SourceChoice[] =>
    arrayValue(source, key).map((entry) => {
      const item = record(entry);
      if (hasUnknownKeys(item, ["entity_id", "name", "state"])) {
        bad();
      }
      return {
        entity_id: text(item, "entity_id"),
        name: textOrNull(item, "name"),
        state: item["state"] === undefined ? null : textOrNull(item, "state"),
      };
    });
  const reading = source["reading"];
  if (reading !== undefined && reading !== null && reading !== "plugged" && reading !== "unplugged" && reading !== "nothing") {
    return bad();
  }
  return {
    entity_id: textOrNull(source, "entity_id"),
    name: textOrNull(source, "name"),
    chosen: source.chosen,
    candidates: choices("candidates"),
    others: source["others"] === undefined ? [] : choices("others"),
    reading: reading ?? null,
  };
}

/** A vehicle row's `identification`, or absent when the backend leaves it out or it is unreadable. */
function vehicleSourcesOrAbsent(source: Record<string, unknown>): { identification?: VehicleSources } {
  const value = source["identification"];
  if (!isRecord(value)) {
    return {};
  }
  try {
    exactKeys(value, ["plug", "location"]);
    return { identification: { plug: decodeSource(value.plug), location: decodeSource(value.location) } };
  } catch {
    return {};
  }
}

/**
 * The `connection`, or `null` when the block is missing or unreadable. Independent like `charge_progress`:
 * it only hides the status in the header.
 */
function connectionOrNull(root: Record<string, unknown>): ConnectionState | null {
  const value = root.connection;
  if (!isRecord(value)) {
    return null;
  }
  try {
    // `shown` is additive (2.5.2): a backend without it shows the charger's own state.
    exactKeys(value, "shown" in value ? ["state", "source", "shown"] : ["state", "source"]);
    const state = text(value, "state");
    if (!(CONNECTION_STATES as readonly string[]).includes(state)) {
      return null;
    }
    // A word from a newer backend is not known here: show the charger's own state, as without `shown`.
    const sent = "shown" in value ? text(value, "shown") : state;
    const shown = (CONNECTION_SHOWN_STATES as readonly string[]).includes(sent) ? sent : state;
    return {
      state: state as ConnectionStateName,
      source: textOrNull(value, "source"),
      shown: shown as ConnectionShownName,
    };
  } catch {
    return null;
  }
}

/** The `charger_priority` block, or `null` when it is missing, null or unreadable. Independent like `connection`. */
function chargerPriorityOrNull(root: Record<string, unknown>): ChargerPriority | null {
  const value = root.charger_priority;
  if (!isRecord(value) || typeof value.value !== "string" || value.value === "") {
    return null;
  }
  const choices = Array.isArray(value.choices)
    ? value.choices.filter((choice): choice is string => typeof choice === "string")
    : [];
  return { value: value.value, choices, writable: value.writable === true };
}

/**
 * The `starting_up` block, or `null` when it is missing or unreadable (an older backend): the card then
 * behaves as before. Independent like `connection`.
 */
function startingUpOrNull(root: Record<string, unknown>): StartingUp | null {
  const value = root.starting_up;
  if (!isRecord(value)) {
    return null;
  }
  try {
    exactKeys(value, ["active", "until", "waiting_for"]);
    return {
      active: booleanValue(value, "active"),
      until: textOrNull(value, "until"),
      waiting_for: arrayValue(value, "waiting_for").map((entry) => (typeof entry === "string" ? entry : bad())),
    };
  } catch {
    return null;
  }
}

function strategyOptions(root: Record<string, unknown>): string[] {
  const options = arrayValue(root, "strategy_options").map((entry) =>
    typeof entry === "string" && (STRATEGIES as readonly string[]).includes(entry) ? entry : bad(),
  );
  return new Set(options).size === options.length ? options : bad();
}

function detectedPhases(root: Record<string, unknown>): number | null {
  const value = numberOrNull(root, "detected_phases");
  return value === null || value === 1 || value === 3 ? value : bad();
}

function decodePhaseDetection(source: Record<string, unknown>): PhaseDetection {
  exactKeys(source, ["source", "confidence"]);
  return { source: text(source, "source"), confidence: text(source, "confidence") };
}

/**
 * The `current_range`, or `null` when the block is unreadable. Independent like `charge_progress`:
 * exact keys, whole amps from 1 to 80 with the top not below the bottom. `kw_per_a` is there only for a
 * charger given a power (a DC charger): above 0 and at most 2 kW per ampere.
 */
function currentRangeOrNull(root: Record<string, unknown>): ChargerCurrentRange | null {
  const value = root.current_range;
  if (!isRecord(value)) {
    return null;
  }
  try {
    const powered = "kw_per_a" in value;
    exactKeys(value, powered ? ["min_a", "max_a", "source", "kw_per_a"] : ["min_a", "max_a", "source"]);
    const min = value.min_a;
    const max = value.max_a;
    const kwPerA = value.kw_per_a;
    if (powered && (typeof kwPerA !== "number" || !Number.isFinite(kwPerA) || kwPerA <= 0 || kwPerA > 2)) {
      return null;
    }
    if (
      typeof min !== "number" ||
      typeof max !== "number" ||
      !Number.isInteger(min) ||
      !Number.isInteger(max) ||
      min < 1 ||
      max > 80 ||
      max < min
    ) {
      return null;
    }
    const range: ChargerCurrentRange = { min_a: min, max_a: max, source: text(value, "source") };
    if (powered) {
      range.kw_per_a = kwPerA as number;
    }
    return range;
  } catch {
    return null;
  }
}

const SOC_MISSING = ["soc", "capacity", "vehicle"] as const;
const SOC_SOURCES = ["charger", "vehicle"] as const;

function boundedOrNull(
  source: Record<string, unknown>,
  key: string,
  minimum: number,
  maximum: number,
  exclusiveMinimum = false,
): number | null {
  const value = numberOrNull(source, key);
  if (value === null) {
    return null;
  }
  return value > maximum || value < minimum || (exclusiveMinimum && value === minimum) ? bad() : value;
}

/**
 * The `soc` block. `null` means no source resolves; a present block is exact-keyed and range-judged,
 * and anything else throws, refusing the whole document.
 */
function socOrNull(root: Record<string, unknown>): Soc | null {
  if (root.soc === null) {
    return null;
  }
  const source = record(root.soc);
  const required = [
    "value",
    "age_s",
    "source",
    "estimated",
    "target_percent",
    "need_kwh",
    "capacity_kwh",
    "vehicle_name",
    "vehicle_id",
    "vehicles",
    "vehicle_max_percent",
    "room_kwh",
    "efficiency",
    "missing",
  ];
  // The limit raised for a target above it (`target_max_percent`, `raise_max_percent`) may be absent: the car's own
  // limit, and no raise.
  presentKeys(source, required);
  if (hasUnknownKeys(source, [...required, "target_max_percent", "raise_max_percent"])) {
    bad();
  }
  const missing = arrayValue(source, "missing").map((entry) =>
    (SOC_MISSING as readonly unknown[]).includes(entry) ? (entry as "soc" | "capacity" | "vehicle") : bad(),
  );
  if (new Set(missing).size !== missing.length) {
    return bad();
  }
  return {
    value: boundedOrNull(source, "value", 0, 100),
    age_s: boundedOrNull(source, "age_s", 0, Number.POSITIVE_INFINITY),
    source: enumOrNull(source, "source", SOC_SOURCES),
    estimated: booleanValue(source, "estimated"),
    target_percent: boundedOrNull(source, "target_percent", 0, 100),
    need_kwh: boundedOrNull(source, "need_kwh", 0, Number.POSITIVE_INFINITY),
    capacity_kwh: boundedOrNull(source, "capacity_kwh", 0, Number.POSITIVE_INFINITY, true),
    vehicle_name: textOrNull(source, "vehicle_name"),
    vehicle_id: textOrNull(source, "vehicle_id"),
    vehicles: arrayValue(source, "vehicles").map((entry) => {
      const item = record(entry);
      exactKeys(item, ["id", "name"]);
      return { id: text(item, "id"), name: text(item, "name") };
    }),
    vehicle_max_percent: boundedOrNull(source, "vehicle_max_percent", 0, 100),
    target_max_percent:
      source["target_max_percent"] === undefined
        ? boundedOrNull(source, "vehicle_max_percent", 0, 100)
        : boundedOrNull(source, "target_max_percent", 0, 100),
    raise_max_percent:
      source["raise_max_percent"] === undefined ? null : boundedOrNull(source, "raise_max_percent", 0, 100),
    room_kwh: boundedOrNull(source, "room_kwh", 0, Number.POSITIVE_INFINITY),
    efficiency: boundedOrNull(source, "efficiency", 0, 1, true) ?? bad(),
    missing,
  };
}

const CAPACITY_SOURCES = ["reported", "stored"] as const;

export function decodeVehicle(raw: unknown): Vehicle {
  const source = record(raw);
  const optional = [
    "identification",
    "target_percent",
    "min_percent",
    "charge_limit_range",
    "wake_for_reading",
    "learned_capacity_kwh",
  ].filter((key) =>
    Object.prototype.hasOwnProperty.call(source, key),
  );
  exactKeys(source, [
    ...optional,
    "id",
    "name",
    "soc_entity_id",
    "capacity_kwh",
    "capacity_source",
    "consumption_kwh_per_10km",
    "max_percent",
    "soc_percent",
    "onboard_phases",
    "suggested_onboard_phases",
  ]);
  const capacity = boundedOrNull(source, "capacity_kwh", 0, Number.POSITIVE_INFINITY, true);
  const origin = enumOrNull(source, "capacity_source", CAPACITY_SOURCES);
  if ((capacity === null) !== (origin === null)) {
    return bad();
  }
  return {
    id: text(source, "id"),
    name: textOrNull(source, "name"),
    soc_entity_id: textOrNull(source, "soc_entity_id"),
    capacity_kwh: capacity,
    capacity_source: origin,
    consumption_kwh_per_10km: boundedOrNull(source, "consumption_kwh_per_10km", 0, Number.POSITIVE_INFINITY, true),
    max_percent: boundedOrNull(source, "max_percent", 0, 100),
    soc_percent: boundedOrNull(source, "soc_percent", 0, 100),
    onboard_phases: phaseCount(source, "onboard_phases"),
    suggested_onboard_phases: required(source, "suggested_onboard_phases") === null ? null : suggestedPhase(source),
    ...vehicleSourcesOrAbsent(source),
    ...(Object.prototype.hasOwnProperty.call(source, "target_percent")
      ? { target_percent: boundedOrNull(source, "target_percent", 0, 100) }
      : {}),
    ...(Object.prototype.hasOwnProperty.call(source, "min_percent") ? { min_percent: minimumLevel(source) } : {}),
    ...(Object.prototype.hasOwnProperty.call(source, "charge_limit_range")
      ? { charge_limit_range: chargeLimitRange(source["charge_limit_range"]) }
      : {}),
    ...(Object.prototype.hasOwnProperty.call(source, "wake_for_reading") ? { wake_for_reading: booleanOrNull(source, "wake_for_reading") } : {}),
    ...(Object.prototype.hasOwnProperty.call(source, "learned_capacity_kwh")
      ? { learned_capacity_kwh: boundedOrNull(source, "learned_capacity_kwh", 0, Number.POSITIVE_INFINITY, true) }
      : {}),
  };
}

/** `null`, or `{min, max, step}` with `0 < min < max <= 100` and a positive step. */
function chargeLimitRange(raw: unknown): ChargeLimitRange | null {
  if (raw === null) {
    return null;
  }
  const source = record(raw);
  exactKeys(source, ["min", "max", "step"]);
  const min = boundedOrNull(source, "min", 0, 100, true);
  const max = boundedOrNull(source, "max", 0, 100, true);
  const step = boundedOrNull(source, "step", 0, 100, true);
  return min === null || max === null || step === null || min >= max ? bad() : { min, max, step };
}

/** A minimum charge level: `null` (off), or 10 to 80 in whole steps of 5. */
function minimumLevel(source: Record<string, unknown>): number | null {
  const value = boundedOrNull(source, "min_percent", MIN_PERCENT_LOW, MIN_PERCENT_HIGH);
  return value === null || value % MIN_PERCENT_STEP === 0 ? value : bad();
}

/** The minimum charge level's range and step, as the backend validates it (`vehicle_properties`). */
export const MIN_PERCENT_LOW = 10;
export const MIN_PERCENT_HIGH = 80;
export const MIN_PERCENT_STEP = 5;

function phaseCount(source: Record<string, unknown>, key: string): 1 | 3 {
  const value = source[key];
  return value === 1 || value === 3 ? value : bad();
}

function suggestedPhase(source: Record<string, unknown>): 1 {
  return source["suggested_onboard_phases"] === 1 ? 1 : bad();
}

function decodeChargingPhases(source: Record<string, unknown>): ChargingPhases {
  exactKeys(source, ["phases", "charger", "vehicle", "limited_by"]);
  const vehicle = required(source, "vehicle");
  return {
    phases: phaseCount(source, "phases"),
    charger: phaseCount(source, "charger"),
    vehicle: vehicle === null ? null : phaseCount(source, "vehicle"),
    limited_by: enumOrNull(source, "limited_by", ["vehicle"] as const),
  };
}

/**
 * The `charge_progress`, or `null` when the block is unreadable. Refused independently: a missing,
 * mis-shaped, extra-keyed or unknown-state value hides the advisory and leaves the rest of the
 * document as decoded.
 */
function progressOrNull(root: Record<string, unknown>): ChargeProgress | null {
  const value = root.charge_progress;
  if (!isRecord(value)) {
    return null;
  }
  try {
    exactKeys(value, ["state", "reason", "since"]);
    const state = text(value, "state");
    if (!CHARGE_PROGRESS_STATES.includes(state as ChargeProgressState)) {
      return null;
    }
    return {
      state: state as ChargeProgressState,
      reason: text(value, "reason"),
      since: textOrNull(value, "since"),
    };
  } catch {
    return null;
  }
}

/** `spotnav/plan_preview`'s plan: what a Save of the dialog's draft would plan (`docs/api.md`, Plan preview). */
export interface PlanPreviewPlan {
  periods: Period[];
  planned_kwh: number | null;
  requested_kwh: number | null;
  power_kw: number | null;
  cost: { value: number; currency: string } | null;
  finish: string;
  finishMs: number;
  unpriced: boolean;
  short_of_deadline: boolean;
}

/** One quarter of the hours the plan was chosen from: its price (the minor unit, fees included) and whether it is planned. */
export interface PlanPreviewQuarter {
  start: string;
  startMs: number;
  price: number | null;
  planned: boolean;
}

export interface PlanPreviewStrip {
  start: string;
  startMs: number;
  end: string;
  endMs: number;
  quarters: PlanPreviewQuarter[];
}

export interface PlanPreview {
  state: string;
  reason: string;
  plan: PlanPreviewPlan | null;
  status: Status;
  strip: PlanPreviewStrip | null;
}

/** The whole answer: `ok: false` carries the Save's own refusal code and no preview. */
export interface PlanPreviewAnswer {
  ok: boolean;
  error: string | null;
  preview: PlanPreview | null;
}

export type PlanPreviewDecode =
  | { ok: true; value: PlanPreviewAnswer }
  | { ok: false; failure: "unsupported" | "malformed" };

function decodePreviewPlan(source: Record<string, unknown>): PlanPreviewPlan {
  exactKeys(source, [
    "periods",
    "planned_kwh",
    "requested_kwh",
    "power_kw",
    "cost",
    "finish",
    "unpriced",
    "short_of_deadline",
  ]);
  const periods = decodePeriods(source);
  if (periods.length === 0) {
    return bad();
  }
  const cost = required(source, "cost");
  let costValue: { value: number; currency: string } | null = null;
  if (cost !== null) {
    const costRecord = record(cost);
    exactKeys(costRecord, ["value", "currency"]);
    costValue = { value: numberValue(costRecord, "value"), currency: text(costRecord, "currency") };
  }
  const finish = instant(source, "finish");
  return {
    periods,
    planned_kwh: numberOrNull(source, "planned_kwh"),
    requested_kwh: numberOrNull(source, "requested_kwh"),
    power_kw: numberOrNull(source, "power_kw"),
    cost: costValue,
    finish: finish.text,
    finishMs: finish.ms,
    unpriced: booleanValue(source, "unpriced"),
    short_of_deadline: booleanValue(source, "short_of_deadline"),
  };
}

function decodePreviewStrip(source: Record<string, unknown>): PlanPreviewStrip {
  exactKeys(source, ["start", "end", "quarters"]);
  const start = instant(source, "start");
  const end = instant(source, "end");
  if (end.ms <= start.ms) {
    return bad();
  }
  const quarters = arrayValue(source, "quarters").map((raw): PlanPreviewQuarter => {
    const quarter = record(raw);
    exactKeys(quarter, ["start", "price", "planned"]);
    const at = instant(quarter, "start");
    return {
      start: at.text,
      startMs: at.ms,
      price: numberOrNull(quarter, "price"),
      planned: booleanValue(quarter, "planned"),
    };
  });
  for (let index = 1; index < quarters.length; index += 1) {
    if (quarters[index]!.startMs <= quarters[index - 1]!.startMs) {
      return bad();
    }
  }
  return { start: start.text, startMs: start.ms, end: end.text, endMs: end.ms, quarters };
}

function decodePreview(source: Record<string, unknown>): PlanPreview {
  exactKeys(source, ["state", "reason", "plan", "status", "strip"]);
  return {
    state: text(source, "state"),
    reason: text(source, "reason"),
    plan: sectionOrNull(source, "plan", decodePreviewPlan),
    status: decodeStatus(record(required(source, "status"))),
    strip: sectionOrNull(source, "strip", decodePreviewStrip),
  };
}

/**
 * Decode one `spotnav/plan_preview` answer, exact-key throughout: a key this card does not know means the answer is
 * not this contract. A wrong `api_version` is `unsupported`, anything else that does not fit `malformed`.
 */
export function decodePlanPreview(raw: unknown): PlanPreviewDecode {
  try {
    const root = record(raw);
    const version = root["api_version"];
    if (typeof version !== "number" || !Number.isFinite(version)) {
      return { ok: false, failure: "malformed" };
    }
    if (version !== SETTINGS_API_VERSION) {
      return { ok: false, failure: "unsupported" };
    }
    exactKeys(root, ["api_version", "ok", "error", "preview"]);
    const ok = booleanValue(root, "ok");
    const error = textOrNull(root, "error");
    const preview = sectionOrNull(root, "preview", decodePreview);
    if (ok !== (error === null) || ok !== (preview !== null)) {
      return bad();
    }
    return { ok: true, value: { ok, error, preview } };
  } catch {
    return { ok: false, failure: "malformed" };
  }
}
