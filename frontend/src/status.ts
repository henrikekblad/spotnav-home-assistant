// Status line and issue list, worded from the backend's status block. The backend decides which
// lines appear, in what order and at what tone; this module only words each stable code and
// formats its typed facts. `tone` alone decides banner colour (`blocking` red, `notice` neutral).

import { localDayKey } from "./chart";
import {
  clock,
  distanceText,
  formatFixed,
  formatNumber,
  hasZone,
  localeMoney,
  weekdayDate,
  weekdaySingular,
  type EntityWords,
  type FormatContext,
} from "./format";
import { pluralForm, translate, type Language, type TranslationKey } from "./i18n";
import { currentText, nominalPowerKw } from "./settings";
import {
  STATUS_CODE_TABLE,
  type DemandBlock,
  type StatusCode,
  type StatusLine,
  type StatusParam,
  type StatusTone,
  type Status,
} from "./validate";

export interface Issue {
  code: string;
  severity: Exclude<StatusTone, "normal">;
  textKey: TranslationKey;
  params: Record<string, string>;
  technical: string | null;
  /** A sentence composed from the line's facts, shown instead of `textKey` when present. */
  text?: string;
  /** The one write that ends it, offered to an administrator as a button (`spotnav/fix_own_mode`). */
  fix?: IssueFix;
  /** Said after the text where no button is shown: where to change it instead. */
  hintKey?: TranslationKey;
}

/**
 * A charger's own setting set back by one press: the entity, the value the backend named, and the button's words.
 * With `action` `release_import_target` it is the import target set aside for this charge instead
 * (`spotnav/release_import_target`), offered to any user. With `action` `open_integrations` it opens Home
 * Assistant's Devices & services (`value`, the path) for an administrator: a car integration's login to renew.
 */
export interface IssueFix {
  entity: string;
  value: string;
  action?: "release_import_target" | "open_integrations";
  labelKey: TranslationKey;
  labelParams: Record<string, string>;
}

/** What an issue says, in the reader's language. */
export function issueText(language: Language, issue: Issue): string {
  return issue.text ?? translate(language, issue.textKey, issue.params);
}

/** The facts behind a site measurement the card cannot use: which phases, read from which entities. */
export interface MeasurementFacts {
  noValuePhases: readonly string[];
  noValueEntities: readonly string[];
  stalePhases: readonly string[];
  maxAgeS: number | null;
}

function listOf(language: Language, items: readonly string[]): string {
  return new Intl.ListFormat(language, { style: "long", type: "conjunction" }).format(items);
}

/**
 * The sentence for a measurement that cannot be used: the phases with no value (and the entities they
 * are read from) and the phases older than the maximum age. A fact without a phase says it generally.
 */
export function measurementProblemText(language: Language, facts: MeasurementFacts): string {
  const parts: string[] = [];
  if (facts.noValuePhases.length > 0) {
    const where = facts.noValueEntities.length > 0 ? ` (${facts.noValueEntities.join(", ")})` : "";
    const key = `status.siteMeasurement.noValue.${pluralForm(language, facts.noValuePhases.length)}` as TranslationKey;
    parts.push(translate(language, key, { phases: listOf(language, facts.noValuePhases), where }));
  }
  if (facts.stalePhases.length > 0) {
    const key = `status.siteMeasurement.stale.${pluralForm(language, facts.stalePhases.length)}` as TranslationKey;
    parts.push(
      translate(language, key, {
        phases: listOf(language, facts.stalePhases),
        seconds: formatNumber(language, facts.maxAgeS ?? 0, 0),
      }),
    );
  }
  return parts.length === 0 ? translate(language, "issue.siteMeasurement") : parts.join(" ");
}

function strings(value: StatusParam | undefined): string[] {
  return Array.isArray(value) ? value.filter((entry): entry is string => typeof entry === "string") : [];
}

/** The measurement sentence of a `site_measurement_problem` line. */
function measurementLineText(language: Language, p: StatusLine["params"]): string {
  return measurementProblemText(language, {
    noValuePhases: strings(p["no_value_phases"]),
    noValueEntities: strings(p["no_value_entities"]),
    stalePhases: strings(p["stale_phases"]),
    maxAgeS: num(p["max_age_s"]),
  });
}

/** The meter reports a negative current (export) on `phases` while the site reads it unsigned. */
export function negativeCurrentText(language: Language, phases: readonly string[]): string {
  return translate(language, "status.siteCurrentNegative", { phases: listOf(language, phases) });
}

/** The meter's sensors unavailable together: an inverter's (it may be in standby), or every phase at once. */
export function meterUnavailableText(language: Language, entities: readonly string[], inverter: boolean): string {
  const line: StatusLine = {
    code: "site_meter_unavailable",
    params: { entities: [...entities], cause: inverter ? "inverter_standby" : "meter_unavailable" },
  };
  const wording = basisWording(line);
  return wording === null ? "" : translate(language, wording.key, wording.params);
}

/** The entity a line names, as its friendly name when the backend gave one, else its id; or `null`. */
function entityOf(p: StatusLine["params"]): string | null {
  const name = p["entity_name"];
  if (typeof name === "string" && name !== "") return name;
  return typeof p["entity"] === "string" && p["entity"] !== "" ? p["entity"] : null;
}

/** The meter's sensors as friendly names where the backend gave them (parallel to `entities`). */
function meterNames(p: StatusLine["params"]): string[] {
  const ids = strings(p["entities"]);
  const names = strings(p["entity_names"]);
  return names.length === ids.length ? names.map((name, i) => (name !== "" ? name : ids[i]!)) : ids;
}

/** The wording of the lines that say why solar has no full basis, and of the meter's unavailable sensors. */
function basisWording(line: StatusLine): { key: TranslationKey; params: Record<string, string> } | null {
  const p = line.params;
  const entity = entityOf(p);
  switch (line.code) {
    case "solar_no_grid_power":
      return entity === null
        ? { key: "strategy.status.solar.noGridPower", params: {} }
        : { key: "strategy.status.solar.noGridPowerEntity", params: { entity } };
    case "solar_battery_unreadable":
      return { key: "strategy.status.solar.batteryUnreadable", params: { entity: entity ?? "" } };
    case "solar_charger_current_missing": {
      if (entity !== null) {
        return { key: "strategy.status.solar.chargerCurrentUnreadable", params: { entity } };
      }
      // Not set: the charger's own sensors are named when its integration has them.
      // The text names the site's page "Wiring for {charger}", so it needs the charger's name (`charger`,
      // which the model adds to the lines it reads).
      const integration = p["integration"];
      const sensors = p["sensors"];
      const charger = typeof p["charger"] === "string" ? p["charger"] : "";
      return typeof integration === "string" && integration !== "" && typeof sensors === "string" && sensors !== ""
        ? { key: "strategy.status.solar.chargerCurrentNotSetOwn", params: { integration, sensors, charger } }
        : { key: "strategy.status.solar.chargerCurrentNotSet", params: { charger } };
    }
    case "solar_site_incomplete":
      return { key: "strategy.status.solar.siteIncomplete", params: { phases: strings(p["phases"]).join(", ") } };
    case "site_meter_unavailable":
      return {
        key: p["cause"] === "inverter_standby" ? "status.meterUnavailable.inverter" : "status.meterUnavailable.meter",
        params: { entities: meterNames(p).join(", ") },
      };
    default:
      return null;
  }
}

export const STATUS_WORDING: Readonly<Record<StatusCode, TranslationKey>> = {
  starting_up: "status.startingUp",
  identifying_vehicle: "status.identifyingVehicle",
  asking_vehicle: "status.askingVehicle",
  guest_planned: "status.guestPlanned",
  guest_done: "status.guestDone",
  charger_unavailable: "issue.chargerMissing",
  charger_ignores_stop: "issue.chargerIgnoresStop",
  price_data_invalid: "issue.priceInvalid",
  price_data_unavailable: "issue.priceUnavailable",
  settings_incomplete: "issue.incompleteSettings",
  solar_unavailable: "issue.solarUnavailable",
  target_soc_unknown: "issue.targetSocUnknown",
  price_horizon_missing: "issue.priceHorizon",
  planning_unavailable: "issue.planningUnavailable",
  planning_error: "issue.error",
  paused: "control.pausedUntil",
  stop_unplug_unseen: "status.stopUnplugUnseen",
  stop_rests: "status.stopRests",
  charging_now: "status.chargingNow",
  topping_off: "status.toppingOff",
  left_on_full: "status.leftOnFull",
  charging_after_departure: "status.chargingAfterDeparture",
  not_reached_after_departure: "status.notReachedAfterDeparture",
  charging_without_prices: "issue.chargingWithoutPrices",
  waiting_for_publication: "status.waitingForPublication",
  waiting_for_history: "status.waitingForHistory",
  buying_before_publication: "status.buyingBeforePublication",
  auto_planned: "status.autoPlanned",
  auto_installed: "status.autoInstalled",
  proposal_pending: "status.proposalPending",
  waiting_for_tomorrow: "status.waitingForTomorrow",
  no_plan: "status.noPlan",
  nothing_to_charge: "status.nothingToCharge",
  waiting_for_vehicle_update: "status.waitingForVehicleUpdate",
  car_ended_waiting: "status.carEndedWaiting",
  car_ended_done: "status.carEndedDone",
  plan_energy: "status.planEnergy",
  plan_cost: "status.planCost",
  plan_saving: "status.planSaving",
  plan_distance: "status.planDistance",
  solar_charging: "strategy.status.solar.charging",
  solar_charging_one_phase: "strategy.status.solar.chargingOnePhase",
  solar_arming: "strategy.status.solar.arming",
  solar_disarming: "strategy.status.solar.disarming",
  solar_no_reading_stopped: "strategy.status.solar.noReadingStopped",
  solar_no_reading_waiting: "strategy.status.solar.noReadingWaiting",
  solar_waiting_for_sun: "strategy.status.solar.waitingForSun",
  solar_own_regulation: "strategy.status.solar.ownRegulation",
  solar_own_regulation_refused: "strategy.status.solar.ownRegulationRefused",
  solar_vehicle_full: "strategy.status.solar.vehicleFull",
  solar_no_car: "strategy.status.solar.noCar",
  solar_no_car_surplus: "strategy.status.solar.noCarSurplus",
  solar_car_stopped: "strategy.status.solar.carStopped",
  solar_no_grid_power: "strategy.status.solar.noGridPower",
  solar_battery_unreadable: "strategy.status.solar.batteryUnreadable",
  solar_charger_current_missing: "strategy.status.solar.chargerCurrentNotSet",
  solar_site_incomplete: "strategy.status.solar.siteIncomplete",
  solar_unknown: "strategy.status.solar.unknown",
  solar_forecast: "strategy.status.solar.forecast",
  hybrid_grid: "strategy.status.hybrid.grid",
  hybrid_no_forecast: "strategy.status.hybrid.noForecast",
  hybrid_no_price_data: "strategy.status.hybrid.noPriceData",
  hybrid_satisfied: "strategy.status.hybrid.satisfied",
  sun_past_target: "strategy.status.sunPastTarget",
  hybrid_unknown: "strategy.status.hybrid.unknown",
  settings_suggested: "status.settingsSuggested",
  target_reached: "status.targetStopped",
  target_unverifiable: "issue.targetUnverifiable",
  soc_unreadable: "status.socUnreadable",
  price_data_stale: "issue.priceStale",
  price_data_degraded: "issue.priceDegraded",
  unpriced: "issue.unpriced",
  balancing_paused: "status.balancingPausedHouse",
  import_target_paused: "status.importTargetPaused",
  import_target_held: "status.importTargetHeld",
  import_target_house_over: "status.importTargetHouseOver",
  import_target_released: "status.importTargetReleased",
  import_target_at_risk: "status.importTargetAtRisk",
  load_balancing_limited: "status.loadBalancingLimitedTo",
  load_balancing_unavailable: "issue.loadBalancing",
  fuse_exceeded_lb_off: "issue.fuseExceededLbOff",
  held_by_charger: "issue.heldByCharger",
  car_start_made: "status.carStartMade",
  car_refuses: "issue.carRefuses",
  start_not_taken: "issue.startNotTaken",
  charger_circuit_limited: "issue.circuitLimited",
  charger_disabled: "issue.chargerDisabled",
  charger_own_mode: "issue.ownMode",
  held_until_window: "status.heldUntilWindow",
  hold_overridden: "issue.holdOverridden",
  need_limited_by_room: "status.needLimitedByRoom",
  filling_to_limit: "status.fillingToLimit",
  fill_room_unknown: "status.fillRoomUnknown",
  battery_size_learned: "status.batterySizeLearned",
  charging_to_vehicle_limit: "status.chargingToVehicleLimit",
  min_soc_charging: "status.minSocCharging",
  remaining_need_estimated: "issue.needKept",
  site_measurement_problem: "issue.siteMeasurement",
  site_meter_unavailable: "status.meterUnavailable.meter",
  site_current_negative: "status.siteCurrentNegative",
  duplicate_charger: "issue.duplicateCharger",
  departure_shortfall: "status.departureShortfall",
};

export const STATUS_VARIANT_KEYS: readonly TranslationKey[] = [
  "status.finishSetupArea",
  "status.guestPlannedNoTime",
  "status.finishSetup",
  "status.missing.area",
  "status.missing.phases",
  "status.missing.amps",
  "status.missing.vehicle",
  "status.missing.target_percent",
  "status.missing.capacity",
  "status.socUnreadable.cause",
  "status.socUnreadable.reauth",
  "status.socUnreadable.setupError",
  "status.socUnreadable.estimate",
  "status.socUnreadable.lastKnown",
  "status.socUnreadable.lastKnownNoTime",
  "status.socUnreadable.fullCharge",
  "status.socUnreadable.plain",
  "issue.socUnreadable.open",
  "control.pausedIndefinitely",
  "status.pausedShort",
  "control.pausedManualStop",
  "control.pausedManualStopNextPlugIn",
  "control.pausedManualStopResume",
  "control.pausedManualStart",
  "control.pausedManualStartResume",
  "status.targetStoppedAge",
  "issue.carRefusesNoLevel",
  "status.targetStoppedNow",
  "status.targetStoppedEstimate",
  "status.targetStoppedEstimateAge",
  "status.targetStoppedAt",
  "status.targetStoppedEstimateAt",
  "status.targetAgeMinutes",
  "status.targetAgeHours",
  "status.proposalPendingAt",
  "status.chargingNowOpen",
  "status.scheduledNoTime",
  "status.waitingForPublicationNoTime",
  "status.waitingForHistoryNoDetail",
  "status.waitingForHistoryAt",
  "status.loadBalancingLimited",
  "status.balancingPausedBattery",
  "status.balancingPausedHouseRoom",
  "status.balancingPausedBatteryRoom",
  "status.importTargetHeldNoLimit",
  "status.importTargetPausedNextHour",
  "status.importTargetPausedHouse",
  "status.importTargetPausedHouseNextHour",
  "status.importTargetReleasedNoTime",
  "status.importTargetAtRiskNoTime",
  "status.importTargetHeldPeak",
  "status.importTargetHeldPeakNoLimit",
  "status.importTargetPausedPeak",
  "status.importTargetPausedPeakNextHour",
  "status.importTargetAtRiskPeak",
  "status.importTargetAtRiskPeakNoTime",
  "status.importTargetPausedHousePeak",
  "status.importTargetPausedHousePeakNextHour",
  "status.importTargetHouseOverPeak",
  "status.importTargetReleasedAuto",
  "status.importTargetReleasedUnplug",
  "status.importTargetReleasedAutoNoTime",
  "strategy.status.solar.chargingUnknown",
  "strategy.status.solar.chargingOnePhaseUnknown",
  "strategy.status.hybrid.creditSuffix",
  "strategy.status.hybrid.creditSuffixWindow",
  "strategy.status.solar.forecastTomorrow",
  "strategy.status.solar.forecastNoTime",
  "issue.needFromSessions",
  "strategy.status.solar.noGridPowerEntity",
  "strategy.status.solar.chargerCurrentUnreadable",
  "status.meterUnavailable.inverter",
  "strategy.status.solar.carStoppedNoTime",
  "status.departureShortfall.soc",
  "status.departureShortfall.socNoTime",
  "status.departureShortfall.kwh",
  "status.departureShortfall.kwhNoTime",
  "issue.planningUnavailable.deadlineTooShort",
  "issue.planningUnavailable.noPublishedPrices",
  "issue.planningUnavailable.missingFxRate",
  "issue.planningUnavailable.unexpectedFailure",
];

/**
 * The specific sentence for a `planning_unavailable` reason the backend names, so a known reason never
 * reads as the generic "no plan with the data available"; an unnamed one keeps the generic sentence.
 */
const PLANNING_UNAVAILABLE_KEYS: Readonly<Record<string, TranslationKey>> = {
  deadline_too_short: "issue.planningUnavailable.deadlineTooShort",
  no_published_prices: "issue.planningUnavailable.noPublishedPrices",
  missing_fx_rate: "issue.planningUnavailable.missingFxRate",
  unexpected_failure: "issue.planningUnavailable.unexpectedFailure",
  price_data_invalid: "issue.priceInvalid",
  insufficient_price_horizon: "issue.priceHorizon",
  solar_execution_unavailable: "issue.solarUnavailable",
};

function planningUnavailableKey(reason: StatusParam | undefined): TranslationKey {
  return (typeof reason === "string" ? PLANNING_UNAVAILABLE_KEYS[reason] : undefined) ?? "issue.planningUnavailable";
}

/**
 * A plan that cannot meet the departure charges every slot up to it: what the car is expected to have by
 * then, as a state of charge for a target (with its energy) or as the energy of the need for a manual
 * one. `time` is the departure's clock time, or `null` where it cannot be told in the market's zone.
 */
function shortfallWording(
  language: Language,
  p: StatusLine["params"],
  time: string | null,
): { key: TranslationKey; params: Record<string, string> } {
  const kwh = formatNumber(language, num(p["kwh"]) ?? 0, 1);
  const soc = num(p["soc_percent"]);
  const requested = num(p["requested_kwh"]);
  if (soc !== null) {
    // Whole percent down: an estimate of what the car will have never promises more than it is.
    const params = { percent: formatNumber(language, Math.floor(soc), 0), kwh };
    return time === null
      ? { key: "status.departureShortfall.socNoTime", params }
      : { key: "status.departureShortfall.soc", params: { ...params, time } };
  }
  if (requested !== null && num(p["kwh"]) !== null) {
    const params = { kwh, requested: formatNumber(language, requested, 1) };
    return time === null
      ? { key: "status.departureShortfall.kwhNoTime", params }
      : { key: "status.departureShortfall.kwh", params: { ...params, time } };
  }
  return { key: "status.departureShortfall", params: {} };
}

const MISSING_FIELD_KEYS: Readonly<Record<string, TranslationKey>> = {
  area: "status.missing.area",
  phases: "status.missing.phases",
  amps: "status.missing.amps",
  vehicle: "status.missing.vehicle",
  target_percent: "status.missing.target_percent",
  capacity: "status.missing.capacity",
};

/**
 * The words of the settings a `settings_incomplete` line names. A key this card has no words for is left out of
 * the text (and logged): a raw internal key is never shown.
 */
export function missingFieldKeys(missing: StatusParam | undefined): TranslationKey[] {
  const fields = Array.isArray(missing) ? missing : [];
  const keys: TranslationKey[] = [];
  for (const field of fields) {
    const key = typeof field === "string" ? MISSING_FIELD_KEYS[field] : undefined;
    if (key === undefined) {
      console.debug("SpotNav: no words for the missing setting", field);
      continue;
    }
    keys.push(key);
  }
  return keys;
}

/** Where Home Assistant lists its integrations, and the ones that need a person (a login, a failed start). */
export const DEVICES_AND_SERVICES_PATH = "/config/integrations/dashboard";

/**
 * A `soc_unreadable` line in words: why the car's level cannot be read (its integration's login or failed start
 * where a person can fix it), and what the target was planned from.
 */
export function socUnreadableText(
  format: FormatContext,
  params: Readonly<Record<string, StatusParam>>,
  nowMs: number,
): string {
  const language = format.language;
  const say = (key: TranslationKey, values: Record<string, string> = {}): string => translate(language, key, values);
  const integration = typeof params["integration"] === "string" && params["integration"] !== "" ? params["integration"] : null;
  const cause =
    integration !== null && params["problem"] === "reauth"
      ? say("status.socUnreadable.reauth", { integration })
      : integration !== null && params["problem"] === "setup_error"
        ? say("status.socUnreadable.setupError", { integration })
        : say("status.socUnreadable.cause");
  const soc = num(params["soc_percent"]);
  const percent = soc === null ? null : formatNumber(language, soc, 0);
  switch (params["basis"]) {
    case "estimate":
      return percent === null ? say("status.socUnreadable.plain", { cause }) : say("status.socUnreadable.estimate", { cause, soc: percent });
    case "last_known": {
      if (percent === null) {
        return say("status.socUnreadable.plain", { cause });
      }
      const readAt = ms(params["read_at"]);
      return readAt === null || !hasZone(format)
        ? say("status.socUnreadable.lastKnownNoTime", { cause, soc: percent })
        : say("status.socUnreadable.lastKnown", { cause, soc: percent, time: momentText(format, readAt, nowMs) });
    }
    case "full_charge":
      return say("status.socUnreadable.fullCharge", { cause });
    default:
      return say("status.socUnreadable.plain", { cause });
  }
}

/**
 * The button of a `charger_own_mode` line: a switch is turned off, anything else set to the value named, in Home
 * Assistant's words for that option where the frontend knows the entity. What is sent is always the raw value.
 */
function ownModeFix(entity: string, value: string, words?: EntityWords): IssueFix {
  return entity.startsWith("switch.") && value === "off"
    ? { entity, value, labelKey: "issue.ownMode.turnOff", labelParams: {} }
    : { entity, value, labelKey: "issue.ownMode.set", labelParams: { value: words?.state(entity, value) ?? value } };
}

/**
 * The words of a `charger_own_mode` line: the entity's name and state as Home Assistant shows them, else the
 * profile's label and the raw state. A name starts in lower case inside the sentence ("smart charging"), except in
 * German, where a noun keeps its capital, and for a name that starts with an abbreviation ("PV surplus").
 */
function ownModeParams(language: Language, p: StatusLine["params"], words?: EntityWords): Record<string, string> {
  const entity = typeof p["entity"] === "string" ? p["entity"] : "";
  // A mode read from a sensor (a zappi's boost, from its status) is not the entity: its label names it.
  const named = entity !== "" && !entity.startsWith("sensor.");
  const name = named ? (words?.name(entity) ?? null) : null;
  const state = entity === "" ? null : (words?.state(entity) ?? null);
  return {
    label: name === null ? (typeof p["label"] === "string" ? p["label"] : "") : inSentence(language, name),
    state: state ?? (typeof p["state"] === "string" ? p["state"] : ""),
  };
}

function inSentence(language: Language, name: string): string {
  const [first, second] = [name.charAt(0), name.charAt(1)];
  const lowers = language !== "de" && first !== first.toLowerCase() && second !== "" && second === second.toLowerCase();
  return lowers ? first.toLowerCase() + name.slice(1) : name;
}

/** A manual need counted without the energy register: its kept remainder's wording, or the sessions'. */
function needEstimated(language: Language, p: StatusLine["params"]): { key: TranslationKey; params: Record<string, string> } {
  return {
    key: p["basis"] === "sessions" ? "issue.needFromSessions" : "issue.needKept",
    params: { kwh: formatNumber(language, num(p["kwh"]) ?? 0, 1) },
  };
}

/** Whether the line's level is the month's peak (a demand charge's, already paid for) above the target as set. */
function monthPeak(p: StatusLine["params"]): boolean {
  const target = num(p["target_kw"]);
  const set = num(p["set_kw"]);
  return target !== null && set !== null && target > set + 1e-9;
}

/** The lines that offer setting the import target aside (`releasable`): the target holds, pauses or would miss a
 * departure. */
const RELEASE_LINES: ReadonlySet<string> = new Set(["import_target_held", "import_target_paused", "import_target_at_risk"]);

/**
 * The line a release is confirmed from: one that offers it (`releasable`), or with `anyLine` any held, paused or
 * at-risk line (the "does not fit" line's "Allow the peak" is offered whatever the plan's `if_not_ready`).
 */
function releaseLine(status: Status | null, anyLine: boolean): StatusLine | undefined {
  return status?.lines.find((entry) => RELEASE_LINES.has(entry.code) && (anyLine || entry.params["releasable"] === true));
}

/** What setting the import target aside would mean (`releaseConfirm`). */
export interface ReleaseConfirm {
  text: string;
  /**
   * The release would be the last exceedance of the power level allowed in 12 months, or past it: the dialog asks
   * twice.
   */
  askTwice: boolean;
}

/**
 * What setting the import target aside would mean, for the confirmation before it is sent: until the unplug (or the
 * departure, at its time), and the month's peak it may reach against today's level; and where that peak is above the
 * power level and the level holds before the release ends, which of the allowed exceedances it would be. `null`
 * when no line offers it.
 */
export function releaseConfirm(
  status: Status | null,
  format: FormatContext,
  nowMs: number,
  demand: DemandBlock | null = null,
  anyLine = false,
): ReleaseConfirm | null {
  const text = releaseConfirmText(status, format, nowMs, anyLine);
  if (text === null) {
    return null;
  }
  const line = releaseLine(status, anyLine);
  const level = demand?.power_level ?? null;
  const count = demand?.level_count ?? null;
  const peak = line === undefined ? null : num(line.params["release_peak_kw"]);
  if (level === null || count === null || peak === null || peak <= level.level_kw) {
    return { text, askTwice: false };
  }
  const next = count.next_counted_start === null ? null : Date.parse(count.next_counted_start);
  const until = line === undefined ? null : ms(line.params["release_until"]);
  if (next === null || !Number.isFinite(next) || (until !== null && next >= until)) {
    return { text, askTwice: false };
  }
  const language = format.language;
  const number = count.used + 1;
  const sentences = [
    text,
    translate(language, "release.confirm.level", {
      n: String(number),
      allowed: String(count.allowed),
      kw: formatFixed(language, level.level_kw, 1),
    }),
  ];
  const last = number >= count.allowed;
  if (last) {
    sentences.push(translate(language, "release.confirm.levelLast"));
  }
  return { text: sentences.join(" "), askTwice: last };
}

/**
 * What setting the import target aside would mean, for the confirmation before it is sent: until the unplug (or the
 * departure, at its time), and the month's peak it may reach against today's level. `null` when no line offers it.
 */
export function releaseConfirmText(status: Status | null, format: FormatContext, nowMs: number, anyLine = false): string | null {
  const line = releaseLine(status, anyLine);
  if (line === undefined) {
    return null;
  }
  const p = line.params;
  const language = format.language;
  const until = ms(p["release_until"]);
  const sentences = [
    until === null || !hasZone(format)
      ? translate(language, "release.confirm.unplug")
      : translate(language, "release.confirm.departure", {
          // Tonight's departure by its time; one more than a day ahead with its day, as the status lines say it.
          time: until - nowMs < 24 * 3600 * 1000 ? clock(format, until) : momentText(format, until, nowMs),
        }),
  ];
  const peak = num(p["release_peak_kw"]);
  const today = num(p["target_kw"]);
  if (peak !== null && today !== null) {
    sentences.push(
      translate(language, "release.confirm.peak", {
        peak: formatNumber(language, peak, 0),
        target: formatFixed(language, today, 1),
      }),
    );
  }
  return sentences.join(" ");
}

/** The wording for why a charger is unavailable when its charge control is gone, disabled or unavailable for long. */
function chargerProblemKey(problem: StatusParam | undefined): TranslationKey | null {
  if (problem === "control_missing") {
    return "issue.chargeControlMissing";
  }
  if (problem === "control_unavailable") {
    return "issue.chargeControlUnavailable";
  }
  return problem === "control_disabled" ? "issue.chargeControlDisabled" : null;
}

/** The wording for a load-balancing limit: the cause when the server names one, else the plain limit. */
function loadBalancingLimitKey(cause: StatusParam | undefined): TranslationKey {
  if (cause === "battery_shares_fuse") {
    return "status.loadBalancingLimitedByBattery";
  }
  if (cause === "house_consumption") {
    return "status.loadBalancingLimitedByHouse";
  }
  if (cause === "measurement_lost") {
    return "status.loadBalancingMeasurementLost";
  }
  return "status.loadBalancingLimitedTo";
}

/** A current a status line names, as the card shows the charger's current: amperes, or kW for a DC charger. */
/** The main fuse notice's figures, always in amperes (a fuse is rated in amperes, whatever the card shows a
 * charger's current in). */
function fuseExceededParams(language: Language, p: Readonly<Record<string, StatusParam>>): Record<string, string> {
  const amps = (value: StatusParam | undefined): string => `${formatNumber(language, num(value) ?? 0, 1)} A`;
  return {
    phase: typeof p["phase"] === "string" ? p["phase"] : "",
    peak: amps(p["peak_a"]),
    fuse: amps(p["fuse_a"]),
  };
}

function limitText(language: Language, amps: number, format?: FormatContext): string {
  return currentText(language, amps, format?.kwPerA);
}

function ms(value: StatusParam | undefined): number | null {
  if (typeof value !== "string") {
    return null;
  }
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function num(value: StatusParam | undefined): number | null {
  return typeof value === "number" ? value : null;
}

/** A money line's `amount_minor` and `currency`, in the major unit with at most `decimals` decimals. */
function moneyText(p: Readonly<Record<string, StatusParam>>, format: FormatContext, decimals: number): string {
  const major = (num(p["amount_minor"]) ?? 0) / 100;
  const currency = typeof p["currency"] === "string" ? p["currency"] : "";
  if (currency === "GBP") {
    return localeMoney(format.language, major, currency, format.majorUnit);
  }
  const unit = currency === format.currency && format.majorUnit !== null ? format.majorUnit : currency;
  return `${formatNumber(format.language, major, decimals)} ${unit}`.trim();
}

/** A time today, else its weekday and date with the time, in the market's zone. */
export function momentText(format: FormatContext, instantMs: number, nowMs: number): string {
  const time = clock(format, instantMs);
  if (localDayKey(instantMs, format.timeZone) === localDayKey(nowMs, format.timeZone)) {
    return time;
  }
  return `${weekdayDate(format, instantMs)} ${time}`;
}

/**
 * A person's Start or Stop pauses Auto for the plug-in session: what they did, and what ends it (the
 * unplug, the unplug after the next plug-in for a Stop given with no car, or Resume on a charger that
 * cannot say when a car is plugged in). A Start also ends when the car is full.
 */
function manualPauseKey(action: unknown, ends: unknown): TranslationKey {
  if (action === "start") {
    return ends === "resume" ? "control.pausedManualStartResume" : "control.pausedManualStart";
  }
  if (ends === "next_plug_in") {
    return "control.pausedManualStopNextPlugIn";
  }
  return ends === "resume" ? "control.pausedManualStopResume" : "control.pausedManualStop";
}

/**
 * The figures of a charge after a missed departure: the car's level of its target (whole percent), else the energy
 * delivered of the energy asked for; `null` when neither is known.
 */
function catchUpFigures(
  language: Language,
  p: Record<string, StatusParam>,
): { kwh: boolean; params: Record<string, string> } | null {
  const target = num(p["target"]);
  const level = num(p["level"]);
  if (target !== null && level !== null) {
    return {
      kwh: false,
      params: { level: formatNumber(language, Math.floor(level), 0), target: formatNumber(language, target, 0) },
    };
  }
  const kwh = num(p["kwh"]);
  const requested = num(p["requested_kwh"]);
  if (target === null && kwh !== null && requested !== null) {
    return {
      kwh: true,
      params: { kwh: formatNumber(language, kwh, 1), requested: formatNumber(language, requested, 1) },
    };
  }
  return null;
}

/**
 * One status line in words. `publicationAt` is the planning record's `publication_at`, the time the
 * history-based wait names; a line that needs no time ignores it.
 */
export function lineText(
  line: StatusLine,
  format: FormatContext,
  nowMs: number,
  publicationAt: string | null = null,
): string {
  const language = format.language;
  const say = (key: TranslationKey, params: Record<string, string> = {}): string =>
    translate(language, key, params);
  const zoned = hasZone(format);
  const p = line.params;
  const basis = basisWording(line);
  if (basis !== null) {
    return say(basis.key, basis.params);
  }
  switch (line.code) {
    case "paused": {
      if (p["choice"] === "manual") {
        return say(manualPauseKey(p["action"], p["ends"]));
      }
      const until = ms(p["until"]);
      if (until === null) {
        return say("control.pausedIndefinitely");
      }
      return zoned ? say("control.pausedUntil", { time: momentText(format, until, nowMs) }) : say("status.pausedShort");
    }
    case "charging_now": {
      const until = ms(p["until"]);
      return until === null || !zoned
        ? say("status.chargingNowOpen")
        : say("status.chargingNow", { time: clock(format, until) });
    }
    case "topping_off": {
      // Past the plan's last window, the car finishes a charge to its own limit: until it stops by itself.
      const until = ms(p["until"]);
      return until === null || !zoned
        ? say("status.toppingOffOpen")
        : say("status.toppingOff", { time: clock(format, until) });
    }
    case "charging_after_departure": {
      // The departure passed short of the plan's need: the car charges on at once, at most until `until`, with the
      // target and the car's level, or the energy delivered and asked for.
      const until = ms(p["until"]);
      const time = until === null || !zoned ? null : clock(format, until);
      const shown = catchUpFigures(language, p);
      if (shown === null) {
        return say("status.chargingAfterDepartureOpen");
      }
      if (shown.kwh) {
        return time === null
          ? say("status.chargingAfterDepartureKwhNoTime", shown.params)
          : say("status.chargingAfterDepartureKwh", { ...shown.params, time });
      }
      return time === null
        ? say("status.chargingAfterDepartureNoTime", shown.params)
        : say("status.chargingAfterDeparture", { ...shown.params, time });
    }
    case "not_reached_after_departure": {
      // That charge reached its end short of the need: where it ended.
      const shown = catchUpFigures(language, p);
      if (shown === null) {
        return say("status.notReachedAfterDepartureOpen");
      }
      return say(shown.kwh ? "status.notReachedAfterDepartureKwh" : "status.notReachedAfterDeparture", shown.params);
    }
    case "waiting_for_publication": {
      const at = ms(p["publication_at"]);
      return at === null || !zoned
        ? say("status.waitingForPublicationNoTime")
        : say("status.waitingForPublication", { time: clock(format, at) });
    }
    case "waiting_for_history": {
      // SpotNav waits for the prices of the weekday's hours, which have been cheaper over the last weeks:
      // when they come is the planning record's publication time, worded only while it is still ahead.
      const weekday = weekdaySingular(language, num(p["weekday"]) ?? Number.NaN);
      const percent = num(p["percent"]);
      const weeks = num(p["weeks"]);
      if (weekday === null || percent === null || weeks === null) {
        return say("status.waitingForHistoryNoDetail");
      }
      const detail = {
        weekday,
        percent: formatNumber(language, percent, 0),
        weeks: formatNumber(language, weeks, 0),
      };
      const at = publicationAt === null ? null : ms(publicationAt);
      return at === null || at <= nowMs || !zoned
        ? say("status.waitingForHistory", detail)
        : say("status.waitingForHistoryAt", { ...detail, time: clock(format, at) });
    }
    case "buying_before_publication":
      return say("status.buyingBeforePublication", { kwh: formatNumber(language, num(p["kwh"]) ?? 0, 1) });
    case "auto_planned":
    case "auto_installed": {
      const start = ms(p["start"]);
      return start === null || !zoned
        ? say("status.scheduledNoTime")
        : say(STATUS_WORDING[line.code], { time: clock(format, start) });
    }
    case "proposal_pending": {
      const at = ms(p["installs_at"]);
      return at === null || !zoned
        ? say("status.proposalPending")
        : say("status.proposalPendingAt", { time: momentText(format, at, nowMs) });
    }
    case "held_until_window": {
      const time = ms(p["time"]);
      return time === null || !zoned
        ? say("status.scheduledNoTime")
        : say("status.heldUntilWindow", { time: clock(format, time) });
    }
    case "plan_energy":
      return say("status.planEnergy", { kwh: formatNumber(language, num(p["kwh"]) ?? 0, 1) });
    case "plan_cost":
      return say("status.planCost", { cost: moneyText(p, format, 2) });
    case "plan_saving":
      // "About": the comparison is an estimate, so one decimal is enough.
      return say("status.planSaving", { amount: moneyText(p, format, 1) });
    case "plan_distance":
      return say("status.planDistance", { distance: distanceText(language, num(p["mil"]) ?? 0, format.countries) });
    case "solar_car_stopped": {
      const time = ms(p["time"]);
      return time === null || !zoned
        ? say("strategy.status.solar.carStoppedNoTime")
        : say("strategy.status.solar.carStopped", { time: clock(format, time) });
    }
    case "solar_no_car_surplus": {
      const kw = num(p["surplus_kw"]);
      return kw === null
        ? say("strategy.status.solar.noCarSurplus")
        : say("strategy.status.solar.noCarSurplusKw", { kw: formatNumber(language, kw, 1) });
    }
    case "solar_charging": {
      const amps = num(p["requested_a"]);
      return amps === null
        ? say("strategy.status.solar.chargingUnknown")
        : say("strategy.status.solar.charging", { amps: limitText(language, amps, format) });
    }
    case "solar_charging_one_phase": {
      // The sun switched the charge to one phase: the power is the current on that one phase.
      const amps = num(p["requested_a"]);
      const kw = amps === null || amps <= 0 ? null : nominalPowerKw(amps, 1);
      return kw === null
        ? say("strategy.status.solar.chargingOnePhaseUnknown")
        : say("strategy.status.solar.chargingOnePhase", { kw: formatNumber(language, kw, 1) });
    }
    case "hybrid_grid": {
      const start = ms(p["window_start"]);
      const end = ms(p["window_end"]);
      const window = start !== null && end !== null && zoned ? ` ${clock(format, start)}–${clock(format, end)}` : "";
      const grid = say("strategy.status.hybrid.grid", {
        grid: formatNumber(language, num(p["grid_kwh"]) ?? 0, 1),
        window,
      });
      const credit = num(p["credit_kwh"]);
      if (credit === null || credit <= 0) {
        return grid;
      }
      const sunStart = ms(p["sun_start"]);
      const sunEnd = ms(p["sun_end"]);
      const kwh = formatNumber(language, credit, 1);
      return sunStart !== null && sunEnd !== null && zoned
        ? `${grid}${say("strategy.status.hybrid.creditSuffixWindow", { credit: kwh, from: clock(format, sunStart), to: clock(format, sunEnd) })}`
        : `${grid}${say("strategy.status.hybrid.creditSuffix", { credit: kwh })}`;
    }
    case "solar_forecast": {
      // The sun the forecast promises for the rest of today, else tomorrow, with its hours.
      const start = ms(p["start"]);
      const end = ms(p["end"]);
      const kwh = formatNumber(language, num(p["kwh"]) ?? 0, 1);
      if (start === null || end === null || !zoned) {
        return say("strategy.status.solar.forecastNoTime", { kwh });
      }
      const today = localDayKey(start, format.timeZone) === localDayKey(nowMs, format.timeZone);
      return say(today ? "strategy.status.solar.forecast" : "strategy.status.solar.forecastTomorrow", {
        kwh,
        from: clock(format, start),
        to: clock(format, end),
      });
    }
    case "car_refuses":
      return say(...carRefusesWording(language, p));
    case "car_ended_waiting": {
      // The car ended the plan's charge short of the target: at the level it ended at, "~" and "estimated" when that
      // came from the delivered energy, and the plan waits for the car's own level.
      const soc = num(p["soc_percent"]);
      if (soc === null) {
        return say("status.carEndedWaitingUnknown");
      }
      const level = formatNumber(language, soc, 0);
      return say(p["estimated"] === true ? "status.carEndedWaitingEstimate" : "status.carEndedWaiting", { soc: level });
    }
    case "car_ended_done":
      // The car stopped the plan's charge by itself and nothing shows it has room: the plan charges it again after
      // midnight (`until`) or once its level shows room; Start charges it now.
      return say("status.carEndedDone");
    case "balancing_paused": {
      // Load balancing paused the plan's charge: why (the house, or a home battery charging from the grid) and when
      // it is tried again, or that it is when there is room.
      const battery = p["cause"] === "battery_shares_fuse";
      const at = ms(p["retry_at"]);
      if (at === null || !zoned) {
        return say(battery ? "status.balancingPausedBatteryRoom" : "status.balancingPausedHouseRoom");
      }
      return say(battery ? "status.balancingPausedBattery" : "status.balancingPausedHouse", { time: clock(format, at) });
    }
    case "import_target_held": {
      // The site's import target, not the fuse, holds the car: to what, the target, and the hour's mean so far.
      const limit = num(p["limit_a"]);
      const peak = monthPeak(p);
      const kw = {
        target: formatFixed(language, num(p["target_kw"]) ?? 0, 1),
        hour: formatFixed(language, num(p["hour_kw"]) ?? 0, 1),
        set: formatFixed(language, num(p["set_kw"]) ?? 0, 1),
      };
      if (limit === null) {
        return say(peak ? "status.importTargetHeldPeakNoLimit" : "status.importTargetHeldNoLimit", kw);
      }
      return say(peak ? "status.importTargetHeldPeak" : "status.importTargetHeld", {
        ...kw,
        limit: limitText(language, limit, format),
      });
    }
    case "import_target_paused": {
      // Paused to the next clock hour so the running one stays under the target.
      const target = formatFixed(language, num(p["target_kw"]) ?? 0, 1);
      const until = ms(p["until"]);
      // The house alone over the target: said in place of "so the hour stays under it", which it does not.
      const house = p["house_over"] === true;
      const peak = monthPeak(p);
      const set = formatFixed(language, num(p["set_kw"]) ?? 0, 1);
      if (until === null || !zoned) {
        const key = house
          ? peak
            ? "status.importTargetPausedHousePeakNextHour"
            : "status.importTargetPausedHouseNextHour"
          : peak
            ? "status.importTargetPausedPeakNextHour"
            : "status.importTargetPausedNextHour";
        return say(key, { target, set });
      }
      const key = house
        ? peak
          ? "status.importTargetPausedHousePeak"
          : "status.importTargetPausedHouse"
        : peak
          ? "status.importTargetPausedPeak"
          : "status.importTargetPaused";
      return say(key, { target, set, time: clock(format, until) });
    }
    case "import_target_house_over":
      return say(monthPeak(p) ? "status.importTargetHouseOverPeak" : "status.importTargetHouseOver", {
        target: formatFixed(language, num(p["target_kw"]) ?? 0, 1),
        set: formatFixed(language, num(p["set_kw"]) ?? 0, 1),
      });
    case "import_target_at_risk": {
      // Under the target the plan misses its departure: by how much, and when.
      const departure = ms(p["departure"]);
      const peak = monthPeak(p);
      const params = {
        target: formatFixed(language, num(p["target_kw"]) ?? 0, 1),
        kwh: formatNumber(language, num(p["missing_kwh"]) ?? 0, 0),
        set: formatFixed(language, num(p["set_kw"]) ?? 0, 1),
      };
      return departure === null || !zoned
        ? say(peak ? "status.importTargetAtRiskPeakNoTime" : "status.importTargetAtRiskNoTime", params)
        : say(peak ? "status.importTargetAtRiskPeak" : "status.importTargetAtRisk", {
            ...params,
            // The coming night's departure by its time, as the notification says it; one further ahead with its day.
            time: departure - nowMs < 24 * 3600 * 1000 ? clock(format, departure) : momentText(format, departure, nowMs),
          });
    }
    case "import_target_released": {
      // The target is set aside for this charge until its departure: by a person, or by the plan's own choice.
      const departure = ms(p["departure"]);
      const automatic = p["automatic"] === true;
      if (p["departure"] === null && !automatic) {
        // A person's release with no departure ahead (a Start): until the car is unplugged.
        return say("status.importTargetReleasedUnplug");
      }
      if (departure === null || !zoned) {
        return say(automatic ? "status.importTargetReleasedAutoNoTime" : "status.importTargetReleasedNoTime");
      }
      const time = momentText(format, departure, nowMs);
      return say(automatic ? "status.importTargetReleasedAuto" : "status.importTargetReleased", { time });
    }
    case "charger_circuit_limited":
      return say("issue.circuitLimited", { limit: limitText(language, num(p["limit_a"]) ?? 0, format) });
    case "fuse_exceeded_lb_off":
      return say("issue.fuseExceededLbOff", fuseExceededParams(language, p));
    case "load_balancing_limited": {
      const limit = num(p["limit_a"]);
      return limit === null
        ? say("status.loadBalancingLimited")
        : say(loadBalancingLimitKey(p["cause"]), { limit: limitText(language, limit, format) });
    }
    case "settings_incomplete": {
      // Setup, not a fault: name what is still needed in words; a key with no words is left out, never shown raw.
      const names = missingFieldKeys(p["missing"]);
      if (names.length === 0) {
        return say("issue.incompleteSettings");
      }
      return names.length === 1 && names[0] === "status.missing.area"
        ? say("status.finishSetupArea")
        : say("status.finishSetup", { fields: names.map((key) => say(key)).join(", ") });
    }
    case "soc_unreadable":
      return socUnreadableText(format, p, nowMs);
    case "target_reached": {
      // Told with the time of the stop. Without one (or without the market's zone) the age of the reading the
      // stop was made on, as before: an estimate says so; a reading under a minute old is "just now".
      const soc = formatNumber(language, num(p["soc_percent"]) ?? 0, 0);
      const estimated = p["basis"] === "estimate";
      const stoppedAt = ms(p["stopped_at"]);
      if (stoppedAt !== null && zoned) {
        const time = momentText(format, stoppedAt, nowMs);
        return say(estimated ? "status.targetStoppedEstimateAt" : "status.targetStoppedAt", { soc, time });
      }
      const ageS = num(p["reading_age_s"]);
      const age =
        ageS === null || ageS < 60
          ? null
          : ageS < 3600
            ? say("status.targetAgeMinutes", { n: formatNumber(language, Math.floor(ageS / 60), 0) })
            : say("status.targetAgeHours", { n: formatNumber(language, Math.floor(ageS / 3600), 0) });
      if (age === null) {
        if (estimated) {
          return say("status.targetStoppedEstimate", { soc });
        }
        return ageS === null ? say("status.targetStopped", { soc }) : say("status.targetStoppedNow", { soc });
      }
      return say(estimated ? "status.targetStoppedEstimateAge" : "status.targetStoppedAge", { soc, age });
    }
    case "site_measurement_problem":
      return measurementLineText(language, p);
    case "site_current_negative":
      return negativeCurrentText(language, strings(p["phases"]));
    case "remaining_need_estimated": {
      const need = needEstimated(language, p);
      return say(need.key, need.params);
    }
    case "need_limited_by_room":
      return say("status.needLimitedByRoom", { kwh: formatNumber(language, num(p["kwh"]) ?? 0, 1) });
    case "filling_to_limit":
      return say("status.fillingToLimit", { kwh: formatNumber(language, num(p["kwh"]) ?? 0, 1) });
    case "fill_room_unknown":
      return say("status.fillRoomUnknown", { kwh: formatNumber(language, num(p["kwh"]) ?? 0, 1) });
    case "battery_size_learned":
      return say("status.batterySizeLearned", { kwh: formatNumber(language, num(p["kwh"]) ?? 0, 0) });
    case "charging_to_vehicle_limit":
      return say("status.chargingToVehicleLimit", { percent: formatNumber(language, num(p["percent"]) ?? 100, 0) });
    case "sun_past_target": {
      // 100 % is also a car whose limit cannot be read: the car ends the charge itself, so say full, not a limit.
      const percent = num(p["percent"]) ?? 100;
      return percent >= 100
        ? say("strategy.status.sunPastTargetFull")
        : say("strategy.status.sunPastTarget", { percent: formatNumber(language, percent, 0) });
    }
    case "guest_planned": {
      // A guest car's amount, by the departure when it has one: "Guest car · 10 kWh by 07:00".
      const kwh = formatNumber(language, num(p["kwh"]) ?? 0, 1);
      const departure = ms(p["departure"]);
      return departure === null || !zoned
        ? say("status.guestPlannedNoTime", { kwh })
        : say("status.guestPlanned", { kwh, time: clock(format, departure) });
    }
    case "min_soc_charging":
      return say("status.minSocCharging", { percent: formatNumber(language, num(p["percent"]) ?? 0, 0) });
    case "duplicate_charger":
      return say("issue.duplicateCharger", { other: typeof p["other"] === "string" ? p["other"] : "" });
    case "charger_own_mode":
      return say("issue.ownMode", ownModeParams(language, p, format.entityWords));
    case "departure_shortfall": {
      const departure = ms(p["departure"]);
      const wording = shortfallWording(language, p, departure === null || !zoned ? null : clock(format, departure));
      return say(wording.key, wording.params);
    }
    case "planning_unavailable":
      return say(planningUnavailableKey(p["reason"]));
    case "charger_unavailable": {
      const key = chargerProblemKey(p["problem"]);
      return key === null ? say("issue.chargerMissing") : say(key, { entity: typeof p["entity"] === "string" ? p["entity"] : "" });
    }
    default:
      return say(STATUS_WORDING[line.code]);
  }
}

/** The status with the charger's name in every line's params, for the lines that name the site's page for it. */
export function statusForCharger(status: Status | null, charger: string): Status | null {
  return status === null
    ? null
    : { ...status, lines: status.lines.map((line) => ({ ...line, params: { ...line.params, charger } })) };
}

/** Whether a line sends the reader to the site's settings for the charger's own measured current. */
export function statusNeedsSiteSettings(status: Status | null): boolean {
  return (
    status?.lines.some((line) => line.code === "solar_charger_current_missing" && entityOf(line.params) === null) ??
    false
  );
}

/**
 * The car takes no current the charger offers below its target, and SpotNav could not start the charge in the car: the
 * level and the target (capped by the car's own limit) as whole percents, or without them when either is not known.
 */
function carRefusesWording(
  language: Language,
  p: Readonly<Record<string, StatusParam>>,
): [TranslationKey, Record<string, string>] {
  const soc = num(p["soc_percent"]);
  const target = num(p["target"]);
  if (soc === null || target === null) {
    return ["issue.carRefusesNoLevel", {}];
  }
  return ["issue.carRefuses", { soc: formatNumber(language, soc, 0), target: formatNumber(language, target, 0) }];
}

/** The suggestion note has its own muted line, never a part of the plan line. */
const NOTE_CODE = "settings_suggested";

export function statusText(
  status: Status | null,
  format: FormatContext,
  nowMs: number,
  publicationAt: string | null = null,
): string | null {
  if (status === null) {
    return null;
  }
  const lines = status.lines.filter((line) => line.code !== NOTE_CODE);
  if (lines.length === 0) {
    return null;
  }
  const parts = lines.map((line) => lineText(line, format, nowMs, publicationAt));
  return parts
    .map((part, index) => (index < parts.length - 1 ? part.replace(/[.。]$/u, "") : part))
    .join(" · ");
}

/** The codes of the lines `statusText` joins into the headline, in its order. */
export function statusLineCodes(status: Status | null): string[] {
  return status === null ? [] : status.lines.filter((line) => line.code !== NOTE_CODE).map((line) => line.code);
}

/** The block's own "suggested from your location" note, or `null`. */
export function statusNote(status: Status | null, format: FormatContext, nowMs: number): string | null {
  const line = status?.lines.find((entry) => entry.code === NOTE_CODE);
  return line === undefined ? null : lineText(line, format, nowMs);
}

function reasonOf(line: StatusLine): string | null {
  const reason = line.params["reason"];
  return typeof reason === "string" && reason !== "" ? reason : null;
}

/**
 * The Info dialog's list: the block's own non-normal lines, worded. Severity is the line's tone.
 * A normal line is never an item to review, whatever the block's tone says.
 */
export function issuesOf(
  status: Status | null,
  language: Language,
  words?: EntityWords,
  format?: FormatContext,
  nowMs?: number,
): Issue[] {
  if (status === null) {
    return [];
  }
  const issues: Issue[] = [];
  for (const line of status.lines) {
    const severity = STATUS_CODE_TABLE[line.code][0];
    if (severity === "normal") {
      continue;
    }
    if (line.code === "import_target_at_risk") {
      // The plan misses its departure under the import target: said with the one press that sets it aside.
      issues.push({
        code: line.code,
        severity,
        textKey: "status.importTargetAtRiskNoTime",
        params: {
          target: formatFixed(language, num(line.params["target_kw"]) ?? 0, 1),
          kwh: formatNumber(language, num(line.params["missing_kwh"]) ?? 0, 0),
        },
        technical: null,
        ...(format === undefined ? {} : { text: lineText(line, format, nowMs ?? Date.now()) }),
        // Offered where the plan asks; a plan set to hold the target only says what will be missing.
        ...(line.params["releasable"] === false
          ? {}
          : {
              fix: {
                entity: "",
                value: "",
                action: "release_import_target" as const,
                labelKey: "issue.importTargetRelease" as const,
                labelParams: {},
              },
            }),
      });
      continue;
    }
    if (line.code === "site_measurement_problem") {
      issues.push({
        code: line.code,
        severity,
        textKey: STATUS_WORDING[line.code],
        params: {},
        technical: null,
        text: measurementLineText(language, line.params),
      });
      continue;
    }
    if (line.code === "site_current_negative") {
      issues.push({
        code: line.code,
        severity,
        textKey: STATUS_WORDING[line.code],
        params: { phases: listOf(language, strings(line.params["phases"])) },
        technical: null,
        text: negativeCurrentText(language, strings(line.params["phases"])),
      });
      continue;
    }
    const basis = basisWording(line);
    if (basis !== null) {
      issues.push({ code: line.code, severity, textKey: basis.key, params: basis.params, technical: null });
      continue;
    }
    if (line.code === "remaining_need_estimated") {
      const need = needEstimated(language, line.params);
      issues.push({ code: line.code, severity, textKey: need.key, params: need.params, technical: null });
      continue;
    }
    if (line.code === "soc_unreadable") {
      // Said with the place to fix it when the car's integration waits for a login or failed to start.
      const problem = line.params["problem"];
      const fixable = (problem === "reauth" || problem === "setup_error") && typeof line.params["integration"] === "string";
      issues.push({
        code: line.code,
        severity,
        textKey: "status.socUnreadable.plain",
        params: { cause: translate(language, "status.socUnreadable.cause") },
        technical: null,
        ...(format === undefined ? {} : { text: socUnreadableText(format, line.params, nowMs ?? Date.now()) }),
        ...(fixable
          ? {
              fix: {
                entity: "",
                value: DEVICES_AND_SERVICES_PATH,
                action: "open_integrations" as const,
                labelKey: "issue.socUnreadable.open" as const,
                labelParams: {},
              },
            }
          : {}),
      });
      continue;
    }
    if (line.code === "fill_room_unknown") {
      const kwh = formatNumber(language, num(line.params["kwh"]) ?? 0, 1);
      issues.push({ code: line.code, severity, textKey: "status.fillRoomUnknown", params: { kwh }, technical: null });
      continue;
    }
    if (line.code === "departure_shortfall") {
      // The dialog has no market zone to tell the departure's clock time in: the sentence without it.
      const wording = shortfallWording(language, line.params, null);
      issues.push({ code: line.code, severity, textKey: wording.key, params: wording.params, technical: null });
      continue;
    }
    if (line.code === "planning_unavailable") {
      issues.push({
        code: line.code,
        severity,
        textKey: planningUnavailableKey(line.params["reason"]),
        params: {},
        technical: reasonOf(line),
      });
      continue;
    }
    if (line.code === "charger_own_mode") {
      const value = typeof line.params["value"] === "string" ? line.params["value"] : null;
      const entity = typeof line.params["entity"] === "string" ? line.params["entity"] : "";
      issues.push({
        code: line.code,
        severity,
        textKey: "issue.ownMode",
        params: ownModeParams(language, line.params, words),
        technical: null,
        // A mode read from a sensor has no setting on the device page to change.
        ...(entity.startsWith("sensor.") ? {} : { hintKey: "issue.ownMode.where" }),
        ...(value === null || entity === ""
          ? {}
          : { fix: ownModeFix(entity, value, words) }),
      });
      continue;
    }
    if (line.code === "charger_disabled" && typeof line.params["entity"] === "string" && line.params["entity"] !== "") {
      issues.push({
        code: line.code,
        severity,
        textKey: STATUS_WORDING[line.code],
        params: {},
        technical: null,
        fix: { entity: line.params["entity"], value: "on", labelKey: "issue.chargerDisabled.turnOn", labelParams: {} },
      });
      continue;
    }
    if (line.code === "car_refuses") {
      const [textKey, params] = carRefusesWording(language, line.params);
      issues.push({ code: line.code, severity, textKey, params, technical: null });
      continue;
    }
    if (line.code === "charger_circuit_limited") {
      const limit = limitText(language, num(line.params["limit_a"]) ?? 0, format);
      issues.push({ code: line.code, severity, textKey: "issue.circuitLimited", params: { limit }, technical: null });
      continue;
    }
    if (line.code === "fuse_exceeded_lb_off") {
      issues.push({
        code: line.code,
        severity,
        textKey: STATUS_WORDING[line.code],
        params: fuseExceededParams(language, line.params),
        technical: null,
      });
      continue;
    }
    if (line.code === "duplicate_charger") {
      const other = typeof line.params["other"] === "string" ? line.params["other"] : "";
      issues.push({ code: line.code, severity, textKey: STATUS_WORDING[line.code], params: { other }, technical: null });
      continue;
    }
    if (line.code === "charger_unavailable") {
      const key = chargerProblemKey(line.params["problem"]);
      const entity = typeof line.params["entity"] === "string" ? line.params["entity"] : "";
      issues.push({ code: line.code, severity, textKey: key ?? STATUS_WORDING[line.code], params: key === null ? {} : { entity }, technical: null });
      continue;
    }
    const limit = line.code === "load_balancing_limited" ? num(line.params["limit_a"]) : null;
    issues.push({
      code: line.code,
      severity,
      textKey:
        line.code === "load_balancing_limited"
          ? limit === null
            ? "status.loadBalancingLimited"
            : loadBalancingLimitKey(line.params["cause"])
          : STATUS_WORDING[line.code],
      params: limit === null ? {} : { limit: limitText(language, limit, format) },
      technical: reasonOf(line),
    });
    if (line.code === "settings_incomplete") {
      // In words only: a key this card has no words for is left out (`missingFieldKeys`).
      const names = missingFieldKeys(line.params["missing"]);
      if (names.length > 0) {
        issues.push({
          code: "missing_settings",
          severity,
          textKey: "issue.missingSettings",
          params: { fields: names.map((key) => translate(language, key)).join(", ") },
          technical: null,
        });
      }
    }
  }
  return issues;
}
