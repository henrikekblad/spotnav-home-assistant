// The house card's own classes and styles, on top of the charging card's (`visual-styles.ts`), which the house card
// loads too: the card's frame, the chart's gridlines, axis text and now line, the muted text and the toggle button
// are the same. The series have a colour each, as custom properties a theme may set, the same hue as the entity's block
// in the energy flow (a deeper step, for bars on the card): the house in violet, the heat in red, the sun in amber,
// the battery in teal and the grid in blue, selling in green, the car in magenta: the energy palette's tokens
// (`energy-palette.ts`), one meaning one colour in every card.

import { CHART_DENSITY, PLAN_BAND_STYLE } from "./visual-styles";
import { LOAD_COLOUR_VARS } from "./load-colours";

export const HOUSE_CLASSES = {
  card: "spotnav-house",
  chip: "spotnav-house-chip",
  testExplain: "spotnav-house-test-explain",
  sub: "spotnav-house-sub",
  surface: "spotnav-house-surface",
  chart: "spotnav-house-chart",
  bands: "spotnav-house-bands",
  band: "spotnav-house-band",
  bars: "spotnav-house-bars",
  bar: "spotnav-house-bar",
  barForecast: "spotnav-house-bar-forecast",
  forecastLine: "spotnav-house-forecast-line",
  forecastEdge: "spotnav-house-forecast-edge",
  forecastBands: "spotnav-house-forecast-bands",
  forecastBand: "spotnav-house-forecast-band",
  carBar: "spotnav-house-car-bar",
  carPlanned: "spotnav-house-car-planned",
  heatBar: "spotnav-house-heat-bar",
  heatForecast: "spotnav-house-heat-forecast",
  sunArea: "spotnav-house-sun-area",
  sunRaw: "spotnav-house-sun-raw",
  soc: "spotnav-house-soc",
  socPlan: "spotnav-house-soc-plan",
  legend: "spotnav-house-legend",
  legendItem: "spotnav-house-legend-item",
  legendButton: "spotnav-house-legend-button",
  swatch: "spotnav-house-swatch",
  line: "spotnav-house-line",
  detailsToggle: "spotnav-house-details-toggle",
  section: "spotnav-house-section",
  heading: "spotnav-house-heading",
  table: "spotnav-house-table",
  wayTable: "spotnav-house-way-table",
  wayName: "spotnav-house-way-name",
  wayNameRow: "spotnav-house-way-name-row",
  facts: "spotnav-house-facts",
  note: "spotnav-house-note",
  priceBuy: "spotnav-house-price-buy",
  priceSell: "spotnav-house-price-sell",
  nowLabel: "spotnav-house-now-label",
  views: "spotnav-house-views",
  today: "spotnav-house-today",
  todayDetail: "spotnav-house-today-detail",
  flow: "spotnav-house-flow",
  flowChart: "spotnav-house-flow-chart",
  readout: "spotnav-house-readout",
  compareGrid: "spotnav-house-compare-grid",
  compareRow: "spotnav-house-compare-row",
  compareName: "spotnav-house-compare-name",
  compareTrack: "spotnav-house-compare-track",
  compareFill: "spotnav-house-compare-fill",
  compareValue: "spotnav-house-compare-value",
  baseNote: "spotnav-house-base-note",
  perfectHead: "spotnav-house-perfect-head",
} as const;

const H = HOUSE_CLASSES;

export const HOUSE_STYLES = `
  /* In a box of fixed height (a wall screen): the card is the box's height, the shown tab's picture drawn to fill it. */
  .${H.card}[data-box] {
    height: 100%;
    overflow: hidden;
  }
  /* The colours, also in the history dialog, which lives outside the card. */
  .${H.card},
  .spotnav-history-body {
    --spotnav-house-colour: var(--spotnav-energy-house, #6d5bd0);
    --spotnav-sun-colour: var(--spotnav-energy-sun, #c18b00);
    --spotnav-battery-colour: var(--spotnav-energy-battery, #0f9f8f);
    --spotnav-sell-colour: var(--spotnav-energy-export, #16a34a);
    --spotnav-grid-colour: var(--spotnav-energy-import, #3b82f6);
    --spotnav-car-colour: var(--spotnav-energy-car, #c2408f);
    --spotnav-heat-colour: var(--spotnav-energy-heat, #e2554a);
    /* The energy flow's blocks: the same tokens a step lighter, for the dark words on them. */
    --spotnav-flow-solar: var(--spotnav-flow-sun, color-mix(in srgb, var(--spotnav-sun-colour) 78%, #ffffff));
    --spotnav-flow-battery: var(--spotnav-flow-battery-colour, color-mix(in srgb, var(--spotnav-battery-colour) 72%, #ffffff));
    --spotnav-flow-grid: var(--spotnav-flow-grid-colour, color-mix(in srgb, var(--spotnav-grid-colour) 72%, #ffffff));
    --spotnav-flow-export: var(--spotnav-flow-export-colour, color-mix(in srgb, var(--spotnav-sell-colour) 72%, #ffffff));
    --spotnav-flow-house: var(--spotnav-flow-house-colour, color-mix(in srgb, var(--spotnav-house-colour) 72%, #ffffff));
    --spotnav-flow-car: var(--spotnav-flow-car-colour, color-mix(in srgb, var(--spotnav-car-colour) 72%, #ffffff));
    --spotnav-flow-heat: var(--spotnav-flow-heat-colour, color-mix(in srgb, var(--spotnav-heat-colour) 72%, #ffffff));
    --spotnav-flow-other: color-mix(in srgb, var(--spotnav-energy-other, #8796ab) 72%, #ffffff);${LOAD_COLOUR_VARS}
  }
  .${H.compareRow} {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(40px, 22%) auto;
    align-items: center;
    gap: 8px;
    padding: 2px 0;
    font-size: 0.86rem;
  }
  .${H.compareRow}[data-in-force] .${H.compareName} {
    font-weight: 600;
  }
  .${H.compareName} {
    min-width: 0;
    overflow-wrap: break-word;
  }
  .${H.compareTrack} {
    height: 6px;
    border-radius: 3px;
    background: var(--divider-color, #e0e0e0);
    overflow: hidden;
  }
  .${H.compareFill} {
    display: block;
    height: 100%;
    border-radius: 3px;
    background: linear-gradient(90deg, color-mix(in srgb, var(--spotnav-battery-colour) 60%, transparent), var(--spotnav-battery-colour));
  }
  .${H.compareFill}[data-sign="minus"] {
    background: var(--warning-color, #ffa600);
  }
  .${H.compareValue} {
    text-align: right;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }
  .${H.baseNote} {
    margin: 0;
    font-size: 0.78rem;
  }
  .${H.perfectHead} {
    margin: 0 0 4px;
    font-size: 0.95rem;
    font-weight: 600;
    overflow-wrap: break-word;
  }
  /* One line kept for the readout (the hint, or a short hour) so the legend does not move on a hover; a longer hour
   * wraps below it. */
  .${H.readout} {
    height: auto;
    min-height: 1.4em;
    margin: 4px 0 2px;
    white-space: normal;
    text-overflow: clip;
  }
  .${H.flow}[data-part="energy-flow"] {
    margin-top: 12px;
  }
  .${H.flowChart} {
    display: block;
    max-width: 100%;
    margin-top: 6px;
  }
  .${H.flowChart} .spotnav-house-flow-band {
    opacity: 0.55;
  }
  .${H.flowChart} .spotnav-house-flow-block {
    filter: drop-shadow(0 1px 2px rgba(0, 0, 0, 0.28));
  }
  .${H.flowChart} .spotnav-house-flow-pill {
    fill: #ffffff;
    fill-opacity: 0.62;
  }
  .${H.flowChart} text {
    fill: #15151c;
    font-variant-numeric: tabular-nums;
  }
  .${H.flowChart} .spotnav-house-flow-name {
    font-size: 12px;
    font-weight: 600;
  }
  .spotnav-house-flow-probe {
    position: absolute;
    visibility: hidden;
    pointer-events: none;
  }
  .${H.flowChart} .spotnav-house-flow-value {
    font-size: 15px;
    font-weight: 700;
  }
  .${H.flowChart} .spotnav-house-flow-value-long {
    font-size: 13px;
    font-weight: 700;
  }
  .${H.flowChart} .spotnav-house-flow-share {
    font-size: 12px;
  }
  /* The house block opens what the house used: a pointer, and a ring in the focus colour from the keyboard. */
  .${H.flowChart} .spotnav-house-flow-action {
    cursor: pointer;
    outline: none;
  }
  .${H.flowChart} .spotnav-house-flow-action:focus-visible .spotnav-house-flow-block {
    stroke: var(--primary-color, #03a9f4);
    stroke-width: 3px;
  }
  .${H.chip} {
    flex: none;
    padding: 1px 8px;
    border-radius: 10px;
    border: 1px solid var(--divider-color, #e0e0e0);
    color: var(--secondary-text-color, #727272);
    font-size: 0.75rem;
    white-space: nowrap;
  }
  .${H.testExplain} {
    margin: 6px 0 0;
  }
  .${H.sub} {
    margin: 2px 0 0;
  }
  .${H.surface} {
    position: relative;
    width: 100%;
    min-width: 0;
    margin-top: 8px;
    touch-action: pan-y;
    user-select: none;
    -webkit-user-select: none;
    border-radius: 8px;
  }
  .${H.surface}:focus-visible {
    outline: 2px solid var(--primary-color, #03a9f4);
    outline-offset: 2px;
  }
  .${H.band} {
    fill: var(--spotnav-grid-colour);
    opacity: ${PLAN_BAND_STYLE.installed.fillOpacity};
  }
  .${H.band}[data-action="export_discharge"] {
    fill: var(--spotnav-sell-colour);
    opacity: ${PLAN_BAND_STYLE.installed.fillOpacity + 0.04};
  }
  .${H.priceBuy},
  .${H.priceSell} {
    fill: none;
    stroke-linejoin: round;
  }
  .${H.priceBuy} {
    stroke: var(--primary-text-color, #212121);
    stroke-width: 1.5;
    opacity: 0.8;
  }
  .${H.priceSell} {
    stroke: var(--spotnav-sell-colour);
    stroke-width: 1.25;
  }
  .${H.nowLabel} {
    font-weight: 600;
    fill: var(--primary-text-color, #212121);
  }
  .${H.views} {
    display: flex;
    gap: 6px;
    margin-top: 8px;
  }
  .${H.views} > button {
    min-height: 40px;
    padding: 2px 10px;
    font-size: 0.82rem;
  }
  /* The day's headline: what the electricity cost so far, with the battery's earnings under it. */
  .${H.today} {
    margin: 6px 0 0;
    font-size: 1.25rem;
    font-weight: 500;
    line-height: 1.3;
    overflow-wrap: break-word;
  }
  .${H.todayDetail} {
    margin: 2px 0 0;
    overflow-wrap: break-word;
  }
  .${H.bar} {
    fill: var(--spotnav-house-colour);
    opacity: 0.85;
  }
  /* The forecast ahead: lighter than the measured bars, yet plain to see on a light and a dark card. */
  .${H.barForecast} {
    opacity: 0.55;
  }
  .${H.carBar} {
    fill: var(--spotnav-car-colour);
    opacity: 0.9;
  }
  .${H.carBar}.${H.carPlanned} {
    opacity: 0.5;
  }
  .${H.heatBar} {
    fill: var(--spotnav-heat-colour);
    opacity: 0.9;
  }
  .${H.heatBar}.${H.heatForecast} {
    opacity: 0.55;
  }
  /* The median: one smooth line over the bars, in the text colour so it reads on a light and a dark card. */
  .${H.forecastLine} {
    fill: none;
    stroke: var(--primary-text-color, #212121);
    stroke-width: 1.6;
    stroke-linecap: round;
    stroke-linejoin: round;
    opacity: 0.85;
    pointer-events: none;
  }
  /* The learnt band (p10 to p90): one smooth translucent area over the bars, so past and forecast bars show through,
     with a thin edge. The text colour is white on a dark card and dark on a light one. */
  .${H.forecastBand} {
    fill: var(--primary-text-color, #212121);
    opacity: 0.16;
    pointer-events: none;
  }
  .${H.forecastEdge} {
    fill: none;
    stroke: var(--primary-text-color, #212121);
    stroke-width: 1;
    opacity: 0.5;
    pointer-events: none;
  }
  .${H.forecastEdge}[data-part="heat"] {
    stroke: var(--spotnav-heat-colour);
    opacity: 0.9;
  }
  .${H.sunArea} {
    fill: var(--spotnav-sun-colour);
    opacity: 0.6;
  }
  .${H.sunRaw} {
    fill: none;
    stroke: var(--spotnav-sun-colour);
    stroke-width: 1.5;
    stroke-dasharray: 1 3;
    stroke-linecap: round;
  }
  .${H.soc} {
    fill: none;
    stroke: var(--spotnav-battery-colour);
    stroke-width: 2;
    stroke-linejoin: round;
  }
  .${H.socPlan} {
    stroke-dasharray: 5 3;
  }
  .${H.legend} {
    display: flex;
    flex-wrap: wrap;
    gap: 0 12px;
    margin: 4px 0;
    padding: 0;
    list-style: none;
    font-size: 0.78rem;
    color: var(--secondary-text-color, #727272);
  }
  .${H.legendItem} {
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  .${H.legendButton} {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    min-height: 40px;
    /* The finger-sized box overlaps its neighbours' rows, so wrapped rows sit a line apart, not 40 px apart. */
    margin: -8px 0;
    padding: 0 2px;
    border: 0;
    border-radius: 4px;
    background: none;
    color: inherit;
    font: inherit;
    cursor: pointer;
  }
  .${H.legendButton}:focus-visible {
    outline: 2px solid var(--primary-color, #03a9f4);
    outline-offset: 1px;
  }
  .${H.legendButton}[aria-pressed="false"] {
    text-decoration: line-through;
    opacity: 0.5;
  }
  .${H.swatch} {
    display: inline-block;
    width: 14px;
    height: 8px;
    border-radius: 2px;
  }
  .${H.swatch}[data-series="house"] {
    background: var(--spotnav-house-colour);
    opacity: 0.85;
  }
  .${H.swatch}[data-series="forecast"] {
    height: 0;
    border-top: 2px solid var(--primary-text-color, #212121);
    border-radius: 0;
    opacity: 0.75;
  }
  /* With the band: the line across a light tint of the band's colour. */
  .${H.swatch}[data-series="forecast"][data-band] {
    height: 10px;
    border-top: 0;
    border-radius: 2px;
    opacity: 1;
    background:
      linear-gradient(to bottom, transparent 4px, var(--primary-text-color, #212121) 4px, var(--primary-text-color, #212121) 6px, transparent 6px),
      color-mix(in srgb, var(--spotnav-house-colour) 28%, transparent);
  }
  .${H.swatch}[data-series="forecast"][data-band="heat"] {
    background:
      linear-gradient(to bottom, transparent 4px, var(--primary-text-color, #212121) 4px, var(--primary-text-color, #212121) 6px, transparent 6px),
      color-mix(in srgb, var(--spotnav-heat-colour) 28%, transparent);
  }
  .${H.swatch}[data-series="heat"] {
    background: var(--spotnav-heat-colour);
  }
  .${H.swatch}[data-series="car"] {
    background: var(--spotnav-car-colour);
  }
  .${H.swatch}[data-series="sun"] {
    background: var(--spotnav-sun-colour);
    opacity: 0.5;
  }
  .${H.swatch}[data-series="battery"] {
    height: 0;
    border-top: 2px solid var(--spotnav-battery-colour);
    border-radius: 0;
  }
  .${H.swatch}[data-series="charge"] {
    background: var(--spotnav-grid-colour);
    opacity: 0.3;
  }
  .${H.swatch}[data-series="sell"] {
    background: var(--spotnav-sell-colour);
    opacity: 0.35;
  }
  .${H.swatch}[data-series="buy"] {
    height: 0;
    border-top: 2px solid var(--primary-text-color, #212121);
    border-radius: 0;
    opacity: 0.8;
  }
  .${H.swatch}[data-series="sellPrice"] {
    height: 0;
    border-top: 2px solid var(--spotnav-sell-colour);
    border-radius: 0;
  }
  .${H.line} {
    margin: 6px 0 0;
    font-size: 0.88rem;
    overflow-wrap: break-word;
  }
  .${H.line} + .${H.line} {
    margin-top: 2px;
  }
  .${H.detailsToggle} {
    margin-top: 4px;
  }
  .${H.section} + .${H.section} {
    margin-top: 10px;
  }
  .${H.heading} {
    margin: 0 0 4px;
    font-size: 0.85rem;
    font-weight: 600;
  }
  .${H.table} {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.8rem;
    font-variant-numeric: tabular-nums;
  }
  .${H.table} th,
  .${H.table} td {
    padding: 2px 4px;
    text-align: end;
    white-space: nowrap;
  }
  .${H.table} th:first-child,
  .${H.table} td:first-child {
    text-align: start;
    white-space: normal;
  }
  /* A heading wraps between its words (its figures never do), so a table of many columns fits a phone. */
  .${H.table} thead th {
    white-space: normal;
    vertical-align: bottom;
    font-weight: 500;
    color: var(--secondary-text-color, #727272);
    border-bottom: 1px solid var(--divider-color, #e0e0e0);
  }
  /* Day by day: the date stays on one line; the last column's words (why a day has no share) wrap instead. */
  [data-part="days"] .${H.table} td:first-child {
    white-space: nowrap;
  }
  [data-part="days"] .${H.table} td:last-child {
    white-space: normal;
  }
  .${H.table} tr[data-in-force] td:first-child {
    font-weight: 600;
  }
  /* A way per block: its name on a line of its own, its figures under their headings, so five columns fit a phone. */
  .${H.wayTable} thead th,
  .${H.wayTable} td {
    text-align: end;
  }
  /* Narrow (a phone): the name on a row of its own. Wide: the name is the first cell and the figures take only the
     room they need, so no heading wraps. */
  section[data-part="perfect"] {
    container-type: inline-size;
  }
  .${H.wayTable} .${H.wayName} {
    display: none;
  }
  @container (min-width: 520px) {
    .${H.wayTable} .${H.wayNameRow} {
      display: none;
    }
    .${H.wayTable} .${H.wayName} {
      display: table-cell;
      text-align: start;
      white-space: nowrap;
      font-weight: 500;
      padding-inline-end: 16px;
    }
    .${H.wayTable} thead th,
    .${H.wayTable} td {
      white-space: nowrap;
    }
    .${H.wayTable} tbody th.${H.wayName} {
      padding: 4px 16px 4px 0;
    }
  }
  .${H.wayTable} td:first-child {
    white-space: nowrap;
  }
  .${H.wayTable} {
    margin: 6px 0 4px;
  }
  /* The history's sections of many sentences: a little air between them. */
  section[data-part="perfect"] > p + p,
  section[data-part="modes"] > p + p,
  section[data-part="how"] > p + p {
    margin-top: 4px;
  }
  section[data-part="how"] > .${H.section} {
    margin-top: 8px;
  }
  .${H.wayTable} tbody th {
    padding: 6px 4px 0;
    text-align: start;
    white-space: normal;
    font-weight: 500;
  }
  .${H.facts} {
    margin: 0;
    padding: 0;
    list-style: none;
    font-size: 0.8rem;
  }
  .${H.facts} li + li {
    margin-top: 2px;
  }
  .${H.note} {
    margin: 6px 0 0;
    font-size: 0.78rem;
  }
  @media (forced-colors: active) {
    .${H.bar},
    .${H.heatBar},
    .${H.carBar},
    .${H.sunArea},
    .${H.band},
    .${H.forecastBand} {
      fill: CanvasText;
    }
    .${H.soc},
    .${H.sunRaw},
    .${H.forecastEdge},
    .${H.forecastLine} {
      stroke: CanvasText;
    }
  }
  .${H.chart} text {
    font-size: ${CHART_DENSITY.normal.axisFontPx}px;
  }
`;
