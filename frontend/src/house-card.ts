// The house card (`custom:spotnav-house-card`, SpotNav 3.0 preview): a second element in the same bundle, so nothing
// extra is installed. It reads one read-only answer (`spotnav/get_house`) for a site, named by the site's id or a
// charger's in it, every `HOUSE_REFRESH_MS` (the forecasts change once an hour), and shows it (`house-view.ts`).
// An administrator's gear opens the shared settings popover (`settings-popover.ts`): the house card is where a home
// without a charger starts. The charging card stays about the car. Under the day's money the card has five tabs
// (`house-tabs.ts`): Now (the live flows, `spotnav/get_house_now`, read every `LIVE_REFRESH_MS` while it is shown),
// Energy flow, Energy chart, Earnings (`house-earnings.ts`) and Price and battery (one period picker for the four: a day, month or year, read with
// `spotnav/get_house_history` and, for a past day's hours, `spotnav/get_house` with its date). The tab is remembered
// per card in this browser. The "i" beside the gear opens the details (`history-dialog.ts`, `house-history.ts`)
// with the deep analysis. House in an energy flow opens what the house used (`house-loads.ts`). In a box of fixed
// height (a wall screen) the shown tab's picture takes the box's spare height.
//
// YAML: `type: custom:spotnav-house-card` with `site: <site entry id>` or `charger: <charger entry id>`, and
// optionally `tab: now | plan | flow | graph | earn | price` to show only that tab (no tab row).

import { followTheme } from "./energy-palette";
import {
  deadlineAction,
  getHouse,
  getHouseNow,
  getPeriodHistory,
  getPlan,
  releaseImportTarget,
  SpotnavApiError,
  laterDeparture,
  takeWhatFits,
  UNSUPPORTED_API_VERSION,
} from "./api";
import type { DoesNotFitChoiceCode } from "./does-not-fit";
import { entityWordsOf } from "./entity-words";
import { LOADS_STYLES, LoadsPopover, type LoadsKind, type LoadsRequest } from "./house-loads";
import { decodeHouse, type EnergyFlow, type HouseAnswer } from "./house-model";
import { decodeHouseNow, NOW_STYLES, patchNow, renderNow, type HouseNow } from "./house-now";
import { PERIOD_VIEW_STYLES } from "./house-period-view";
import { decodePlan, PLAN_STYLES, planStepDate, type PlanAnswer } from "./house-plan";
import { NOT_READY_STYLES, openedForNotReady, type NotReadyPress } from "./not-ready-sheet";
import { dayOnly, fitTabs, HOUSE_TABS, houseTabs, isHouseTab, readTab, shownHouseTab, TAB_STYLES, writeTab, type HouseTab, type PeriodChoice } from "./house-tabs";
import { HEAT_STYLES } from "./heat-styles";
import { HistoryDialog } from "./history-dialog";
import { decodeHouseHistory, houseHistoryBody, type HouseHistory } from "./house-history";
import { EARN_STYLES, readEarnHidden, writeEarnHidden } from "./house-earnings";
import type { HistoryPeriod } from "./period-history";
import { HOUSE_STYLES } from "./house-styles";
import { PERIOD_STYLES } from "./period-history";
import { readHiddenSeries, writeHiddenSeries } from "./house-series";
import { houseBody, houseSources, localDate, type HouseState, type HouseTabsData, type HouseUi, type Loadable } from "./house-view";
import { element as periodElement } from "./dom";
import { isLanguagePending, loadLanguage, resolveLanguage, translate, type Language } from "./i18n";
import { SettingsPopover, stubTarget } from "./settings-popover";
import type { HomeAssistantLike } from "./types";
import { VISUAL_CLASSES, VISUAL_STYLES } from "./visual-styles";
import { YEAR_REVIEW_STYLES, YearReviewHost } from "./year-review-banner";

export const HOUSE_CARD_TYPE = "spotnav-house-card";
export const HOUSE_CARD_ELEMENT = "spotnav-house-card";
export const HOUSE_REFRESH_MS = 300_000;
/** The Now tab's live flows are read this often while it is shown (the charging card's own refresh). */
export const LIVE_REFRESH_MS = 30_000;
/** The least the shown tab's picture is drawn in a box of fixed height. */
export const FILL_MIN_PX = 150;
/** Periods kept read while the card lives (the oldest go first). */
const PERIODS_KEPT = 12;
/** The chart's width before the card has been measured (and in a DOM that lays nothing out). */
export const HOUSE_FALLBACK_WIDTH = 340;
/** The card's side padding (`.spotnav-card`), taken off the measured width for the chart. */
const CARD_PADDING_PX = 28;
const STUB_TIMEOUT_MS = 3000;

export interface HouseCardConfig {
  type: string;
  site?: string;
  charger?: string;
  /** Show only this tab, without the tab row (a wall screen). */
  tab?: HouseTab;
}

/** The YAML, checked: `site` or `charger` as a non-empty string (the site wins when both are given). */
export function parseHouseConfig(raw: unknown): HouseCardConfig {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    throw new Error("Invalid configuration");
  }
  const source = raw as Record<string, unknown>;
  const config: HouseCardConfig = { type: typeof source.type === "string" ? source.type : `custom:${HOUSE_CARD_TYPE}` };
  for (const key of ["site", "charger"] as const) {
    const value = source[key];
    if (value === undefined || value === null || value === "") {
      continue;
    }
    if (typeof value !== "string") {
      throw new Error(`${key} must be text`);
    }
    config[key] = value;
  }
  const tab = source.tab;
  if (tab !== undefined && tab !== null && tab !== "" && tab !== "all") {
    if (!isHouseTab(tab)) {
      throw new Error(`tab must be one of ${HOUSE_TABS.join(", ")}`);
    }
    config.tab = tab;
  }
  return config;
}

/** The card editor's form (Home Assistant's own, from a schema): the site, and the one tab to show. */
export function houseConfigForm(language: Language): { schema: unknown[]; computeLabel: (field: { name: string }) => string } {
  const options = [{ value: "all", label: translate(language, "house.editor.tabAll") }, ...HOUSE_TABS.map((tab) => ({ value: tab, label: translate(language, `house.tab.${tab}`) }))];
  return {
    schema: [
      { name: "site", selector: { config_entry: { integration: "spotnav" } } },
      { name: "tab", selector: { select: { mode: "dropdown", options } } },
    ],
    computeLabel: (field) => translate(language, field.name === "tab" ? "house.editor.tab" : "house.editor.site"),
  };
}

/** Whether the flow shows the car or the heat on its own (the pie says they are not in it). */
function apart(flow: EnergyFlow | null): { car: boolean; heat: boolean } {
  const nodes = flow?.nodes ?? [];
  return { car: nodes.some((node) => node.role === "car"), heat: nodes.some((node) => node.role === "heat") };
}

let instances = 0;

/** The selector that finds an element of the card again after a redraw (focus kept over it), or `null`. */
function focusSelector(element: Element | null): string | null {
  if (!(element instanceof HTMLElement)) {
    return null;
  }
  for (const key of ["tab", "step", "pick", "pickLabel", "kind", "bar", "legend", "view", "action"] as const) {
    const value = element.dataset[key];
    if (value !== undefined) {
      const attribute = key.replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`);
      return `[data-${attribute}="${value}"]`;
    }
  }
  return null;
}

/** The pictures a box of fixed height may grow, the first in the panel being the one that does. */
const FILL_TARGETS = ".spotnav-now-schematic, .spotnav-house-flow-chart, .spotnav-house-surface, .spotnav-house-pbars-plot";

export class SpotnavHouseCard extends HTMLElement {
  private readonly root: ShadowRoot;
  private hassObject: HomeAssistantLike | null = null;
  private config: HouseCardConfig | null = null;
  private state: HouseState = { kind: "unconfigured" };
  private ui: HouseUi = { selected: null, view: "energy", hidden: readHiddenSeries(), tab: "now", locked: null, choice: { period: "day", date: null }, bar: null, fill: null };
  private language: Language | null = null;
  private wantedLanguage: Language | null = null;
  private timer: number | null = null;
  private liveTimer: number | null = null;
  /** Count the reads of the answer and of the live flows; only the newest one's result is used. */
  private refreshSeq = 0;
  private liveSeq = 0;
  private live: HouseNow | null = null;
  /** The backend has no live flows (older than the tabs): Now shows the day's figures only, and nothing is polled. */
  private liveUnsupported = false;
  private readonly periods = new Map<string, Loadable<HouseHistory>>();
  private readonly days = new Map<string, Loadable<HouseAnswer>>();
  /** The Plan tab's answer, read while that tab is shown (again with each refresh); `null` before the first read. */
  private plan: Loadable<PlanAnswer> | null = null;
  private planSeq = 0;
  /** The Plan tab's day: 0 the live plan, 1 today, a day back per step on. */
  private planStep = 0;
  /** The pointer is over the card: a refresh waits for it to leave, so a hover's readout is not swept away. */
  private hovering = false;
  private pendingRender = false;
  private connected = false;
  private generation = 0;
  private width = HOUSE_FALLBACK_WIDTH;
  /** The Now tab's own box width, measured after it is drawn (`fitNow`), so its drawing spans it. */
  private nowWidth: number | null = null;
  private boxHeight = 0;
  private observer: ResizeObserver | null = null;
  private readonly idPrefix: string;
  private readonly styleNode: HTMLStyleElement;
  private readonly mount: HTMLDivElement;
  /** Where the shared settings popover's dialog lives, apart from what each render replaces. */
  private readonly layer: HTMLDivElement;
  private settingsPopover: SettingsPopover | null = null;
  private historyDialog: HistoryDialog<HouseHistory> | null = null;
  private loadsPopover: LoadsPopover | null = null;
  private pillProbe: SVGTextElement | null = null;
  private readonly pillWidths = new Map<string, number>();
  /** The year's review: its band at the top of the card and its row under Settings → Support. */
  readonly yearReview: YearReviewHost;

  constructor() {
    super();
    this.root = this.attachShadow({ mode: "open" });
    instances += 1;
    this.idPrefix = `spotnav-house-${instances}`;
    const doc = this.ownerDocument;
    this.styleNode = doc.createElement("style");
    this.styleNode.textContent = VISUAL_STYLES + HOUSE_STYLES + HEAT_STYLES + PERIOD_STYLES + LOADS_STYLES + TAB_STYLES + NOW_STYLES + PERIOD_VIEW_STYLES + EARN_STYLES + PLAN_STYLES + NOT_READY_STYLES + YEAR_REVIEW_STYLES;
    this.mount = doc.createElement("div");
    this.mount.className = VISUAL_CLASSES.shell;
    this.layer = doc.createElement("div");
    this.layer.className = VISUAL_CLASSES.shell;
    this.root.append(this.styleNode, this.mount, this.layer);
    this.yearReview = new YearReviewHost({
      doc,
      owner: this.layer,
      background: () => this.mount,
      idPrefix: this.idPrefix,
      hass: () => this.hassObject,
      target: () => this.target(),
      language: () => this.language ?? resolveLanguage(null),
      // The house card's Settings is an administrator's: the thanks page says the story stays there only to them.
      supportReachable: () => this.hassObject?.user?.is_admin === true,
      onChange: () => this.render(),
    });
    this.mount.addEventListener("pointerenter", (event) => {
      this.hovering = (event as PointerEvent).pointerType === "mouse";
    });
    this.mount.addEventListener("pointerleave", () => {
      this.hovering = false;
      if (this.pendingRender) {
        this.render();
      }
    });
  }

  private ensurePopover(): SettingsPopover {
    if (this.settingsPopover === null) {
      this.settingsPopover = new SettingsPopover({
        doc: this.ownerDocument,
        owner: this.layer,
        background: () => this.mount,
        idPrefix: this.idPrefix,
        hass: () => this.hassObject,
        target: () => this.target(),
        language: () => this.language ?? resolveLanguage(null),
        onChanged: () => void this.refresh(),
        yearReviewRow: () => this.yearReview.row(),
      });
    }
    return this.settingsPopover;
  }

  private ensureHistory(): HistoryDialog<HouseHistory> {
    if (this.historyDialog === null) {
      this.historyDialog = new HistoryDialog<HouseHistory>({
        kind: "house",
        doc: this.ownerDocument,
        owner: this.layer,
        background: () => this.mount,
        idPrefix: this.idPrefix,
        hass: () => this.hassObject,
        target: () => this.target(),
        language: () => this.language ?? resolveLanguage(null),
        width: () => this.width,
        decode: decodeHouseHistory,
        // The card's own answer says since when the car is counted and where the figures come from.
        body: (input) => {
          const answer = this.state.kind === "ready" ? this.state.answer : null;
          return houseHistoryBody({
            ...input,
            carSince: answer?.saving?.car_since ?? null,
            batteryBrand: answer?.battery?.brand ?? null,
            sources: answer === null ? null : houseSources(input.doc, input.language, answer, entityWordsOf(this.hassObject)),
          });
        },
      });
    }
    return this.historyDialog;
  }

  private ensureLoads(): LoadsPopover {
    if (this.loadsPopover === null) {
      this.loadsPopover = new LoadsPopover({
        doc: this.ownerDocument,
        owner: this.layer,
        background: () => this.mount,
        idPrefix: this.idPrefix,
        hass: () => this.hassObject,
        target: () => this.target(),
        language: () => this.language ?? resolveLanguage(null),
      });
    }
    return this.loadsPopover;
  }

  /** What the house (or the heat) used over a period the card shows (today's day without one; any user who sees the
   * card). */
  showLoads(opener: HTMLElement | null = null, kind: LoadsKind = "house", period: { period: HistoryPeriod; date: string; running: boolean } | null = null): void {
    if (this.target() === null || this.state.kind !== "ready") {
      return;
    }
    const answer = this.state.answer;
    if (period !== null) {
      const shown = this.periods.get(this.periodKey(this.ui.choice ?? { period: "day", date: null }));
      const flow = shown?.kind === "ready" ? shown.answer.energy_flow : answer.energy_flow;
      this.ensureLoads().open({ kind, period: period.period, date: period.date, running: period.running, ...apart(flow) }, opener);
      return;
    }
    const past = answer.day !== null && !answer.day.today;
    const request: LoadsRequest = { kind, period: "day", date: past ? answer.day!.date : null, running: !past, ...apart(answer.energy_flow) };
    this.ensureLoads().open(request, opener);
  }

  /** The history dialog: a day, month or year of the house (any user who sees the card). */
  showHistory(opener: HTMLElement | null = null, period: { period: HistoryPeriod; date: string | null } | null = null): void {
    if (this.target() === null) {
      return;
    }
    this.ensureHistory().open(opener, period);
  }

  /** The shared settings popover, opened at its top (the house's own section is the site). */
  showSettings(): void {
    if (this.hassObject?.user?.is_admin !== true || this.target() === null) {
      return;
    }
    void this.ensurePopover().open("house");
  }

  setConfig(config: unknown): void {
    this.config = parseHouseConfig(config);
    this.generation += 1;
    const locked = this.config.tab ?? null;
    // A tap on the phones' "not ready in time" notice opens the Plan tab, where its choice sheet is.
    const tab = locked ?? (openedForNotReady() ? "plan" : null) ?? readTab(this.targetKey()) ?? "now";
    this.ui = {
      selected: null,
      view: "energy",
      hidden: this.ui.hidden ?? readHiddenSeries(),
      earnHidden: locked === null || locked === "earn" ? readEarnHidden(this.targetKey()) : [],
      tab,
      locked,
      choice: { period: "day", date: null },
      bar: null,
      fill: null,
    };
    this.periods.clear();
    this.days.clear();
    this.plan = null;
    this.planStep = 0;
    this.live = null;
    this.liveUnsupported = false;
    this.stopLive();
    this.yearReview.reset();
    this.state = this.target() === null ? { kind: "unconfigured" } : { kind: "loading" };
    this.render();
    this.start();
  }

  set hass(hass: HomeAssistantLike) {
    const first = this.hassObject === null;
    this.hassObject = hass;
    followTheme(this, hass);
    this.followLanguage(resolveLanguage(hass.locale?.language ?? hass.language));
    if (first) {
      this.start();
    }
  }

  get hass(): HomeAssistantLike | null {
    return this.hassObject;
  }

  connectedCallback(): void {
    this.connected = true;
    if (typeof ResizeObserver !== "undefined" && this.observer === null) {
      this.observer = new ResizeObserver(() => this.measure());
      this.observer.observe(this);
    }
    this.measure();
    this.start();
  }

  disconnectedCallback(): void {
    this.connected = false;
    this.generation += 1;
    this.observer?.disconnect();
    this.observer = null;
    if (this.timer !== null) {
      window.clearInterval(this.timer);
      this.timer = null;
    }
    this.stopLive();
    this.settingsPopover?.destroy();
    this.settingsPopover = null;
    this.historyDialog?.destroy();
    this.historyDialog = null;
    this.loadsPopover?.destroy();
    this.loadsPopover = null;
    this.yearReview.destroy();
  }

  getCardSize(): number {
    return 5;
  }

  getGridOptions(): { rows: "auto"; columns: "full" } {
    return { rows: "auto", columns: "full" };
  }

  /** The card editor: Home Assistant's own form from a schema, the site and the one tab to show. */
  static getConfigForm(): ReturnType<typeof houseConfigForm> {
    const language = resolveLanguage(typeof document === "undefined" ? null : document.documentElement.lang || null);
    return houseConfigForm(language);
  }

  /** The card picker's preview: the first charger's site, else the first site (a home without a charger), else an
   *  unconfigured card. */
  static async getStubConfig(hass?: HomeAssistantLike): Promise<HouseCardConfig> {
    const stub: HouseCardConfig = { type: `custom:${HOUSE_CARD_TYPE}` };
    return { ...stub, ...(hass === undefined ? {} : await stubTarget(hass, STUB_TIMEOUT_MS)) };
  }

  private target(): { site: string } | { charger: string } | null {
    const config = this.config;
    if (config?.site !== undefined) {
      return { site: config.site };
    }
    return config?.charger !== undefined ? { charger: config.charger } : null;
  }

  /** The card's own name for remembering its tab: the site or charger it shows. */
  private targetKey(): string {
    return this.config?.site ?? this.config?.charger ?? "";
  }

  private followLanguage(next: Language): void {
    if (this.wantedLanguage === next) {
      return;
    }
    this.wantedLanguage = next;
    if (!isLanguagePending(next)) {
      this.language = next;
      this.render();
      this.historyDialog?.repaint();
      this.loadsPopover?.repaint();
      return;
    }
    void loadLanguage(next).then(() => {
      if (this.wantedLanguage === next) {
        this.language = next;
        this.render();
        this.historyDialog?.repaint();
        this.loadsPopover?.repaint();
      }
    });
  }

  private measure(): void {
    const measured = this.getBoundingClientRect().width - CARD_PADDING_PX;
    const width = measured > 0 ? measured : HOUSE_FALLBACK_WIDTH;
    const box = this.offsetHeight;
    if (Math.abs(width - this.width) >= 4) {
      this.width = width;
      this.render();
      this.historyDialog?.repaint();
    } else if (Math.abs(box - this.boxHeight) >= 2) {
      this.render();
    }
  }

  private start(): void {
    if (!this.connected || this.hassObject === null || this.target() === null) {
      return;
    }
    if (this.timer === null) {
      this.timer = window.setInterval(() => void this.refresh(), HOUSE_REFRESH_MS);
    }
    void this.refresh();
    void this.yearReview.load();
  }

  /** Read the answer once; an older read that comes back after a newer config is dropped. */
  async refresh(): Promise<void> {
    const hass = this.hassObject;
    const target = this.target();
    if (hass === null || target === null) {
      return;
    }
    const generation = this.generation;
    const seq = ++this.refreshSeq;
    let next: HouseState;
    try {
      const decoded = decodeHouse(await getHouse(hass, target));
      next = decoded.ok
        ? { kind: "ready", answer: decoded.value }
        : { kind: "failed", sentenceKey: decoded.failure === "unsupported" ? "house.unsupported" : "house.failed", code: null };
    } catch (error) {
      const code = error instanceof SpotnavApiError ? error.code : null;
      const unsupported = code === UNSUPPORTED_API_VERSION || code === "unknown_command";
      next = { kind: "failed", sentenceKey: unsupported ? "house.unsupported" : "house.failed", code };
    }
    if (generation !== this.generation || seq !== this.refreshSeq) {
      return;
    }
    // A failed read keeps what was shown, unless nothing was.
    if (next.kind === "failed" && this.state.kind === "ready") {
      return;
    }
    const first = this.state.kind !== "ready";
    this.state = next;
    if (first) {
      this.render();
    } else {
      this.renderSoon();
    }
    this.ensureData();
    // The plan is read again with the answer while it is shown, the old one kept until the new is in.
    if (!first && this.shownTab() === "plan") {
      void this.loadPlan(true);
    }
    // The running periods are read again with the answer, the old ones shown until the new are in; past ones stay.
    if (!first) {
      for (const key of [...this.periods.keys()].filter((key) => key.endsWith(":now"))) {
        const [period] = key.split(":") as [HistoryPeriod];
        void this.loadPeriod({ period, date: null }, true);
      }
    }
  }

  // -------------------------------------------------------------------------------------------- the tabs' data

  private shownTab(): HouseTab {
    const tabs = this.state.kind === "ready" ? houseTabs(this.state.answer) : HOUSE_TABS;
    return shownHouseTab(this.ui.locked ?? null, this.ui.tab ?? null, tabs);
  }

  private periodKey(choice: PeriodChoice): string {
    return `${choice.period}:${choice.date ?? "now"}`;
  }

  /** What the shown tab and period need besides the card's answer. */
  needs(): { live: boolean; history: PeriodChoice | null; day: string | null; plan?: boolean } {
    const tab = this.shownTab();
    const today = this.today();
    const chosen = this.ui.choice ?? { period: "day", date: null };
    // Price and battery shows days only: a month or a year chosen elsewhere becomes the day inside it.
    const choice = tab === "price" ? dayOnly(chosen, today) : chosen;
    if (tab === "now") {
      return { live: true, history: null, day: null };
    }
    if (tab === "plan") {
      return { live: false, history: null, day: null, plan: true };
    }
    const first = this.state.kind === "ready" ? (this.state.answer.day?.first ?? null) : null;
    const hours = choice.period === "day" && choice.date !== null && (first === null || choice.date >= first) ? choice.date : null;
    if (tab === "flow") {
      return { live: false, history: choice.period === "day" && choice.date === null ? null : choice, day: null };
    }
    if (tab === "earn") {
      return { live: false, history: choice, day: null };
    }
    if (tab === "graph") {
      if (choice.period === "day" && choice.date === null) {
        return { live: false, history: null, day: null };
      }
      return { live: false, history: hours === null ? choice : null, day: hours };
    }
    return { live: false, history: choice, day: hours };
  }

  private tabsData(): HouseTabsData | undefined {
    if (this.state.kind !== "ready") {
      return undefined;
    }
    const answer = this.state.answer;
    const needs = this.needs();
    return {
      live: this.live,
      history: needs.history === null ? null : (this.periods.get(this.periodKey(needs.history)) ?? { kind: "loading" }),
      day: needs.day === null ? null : (this.days.get(needs.day) ?? { kind: "loading" }),
      today: this.today(),
      plan: needs.plan === true ? (this.plan ?? { kind: "loading" }) : null,
      planStep: this.planStep,
    };
  }

  /** The site's local date (the day the card's answer is of, when that is today). */
  private today(): string {
    if (this.state.kind !== "ready") {
      return "";
    }
    const answer = this.state.answer;
    return answer.day?.today === true ? answer.day.date : localDate(answer.time_zone, Date.now());
  }

  /** Read what the shown tab needs and has not got; poll the live flows while Now is shown. */
  private ensureData(): void {
    if (!this.connected || this.state.kind !== "ready") {
      return;
    }
    const needs = this.needs();
    if (needs.live) {
      this.startLive();
    } else {
      this.stopLive();
    }
    if (needs.history !== null) {
      void this.loadPeriod(needs.history);
    }
    if (needs.day !== null) {
      void this.loadDay(needs.day);
    }
    if (needs.plan === true && this.plan === null) {
      void this.loadPlan(false);
    }
  }

  /**
   * A car's "does not fit" choice in the Plan tab, for that charge's departure only (any user): "Take what fits"
   * (`spotnav/take_what_fits`), "Later departure (14:00)" (`spotnav/later_departure`), "Allow the peak"
   * (`spotnav/release_import_target`). The plan is read again either way; a refusal leaves
   * the line as the next read says.
   */
  private async doesNotFitChoice(chargerId: string, code: DoesNotFitChoiceCode): Promise<void> {
    const hass = this.hassObject;
    if (hass === null) {
      return;
    }
    try {
      if (code === "accept_peak") {
        await releaseImportTarget(hass, chargerId);
      } else if (code === "takes_what_fits") {
        await takeWhatFits(hass, chargerId);
      } else if (code === "later") {
        await laterDeparture(hass, chargerId);
      }
    } catch {
      // Not written: the line stays until the next read says otherwise.
    }
    void this.loadPlan(true);
  }

  /**
   * A choice on the sheet of what will not be ready in time: a car's to its charger, a bath's or a session's to the
   * spa or the sauna; "Allow the peak" to every load under the ceiling. The plan is read again after.
   */
  private async notReadyChoice(press: NotReadyPress): Promise<void> {
    const hass = this.hassObject;
    const target = this.target();
    if (hass === null || target === null) {
      return;
    }
    for (const load of press.loads) {
      try {
        if (load.kind === "car") {
          if (press.code === "accept_peak") {
            await releaseImportTarget(hass, load.load_id);
          } else if (press.code === "takes_what_fits") {
            await takeWhatFits(hass, load.load_id);
          } else {
            await laterDeparture(hass, load.load_id);
          }
        } else {
          const action = press.code === "later" ? (load.kind === "spa" ? "later_bath" : "later_session") : press.code === "accept_peak" ? "accept_peak" : "take_what_fits";
          await deadlineAction(hass, target, load.kind, action);
        }
      } catch {
        // Not written: the sheet stays until the next read says otherwise.
      }
    }
    void this.loadPlan(true);
  }

  /** Read the plan (`quiet`: again, the one shown kept until the new one is in, and kept when the read fails). */
  private async loadPlan(quiet: boolean): Promise<void> {
    const hass = this.hassObject;
    const target = this.target();
    if (hass === null || target === null) {
      return;
    }
    if (!quiet) {
      this.plan = { kind: "loading" };
    }
    const generation = this.generation;
    const seq = ++this.planSeq;
    let next: Loadable<PlanAnswer>;
    try {
      const decoded = decodePlan(await getPlan(hass, target, planStepDate(this.today(), this.planStep)));
      next = decoded.ok ? { kind: "ready", answer: decoded.value } : { kind: "failed", code: decoded.failure === "unsupported" ? UNSUPPORTED_API_VERSION : null };
    } catch (error) {
      next = { kind: "failed", code: error instanceof SpotnavApiError ? error.code : null };
    }
    if (generation !== this.generation || seq !== this.planSeq) {
      return;
    }
    if (quiet && next.kind === "failed" && this.plan?.kind === "ready") {
      return;
    }
    this.plan = next;
    if (this.shownTab() === "plan") {
      if (quiet) {
        this.renderSoon();
      } else {
        this.render();
      }
    }
  }

  /** Read a period once (`quiet`: again, the one shown kept until the new one is in). */
  private async loadPeriod(choice: PeriodChoice, quiet = false): Promise<void> {
    const hass = this.hassObject;
    const target = this.target();
    const key = this.periodKey(choice);
    if (hass === null || target === null || (!quiet && this.periods.has(key))) {
      return;
    }
    if (!quiet) {
      this.periods.set(key, { kind: "loading" });
    }
    const generation = this.generation;
    let next: Loadable<HouseHistory>;
    try {
      const decoded = decodeHouseHistory(await getPeriodHistory(hass, "house", target, choice.period, choice.date));
      next = decoded.ok ? { kind: "ready", answer: decoded.value } : { kind: "failed", code: decoded.failure === "unsupported" ? UNSUPPORTED_API_VERSION : null };
    } catch (error) {
      next = { kind: "failed", code: error instanceof SpotnavApiError ? error.code : null };
    }
    if (generation !== this.generation || (quiet && next.kind === "failed")) {
      return;
    }
    this.periods.set(key, next);
    while (this.periods.size > PERIODS_KEPT) {
      this.periods.delete(this.periods.keys().next().value as string);
    }
    // A failed read is tried again with the next refresh or choice.
    if (next.kind === "failed") {
      window.setTimeout(() => {
        if (this.periods.get(key) === next) {
          this.periods.delete(key);
        }
      }, 0);
    }
    if (quiet) {
      this.renderSoon();
    } else {
      this.render();
    }
  }

  private async loadDay(date: string): Promise<void> {
    const hass = this.hassObject;
    const target = this.target();
    if (hass === null || target === null || this.days.has(date)) {
      return;
    }
    this.days.set(date, { kind: "loading" });
    const generation = this.generation;
    let next: Loadable<HouseAnswer>;
    try {
      const decoded = decodeHouse(await getHouse(hass, target, date));
      next = decoded.ok ? { kind: "ready", answer: decoded.value } : { kind: "failed", code: null };
    } catch (error) {
      next = { kind: "failed", code: error instanceof SpotnavApiError ? error.code : null };
    }
    if (generation !== this.generation) {
      return;
    }
    this.days.set(date, next);
    while (this.days.size > PERIODS_KEPT) {
      this.days.delete(this.days.keys().next().value as string);
    }
    this.render();
  }

  private startLive(): void {
    if (this.liveUnsupported || this.liveTimer !== null || !this.connected) {
      return;
    }
    this.liveTimer = window.setInterval(() => void this.readLive(), LIVE_REFRESH_MS);
    void this.readLive();
  }

  private stopLive(): void {
    if (this.liveTimer !== null) {
      window.clearInterval(this.liveTimer);
      this.liveTimer = null;
    }
  }

  /** The live flows once; a backend without them stops the polling, a failed read keeps the last. */
  async readLive(): Promise<void> {
    const hass = this.hassObject;
    const target = this.target();
    if (hass === null || target === null) {
      return;
    }
    const generation = this.generation;
    const seq = ++this.liveSeq;
    const had = this.live !== null;
    try {
      const decoded = decodeHouseNow(await getHouseNow(hass, target));
      if (generation !== this.generation || seq !== this.liveSeq) {
        return;
      }
      if (decoded.ok) {
        this.live = decoded.value;
        if (had && this.patchLive()) {
          return;
        }
      } else if (decoded.failure === "unsupported") {
        this.liveUnsupported = true;
        this.stopLive();
      }
    } catch (error) {
      if (generation !== this.generation || seq !== this.liveSeq) {
        return;
      }
      const code = error instanceof SpotnavApiError ? error.code : null;
      if (code === UNSUPPORTED_API_VERSION || code === "unknown_command") {
        this.liveUnsupported = true;
        this.stopLive();
      }
    }
    if (this.shownTab() === "now") {
      this.render();
    }
  }

  /** A live reading into the drawn Now tab, in place (`patchNow`): whether it was (else the card is drawn). */
  private patchLive(): boolean {
    const drawn = this.root.querySelector<HTMLElement>(".spotnav-now-flow");
    if (drawn === null || this.state.kind !== "ready" || this.shownTab() !== "now") {
      return false;
    }
    const drawing = drawn.querySelector<SVGSVGElement>("svg.spotnav-now-schematic");
    const fixed = drawing === null || drawing.style.height === "auto" ? null : Number.parseFloat(drawing.style.height) || null;
    const fresh = renderNow({
      doc: this.ownerDocument,
      language: this.language ?? resolveLanguage(null),
      answer: this.state.answer,
      live: this.live,
      width: this.nowWidth ?? this.width,
      height: fixed,
      idPrefix: this.idPrefix,
      nowMs: Date.now(),
    });
    patchNow(drawn, fresh);
    return true;
  }

  /** The width of an energy flow pill's words as the card draws them (`house-flow.ts`): a hidden text in the card's
   * own styles, kept; `null` where the browser cannot say (nothing laid out). */
  private readonly pillMeasure = (words: string): number | null => {
    const known = this.pillWidths.get(words);
    if (known !== undefined) {
      return known;
    }
    if (this.pillProbe === null) {
      const doc = this.ownerDocument;
      const holder = doc.createElementNS("http://www.w3.org/2000/svg", "svg");
      holder.setAttribute("class", "spotnav-house-flow-chart spotnav-house-flow-probe");
      holder.setAttribute("width", "0");
      holder.setAttribute("height", "0");
      holder.setAttribute("aria-hidden", "true");
      this.pillProbe = doc.createElementNS("http://www.w3.org/2000/svg", "text");
      this.pillProbe.setAttribute("class", "spotnav-house-flow-name");
      holder.append(this.pillProbe);
      this.layer.append(holder);
    }
    const probe = this.pillProbe as SVGTextElement & { getComputedTextLength?: () => number };
    if (typeof probe.getComputedTextLength !== "function") {
      return null;
    }
    probe.textContent = words;
    let width = 0;
    try {
      width = probe.getComputedTextLength();
    } catch {
      return null;
    }
    if (!(width > 0)) {
      return null;
    }
    if (this.pillWidths.size > 200) {
      this.pillWidths.clear();
    }
    this.pillWidths.set(words, width);
    return width;
  };

  /** Draw again, unless the pointer is over the card: then once it leaves (a refresh, not a choice of the reader's). */
  private renderSoon(): void {
    if (this.hovering) {
      this.pendingRender = true;
      return;
    }
    this.render();
  }

  // -------------------------------------------------------------------------------------------- drawing

  private render(): void {
    if (this.config === null) {
      return;
    }
    this.pendingRender = false;
    const focused = focusSelector(this.root.activeElement);
    this.paint(null);
    this.fitNow();
    this.fit();
    if (focused !== null) {
      const again = this.root.querySelector<HTMLElement>(focused);
      if (again !== null && !(again as HTMLButtonElement).disabled) {
        again.focus();
      }
    }
  }

  /**
   * In a box of fixed height (a wall screen: the host is as tall as the box, not as its content), the shown tab's
   * picture takes the room the rest leaves, never below `FILL_MIN_PX`. One reading of the natural layout, one plan
   * from it: measuring again gives the same plan, so a resize never loops. In a plain column nothing changes.
   */
  /** The Now tab drawn again at its own box's width where that differs from the one drawn (the card's padding and the
   * panel's are not the same on every dashboard): measured once more it is the same, so it never loops. */
  private fitNow(): void {
    const flow = this.root.querySelector<HTMLElement>(".spotnav-now-flow");
    const measured = flow === null ? 0 : Math.floor(flow.getBoundingClientRect().width);
    if (measured <= 0 || Math.abs(measured - (this.nowWidth ?? this.width)) < 2) {
      return;
    }
    this.nowWidth = measured;
    this.paint(null);
  }

  private fit(): void {
    const box = this.offsetHeight;
    this.boxHeight = box;
    const card = this.mount.firstElementChild as HTMLElement | null;
    if (card === null || box <= 0 || this.state.kind !== "ready") {
      return;
    }
    const natural = card.offsetHeight;
    const target = card.querySelector<HTMLElement | SVGElement>(FILL_TARGETS);
    if (target === null || Math.abs(box - natural) < 2) {
      return;
    }
    // A tab draws itself more compactly in a box (fewer words): read it so, at its picture's natural height, then
    // give the picture what is left.
    const basis = Math.round((target as HTMLElement).getBoundingClientRect().height);
    this.paint(basis);
    const compact = this.mount.firstElementChild as HTMLElement | null;
    const picture = compact?.querySelector<HTMLElement | SVGElement>(FILL_TARGETS) ?? null;
    const compactBasis = picture === null ? basis : (picture as HTMLElement).getBoundingClientRect().height;
    const fill = Math.max(FILL_MIN_PX, Math.floor(compactBasis + box - (compact?.offsetHeight ?? natural)));
    this.paint(fill);
    const filled = this.mount.firstElementChild as HTMLElement | null;
    if (filled !== null) {
      filled.dataset["box"] = "true";
    }
  }

  private paint(fill: number | null): void {
    const doc = this.ownerDocument;
    const language = this.language ?? resolveLanguage(null);
    const admin = this.hassObject?.user?.is_admin === true;
    const tabs = this.tabsData();
    this.mount.replaceChildren(
      houseBody({
        doc,
        language,
        nowWidth: this.nowWidth,
        state: this.state,
        ui: { ...this.ui, fill },
        handlers: {
          onView: (view) => {
            this.ui = { ...this.ui, view };
            this.render();
          },
          onLegend: (view, hidden) => {
            this.ui = { ...this.ui, hidden: { ...this.ui.hidden, [view]: hidden } };
            writeHiddenSeries(view, hidden);
            this.render();
          },
          onSelect: (index) => {
            this.ui = { ...this.ui, selected: index };
          },
          onTest: (open) => {
            this.ui = { ...this.ui, testOpen: open };
            this.render();
            (this.root.querySelector("button[data-action='test']") as HTMLElement | null)?.focus();
          },
          onTab: (tab, byKey) => {
            this.ui = { ...this.ui, tab, selected: null, bar: null };
            writeTab(this.targetKey(), tab);
            this.render();
            if (byKey) {
              (this.root.querySelector(`[role='tab'][data-tab='${tab}']`) as HTMLElement | null)?.focus();
            }
            this.ensureData();
          },
          onPeriod: (choice) => {
            this.ui = { ...this.ui, choice, selected: null, bar: null };
            this.render();
            this.ensureData();
          },
          onBar: (key) => {
            this.ui = { ...this.ui, bar: key };
          },
          onEarnPart: (hidden) => {
            this.ui = { ...this.ui, earnHidden: hidden };
            writeEarnHidden(this.targetKey(), hidden);
            this.render();
          },
          ...(admin ? { onSettings: () => this.showSettings() } : {}),
          onHistory: (opener, period) => this.showHistory(opener, period),
          onHouseLoads: (opener, kind, period) => this.showLoads(opener, kind, period ?? null),
          onDoesNotFit: (chargerId, code) => {
            void this.doesNotFitChoice(chargerId, code);
          },
          onNotReady: (press) => {
            void this.notReadyChoice(press);
          },
          onPlanStep: (next) => {
            this.planStep = Math.max(0, next);
            void this.loadPlan(false);
          },
        },
        width: this.width,
        nowMs: Date.now(),
        idPrefix: this.idPrefix,
        entityWords: entityWordsOf(this.hassObject),
        measure: this.pillMeasure,
        ...(tabs === undefined ? {} : { tabs }),
      }),
    );
    // The year's review: its band under the card's header while the answer says so.
    const banner = this.state.kind === "ready" ? this.yearReview.banner() : null;
    if (banner !== null) {
      this.mount.firstElementChild?.firstElementChild?.after(banner);
    }
    // The tab row's wording by the room it really has: long names, short ones or icons.
    const row = this.mount.querySelector<HTMLElement>("[role='tablist']");
    if (row !== null) {
      // From the long names each time, so a card made wider gets them back.
      row.dataset["fit"] = "";
      const fit = fitTabs(row, language);
      if (fit !== this.ui.tabFit) {
        this.ui = { ...this.ui, tabFit: fit };
      }
    }
  }
}
