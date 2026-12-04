// The house card (SpotNav 3.0 preview): the decoder on the backend's own fixtures, the body's chart, lines and
// details, and the element asking `spotnav/get_house` for its site.

import { readFileSync } from "node:fs";
import { join } from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LANGUAGES, translate } from "../src/i18n";
import { HOUSE_CARD_ELEMENT, parseHouseConfig, SpotnavHouseCard } from "../src/house-card";
import { houseChartHeight, renderHouseChart } from "../src/house-chart";
import { blockHeights, columnWidths, flowHeight, flowLabels, MIN_BAND, MIN_NODE, PILL_PAD, renderFlow } from "../src/house-flow";
import { HOUSE_STYLES } from "../src/house-styles";
import { decodeHouse, type HouseAnswer } from "../src/house-model";
import { amount, heatLine, hourFigures, houseBody, houseSources, learningLines, withPrices, type Loadable, savingTotalLine, todayDetail, todayLine, type HouseState, type HouseUi } from "../src/house-view";
import { decodeHouseHistory, type HouseHistory } from "../src/house-history";
import { apiFailure, FakeHass } from "./helpers";

const FIXTURES = join(__dirname, "..", "..", "tests", "fixtures");

function read(path: string): Record<string, unknown> {
  return JSON.parse(readFileSync(join(FIXTURES, path), "utf8")) as Record<string, unknown>;
}

function answer(path = "house/villa_battery_sun.json"): HouseAnswer {
  const decoded = decodeHouse(read(path));
  if (!decoded.ok) {
    throw new Error("the fixture must decode");
  }
  return decoded.value;
}

/** The history's day fixture, its hours on the house fixture's day (13 November). */
function dayHistory(): HouseHistory {
  const decoded = decodeHouseHistory(read("house_history/villa_day.json"));
  const history = decoded.ok ? decoded.value : null!;
  return { ...history, date: "2026-11-13", end: "2026-11-14", today: "2026-11-13", buckets: history.buckets.map((bucket) => ({ ...bucket, key: `2026-11-13${bucket.key.slice(10)}` })) };
}

/** The fixture's own moment: 13 November 2026, 17:20 in Stockholm. */
const NOW = Date.parse("2026-11-13T16:20:00+00:00");


/** The card's body on a tab: the chart's own (Energy chart, or Price and battery for the price view) unless named;
 * with `sources`, what the history dialog shows last (`houseSources`: the sources and what was assumed) after it. */
function body(value: HouseAnswer, shown: Partial<HouseUi> & { sources?: boolean } = {}, language: (typeof LANGUAGES)[number] = "en", handlers: Record<string, unknown> = { onSelect: vi.fn() }) {
  const { sources, ...ui } = shown;
  const state: HouseState = { kind: "ready", answer: value };
  const tab = ui.tab ?? (ui.view === "price" ? "price" : "graph");
  const card = houseBody({
    doc: document,
    language,
    state,
    ui: { selected: null, ...ui, tab },
    handlers: handlers as never,
    width: 340,
    nowMs: NOW,
    idPrefix: "house-test",
  });
  if (sources === true) {
    card.append(houseSources(document, language, value, undefined));
  }
  return card;
}

describe("decoding the backend's own answer", () => {
  it("reads a site with the sun and a battery, and a house alone still learning", () => {
    const full = answer();
    expect(full.hours).toHaveLength(36);
    expect(full.battery?.mode).toBe("balanced");
    expect(full.battery?.review?.days).toBe(7);
    expect(full.days).toHaveLength(7);
    const learning = answer("house/house_learning.json");
    expect(learning.sun).toBeNull();
    expect(learning.battery).toBeNull();
    expect(learning.house.review).toBeNull();
  });

  it("shows a protection that cannot be verified on the card's face, in the words the phones got", () => {
    const raw = read("house/villa_battery_sun.json");
    const stop = { case: "battery_stop", event: "safety", key: "battery", title: "SpotNav · Säkerhet", message: "SpotNav når inte batteriet för att stoppa nätladdningen av husbatteriet.", since: "2026-11-30T12:00:00+00:00", told_at: null, urgent: true };
    const unread = { ...stop, case: "charger_unread", event: "charger_unread", key: "charger_unread:garage", message: "Garage: SpotNav kan inte läsa laddarens ström." };
    const decoded = decodeHouse({ ...raw, safety: [stop, unread, { case: "later" }] });
    expect(decoded.ok && decoded.value.safety.map((item) => item.case)).toEqual(["battery_stop", "charger_unread"]);
    // A Home Assistant before them sends no key: no line, and the answer still reads.
    const { safety: _none, ...before } = raw;
    const old = decodeHouse(before);
    expect(old.ok && old.value.safety).toEqual([]);
    if (!decoded.ok) {
      throw new Error("the answer must decode");
    }
    for (const tab of ["now", "price"] as const) {
      const lines = [...body(decoded.value, { tab }, "sv").querySelectorAll<HTMLElement>("[data-safety]")];
      expect(lines.map((line) => [line.dataset["safety"], line.textContent])).toEqual([
        ["battery_stop", stop.message],
        ["charger_unread", unread.message],
      ]);
      // Not announced anew at every render: a warning line, no live region.
      expect(lines.every((line) => line.getAttribute("role") === null)).toBe(true);
    }
    expect(body(answer(), {}, "sv").querySelector("[data-safety]")).toBeNull();
  });

  it("refuses another version, and a missing or mistyped field, as a whole", () => {
    const raw = read("house/villa_battery_sun.json");
    expect(decodeHouse({ ...raw, api_version: 2 })).toEqual({ ok: false, failure: "unsupported" });
    expect(decodeHouse({ ...raw, api_version: "1" })).toEqual({ ok: false, failure: "malformed" });
    const { house: _house, ...missing } = raw;
    expect(decodeHouse(missing)).toEqual({ ok: false, failure: "malformed" });
    const hours = (raw["hours"] as Array<Record<string, unknown>>).map((hour, index) => (index === 3 ? { ...hour, house_kw: "1.2" } : hour));
    expect(decodeHouse({ ...raw, hours })).toEqual({ ok: false, failure: "malformed" });
  });

  it("takes an added field and an action it does not know without failing", () => {
    const raw = read("house/villa_battery_sun.json");
    const hours = (raw["hours"] as Array<Record<string, unknown>>).map((hour, index) =>
      index === 20 ? { ...hour, battery_action: "discharge_to_car", heat_pump_kw: 1.1 } : hour,
    );
    const decoded = decodeHouse({ ...raw, hours, later: true });
    expect(decoded.ok).toBe(true);
    expect(decoded.ok && decoded.value.hours[20]!.battery_action).toBeNull();
  });
});

describe("the lines", () => {
  it("word money in the area's major unit", () => {
    const value = answer();
    expect(amount("sv", 812.4, value.money)).toBe("8,12 kr");
  });

  it("name an hour's figures: measured beside the forecast in the past, expected and planned ahead", () => {
    const value = answer();
    const past = value.hours[2]!;
    const ahead = value.hours.find((hour) => hour.battery_action === "grid_charge")!;
    // The forecast is the median the battery plan counts on (the p75 was 1.7 kW), with its learnt band.
    expect(hourFigures("en", value, past, NOW)).toMatch(/^07:00–08:00 · house 1\.9 kW \(forecast 1\.8 kW\) · 10–90 % band 1\.8–1\.9 kW · heat 0\.9 kW · battery \d+ %$/);
    expect(hourFigures("en", value, ahead, NOW)).toMatch(
      /^0[2-4]:00–0[3-5]:00 · house 1\.0 kW expected · 10–90 % band 0\.9–1\.0 kW · heat 0\.5 kW expected · battery \d+ % planned · charges from the grid$/,
    );
    // The forecast hidden: no band either.
    expect(hourFigures("en", value, past, NOW, "energy", new Set(["car", "forecast"]))).toMatch(/^07:00–08:00 · house 1\.9 kW · heat 0\.9 kW · battery \d+ %$/);
  });

  it("says the buy price alone where the sell price is not known, and the one thing to do about it once", () => {
    const value = answer();
    const index = value.hours.findIndex((hour) => hour.buy !== null && hour.sell !== null);
    const known = value.hours[index]!;
    expect(hourFigures("en", value, known, NOW, "price")).toMatch(/buy .* sell /);
    const unknown = { ...known, sell: null };
    const said = hourFigures("en", value, unknown, NOW, "price");
    expect(said).toMatch(/buy /);
    expect(said).not.toMatch(/sell /);

    const about = (estimates: string[]): number => {
      const shown = { ...value, battery: { ...value.battery!, estimates } };
      const text = body(shown, { sources: true }).textContent ?? "";
      return text.split('Set "Fixed price for sold power"').length - 1;
    };
    expect(about(["sell_price_unknown", "min_soc_assumed"])).toBe(1);
    expect(about(["min_soc_assumed"])).toBe(0);
    for (const language of LANGUAGES) {
      expect(translate(language, "house.note.sellUnknown", { field: "FIELD" })).toContain("FIELD");
    }
  });

  it("set a heat-only bar against the heat forecast, never the whole house's", () => {
    const value = answer();
    const past = value.hours[2]!;
    const heatOnly = new Set(["car", "house"]);
    expect(hourFigures("en", value, past, NOW, "energy", heatOnly)).toMatch(/^07:00–08:00 · heat 0\.9 kW \(forecast 1\.0 kW\) · 10–90 % band 0\.9–0\.9 kW · battery \d+ %$/);
    const svg = body(value, { hidden: { energy: ["car", "house"] } }).querySelector(".spotnav-house-surface svg")!;
    expect(svg.querySelectorAll(".spotnav-house-forecast-line[data-part='heat']")).toHaveLength(1);
    expect(svg.querySelectorAll(".spotnav-house-forecast-band[data-part='heat']")).toHaveLength(1);
    expect(svg.querySelectorAll("[data-part='house']")).toHaveLength(0);
    expect(legendOf(body(value, { hidden: { energy: ["car", "house"] } }))).toContain("Heat forecast (band 10–90 %)");
  });

  it("fall back to the p75 forecast from a backend before the median", () => {
    const raw = read("house/villa_battery_sun.json");
    for (const hour of raw.hours as Array<Record<string, unknown>>) {
      for (const key of ["house_median_kw", "house_band_low_kw", "house_band_high_kw", "heat_band_low_kw", "heat_band_high_kw"]) {
        delete hour[key];
      }
    }
    const decoded = decodeHouse(raw);
    const value = decoded.ok ? decoded.value : null!;
    expect(value.hours.every((hour) => hour.house_median_kw === null && hour.house_band_low_kw === null)).toBe(true);
    expect(hourFigures("en", value, value.hours[2]!, NOW)).toMatch(/^07:00–08:00 · house 1\.9 kW \(forecast 1\.7 kW\) · heat 0\.9 kW · battery \d+ %$/);
    expect(legendOf(body(value))).toContain("House forecast");
    expect(body(value).querySelectorAll(".spotnav-house-forecast-band")).toHaveLength(0);
  });
});

describe("the forecast line and band", () => {
  it("run through the hours after now too, in front of the bars, and break where an hour has no median", () => {
    const raw = read("house/villa_battery_sun.json");
    const hours = raw.hours as Array<Record<string, unknown>>;
    hours[20]!["house_median_kw"] = null;
    hours[20]!["house_forecast_kw"] = null;
    hours[20]!["house_band_low_kw"] = null;
    hours[20]!["house_band_high_kw"] = null;
    const decoded = decodeHouse(raw);
    const svg = body(decoded.ok ? decoded.value : null!).querySelector(".spotnav-house-surface svg")!;
    const line = svg.querySelector(".spotnav-house-forecast-line")!.getAttribute("d")!;
    expect(line.match(/M/g)).toHaveLength(2);
    expect(line.match(/C/g)).toHaveLength(33);
    expect(svg.querySelector(".spotnav-house-forecast-band")!.getAttribute("d")!.match(/Z/g)).toHaveLength(2);
    const bars = svg.querySelector(".spotnav-house-bars")!;
    expect(bars.compareDocumentPosition(svg.querySelector(".spotnav-house-forecast-line")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe("the body", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("draws one chart: a bar per hour, the first forecast over each measured one, the sun, the battery and the grid charging", () => {
    const card = body(answer());
    const svg = card.querySelector(".spotnav-house-surface svg")!;
    expect(svg.getAttribute("role")).toBe("img");
    expect(svg.querySelectorAll(".spotnav-house-bar")).toHaveLength(36);
    expect(svg.querySelectorAll(".spotnav-house-bar-forecast")).toHaveLength(24);
    // The median as one smooth line and its learnt band as one smooth area, in front of the bars, through every hour.
    expect(svg.querySelectorAll(".spotnav-house-forecast-line")).toHaveLength(1);
    expect(svg.querySelectorAll(".spotnav-house-forecast-band[data-part='house']")).toHaveLength(1);
    expect(svg.querySelector(".spotnav-house-forecast-line")!.getAttribute("d")!.match(/C/g)!.length).toBe(35);
    // The heat pump's part of each bar: measured in the past, forecast ahead.
    expect(svg.querySelectorAll(".spotnav-house-heat-bar")).toHaveLength(36);
    expect(svg.querySelectorAll(".spotnav-house-heat-forecast")).toHaveLength(24);
    expect(svg.querySelector(".spotnav-house-sun-area")).not.toBeNull();
    // The battery's level has its own labelled axis in the price view only: never on the kW axis.
    expect(svg.querySelector(".spotnav-house-soc")).toBeNull();
    expect(card.querySelector("button[data-legend='battery']")).toBeNull();
    expect(body(answer(), { view: "price" }).querySelectorAll("svg .spotnav-house-soc")).toHaveLength(2);
    // The plan's tints belong to the price view only.
    expect(svg.querySelector(".spotnav-house-band")).toBeNull();
    expect(svg.querySelector(".spotnav-now")?.getAttribute("display")).toBeNull();
    expect(card.querySelector("[data-line='saving']")).toBeNull();
    // The perfect share and the forecasts' errors are in the details, not on the front.
    expect(card.querySelector("[data-part='modes']")).toBeNull();
    expect(card.querySelector("[data-line='perfect-headline']")).toBeNull();
    expect(card.querySelector("[data-line='review']")).toBeNull();
    expect(card.querySelector(".spotnav-house-details")).toBeNull();
  });

  it("keeps the chart calm on a house alone: no sun, no battery, no legend for them", () => {
    const card = body(answer("house/house_learning.json"));
    expect(card.querySelector(".spotnav-house-sun-area")).toBeNull();
    expect(card.querySelector(".spotnav-house-soc")).toBeNull();
    expect(card.querySelector("[data-line='saving']")).toBeNull();
    expect(Array.from(card.querySelectorAll(".spotnav-house-legend li")).map((item) => item.textContent)).toEqual(["House"]);
  });

  /** The fixture's battery changed: its control, who manages it and what it does now. */
  function withBattery(patch: Partial<NonNullable<HouseAnswer["battery"]>>): HouseAnswer {
    const value = answer();
    value.battery = { ...value.battery!, ...patch };
    return value;
  }

  /** The header's status after "Huset": its code and its words, or `null` without one. */
  function status(card: HTMLElement): { code: string; text: string } | null {
    const line = card.querySelector<HTMLElement>(".spotnav-header [data-line='header-status']");
    return line === null ? null : { code: line.dataset["status"]!, text: line.textContent! };
  }

  it("has the charger card's header: the mark, the name as its title, the status after it and the buttons at the end", () => {
    const card = body(withBattery({ management: "free", control: "off" }), {}, "sv", { onSelect: vi.fn(), onHistory: vi.fn(), onSettings: vi.fn() } as never);
    const header = card.querySelector<HTMLElement>(".spotnav-header")!;
    expect([...header.children].map((child) => child.getAttribute("class"))).toEqual([
      "spotnav-identity",
      "spotnav-name-block",
      "spotnav-visually-hidden",
      "spotnav-header-actions",
    ]);
    expect(header.querySelector("h3.spotnav-name")!.textContent).toBe("Huset");
    expect(header.querySelector(".spotnav-visually-hidden")!.textContent).toBe("SpotNav");
    const buttons = [...header.querySelectorAll<HTMLButtonElement>(".spotnav-header-actions > button.spotnav-icon-button")];
    expect(buttons.map((button) => button.getAttribute("aria-label"))).toEqual(["Detaljer", translate("sv", "popover.open")]);
    expect(buttons[1]!.dataset["action"]).toBe("settings");
    // No pill any more: the status is muted text after the name.
    expect(card.querySelector(".spotnav-house-chip")).toBeNull();
  });

  it("says Test after the name while SpotNav controls nothing yet, and what that means when tapped", () => {
    const card = body(withBattery({ management: "free", control: "off" }), {}, "sv");
    expect(status(card)).toEqual({ code: "test", text: "· Test" });
    const button = card.querySelector<HTMLButtonElement>("[data-line='header-status'] button[data-action='test']")!;
    const explain = card.querySelector<HTMLElement>("[data-line='test-explain']")!;
    expect(button.title).toBe("SpotNav styr inget än.");
    expect(button.getAttribute("aria-controls")).toBe(explain.id);
    expect(explain.hidden).toBe(true);
    expect(explain.textContent).toMatch(/^SpotNav styr inget än\. SpotNav visar vad den skulle göra/);
    button.click();
    expect(button.getAttribute("aria-expanded")).toBe("true");
    expect(explain.hidden).toBe(false);
    const onTest = vi.fn();
    body(withBattery({ management: "free" }), {}, "sv", { onSelect: vi.fn(), onTest } as never)
      .querySelector<HTMLButtonElement>("button[data-action='test']")!
      .click();
    expect(onTest).toHaveBeenCalledWith(true);
    expect(body(withBattery({ management: "free" }), { testOpen: true }, "sv").querySelector<HTMLElement>("[data-line='test-explain']")!.hidden).toBe(false);
    for (const control of ["off", "shadow_only", "verifying", "waiting", "failed", null]) {
      expect(status(body(withBattery({ management: "free", control }), {}, "sv"))?.code, String(control)).toBe("test");
    }
  });

  it("says Egen styrning while the battery's own optimiser runs it", () => {
    // The fixture: a Sigenergy in its AI mode, SpotNav's control off.
    const card = body(answer(), {}, "sv");
    expect(status(card)).toEqual({ code: "own", text: "· Egen styrning" });
    expect(card.querySelector("button[data-action='test']")).toBeNull();
    expect(card.querySelector("[data-line='test-explain']")).toBeNull();
    expect(status(body(answer(), {}, "en"))!.text).toBe("· Own control");
  });

  it("says what the battery does now while SpotNav controls it, the mode staying in the line under it", () => {
    const at = (now: { action: string | null; power_kw: number | null } | null) =>
      status(body(withBattery({ control: "on", now }), {}, "sv"));
    expect(at({ action: "grid_charge", power_kw: 4.2 })).toEqual({ code: "grid_charge", text: "· Laddar från nätet" });
    expect(at({ action: "hold", power_kw: 0 })).toEqual({ code: "hold", text: "· Håller" });
    expect(at({ action: "export_discharge", power_kw: -5 })).toEqual({ code: "export_discharge", text: "· Säljer till nätet" });
    expect(at({ action: "discharge_house", power_kw: -1 })).toEqual({ code: "discharge_house", text: "· Laddar ur" });
    // No action of SpotNav's: the battery's own self-consumption, said by the measured power.
    expect(at({ action: null, power_kw: 1.8 })).toEqual({ code: "sun", text: "· Laddar med sol" });
    expect(at({ action: null, power_kw: -0.6 })).toEqual({ code: "discharge", text: "· Laddar ur" });
    expect(at({ action: null, power_kw: 0.04 })).toEqual({ code: "idle", text: "· Vilar" });
    expect(at({ action: "something_new", power_kw: null })).toBeNull();
    expect(at(null)).toBeNull();
    const card = body(withBattery({ control: "on", now: { action: "grid_charge", power_kw: 4.2 } }), { sources: true, tab: "now" }, "sv");
    expect(card.querySelector("button[data-action='test']")).toBeNull();
    expect(card.querySelector("[data-line='test-explain']")).toBeNull();
    expect(card.querySelector(".spotnav-header")!.textContent).not.toContain("läge");
    // The mode in Now, under the schematic.
    expect(card.querySelector(".spotnav-house-sub")!.textContent).toContain("Läge");
    expect(card.textContent).toContain("SpotNav styr batteriet efter planen.");
    expect(card.textContent).not.toContain("SpotNav planerar batteriet men styr det inte än.");
  });

  it("has no status without a battery, and none before the answer", () => {
    expect(status(body(answer("house/house_learning.json")))).toBeNull();
  });

  it("has no details on the front, and names the sources and what was assumed for the history dialog", () => {
    // No "Show details" on the front any more: the tabs and the history hold it.
    for (const tab of ["now", "flow", "graph", "price"] as const) {
      expect(body(answer(), { tab }, "en").querySelector("button.spotnav-house-details-toggle")).toBeNull();
    }
    const open = body(answer(), { sources: true }, "sv");
    // No figure of the last week: the history dialog shows the period chosen, each figure once.
    expect(open.querySelector("table")).toBeNull();
    const sources = Array.from(open.querySelectorAll(".spotnav-house-facts li")).map((item) => item.textContent);
    expect(sources).toContain("Utetemperatur: sensor.nibe_bt1_outdoor_temperature");
    expect(sources).toContain("Solprognos: Forecast.Solar · korrigeringen lär sig, 2 dygn kvar");
    expect(open.textContent).toContain("Batteriet styrs av sin egen optimerare");
    expect(open.textContent).toContain("Antaget tills vidare: batteriets lägsta nivå.");
    // The round trip learnt from the battery's own meters, on its own line.
    expect(sources).toContain("Verkningsgrad (tur och retur): 84 %, inlärd");
  });

  it("says the round trip is assumed until it is learnt, once, in every language", () => {
    const value = answer();
    expect(value.battery?.round_trip?.series).toEqual([["2026-10-20", 85.1], ["2026-10-23", 83.8], ["2026-10-26", 84.2]]);
    value.battery!.round_trip = { pct: 90, learned: false, series: [] };
    value.battery!.estimates = ["min_soc_assumed", "round_trip_assumed"];
    const open = body(value, { sources: true }, "sv");
    const sources = Array.from(open.querySelectorAll(".spotnav-house-facts li")).map((item) => item.textContent);
    expect(sources).toContain("Verkningsgrad (tur och retur): antagen 90 %");
    expect(open.textContent).not.toContain("batteriets verkningsgrad");
    for (const language of LANGUAGES) {
      for (const key of ["house.sources.roundTripLearned", "house.sources.roundTripAssumed"]) {
        expect(translate(language, key as never)).not.toBe(key);
      }
    }
    // An older backend without it keeps the old note.
    value.battery!.round_trip = null;
    expect(body(value, { sources: true }, "sv").textContent).toContain("batteriets verkningsgrad");
  });

  it("words every estimate code the battery's facts can carry, in every language", () => {
    const value = answer();
    const codes = ["capacity_from_ah", "rated_from_current", "capacity_learned", "rated_learned"];
    value.battery!.estimates = codes;
    for (const language of LANGUAGES) {
      const text = body(value, { sources: true }, language).textContent ?? "";
      for (const code of codes) {
        expect(translate(language, `house.estimate.${code}` as never)).not.toBe(`house.estimate.${code}`);
      }
      expect(text).toContain(translate(language, "house.estimate.capacity_learned" as never));
      expect(text).toContain(translate(language, "house.estimate.rated_learned" as never));
    }
    expect(body(value, { sources: true }, "en").textContent).toContain("the size (learnt from use)");
  });

  it("walks the hours with the keyboard and shows each in the readout", () => {
    const handlers = { onSelect: vi.fn() };
    const card = body(answer(), {}, "en", handlers);
    document.body.append(card);
    const surface = card.querySelector<HTMLElement>(".spotnav-house-surface")!;
    const readout = card.querySelector(".spotnav-readout")!;
    expect(readout.textContent).toBe(translate("en", "house.hint.energy"));
    surface.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    // From the running hour on.
    expect(handlers.onSelect).toHaveBeenLastCalledWith(12);
    expect(readout.textContent).toMatch(/^17:00–18:00 · house/);
    surface.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    expect(readout.textContent).toBe(translate("en", "house.hint.energy"));
  });

  it("is worded in every language", () => {
    for (const language of LANGUAGES) {
      const card = body(answer(), { sources: true }, language);
      expect(card.textContent, language).not.toMatch(/house\.|\{\w+\}/);
    }
  });

  it("says the loading, the failure and the missing target as one quiet sentence", () => {
    for (const [state, key] of [
      [{ kind: "loading" }, "house.loading"],
      [{ kind: "unconfigured" }, "house.unconfigured"],
      [{ kind: "failed", sentenceKey: "house.unsupported", code: "unknown_command" }, "house.unsupported"],
    ] as const) {
      const card = houseBody({
        doc: document,
        language: "en",
        state,
        ui: { selected: null },
        handlers: { onSelect: vi.fn() },
        width: 340,
        nowMs: NOW,
        idPrefix: "x",
      });
      expect(card.querySelector("[role='status']")?.textContent).toBe(translate("en", key));
    }
  });
});

describe("what SpotNav saved", () => {
  it("leaves the battery under its own control out of the total, and shows a single part without a split", () => {
    expect(savingTotalLine("sv", answer())).toBe("SpotNav sparade 17 kr i dag");
    // On the card, in Now's money line.
    expect(body(answer(), { tab: "now" }, "sv").querySelector("[data-line='today']")?.textContent).toBe("I dag: batteriet tjänade 11 kr (egen styrning) · SpotNav sparade 17 kr");
    // Under SpotNav's control the battery's figure has no "(egen styrning)": it is part of what SpotNav saved.
    const steered = answer();
    const steeredAnswer = { ...steered, saving: { ...steered.saving!, battery_share: 1 } };
    expect(body(steeredAnswer, { tab: "now" }, "sv").querySelector("[data-line='today']")?.textContent).toMatch(/^I dag: batteriet tjänade 11 kr · SpotNav sparade /);
    expect(savingTotalLine("sv", answer("house/house_learning.json"))).toBeNull();
  });

  it("splits a day with more than one part, leaving out a part the day does not have", () => {
    const past = answer("house/villa_past_day.json");
    // SpotNav controlled the battery all that day: no "own control" on its headline.
    expect(todayLine("sv", past)).toBe("tors 12 nov.: batteriet tjänade 8,75 kr");
    expect(savingTotalLine("sv", past)).toBe("tors 12 nov.: SpotNav sparade 54 kr · batteri 35 · bil 17 · värme 1,6");
    const noHeat = { ...past, saving: { ...past.saving!, heat: null, total: 5210 } };
    expect(savingTotalLine("en", noHeat)).toMatch(/: SpotNav saved 52 kr · battery 35 · car 17$/);
  });

});

describe("the battery app's views, calm", () => {
  it("head the card with what the battery has earned, the battery app's measure, the cost under it and the mode beside the level", () => {
    // The fixture's battery runs under its own control (SpotNav in test): its earnings are said to be its own.
    expect(todayLine("sv", answer())).toBe("Batteriet har tjänat 11 kr i dag (egen styrning)");
    expect(todayLine("sv", { ...answer(), saving: null })).toBe("Batteriet har tjänat 11 kr i dag");
    expect(todayLine("sv", answer("house/house_learning.json"))).toBeNull();
    expect(todayDetail("sv", answer())).toBe("Elkostnad 38 kr");
    const value = answer();
    expect(todayDetail("sv", { ...value, today: { ...value.today!, sold: 420 } })).toBe("Elkostnad 38 kr · sålt solel 4,20 kr");
    // Nothing above the tabs but the header: the day's money is Now's line.
    for (const tab of ["flow", "graph", "price"] as const) {
      expect(body(answer(), { tab }, "sv").querySelector("[data-line='today']")).toBeNull();
    }
    const now = body(answer(), { tab: "now" }, "sv");
    expect(now.querySelector("[data-line='today']")?.textContent).toBe("I dag: batteriet tjänade 11 kr (egen styrning) · SpotNav sparade 17 kr");
    // What it counts and the day's cost under Price and battery's heading: a Sigenergy battery's app is verified to
    // show the same measure, so the subline names it.
    const card = body(answer(), { tab: "price" }, "sv", { onSelect: vi.fn() });
    const tabs = { live: null, history: { kind: "ready" as const, answer: dayHistory() }, day: null, today: "2026-11-13" };
    const priced = houseBody({ doc: document, language: "sv", state: { kind: "ready", answer: answer() }, ui: { selected: null, tab: "price" }, handlers: { onSelect: vi.fn() }, width: 340, nowMs: NOW, idPrefix: "p", tabs });
    // No heading with the battery's earnings: the Earnings tab says them.
    expect(priced.querySelector("[data-line='earned']")).toBeNull();
    expect(priced.querySelector("[data-line='earned-sub']")?.textContent).toBe("Elkostnad 38 kr");
    expect(card.querySelector("[data-line='earned']")).toBeNull();
    // The level is the schematic's in Now, the mode under it.
    expect(now.querySelector(".spotnav-house-sub")?.textContent).toBe("Läge Balanserad · inga livevärden än");
    expect(now.querySelector("[data-k='state-battery']")?.textContent).toBe("48 % · täcker huset");
  });

  it("draw the energy in Energy chart and the price with the battery in Price and battery, no toggle in either", () => {
    const energy = body(answer(), { tab: "graph" }, "en");
    expect(energy.querySelector("button[data-view]")).toBeNull();
    expect(energy.querySelector(".spotnav-house-surface svg .spotnav-house-bar")).not.toBeNull();
    expect(body(answer(), { tab: "price" }, "en").querySelector("button[data-view]")).toBeNull();
    const price = body(answer(), { view: "price" }, "en");
    const svg = price.querySelector(".spotnav-house-surface svg")!;
    expect(svg.querySelector(".spotnav-house-bar")).toBeNull();
    expect(svg.querySelector(".spotnav-house-price-buy")?.getAttribute("d")).toMatch(/^M/);
    expect(svg.querySelector(".spotnav-house-price-sell")).not.toBeNull();
    expect(Array.from(svg.querySelectorAll("text")).map((text) => text.textContent)).toEqual(expect.arrayContaining(["100 %", "Now"]));
    expect(svg.querySelectorAll(".spotnav-house-band[data-action='export_discharge']").length).toBeGreaterThan(0);
    expect(svg.querySelectorAll(".spotnav-house-band[data-action='grid_charge']")).toHaveLength(3);
    const surface = price.querySelector<HTMLElement>(".spotnav-house-surface")!;
    document.body.append(price);
    surface.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(price.querySelector(".spotnav-readout")?.textContent).toMatch(/^17:00–18:00 · buy 3\d\d öre\/kWh · sell \d+ öre\/kWh · battery/);
  });

  it("offer no price view where nothing is priced", () => {
    expect(body(answer("house/house_learning.json")).querySelector("button[data-view]")).toBeNull();
  });

  it("say what is stored now in the sources, and have no month calendar (it is in the history)", () => {
    const card = body({ ...answer(), energy_flow: null }, { sources: true }, "sv");
    expect(card.querySelector(".spotnav-house-flow-key")).toBeNull();
    expect(card.querySelector(".spotnav-house-calendar-day")).toBeNull();
    expect(card.textContent).toContain("Lagrat nu: 32,3 kWh à 121 öre/kWh i snitt");
  });
});

/** The legend's labels in order, as shown. */
function legendOf(card: HTMLElement): string[] {
  return Array.from(card.querySelectorAll(".spotnav-house-legend li")).map((item) => item.textContent ?? "");
}

/** The y of the top of the tallest house bar, to see the axis rescale. */
function tallestBar(card: HTMLElement): number {
  return Math.min(...Array.from(card.querySelectorAll(".spotnav-house-bar")).map((bar) => Number(bar.getAttribute("y"))));
}

describe("the legend", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("keeps the grid charging and selling tints and their legend items to the price view", () => {
    expect(legendOf(body(answer()))).toEqual(["House", "Heat", "House forecast (median, band 10–90 %)", "Sun · dotted = forecast service", "Car"]);
    expect(legendOf(body(answer(), { view: "price" }))).toEqual([
      "Buy price",
      "Sell price",
      "Battery level · dashed = plan",
      "Charges from the grid",
      "Sells to the grid",
    ]);
    const price = body(answer(), { view: "price" });
    expect(price.querySelectorAll(".spotnav-house-band")).not.toHaveLength(0);
    expect(body(answer()).querySelector(".spotnav-house-band")).toBeNull();
  });

  it("gives every item as a button that tells whether its series is shown, and asks to toggle it", () => {
    const onLegend = vi.fn();
    const card = body(answer(), {}, "en", { onSelect: vi.fn(), onLegend } as never);
    const buttons = Array.from(card.querySelectorAll<HTMLButtonElement>(".spotnav-house-legend button"));
    expect(buttons.every((button) => button.type === "button" && button.hasAttribute("aria-pressed"))).toBe(true);
    const pressed = Object.fromEntries(buttons.map((button) => [button.dataset["legend"], button.getAttribute("aria-pressed")]));
    expect(pressed).toEqual({ house: "true", heat: "true", forecast: "true", sun: "true", car: "false" });
    card.querySelector<HTMLButtonElement>("button[data-legend='sun']")!.click();
    expect(onLegend).toHaveBeenLastCalledWith("energy", ["car", "sun"]);
    card.querySelector<HTMLButtonElement>("button[data-legend='car']")!.click();
    expect(onLegend).toHaveBeenLastCalledWith("energy", []);
  });

  it("draws the raw sun forecast only from the running hour on: before now the sun is the measured area alone", () => {
    const value = answer();
    // A forecast in every hour, so the old line would start at the chart's left edge.
    const sunny = { ...value, hours: value.hours.map((hour) => ({ ...hour, sun_forecast_kwh: 1 })) };
    const svg = body(sunny).querySelector(".spotnav-house-surface svg")!;
    const nowX = Number(svg.querySelector("line.spotnav-now")!.getAttribute("x1"));
    const xs = Array.from((svg.querySelector(".spotnav-house-sun-raw")!.getAttribute("d") ?? "").matchAll(/[ML](-?[\d.]+)/g), (match) => Number(match[1]));
    expect(xs.length).toBeGreaterThan(0);
    // The running hour's centre is at most half an hour before now; nothing earlier.
    const hourWidth = (xs[xs.length - 1]! - xs[0]!) / Math.max(1, xs.length - 1);
    expect(Math.min(...xs)).toBeGreaterThanOrEqual(nowX - hourWidth / 2 - 0.01);
  });

  it("leaves a hidden series out of the chart and the readout", () => {
    const value = answer();
    const hidden = { energy: ["car", "heat", "sun", "forecast", "battery"] };
    const card = body(value, { hidden });
    const svg = card.querySelector(".spotnav-house-surface svg")!;
    expect(svg.querySelector(".spotnav-house-heat-bar")).toBeNull();
    expect(svg.querySelector(".spotnav-house-sun-area")).toBeNull();
    expect(svg.querySelector(".spotnav-house-sun-raw")).toBeNull();
    expect(svg.querySelector(".spotnav-house-forecast-line")).toBeNull();
    expect(svg.querySelector(".spotnav-house-soc")).toBeNull();
    expect(svg.querySelectorAll(".spotnav-house-bar")).toHaveLength(36);
    const past = value.hours[2]!;
    expect(hourFigures("en", value, past, NOW, "energy", new Set(hidden.energy))).toBe("07:00–08:00 · house 1.9 kW");
    const buttons = Array.from(card.querySelectorAll<HTMLButtonElement>(".spotnav-house-legend button"));
    expect(buttons.filter((button) => button.getAttribute("aria-pressed") === "false")).toHaveLength(4);
    // Hiding the house itself leaves the rest (the forecast ticks, the heat) standing.
    const noHouse = body(value, { hidden: { energy: ["house", "car"] } }).querySelector(".spotnav-house-surface svg")!;
    expect(noHouse.querySelector(".spotnav-house-bar")).toBeNull();
    expect(noHouse.querySelector(".spotnav-house-heat-bar")).not.toBeNull();
  });

  it("rescales the kW axis to the series shown", () => {
    const value = answer();
    const withCar = body(value, { hidden: { energy: [] } });
    const without = body(value);
    expect(tallestBar(withCar)).toBeGreaterThan(tallestBar(without));
    const axis = (card: HTMLElement): string[] => Array.from(card.querySelectorAll("svg .spotnav-axis-label, svg text")).map((text) => text.textContent ?? "");
    expect(axis(withCar).join()).not.toBe(axis(without).join());
    // Only the sun left: the axis shrinks to the sun's figures.
    const sunOnly = body(value, { hidden: { energy: ["car", "house", "heat", "forecast"] } });
    expect(axis(sunOnly).join()).not.toBe(axis(without).join());
    expect(sunOnly.querySelector("svg .spotnav-house-bar")).toBeNull();
  });

  it("stacks the car on the house's bar in a day as in a month, hidden until toggled on", () => {
    const value = answer();
    const carHours = value.hours.filter((hour) => hour.car_kw !== null && hour.car_kw > 0);
    expect(carHours.length).toBeGreaterThan(0);
    expect(body(value).querySelector("svg .spotnav-house-car-bar")).toBeNull();
    const shown = body(value, { hidden: { energy: [] } });
    const cars = Array.from(shown.querySelectorAll("svg .spotnav-house-car-bar:not(.spotnav-house-car-planned)"));
    expect(cars).toHaveLength(carHours.length);
    // On, not beside: each car part has the hour's house bar under it, as wide, and ends where that bar begins, so
    // the hour's whole bar is its mean power with the car.
    const bars = Array.from(shown.querySelectorAll("svg .spotnav-house-bar"));
    for (const car of cars) {
      const under = bars.find((bar) => bar.getAttribute("x") === car.getAttribute("x"))!;
      expect(under).toBeDefined();
      expect(Number(car.getAttribute("width"))).toBeCloseTo(Number(under.getAttribute("width")), 3);
      expect(Number(car.getAttribute("y")) + Number(car.getAttribute("height"))).toBeCloseTo(Number(under.getAttribute("y")), 3);
    }
    // Without the house's bars the car stands on the axis.
    const alone = body(value, { hidden: { energy: ["house", "heat", "forecast", "sun"] } });
    const bottoms = Array.from(alone.querySelectorAll("svg .spotnav-house-car-bar:not(.spotnav-house-car-planned)")).map((car) => Number(car.getAttribute("y")) + Number(car.getAttribute("height")));
    expect(new Set(bottoms.map((value_) => value_.toFixed(2))).size).toBe(1);
    expect(shown.querySelector(".spotnav-readout")).not.toBeNull();
    const peak = carHours.find((hour) => hour.car_kw === Math.max(...carHours.map((h) => h.car_kw as number)))!;
    expect(hourFigures("en", value, peak, NOW, "energy", new Set())).toContain(`car ${peak.car_kw!.toFixed(1)} kW`);
    expect(hourFigures("en", value, peak, NOW)).not.toContain("car ");
  });

  it("stacks the planned charge, lighter, on the hour's bar ahead, only with the car on", () => {
    const value = answer();
    const planned = value.hours.filter((hour) => hour.car_planned_kw !== null && hour.car_planned_kw > 0);
    expect(planned.map((hour) => hour.car_planned_kw)).toEqual([7.4, 7.4, 8.325]);
    expect(body(value).querySelector("svg .spotnav-house-car-planned")).toBeNull();
    const shown = body(value, { hidden: { energy: [] } });
    const bars = Array.from(shown.querySelectorAll("svg .spotnav-house-car-planned"));
    expect(bars).toHaveLength(planned.length);
    const houseBars = Array.from(shown.querySelectorAll("svg .spotnav-house-bar"));
    for (const bar of bars) {
      const under = houseBars.find((house) => house.getAttribute("x") === bar.getAttribute("x"))!;
      expect(Number(bar.getAttribute("y")) + Number(bar.getAttribute("height"))).toBeCloseTo(Number(under.getAttribute("y")), 3);
    }
    // The scale reaches the stacked planned charge.
    expect(tallestBar(shown)).toBeGreaterThan(tallestBar(body(value)));
    // With the house hidden, the planned charge stands on the heat bar, else on the axis.
    const alone = body(value, { hidden: { energy: ["house", "heat", "forecast", "sun"] } });
    const bottoms = Array.from(alone.querySelectorAll("svg .spotnav-house-car-planned")).map((car) => (Number(car.getAttribute("y")) + Number(car.getAttribute("height"))).toFixed(2));
    expect(bottoms).toHaveLength(planned.length);
    expect(new Set(bottoms).size).toBe(1);
    // The readout, on its own part beside any measured car figure; the description and the legend say so.
    const hour = planned[2]!;
    expect(hourFigures("en", value, hour, NOW, "energy", new Set())).toContain("car, planned: 8.3 kW");
    expect(hourFigures("en", value, hour, NOW)).not.toContain("car, planned");
    expect(hourFigures("sv", value, hour, NOW, "energy", new Set())).toContain("bil, planerat: 8,3 kW");
    expect(shown.querySelector("svg desc")!.textContent).toContain("planned charge");
    expect(body(value).querySelector("svg desc")!.textContent).not.toContain("planned charge");
    expect(legendOf(body(value, {}, "sv"))).toContain("Husets prognos (median, band 10–90 %)");
  });

  it("offers the car toggle where only planned charge exists, and accepts a payload without the field", () => {
    const value = answer();
    const onlyPlanned = { ...value, hours: value.hours.map((hour) => ({ ...hour, car_kw: null })) };
    expect(legendOf(body(onlyPlanned))).toContain("Car");
    const raw = read("house/villa_battery_sun.json") as { hours: Array<Record<string, unknown>> };
    for (const row of raw.hours) {
      delete row["car_planned_kw"];
    }
    const old = decodeHouse(raw);
    expect(old.ok && old.value.hours.every((hour) => hour.car_planned_kw === null)).toBe(true);
    const none = { ...value, hours: value.hours.map((hour) => ({ ...hour, car_kw: null, car_planned_kw: null })) };
    expect(legendOf(body(none))).not.toContain("Car");
  });

  it("hides the price lines and the tints from the price view's legend, and the battery's axis with the battery", () => {
    const hidden = { price: ["sellPrice", "charge", "battery"] };
    const svg = body(answer(), { view: "price", hidden }).querySelector(".spotnav-house-surface svg")!;
    expect(svg.querySelector(".spotnav-house-price-sell")).toBeNull();
    expect(svg.querySelector(".spotnav-house-price-buy")).not.toBeNull();
    expect(svg.querySelector(".spotnav-house-band[data-action='grid_charge']")).toBeNull();
    expect(svg.querySelector(".spotnav-house-band[data-action='export_discharge']")).not.toBeNull();
    expect(svg.querySelector(".spotnav-house-soc")).toBeNull();
    expect(Array.from(svg.querySelectorAll("text")).map((text) => text.textContent)).not.toContain("100 %");
    const value = answer();
    const hour = value.hours.find((h) => h.battery_action === "grid_charge")!;
    expect(hourFigures("en", value, hour, NOW, "price", new Set(hidden.price))).toMatch(/^[0-9:–]+ · buy \d+ öre\/kWh$/);
  });

  it("has a word for the car in every language", () => {
    for (const language of LANGUAGES) {
      expect(legendOf(body(answer(), {}, language)).length).toBeGreaterThan(4);
      expect(translate(language, "house.legend.car")).not.toBe("");
    }
    expect(translate("sv", "house.legend.car")).toBe("Bil");
  });
});

describe("the legend in the card element", () => {
  const store = new Map<string, string>();
  beforeEach(() => {
    store.clear();
    vi.stubGlobal("localStorage", {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => void store.set(key, value),
    });
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("remembers the choice per view in this browser, the car hidden to begin with", async () => {
    const { readHiddenSeries, writeHiddenSeries } = await import("../src/house-series");
    expect(readHiddenSeries()).toEqual({});
    writeHiddenSeries("energy", ["sun"]);
    writeHiddenSeries("price", ["buy"]);
    expect(readHiddenSeries()).toEqual({ energy: ["sun"], price: ["buy"] });
    store.set("spotnav-card.house.hidden.energy", "not json");
    expect(readHiddenSeries()).toEqual({ price: ["buy"] });
  });

  it("renders from the defaults when storage is missing or throws", async () => {
    const { readHiddenSeries, writeHiddenSeries } = await import("../src/house-series");
    vi.stubGlobal("localStorage", undefined);
    expect(readHiddenSeries()).toEqual({});
    expect(() => writeHiddenSeries("energy", [])).not.toThrow();
    vi.stubGlobal("localStorage", {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("blocked");
      },
    });
    expect(readHiddenSeries()).toEqual({});
    expect(() => writeHiddenSeries("energy", [])).not.toThrow();
    expect(legendOf(body(answer(), { hidden: readHiddenSeries() })).length).toBe(5);
  });
});

describe("the shares of the perfect plan", () => {
  it("are worded in every language and read from an older backend as none", () => {
    for (const language of LANGUAGES) {
      for (const key of ["perfect.partialDay", "perfect.partial.one", "perfect.partial.other", "perfect.partialOnly.one", "perfect.partialOnly.other", "hist.house.share.partial", "hist.house.share.small", "perfect.headingPeriod", "perfect.headline", "perfect.headlineOne", "perfect.explain", "perfect.explainSell", "perfect.explainNoSell", "perfect.midnight", "perfect.provisional.one", "perfect.provisional.other", "perfect.provisionalDay", "perfect.clamped", "perfect.nothing", "perfect.money.saved", "perfect.money.perfect", "perfect.money.note", "perfect.work.cycles", "perfect.work.switches", "perfect.work.fromGrid", "perfect.work.toGrid", "perfect.work.note", "perfect.temperature.one", "perfect.temperature.other", "hist.house.col.share", "hist.house.how", "hist.house.perfectDiffers", "perfect.best", "perfect.bestSome", "perfect.needs.phase_hold", "perfect.needs.accepted"] as const) {
        expect(translate(language, key as never, {}), `${language} ${key}`).not.toBe(key);
      }
    }
    const raw = JSON.parse(JSON.stringify(read("house/villa_past_day.json")));
    delete raw.day_review.perfect;
    delete raw.battery.review.perfect;
    const decoded = decodeHouse(raw);
    expect(decoded.ok && decoded.value.day_review?.perfect === null && decoded.value.battery?.review?.perfect === null).toBe(true);
    const broken = JSON.parse(JSON.stringify(read("house/villa_past_day.json")));
    delete broken.day_review.perfect.shares.own;
    expect(decodeHouse(broken).ok).toBe(false);
    // The best-settings figures: none from a backend before them; a need the card does not know is refused.
    const older = JSON.parse(JSON.stringify(read("house/villa_past_day.json")));
    delete older.battery.review.perfect.best_days;
    delete older.battery.review.perfect.best_needs;
    const before = decodeHouse(older);
    expect(before.ok && before.value.battery?.review?.perfect?.best_days === 0 && before.value.battery.review.perfect.best_needs === null).toBe(true);
    const needs = JSON.parse(JSON.stringify(read("house/villa_past_day.json")));
    needs.battery.review.perfect.best_needs = "accepted";
    const accepted = decodeHouse(needs);
    expect(accepted.ok && accepted.value.battery?.review?.perfect?.best_needs).toBe("accepted");
    needs.battery.review.perfect.best_needs = "import_limit";
    expect(decodeHouse(needs).ok).toBe(false);
  });
});

describe("the day in the battery app's terms", () => {
  it("reads a backend before the figures as none", () => {
    const raw = JSON.parse(JSON.stringify(read("house/villa_past_day.json")));
    for (const key of ["battery_saving", "sun_gave", "against_nothing", "covered_quarters", "day_quarters", "sun_quarters"]) {
      delete raw.day_review[key];
    }
    delete raw.battery.review.battery_saving;
    const result = decodeHouse(raw);
    expect(result.ok).toBe(true);
  });
});

describe("a past day's answer", () => {
  it("has no day steps in Now: the period tabs and the history choose the day", () => {
    const card = body(answer(), { tab: "now" }, "sv", { onSelect: vi.fn(), onHistory: vi.fn() } as never);
    expect(card.querySelector("button[data-step]")).toBeNull();
    expect(card.querySelector("button[data-history='open']")?.getAttribute("aria-label")).toBe("Detaljer");
    expect(body(answer(), { tab: "graph" }, "sv").querySelectorAll("button[data-step]")).toHaveLength(2);
  });

  it("draws a past day's 24 hours in Energy chart and its prices in Price and battery, from its own read", () => {
    const past = answer("house/villa_past_day.json");
    expect(past.day).toEqual({ date: "2026-11-12", today: false, first: "2026-10-31", has_data: true });
    expect(past.hours).toHaveLength(24);
    const choice = { period: "day" as const, date: "2026-11-12" };
    // The day's history, its hours priced (the past day's own answer has no prices: the plan keeps only today's).
    const decoded = decodeHouseHistory(read("house_history/villa_day.json"));
    const history = decoded.ok ? decoded.value : null!;
    const dayHistory: HouseHistory = { ...history, date: "2026-11-12", buckets: past.hours.map((hour, index) => ({ ...history.buckets[index % history.buckets.length]!, key: hour.start, buy: 100 + index, sell: 50 })) };
    const tabs = (day: Loadable<HouseAnswer>, period: Loadable<HouseHistory> = { kind: "loading" }) => ({ live: null, history: period, day, today: "2026-11-13" });
    const render = (tab: "graph" | "price", day: Loadable<HouseAnswer>, period?: Loadable<HouseHistory>) =>
      houseBody({ doc: document, language: "sv", state: { kind: "ready", answer: answer() }, ui: { selected: null, tab, choice }, handlers: { onSelect: vi.fn() }, width: 340, nowMs: NOW, idPrefix: "p", tabs: tabs(day, period) });
    // On its way: said, and nothing drawn.
    const waiting = render("graph", { kind: "loading" });
    expect(waiting.querySelector("[data-line='loading']")).not.toBeNull();
    expect(waiting.querySelector(".spotnav-house-surface")).toBeNull();
    const graph = render("graph", { kind: "ready", answer: past });
    expect(graph.querySelectorAll(".spotnav-house-surface .spotnav-house-bar").length).toBeGreaterThan(0);
    expect(graph.querySelector("input[data-pick='day']")?.getAttribute("value") ?? (graph.querySelector<HTMLInputElement>("input[data-pick='day']")!.value)).toBe("2026-11-12");
    // The picker names the day; the forecast hint is today's only.
    expect(graph.querySelector("[data-pick-label]")?.textContent).toMatch(/^ons 11 nov|^tors 12 nov|^I går/);
    expect(graph.querySelector(".spotnav-readout")?.textContent).not.toContain("prognos");
    // Before the history is in, no prices to draw; then its prices on the day's hours, and its kr bars.
    expect(render("price", { kind: "ready", answer: past }).querySelector(".spotnav-house-surface")).toBeNull();
    const price = render("price", { kind: "ready", answer: past }, { kind: "ready", answer: dayHistory });
    expect(price.querySelector(".spotnav-house-surface .spotnav-house-price-buy")).not.toBeNull();
    expect(withPrices(past, dayHistory).hours[3]!.buy).toBe(103);
    // No kr bars under the chart and no heading with their sum: the Earnings tab has them.
    expect(price.querySelector(".spotnav-house-earned-strip")).toBeNull();
    expect(price.querySelector("[data-line='earned']")).toBeNull();
    // Today's own words (what the headline counts, the week) only on today.
    expect(price.querySelector("[data-line='today-hint']")).toBeNull();
    expect(translate("en", "house.sub.socDayEnd", { pct: "41 %" })).toBe("Battery 41 % at the end of the day");
  });

  it("says so on a day without data", () => {
    const past = answer("house/villa_past_day.json");
    const empty = { ...past, day: { ...past.day!, date: "2026-10-31", has_data: false } };
    const card = body(empty, { tab: "now" }, "sv");
    expect(card.querySelector("[data-line='no-data']")?.textContent).toBe("Inget mättes den här dagen.");
    // A past day with no hours in Energy chart: the day's bars from the history instead of an empty chart.
    const graph = houseBody({
      doc: document,
      language: "sv",
      state: { kind: "ready", answer: answer() },
      ui: { selected: null, tab: "graph", choice: { period: "day", date: "2026-10-31" } },
      handlers: { onSelect: vi.fn() },
      width: 340,
      nowMs: NOW,
      idPrefix: "p",
      tabs: { live: null, history: { kind: "loading" }, day: { kind: "ready", answer: empty }, today: "2026-11-13" },
    });
    expect(graph.querySelector(".spotnav-house-surface")).toBeNull();
    expect(graph.querySelector("[data-line='loading']")).not.toBeNull();
  });

  it("is worded in every language", () => {
    for (const language of LANGUAGES) {
      for (const key of ["house.dayMoney", "house.day.noData", "house.flow.headingDay", "house.compare.inForce", "house.compare.none", "house.compare.spotnav", "house.compare.own", "house.todayCost"] as const) {
        expect(translate(language, key, { day: "d", days: "2", amount: "", mode: "" })).not.toBe(key);
      }
    }
  });
});

describe("the readout", () => {
  it("stands right under the chart, above the legend, with its lines reserved, and follows a tap", () => {
    const onSelect = vi.fn();
    const card = body(answer(), {}, "en", { onSelect });
    const surface = card.querySelector<HTMLElement>(".spotnav-house-surface")!;
    const readout = card.querySelector(".spotnav-readout")!;
    expect(surface.nextElementSibling).toBe(readout);
    expect(readout.nextElementSibling?.className).toContain("legend");
    expect(readout.classList.contains("spotnav-house-readout")).toBe(true);
    expect(readout.getAttribute("aria-live")).toBe("polite");
    document.body.append(card);
    surface.dispatchEvent(new MouseEvent("click", { bubbles: true, clientX: 0 }));
    expect(onSelect).toHaveBeenCalled();
    card.remove();
  });
});

describe("the chart under a pointer", () => {
  /** jsdom lays nothing out: the chart's box is given its own drawn size, at the page's origin. */
  function laidOut(card: HTMLElement): { surface: HTMLElement; svg: SVGSVGElement; readout: Element; width: number; height: number } {
    const surface = card.querySelector<HTMLElement>(".spotnav-house-surface")!;
    const svg = surface.querySelector("svg")!;
    const [, , width, height] = (svg.getAttribute("viewBox") ?? "0 0 0 0").split(" ").map(Number) as [number, number, number, number];
    svg.getBoundingClientRect = () => ({ left: 0, top: 0, right: width, bottom: height, width, height, x: 0, y: 0, toJSON: () => ({}) });
    return { surface, svg, readout: card.querySelector(".spotnav-readout")!, width, height };
  }
  const move = (target: EventTarget, type: string, clientX: number, clientY: number, pointerType = "touch"): PointerEvent => {
    const event = new PointerEvent(type, { clientX, clientY, pointerType, pointerId: 1, bubbles: true, cancelable: true });
    target.dispatchEvent(event);
    return event;
  };

  it("lets a touch drag across it update the readout and keeps the hour it ends on", () => {
    const onSelect = vi.fn();
    const card = body(answer(), {}, "en", { onSelect });
    document.body.append(card);
    const { surface, readout, width, height } = laidOut(card);
    const captured: number[] = [];
    surface.setPointerCapture = (id: number) => void captured.push(id);
    surface.releasePointerCapture = () => undefined;
    const y = height / 2;
    move(surface, "pointerdown", width * 0.3, y);
    const first = move(surface, "pointermove", width * 0.35, y);
    expect(first.defaultPrevented).toBe(true);
    expect(captured).toEqual([1]);
    const early = readout.textContent;
    expect(early).not.toBe(translate("en", "house.hint.energy"));
    move(surface, "pointermove", width * 0.7, y);
    expect(readout.textContent).not.toBe(early);
    // Shown while the finger moves; told to the card once, when it lifts.
    expect(onSelect).not.toHaveBeenCalled();
    move(surface, "pointerup", width * 0.7, y);
    expect(onSelect).toHaveBeenCalledTimes(1);
    card.remove();
  });

  it("leaves a vertical gesture to the page's scroll", () => {
    const onSelect = vi.fn();
    const card = body(answer(), {}, "en", { onSelect });
    document.body.append(card);
    const { surface, readout, width, height } = laidOut(card);
    move(surface, "pointerdown", width * 0.3, height * 0.2);
    const scroll = move(surface, "pointermove", width * 0.3 + 1, height * 0.8);
    expect(scroll.defaultPrevented).toBe(false);
    expect(readout.textContent).toBe(translate("en", "house.hint.energy"));
    move(surface, "pointerup", width * 0.3 + 1, height * 0.8);
    expect(onSelect).not.toHaveBeenCalled();
    card.remove();
  });

  it("follows a mouse's x at the top and the bottom alike, and shows the chosen hour again on leaving", () => {
    const onSelect = vi.fn();
    const card = body(answer(), {}, "en", { onSelect });
    document.body.append(card);
    const { surface, readout, width, height } = laidOut(card);
    move(surface, "pointermove", width * 0.5, 2, "mouse");
    const top = readout.textContent;
    move(surface, "pointermove", width * 0.5, height - 2, "mouse");
    expect(readout.textContent).toBe(top);
    expect(top).not.toBe(translate("en", "house.hint.energy"));
    surface.dispatchEvent(new PointerEvent("pointerleave", { pointerType: "mouse" }));
    expect(readout.textContent).toBe(translate("en", "house.hint.energy"));
    expect(onSelect).not.toHaveBeenCalled();
    card.remove();
  });
});

describe("today's energy flow", () => {
  /** The Energy flow tab on today. */
  const flowBody = (value: HouseAnswer, ui: Partial<HouseUi> = {}, language: (typeof LANGUAGES)[number] = "en") => body(value, { tab: "flow", ...ui }, language);

  it("decodes the nodes and links, takes a role it does not know and drops a link to a missing node", () => {
    const raw = read("house/villa_battery_sun.json");
    const flow = raw["energy_flow"] as Record<string, unknown>;
    const nodes = [...(flow["nodes"] as object[]), { id: "source.car", side: "source", role: "car", kwh: 1.2, soc_pct: null }, { id: "use.heat", side: "use", role: "heat_pump", kwh: 0.4, soc_pct: null }];
    const links = [...(flow["links"] as object[]), { from: "source.car", to: "use.nowhere", kwh: 1 }];
    const decoded = decodeHouse({ ...raw, energy_flow: { ...flow, nodes, links } });
    expect(decoded.ok).toBe(true);
    const value = decoded.ok ? decoded.value.energy_flow! : null;
    expect(value?.nodes.map((node) => node.role)).toContain("heat_pump");
    expect(value?.links.some((link) => link.to === "use.nowhere")).toBe(false);
    expect(decodeHouse({ ...raw, energy_flow: { ...flow, nodes: [{ id: "x", side: "middle", role: "grid", kwh: 1, soc_pct: null }] } })).toEqual({ ok: false, failure: "malformed" });
    expect(decodeHouse({ ...raw, energy_flow: { ...flow, links: [{ from: "source.grid", to: "use.house", kwh: -1 }] } })).toEqual({ ok: false, failure: "malformed" });
    const { energy_flow: _flow, ...older } = raw;
    expect(decodeHouse(older).ok && (decodeHouse(older) as { value: HouseAnswer }).value.energy_flow).toBeNull();
  });

  it("draws the sources left and the uses right, a band per flow, and words each block with its kWh and share", () => {
    const card = flowBody(answer(), {}, "sv");
    const section = card.querySelector("[data-part='energy-flow']")!;
    expect(section).not.toBeNull();
    const svgRoot = section.querySelector("svg")!;
    expect(Number(svgRoot.getAttribute("width"))).toBe(340);
    const nodes = Array.from(svgRoot.querySelectorAll(".spotnav-house-flow-node")).map((node) => `${node.getAttribute("data-side")}:${node.getAttribute("data-role")}`);
    expect(nodes).toEqual(["source:solar", "source:battery", "source:grid", "use:battery", "use:house", "use:heat", "use:car", "use:grid"]);
    expect(svgRoot.querySelectorAll(".spotnav-house-flow-band")).toHaveLength(answer().energy_flow!.links.length);
    const grid = svgRoot.querySelector(".spotnav-house-flow-node[data-role='grid'][data-side='source']")!;
    // One rule for a tall block and a short one: the share in the name's pill, never at the block's bottom.
    expect(Array.from(grid.querySelectorAll("text")).map((text) => text.textContent)).toEqual(["Nät · 83 %", "76,9 kWh"]);
    expect(grid.querySelector(".spotnav-house-flow-pill")).not.toBeNull();
    const sun = svgRoot.querySelector(".spotnav-house-flow-node[data-role='solar']")!;
    expect(Array.from(sun.querySelectorAll("text")).map((text) => text.textContent)).toEqual(["Sol · 8 %", "7,5 kWh"]);
    const battery = svgRoot.querySelector(".spotnav-house-flow-node[data-role='battery'][data-side='use']")!;
    expect(battery.textContent).toContain("nu 48 %");
    expect(svgRoot.getAttribute("aria-label")).toMatch(/^Sol 7,5 kWh \(8 %\), Batteri 8,6 kWh/);
    expect(card.querySelector("[data-pick-label]")?.textContent).toBe("I dag · till 17:00");
    // How the flow is allocated is said in the history dialog, not under the diagram.
    expect(section.textContent).not.toContain("varje timme går solen");
    const heat = svgRoot.querySelector(".spotnav-house-flow-node[data-role='heat']")!;
    expect(heat.querySelector("text")?.textContent).toBe("Värme · 14 %");
  });

  it("grows with the number of blocks so the larger uses get the tall form", () => {
    expect(flowHeight(328, 3)).toBe(250);
    expect(flowHeight(328, 4)).toBe(320);
    expect(flowHeight(328, 9)).toBe(440);
    const card = flowBody(answer(), {}, "sv");
    for (const role of ["battery", "car"]) {
      const node = card.querySelector(`.spotnav-house-flow-node[data-side='use'][data-role='${role}']`)!;
      expect(node.querySelector(".spotnav-house-flow-value")).not.toBeNull();
    }
  });

  it("keeps every block tall enough for its words", () => {
    const heights = blockHeights([7.5, 8.6, 76.9], 300);
    expect(Math.min(...heights)).toBeGreaterThanOrEqual(MIN_NODE);
    expect(heights.reduce((a, b) => a + b, 0) + 12).toBeCloseTo(300, 6);
    expect(blockHeights([0, 0], 100)).toEqual([MIN_NODE, MIN_NODE]);
  });

  it("leaves out a use with no energy, and draws nothing without a source", () => {
    const value = answer();
    const flow = value.energy_flow!;
    const noCar = { ...flow, nodes: flow.nodes.map((node) => (node.role === "car" ? { ...node, kwh: 0 } : node)), links: flow.links.filter((link) => link.to !== "use.car") };
    const roles = Array.from(flowBody({ ...value, energy_flow: noCar }).querySelectorAll(".spotnav-house-flow-node")).map((node) => node.getAttribute("data-role"));
    expect(roles).not.toContain("car");
    const empty = { ...flow, nodes: flow.nodes.filter((node) => node.side === "use") };
    // Today: a short line instead of an empty diagram; a past day: nothing.
    const today = flowBody({ ...value, energy_flow: empty }, {}, "sv").querySelector("[data-part='energy-flow']")!;
    expect(today.querySelector("svg")).toBeNull();
    expect(today.textContent).toContain("Dagens energiflöde visas när de första fem minuterna är inne.");
  });

  it("grows a column as wide as its widest pill needs, from the bands, and gives the pill's words room each side", () => {
    // The usual width holds a short pill; a wider one grows its own column alone.
    const [usualLeft, usualRight] = columnWidths(328, 40, 40);
    expect(usualLeft).toBe(usualRight);
    const [left, right] = columnWidths(328, 40, 96);
    expect(left).toBe(usualLeft);
    expect(right).toBe(96 + 2 * PILL_PAD + 12);
    // The bands keep their share of the width: two very wide columns give way in proportion, never below the usual.
    const [tightLeft, tightRight] = columnWidths(328, 160, 160);
    expect(tightLeft + tightRight).toBeLessThanOrEqual(328 * 0.78);
    expect(tightLeft).toBeGreaterThanOrEqual(usualLeft);
    // Drawn: the pill's words are measured as drawn (here 7 px a character), and the pill is wider than them by the
    // padding each side; words the column cannot hold are squeezed, never clipped.
    const flow = answer().energy_flow!;
    const measure = (words: string): number => words.length * 7;
    const drawn = renderFlow(document, "sv", flow, 328, "t", false, null, null, measure)!;
    for (const node of Array.from(drawn.querySelectorAll(".spotnav-house-flow-node"))) {
      const pill = node.querySelector(".spotnav-house-flow-pill")!;
      const name = node.querySelector(".spotnav-house-flow-name")!;
      expect(name.textContent).toMatch(/ · \d+ %$/);
      expect(Number(pill.getAttribute("width"))).toBeGreaterThanOrEqual(measure(name.textContent!) + 2 * PILL_PAD - 0.01);
      expect(name.hasAttribute("textLength")).toBe(false);
      // The share is in the pill alone: no other text of the block is a bare percentage.
      expect(Array.from(node.querySelectorAll("text")).filter((text) => /^\d+ %$/.test(text.textContent ?? ""))).toHaveLength(0);
    }
    const uses = Array.from(drawn.querySelectorAll<SVGRectElement>(".spotnav-house-flow-node[data-side='use'] .spotnav-house-flow-block"));
    const sources = Array.from(drawn.querySelectorAll<SVGRectElement>(".spotnav-house-flow-node[data-side='source'] .spotnav-house-flow-block"));
    // "Batteri · 41 %" (14 characters) is the widest on the right: that column is the wider one.
    expect(Number(uses[0]!.getAttribute("width"))).toBe(14 * 7 + 2 * PILL_PAD + 12);
    expect(Number(sources[0]!.getAttribute("width"))).toBeLessThan(Number(uses[0]!.getAttribute("width")));
    expect(Number(uses[0]!.getAttribute("x"))).toBe(328 - Number(uses[0]!.getAttribute("width")));
    const squeezed = renderFlow(document, "sv", flow, 328, "t", false, null, null, (words) => words.length * 20)!;
    expect(squeezed.querySelector(".spotnav-house-flow-name")?.getAttribute("lengthAdjust")).toBe("spacingAndGlyphs");
    // Without a measure (nothing laid out) the words are estimated and the diagram is still drawn.
    expect(renderFlow(document, "sv", flow, 328, "t", false, null, null, () => null)).not.toBeNull();
  });

  it("keeps a month's or a year's figures narrow: no decimal from 100 kWh, a smaller figure from 1 000 kWh", () => {
    const labels = flowLabels("sv", 1000);
    expect(labels.kwh(99.94)).toBe("99,9 kWh");
    expect(labels.kwh(183.4)).toBe("183 kWh");
    expect(labels.kwh(2037)).toBe("2\u00a0037 kWh");
    const value = answer();
    const flow = value.energy_flow!;
    const big = { ...flow, nodes: flow.nodes.map((node) => ({ ...node, kwh: node.kwh * 100 })), links: flow.links.map((link) => ({ ...link, kwh: link.kwh * 100 })) };
    const svgRoot = flowBody({ ...value, energy_flow: big }, {}, "sv").querySelector("[data-part='energy-flow'] svg")!;
    expect(svgRoot.querySelector(".spotnav-house-flow-node[data-role='grid'][data-side='source'] .spotnav-house-flow-value-long")?.textContent).toBe("7\u00a0689 kWh");
  });

  it("says it is on its way in today's first minutes, before the first 5-minute row", () => {
    const value = answer();
    const flow = value.energy_flow!;
    const first = { ...flow, hours: 0, car_hours: 0, heat_hours: 0, step_min: 15, through: "2026-11-12T23:00:00+00:00", nodes: flow.nodes.map((node) => ({ ...node, kwh: 0 })), links: [] };
    const section = flowBody({ ...value, energy_flow: first }, {}, "en").querySelector("[data-part='energy-flow']")!;
    expect(section.querySelector("svg")).toBeNull();
    expect(Array.from(section.querySelectorAll("p")).map((p) => p.textContent)).toEqual(["Today's energy flow appears once the first five minutes are in."]);
  });

  it("follows the day by the quarter hour: says how far it reaches", () => {
    const value = answer();
    const flow = { ...value.energy_flow!, step_min: 15, through: "2026-11-13T16:15:00+00:00" };
    const card = flowBody({ ...value, energy_flow: flow }, {}, "sv");
    expect(card.querySelector("[data-pick-label]")?.textContent).toBe("I dag · till 17:15");
    const raw = JSON.parse(JSON.stringify(read("house/villa_battery_sun.json")));
    delete raw.energy_flow.step_min;
    const older = decodeHouse(raw);
    expect(older.ok && older.value.energy_flow?.step_min).toBe(60);
    raw.energy_flow.step_min = "15";
    expect(decodeHouse(raw).ok).toBe(false);
  });

  it("draws no block without a band and no band without width", () => {
    const value = answer();
    const flow = {
      ...value.energy_flow!,
      nodes: [
        { id: "source.battery", side: "source" as const, role: "battery", kwh: 6, soc_pct: null },
        { id: "source.grid", side: "source" as const, role: "grid", kwh: 0.06, soc_pct: null },
        { id: "use.house", side: "use" as const, role: "house", kwh: 5.99, soc_pct: null },
        { id: "use.heat", side: "use" as const, role: "heat", kwh: 0.04, soc_pct: null },
        { id: "use.grid", side: "use" as const, role: "grid", kwh: 0.03, soc_pct: null },
      ],
      links: [
        { from: "source.battery", to: "use.house", kwh: 5.98 },
        { from: "source.battery", to: "use.grid", kwh: 0.01 },
        { from: "source.battery", to: "use.heat", kwh: 0.01 },
        { from: "source.grid", to: "use.heat", kwh: 0.03 },
        { from: "source.grid", to: "use.house", kwh: 0.01 },
      ],
    };
    const svgRoot = flowBody({ ...value, energy_flow: flow }).querySelector("[data-part='energy-flow'] svg")!;
    const nodes = Array.from(svgRoot.querySelectorAll(".spotnav-house-flow-node")).map((node) => `${node.getAttribute("data-side")}:${node.getAttribute("data-role")}`);
    expect(nodes).toEqual(["source:battery", "source:grid", "use:house"]);
    const bands = Array.from(svgRoot.querySelectorAll(".spotnav-house-flow-band"));
    expect(bands.map((band) => `${band.getAttribute("data-from")}>${band.getAttribute("data-to")}`)).toEqual(["battery>house", "grid>house"]);
    for (const band of bands) {
      const numbers = (band.getAttribute("d") ?? "").match(/-?\d+(\.\d+)?/g)!.map(Number);
      // M x0,a0 … x0,a1 Z: the band's thickness at its source end.
      expect(numbers[numbers.length - 1]! - numbers[1]!).toBeGreaterThanOrEqual(MIN_BAND - 0.1);
    }
    // Every block drawn has a band at it.
    const ends = new Set(bands.flatMap((band) => [`source:${band.getAttribute("data-from")}`, `use:${band.getAttribute("data-to")}`]));
    expect(nodes.every((node) => ends.has(node))).toBe(true);
  });

  it("is worded in every language", () => {
    for (const language of LANGUAGES) {
      for (const key of ["house.flow.house", "house.flow.car", "house.flow.socNow", "house.flow.through", "house.flow.rule", "house.flow.ruleQuarter", "house.flow.waiting", "house.flow.carPart"] as const) {
        expect(translate(language, key, { pct: "1 %", time: "17:00" })).not.toBe(key);
      }
    }
  });
});

describe("the heat pump", () => {
  it("decodes the heat block and each hour's heat, and an answer before heat as none", () => {
    const full = answer();
    expect(full.heat?.status).toBe("found");
    expect(full.heat?.day).toEqual({ date: "2026-11-13", hours: 17, heat_kwh: 10.57, house_kwh: 20.5 });
    expect(full.heat?.comparison?.hours).toBe(168);
    expect(full.hours.filter((hour) => hour.heat_kw !== null)).toHaveLength(12);
    expect(full.energy_flow?.heat_hours).toBe(16);
    const raw = JSON.parse(JSON.stringify(read("house/villa_battery_sun.json")));
    delete raw.heat;
    delete raw.energy_flow.heat_hours;
    for (const hour of raw.hours) {
      delete hour.heat_kw;
      delete hour.heat_forecast_kw;
      delete hour.car_kw;
    }
    const older = decodeHouse(raw);
    expect(older.ok && older.value.heat).toBeNull();
    expect(older.ok && older.value.hours.every((hour) => hour.heat_kw === null && hour.heat_forecast_kw === null && hour.car_kw === null)).toBe(true);
    // A mistyped heat block makes the answer unreadable, never half-shown.
    const broken = JSON.parse(JSON.stringify(read("house/villa_battery_sun.json")));
    broken.heat.day.heat_kwh = "10";
    expect(decodeHouse(broken).ok).toBe(false);
  });

  it("says the day's heat beside the house, and keys heat in the legend", () => {
    // The day's heat is Now's heat node (the energy flow's figure) and a tile; the sentence stays for other callers.
    expect(heatLine("sv", answer())).toBe("Värme i dag: 10,6 kWh av husets 20,5 kWh (52 %)");
    const now = body(answer(), { tab: "now" }, "sv");
    expect(now.querySelector("[data-line='heat']")).toBeNull();
    // The house's day under its ring holds its heat.
    expect(now.querySelector("[data-k='today-house']")?.textContent).toBe("29,4 kWh i dag");
    const card = body(answer(), {}, "sv");
    const legend = Array.from(card.querySelectorAll(".spotnav-house-legend li")).map((item) => item.textContent);
    expect(legend).toContain("Värme");
    const learning = body(answer("house/house_learning.json"));
    expect(learning.querySelector("[data-line='heat']")).toBeNull();
    expect(learning.querySelector(".spotnav-house-heat-bar")).toBeNull();
  });

  it("names the meter and the forecast split in the sources", () => {
    const open = body(answer(), { sources: true }, "en");
    const sources = Array.from(open.querySelectorAll(".spotnav-house-facts li")).map((item) => item.textContent);
    expect(sources).toContain("Heat pump meter: Värme Effekt (chosen in Settings)");
    expect(sources).toContain("House forecast as heat plus the rest: ±0.04 kW against ±0.09 kW for the whole (168 h, shown only)");
  });

  it("asks where to choose when more than one meter could be it, and is quiet once found with no hour yet", () => {
    const value = answer();
    value.heat = { ...value.heat!, status: "ambiguous", entity_id: null, name: null, candidates: ["sensor.hp_power", "sensor.pool_power"], day: null, comparison: null };
    const line = body(value, { tab: "now" }, "en").querySelector("[data-line='heat']")?.textContent;
    expect(line).toBe("More than one meter could be the heat pump's (sensor.hp_power, sensor.pool_power): choose it in Settings, Site.");
    value.heat = { ...value.heat, status: "found", entity_id: "sensor.hp_power", candidates: [] };
    expect(body(value, { tab: "now" }, "en").querySelector("[data-line='heat']")).toBeNull();
    value.heat = { ...value.heat, status: "unusable" };
    expect(body(value, { tab: "now" }, "en").querySelector("[data-line='heat']")?.textContent).toContain("neither a power nor an energy sensor");
  });

  it("is worded in every language", () => {
    const value = answer();
    for (const language of LANGUAGES) {
      const text = body(value, { sources: true }, language).textContent ?? "";
      expect(text, language).toContain(translate(language, "house.flow.heat"));
      expect(text, language).not.toMatch(/house\.heat|house\.sources\.heat|\{\w+\}/);
    }
  });
});

describe("the chart's geometry", () => {
  it("is as tall as the width asks, bounded, and maps a point to its hour", () => {
    expect(houseChartHeight(340)).toBe(150);
    expect(houseChartHeight(500)).toBe(220);
    expect(houseChartHeight(2000)).toBe(230);
    const value = answer();
    const chart = renderHouseChart({
      hours: value.hours,
      timeZone: value.time_zone,
      nowMs: NOW,
      width: 340,
      height: 150,
      labels: { kw: String, price: String, priceUnit: "öre", now: "Now", hour: () => "", day: () => "" },
      title: "t",
      description: "d",
      ids: { title: "a", description: "b" },
    });
    expect(chart.hourAt(chart.scale.left + 0.1)).toBe(0);
    expect(chart.hourAt(chart.scale.right - 0.1)).toBe(35);
    expect(chart.hourAt(0)).toBeNull();
    chart.select(5);
    expect(chart.element.querySelector(".spotnav-selection")?.getAttribute("display")).toBeNull();
  });
});

describe("the element", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    document.body.innerHTML = "";
    if (customElements.get(HOUSE_CARD_ELEMENT) === undefined) {
      customElements.define(HOUSE_CARD_ELEMENT, SpotnavHouseCard);
    }
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  function mount(config: unknown, hass: FakeHass): SpotnavHouseCard {
    const element = document.createElement(HOUSE_CARD_ELEMENT) as SpotnavHouseCard;
    element.setConfig(config);
    element.hass = hass.snapshot("s", "en");
    document.body.append(element);
    return element;
  }

  it("takes a site or a charger, and refuses a mistyped one", () => {
    expect(parseHouseConfig({ type: "custom:spotnav-house-card", site: "s1" })).toEqual({ type: "custom:spotnav-house-card", site: "s1" });
    expect(parseHouseConfig({ type: "custom:spotnav-house-card", charger: "c1", site: "" })).toEqual({
      type: "custom:spotnav-house-card",
      charger: "c1",
    });
    expect(() => parseHouseConfig({ type: "x", site: 3 })).toThrow();
    expect(() => parseHouseConfig(null)).toThrow();
  });

  it("asks for its site's house and shows it; a later failed read keeps it", async () => {
    const hass = new FakeHass();
    const element = mount({ type: "custom:spotnav-house-card", charger: "entry_a" }, hass);
    await vi.advanceTimersByTimeAsync(0);
    expect(hass.messages).toEqual([{ type: "spotnav/get_house", api_version: 1, charger_id: "entry_a" }]);
    expect(element.shadowRoot!.textContent).toContain(translate("en", "house.loading"));
    hass.resolveNext(read("house/villa_battery_sun.json"));
    await vi.advanceTimersByTimeAsync(0);
    // Now first: the schematic, and the live flows asked for.
    expect(element.shadowRoot!.querySelector(".spotnav-now-schematic")).not.toBeNull();
    expect(hass.liveMessages).toEqual([{ type: "spotnav/get_house_now", api_version: 1, charger_id: "entry_a" }]);
    await vi.advanceTimersByTimeAsync(300_000);
    expect(hass.messages).toHaveLength(2);
    hass.rejectNext(apiFailure("spotnav_no_site"));
    await vi.advanceTimersByTimeAsync(0);
    expect(element.shadowRoot!.querySelector(".spotnav-now-schematic")).not.toBeNull();
    element.remove();
    const asked = hass.liveMessages.length;
    await vi.advanceTimersByTimeAsync(600_000);
    expect(hass.messages).toHaveLength(2);
    expect(hass.liveMessages).toHaveLength(asked);
  });

  it("asks only for today; the details open the history at the running month and step by period", async () => {
    const hass = new FakeHass();
    const element = mount({ type: "custom:spotnav-house-card", site: "site_villa" }, hass);
    await vi.advanceTimersByTimeAsync(0);
    hass.resolveNext(read("house/villa_battery_sun.json"));
    await vi.advanceTimersByTimeAsync(0);
    const root = element.shadowRoot!;
    root.querySelector<HTMLButtonElement>("button[data-history='open']")!.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(hass.messages[1]).toEqual({ type: "spotnav/get_house_history", api_version: 1, site_id: "site_villa", period: "month" });
    hass.resolveNext(read("house_history/villa_month.json"));
    await vi.advanceTimersByTimeAsync(0);
    const dialog = root.querySelector<HTMLElement>("[role='dialog']")!;
    // The energy flow is the card's own tab, not a section here; the picker is the card's own.
    expect(dialog.querySelector("[data-part='energy-flow']")).toBeNull();
    expect(dialog.querySelector(".spotnav-house-picker")).not.toBeNull();
    expect(dialog.querySelector("[data-detailed]")).toBeNull();
    expect(dialog.querySelectorAll(".spotnav-history-bar")).toHaveLength(30);
    dialog.querySelector<HTMLButtonElement>("button[data-step='back']")!.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(hass.messages[2]).toMatchObject({ period: "month", date: "2026-10-01" });
    hass.resolveNext(read("house_history/villa_month.json"));
    await vi.advanceTimersByTimeAsync(0);
    dialog.querySelector<HTMLButtonElement>("button[data-kind='day']")!.focus();
    dialog.querySelector<HTMLButtonElement>("button[data-kind='day']")!.click();
    await vi.advanceTimersByTimeAsync(0);
    // The dialog is drawn anew; the focus stays on the kind chosen.
    expect((root.activeElement as HTMLElement | null)?.dataset["kind"]).toBe("day");
    expect(hass.messages[3]).toMatchObject({ type: "spotnav/get_house_history", period: "day" });
    hass.resolveNext(read("house_history/villa_day.json"));
    await vi.advanceTimersByTimeAsync(0);
    expect(dialog.querySelectorAll(".spotnav-history-bar")).toHaveLength(24);
    await vi.advanceTimersByTimeAsync(300_000);
    expect(hass.messages.filter((message) => message.type === "spotnav/get_house").every((message) => !("date" in message))).toBe(true);
    element.remove();
  });

  it("toggles a legend series, remembers it in this browser and finds it again in a new card; without storage it still toggles", async () => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", { getItem: (key: string) => store.get(key) ?? null, setItem: (key: string, value: string) => void store.set(key, value) });
    const load = async (): Promise<SpotnavHouseCard> => {
      const hass = new FakeHass();
      const element = mount({ type: "custom:spotnav-house-card", site: "site_villa" }, hass);
      await vi.advanceTimersByTimeAsync(0);
      hass.resolveNext(read("house/villa_battery_sun.json"));
      await vi.advanceTimersByTimeAsync(0);
      return element;
    };
    const first = await load();
    const root = first.shadowRoot!;
    root.querySelector<HTMLButtonElement>("[role='tab'][data-tab='graph']")!.click();
    expect(root.querySelector("svg .spotnav-house-car-bar")).toBeNull();
    root.querySelector<HTMLButtonElement>("button[data-legend='car']")!.click();
    expect(root.querySelector("svg .spotnav-house-car-bar")).not.toBeNull();
    expect(root.querySelector("button[data-legend='car']")!.getAttribute("aria-pressed")).toBe("true");
    root.querySelector<HTMLButtonElement>("button[data-legend='sun']")!.click();
    expect(root.querySelector("svg .spotnav-house-sun-area")).toBeNull();
    expect(JSON.parse(store.get("spotnav-card.house.hidden.energy")!)).toEqual(["sun"]);
    // The price view (Price and battery) keeps its own choice.
    root.querySelector<HTMLButtonElement>("[role='tab'][data-tab='price']")!.click();
    expect(root.querySelector("button[data-legend='buy']")!.getAttribute("aria-pressed")).toBe("true");
    root.querySelector<HTMLButtonElement>("button[data-legend='buy']")!.click();
    expect(root.querySelector("svg .spotnav-house-price-buy")).toBeNull();
    expect(store.has("spotnav-card.house.hidden.price")).toBe(true);
    first.remove();
    const again = await load();
    again.shadowRoot!.querySelector<HTMLButtonElement>("[role='tab'][data-tab='graph']")!.click();
    expect(again.shadowRoot!.querySelector("svg .spotnav-house-car-bar")).not.toBeNull();
    expect(again.shadowRoot!.querySelector("svg .spotnav-house-sun-area")).toBeNull();
    again.shadowRoot!.querySelector<HTMLButtonElement>("[role='tab'][data-tab='price']")!.click();
    expect(again.shadowRoot!.querySelector("svg .spotnav-house-price-buy")).toBeNull();
    again.remove();
    // No storage at all: the defaults, and a toggle still works for the page's life.
    vi.stubGlobal("localStorage", undefined);
    const bare = await load();
    bare.shadowRoot!.querySelector<HTMLButtonElement>("[role='tab'][data-tab='graph']")!.click();
    expect(bare.shadowRoot!.querySelector("svg .spotnav-house-car-bar")).toBeNull();
    bare.shadowRoot!.querySelector<HTMLButtonElement>("button[data-legend='car']")!.click();
    expect(bare.shadowRoot!.querySelector("svg .spotnav-house-car-bar")).not.toBeNull();
    bare.remove();
    vi.unstubAllGlobals();
  });

  it("says a SpotNav without the command needs updating", async () => {
    const hass = new FakeHass();
    const element = mount({ type: "custom:spotnav-house-card", site: "site_1" }, hass);
    await vi.advanceTimersByTimeAsync(0);
    expect(hass.messages[0]).toEqual({ type: "spotnav/get_house", api_version: 1, site_id: "site_1" });
    hass.rejectNext(apiFailure("unknown_command"));
    await vi.advanceTimersByTimeAsync(0);
    expect(element.shadowRoot!.textContent).toContain(translate("en", "house.unsupported"));
  });

  it("asks nothing without a target", async () => {
    const hass = new FakeHass();
    const element = mount({ type: "custom:spotnav-house-card" }, hass);
    await vi.advanceTimersByTimeAsync(0);
    expect(hass.messages).toEqual([]);
    expect(element.shadowRoot!.textContent).toContain(translate("en", "house.unconfigured"));
  });
});

describe("a learning period that holds something back", () => {
  it("decodes the learning and the sun's days left, and an older backend without them", () => {
    const full = answer();
    expect(full.learning).toEqual([{ what: "phase_peaks", days_left: 13, cap_kw: 0 }]);
    expect(full.sun?.days_left).toBe(2);
    expect(answer("house/villa_past_day.json").learning).toEqual([]);
    const older = read("house/villa_battery_sun.json");
    delete older["learning"];
    delete (older["sun"] as Record<string, unknown>)["days_left"];
    const decoded = decodeHouse(older);
    expect(decoded.ok && decoded.value.learning).toEqual([]);
    expect(decoded.ok && decoded.value.sun?.days_left).toBeNull();
    const broken = read("house/villa_battery_sun.json");
    broken["learning"] = [{ what: "phase_peaks", days_left: -1, cap_kw: 0 }];
    expect(decodeHouse(broken).ok).toBe(false);
  });

  it("says it in Now, small and grey, in Swedish as the owner asked", () => {
    expect(learningLines("sv", answer())).toEqual(["Lär sig husets toppar, 13 dygn kvar. Laddar inte från nätet förrän dess."]);
    const capped = { ...answer(), learning: [{ what: "phase_peaks", days_left: 1, cap_kw: 2.4 }] };
    expect(learningLines("en", capped)).toEqual([
      "Grid charging at most 2.4 kW while the house's peaks are being learned (1 day left).",
    ]);
    expect(learningLines("sv", { ...answer(), learning: [{ what: "phase_peaks", days_left: 9, cap_kw: 1.44 }] })).toEqual([
      "Nätladdning högst 1,4 kW medan husets toppar lärs in (9 dygn kvar).",
    ]);
    const line = body(answer(), { tab: "now" }, "sv").querySelector<HTMLElement>('[data-line="learning"]');
    expect(line?.textContent).toContain("13 dygn kvar");
    expect(line?.classList.contains("spotnav-house-sub")).toBe(true);
    expect(body(answer(), { tab: "graph" }, "sv").querySelector('[data-line="learning"]')).toBeNull();
  });

  it("shows nothing when nothing is held back, or a kind it does not know", () => {
    expect(body({ ...answer(), learning: [] }).querySelector('[data-line="learning"]')).toBeNull();
    expect(learningLines("en", { ...answer(), learning: [{ what: "something_new", days_left: 3, cap_kw: 0 }] })).toEqual([]);
  });

  it("says the sun correction's days left where the solar forecast is named", () => {
    const sv = body(answer(), { sources: true }, "sv").textContent ?? "";
    expect(sv).toContain("Solprognos: Forecast.Solar · korrigeringen lär sig, 2 dygn kvar");
    const learnt = { ...answer(), sun: { ...answer().sun!, status: "shadow", days_left: null } };
    const en = body(learnt, { sources: true }).textContent ?? "";
    expect(en).toContain("Solar forecast: Forecast.Solar");
    expect(en).not.toContain("correction learning");
  });

  it("has the lines in every language", () => {
    for (const language of LANGUAGES) {
      const capped = { ...answer(), learning: [{ what: "phase_peaks", days_left: 13, cap_kw: 2.4 }] };
      for (const line of [...learningLines(language, answer()), ...learningLines(language, capped)]) {
        expect(line, language).toMatch(/13/);
        expect(line, language).not.toContain("{");
      }
      expect(learningLines(language, capped)[0], language).toMatch(/2[.,]4/);
    }
  });
});

describe("reads that come back out of order", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    if (customElements.get(HOUSE_CARD_ELEMENT) === undefined) {
      customElements.define(HOUSE_CARD_ELEMENT, SpotnavHouseCard);
    }
  });
  afterEach(() => {
    vi.useRealTimers();
    document.body.replaceChildren();
  });

  const labelled = (label: string) => {
    const raw = read("house/villa_battery_sun.json");
    return { ...raw, battery: { ...(raw["battery"] as object), label } };
  };
  const shownLabel = (element: SpotnavHouseCard): string => (element as never as { state: { answer: { battery: { label: string } } } }).state.answer.battery.label;

  it("keeps the newer answer when an older read arrives after it", async () => {
    const hass = new FakeHass();
    const element = document.createElement(HOUSE_CARD_ELEMENT) as SpotnavHouseCard;
    element.setConfig({ type: "custom:spotnav-house-card", charger: "entry_a" });
    element.hass = hass.snapshot("s", "en");
    document.body.append(element);
    await vi.advanceTimersByTimeAsync(0);
    hass.resolveNext(labelled("first"));
    await vi.advanceTimersByTimeAsync(0);
    const older = element.refresh();
    const newer = element.refresh();
    expect(hass.outstanding).toBe(2);
    hass.resolveAt(1, labelled("newer"));
    await vi.advanceTimersByTimeAsync(0);
    hass.resolveAt(0, labelled("older"));
    await Promise.all([older, newer]);
    expect(shownLabel(element)).toBe("newer");
  });

  it("keeps the newer live reading when an older one arrives after it", async () => {
    const hass = new FakeHass();
    const resolvers: ((value: unknown) => void)[] = [];
    hass.liveHandler = () => new Promise((resolve) => resolvers.push(resolve));
    const element = document.createElement(HOUSE_CARD_ELEMENT) as SpotnavHouseCard;
    element.setConfig({ type: "custom:spotnav-house-card", charger: "entry_a" });
    element.hass = hass.snapshot("s", "en");
    document.body.append(element);
    await vi.advanceTimersByTimeAsync(0);
    hass.resolveNext(read("house/villa_battery_sun.json"));
    await vi.advanceTimersByTimeAsync(0);
    expect(resolvers).toHaveLength(1);
    const older = element.readLive();
    expect(resolvers).toHaveLength(2);
    const base = read("house_now/villa_car.json");
    resolvers[1]!({ ...base, house_kw: 9.9 });
    await vi.advanceTimersByTimeAsync(0);
    resolvers[0]!({ ...base, house_kw: 1.1 });
    await older;
    await vi.advanceTimersByTimeAsync(0);
    const live = (element as never as { live: Record<string, unknown> }).live;
    expect(Object.values(live)).toContain(9.9);
    expect(Object.values(live)).not.toContain(1.1);
  });
});
