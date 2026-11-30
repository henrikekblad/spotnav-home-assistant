// The shared settings popover's answers, decoded strictly as the heat card's are (`heat-model.ts`): the site block
// (`spotnav/get_site_settings_view`, `spotnav/list_sites`, backend `api/site_view.py`) and the site's battery control
// status (`spotnav/battery_control`, backend `api/battery_control.py`, codes in `docs/home-battery.md`). A missing,
// mistyped or unknown key makes the answer unreadable. The verification report and the trial are passed through as
// they are (the card reads only the report's mode outcomes, defensively).

import { A, fits, N, O, type Spec } from "./heat-model";
import type { AreaOverride } from "./types";
import {
  decodeFiscal,
  decodeGridTariff,
  decodeSite,
  priceProviderOrNull,
  priceSourceOrNull,
  type Fiscal,
  type GridTariffBlock,
  type PriceProvider,
  type PriceSourceBlock,
  type Site,
} from "./validate";

export const SITE_VIEW_API_VERSION = 1;
export const BATTERY_CONTROL_API_VERSION = 1;

export interface SiteListEntry {
  site_id: string;
  name: string;
  charger_ids: string[];
}

export interface SiteSetupItem {
  id: string;
  dismissible: boolean;
  field?: string;
  value?: boolean;
}

export interface SiteView {
  api_version: number;
  site_id: string;
  name: string;
  charger_ids: string[];
  writable: boolean;
  price: { entry_id: string; title: string | null; area_id: string; area_name: string | null } | null;
  battery: { found: boolean };
  /** Whether the site can measure an import target (no: a direct site without the meter's total grid power). */
  import_target: { available: boolean; reason: string | null };
  setup: { items: SiteSetupItem[] };
  /** The price section's model, `null` exactly where `price` is (no electricity price applies to the site). */
  price_settings: SitePriceSettings | null;
  /** The site's own `site` block (solar forecast sources, load balancing), `null` while the site is not running. */
  site: Site | null;
  /** The site's one priority list (`site/priority.py`), top first; `null` from a Home Assistant before it. */
  priority: SitePriority | null;
  /** "No export at negative prices" (`battery/export_shell.py`); `null` from a Home Assistant before it or while the
   * site is not running. */
  export_curtail: SiteExportCurtail | null;
}

/** The site's switch for its export limit: shown only where `found`; `need` is at most one thing the person can act
 * on (`control_disabled`, `limit_unset`, `not_obeyed`, `import_rose`, `not_taken`, `needs_hacs_integration:<repo>`, `beta_only`,
 * `no_grid_reading`); `saving` what exporting at a negative sell price cost in the last `days`. */
export interface SiteExportCurtail {
  found: boolean;
  enabled: boolean;
  brand: string | null;
  state: string;
  beta: boolean;
  need: string | null;
  entity_id: string | null;
  saving: {
    days: number;
    kwh: number;
    minor: number;
    blocked_minor: number;
    major_unit: string | null;
    minor_unit: string | null;
  };
  writable: boolean;
}

/** One row of the priority list: `charger:<entry id>` (named by `name`) or a fixed load id the card names itself. */
export interface SitePriorityRow {
  id: string;
  name: string | null;
}

/** The priority list's rows the site has, top first (gets energy first, gives way last); `writable` for an admin. */
export interface SitePriority {
  order: SitePriorityRow[];
  writable: boolean;
}

/** The area's facts the price section words its rows with; `null` while the area list does not name the area. */
export interface SiteMarket {
  area_id: string;
  area_name: string | null;
  countries: string[] | null;
  timezone: string | null;
  currency: string | null;
  major_unit: string | null;
  minor_unit: string | null;
}

/** The dashboard's price blocks, read for the site (`api/site_view.py:price_settings_block`). */
export interface SitePriceSettings {
  market: SiteMarket;
  fiscal: Fiscal | null;
  /** The price entry's stored row, which `spotnav/update_price` writes. */
  fees: AreaOverride;
  provider: PriceProvider | null;
  price_source: PriceSourceBlock;
  grid_tariff: GridTariffBlock;
}

export interface BatteryOptions {
  battery_control_enabled: boolean;
  battery_control_shadow_only: boolean;
  battery_control_ai_takeover_ack: boolean;
  battery_control_import_limit_acts: boolean;
  /** The person accepted that a fuse may trip if Home Assistant stops during a grid charge of the home battery
   * (`false` from a Home Assistant before the key). */
  battery_control_accept_ha_down: boolean;
  /** self_consumption | balanced | max_profit; the only one that may sell. */
  battery_mode: string;
  /** The site's own wear per kWh each way in the area's minor unit; `null` for the currency's default (and from a
   * Home Assistant before the key). */
  battery_wear_minor_per_kwh: number | null;
}

export interface BatteryStatus {
  /** Whether the site's battery facts name a battery (`true` from a Home Assistant before the key). */
  battery_found: boolean;
  /** Set when SpotNav may only read the battery (`remote_homeassistant`: mirrored from another Home Assistant), `null`
   * otherwise and from a Home Assistant before the key. */
  battery_read_only: string | null;
  options: BatteryOptions;
  state: string;
  line: string;
  key: string;
  report: unknown;
  allowed_actions: string[];
  verification: { started_at: string; mode: string | null; stage: string; modes: string[]; done: string[] } | null;
  waiting_for: string | null;
  needs: string[];
  /** The device that holds the first control to enable (`control_disabled:*`), for a link to its page. */
  device_id: string | null;
  /** The brand's control entities that are disabled in Home Assistant, for the opt-in dialog (`spotnav/battery_control`
   * with `enable_control_entities`); `null` when none is. */
  enable_entities: { integration: string; entities: { entity_id: string; name: string }[] } | null;
  /** The disabled entities that hold a fact the battery plan needs and lacks (`needs`: `size`, `floor`), for one
   * line with a button (`spotnav/battery_control` with `enable_fact_entities`); `null` when none is, and from a Home
   * Assistant that does not send it yet. */
  enable_facts: { integration: string; entities: { entity_id: string; name: string }[]; needs: string[] } | null;
  notes: { code: string; at: string }[];
  /** What cannot be verified of a grid charge now (`notifications/safety.py`), in the words the phones got. */
  safety: { case: string; event: string; key: string; title: string; message: string; since: string; told_at: string | null; urgent: boolean }[];
  /** A cold battery whose own preheating is off (`off`) or whose switch is disabled in Home Assistant (`disabled`),
   * while SpotNav runs it; `null` otherwise, and from a Home Assistant that does not send it yet. */
  preheat: BatteryPreheat | null;
  trial: unknown;
  grid_charge_cap: GridChargeCap;
  /** A grid charge per phase, where the plant takes a target per phase; `null` for a brand without, and from a
   * Home Assistant that does not send it yet. */
  per_phase: PerPhase | null;
  /** The plan's two figures (the wear may be the site's own); `null` while the site has no price area, and from a Home Assistant that
   * does not send it yet. */
  plan_costs: PlanCosts | null;
  /** The tester stage for a battery brand whose control is still being tested (`BatteryControl.tester_view`); `null`
   * for every other brand, and from a Home Assistant that does not send it yet. */
  tester: BatteryTester | null;
}

/** A battery brand still being tested: whether the person signed up (`asked`), the test's result went (`tested`) or
 * the developer's control code was entered (`control_code`). */
export interface BatteryTester {
  stage: string;
  brand: string;
  sent_at: string | null;
  result_sent_at: string | null;
  test_passed: boolean;
  code_entered_at: string | null;
}

/** The battery section's preheating line: the cells' temperature now and the switch to turn on (or enable). */
export interface BatteryPreheat {
  code: string;
  cell_c: number | null;
  entity_id: string;
  device_id: string | null;
}

/** The battery plan's wear per kWh each way and Balanced's selling margin per kWh, in the area's minor unit. */
export interface PlanCosts {
  wear_minor_per_kwh: number;
  /** The currency's default wear; `null` from a Home Assistant that cannot take a wear of the site's own. */
  wear_default_minor_per_kwh: number | null;
  balanced_margin_minor_per_kwh: number;
  major_unit: string;
  minor_unit: string;
}

/** The plant's own grid import limit against the most that still guards the fuse: it limits the total over the
 * phases, so that is less than the fuse (`holds`: shown to act and at most `max_kw`). SpotNav never writes it;
 * `suggested_kw` is what the person may set. */
export interface ImportLimit {
  value_kw: number | null;
  max_kw: number | null;
  suggested_kw: number | null;
  holds: boolean;
  /** Why the site's sources refuse the rule whatever the limit reads (another inverter's sun, a single-phase
   * plant, a charger run through the plant); `null` when they do not. */
  why: string | null;
  /** The same limit held **per phase** by the plant itself (a field-tested recipe, Sigenergy): `null` for a brand
   * without, and from a Home Assistant that does not send it yet. */
  per_phase: ImportLimitPhase | null;
}

/** The plant's import limit as a per-phase hold (`battery/control.py` `_import_limit_status`): `max_kw` is the most it
 * may read to keep every phase under the fuse (`null`: no value can), `holds` whether that rule is in force, `why`
 * the stable code that refuses it (unknown codes are allowed: the card shows nothing for them) and `entity_id` the
 * plant's entity that code points at. */
export interface ImportLimitPhase {
  max_kw: number | null;
  /** What the administrator's tap writes (`import_limit_write_kw`); `null` when the limit already guards, and from a
   * Home Assistant that does not send it. */
  set_kw: number | null;
  holds: boolean;
  why: string | null;
  entity_id: string | null;
}

export interface PerPhase {
  /** `verified`, `pending`, `failed`, or `unavailable` (with `why`). */
  state: string;
  why: string | null;
  /** A grid charge now would run per phase. */
  used: boolean;
  /** Each phase's cap (kW), and what a running charge per phase is commanded at. */
  caps_kw: PhaseValues;
  charging_kw: PhaseValues | null;
}

export type PhaseValues = { L1: number; L2: number; L3: number };

/** Whether accepting the Home Assistant down risk would change anything (`battery/control.py` `_ha_down_status`):
 * `offered` where the HA-down cap binds, `held_kw` that cap with no car counted, `empty_house_kw` what the fuse
 * allows with an empty house. */
export interface HaDown {
  offered: boolean;
  held_kw: number | null;
  empty_house_kw: number | null;
}

export interface GridChargeCap {
  cap_kw: number | null;
  /** `learned`, `learning` (the learned peaks with a further margin while the days are few), `conservative`,
   * `import_limit`, `accepted` (the Home Assistant down risk accepted: the fuse with an empty house) or `error`. */
  rule: string;
  main_fuse_a: number | null;
  /** What the cap would be by the conservative rule, and by the learned peaks without the further margin. */
  cap_conservative_kw: number | null;
  cap_learned_kw: number | null;
  learned: {
    ready: boolean;
    raw_a: PhaseValues | null;
    factor: number;
    margin_a: number;
    peaks_a: PhaseValues | null;
    /** Whether the cap uses the learned peaks (`days_min` days counted), and the further margin it adds to them
     * until `days_needed` (A; `null` while they are not used). */
    usable: boolean;
    extra_margin_a: number | null;
    days_counted: number;
    days_min: number;
    /** The days that count until the learning is done: spread over the day, against `days_min`. */
    days_spread: number;
    /** The counted days, and the hours, that rest on the recorder's history rather than live samples. */
    /** Of them, the days whose history does not count (too many minutes lost to readings that stood still). */
    days_from_history_dropped: number;
    hours_from_history: number;
    days_needed: number;
    /** Whole days still to count before the learned peaks count (0 once ready). */
    days_left: number;
    hours: number;
    minutes: number;
    heat_peak_w: PhaseValues | null;
    exact_a: PhaseValues | null;
    exact_days: number;
    exact_minutes: number;
    basis: string;
  } | null;
  /** `null` for a brand without such a limit, and from a Home Assistant that does not send it yet. */
  import_limit: ImportLimit | null;
  /** `null` from a Home Assistant that does not send it yet. */
  ha_down: HaDown | null;
}

export interface BatteryAnswer {
  api_version: number;
  ok: boolean;
  error: string | null;
  status: BatteryStatus | null;
}

const SITE_LIST = O({ api_version: "number", sites: A(O({ site_id: "string", name: "string", charger_ids: A("string") })) });

const PLAIN_ITEM = O({ id: "string", dismissible: "boolean" });
const WRITING_ITEM = O({ id: "string", dismissible: "boolean", field: "string", value: "boolean" });

const SITE_VIEW = O({
  api_version: "number",
  site_id: "string",
  name: "string",
  charger_ids: A("string"),
  writable: "boolean",
  price: N(O({ entry_id: "string", title: N("string"), area_id: "string", area_name: N("string") })),
  battery: O({ found: "boolean" }),
  import_target: O({ available: "boolean", reason: N("string") }),
  setup: O({ items: A("any") }),
  price_settings: N(
    O({
      market: O({
        area_id: "string",
        area_name: N("string"),
        countries: N(A("string")),
        timezone: N("string"),
        currency: N("string"),
        major_unit: N("string"),
        minor_unit: N("string"),
      }),
      // Each read by the dashboard's own decoder below.
      fiscal: "any",
      fees: O({
        area_id: "string",
        vat: O({ enabled: "boolean", value: N("number") }),
        tax: O({ enabled: "boolean", value: N("number") }),
        transfer: O({ enabled: "boolean", value: N("number") }),
      }),
      provider: "any",
      price_source: "any",
      grid_tariff: "any",
    }),
  ),
  site: "any",
  priority: N(O({ order: A(O({ id: "string", name: N("string") })), writable: "boolean" })),
  export_curtail: N(
    O({
      found: "boolean",
      enabled: "boolean",
      brand: N("string"),
      state: "string",
      beta: "boolean",
      need: N("string"),
      entity_id: N("string"),
      saving: O({
        days: "number",
        kwh: "number",
        minor: "number",
        blocked_minor: "number",
        major_unit: N("string"),
        minor_unit: N("string"),
      }),
      writable: "boolean",
    }),
  ),
});

const OPTIONS = O({
  battery_control_enabled: "boolean",
  battery_control_shadow_only: "boolean",
  battery_control_ai_takeover_ack: "boolean",
  battery_control_import_limit_acts: "boolean",
  battery_control_accept_ha_down: "boolean",
  battery_mode: "string",
  battery_wear_minor_per_kwh: N("number"),
});

const PHASE_VALUES = O({ L1: "number", L2: "number", L3: "number" });

const GRID_CHARGE_CAP = O({
  cap_kw: N("number"),
  rule: "string",
  main_fuse_a: N("number"),
  cap_conservative_kw: N("number"),
  cap_learned_kw: N("number"),
  learned: N(
    O({
      ready: "boolean",
      raw_a: N(PHASE_VALUES),
      factor: "number",
      margin_a: "number",
      peaks_a: N(PHASE_VALUES),
      usable: "boolean",
      extra_margin_a: N("number"),
      days_counted: "number",
      days_min: "number",
      days_spread: "number",
      days_from_history: "number",
      days_from_history_dropped: "number",
      hours_from_history: "number",
      days_needed: "number",
      days_left: "number",
      hours: "number",
      minutes: "number",
      heat_peak_w: N(PHASE_VALUES),
      exact_a: N(PHASE_VALUES),
      exact_days: "number",
      exact_minutes: "number",
      basis: "string",
    }),
  ),
  import_limit: N(
    O({
      value_kw: N("number"),
      max_kw: N("number"),
      suggested_kw: N("number"),
      holds: "boolean",
      why: N("string"),
      per_phase: N(O({ max_kw: N("number"), set_kw: N("number"), holds: "boolean", why: N("string"), entity_id: N("string") })),
    }),
  ),
  ha_down: N(O({ offered: "boolean", held_kw: N("number"), empty_house_kw: N("number") })),
});

const PER_PHASE = O({
  state: "string",
  why: N("string"),
  used: "boolean",
  caps_kw: PHASE_VALUES,
  charging_kw: N(PHASE_VALUES),
});

const STATUS: Spec = O({
  battery_found: "boolean",
  battery_read_only: N("string"),
  options: OPTIONS,
  state: "string",
  line: "string",
  key: "string",
  report: "any",
  allowed_actions: A("string"),
  verification: N(O({ started_at: "string", mode: N("string"), stage: "string", modes: A("string"), done: A("string") })),
  waiting_for: N("string"),
  needs: A("string"),
  device_id: N("string"),
  enable_entities: N(O({ integration: "string", entities: A(O({ entity_id: "string", name: "string" })) })),
  enable_facts: N(O({ integration: "string", entities: A(O({ entity_id: "string", name: "string" })), needs: A("string") })),
  notes: A(O({ code: "string", at: "string" })),
  safety: A(O({ case: "string", event: "string", key: "string", title: "string", message: "string", since: "string", told_at: N("string"), urgent: "boolean" })),
  preheat: N(O({ code: "string", cell_c: N("number"), entity_id: "string", device_id: N("string") })),
  trial: "any",
  grid_charge_cap: GRID_CHARGE_CAP,
  per_phase: N(PER_PHASE),
  plan_costs: N(
    O({
      wear_minor_per_kwh: "number",
      wear_default_minor_per_kwh: N("number"),
      balanced_margin_minor_per_kwh: "number",
      major_unit: "string",
      minor_unit: "string",
    }),
  ),
  tester: N(
    O({
      stage: "string",
      brand: "string",
      sent_at: N("string"),
      result_sent_at: N("string"),
      test_passed: "boolean",
      code_entered_at: N("string"),
    }),
  ),
});

const BATTERY = O({ api_version: "number", ok: "boolean", error: N("string"), status: N(STATUS) });

export type Decoded<T> = { ok: true; value: T } | { ok: false; failure: "unsupported" | "malformed" };

function versioned<T>(raw: unknown, version: number, spec: Spec): Decoded<T> {
  if (typeof raw !== "object" || raw === null) {
    return { ok: false, failure: "malformed" };
  }
  const found = (raw as Record<string, unknown>)["api_version"];
  if (typeof found === "number" && found !== version) {
    return { ok: false, failure: "unsupported" };
  }
  return fits(raw, spec) ? { ok: true, value: raw as T } : { ok: false, failure: "malformed" };
}

export function decodeSiteList(raw: unknown): Decoded<{ api_version: number; sites: SiteListEntry[] }> {
  return versioned(raw, SITE_VIEW_API_VERSION, SITE_LIST);
}

export function decodeSiteView(raw: unknown): Decoded<SiteView> {
  // `import_target` came later: a Home Assistant before it is read as one that can measure it (the row shows).
  // `priority` came later too: absent reads as `null` (no row). So did `export_curtail`.
  const plain = typeof raw === "object" && raw !== null && !Array.isArray(raw) ? (raw as Record<string, unknown>) : null;
  const grown =
    plain === null
      ? raw
      : {
          ...("import_target" in plain ? {} : { import_target: { available: true, reason: null } }),
          ...("priority" in plain ? {} : { priority: null }),
          ...("export_curtail" in plain ? {} : { export_curtail: null }),
          ...plain,
        };
  const decoded = versioned<SiteView>(grown, SITE_VIEW_API_VERSION, SITE_VIEW);
  if (!decoded.ok) {
    return decoded;
  }
  if (!decoded.value.setup.items.every((item) => fits(item, PLAIN_ITEM) || fits(item, WRITING_ITEM))) {
    return { ok: false, failure: "malformed" };
  }
  const price = decodePriceSettings(decoded.value.price_settings);
  const site = decodeSiteBlock(decoded.value.site);
  if (price === undefined || site === undefined || (price === null) !== (decoded.value.price === null)) {
    return { ok: false, failure: "malformed" };
  }
  return { ok: true, value: { ...decoded.value, price_settings: price, site } };
}

/** The price settings through the dashboard's decoders, strictly: `undefined` for anything that does not fit. */
function decodePriceSettings(raw: SitePriceSettings | null): SitePriceSettings | null | undefined {
  if (raw === null) {
    return null;
  }
  const block = raw as unknown as Record<string, unknown>;
  const fiscal = block["fiscal"] === null ? null : decodeFiscal(block["fiscal"]);
  const provider = block["provider"] === null ? null : priceProviderOrNull(block["provider"]);
  const source = priceSourceOrNull(block);
  let tariff: GridTariffBlock;
  try {
    tariff = decodeGridTariff(block["grid_tariff"]);
  } catch {
    return undefined;
  }
  if ((block["fiscal"] !== null && fiscal === null) || (block["provider"] !== null && provider === null) || source === null) {
    return undefined;
  }
  return { ...raw, fiscal, provider, price_source: source, grid_tariff: tariff };
}

function decodeSiteBlock(raw: unknown): Site | null | undefined {
  if (raw === null) {
    return null;
  }
  try {
    return typeof raw === "object" ? decodeSite(raw as Record<string, unknown>) : undefined;
  } catch {
    return undefined;
  }
}

/** The answer with the blocks a Home Assistant before them does not send read as `null` (the payload only grows):
 * `status.per_phase`, `status.plan_costs`, `status.preheat`, `status.enable_facts`, `status.battery_found` (`true`),
 * `status.battery_read_only` (`null`), `status.safety` (none),
 * `status.grid_charge_cap.import_limit`, its `per_phase` (also absent for a brand without) and that block's
 * `entity_id`, `status.grid_charge_cap.ha_down`, `status.options.battery_control_accept_ha_down` (`false`),
 * `status.options.battery_wear_minor_per_kwh` and `status.plan_costs.wear_default_minor_per_kwh` (`null`),
 * `status.tester` (`null`).
 * Anything else is left for the strict decoder. */
function withLaterBlocks(raw: unknown): unknown {
  const status = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>)["status"] : null;
  if (typeof status !== "object" || status === null || Array.isArray(status)) {
    return raw;
  }
  const block = status as Record<string, unknown>;
  const cap = block["grid_charge_cap"];
  const plainCap = typeof cap === "object" && cap !== null && !Array.isArray(cap);
  const options = block["options"];
  const costs = block["plan_costs"];
  return {
    ...(raw as Record<string, unknown>),
    status: {
      ...block,
      ...(plainCap ? { grid_charge_cap: withImportLimit(cap as Record<string, unknown>) } : {}),
      ...(isPlain(options)
        ? { options: { battery_control_accept_ha_down: false, battery_wear_minor_per_kwh: null, ...options } }
        : {}),
      per_phase: block["per_phase"] ?? null,
      plan_costs: isPlain(costs) ? { wear_default_minor_per_kwh: null, ...costs } : (costs ?? null),
      preheat: block["preheat"] ?? null,
      enable_facts: block["enable_facts"] ?? null,
      safety: block["safety"] ?? [],
      battery_found: block["battery_found"] ?? true,
      battery_read_only: block["battery_read_only"] ?? null,
      tester: block["tester"] ?? null,
    },
  };
}

function isPlain(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** `grid_charge_cap` with `import_limit`, its `per_phase`, that block's `entity_id` and `ha_down` read as `null` when
 * absent. */
function withImportLimit(cap: Record<string, unknown>): Record<string, unknown> {
  const limit = cap["import_limit"];
  const haDown = cap["ha_down"] ?? null;
  if (!isPlain(limit)) {
    return { ...cap, import_limit: limit ?? null, ha_down: haDown };
  }
  const phase = limit["per_phase"];
  return {
    ...cap,
    ha_down: haDown,
    import_limit: { ...limit, per_phase: isPlain(phase) ? { entity_id: null, set_kw: null, ...phase } : (phase ?? null) },
  };
}

export function decodeBatteryControl(raw: unknown): Decoded<BatteryAnswer> {
  const decoded = versioned<BatteryAnswer>(withLaterBlocks(raw), BATTERY_CONTROL_API_VERSION, BATTERY);
  if (decoded.ok && decoded.value.ok !== (decoded.value.error === null)) {
    return { ok: false, failure: "malformed" };
  }
  return decoded;
}

/** Each mode's last outcome in the verification report (`{modes: {hold: {outcome}}}`), read defensively. */
export function reportOutcomes(report: unknown): Record<string, string> {
  if (typeof report !== "object" || report === null) {
    return {};
  }
  const modes = (report as Record<string, unknown>)["modes"];
  if (typeof modes !== "object" || modes === null) {
    return {};
  }
  const found: Record<string, string> = {};
  for (const [mode, row] of Object.entries(modes as Record<string, unknown>)) {
    const outcome = typeof row === "object" && row !== null ? (row as Record<string, unknown>)["outcome"] : null;
    if (typeof outcome === "string") {
      found[mode] = outcome;
    }
  }
  return found;
}
