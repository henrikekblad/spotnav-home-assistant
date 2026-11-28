// The Energy graph's money line for a month or a year (SpotNav 3.0): "Electricity 521 kr · without battery
// 573 kr · the sun gave 91 kr", from the history the graph already holds, and the tap that opens the details for the
// same period.

import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it, vi } from "vitest";

import { HistoryDialog } from "../src/history-dialog";
import { decodeHouseHistory, type HouseHistory } from "../src/house-history";
import { decodeHouse, type HouseAnswer } from "../src/house-model";
import { periodMoneyLine } from "../src/house-period-view";
import { houseBody, type HouseTabsData, type HouseUi } from "../src/house-view";
import { LANGUAGES, registerTranslation, forgetLanguages, translate } from "../src/i18n";
import { TRANSLATIONS } from "../src/i18n/all";

const FIXTURES = join(__dirname, "..", "..", "tests", "fixtures");
const NOW = Date.parse("2026-11-13T16:20:00+00:00");

function read(...parts: string[]): Record<string, unknown> {
  return JSON.parse(readFileSync(join(FIXTURES, ...parts), "utf8")) as Record<string, unknown>;
}

function history(name: string): HouseHistory {
  const decoded = decodeHouseHistory(read("house_history", name));
  if (!decoded.ok) {
    throw new Error("the fixture must decode");
  }
  return decoded.value;
}

function house(): HouseAnswer {
  const decoded = decodeHouse(read("house", "villa_battery_sun.json"));
  if (!decoded.ok) {
    throw new Error("the fixture must decode");
  }
  return decoded.value;
}

/** The villa's month with every day of it reviewed (the fixture's own has 13 of 15). */
function wholeMonth(): HouseHistory {
  const month = history("villa_month.json");
  return { ...month, review: { ...month.review!, battery_days: 15, sun_days: 15, period_days: 15 } };
}

function graph(answer: HouseHistory, choice: HouseUi["choice"], handlers: Record<string, unknown> = {}): HTMLElement {
  return houseBody({
    doc: document,
    language: "en",
    state: { kind: "ready", answer: house() },
    ui: { selected: null, tab: "graph", choice },
    handlers: { onSelect: vi.fn(), ...handlers } as never,
    width: 340,
    nowMs: NOW,
    idPrefix: "t",
    tabs: { live: null, history: { kind: "ready", answer }, day: null, today: "2026-11-13" } as HouseTabsData,
  });
}

describe("the Energy graph's money line", () => {
  it("says the month's cost, what it would have cost without the battery and what the sun gave", () => {
    const month = wholeMonth();
    // 52 122 öre net, the battery saved 5 200, the sun gave 9 100 (minor units): 521 kr, 573 kr, 91 kr.
    expect(periodMoneyLine("en", month)).toBe("Electricity 521 kr · without battery 573 kr · the sun gave 91 kr");
    const card = graph(month, { period: "month", date: null }, { onHistory: vi.fn() });
    const line = card.querySelector<HTMLButtonElement>("button[data-line='period-money']")!;
    expect(line.textContent).toBe("Electricity 521 kr · without battery 573 kr · the sun gave 91 kr");
    expect(line.title).toBe("Open the details for November 2026");
    // The line sits under the graph.
    expect(card.querySelector(".spotnav-house-period-surface")!.compareDocumentPosition(line) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("wraps between its parts on a narrow screen, never inside one, and is never cut", () => {
    const line = graph(wholeMonth(), { period: "month", date: null }, { onHistory: vi.fn() }).querySelector("button[data-line='period-money']")!;
    expect([...line.querySelectorAll("span")].map((part) => part.textContent)).toEqual(["Electricity 521 kr ·", "without battery 573 kr ·", "the sun gave 91 kr"]);
    const style = readFileSync(join(__dirname, "..", "src", "house-period-view.ts"), "utf8");
    expect(style).toMatch(/\.\$\{P\.moneyPart\} \{\s*white-space: nowrap;/);
    expect(style.match(/\.\$\{P\.moneyLine\} \{[^}]*\}/s)![0]).not.toMatch(/nowrap|ellipsis|overflow/);
  });

  it("says a part that covers only some of the period's days over the days it has", () => {
    // 13 of the month's 15 days is the review's lag, so the month shows all; a year with 13 of 319 days says so.
    expect(periodMoneyLine("en", history("villa_year.json"))).toBe("Electricity 521 kr · the battery saved 52 kr (13 d) · the sun gave 91 kr (13 d)");
    expect(periodMoneyLine("en", history("villa_month.json"))).toBe("Electricity 521 kr · without battery 573 kr · the sun gave 91 kr");
  });

  it("lets the nightly review lag by two days, but not a day missing earlier or more than two", () => {
    const month = history("villa_month.json");
    const withDays = (battery: number, sun: number): HouseHistory => ({ ...month, review: { ...month.review!, battery_days: battery, sun_days: sun, period_days: 15 } });
    // The last two days not yet reviewed: 13 of 15.
    expect(periodMoneyLine("en", withDays(13, 13))).toBe("Electricity 521 kr · without battery 573 kr · the sun gave 91 kr");
    // A review that began mid-period (12 of 15 days): each part is said over the days it has.
    expect(periodMoneyLine("en", withDays(12, 13))).toBe("Electricity 521 kr · the battery saved 52 kr (12 d) · the sun gave 91 kr");
    expect(periodMoneyLine("en", withDays(13, 12))).toBe("Electricity 521 kr · without battery 573 kr · the sun gave 91 kr (12 d)");
    expect(periodMoneyLine("en", withDays(0, 0))).toBe("Electricity 521 kr");
  });

  it("reads as a real site whose review began mid-month: 13 and 14 of 27 days", () => {
    const month = history("villa_month.json");
    const site: HouseHistory = { ...month, review: { ...month.review!, battery_days: 13, sun_days: 14, period_days: 27 } };
    expect(periodMoneyLine("en", site)).toBe("Electricity 521 kr · the battery saved 52 kr (13 d) · the sun gave 91 kr (14 d)");
  });

  it("shows the sun alone on a site without a battery, and nothing the site does not have", () => {
    expect(periodMoneyLine("en", history("solar_alone_month.json"))).toBe("Electricity 521 kr · the sun gave 135 kr");
    const bare = { ...wholeMonth(), review: null, sun: null };
    expect(periodMoneyLine("en", bare)).toBe("Electricity 521 kr");
    const noSun = { ...wholeMonth(), review: { ...wholeMonth().review!, sun_gave: null } };
    expect(periodMoneyLine("en", noSun)).toBe("Electricity 521 kr · without battery 573 kr");
  });

  it("has no line without prices for the whole period, and none at all without a figure", () => {
    expect(periodMoneyLine("en", history("house_alone_year.json"))).toBeNull();
    const nothing = { ...wholeMonth(), cost: null, review: null, sun: null };
    expect(periodMoneyLine("en", nothing)).toBeNull();
    expect(graph(nothing, { period: "month", date: null }).querySelector("[data-line='period-money']")).toBeNull();
  });

  it("is not in the Day view", () => {
    const day = history("villa_day.json");
    expect(periodMoneyLine("en", day)).toBeNull();
    expect(graph(day, { period: "day", date: "2026-11-01" }).querySelector("[data-line='period-money']")).toBeNull();
    expect(graph(day, { period: "day", date: null }).querySelector("[data-line='period-money']")).toBeNull();
  });

  it("opens the details for the same period when it is tapped", () => {
    const onHistory = vi.fn();
    const year = { ...history("villa_year.json"), review: null, sun: null };
    const card = graph(year, { period: "year", date: null }, { onHistory });
    const line = card.querySelector<HTMLButtonElement>("button[data-line='period-money']")!;
    line.click();
    expect(onHistory).toHaveBeenCalledWith(line, { period: "year", date: null });
    const past = graph(wholeMonth(), { period: "month", date: "2026-10-01" }, { onHistory });
    past.querySelector<HTMLButtonElement>("button[data-line='period-money']")!.click();
    expect(onHistory).toHaveBeenLastCalledWith(expect.anything(), { period: "month", date: "2026-10-01" });
  });

  it("is plain text, not a button, where the card cannot open the details", () => {
    const line = graph(wholeMonth(), { period: "month", date: null }).querySelector<HTMLButtonElement>("[data-line='period-money']")!;
    expect(line.disabled).toBe(true);
  });

  it("is worded in all nine languages, with every placeholder filled", () => {
    try {
      for (const language of LANGUAGES) {
        registerTranslation(language, TRANSLATIONS[language]);
        const words = periodMoneyLine(language, wholeMonth())!;
        expect(words, language).not.toMatch(/[{}]/);
        expect(words, language).toContain("521");
        expect(words, language).toContain("573");
        expect(words, language).toContain("91");
        if (language !== "en") {
          expect(words, language).not.toContain("without battery");
          expect(translate(language, "house.periodLine.sun", { amount: "1" }), language).not.toBe("the sun gave 1");
        }
      }
      expect(periodMoneyLine("sv", wholeMonth())).toMatch(/^Elkostnad 521 kr · utan batteri 573 kr · solen gav 91 kr$/);
    } finally {
      forgetLanguages();
    }
  });
});

describe("the details dialog opened on a period", () => {
  it("opens on the month or year the graph shows, the running one when no date is given", () => {
    const seen: Array<{ period: string; date: string | null }> = [];
    const owner = document.createElement("div");
    document.body.append(owner);
    const dialog = new HistoryDialog<HouseHistory>({
      kind: "house",
      doc: document,
      owner,
      background: () => null,
      idPrefix: "t",
      hass: () => null,
      target: () => null,
      language: () => "en",
      width: () => 340,
      decode: decodeHouseHistory,
      body: (input) => {
        seen.push({ period: input.ui.period, date: input.ui.date });
        return document.createElement("div");
      },
    });
    dialog.open(null);
    dialog.open(null, { period: "year", date: null });
    dialog.open(null, { period: "month", date: "2026-10-01" });
    dialog.open(null);
    expect(seen.map((item) => `${item.period} ${item.date}`)).toEqual(["month null", "year null", "month 2026-10-01", "month null"]);
    dialog.destroy();
    owner.remove();
  });
});
