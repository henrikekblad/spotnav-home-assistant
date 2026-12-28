// The status line is a pure renderer of Home Assistant's status block: order, tone and facts come
// from the block, and this card only words and formats them.

import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

import { translate } from "../src/i18n";
import { issuesOf, issueText, statusForCharger, statusNeedsSiteSettings, statusNote, statusText } from "../src/status";
import type { Status } from "../src/validate";
import { statusLine } from "./dashboard-fixtures";

const NOW = Date.parse("2026-09-22T08:00:00Z");
const format = (language: "sv" | "en" | "nb" | "da" | "fi" | "de" | "es" | "fr" | "nl", timeZone = "Europe/Stockholm") =>
  ({ language, timeZone, unit: "öre", currency: "SEK", majorUnit: "kr" }) as const;
const block = (...lines: Array<ReturnType<typeof statusLine>>): Status =>
  ({ tone: "normal", lines }) as unknown as Status;

describe("the status line renders the block and nothing else", () => {
  it("says the car is being identified, or the question waits for an answer, ahead of the plan", () => {
    const planned = statusLine("auto_installed", { start: "2026-09-22T22:00:00+00:00" });
    const identifying = block(statusLine("identifying_vehicle"), planned);
    expect(statusText(identifying, format("sv"), NOW)).toMatch(/^Identifierar bilen… · /);
    expect(statusText(identifying, format("en"), NOW)).toMatch(/^Identifying the car… · /);
    const asking = block(statusLine("asking_vehicle"), planned);
    expect(statusText(asking, format("sv"), NOW)).toMatch(/^Väntar på svar: vilken bil är inkopplad\? · /);
    expect(statusText(asking, format("en"), NOW)).toMatch(/^Waiting for an answer: which car is plugged in\? · /);
    for (const language of ["da", "nb", "fi"] as const) {
      expect(statusText(block(statusLine("identifying_vehicle")), format(language), NOW)).toMatch(/…$/);
      expect(statusText(block(statusLine("asking_vehicle")), format(language), NOW)).toMatch(/\?$/);
    }
  });

  it("says a charger kept charging after SpotNav's stops, in every language", () => {
    const status = block(statusLine("charger_ignores_stop"));
    expect(statusText(status, format("en"), NOW)).toContain("keeps charging although it was stopped");
    expect(statusText(status, format("sv"), NOW)).toContain("Laddaren fortsätter ladda fast den stoppades");
    for (const language of ["da", "nb", "fi"] as const) {
      expect(statusText(status, format(language), NOW)).toContain("SpotNav");
    }
  });

  it("explains a charger whose own enable switch is off, in every language", () => {
    const status = block(statusLine("waiting_for_tomorrow"), statusLine("charger_disabled"));
    expect(statusText(status, format("en"), NOW)).toBe(
      "Waiting for tomorrow's prices · The charger's own enable switch is off, so it cannot start. Turn it on in the charger's settings.",
    );
    expect(statusText(status, format("sv"), NOW)).toContain(
      "Laddarens egen aktiveringsbrytare är av, så den kan inte starta. Slå på den i laddarens inställningar.",
    );
  });

  it("words a hold until the planned start and a person's override, in every language", () => {
    const held = block(statusLine("held_until_window", { time: "2026-09-22T22:00:00+00:00" }));
    expect(statusText(held, format("en"), NOW)).toContain("Charging waits for the planned start at");
    expect(statusText(held, format("sv"), NOW)).toContain("Laddningen väntar till planerad start kl.");
    for (const language of ["da", "fi", "nb"] as const) {
      expect(statusText(held, format(language), NOW)).not.toContain("{time}");
    }
    const overridden = block(statusLine("charging_now"), statusLine("hold_overridden"));
    expect(statusText(overridden, format("en"), NOW)).toContain(
      "Charging was started outside the plan and is allowed to continue.",
    );
    expect(statusText(overridden, format("sv"), NOW)).toContain(
      "Laddningen startades utanför planen och får fortsätta.",
    );
  });

  it("says how a manual need is counted without the energy meter, in every language", () => {
    const kept = block(statusLine("auto_installed", { start: "2026-09-22T22:00:00+00:00" }), statusLine("remaining_need_estimated", { kwh: 6.4, basis: "kept" }));
    expect(statusText(kept, format("en"), NOW)).toContain("The energy meter cannot be read: 6.4 kWh remains, from its last reading.");
    expect(statusText(kept, format("sv"), NOW)).toContain("Energimätaren kan inte läsas: 6,4 kWh återstår enligt dess senaste värde.");
    const sessions = block(statusLine("remaining_need_estimated", { kwh: 3, basis: "sessions" }));
    expect(statusText(sessions, format("en"), NOW)).toBe(
      "No energy meter: 3 kWh remains, counted from this charger's recorded charges.",
    );
    expect(statusText(sessions, format("sv"), NOW)).toContain("Ingen energimätare: 3 kWh återstår");
    for (const language of ["da", "fi", "nb"] as const) {
      expect(statusText(kept, format(language), NOW)).not.toContain("{kwh}");
      expect(statusText(sessions, format(language), NOW)).not.toContain("{kwh}");
    }
    const issues = issuesOf({ tone: "notice", lines: [statusLine("remaining_need_estimated", { kwh: 3, basis: "sessions" })] } as unknown as Status, "en");
    expect(issues.map((issue) => [issue.severity, issueText("en", issue)])).toEqual([
      ["notice", "No energy meter: 3 kWh remains, counted from this charger's recorded charges."],
    ]);
  });

  it("names the real place of the charger's own current, as its step and field are titled in each language", () => {
    const facts = (language: string) => {
      const file = JSON.parse(
        readFileSync(join(__dirname, "../../custom_components/spotnav/translations", `${language}.json`), "utf8"),
      ) as { options: { step: { site_charger_wiring: { title: string; data: { measured_source: string } } } } };
      const step = file.options.step.site_charger_wiring;
      return { title: step.title.replace("{charger}", "Garage"), field: step.data.measured_source.replace(/\s*\([^)]*\)$/u, "") };
    };
    const missing = statusForCharger(block(statusLine("solar_charger_current_missing", { entity: null })), "Garage");
    const ownSensors = statusForCharger(
      block(statusLine("solar_charger_current_missing", { entity: null, integration: "Peblar", sensors: "Current" })),
      "Garage",
    );
    for (const language of ["en", "sv", "nl", "da", "de", "es", "fi", "fr", "nb"] as const) {
      const { title, field } = facts(language);
      for (const status of [missing, ownSensors]) {
        const text = statusText(status, format(language), NOW) ?? "";
        expect(text, language).toContain(title);
        expect(text, language).toContain(field);
        expect(text, language).not.toMatch(/\{\w+\}/u);
      }
      for (const key of ["entity.measuredSource.none", "entity.measuredSource.noneOwn"] as const) {
        const text = translate(language, key, { integration: "Peblar", sensors: "Current", charger: "Garage" });
        expect(text, `${language} ${key}`).toContain(title);
        expect(text, `${language} ${key}`).toContain(field);
      }
    }
  });

  it("says why solar has no full basis and names the meter's unavailable sensors, in every language", () => {
    const field = statusForCharger(
      block(
        statusLine("solar_waiting_for_sun"),
        statusLine("solar_charger_current_missing", { entity: null }),
        statusLine("solar_site_incomplete", { phases: ["L1"] }),
        statusLine("site_meter_unavailable", { entities: ["sensor.solax_grid_current_l1"], cause: "inverter_standby" }),
      ),
      "Garage",
    )!;
    expect(statusText(field, format("en"), NOW)).toBe(
      "Solar · waiting for sun · The charger's own current is not set — choose it in the site's settings (Configure → Wiring for Garage → Measured current source); until then solar starts only at the minimum current · The site measurement is incomplete (L1) — solar runs on total grid power only · The meter's sensors are unavailable (the inverter may be in standby): sensor.solax_grid_current_l1.",
    );
    expect(statusText(field, format("sv"), NOW)).toContain(
      "Laddarens egen ström är inte vald — välj den i anläggningens inställningar (Konfigurera → Inkoppling för Garage → Källa för uppmätt ström);",
    );
    expect(statusText(field, format("sv"), NOW)).toContain(
      "Mätarens sensorer är otillgängliga (växelriktaren kan vara i viloläge): sensor.solax_grid_current_l1.",
    );
    // The charger's own sensors are named when its integration has them, in every language.
    const own = statusForCharger(
      block(
        statusLine("solar_charger_current_missing", { entity: null, integration: "Peblar", sensors: "Current phase 1–3" }),
      ),
      "Garage",
    );
    expect(statusText(own, format("en"), NOW)).toBe(
      "The charger's own current is not set — choose Peblar's Current phase 1–3 in the site's settings (Configure → Wiring for Garage → Measured current source), or press Use there; until then solar starts only at the minimum current.",
    );
    expect(statusText(own, format("sv"), NOW)).toContain(
      "välj Current phase 1–3 från Peblar i anläggningens inställningar (Konfigurera → Inkoppling för Garage → Källa för uppmätt ström), eller tryck på Använd där",
    );
    for (const language of ["da", "de", "es", "fi", "fr", "nb", "nl"] as const) {
      const text = statusText(own, format(language), NOW);
      expect(text).toContain("Current phase 1–3");
      expect(text).not.toMatch(/\{\w+\}/u);
    }
    expect(statusNeedsSiteSettings(own)).toBe(true);
    expect(statusNeedsSiteSettings(block(statusLine("solar_charger_current_missing", { entity: "sensor.halo_current" })))).toBe(false);
    expect(statusNeedsSiteSettings(block(statusLine("solar_waiting_for_sun")))).toBe(false);
    const grid = block(statusLine("solar_no_grid_power", { entity: null }));
    expect(statusText(grid, format("en"), NOW)).toBe("Solar · no grid power reading — set Total grid power under Site entities");
    const unreadable = block(statusLine("solar_no_grid_power", { entity: "sensor.net" }));
    expect(statusText(unreadable, format("sv"), NOW)).toBe("Sol · nätets totala effekt (sensor.net) har ingen färsk mätning");
    // A friendly name is shown in place of the raw id, in the lines that name an entity.
    const named = block(
      statusLine("solar_charger_current_missing", { entity: "sensor.halo_current", entity_name: "HALO current" }),
      statusLine("site_meter_unavailable", {
        entities: ["sensor.a", "sensor.b"],
        cause: "meter_unavailable",
        entity_names: ["Meter A", "Meter B"],
      }),
    );
    const namedText = statusText(named, format("en"), NOW);
    expect(namedText).toContain("HALO current");
    expect(namedText).toContain("Meter A, Meter B");
    expect(namedText).not.toContain("sensor.");
    for (const language of ["da", "fi", "nb"] as const) {
      expect(statusText(field, format(language), NOW)).not.toMatch(/\{\w+\}/u);
    }
    // The missing current and the meter are items to review; the incomplete site is a normal fact.
    expect(issuesOf({ ...field, tone: "notice" }, "en").map((issue) => issue.code)).toEqual([
      "solar_charger_current_missing",
      "site_meter_unavailable",
    ]);
    expect(issueText("en", issuesOf({ ...field, tone: "notice" }, "en")[1]!)).toBe(
      "The meter's sensors are unavailable (the inverter may be in standby): sensor.solax_grid_current_l1.",
    );
  });

  it("says when a manual need is capped at the battery's room, and that the car ends a charge to its own limit", () => {
    const capped = block(statusLine("auto_installed", { start: "2026-09-22T22:00:00+00:00" }), statusLine("need_limited_by_room", { kwh: 3.44 }));
    expect(statusText(capped, format("en"), NOW)).toContain("Limited to 3.4 kWh: the car is almost full.");
    expect(statusText(capped, format("sv"), NOW)).toContain("Begränsat till 3,4 kWh: bilen är nästan full.");
    const toLimit = block(statusLine("charging_now", { until: null }), statusLine("charging_to_vehicle_limit", { percent: 100 }));
    expect(statusText(toLimit, format("en"), NOW)).toContain("Charging until the car stops at its own limit (100 %).");
    expect(statusText(toLimit, format("sv"), NOW)).toContain("Laddar tills bilen stoppar vid sin egen laddgräns (100 %).");
    for (const language of ["da", "fi", "nb"] as const) {
      expect(statusText(capped, format(language), NOW)).not.toContain("{kwh}");
      expect(statusText(toLimit, format(language), NOW)).not.toContain("{percent}");
    }
    // Normal facts, never an item to review.
    expect(issuesOf(capped, "en")).toEqual([]);
    expect(issuesOf(toLimit, "en")).toEqual([]);
  });

  it("says the target is reached and the sun fills on to the car's limit", () => {
    const fill = block(statusLine("sun_past_target", { percent: 90 }));
    expect(statusText(fill, format("sv"), NOW)).toBe("Målet nått – solen fyller på till bilens gräns 90 %");
    expect(statusText(fill, format("en"), NOW)).toBe("Target reached – the sun tops up to the car's limit of 90 %");
    for (const language of ["da", "fi", "nb"] as const) {
      expect(statusText(fill, format(language), NOW)).toContain("90");
      expect(statusText(fill, format(language), NOW)).not.toContain("{percent}");
    }
    expect(issuesOf(fill, "en")).toEqual([]);
  });

  it("says the sun fills on until the car is full where the car's limit is 100 % or cannot be read", () => {
    const full = block(statusLine("sun_past_target", { percent: 100 }));
    expect(statusText(full, format("sv"), NOW)).toBe("Målet nått – solen fyller på tills bilen är full");
    expect(statusText(full, format("en"), NOW)).toBe("Target reached – the sun tops up until the car is full");
  });

  it("says a car finishing past the plan's last window charges until it is full, at most until a time", () => {
    const topOff = block(
      statusLine("topping_off", { until: "2026-09-22T21:40:00+00:00" }),
      statusLine("charging_to_vehicle_limit", { percent: 80 }),
    );
    const en = statusText(topOff, format("en"), NOW);
    expect(en).toContain("Charging until the car is full (at most until 23:40)");
    expect(en).toContain("Charging until the car stops at its own limit (80 %).");
    expect(statusText(topOff, format("sv"), NOW)).toContain("Laddar tills bilen är full (som längst till 23:40)");
    for (const language of ["da", "fi", "nb"] as const) {
      expect(statusText(topOff, format(language), NOW)).not.toContain("{time}");
    }
    expect(issuesOf(topOff, "en")).toEqual([]);
  });

  it("says why the charger is still on after the car ended a charge to its own limit", () => {
    const leftOn = block(statusLine("left_on_full", {}));
    expect(statusText(leftOn, format("en"), NOW)).toContain("The car is full. The charger is left on");
    const sv = statusText(leftOn, format("sv"), NOW);
    expect(sv).toContain("Bilen är full. Laddaren lämnas på");
    expect(sv).not.toContain("avgång");
    expect(issuesOf(leftOn, "en")).toEqual([]);
  });

  it("says the car charges on after a missed departure, and where that charge ended short", () => {
    const target = block(
      statusLine("charging_after_departure", {
        target: 100, level: 68.4, until: "2026-09-22T07:00:00+00:00", kwh: null, requested_kwh: null,
      }),
    );
    expect(statusText(target, format("sv"), NOW)).toBe(
      "Laddar efter avresan: målet nåddes inte (68 % av 100 %, som längst till 09:00).",
    );
    expect(statusText(target, format("en"), NOW)).toBe(
      "Charging after the departure: the target was not reached (68 % of 100 %, at most until 09:00).",
    );
    const energy = block(
      statusLine("charging_after_departure", {
        target: null, level: null, until: "2026-09-22T07:00:00+00:00", kwh: 12, requested_kwh: 20,
      }),
    );
    expect(statusText(energy, format("en"), NOW)).toBe(
      "Charging after the departure: the target was not reached (12 of 20 kWh, at most until 09:00).",
    );
    const ended = block(
      statusLine("nothing_to_charge"),
      statusLine("not_reached_after_departure", { target: 100, level: 85, kwh: null, requested_kwh: null }),
    );
    expect(statusText(ended, format("sv"), NOW)).toContain(
      "Målet nåddes inte: laddningen efter avresan slutade vid 85 % av 100 %.",
    );
    for (const language of ["da", "de", "es", "fi", "fr", "nb", "nl"] as const) {
      for (const shown of [target, energy, ended]) {
        const text = statusText(shown, format(language), NOW);
        expect(text).not.toMatch(/\{\w+\}/);
        expect(text).not.toContain("status.");
      }
    }
    expect(issuesOf(target, "en")).toEqual([]);
    expect(issuesOf(ended, "en")).toEqual([]);
  });

  it("names the phases that make the site measurement unusable, and where they are read from", () => {
    const empty = block(
      statusLine("waiting_for_tomorrow"),
      statusLine("site_measurement_problem", {
        no_value_phases: ["L2", "L3"],
        no_value_entities: ["sensor.tibber_pulse_hus_current_l2", "sensor.tibber_pulse_hus_current_l3"],
        stale_phases: [],
        max_age_s: 120,
      }),
    );
    expect(statusText(empty, format("en"), NOW)).toBe(
      "Waiting for tomorrow's prices · L2 and L3 have no value (sensor.tibber_pulse_hus_current_l2, sensor.tibber_pulse_hus_current_l3).",
    );
    expect(statusText(empty, format("sv"), NOW)).toContain(
      "L2 och L3 saknar värde (sensor.tibber_pulse_hus_current_l2, sensor.tibber_pulse_hus_current_l3).",
    );
    const stale = block(
      statusLine("site_measurement_problem", {
        no_value_phases: [],
        no_value_entities: [],
        stale_phases: ["L1"],
        max_age_s: 120,
      }),
    );
    expect(statusText(stale, format("en"), NOW)).toBe("L1 is older than 120 s.");
    expect(statusText(stale, format("sv"), NOW)).toBe("L1 är äldre än 120 s.");
    for (const language of ["nb", "da", "fi"] as const) {
      const said = statusText(stale, format(language), NOW) ?? "";
      expect(said).toContain("L1");
      expect(said).not.toMatch(/[{}]/u);
    }
    // The issue list says the same sentence, and both causes together read as two sentences.
    const both = statusLine("site_measurement_problem", {
      no_value_phases: ["L2"],
      no_value_entities: ["sensor.l2"],
      stale_phases: ["L1"],
      max_age_s: 120,
    });
    const issues = issuesOf({ tone: "notice", lines: [both] } as unknown as Status, "en");
    expect(issues.map((issue) => issueText("en", issue))).toEqual([
      "L2 has no value (sensor.l2). L1 is older than 120 s.",
    ]);
  });

  it("names the other entry when two chargers are the same charger", () => {
    const status = block(statusLine("waiting_for_tomorrow"), statusLine("duplicate_charger", { other: "Garage Easee" }));
    expect(statusText(status, format("en"), NOW)).toContain("Garage Easee and this charger are the same physical charger.");
    expect(statusText(status, format("sv"), NOW)).toContain("Garage Easee och den här laddaren är samma fysiska laddare.");
    const issues = issuesOf({ tone: "notice", lines: [statusLine("duplicate_charger", { other: "Garage Easee" })] } as unknown as Status, "en");
    expect(issues.map((issue) => issueText("en", issue))[0]).toContain("Garage Easee and this charger");
  });

  it("says the main fuse was exceeded with load balancing off, in amperes, with what to do", () => {
    const line = statusLine("fuse_exceeded_lb_off", { phase: "L1", peak_a: 25.4, fuse_a: 16 });
    const status = block(statusLine("waiting_for_tomorrow"), line);
    expect(statusText(status, format("en"), NOW)).toContain(
      "The grid went above your main fuse (25.4 A on L1, fuse 16 A) while load balancing is off. Turn on load balancing",
    );
    expect(statusText(status, format("sv"), NOW)).toContain("huvudsäkring (25,4 A på L1, säkring 16 A)");
    for (const language of ["nb", "da", "fi", "de", "es", "fr", "nl"] as const) {
      expect(statusText(block(line), format(language), NOW)).toContain("L1");
    }
    const issues = issuesOf({ tone: "notice", lines: [line] } as unknown as Status, "en");
    expect(issues).toHaveLength(1);
    expect(issueText("en", issues[0]!)).toContain("check the main fuse size in the site settings");
  });

  it("names the charge control that is gone or disabled, and keeps the general wording otherwise", () => {
    const gone = block(statusLine("charger_unavailable", { problem: "control_missing", entity: "switch.garage" }));
    for (const language of ["en", "sv", "da", "fi", "nb"] as const) {
      expect(statusText(gone, format(language), NOW)).toContain("switch.garage");
      const disabled = block(statusLine("charger_unavailable", { problem: "control_disabled", entity: "switch.garage" }));
      expect(statusText(disabled, format(language), NOW)).toContain("switch.garage");
      expect(statusText(disabled, format(language), NOW)).not.toBe(statusText(gone, format(language), NOW));
    }
    const issues = issuesOf({ tone: "blocking", lines: gone.lines } as unknown as Status, "en");
    expect(issues.map((issue) => issueText("en", issue))[0]).toContain("no longer exists");
    expect(statusText(block(statusLine("charger_unavailable")), format("en"), NOW)).toContain("not usable");
  });

  it("keeps the suggestion note out of the plan line and gives it its own", () => {
    const status = block(
      statusLine("auto_planned", { start: "2026-09-22T04:00:00+00:00" }),
      statusLine("plan_energy", { kwh: 22.2 }),
      statusLine("settings_suggested", { fields: ["area"] }),
    );
    expect(statusText(status, format("en"), NOW)).toBe("Planned from 06:00 · 22.2 kWh");
    expect(statusNote(status, format("en"), NOW)).toBe("Suggested from your location and charger – check Settings.");
    expect(statusNote(status, format("sv"), NOW)).toBe("Förslag utifrån din plats och laddare – kontrollera Inställningar.");
    expect(statusText(block(statusLine("settings_suggested", { fields: ["area"] })), format("en"), NOW)).toBeNull();
    expect(statusNote(block(statusLine("no_plan")), format("en"), NOW)).toBeNull();
  });

  it("joins the headline and its facts, in the block's own order, with the full stop dropped", () => {
    const status = block(
      statusLine("auto_planned", { start: "2026-09-22T04:00:00+00:00" }),
      statusLine("plan_energy", { kwh: 20 }),
      statusLine("plan_cost", { amount_minor: 2250, currency: "SEK" }),
      statusLine("plan_distance", { mil: 8.5 }),
    );
    expect(statusText(status, format("en"), NOW)).toBe("Planned from 06:00 · 20 kWh · 22.5 kr · 85 km");
    expect(statusText(status, format("sv"), NOW)).toBe("Planerat från 06:00 · 20 kWh · 22,5 kr · 8,5 mil");
    // The same lines in another order are read in that order: there is no ranking here.
    const swapped = block(statusLine("plan_energy", { kwh: 20 }), statusLine("no_plan"));
    expect(statusText(swapped, format("en"), NOW)).toBe("20 kWh · No charging plan could be calculated right now.");
  });

  it("joins the installed plan's facts after the wait for its window", () => {
    const status = block(
      statusLine("held_until_window", { time: "2026-09-22T20:30:00+00:00" }),
      statusLine("plan_energy", { kwh: 16.6 }),
      statusLine("plan_cost", { amount_minor: 1710, currency: "SEK" }),
      statusLine("plan_distance", { mil: 8.7 }),
    );
    expect(statusText(status, format("sv"), NOW)).toBe("Laddningen väntar till planerad start kl. 22:30 · 16,6 kWh · 17,1 kr · 8,7 mil");
    expect(statusText(status, format("en"), NOW)).toBe("Charging waits for the planned start at 22:30 · 16.6 kWh · 17.1 kr · 87 km");
  });

  it("words waiting on history as waiting for the weekday's prices, the saving and the weeks, in every language", () => {
    const waiting = block(statusLine("waiting_for_history", { weekday: 7, percent: 30, weeks: 4 }));
    expect(statusText(waiting, format("en"), NOW)).toBe(
      "Waiting for Sunday's prices, which have been 30 % cheaper over the last 4 weeks.",
    );
    expect(statusText(waiting, format("sv"), NOW)).toBe(
      "Väntar på priserna för söndag, som de senaste 4 veckorna varit 30 % billigare.",
    );
    expect(statusText(waiting, format("nb"), NOW)).toBe(
      "Venter på prisene for søndag, som de siste 4 ukene har vært 30 % billigere.",
    );
    expect(statusText(waiting, format("da"), NOW)).toBe(
      "Venter på priserne for søndag, som de seneste 4 uger har været 30 % billigere.",
    );
    expect(statusText(waiting, format("fi"), NOW)).toBe(
      "Odotetaan sunnuntain hintoja, jotka ovat olleet viimeiset 4 viikkoa 30 % halvempia.",
    );
  });

  it("says when the weekday's prices come, from the planning record's publication time while it is ahead", () => {
    const waiting = block(statusLine("waiting_for_history", { weekday: 4, percent: 41, weeks: 4 }));
    const ahead = "2026-09-22T11:00:00+00:00";
    expect(statusText(waiting, format("sv"), NOW, ahead)).toBe(
      "Väntar på priserna för torsdag (kl. 13:00), som de senaste 4 veckorna varit 41 % billigare.",
    );
    expect(statusText(waiting, format("en"), NOW, ahead)).toBe(
      "Waiting for Thursday's prices (at 13:00), which have been 41 % cheaper over the last 4 weeks.",
    );
    for (const without of [null, "2026-09-22T07:59:00+00:00", "not a time"]) {
      expect(statusText(waiting, format("sv"), NOW, without)).toBe(
        "Väntar på priserna för torsdag, som de senaste 4 veckorna varit 41 % billigare.",
      );
      expect(statusText(waiting, format("en"), NOW, without)).toBe(
        "Waiting for Thursday's prices, which have been 41 % cheaper over the last 4 weeks.",
      );
    }
    // With no zone to read the time in, the time is left out rather than shown in another zone.
    expect(statusText(waiting, format("en", ""), NOW, ahead)).toBe(
      "Waiting for Thursday's prices, which have been 41 % cheaper over the last 4 weeks.",
    );
  });

  it("names the weekday of the market's own week, whatever the card's zone", () => {
    const monday = block(statusLine("waiting_for_history", { weekday: 1, percent: 12, weeks: 3 }));
    expect(statusText(monday, format("en", "Pacific/Auckland"), NOW)).toBe(
      "Waiting for Monday's prices, which have been 12 % cheaper over the last 3 weeks.",
    );
  });

  it("says the plain fact when the composer left a number out, never a placeholder", () => {
    for (const params of [
      { weekday: null, percent: 30, weeks: 4 },
      { weekday: 7, percent: null, weeks: 4 },
      { weekday: 7, percent: 30, weeks: null },
      { weekday: 9, percent: 30, weeks: 4 },
    ]) {
      const text = statusText(block(statusLine("waiting_for_history", params)), format("en"), NOW);
      expect(text).toBe("Waiting for hours that usually cost less, will plan then.");
    }
  });

  it("says nothing for an idle block", () => {
    expect(statusText(block(), format("en"), NOW)).toBeNull();
    expect(statusText(null, format("en"), NOW)).toBeNull();
  });

  it("words charging now with and without an end, and never invents one", () => {
    const open = block(statusLine("charging_now"));
    expect(statusText(open, format("sv"), NOW)).toBe("Laddar nu.");
    expect(statusText(open, format("en"), NOW)).toBe("Charging now.");
    const bounded = block(statusLine("charging_now", { until: "2026-09-22T09:00:00+00:00" }));
    expect(statusText(bounded, format("sv"), NOW)).toBe("Laddar nu; schemalagd till 11:00.");
    expect(statusText(bounded, format("en", ""), NOW)).toBe("Charging now.");
  });

  it("formats money from the minor unit and currency, in the market's unit only for its own currency", () => {
    const own = block(statusLine("plan_cost", { amount_minor: 0, currency: "SEK" }));
    expect(statusText(own, format("en"), NOW)).toBe("0 kr");
    const other = block(statusLine("plan_cost", { amount_minor: 1234, currency: "EUR" }));
    expect(statusText(other, format("sv"), NOW)).toBe("12,34 EUR");
  });

  it("says a target charge waits for the car to report its new level, in every language", () => {
    const waiting = block(statusLine("waiting_for_vehicle_update"));
    expect(statusText(waiting, format("en"), NOW)).toBe("Waiting for the car to report its new level after the charge.");
    expect(statusText(waiting, format("sv"), NOW)).toBe("Väntar på att bilen rapporterar sin nya laddnivå efter laddningen.");
    for (const language of ["da", "fi", "nb"] as const) {
      const text = statusText(waiting, format(language), NOW) ?? "";
      expect(text.length).toBeGreaterThan(10);
      expect(text).not.toBe(statusText(waiting, format("en"), NOW));
    }
  });

  it("says SpotNav started the charge in a refusing car, and what to do when it still refuses", () => {
    const started = block(statusLine("waiting_for_tomorrow", {}), statusLine("car_start_made", {}));
    expect(statusText(started, format("sv"), NOW)).toContain("Bilen tog inte emot ström; SpotNav startade laddningen i bilen");
    expect(issuesOf({ ...started, tone: "normal" }, "en")).toEqual([]);
    const refuses = {
      tone: "notice",
      lines: [statusLine("car_refuses", { soc_percent: 65, target: 80, since: "2026-11-24T03:07:00+00:00" })],
    } as unknown as Status;
    const [issue] = issuesOf(refuses, "sv");
    expect(issue?.code).toBe("car_refuses");
    expect(issueText("sv", issue!)).toBe("Bilen tar inte emot ström vid 65 % fast målet är 80 %. Starta laddningen i bilens app.");
    expect(issueText("en", issuesOf(refuses, "en")[0]!)).toBe(
      "The car is not taking current at 65 % though the target is 80 %. Start the charge in the car's app.",
    );
    const unknown = { tone: "notice", lines: [statusLine("car_refuses", { soc_percent: null, target: 80, since: null })] } as unknown as Status;
    expect(issueText("en", issuesOf(unknown, "en")[0]!)).toBe(
      "The car is not taking current though the target is not reached. Start the charge in the car's app.",
    );
    for (const language of ["da", "de", "es", "fi", "fr", "nb", "nl"] as const) {
      const text = issueText(language, issuesOf(refuses, language)[0]!);
      expect(text).toContain("65");
      expect(text).not.toMatch(/\{\w+\}/u);
    }
  });

  it("says the car stopped the charge by itself, when the plan charges it again and that Start charges it now", () => {
    const done = block(statusLine("car_ended_done", { until: "2026-11-28T23:00:00+00:00" }));
    expect(statusText(done, format("en"), NOW)).toMatch(
      /^The car stopped charging by itself\. The plan charges it again after midnight or once its level shows room; press Start to charge now\.$/,
    );
    expect(statusText(done, format("sv"), NOW)).toContain("tryck Starta");
    for (const language of ["da", "de", "es", "fi", "fr", "nb", "nl"] as const) {
      const text = statusText(done, format(language), NOW) ?? "";
      expect(text).not.toBe(statusText(done, format("en"), NOW));
      expect(text).not.toMatch(/\{\w+\}/u);
    }
  });

  it("says the car ended the charge at its level and the plan waits for the car's level", () => {
    const estimated = block(statusLine("car_ended_waiting", { soc_percent: 86.2, estimated: true }));
    expect(statusText(estimated, format("en"), NOW)).toMatch(
      /^The car ended the charge at ~86 % \(estimated\); waiting for the car's level\.?$/,
    );
    expect(statusText(estimated, format("sv"), NOW)).toMatch(
      /^Bilen avslutade laddningen vid ~86 % \(uppskattat\), väntar på bilens nivå\.?$/,
    );
    const read = block(statusLine("car_ended_waiting", { soc_percent: 43, estimated: false }));
    expect(statusText(read, format("sv"), NOW)).toMatch(/^Bilen avslutade laddningen vid 43 %, väntar på bilens nivå\.?$/);
    const unknown = block(statusLine("car_ended_waiting", { soc_percent: null, estimated: false }));
    expect(statusText(unknown, format("en"), NOW)).toMatch(/^The car ended the charge; waiting for the car's level\.?$/);
    for (const language of ["da", "fi", "nb"] as const) {
      const text = statusText(estimated, format(language), NOW) ?? "";
      expect(text).toContain("86");
      expect(text).not.toBe(statusText(estimated, format("en"), NOW));
    }
  });

  it("says a scheduled pause is the schedule's, beside a charge that runs anyway, in five languages", () => {
    const paused = block(statusLine("paused", { until: "2026-09-22T20:00:00+00:00" }), statusLine("charging_now", { until: null }));
    const words = (language: "en" | "sv" | "nb" | "da" | "fi") => statusText(paused, format(language), NOW) ?? "";
    expect(words("sv")).toBe("Schema pausat till 22:00 · Laddar nu.");
    expect(words("en")).toMatch(/^Schedule paused until 22:00 · /);
    expect(words("nb")).toMatch(/^Skjema pauset til 22:00 · /);
    expect(words("da")).toMatch(/^Skema sat på pause til 22\.00 · /);
    expect(words("fi")).toMatch(/^Aikataulu keskeytetty 22\.00 asti · /);
  });

  it("words nothing to charge, a pause and load balancing", () => {
    expect(statusText(block(statusLine("nothing_to_charge")), format("sv"), NOW)).toBe("Inget att ladda just nu.");
    expect(statusText(block(statusLine("paused", { until: null })), format("en"), NOW)).toBe("Schedule paused until you resume.");
    expect(statusText(block(statusLine("paused", { until: "2026-09-22T09:00:00+00:00" })), format("en"), NOW)).toBe(
      "Schedule paused until 11:00.",
    );
    expect(statusText(block(statusLine("load_balancing_limited", { limit_a: 10 })), format("en"), NOW)).toBe(
      "Charging is limited to 10 A by the site's load balancing.",
    );
    expect(statusText(block(statusLine("load_balancing_limited")), format("en"), NOW)).toBe(
      "Charging is limited by the site's load balancing right now.",
    );
  });

  it("says load balancing paused the plan's charge and when it is tried again, in every language", () => {
    // 02:30:22 UTC is 04:30 in Stockholm.
    const house = block(statusLine("balancing_paused", { retry_at: "2026-09-22T02:30:22+00:00", cause: "house_consumption" }));
    const battery = block(statusLine("balancing_paused", { retry_at: "2026-09-22T02:30:22+00:00", cause: "battery_shares_fuse" }));
    const room = block(statusLine("balancing_paused", { retry_at: null, cause: "house_consumption" }));
    expect(statusText(house, format("sv"), NOW)).toBe("Pausad – huset använder hela säkringen; försöker igen kl. 04:30");
    expect(statusText(battery, format("sv"), NOW)).toBe(
      "Pausad – hemmabatteriet laddar från nätet och fyller huvudsäkringen; försöker igen kl. 04:30",
    );
    expect(statusText(room, format("sv"), NOW)).toBe("Pausad – huset använder hela säkringen; försöker igen när det finns plats");
    expect(statusText(house, format("en"), NOW)).toBe("Paused – the house is using the whole fuse; trying again at 04:30");
    expect(statusText(room, format("en"), NOW)).toBe("Paused – the house is using the whole fuse; trying again when there is room");
    const all = ["sv", "en", "nb", "da", "fi", "de", "fr", "es", "nl"] as const;
    for (const language of all) {
      const words = (status: Status) =>
        statusText(status, { ...format("sv"), language } as unknown as ReturnType<typeof format>, NOW) ?? "";
      expect(words(house)).toMatch(/04[:.]30/);
      expect(words(battery)).toMatch(/04[:.]30/);
      expect(words(battery)).not.toBe(words(house));
      expect(words(room)).not.toMatch(/\{|04[:.]30/);
    }
  });

  it("names why load balancing holds the car below its plan, where the server knows", () => {
    const battery = block(statusLine("load_balancing_limited", { limit_a: 11, cause: "battery_shares_fuse" }));
    const house = block(statusLine("load_balancing_limited", { limit_a: 11, cause: "house_consumption" }));
    expect(statusText(battery, format("en"), NOW)).toBe(
      "The home battery charges from the grid and shares the main fuse: the car gets 11 A.",
    );
    expect(statusText(battery, format("sv"), NOW)).toBe(
      "Hemmabatteriet laddar från nätet och delar huvudsäkringen: bilen får 11 A.",
    );
    expect(statusText(house, format("en"), NOW)).toBe("House consumption limits the car to 11 A.");
    expect(statusText(house, format("sv"), NOW)).toBe("Hushållets förbrukning begränsar bilen till 11 A.");
    // An unknown cause keeps the plain wording, and the issue list words the cause too.
    const unknown = block(statusLine("load_balancing_limited", { limit_a: 11, cause: "something_new" }));
    expect(statusText(unknown, format("en"), NOW)).toBe("Charging is limited to 11 A by the site's load balancing.");
    expect(issueText("en", issuesOf(battery, "en")[0]!)).toBe(
      "The home battery charges from the grid and shares the main fuse: the car gets 11 A.",
    );
  });

  it("names a DC charger's current as the power it is written as, in every language", () => {
    // A charger given a power (`current_range.kw_per_a`): 2.17 A per phase at 0.6928 kW per ampere is 1.5 kW.
    const dc = { ...format("en"), kwPerA: 0.6928 };
    const lost = block(statusLine("load_balancing_limited", { limit_a: 2.17, cause: "measurement_lost" }));
    expect(statusText(lost, dc, NOW)).toBe(
      "The site's meter has no fresh reading: load balancing holds the car at its minimum of 1.5 kW until it is back.",
    );
    const limited = block(statusLine("load_balancing_limited", { limit_a: 10 }));
    expect(statusText(limited, dc, NOW)).toBe("Charging is limited to 6.9 kW by the site's load balancing.");
    expect(issueText("en", issuesOf(limited, "en", undefined, dc)[0]!)).toBe(
      "Charging is limited to 6.9 kW by the site's load balancing.",
    );
    const held = block(statusLine("import_target_held", { limit_a: 3, target_kw: 5, hour_kw: 4.2, set_kw: 5 }));
    expect(statusText(held, dc, NOW)).toContain("2.1 kW");
    const solar = block(statusLine("solar_charging", { requested_a: 4 }));
    expect(statusText(solar, dc, NOW)).toBe("Solar · charging 2.8 kW from surplus");
    const all = ["sv", "en", "nb", "da", "fi", "de", "fr", "es", "nl"] as const;
    for (const language of all) {
      const words = statusText(lost, { ...format("sv"), language, kwPerA: 0.6928 } as unknown as ReturnType<typeof format>, NOW) ?? "";
      expect(words).toMatch(/1[.,]5\s?kW/);
      expect(words).not.toMatch(/\d\s?A\b/);
    }
  });

  it("says the car is held at its minimum while the site's measurement is lost", () => {
    const lost = block(statusLine("load_balancing_limited", { limit_a: 6, cause: "measurement_lost" }));
    expect(statusText(lost, format("en"), NOW)).toBe(
      "The site's meter has no fresh reading: load balancing holds the car at its minimum of 6 A until it is back.",
    );
    expect(statusText(lost, format("sv"), NOW)).toBe(
      "Anläggningens mätare ger inga aktuella värden: lastbalanseringen håller bilen på sin lägsta ström, 6 A, tills mätningen är tillbaka.",
    );
    expect(issueText("en", issuesOf(lost, "en")[0]!)).toBe(statusText(lost, format("en"), NOW));
  });

  it("words solar and hybrid, with the window in the market's clock", () => {
    expect(statusText(block(statusLine("solar_charging", { requested_a: 8 })), format("en"), NOW)).toBe(
      "Solar · charging 8 A from surplus",
    );
    expect(statusText(block(statusLine("solar_waiting_for_sun")), format("sv"), NOW)).toBe("Sol · väntar på sol");
    // On the one phase the sun switched to: the power is the current on that phase (12.5 A x 230 V).
    const onePhase = block(statusLine("solar_charging_one_phase", { requested_a: 12.5 }));
    expect(statusText(onePhase, format("en"), NOW)).toBe("Solar · 1 phase · 2.9 kW");
    expect(statusText(onePhase, format("sv"), NOW)).toBe("Sol · 1 fas · 2,9 kW");
    expect(statusText(block(statusLine("solar_charging_one_phase", { requested_a: null })), format("en"), NOW)).toBe(
      "Solar · charging on 1 phase",
    );
    const hybrid = block(
      statusLine("hybrid_grid", {
        grid_kwh: 20,
        credit_kwh: 4,
        window_start: "2026-09-22T10:15:00+00:00",
        window_end: "2026-09-22T13:15:00+00:00",
      }),
    );
    expect(statusText(hybrid, format("en"), NOW)).toBe("Hybrid · 20 kWh from grid 12:15–15:15, 4 kWh expected from sun");
  });

  it("says an empty charger on solar has no car, or the surplus there is for one", () => {
    expect(statusText(block(statusLine("solar_no_car")), format("sv"), NOW)).toBe("Sol · ingen bil inkopplad");
    expect(statusText(block(statusLine("solar_no_car_surplus", { surplus_kw: 4.23 })), format("sv"), NOW)).toBe(
      "Sol · överskott finns (4,2 kW)",
    );
    expect(statusText(block(statusLine("solar_no_car")), format("en"), NOW)).toBe("Solar · no car plugged in");
    expect(statusText(block(statusLine("solar_no_car_surplus", { surplus_kw: 4.23 })), format("en"), NOW)).toBe(
      "Solar · surplus available (4.2 kW)",
    );
    expect(statusText(block(statusLine("solar_no_car_surplus", { surplus_kw: null })), format("sv"), NOW)).toBe(
      "Sol · överskott finns",
    );
    for (const language of ["sv", "en", "da", "nb", "fi"] as const) {
      for (const line of [statusLine("solar_no_car"), statusLine("solar_no_car_surplus", { surplus_kw: null })]) {
        const text = statusText(block(line), format(language), NOW) ?? "";
        expect(text).not.toBe("");
        expect(text).not.toContain("{");
      }
      const shown = statusText(block(statusLine("solar_no_car_surplus", { surplus_kw: 4.23 })), format(language), NOW) ?? "";
      expect(shown).toMatch(/\(4[.,]2 kW\)$/);
    }
  });

  it("shows the price wait after a strategy headline", () => {
    const waiting = block(
      statusLine("hybrid_grid", { grid_kwh: 20, credit_kwh: 4, window_start: null, window_end: null }),
      statusLine("waiting_for_publication", { publication_at: "2026-09-22T11:00:00+00:00" }),
    );
    const text = statusText(waiting, format("en"), NOW) ?? "";
    expect(text.startsWith("Hybrid · 20 kWh from grid")).toBe(true);
    expect(text).toContain(" · ");
    expect(text.toLowerCase()).toContain("13:00");
  });

  it("holds no precedence of its own: the card's old judgement code is gone", () => {
    const model = readFileSync(join(__dirname, "..", "src", "model.ts"), "utf8");
    for (const gone of ["statusSentence", "strategyStatusSentence", "issuesFor", "isNormalHorizonGap", "PLANNING_REASON_CLASS"]) {
      expect(model, gone).not.toContain(gone);
    }
  });
});
