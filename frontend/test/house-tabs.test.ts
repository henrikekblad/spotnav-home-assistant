// The house card's tabs (SpotNav 3.0): the tablist and its keys, the tab remembered per card, the YAML's locked tab,
// the shared period picker and its limits, each tab's content, the live flows' decoder and older payloads.

import { readFileSync } from "node:fs";
import { join } from "node:path";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { HOUSE_CARD_ELEMENT, houseConfigForm, LIVE_REFRESH_MS, parseHouseConfig, SpotnavHouseCard } from "../src/house-card";
import { decodeHouseHistory, type HouseHistory } from "../src/house-history";
import { decodeEnergyFlow, decodeHouse, type HouseAnswer } from "../src/house-model";
import { captionAnchor, chevronScale, chevronSpeed, decodeHouseNow, flowLayout, labelPlace, largestRemainder, lineEnds, lineWidth, NODE_OUTER, NOW_STYLES, nowFigures, ownShare, patchNow, patchSchematic, planRuns, planSentence, priceNow, renderNow, renderSchematic, whyKey, type HouseNow, type NowFigures } from "../src/house-now";
import { energyChart, flowTiles, niceStep, tilesBlock } from "../src/house-period-view";
import { choiceLabel, dayOnly, fitTabs, kindChoice, periodPicker, readTab, setTabFit, stepChoice, tabForKey, tabKey, tabList, TAB_STYLES, writeTab, type PeriodChoice } from "../src/house-tabs";
import { houseBody, type HouseTabsData, type HouseUi } from "../src/house-view";
import { translate } from "../src/i18n";
import { FakeHass } from "./helpers";

const FIXTURES = join(__dirname, "..", "..", "tests", "fixtures");
/** The house fixture's own moment: 13 November 2026, 17:20 in Stockholm. */
const NOW = Date.parse("2026-11-13T16:20:00+00:00");
const TODAY = "2026-11-13";

function read(...parts: string[]): Record<string, unknown> {
  return JSON.parse(readFileSync(join(FIXTURES, ...parts), "utf8")) as Record<string, unknown>;
}

function house(name = "villa_battery_sun.json"): HouseAnswer {
  const decoded = decodeHouse(read("house", name));
  if (!decoded.ok) {
    throw new Error("the fixture must decode");
  }
  return decoded.value;
}

function live(name = "villa_now.json"): HouseNow {
  const decoded = decodeHouseNow(read("house_now", name));
  if (!decoded.ok) {
    throw new Error("the fixture must decode");
  }
  return decoded.value;
}

function history(name: string): HouseHistory {
  const decoded = decodeHouseHistory(read("house_history", name));
  if (!decoded.ok) {
    throw new Error("the fixture must decode");
  }
  return decoded.value;
}

function render(answer: HouseAnswer, ui: Partial<HouseUi>, tabs: Partial<HouseTabsData> = {}, language: "en" | "sv" = "en", handlers: Record<string, unknown> = {}): HTMLElement {
  return houseBody({
    doc: document,
    language,
    state: { kind: "ready", answer },
    ui: { selected: null, ...ui },
    handlers: { onSelect: vi.fn(), ...handlers } as never,
    width: 340,
    nowMs: NOW,
    idPrefix: "t",
    tabs: { live: null, history: null, day: null, today: TODAY, ...tabs },
  });
}

describe("the tablist", () => {
  it("is a WAI-ARIA tablist in a fixed order, the selected tab alone in the tab order", () => {
    const list = tabList(document, "sv", "graph", "t", vi.fn());
    expect(list.getAttribute("role")).toBe("tablist");
    const tabs = Array.from(list.querySelectorAll<HTMLButtonElement>("[role='tab']"));
    expect(tabs.map((tab) => tab.textContent)).toEqual(["Nu", "Plan", "Energiflöde", "Energigraf", "Intäkt", "Pris och batteri"]);
    expect(tabs.map((tab) => tab.getAttribute("aria-selected"))).toEqual(["false", "false", "false", "true", "false", "false"]);
    expect(tabs.map((tab) => tab.tabIndex)).toEqual([-1, -1, -1, 0, -1, -1]);
    expect(tabs[3]!.getAttribute("aria-controls")).toBe("t-panel-graph");
    const card = render(house(), { tab: "graph" });
    const panel = card.querySelector("[role='tabpanel']")!;
    expect(panel.id).toBe("t-panel-graph");
    expect(panel.getAttribute("aria-labelledby")).toBe("t-tab-graph");
  });

  it("words the row by the room it has: long names, short ones, then icons, the long name always its accessible name", () => {
    const list = tabList(document, "sv", "now", "t", vi.fn());
    const tabs = Array.from(list.querySelectorAll<HTMLButtonElement>("[role='tab']"));
    const names = (): Array<string | null> => tabs.map((tab) => tab.textContent);
    const long = ["Nu", "Plan", "Energiflöde", "Energigraf", "Intäkt", "Pris och batteri"];
    expect(list.dataset["fit"]).toBe("long");
    expect(tabs.every((tab) => !tab.hasAttribute("title"))).toBe(true);
    // The row as laid out: long names take 420 px, short ones 250 px, icons always fit.
    const room = (width: number): void => {
      Object.defineProperty(list, "clientWidth", { configurable: true, get: () => width });
      Object.defineProperty(list, "scrollWidth", { configurable: true, get: () => Math.max(width, list.dataset["fit"] === "long" ? 420 : list.dataset["fit"] === "short" ? 250 : 180) });
    };
    room(600);
    expect(fitTabs(list, "sv")).toBe("long");
    expect(names()).toEqual(long);
    room(328);
    expect(fitTabs(list, "sv")).toBe("short");
    expect(names()).toEqual(["Nu", "Plan", "Flöde", "Graf", "Intäkt", "Pris"]);
    expect(tabs.map((tab) => tab.getAttribute("aria-label"))).toEqual(long);
    expect(tabs.map((tab) => tab.title)).toEqual(long);
    // Each tab is held as wide as its selected form (the styles read the words), so choosing a tab never rewords.
    expect(tabs.map((tab) => tab.dataset["text"])).toEqual(["Nu", "Plan", "Flöde", "Graf", "Intäkt", "Pris"]);
    room(200);
    expect(fitTabs(list, "sv")).toBe("icons");
    expect(names()).toEqual(["", "", "", "", "", ""]);
    expect(tabs.every((tab) => tab.querySelector("svg[aria-hidden='true']") !== null)).toBe(true);
    expect(tabs.map((tab) => tab.getAttribute("aria-label"))).toEqual(long);
    expect(tabs.map((tab) => tab.title)).toEqual(long);
    // Wider again: the long names come back, and the tooltips go.
    room(600);
    list.dataset["fit"] = "";
    expect(fitTabs(list, "sv")).toBe("long");
    expect(names()).toEqual(long);
    expect(tabs.every((tab) => !tab.hasAttribute("title"))).toBe(true);
    // A row not laid out (0 px) keeps its long names; a redraw starts from the last wording.
    expect(fitTabs(tabList(document, "sv", "now", "t", vi.fn()), "sv")).toBe("long");
    expect(tabList(document, "de", "now", "t", vi.fn(), "short").querySelector("[data-tab='graph']")?.textContent).toBe("Grafik");
    setTabFit(list, "en", "short");
    expect(names()).toEqual(["Now", "Plan", "Flow", "Chart", "Earned", "Price"]);
  });

  it("moves with the arrow keys (wrapping), Home and End, and shows the tab moved to", () => {
    expect(tabForKey("ArrowRight", "now")).toBe("plan");
    expect(tabForKey("ArrowRight", "plan")).toBe("flow");
    expect(tabForKey("ArrowRight", "price")).toBe("now");
    expect(tabForKey("ArrowLeft", "now")).toBe("price");
    expect(tabForKey("Home", "graph")).toBe("now");
    expect(tabForKey("End", "now")).toBe("price");
    expect(tabForKey("Enter", "now")).toBeNull();
    const onSelect = vi.fn();
    const list = tabList(document, "en", "now", "t", onSelect);
    const first = list.querySelector<HTMLButtonElement>("[data-tab='now']")!;
    const key = new KeyboardEvent("keydown", { key: "End", bubbles: true, cancelable: true });
    first.dispatchEvent(key);
    expect(onSelect).toHaveBeenCalledWith("price", true);
    expect(key.defaultPrevented).toBe(true);
    list.querySelector<HTMLButtonElement>("[data-tab='flow']")!.click();
    expect(onSelect).toHaveBeenLastCalledWith("flow", false);
    // A tap on the tab shown does nothing.
    first.click();
    expect(onSelect).toHaveBeenCalledTimes(2);
  });

  it("remembers the tab per card in this browser, guarded like the chart preferences", () => {
    const store = new Map<string, string>();
    const memory = () => ({ getItem: (key: string) => store.get(key) ?? null, setItem: (key: string, value: string) => void store.set(key, value) });
    expect(readTab("site_a", memory)).toBeNull();
    writeTab("site_a", "price", memory);
    expect(store.get(tabKey("site_a"))).toBe("price");
    expect(readTab("site_a", memory)).toBe("price");
    expect(readTab("site_b", memory)).toBeNull();
    store.set(tabKey("site_a"), "nonsense");
    expect(readTab("site_a", memory)).toBeNull();
    const throwing = () => ({
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("blocked");
      },
    });
    expect(readTab("site_a", throwing)).toBeNull();
    expect(() => writeTab("site_a", "now", throwing)).not.toThrow();
    expect(readTab("site_a", () => null)).toBeNull();
  });
});

describe("the locked tab", () => {
  it("takes `tab` from the YAML, refuses a tab it does not know, and reads `all` as none", () => {
    expect(parseHouseConfig({ type: "custom:spotnav-house-card", site: "s", tab: "graph" })).toEqual({ type: "custom:spotnav-house-card", site: "s", tab: "graph" });
    expect(parseHouseConfig({ type: "custom:spotnav-house-card", site: "s", tab: "all" })).toEqual({ type: "custom:spotnav-house-card", site: "s" });
    expect(() => parseHouseConfig({ type: "x", site: "s", tab: "history" })).toThrow(/tab must be one of now, plan, flow, graph, earn, price/);
    expect(parseHouseConfig({ type: "custom:spotnav-house-card", site: "s", tab: "earn" }).tab).toBe("earn");
  });

  it("offers the choice in the card editor's form", () => {
    const form = houseConfigForm("sv");
    const tab = (form.schema as Array<{ name: string; selector: { select?: { options: Array<{ value: string; label: string }> } } }>).find((field) => field.name === "tab")!;
    expect(tab.selector.select!.options.map((option) => option.label)).toEqual(["(alla)", "Nu", "Plan", "Energiflöde", "Energigraf", "Intäkt", "Pris och batteri"]);
    expect(form.computeLabel({ name: "tab" })).toBe("Visa bara flik");
  });

  it("hides the tab row and leaves the panel without a tab to name it", () => {
    const card = render(house(), { locked: "price", tab: "now" });
    expect(card.querySelector("[role='tablist']")).toBeNull();
    const panel = card.querySelector<HTMLElement>(".spotnav-house-panel")!;
    expect(panel.dataset["tab"]).toBe("price");
    expect(panel.getAttribute("role")).toBeNull();
  });
});

describe("the period picker", () => {
  const day: PeriodChoice = { period: "day", date: null };

  it("steps one period back and forward, never past today, and keeps the moment when the kind changes", () => {
    expect(stepChoice(day, TODAY, -1)).toEqual({ period: "day", date: "2026-11-12" });
    expect(stepChoice({ period: "day", date: "2026-11-12" }, TODAY, 1)).toEqual({ period: "day", date: null });
    expect(stepChoice({ period: "day", date: "2026-11-12" }, TODAY, 5)).toEqual({ period: "day", date: null });
    expect(stepChoice({ period: "month", date: null }, TODAY, -1)).toEqual({ period: "month", date: "2026-10-01" });
    expect(stepChoice({ period: "year", date: null }, TODAY, -1)).toEqual({ period: "year", date: "2025-01-01" });
    expect(stepChoice({ period: "month", date: "2026-01-01" }, TODAY, -1)).toEqual({ period: "month", date: "2025-12-01" });
    expect(kindChoice({ period: "day", date: "2026-10-05" }, "month", TODAY)).toEqual({ period: "month", date: "2026-10-01" });
    expect(kindChoice({ period: "day", date: "2026-11-05" }, "month", TODAY)).toEqual({ period: "month", date: null });
    expect(kindChoice(day, "year", TODAY)).toEqual({ period: "year", date: null });
  });

  it("offers nothing after today: the forward step off, the date input's max, no later month", () => {
    const onChange = vi.fn();
    const today = periodPicker(document, "sv", day, TODAY, onChange);
    expect(today.querySelector<HTMLButtonElement>("[data-step='forward']")!.disabled).toBe(true);
    expect(today.querySelector<HTMLInputElement>("input[data-pick='day']")!.max).toBe(TODAY);
    today.querySelector<HTMLButtonElement>("[data-step='back']")!.click();
    expect(onChange).toHaveBeenLastCalledWith({ period: "day", date: "2026-11-12" });
    const input = today.querySelector<HTMLInputElement>("input[data-pick='day']")!;
    input.value = "2026-11-20";
    input.dispatchEvent(new Event("change"));
    expect(onChange).toHaveBeenCalledTimes(1);
    input.value = "2026-11-02";
    input.dispatchEvent(new Event("change"));
    expect(onChange).toHaveBeenLastCalledWith({ period: "day", date: "2026-11-02" });
    const past = periodPicker(document, "sv", { period: "day", date: "2026-11-02" }, TODAY, onChange);
    expect(past.querySelector<HTMLButtonElement>("[data-step='forward']")!.disabled).toBe(false);
    const month = periodPicker(document, "sv", { period: "month", date: null }, TODAY, onChange);
    const months = Array.from(month.querySelectorAll<HTMLOptionElement>("select[data-pick='month'] option")).map((option) => option.value);
    expect(months[0]).toBe("2026-11-01");
    expect(months.every((value) => value <= TODAY)).toBe(true);
    const kinds = Array.from(month.querySelectorAll<HTMLButtonElement>("button[data-kind]"));
    expect(kinds.map((button) => `${button.textContent}:${button.getAttribute("aria-pressed")}`)).toEqual(["Dag:false", "Månad:true", "År:false"]);
    kinds[2]!.click();
    expect(onChange).toHaveBeenLastCalledWith({ period: "year", date: null });
  });

  it("names the period in the reader's language, today's with how far its figures reach", () => {
    expect(choiceLabel("sv", { period: "day", date: null }, TODAY)).toBe("I dag");
    expect(choiceLabel("sv", { period: "day", date: "2026-11-12" }, TODAY)).toBe("I går");
    expect(choiceLabel("sv", { period: "day", date: "2026-11-11" }, TODAY)).toMatch(/^ons 11 nov/);
    expect(choiceLabel("en", { period: "day", date: "2026-11-11" }, TODAY)).toBe("Wed 11 Nov");
    expect(choiceLabel("sv", { period: "month", date: null }, TODAY)).toBe("nov 2026");
    expect(choiceLabel("sv", { period: "year", date: "2025-01-01" }, TODAY)).toBe("2025");
    const picker = periodPicker(document, "sv", { period: "day", date: null }, TODAY, vi.fn(), "17:00");
    expect(picker.querySelector("[data-pick-label]")?.textContent).toBe("I dag · till 17:00");
    // How far today's figures reach is a part of its own, which the styles drop whole where the row has no room for
    // it (never cut to "…"); the name for a screen reader and the tooltip keep it.
    const label = picker.querySelector<HTMLElement>("[data-pick-label]")!;
    expect(Array.from(label.children).map((part) => part.textContent)).toEqual(["I dag", " · till 17:00"]);
    expect(label.querySelector(".spotnav-house-picker-reach")?.textContent).toBe(" · till 17:00");
    expect(label.title).toBe("I dag · till 17:00");
    expect(label.getAttribute("aria-label")).toMatch(/: I dag · till 17:00$/);
    expect(TAB_STYLES).toMatch(/\.spotnav-house-picker-label:has\(\.spotnav-house-picker-reach\) \{[^}]*flex-wrap: wrap;/);
    // A month's or a year's list lies over the label, see-through, for a tap and the keyboard.
    const month = periodPicker(document, "sv", { period: "month", date: null }, TODAY, vi.fn(), "17:00");
    expect(month.querySelector("[data-pick-label]")?.textContent).toBe("nov 2026");
    expect(month.querySelector("select[data-pick='month']")?.className).toContain("spotnav-house-picker-over");
  });

  it("stops ten years back", () => {
    const old = periodPicker(document, "en", { period: "year", date: "2016-01-01" }, TODAY, vi.fn());
    expect(old.querySelector<HTMLButtonElement>("[data-step='back']")!.disabled).toBe(true);
  });

  it("is shared by the period tabs (Price and battery shows days only) and not shown in Now", () => {
    const choice: PeriodChoice = { period: "month", date: "2026-10-01" };
    for (const tab of ["flow", "graph"] as const) {
      expect(render(house(), { tab, choice }).querySelector("select[data-pick='month']")).not.toBeNull();
    }
    expect(render(house(), { tab: "now", choice }).querySelector("[data-step]")).toBeNull();
  });
});

describe("Now", () => {
  const draw = (liveNow: HouseNow | null, answer = house(), language: "sv" | "en" | "fr" = "sv", width = 340): SVGSVGElement =>
    renderSchematic({ doc: document, language, answer, live: liveNow, width, idPrefix: "t", nowMs: NOW });
  const roles = (svg: SVGSVGElement): string[] => Array.from(svg.querySelectorAll<SVGGElement>(".spotnav-now-node")).map((node) => node.dataset["role"]!);
  const text = (svg: Element, selector: string): string | null | undefined => svg.querySelector(selector)?.textContent;

  it("draws only the nodes the site has, the live kW beside each flowing line, and the house's whole in the middle", () => {
    const svg = draw(live());
    expect(roles(svg)).toEqual(["sun", "grid", "battery", "car"]);
    const labels = Object.fromEntries(Array.from(svg.querySelectorAll<SVGTextElement>(".spotnav-now-kw")).map((label) => [label.dataset["role"], label.textContent]));
    expect(labels).toEqual({ sun: "1,2 kW", grid: "0,4 kW", battery: "1,5 kW" });
    // The car draws nothing: a thin dashed idle line, no chevrons.
    expect(svg.querySelector(".spotnav-now-idle[data-role='car']")).not.toBeNull();
    expect(svg.querySelector(".spotnav-now-chevrons[data-role='car']")).toBeNull();
    expect(svg.querySelector(".spotnav-now-line[data-role='grid']")?.getAttribute("data-tone")).toBe("import");
    // The whole house in the middle (the heat from the last period: estimated).
    expect(text(svg, ".spotnav-now-house-kw")).toBe("≈ 3,1 kW");
    expect(text(svg, "title")).toContain("Köper 0,4 kW från nätet");
  });

  it("lays one or two outer nodes in a row beside the house and three or four at fixed corners", () => {
    // Each outer node as far out as its drawing allows: its reach and 6 px off the edge.
    expect(flowLayout(["grid"], 360)).toMatchObject({ kind: "row", height: 150, spots: { grid: { x: 31, y: 75 }, house: { x: 180, y: 75 } } });
    const two = flowLayout(["car", "grid"], 360);
    expect(two.kind).toBe("row");
    expect(two.spots.grid).toEqual({ x: 31, y: 75 });
    expect(two.spots.car).toEqual({ x: 329, y: 75 });
    const three = flowLayout(["sun", "grid", "car"], 360);
    expect(three).toMatchObject({ kind: "corners", spots: { sun: { x: 31, y: 52 }, grid: { x: 329, y: 52 }, car: { x: 329 } } });
    // The diagonals flat, near 24°: the rise to the house 0.45 of the run.
    const run = three.spots.house!.x - three.spots.sun!.x;
    expect((three.spots.house!.y - three.spots.sun!.y) / run).toBeCloseTo(0.45, 2);
    expect(three.spots.car!.y - three.spots.house!.y).toBeCloseTo(three.spots.house!.y - three.spots.sun!.y);
    // A missing corner stays empty; with the battery the corners make room for its level ring.
    expect(three.spots.battery).toBeUndefined();
    expect(flowLayout(["sun", "grid", "battery", "car"], 360).spots.battery!.x).toBe(37);
    // A house with the grid alone: one row, the grid to the house; drawn with room above and below for the captions.
    const alone = draw(live("house_alone_now.json"), house("house_learning.json"), "en");
    expect(roles(alone)).toEqual(["grid"]);
    expect(alone.dataset["layout"]).toBe("row");
    expect(alone.getAttribute("viewBox")).toBe("0 -20 340 200");
    expect(alone.style.maxWidth).toBe("340px");
    const lines = draw(live()).dataset["layout"];
    expect(lines).toBe("corners");
  });

  it("scales a line's width with the square root of its power, and ends it at each node's outer edge", () => {
    expect(lineWidth(0)).toBe(1.5);
    expect(lineWidth(0.04)).toBe(1.5);
    expect(lineWidth(1)).toBeCloseTo(5.4);
    expect(lineWidth(4)).toBeCloseTo(8.8);
    expect(lineWidth(-4)).toBeCloseTo(8.8);
    const svg = draw(live());
    expect(Number(svg.querySelector(".spotnav-now-line[data-role='battery']")?.getAttribute("stroke-width"))).toBeCloseTo(lineWidth(1.5), 1);
    // Never under the battery's ring or the house's: from 31 px off the battery's centre to 51 px off the house's.
    const ends = lineEnds({ x: 46, y: 248 }, { x: 180, y: 150 }, NODE_OUTER.battery, NODE_OUTER.house);
    expect(Math.hypot(ends.a.x - 46, ends.a.y - 248)).toBeCloseTo(31);
    expect(Math.hypot(ends.b.x - 180, ends.b.y - 150)).toBeCloseTo(51);
    const spots = flowLayout(["sun", "grid", "battery", "car"], 340).spots;
    const d = svg.querySelector(".spotnav-now-line[data-role='battery']")!.getAttribute("d")!;
    const [x0, y0] = d.slice(1).split("L")[0]!.split(" ").map(Number);
    expect(Math.hypot(x0! - spots.battery!.x, y0! - spots.battery!.y)).toBeCloseTo(31, 0);
  });

  it("puts the kW above a horizontal line and on the outer side of a diagonal, half the width and 10 px off", () => {
    const flat = labelPlace({ x: 69, y: 75 }, { x: 129, y: 75 }, 1, 180);
    expect(flat.side).toBe("above");
    expect(flat.y).toBeCloseTo(75 - (lineWidth(1) / 2 + 10) + 4);
    expect(flat.anchor).toBe("middle");
    // The sun's line (top left to the house): its label up and to the left, anchored at its end.
    const sun = labelPlace({ x: 70, y: 70 }, { x: 140, y: 120 }, 1.2, 180);
    expect(sun.side).toBe("outer");
    expect(sun.x).toBeLessThan(105);
    expect(sun.anchor).toBe("end");
    // The car's line (house to bottom right): on its outer side, to the right.
    const car = labelPlace({ x: 220, y: 180 }, { x: 290, y: 230 }, 7.4, 180);
    expect(car.x).toBeGreaterThan(255);
    expect(car.anchor).toBe("start");
  });

  it("anchors a caption near an edge inward and writes two lines at each node", () => {
    expect(captionAnchor(37, 360)).toEqual({ x: 4, anchor: "start" });
    expect(captionAnchor(323, 360)).toEqual({ x: 356, anchor: "end" });
    expect(captionAnchor(180, 360)).toEqual({ x: 180, anchor: "middle" });
    const svg = draw(live());
    expect(text(svg, "[data-k='state-sun']")).toBe("Sol");
    expect(text(svg, "[data-k='today-sun']")).toBe("7,5 kWh i dag");
    expect(text(svg, "[data-k='state-grid']")).toBe("Köper");
    expect(text(svg, "[data-k='today-grid']")).toBe("köpt 76,9 · sålt 0,1 kWh");
    expect(text(svg, "[data-k='state-battery']")).toBe("54 % · täcker huset");
    expect(text(svg, "[data-k='today-battery']")).toBe("in 38,0 · ut 8,6 kWh");
    expect(text(svg, "[data-k='state-car']")).toBe("Ansluten · 73 %");
    expect(text(svg, "[data-k='today-car']")).toBe("laddat 25,5 kWh i dag");
    // The house's day (with its heat, without the car) under its ring, in its colour.
    expect(text(svg, "[data-k='today-house']")).toBe("29,4 kWh i dag");
    expect(svg.querySelector("[data-k='today-house']")?.getAttribute("data-tone")).toBe("house");
    // The sun's captions above its node (top corner), anchored inward from the left edge.
    const sunToday = svg.querySelector("[data-k='today-sun']")!;
    expect(Number(sunToday.getAttribute("y"))).toBeLessThan(52);
    expect(sunToday.getAttribute("text-anchor")).toBe("start");
    expect(svg.querySelector("[data-k='today-grid']")?.getAttribute("text-anchor")).toBe("end");
    // The battery's below its node.
    expect(Number(svg.querySelector("[data-k='today-battery']")!.getAttribute("y"))).toBeGreaterThan(200);
    // Unplugged: no car; charging: its level.
    expect(text(draw({ ...live(), car_connected: false, car_soc_pct: null }), "[data-k='state-car']")).toBe("Ingen bil");
    expect(text(draw(live("villa_car.json")), "[data-k='state-car']")).toBe("Laddar · 73 %");
  });

  it("draws the battery's level as a ring and its icon filled to it", () => {
    const svg = draw(live());
    const around = 2 * Math.PI * 27;
    const [shown] = svg.querySelector("[data-k='soc']")!.getAttribute("stroke-dasharray")!.split(" ").map(Number);
    expect(shown).toBeCloseTo(around * 0.54, 0);
    expect(Number(svg.querySelector("[data-k='battery-level']")!.getAttribute("height"))).toBeCloseTo(13 * 0.54, 1);
  });

  it("runs chevrons from source to target, faster with more power, none on a thin line, still under reduced motion", () => {
    expect(chevronScale(0.1)).toBeNull();
    expect(chevronScale(1)! * 9).toBeLessThanOrEqual(lineWidth(1) * 0.7 + 1e-9);
    expect(chevronScale(30)).toBe(1.25);
    expect(chevronSpeed(6)).toBeGreaterThan(chevronSpeed(1));
    const svg = draw(live("villa_export.json"));
    // An export runs from the house to the grid: the line is drawn from the house's edge.
    const grid = svg.querySelector(".spotnav-now-line[data-role='grid']")!;
    expect(grid.getAttribute("data-tone")).toBe("export");
    const [x0, y0] = grid.getAttribute("d")!.slice(1).split("L")[0]!.split(" ").map(Number);
    const house = flowLayout(["sun", "grid", "battery", "car"], 340).spots.house!;
    expect(Math.hypot(x0! - house.x, y0! - house.y)).toBeCloseTo(51, 0);
    const run = svg.querySelector<SVGGElement>("[data-k='run-grid']")!;
    expect(run.querySelectorAll(".spotnav-now-chevron").length).toBeGreaterThanOrEqual(3);
    expect(run.style.animationDuration).toMatch(/s$/);
    // Every chevron's frame is clipped to its line, in user space.
    expect(svg.querySelector("clipPath")?.getAttribute("clipPathUnits")).toBe("userSpaceOnUse");
    expect(NOW_STYLES).toMatch(/prefers-reduced-motion: reduce\) \{\s*\.spotnav-now-run \{ animation: none; \}/);
    // The chevrons are white and see-through.
    expect(NOW_STYLES).toMatch(/\.spotnav-now-chevron \{[^}]*stroke: #ffffff;[^}]*opacity: 0\.85;/);
  });

  it("gives depth with shadows in user space over the whole drawing, so a horizontal line is never clipped", () => {
    const svg = draw(live("house_alone_now.json"), house("house_learning.json"));
    const filters = Array.from(svg.querySelectorAll("filter"));
    expect(filters).toHaveLength(2);
    for (const filter of filters) {
      expect(filter.getAttribute("filterUnits")).toBe("userSpaceOnUse");
      expect(Number(filter.getAttribute("width"))).toBeGreaterThanOrEqual(340);
    }
    expect(svg.querySelector("radialGradient")).not.toBeNull();
  });

  it("patches a live refresh in place, the chevrons kept running, and draws anew when a line turns", () => {
    const answer = house();
    const host = document.createElement("div");
    const drawn = draw(live(), answer);
    host.append(drawn);
    const run = drawn.querySelector("[data-k='run-grid']");
    const more = { ...live(), grid_kw: 2.4, house_kw: 5.1, rest_kw: 4.0, other_kw: 4.0 };
    expect(patchSchematic(drawn, draw(more, answer))).toBe(true);
    expect(host.firstElementChild).toBe(drawn);
    expect(drawn.querySelector("[data-k='run-grid']")).toBe(run);
    expect(text(drawn, "[data-k='kw-grid']")).toBe("2,4 kW");
    expect(Number(drawn.querySelector("[data-k='line-grid']")!.getAttribute("stroke-width"))).toBeCloseTo(lineWidth(2.4), 1);
    expect(text(drawn, ".spotnav-now-house-kw")).toBe("≈ 5,1 kW");
    // The grid turns to an export: a new drawing.
    const turned = draw({ ...live(), grid_kw: -1.2 }, answer);
    expect(patchSchematic(drawn, turned)).toBe(false);
    expect(host.firstElementChild).toBe(turned);
    // The whole live part: the headline and the legend replaced, the drawing patched.
    const block = renderNow({ doc: document, language: "sv", answer, live: live(), width: 340, idPrefix: "t", nowMs: NOW });
    const svgBefore = block.querySelector("svg");
    expect(patchNow(block, renderNow({ doc: document, language: "sv", answer, live: more, width: 340, idPrefix: "t", nowMs: NOW }))).toBe(true);
    expect(block.querySelector("svg")).toBe(svgBefore);
    expect(block.querySelector("[data-part='heat']")?.textContent).toBe("Värme ≈ 1,1 kW");
  });

  it("says each line's way: an export and a charging battery away from the house, in the export's colour", () => {
    const lines = nowFigures(live("villa_export.json"), house()).lines;
    const by = Object.fromEntries(lines.map((line) => [line.role, line]));
    expect(by["grid"]).toMatchObject({ way: "out", tone: "export", kw: 2.6 });
    expect(by["battery"]).toMatchObject({ way: "out", kw: 1.2 });
    expect(by["sun"]).toMatchObject({ way: "in" });
    expect(by["car"]).toMatchObject({ way: "still" });
    expect(nowFigures(live("villa_car.json"), house()).lines.find((line) => line.role === "car")).toMatchObject({ way: "out", kw: 7.4 });
  });

  it("has the day's figures and the battery's own power without the live flows (an older backend)", () => {
    const answer = house();
    const lines = nowFigures(null, { ...answer, battery: { ...answer.battery!, now: { action: null, power_kw: -0.6 } } }).lines;
    expect(lines.find((line) => line.role === "battery")).toMatchObject({ way: "in", kw: 0.6 });
    expect(lines.find((line) => line.role === "grid")).toMatchObject({ kw: null, way: "still" });
    const card = render(answer, { tab: "now" }, { live: null }, "en");
    expect(card.querySelector("[data-line='battery-sub']")?.textContent).toContain("no live figures yet");
    expect(card.querySelector("[data-k='today-sun']")?.textContent).toBe("7.5 kWh today");
    // No live figures: no sentence and no own share, the price still.
    expect(card.querySelector("[data-part='why']")).toBeNull();
    expect(card.querySelector("[data-part='own']")).toBeNull();
    expect(card.querySelector("[data-part='price']")).not.toBeNull();
  });

  it("names a solar source of the Energy dashboard without its hours, and the fix, while it lacks them", () => {
    const answer = house();
    const gap = { ...answer, sources: { ...answer.sources, production_missing: ["sensor.cloud_pv"] } };
    const noPlan = { ...gap, battery: { ...gap.battery!, status: "no_plan", reason: "no_house_forecast", size_learning: null } };
    // The battery has no plan for it: the plan's line says why, once.
    let card = render(noPlan, { tab: "now" }, {}, "sv");
    expect(card.querySelector("[data-line='production-gap']")?.textContent).toBe(
      "Ingen batteriplan: husets förbrukning går inte att räkna fram, eftersom solkällan sensor.cloud_pv i Energipanelen inte har någon timstatistik. Ta bort den under Inställningar → Kontrollpaneler → Energi, eller rätta den så att den sparar statistik.",
    );
    expect(card.querySelector("[data-line='plan']")).toBeNull();
    // Without a battery: the house's own line.
    card = render({ ...gap, battery: null }, { tab: "now" });
    expect(card.querySelector("[data-line='production-gap']")?.textContent).toBe(
      "The house's use cannot be worked out: the solar source sensor.cloud_pv in the Energy dashboard has no hourly statistics. Remove it under Settings → Dashboards → Energy, or fix it so it records statistics.",
    );
    // Fixed: no line, the plan's sentence back.
    card = render(answer, { tab: "now" });
    expect(card.querySelector("[data-line='production-gap']")).toBeNull();
    expect(card.querySelector("[data-line='plan']")).not.toBeNull();
    // An older backend's answer without the key reads as none.
    const raw = read("house", "villa_battery_sun.json") as { sources: Record<string, unknown> };
    delete raw.sources["production_missing"];
    const decoded = decodeHouse(raw);
    expect(decoded.ok && decoded.value.sources.production_missing).toEqual([]);
  });

  it("says what the battery does and what its plan does next, and who runs it when SpotNav does not", () => {
    const answer = house();
    const runs = planRuns(answer, NOW);
    expect(runs.length).toBeGreaterThan(1);
    const controlled = { ...answer, battery: { ...answer.battery!, control: "on" } };
    expect(planSentence("sv", controlled, NOW)).toBe("Batteriet täcker huset och lagrar solen till 18:00, sedan säljer det till nätet.");
    expect(planSentence("sv", answer, NOW)).toBe("Batteriet styr sig självt (Sigenergy AI) · SpotNav skulle täcka huset och lagra solen till 18:00, sedan sälja till nätet.");
    const free = { ...answer, battery: { ...answer.battery!, management: "free" } };
    expect(planSentence("en", free, NOW)).toMatch(/^Only testing so far · SpotNav would cover the house and store the sun until 18:00/);
    expect(planSentence("sv", { ...answer, battery: { ...answer.battery!, status: "waiting" } }, NOW)).toBe(translate("sv", "house.saving.waiting"));
    expect(planSentence("sv", house("house_learning.json"), NOW)).toBeNull();
    const noPlan = (reason: string | null, size_learning: { runs: number; needed: number } | null = null) =>
      planSentence("sv", { ...answer, battery: { ...answer.battery!, status: "no_plan", reason, size_learning } }, NOW);
    expect(noPlan("no_capacity", { runs: 1, needed: 3 })).toBe(
      "Ingen batteriplan än: SpotNav lär sig batteriets storlek av hur laddnivån rör sig när det laddar och laddar ur (1 av 3 körningar på minst 20 %).",
    );
    expect(noPlan("no_capacity")).toBe(translate("sv", "house.noPlan.no_capacity"));
    expect(noPlan("no_prices")).toBe(translate("sv", "house.noPlan.no_prices"));
    expect(noPlan("invalid_input:slots")).toBe(translate("sv", "house.noPlan.failed"));
    expect(noPlan("something_new")).toBe("Ingen batteriplan just nu.");
    expect(noPlan(null)).toBe("Ingen batteriplan just nu.");
    expect(render(controlled, { tab: "now" }, {}, "sv").querySelector("[data-line='plan']")?.textContent).toMatch(/^Batteriet täcker huset/);
  });
});

describe("Now's headline", () => {
  const figures = (over: Partial<HouseNow>) => nowFigures({ ...live(), ...over }, house());

  it("says what is happening now from the flows", () => {
    // The owner's expensive hour: the battery and the sun cover the house.
    expect(whyKey(figures({ grid_kw: 0, sun_kw: 0.6, battery_kw: -1.5, car_kw: 0, house_kw: 2.1, rest_kw: 1.0, other_kw: 1.0 }), "dear")).toBe("house.nowTab.why.batterySunDear");
    expect(whyKey(figures({ grid_kw: 0, sun_kw: 0, battery_kw: -1.5, car_kw: 0, house_kw: 1.5, rest_kw: 0.4, other_kw: 0.4 }), "dear")).toBe("house.nowTab.why.batteryDear");
    // A cheap night: the battery and the car charge from the grid.
    expect(whyKey(figures({ grid_kw: 16.4, sun_kw: 0, battery_kw: 7.0, car_kw: 7.4, house_kw: 2.0, rest_kw: 0.4, other_kw: 0.4 }), "cheap")).toBe("house.nowTab.why.cheapBatteryCar");
    expect(whyKey(figures({ grid_kw: 9.0, sun_kw: 0, battery_kw: 7.0, car_kw: 0, house_kw: 2.0, rest_kw: 0.4, other_kw: 0.4 }), "cheap")).toBe("house.nowTab.why.cheapBattery");
    expect(whyKey(figures({ grid_kw: 9.4, sun_kw: 0, battery_kw: 0, car_kw: 7.4, house_kw: 2.0, rest_kw: 0.4, other_kw: 0.4 }), "cheap")).toBe("house.nowTab.why.cheapCar");
    // A sunny day: the sun covers the house and charges the battery, the surplus sold.
    expect(whyKey(figures({ grid_kw: -3.1, sun_kw: 7.8, battery_kw: 2.4, car_kw: 0, house_kw: 2.3, rest_kw: 1.4, other_kw: 1.4 }), "cheap")).toBe("house.nowTab.why.sunBatterySold");
    expect(whyKey(figures({ grid_kw: -3.1, sun_kw: 5.4, battery_kw: 0, car_kw: 0, house_kw: 2.3, rest_kw: 1.4, other_kw: 1.4 }), "mid")).toBe("house.nowTab.why.sunSold");
    expect(whyKey(figures({ grid_kw: 0.5, sun_kw: 1.0, battery_kw: 0, car_kw: 0, house_kw: 1.5, rest_kw: 0.4, other_kw: 0.4 }), "mid")).toBe("house.nowTab.why.sunPart");
    // The owner's morning: the sun 1,0 kW and the battery 0,6 kW cover the house, the grid idle.
    expect(whyKey(figures({ grid_kw: 0, sun_kw: 1.0, battery_kw: -0.6, car_kw: 0, house_kw: 1.6, rest_kw: 0.5, other_kw: 0.5 }), "mid")).toBe("house.nowTab.why.sunBatteryAll");
    expect(translate("sv", "house.nowTab.why.sunBatteryAll")).toBe("Solen och batteriet täcker huset.");
    expect(whyKey(figures({ grid_kw: 0.4, sun_kw: 1.0, battery_kw: -0.6, car_kw: 0, house_kw: 2.0, rest_kw: 0.9, other_kw: 0.9 }), "mid")).toBe("house.nowTab.why.sunBatteryPart");
    // The battery alone, and with the grid.
    expect(whyKey(figures({ grid_kw: 0, sun_kw: 0, battery_kw: -1.5, car_kw: 0, house_kw: 1.5, rest_kw: 0.4, other_kw: 0.4 }), "mid")).toBe("house.nowTab.why.battery");
    expect(whyKey(figures({ grid_kw: 0.5, sun_kw: 0, battery_kw: -1.0, car_kw: 0, house_kw: 1.5, rest_kw: 0.4, other_kw: 0.4 }), "mid")).toBe("house.nowTab.why.batteryPart");
    // The sun alone, all of it and part of it with the grid.
    expect(whyKey(figures({ grid_kw: 0, sun_kw: 1.5, battery_kw: 0, car_kw: 0, house_kw: 1.5, rest_kw: 0.4, other_kw: 0.4 }), "mid")).toBe("house.nowTab.why.sunAll");
    // The house takes everything from the grid.
    expect(whyKey(figures({ grid_kw: 2.0, sun_kw: 0, battery_kw: 0, car_kw: 0, house_kw: 2.0, rest_kw: 0.9, other_kw: 0.9 }), "mid")).toBe("house.nowTab.why.gridAll");
    expect(whyKey(nowFigures(null, house()), "mid")).toBeNull();
    expect(translate("sv", "house.nowTab.why.batterySunDear")).toBe("Batteriet och solen täcker huset under den dyra timmen.");
  });

  it("shows the own share (hidden without sun and battery) and the price now in its band's colour, never the house's kW", () => {
    // 0,4 kW bought of 3,1 kW used: 87 % own.
    expect(ownShare(nowFigures(live(), house()))).toBe(87);
    expect(ownShare(figures({ grid_kw: 16.4, sun_kw: 0, battery_kw: 7.0, car_kw: 7.4, house_kw: 2.0, rest_kw: 0.4, other_kw: 0.4 }))).toBe(0);
    const head = render(house(), { tab: "now" }, { live: live() }, "sv").querySelector<HTMLElement>(".spotnav-now-head")!;
    expect(head.querySelector("[data-part='own']")?.textContent).toBe("87 % egen el");
    expect(head.querySelector("[data-part='own']")?.getAttribute("data-tone")).toBe("high");
    const price = priceNow(house(), NOW)!;
    expect(["cheap", "mid", "dear"]).toContain(price.band);
    const pill = head.querySelector<HTMLElement>("[data-part='price']")!;
    expect(pill.dataset["band"]).toBe(price.band);
    expect(pill.textContent).toMatch(/^(Billig|Normal|Dyr) timme · \d+,\d\d kr$/);
    expect(head.textContent).not.toContain("kW");
    // A house with the grid alone: no own share.
    const alone = render(house("house_learning.json"), { tab: "now" }, { live: live("house_alone_now.json") }, "sv");
    expect(alone.querySelector("[data-part='own']")).toBeNull();
  });
});

describe("the period tabs' content", () => {
  it("Energy flow: today's flow from the card's answer; tiles only where no diagram can be drawn, never one of 0 kWh", () => {
    const answer = house();
    const today = render(answer, { tab: "flow" }, {}, "sv");
    expect(today.querySelector("[data-part='energy-flow'] svg")).not.toBeNull();
    // The diagram carries the figures: no tiles under it.
    expect(today.querySelector("[data-tile]")).toBeNull();
    const tiles = Array.from(tilesBlock(document, "sv", answer.energy_flow!)!.querySelectorAll<HTMLElement>("[data-tile]")).map((tile) => `${tile.dataset["tile"]}:${tile.textContent}`);
    expect(tiles).toEqual(["sun:7,5 kWhSol", "house:16,7 kWhHus", "discharged:8,6 kWhUrladdat", "charged:38,0 kWhLaddat", "bought:76,9 kWhKöpt", "sold:0,1 kWhSålt", "heat:12,6 kWhVärme", "car:25,5 kWhBil"]);
    // A morning with nothing yet between two blocks to draw: no diagram, so the tiles carry what there is, and a
    // part with no energy has none.
    const flow = answer.energy_flow!;
    const early = {
      ...answer,
      energy_flow: {
        ...flow,
        nodes: flow.nodes.map((node) => ({ ...node, kwh: node.role === "house" ? 0.3 : node.role === "grid" && node.side === "source" ? 0.3 : node.role === "heat" ? 0.04 : 0 })),
        links: [],
      },
    };
    const waiting = render(early, { tab: "flow" }, {}, "sv");
    expect(waiting.querySelector("[data-part='energy-flow'] svg")).toBeNull();
    expect(Array.from(waiting.querySelectorAll<HTMLElement>("[data-tile]")).map((tile) => `${tile.dataset["tile"]}:${tile.textContent}`)).toEqual(["house:0,3 kWhHus", "bought:0,3 kWhKöpt"]);
    const nothing = { ...early, energy_flow: { ...early.energy_flow, nodes: early.energy_flow.nodes.map((node) => ({ ...node, kwh: 0 })) } };
    expect(render(nothing, { tab: "flow" }, {}, "sv").querySelector("[data-part='tiles']")).toBeNull();
    expect(tilesBlock(document, "sv", nothing.energy_flow)).toBeNull();
    const month = history("villa_month.json");
    const loading = render(answer, { tab: "flow", choice: { period: "month", date: null } }, { history: { kind: "loading" } });
    expect(loading.querySelector("[data-line='loading']")?.getAttribute("aria-busy")).toBe("true");
    const shown = render(answer, { tab: "flow", choice: { period: "month", date: null } }, { history: { kind: "ready", answer: month } });
    expect(shown.querySelector("[data-part='energy-flow'] svg")).not.toBeNull();
    expect(shown.querySelector("[data-tile]")).toBeNull();
    const failed = render(answer, { tab: "flow", choice: { period: "month", date: null } }, { history: { kind: "failed", code: "unknown_command" } });
    expect(failed.querySelector("[data-line='failed']")?.textContent).toBe(translate("en", "hist.unsupported"));
    // A house alone has no sun, battery or heat tile, and none for what it neither sold nor charged.
    const alone = history("house_alone_year.json");
    expect(flowTiles(alone.energy_flow!).map((tile) => tile.key)).toEqual(["house", "bought"]);
  });

  it("Energy flow: no line under the diagram for the inverter, whose use is in the house", () => {
    const month = history("villa_month.json");
    const shown = render(house(), { tab: "flow", choice: { period: "month", date: null } }, { history: { kind: "ready", answer: month } }, "sv");
    expect(shown.querySelector("[data-line='inverter-loss']")).toBeNull();
    expect(shown.textContent).not.toContain("Växelriktaren");
  });

  it("Energy chart: today's hours with the forecast, a month by the day and a year by the month", () => {
    const answer = house();
    expect(render(answer, { tab: "graph" }).querySelector(".spotnav-house-surface svg")).not.toBeNull();
    const month = history("villa_month.json");
    const card = render(answer, { tab: "graph", choice: { period: "month", date: null } }, { history: { kind: "ready", answer: month } });
    const chart = card.querySelector<SVGSVGElement>(".spotnav-house-period-chart")!;
    // A full-width stack a day (the house and the heat here), the sun a stepped line over them, a kWh axis.
    const parts = Array.from(chart.querySelectorAll<SVGRectElement>(".spotnav-house-period-part"));
    expect(new Set(parts.map((part) => part.dataset["series"]))).toEqual(new Set(["house", "heat"]));
    expect(chart.querySelector(".spotnav-house-period-sun")?.getAttribute("d")).toMatch(/^M/);
    expect(Array.from(chart.querySelectorAll("text")).some((text) => text.textContent?.endsWith("kWh"))).toBe(true);
    expect(Array.from(card.querySelectorAll(".spotnav-house-pbars-key li")).map((item) => item.textContent)).toEqual(["House", "Heat", "Sun"]);
    // No battery series, no car without car energy.
    expect(card.textContent).not.toContain("Battery");
    // The keys walk the days, the readout says each.
    document.body.append(card);
    const surface = card.querySelector<HTMLElement>(".spotnav-house-period-surface")!;
    expect(card.querySelector(".spotnav-house-pbars-readout")?.textContent).toBe("Tap a bar for its figures.");
    surface.dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true }));
    expect(card.querySelector(".spotnav-house-pbars-readout")?.textContent).toMatch(/ · House \d/);
    card.remove();
    const year = history("villa_year.json");
    const yearChart = energyChart(document, "en", year, 340, 160, null)!;
    expect(yearChart.querySelectorAll(".spotnav-house-period-chart text").length).toBeGreaterThan(12);
    expect(niceStep(27, 3)).toBe(10);
    expect(niceStep(2.2, 3)).toBe(1);
  });

  it("Price and battery: the day's prices and the battery's plan, no kr bars and no earnings heading (Earnings has them)", () => {
    const answer = house();
    const day = history("villa_day.json");
    // The day's history on the house fixture's day, so its hours meet the chart's.
    const today = { ...day, date: "2026-11-13", buckets: day.buckets.map((bucket) => ({ ...bucket, key: `2026-11-13${bucket.key.slice(10)}` })) };
    const card = render(answer, { tab: "price" }, { history: { kind: "ready", answer: today } }, "sv");
    expect(card.querySelector(".spotnav-house-surface .spotnav-house-price-buy")).not.toBeNull();
    expect(card.querySelector("[data-line='earned']")).toBeNull();
    expect(card.querySelector("[data-line='earned-sub']")?.textContent).toBe("Elkostnad 38 kr");
    expect(card.querySelector(".spotnav-house-earned-strip")).toBeNull();
    expect(card.querySelector(".spotnav-house-earned-box")).toBeNull();
    // A tapped hour still says what the battery earned in it.
    const surface = card.querySelector<HTMLElement>(".spotnav-house-surface")!;
    const readouts: string[] = [];
    for (let step = 0; step < 24; step += 1) {
      surface.dispatchEvent(new KeyboardEvent("keydown", { key: step === 0 ? "Home" : "ArrowRight", bubbles: true }));
      readouts.push(card.querySelector(".spotnav-readout")?.textContent ?? "");
    }
    expect(readouts.some((words) => /batteriet (tjänade|förlorade)|urladdat|laddat/.test(words))).toBe(true);
    // Days only: a month or a year chosen elsewhere is the day inside it, and the picker offers no kinds.
    const year = render(answer, { tab: "price", choice: { period: "year", date: null } }, { history: { kind: "ready", answer: today } }, "sv");
    expect(year.querySelectorAll(".spotnav-house-pbar")).toHaveLength(0);
    expect(year.querySelector("[data-kind]")).toBeNull();
    expect(year.querySelector(".spotnav-house-surface .spotnav-house-price-buy")).not.toBeNull();
    expect(dayOnly({ period: "month", date: "2026-10-01" }, "2026-11-13")).toEqual({ period: "day", date: "2026-10-01" });
    expect(dayOnly({ period: "year", date: null }, "2026-11-13")).toEqual({ period: "day", date: null });
  });

  it("reads a history bucket from a backend before the kr bars and the prices as none", () => {
    const raw = read("house_history", "villa_day.json");
    const buckets = (raw["buckets"] as Array<Record<string, unknown>>).map(({ arbitrage: _value, buy: _buy, sell: _sell, ...rest }) => rest);
    const decoded = decodeHouseHistory({ ...raw, buckets });
    expect(decoded.ok).toBe(true);
    const older = decoded.ok ? decoded.value : null!;
    expect(older.buckets.every((bucket) => bucket.arbitrage === null && bucket.buy === null && bucket.sell === null)).toBe(true);
    expect(decodeHouseHistory({ ...raw, buckets: (raw["buckets"] as object[]).map((bucket) => ({ ...bucket, arbitrage: "1" })) }).ok).toBe(false);
  });
});

describe("the live flows' answer", () => {
  it("decodes the backend's own fixtures and refuses a mistyped or another version", () => {
    expect(live().house_kw).toBe(3.1);
    expect(live("house_alone_now.json").has).toEqual({ sun: false, battery: false, car: false, heat: false, pool: false });
    const raw = read("house_now", "villa_now.json");
    expect(decodeHouseNow({ ...raw, api_version: 2 })).toEqual({ ok: false, failure: "unsupported" });
    expect(decodeHouseNow({ ...raw, grid_kw: "1" })).toEqual({ ok: false, failure: "malformed" });
    const { has: _has, ...missing } = raw;
    expect(decodeHouseNow(missing)).toEqual({ ok: false, failure: "malformed" });
    expect(decodeHouseNow({ ...raw, later: 1 }).ok).toBe(true);
    // From a backend before the house's source: no word of it.
    const { battery_ac_kw: _ac, house_from: _from, ...older } = raw;
    const decoded = decodeHouseNow(older);
    expect(decoded.ok && decoded.value.house_from).toBeNull();
  });

  it("draws a battery read at the battery as read, with the inverter in the house, so the lines add up", () => {
    const dc = live("villa_dc_battery.json");
    expect(dc.battery_kw).toBe(-10);
    expect(dc.house_from).toBe("balance");
    const lines = nowFigures(dc, house()).lines;
    const by = Object.fromEntries(lines.map((line) => [line.role, line]));
    expect(by["battery"]).toMatchObject({ way: "in", kw: 10 });
    expect((by["grid"]!.kw ?? 0) + (by["sun"]!.kw ?? 0) + by["battery"]!.kw!).toBeCloseTo(dc.house_kw!, 5);
  });
});

describe("the live figures add up as written", () => {
  /** Into the house as written, out of it with the house, and the ring's parts against the middle. */
  function sides(liveNow: HouseNow): { into: number; out: number; house: number; parts: number; figures: NowFigures } {
    const figures = nowFigures(liveNow, house());
    const tenths = (kw: number | null) => Math.round((kw ?? 0) * 10);
    const into = figures.lines.filter((line) => line.way === "in").reduce((sum, line) => sum + tenths(line.kw), 0);
    const out = figures.lines.filter((line) => line.way === "out").reduce((sum, line) => sum + tenths(line.kw), 0) + tenths(figures.house.kw);
    const parts = figures.parts.reduce((sum, part) => sum + tenths(part.kw), 0);
    return { into, out, house: tenths(figures.house.kw), parts, figures };
  }

  it("draws the whole house in the middle and its parts as the ring, marking the parts read from the last period", () => {
    const stale = live("villa_stale_parts.json");
    const { into, out, house: middle, parts, figures } = sides(stale);
    expect(into).toBe(out);
    expect(parts).toBe(middle);
    expect(figures.parts).toEqual([
      { role: "heat", kw: 1.8, estimated: true },
      { role: "other", kw: 0.2, estimated: true },
    ]);
    const block = renderNow({ doc: document, language: "sv", answer: house(), live: stale, width: 340, idPrefix: "t", nowMs: NOW });
    expect(block.querySelector("[data-k='kw-sun']")?.textContent).toBe("≈ 0,6 kW");
    expect(block.querySelector("[data-k='kw-battery']")?.textContent).toBe("1,4 kW");
    expect(block.querySelector(".spotnav-now-house-kw")?.textContent).toBe("≈ 2,0 kW");
    expect(Array.from(block.querySelectorAll(".spotnav-now-legend-item")).map((item) => item.textContent)).toEqual(["Värme ≈ 1,8 kW", "Övrigt ≈ 0,2 kW"]);
    expect(Array.from(block.querySelectorAll<SVGElement>(".spotnav-now-ring")).map((ring) => ring.dataset["tone"])).toEqual(["heat", "other"]);
    expect(block.querySelector("title")?.textContent).toContain("Huset nu 2,0 kW (uppskattat)");
  });

  it("puts the pool, the spa and the sauna in the ring beside the heat", () => {
    const pool = live("villa_pool.json");
    const { into, out, house: middle, parts, figures } = sides(pool);
    expect(into).toBe(out);
    expect(parts).toBe(middle);
    expect(figures.parts.map((part) => [part.role, part.kw, part.estimated])).toEqual([
      ["heat", 0.9, false],
      ["pool", 0.9, true],
      ["other", 0.5, true],
    ]);
    const block = renderNow({ doc: document, language: "en", answer: house(), live: pool, width: 340, idPrefix: "t", nowMs: NOW });
    expect(block.querySelector("[data-part='pool']")?.textContent).toBe("Pool, spa, sauna ≈ 0.9 kW");
    expect(block.querySelector("[data-part='why']")?.textContent).toBe("The sun covers the house and charges the battery. The surplus is sold.");
  });

  it("balances a heat cut to the house and a lagging car", () => {
    for (const name of ["villa_heat_over.json", "villa_car_lags.json", "villa_now.json", "villa_export.json", "villa_car.json", "villa_dc_battery.json", "villa_pool.json"]) {
      const { into, out, house: middle, parts } = sides(live(name));
      expect(into, name).toBe(out);
      expect(parts, name).toBe(middle);
    }
    const over = sides(live("villa_heat_over.json"));
    expect(over.figures.parts.find((part) => part.role === "heat")).toMatchObject({ kw: 1.3, estimated: true });
    const lags = live("villa_car_lags.json");
    expect(sides({ ...lags, car_connected: null }).figures.lines.find((line) => line.role === "car")).toMatchObject({ kw: 0.5, way: "out", estimated: true });
  });

  it("rounds each side and the ring to the same tenths by the largest remainder", () => {
    expect(largestRemainder([0.66, 0.66, 0.68], 20)).toEqual([7, 6, 7]);
    expect(largestRemainder([1.04, 1.04, 1.04], 31)).toEqual([11, 10, 10]);
    expect(largestRemainder([0.26, 0.26], 4)).toEqual([2, 2]);
    const thirds: HouseNow = { ...live(), grid_kw: 0.33, sun_kw: 0.33, battery_kw: -0.34, car_kw: 0, heat_kw: 0.55, house_kw: 1.0, rest_kw: 0.45, other_kw: 0.45, estimated: [] };
    const { into, out, parts, figures } = sides(thirds);
    expect(into).toBe(10);
    expect(out).toBe(10);
    expect(parts).toBe(10);
    expect(figures.lines.filter((line) => line.way === "in").map((line) => line.kw).sort()).toEqual([0.3, 0.3, 0.4]);
    expect(figures.parts.map((part) => part.kw)).toEqual([0.6, 0.4]);
    // A large figure keeps its decimal, so it adds up with the small ones.
    const big = renderNow({ doc: document, language: "en", answer: house(), live: { ...live(), grid_kw: 12.34, sun_kw: 0, battery_kw: 0, car_kw: 0, heat_kw: 1, house_kw: 12.34, rest_kw: 11.34, other_kw: 11.34, estimated: [] }, width: 340, idPrefix: "t", nowMs: NOW });
    expect(big.querySelector("[data-k='kw-grid']")?.textContent).toBe("12.3 kW");
    expect(big.querySelector(".spotnav-now-house-kw")?.textContent).toBe("12.3 kW");
  });

  it("reads an older backend's answer without the rest or the pool: the house less the heat, nothing marked", () => {
    const { rest_kw: _rest, estimated: _estimated, pool_kw: _pool, other_kw: _other, ...raw } = read("house_now", "villa_now.json") as Record<string, unknown>;
    const decoded = decodeHouseNow({ ...raw, has: { sun: true, battery: true, car: true, heat: true } });
    expect(decoded.ok && decoded.value.rest_kw).toBeCloseTo(2.0, 5);
    expect(decoded.ok && decoded.value.other_kw).toBeCloseTo(2.0, 5);
    expect(decoded.ok && decoded.value.has.pool).toBe(false);
    expect(decoded.ok && decoded.value.estimated).toEqual([]);
    expect(decodeHouseNow({ ...raw, estimated: "sun" }).ok).toBe(false);
    expect(decodeHouseNow({ ...raw, pool_kw: "1" }).ok).toBe(false);
  });
});

describe("the card element's tabs", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    document.body.innerHTML = "";
    localStorage.clear();
    if (customElements.get(HOUSE_CARD_ELEMENT) === undefined) {
      customElements.define(HOUSE_CARD_ELEMENT, SpotnavHouseCard);
    }
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  async function mount(config: Record<string, unknown>, hass: FakeHass): Promise<SpotnavHouseCard> {
    const element = document.createElement(HOUSE_CARD_ELEMENT) as SpotnavHouseCard;
    element.setConfig({ type: "custom:spotnav-house-card", site: "site_villa", ...config });
    element.hass = hass.snapshot("s", "en");
    document.body.append(element);
    await vi.advanceTimersByTimeAsync(0);
    hass.resolveNext(read("house", "villa_battery_sun.json"));
    await vi.advanceTimersByTimeAsync(0);
    return element;
  }

  it("polls the live flows every 30 s while Now is shown, and stops on another tab", async () => {
    const hass = new FakeHass();
    hass.liveHandler = async () => read("house_now", "villa_now.json");
    const element = await mount({}, hass);
    const root = element.shadowRoot!;
    expect(hass.liveMessages).toHaveLength(1);
    expect(root.querySelector(".spotnav-now-house-kw")?.textContent).toBe("≈ 3.1 kW");
    await vi.advanceTimersByTimeAsync(LIVE_REFRESH_MS);
    expect(hass.liveMessages).toHaveLength(2);
    root.querySelector<HTMLButtonElement>("[role='tab'][data-tab='graph']")!.click();
    await vi.advanceTimersByTimeAsync(LIVE_REFRESH_MS * 3);
    expect(hass.liveMessages).toHaveLength(2);
    element.remove();
  });

  it("draws Now at the width its own box has, not the card's less a fixed padding", async () => {
    const hass = new FakeHass();
    hass.liveHandler = async () => read("house_now", "villa_now.json");
    const measure = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      return { width: this.classList.contains("spotnav-now-flow") ? 408.6 : 0, height: 0, x: 0, y: 0, top: 0, left: 0, right: 0, bottom: 0, toJSON: () => ({}) } as DOMRect;
    });
    const element = await mount({}, hass);
    await vi.advanceTimersByTimeAsync(0);
    const drawing = element.shadowRoot!.querySelector<SVGSVGElement>(".spotnav-now-schematic")!;
    expect(drawing.getAttribute("viewBox")!.split(" ")[2]).toBe("408");
    // A live refresh keeps that width.
    await vi.advanceTimersByTimeAsync(LIVE_REFRESH_MS);
    expect(element.shadowRoot!.querySelector(".spotnav-now-schematic")!.getAttribute("viewBox")!.split(" ")[2]).toBe("408");
    measure.mockRestore();
    element.remove();
  });

  it("stops asking a backend without the live flows", async () => {
    const hass = new FakeHass();
    hass.liveHandler = async () => {
      throw Object.assign(new Error("unknown"), { code: "unknown_command" });
    };
    const element = await mount({}, hass);
    await vi.advanceTimersByTimeAsync(LIVE_REFRESH_MS * 3);
    expect(hass.liveMessages).toHaveLength(1);
    expect(element.shadowRoot!.querySelector("[data-line='battery-sub']")?.textContent).toContain("no live figures yet");
    element.remove();
  });

  it("remembers the tab chosen per card, focuses a tab moved to by key, and reads the period it needs", async () => {
    const store = new Map<string, string>();
    vi.stubGlobal("localStorage", { getItem: (key: string) => store.get(key) ?? null, setItem: (key: string, value: string) => void store.set(key, value) });
    const hass = new FakeHass();
    const element = await mount({}, hass);
    const root = element.shadowRoot!;
    root.querySelector<HTMLButtonElement>("[role='tab'][data-tab='plan']")!.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    expect(root.activeElement?.getAttribute("data-tab")).toBe("flow");
    expect(store.get("spotnav-house-card.tab.site_villa")).toBe("flow");
    // Today's flow is the card's own answer: nothing more is read.
    expect(hass.messages).toHaveLength(1);
    root.querySelector<HTMLButtonElement>("button[data-kind='month']")!.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(hass.messages[1]).toEqual({ type: "spotnav/get_house_history", api_version: 1, site_id: "site_villa", period: "month" });
    hass.resolveNext(read("house_history", "villa_month.json"));
    await vi.advanceTimersByTimeAsync(0);
    expect(root.querySelector("[data-part='energy-flow'] svg")).not.toBeNull();
    // The period stays chosen across the tabs, read once.
    root.querySelector<HTMLButtonElement>("[role='tab'][data-tab='graph']")!.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(hass.messages).toHaveLength(2);
    expect(root.querySelector(".spotnav-house-period-chart")).not.toBeNull();
    // A past day's hours in Energy chart: the day's own answer by its date.
    root.querySelector<HTMLButtonElement>("button[data-kind='day']")!.click();
    root.querySelector<HTMLButtonElement>("[data-step='back']")!.click();
    await vi.advanceTimersByTimeAsync(0);
    expect(hass.messages.at(-1)).toEqual({ type: "spotnav/get_house", api_version: 1, site_id: "site_villa", date: "2026-11-12" });
    element.remove();
    // A new card for the same site opens on the tab left.
    const again = await mount({}, new FakeHass());
    expect(again.shadowRoot!.querySelector("[role='tab'][aria-selected='true']")?.getAttribute("data-tab")).toBe("graph");
    again.remove();
  });

  it("keeps the deep analysis in the details dialog, for the period chosen: no block of the last days, how it is counted last", async () => {
    const hass = new FakeHass();
    const element = await mount({}, hass);
    const root = element.shadowRoot!;
    root.querySelector<HTMLButtonElement>("button[data-history='open']")!.click();
    await vi.advanceTimersByTimeAsync(0);
    hass.resolveNext(read("house_history", "villa_month.json"));
    await vi.advanceTimersByTimeAsync(0);
    const dialog = root.querySelector<HTMLElement>("[role='dialog']")!;
    expect(dialog.querySelector("[data-detailed]")).toBeNull();
    expect(dialog.querySelector("[data-part='recent']")).toBeNull();
    expect(dialog.querySelector("[data-line='review']")).toBeNull();
    const parts = Array.from(dialog.querySelectorAll<HTMLElement>("[data-part]")).map((item) => item.dataset["part"]);
    expect(parts.at(-1)).toBe("how");
    const how = dialog.querySelector<HTMLElement>("[data-part='how']")!;
    expect(how.querySelector("h4")?.textContent).toBe(translate("en", "hist.house.how"));
    // The card's own answer gives the sources and what was assumed.
    expect(how.querySelectorAll(".spotnav-house-facts li").length).toBeGreaterThan(3);
    element.remove();
  });

  it("shows only the locked tab, without the row, and neither reads nor writes the remembered one", async () => {
    const store = new Map<string, string>([["spotnav-house-card.tab.site_villa", "now"]]);
    const setItem = vi.fn((key: string, value: string) => void store.set(key, value));
    vi.stubGlobal("localStorage", { getItem: (key: string) => store.get(key) ?? null, setItem });
    const hass = new FakeHass();
    const element = await mount({ tab: "flow" }, hass);
    const root = element.shadowRoot!;
    expect(root.querySelector("[role='tablist']")).toBeNull();
    expect(root.querySelector(".spotnav-house-panel")?.getAttribute("data-tab")).toBe("flow");
    expect(root.querySelector("[data-part='energy-flow'] svg")).not.toBeNull();
    expect(hass.liveMessages).toHaveLength(0);
    expect(setItem).not.toHaveBeenCalled();
    element.remove();
  });
});
