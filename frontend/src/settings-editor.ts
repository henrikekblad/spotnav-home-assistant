// The three focused planning editors as standards-based controls (`input type="range"`, `"time"`,
// `"checkbox"`; no private Home Assistant components). One module for each resting trigger and the
// dialog body it opens. Nothing here talks to the backend or judges a value; `settings.ts` and the
// card own every judgement and request.

import { ageSentence as sharedAgeSentence } from "./vehicle-line";
import { departureDayLabel, energyAmount, formatFixed, formatNumber, percentAmount } from "./format";
import { pluralForm, translate, type Language, type TranslationKey } from "./i18n";
import {
  CURRENT_SLIDER_STEP_A,
  ENERGY_SLIDER_MIN_KWH,
  ENERGY_SLIDER_STEP_KWH,
  TARGET_PERCENT_MAX,
  TARGET_PERCENT_MIN,
  currentText,
  energyFillTop,
  energySliderMaximum,
  nominalPowerKw,
  type CurrentRange,
  type DepartureDays,
  type SettingsEditorKind,
  type SettingsFormValues,
} from "./settings";
import { VISUAL_CLASSES as C, summaryValueClass } from "./visual-styles";
import { settingRow } from "./value-editors";
import { infoButton, type InfoButton } from "./info-button";
import { floorSegment, placeMarks, targetTicks } from "./percent-slider";
import { aboveLimit, chargeCeiling, effectiveTarget, targetCeiling, targetNeedKwh } from "./target-need";
import type { DepartureCalendarBlock, Soc, Vehicle } from "./validate";
import { element } from "./dom";

export interface SettingsEditorForm {
  kind: SettingsEditorKind;
  readOnly: boolean;
  values: SettingsFormValues;
  energyReadOnly: boolean;
  /** Whether the record has `fill_to_limit`, so the kWh slider's last step can be "Fill". */
  fillSupported?: boolean;
  /** Each car's own target (the same at every charger): choosing a car in the target mode shows its own. */
  vehicleTargets?: Readonly<Record<string, number>>;
  /**
   * The phases a charge uses (the record's `phases`, which the server fills in as the effective count): it
   * names the nominal power the draft current gives. Read-only; `null` means unknown.
   */
  phases: number | null;
  /** `"vehicle"` when the planned vehicle's onboard charger, not the charger's wiring, sets `phases`. */
  limitedBy?: "vehicle" | null;
  currentRange: CurrentRange;
  conflict: number | null;
  /**
   * The state of charge a target is planned against, from the last accepted dashboard (`null` when no
   * charge-level source resolves). It drives the Plan popover's target mode only.
   */
  soc: Soc | null;
  vehicles: readonly Vehicle[];
  /**
   * The car the charger plans for (the identified car, else the target car), by name: the Plan popover's
   * title names it in energy mode, where no car is chosen. `null` or absent when no car is known.
   */
  plannedVehicleName?: string | null;
  /**
   * The charger plans for a guest car: the Plan dialog has no car target, level, fill, minimum level or charge
   * limit, only the guest's kWh (its car row says "Guest car"). Absent or `false` otherwise.
   */
  guest?: boolean;
  /**
   * What the departure date picker offers (today..+7 in the market's zone, and where a date starts), or
   * `null` while the zone is unknown: then a date can be seen and cleared but not chosen.
   */
  days?: DepartureDays | null;
  /** The charger's site has an import target: the Plan dialog asks what it does when the car cannot be ready. */
  importTarget?: boolean;
  /**
   * The departure calendar (`departure_calendar`): the calendars to choose from and what the plan made of the chosen
   * one. Absent or `null`: no calendar is offered.
   */
  calendar?: DepartureCalendarBlock | null;
  /** The departure the calendar made the plan's, as a local date and wall time in the market's zone, or `null`. */
  calendarDeparture?: { date: string; time: string } | null;
}

export interface SettingsEditorHandlers {
  onSave: (values: SettingsFormValues) => void;
  onCancel?: () => void;
  onReload: () => void;
  onReapply: (values: SettingsFormValues) => void;
  /**
   * The Plan popover's car, by name, whenever it changes: the one chosen in the Vehicle select (before it is
   * saved) in target mode, the planned car in energy mode, `null` when none is known. Called once on build.
   */
  onVehicleName?: (name: string | null) => void;
  /**
   * The Plan dialog's draft whenever it may have changed (once on build, then on every input), for the live preview
   * of what a Save would plan. Only an editable Plan dialog calls it; nothing is written.
   */
  onDraft?: (values: SettingsFormValues) => void;
}

export interface SettingsEditorBody {
  body: HTMLElement;
  values: () => SettingsFormValues;
  /** Where the Plan dialog's live preview is painted (`plan-preview.ts`); `null` for any other dialog. */
  preview: HTMLElement | null;
}

/**
 * One trigger's icon: a small path-only SVG built with `createElementNS`, `aria-hidden` because the
 * button's label carries the meaning.
 */
export function settingsIcon(doc: Document, kind: SettingsEditorKind): SVGElement {
  const ns = "http://www.w3.org/2000/svg";
  const svg = doc.createElementNS(ns, "svg") as SVGElement;
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "18");
  svg.setAttribute("height", "18");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  svg.classList.add(C.settingsIcon);
  const path = doc.createElementNS(ns, "path");
  if (kind === "energy") {
    path.setAttribute("d", "M3 8h15v8H3zM18 10h2v4h-2zM6 10h3v4H6z");
    path.setAttribute("fill", "currentColor");
  } else if (kind === "deadline") {
    path.setAttribute("d", "M12 4a8 8 0 1 0 0 16 8 8 0 0 0 0-16zm0 3v5l3 2");
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "2");
    path.setAttribute("stroke-linecap", "round");
  } else {
    path.setAttribute("d", "M13 2 4 14h6l-1 8 9-12h-6l1-8Z");
    path.setAttribute("fill", "currentColor");
  }
  svg.append(path);
  return svg;
}

/**
 * One resting trigger: icon, the value (`20 kWh`, `06:30`, `10 A`) and an accessible name that says
 * which field it is. No product name, phase value, revision or entity id belongs here.
 */
export function settingsTrigger(
  doc: Document,
  language: Language,
  kind: SettingsEditorKind,
  value: string,
): HTMLButtonElement {
  const button = doc.createElement("button") as HTMLButtonElement;
  button.type = "button";
  button.className = `${C.button} ${C.settingsTrigger}`;
  button.dataset["setting"] = kind;
  button.setAttribute(
    "aria-label",
    translate(language, `settings.${kind}.aria` as TranslationKey, { value }),
  );
  button.append(settingsIcon(doc, kind));
  button.append(element(doc, "span", C.settingsValue, value));
  return button;
}

function field(
  doc: Document,
  id: string,
  labelText: string,
  control: HTMLElement,
): HTMLElement {
  control.id = id;
  const wrapper = element(doc, "div", C.settingsField);
  const label = element(doc, "label", C.settingsLabel, labelText);
  label.setAttribute("for", id);
  wrapper.append(label, control);
  return wrapper;
}

function checkboxField(doc: Document, id: string, labelText: string, control: HTMLInputElement): HTMLElement {
  control.id = id;
  const wrapper = element(doc, "div", C.settingsCheckRow);
  const label = element(doc, "label", C.settingsLabel, labelText);
  label.setAttribute("for", id);
  wrapper.append(control, label);
  return wrapper;
}

function rangeInput(
  doc: Document,
  options: { min: number; max: number; step: number; value: number; label: string },
): HTMLInputElement {
  const input = doc.createElement("input") as HTMLInputElement;
  input.type = "range";
  input.className = C.settingsSlider;
  input.min = String(options.min);
  input.max = String(options.max);
  input.step = String(options.step);
  input.value = String(options.value);
  input.setAttribute("aria-label", options.label);
  return input;
}

/**
 * The value the energy editor states on its label row: a slider amount with one decimal (`20.0 kWh`), a
 * stored amount off the half-kWh step exactly (`7.3 kWh`, `20.25 kWh`), "Not set" for none.
 */
function energyRowValue(language: Language, value: number): string {
  if (!Number.isFinite(value)) {
    return translate(language, "settings.energy.unset");
  }
  const tenths = Math.abs(value * 10 - Math.round(value * 10)) < 1e-9;
  return `${tenths ? formatFixed(language, value, 1) : formatNumber(language, value, 3)} kWh`;
}

/** The slider's step nearest a value, within its own interval (its minimum for no value). */
function nearestStep(value: number, minimum: number, step: number, maximum: number): number {
  if (!Number.isFinite(value)) {
    return minimum;
  }
  const at = minimum + Math.round((value - minimum) / step) * step;
  const top = minimum + Math.floor((maximum - minimum) / step + 1e-9) * step;
  return Math.min(top, Math.max(minimum, at));
}

/**
 * A field whose only control is its slider (the requested energy, the charge target,
 * the planned current), as the app draws it:
 * the label and the value the slider stands for share one row, the value at its end, and the slider takes
 * the full width under them, in a track a mark can be drawn on. The slider opens at the step nearest
 * `value`; the caller keeps the exact value and writes the text with `show`.
 */
function sliderRow(
  doc: Document,
  options: {
    id: string;
    labelText: string;
    sliderLabel: string;
    minimum: number;
    step: number;
    maximum: number;
    value: number;
    readOnly: boolean;
    /** The value text's `data-part`. */
    part: string;
  },
): { group: HTMLElement; slider: HTMLInputElement; track: HTMLElement; show: (text: string) => void } {
  const slider = rangeInput(doc, {
    min: options.minimum,
    max: options.maximum,
    step: options.step,
    value: options.minimum,
    label: options.sliderLabel,
  });
  slider.id = options.id;
  slider.value = String(nearestStep(options.value, options.minimum, options.step, options.maximum));
  slider.disabled = options.readOnly;
  const label = element(doc, "label", C.settingsLabel, options.labelText);
  label.id = `${options.id}-label`;
  label.setAttribute("for", options.id);
  const amount = element(doc, "span", C.settingsAmount);
  amount.dataset["part"] = options.part;
  const head = element(doc, "div", C.settingsHead);
  head.append(label, amount);
  const track = element(doc, "div", C.settingsTrack);
  track.append(slider);
  const group = element(doc, "div", C.settingsField);
  group.setAttribute("role", "group");
  group.setAttribute("aria-labelledby", label.id);
  group.append(head, track);
  const show = (text: string): void => {
    amount.textContent = text;
    slider.setAttribute("aria-valuetext", text);
  };
  return { group, slider, track, show };
}

/**
 * The body of one focused editor: owned fields only (energy one, deadline three, current one). A
 * read-only form (non-administrator, or energy while the driver is target-SoC) has no Save at all.
 */
export function settingsEditorBody(
  doc: Document,
  language: Language,
  form: SettingsEditorForm,
  handlers: SettingsEditorHandlers,
  idPrefix: string,
): SettingsEditorBody {
  const body = element(doc, "div");
  const introKey = `settings.${form.kind}.intro` as TranslationKey;
  body.append(element(doc, "p", `${C.muted} ${C.dialogIntro}`, translate(language, introKey)));
  if (form.readOnly) {
    body.append(element(doc, "p", C.settingsReadOnly, translate(language, "settings.readOnly")));
  }

  const values: SettingsFormValues = { ...form.values };
  // The requested energy exactly as stored, until the slider moves: the energy editor has no number field,
  // so an amount off the slider's step (`7.3` from the app) is kept as it is by a Save that does not move it.
  let energyValue = form.values.energy;
  const enabledInput = doc.createElement("input") as HTMLInputElement;
  enabledInput.type = "checkbox";
  enabledInput.className = C.settingsInput;
  enabledInput.checked = form.values.deadlineEnabled;
  const timeInput = doc.createElement("input") as HTMLInputElement;
  timeInput.type = "time";
  timeInput.className = C.settingsInput;
  timeInput.value = form.values.deadlineTime;
  const dateInput = doc.createElement("input") as HTMLInputElement;
  dateInput.type = "date";
  dateInput.className = C.settingsInput;
  if (form.days != null) {
    dateInput.min = form.days.today;
    dateInput.max = form.days.max;
  }
  dateInput.value = form.values.departureDate;
  // The planned current exactly as stored, until its slider moves: like the energy, it has no number field,
  // and a Save that does not move it keeps it as it is. (The charge periods are a charger setting.)
  let currentValue = form.values.current;
  const storedNumber = (text: string): number => {
    const trimmed = text.trim();
    return trimmed === "" ? Number.NaN : Number(trimmed.replace(",", "."));
  };

  const appendEnergy = (into: HTMLElement = body): void => {
    if (form.energyReadOnly && form.kind !== "plan") {
      // The same stored amount the resting row states, spelled the same way; the exact machine text
      // stays on the dataset.
      const machine = form.values.energy.trim();
      const amount = machine === "" ? Number.NaN : Number(machine);
      const readOnlyValue = element(
        doc,
        "p",
        C.settingsReadOnly,
        Number.isFinite(amount) ? energyAmount(language, amount) : form.values.energy,
      );
      readOnlyValue.dataset["energy"] = form.values.energy;
      into.append(readOnlyValue);
      into.append(element(doc, "p", C.settingsNote, translate(language, "settings.energy.targetSoc")));
      return;
    }
    // The battery's room, when the dashboard states it: a "full" mark on the track, a top past it (twice the
    // room, at least 30 kWh, never past the battery to the car's limit) and a last step that is "Fill". A guest
    // car's is never known.
    const soc = form.guest === true ? null : (form.soc ?? null);
    const room = soc?.room_kwh ?? null;
    const top = soc === null ? null : energyFillTop(soc);
    const fillable = top !== null && form.fillSupported === true;
    let fill = values.fill;
    const limit = soc?.vehicle_max_percent ?? null;
    const limitText =
      limit !== null && chargeCeiling(limit) < 100
        ? translate(language, "settings.energy.limitSuffix", { percent: formatNumber(language, chargeCeiling(limit), 0) })
        : "";
    const id = `${idPrefix}-energy`;
    const roomHelp = element(doc, "p", C.settingsNote);
    roomHelp.id = `${id}-room`;
    roomHelp.dataset["note"] = "energy-room";
    roomHelp.hidden = true;
    const fullMark = element(doc, "span", C.settingsFullMark, translate(language, "settings.energy.fullMark"));
    fullMark.dataset["part"] = "full-mark";
    fullMark.setAttribute("aria-hidden", "true");
    fullMark.hidden = true;
    const atFill = (): boolean => fillable && fill;
    const minimum = ENERGY_SLIDER_MIN_KWH;
    const stored = (): number => {
      const text = energyValue.trim();
      return text === "" ? Number.NaN : Number(text.replace(",", "."));
    };

    // Where the slider stands on opening: the last step for a stored Fill, else the step nearest the stored
    // amount, on a track that reaches a stored amount above its ordinary top. Moving it never shrinks that.
    const opensFilled = atFill() && top !== null;
    const maximum = opensFilled ? top : energySliderMaximum(stored(), top);
    const row = sliderRow(doc, {
      id,
      labelText: translate(language, "settings.energy.label"),
      // The slider's own range, its top the Fill top (or a stored amount above it) rather than 100 kWh.
      sliderLabel: translate(language, "settings.energy.slider", {
        min: formatNumber(language, minimum, 1),
        max: formatNumber(language, maximum, 1),
      }),
      minimum,
      step: ENERGY_SLIDER_STEP_KWH,
      maximum,
      value: opensFilled ? top : stored(),
      readOnly: form.readOnly,
      part: "energy-value",
    });
    const { slider } = row;
    slider.setAttribute("aria-describedby", roomHelp.id);
    row.track.append(fullMark);

    /** The value text, its accessible copy, the "full" mark and the line under the slider. */
    const describe = (): void => {
      const filling = atFill();
      row.show(filling ? translate(language, "settings.energy.fill") : energyRowValue(language, stored()));
      if (room === null || top === null) {
        fullMark.hidden = true;
        roomHelp.hidden = true;
        return;
      }
      const maximum = Number(slider.max);
      const at = maximum > minimum ? Math.min(1, Math.max(0, (room - minimum) / (maximum - minimum))) : 0;
      fullMark.style.setProperty("--spotnav-mark", String(at));
      fullMark.hidden = false;
      const kwh = formatNumber(language, room, 1);
      roomHelp.textContent = filling
        ? translate(language, "settings.energy.fillHelp", { kwh, limit: limitText })
        : translate(language, "settings.energy.roomHelp", { kwh, limit: limitText });
      roomHelp.hidden = false;
    };

    slider.addEventListener("input", () => {
      const value = Number(slider.value);
      // The last step of a slider whose top is the ordinary one (not a stored amount drawn above it).
      fill = top !== null && Number(slider.max) === top && value >= top - 1e-9;
      values.fill = fill;
      energyValue = slider.value;
      describe();
    });
    into.append(row.group, roomHelp);
    describe();
  };

  /**
   * The departure day below the time: "Every day" (no date) or "On a date" (up to seven days ahead). Choosing
   * the date starts at the next occurrence of the time. Appended to `into`.
   */
  const appendDate = (into: HTMLElement): void => {
    const days = form.days ?? null;
    const weekdays = weekdayGroup();
    if (days === null && dateInput.value === "") {
      into.append(weekdays);
      return;
    }
    const group = element(doc, "fieldset", C.siteFieldset);
    group.dataset["part"] = "departure-date";
    group.append(element(doc, "legend", C.siteLegend, translate(language, "settings.deadline.date")));
    const radioName = `${idPrefix}-departure-day`;
    const dailyRadio = doc.createElement("input") as HTMLInputElement;
    const dateRadio = doc.createElement("input") as HTMLInputElement;
    const choice = (radio: HTMLInputElement, value: string, labelKey: TranslationKey): HTMLElement => {
      radio.type = "radio";
      radio.name = radioName;
      radio.value = value;
      radio.disabled = form.readOnly;
      const label = element(doc, "label", C.siteChoice);
      label.append(radio, doc.createTextNode(translate(language, labelKey)));
      return label;
    };
    dailyRadio.dataset["departureDay"] = "daily";
    dateRadio.dataset["departureDay"] = "date";
    dateRadio.checked = dateInput.value !== "";
    dailyRadio.checked = !dateRadio.checked;
    // The date field sits on the "On a date" row, right-aligned, and is shown only while that row is chosen.
    const dateRow = element(doc, "div");
    dateRow.dataset["part"] = "departure-date-row";
    dateRow.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap";
    dateRow.append(choice(dateRadio, "date", "settings.deadline.dateOn"), dateInput);
    group.append(choice(dailyRadio, "daily", "settings.deadline.dateDaily"), dateRow);
    dateInput.id = `${idPrefix}-deadline-date`;
    dateInput.setAttribute("aria-label", translate(language, "settings.deadline.dateOn"));
    const note = element(doc, "p", C.settingsNote);
    note.dataset["departureDateNote"] = "true";
    const help = element(doc, "p", C.settingsNote, translate(language, "settings.deadline.dateHelp"));
    help.dataset["departureDateHelp"] = "true";
    const dated = element(doc, "div");
    dated.dataset["part"] = "departure-date-picker";
    dated.append(note, help);
    const paint = (): void => {
      const value = dateInput.value;
      dated.hidden = !dateRadio.checked;
      dateInput.hidden = !dateRadio.checked;
      dateInput.disabled = form.readOnly || days === null;
      // A date that has gone by is ignored by planning and forgotten by the next save.
      const gone = days !== null && dateRadio.checked && value !== "" && value < days.today;
      note.hidden = !gone;
      note.textContent = gone ? translate(language, "settings.deadline.datePast") : "";
    };
    dateRadio.addEventListener("change", () => {
      if (dateRadio.checked && dateInput.value === "" && days !== null) {
        dateInput.value = days.nextOccurrence(timeInput.value);
      }
      paint();
    });
    dailyRadio.addEventListener("change", () => {
      if (dailyRadio.checked) {
        dateInput.value = "";
      }
      paint();
    });
    dateInput.addEventListener("input", paint);
    dateInput.addEventListener("change", paint);
    into.append(group, dated, weekdays);
    // The weekdays belong to the daily departure: a chosen date overrides them.
    const paintWeekdays = (): void => {
      weekdays.hidden = dateRadio.checked;
    };
    dateRadio.addEventListener("change", paintWeekdays);
    dailyRadio.addEventListener("change", paintWeekdays);
    paintWeekdays();
    paint();
  };

  /**
   * The departure calendar: one optional picker below the day. An event in it is that day's departure, and a target in
   * its text is the plan's; what the last plan made of it is said under the picker. Only where the backend has the
   * field and Home Assistant has a calendar (or one is chosen).
   */
  const appendCalendar = (into: HTMLElement): void => {
    const block = form.calendar ?? null;
    if (form.values.departureCalendar === undefined) {
      return;
    }
    if (block === null) {
      // Home Assistant has no calendar (and none is chosen): one note says where the departure could come from.
      const missing = element(doc, "p", C.settingsNote, translate(language, "settings.deadline.calendarMissing"));
      missing.dataset["note"] = "departure-calendar-missing";
      into.append(missing);
      return;
    }
    const chosen = form.values.departureCalendar;
    const group = element(doc, "div");
    group.dataset["part"] = "departure-calendar";
    calendarSelect = doc.createElement("select") as HTMLSelectElement;
    const select = calendarSelect;
    select.className = C.settingsInput;
    select.disabled = form.readOnly;
    const option = (value: string, label: string): void => {
      const item = doc.createElement("option") as HTMLOptionElement;
      item.value = value;
      item.textContent = label;
      select.append(item);
    };
    option("", translate(language, "settings.deadline.calendarNone"));
    for (const calendar of block.calendars) {
      option(calendar.entity_id, calendar.name);
    }
    if (chosen !== "" && !block.calendars.some((calendar) => calendar.entity_id === chosen)) {
      // A calendar that is gone stays chosen until the reader picks another: named by its id.
      option(chosen, chosen);
    }
    select.value = chosen;
    const note = element(doc, "p", C.settingsNote);
    note.dataset["note"] = "departure-calendar";
    note.setAttribute("aria-live", "polite");
    const help = element(doc, "p", C.settingsNote, translate(language, "settings.deadline.calendarHelp"));
    help.dataset["note"] = "departure-calendar-help";
    const helpInfo = infoButton(doc, language, help, `${idPrefix}-deadline-calendar-help`);
    // Whether the calendar alone decides: only where the backend has the field, and shown once a calendar is chosen.
    let onlyRow: HTMLElement | null = null;
    let onlyHelp: HTMLElement | null = null;
    let onlyInfo: InfoButton | null = null;
    if (form.values.departureCalendarOnly !== undefined) {
      calendarOnlyInput = doc.createElement("input") as HTMLInputElement;
      calendarOnlyInput.type = "checkbox";
      calendarOnlyInput.className = C.settingsInput;
      calendarOnlyInput.checked = form.values.departureCalendarOnly;
      calendarOnlyInput.disabled = form.readOnly;
      onlyRow = checkboxField(
        doc,
        `${idPrefix}-deadline-calendar-only`,
        translate(language, "settings.deadline.calendarOnly"),
        calendarOnlyInput,
      );
      onlyRow.dataset["part"] = "departure-calendar-only";
      onlyHelp = element(doc, "p", C.settingsNote, translate(language, "settings.deadline.calendarOnlyHelp"));
      onlyHelp.dataset["note"] = "departure-calendar-only-help";
      onlyInfo = infoButton(doc, language, onlyHelp, `${idPrefix}-deadline-calendar-only-help`);
      onlyRow.append(onlyInfo.button);
    }
    const paint = (): void => {
      syncCalendarOnly();
      const text = select.value !== "" && select.value === block.entity_id ? calendarNote(block) : "";
      note.textContent = text;
      note.hidden = text === "";
      if (onlyRow !== null && onlyInfo !== null) {
        onlyRow.hidden = select.value === "";
        if (select.value === "") {
          onlyInfo.collapse();
        }
      }
    };
    select.addEventListener("change", paint);
    calendarOnlyInput?.addEventListener("change", paint);
    const selectField = field(doc, `${idPrefix}-deadline-calendar`, translate(language, "settings.deadline.calendar"), select);
    // The info button sits beside the label, and the help it folds away goes under the picker.
    const selectLabel = selectField.querySelector("label");
    if (selectLabel !== null) {
      const head = element(doc, "div");
      head.style.cssText = "display:flex;align-items:center;justify-content:space-between;gap:8px";
      selectLabel.replaceWith(head);
      head.append(selectLabel, helpInfo.button);
    }
    group.append(selectField);
    if (onlyRow !== null && onlyHelp !== null) {
      group.append(onlyRow, onlyHelp);
    }
    group.append(note, help);
    into.append(group);
    paint();
  };

  /** What the last plan made of the chosen calendar, in a sentence, or `""` when there is nothing to say. */
  const calendarNote = (block: DepartureCalendarBlock): string => {
    switch (block.state) {
      case "used": {
        const at = form.calendarDeparture ?? null;
        if (at === null) {
          return "";
        }
        const day =
          departureDayLabel(language, at.date, form.days?.today ?? null, {
            today: translate(language, "settings.deadline.today"),
            tomorrow: translate(language, "settings.deadline.tomorrow"),
          }) ?? at.date;
        const when = `${day} ${at.time}`;
        const target =
          block.target_used === "percent" && block.target_percent !== null
            ? percentAmount(language, block.target_percent)
            : block.target_used === "kwh" && block.target_kwh !== null
              ? energyAmount(language, block.target_kwh)
              : null;
        const ignored = block.target_used === null && (block.target_percent !== null || block.target_kwh !== null);
        const line =
          target === null
            ? translate(language, "settings.deadline.calendarUsed", { when })
            : translate(language, "settings.deadline.calendarUsedTarget", { when, target });
        return ignored ? `${line} ${translate(language, "settings.deadline.calendarTargetIgnored")}` : line;
      }
      case "daily":
        return translate(language, "settings.deadline.calendarDaily");
      case "date":
        return translate(language, "settings.deadline.calendarDate");
      case "unavailable":
        return translate(language, "settings.deadline.calendarUnavailable");
      case "no_event":
        return translate(language, "settings.deadline.calendarNoEvent");
      default:
        return "";
    }
  };

  /** The weekdays a daily departure applies on: one toggle per day, Monday first, named in the card's language. */
  const weekdayChecks: HTMLInputElement[] = [];
  let calendarSelect: HTMLSelectElement | null = null;
  let calendarOnlyInput: HTMLInputElement | null = null;
  /** The weekdays and the date, and the departure time's label: they follow whether the calendar alone decides. */
  let dayControls: HTMLElement | null = null;
  let timeLabel: HTMLElement | null = null;
  /** Whether the calendar alone decides now: the box ticked with a calendar chosen. */
  const calendarAlone = (): boolean =>
    calendarOnlyInput !== null && calendarSelect !== null && calendarOnlyInput.checked && calendarSelect.value !== "";
  /** Hide the weekdays and the date while the calendar alone decides; the time is then only the fallback. */
  const syncCalendarOnly = (): void => {
    const alone = calendarAlone();
    if (dayControls !== null) {
      dayControls.hidden = alone;
    }
    if (timeLabel !== null) {
      timeLabel.textContent = translate(language, alone ? "settings.deadline.timeFallback" : "settings.deadline.time");
    }
  };
  const weekdayGroup = (): HTMLElement => {
    const group = element(doc, "fieldset", C.siteFieldset);
    group.dataset["part"] = "departure-weekdays";
    group.append(element(doc, "legend", C.siteLegend, translate(language, "settings.deadline.weekdays")));
    const chosen = new Set([...form.values.departureWeekdays].map(Number));
    const row = element(doc, "div");
    row.style.cssText = "display:flex;flex-wrap:wrap;gap:4px 12px";
    for (let day = 1; day <= 7; day += 1) {
      const check = doc.createElement("input") as HTMLInputElement;
      check.type = "checkbox";
      check.value = String(day);
      check.checked = chosen.has(day);
      check.disabled = form.readOnly;
      check.dataset["weekday"] = String(day);
      weekdayChecks.push(check);
      const label = element(doc, "label", C.siteChoice);
      label.append(check, doc.createTextNode(weekdayName(language, day)));
      row.append(label);
    }
    group.append(row, element(doc, "p", C.settingsNote, translate(language, "settings.deadline.weekdaysHelp")));
    return group;
  };

  const appendDeadline = (): void => {
    enabledInput.disabled = form.readOnly;
    timeInput.disabled = form.readOnly;
    body.append(
      checkboxField(doc, `${idPrefix}-deadline-enabled`, translate(language, "settings.deadline.enabled"), enabledInput),
    );
    // The departure (time and day) only exists while the deadline is on; off, the time is today.
    const departure = element(doc, "div");
    departure.dataset["part"] = "departure";
    const timeField = field(doc, `${idPrefix}-deadline-time`, translate(language, "settings.deadline.time"), timeInput);
    timeLabel = timeField.querySelector("label");
    departure.append(timeField);
    if (form.guest !== true) {
      // A guest leaves at the next occurrence of the time: the household's date, weekdays and calendar are not shown.
      dayControls = element(doc, "div");
      dayControls.dataset["part"] = "departure-day-controls";
      appendDate(dayControls);
      departure.append(dayControls);
      appendCalendar(departure);
    }
    departure.hidden = !enabledInput.checked;
    enabledInput.addEventListener("change", () => {
      departure.hidden = !enabledInput.checked;
    });
    body.append(departure);
  };

  // The phases a charge uses are not chosen here: the charger's wiring and the vehicle's onboard charger decide
  // them. The line beside the current says how many, with the power that gives, and why when the car limits it.
  const phasesLabel = (count: number): string =>
    translate(language, count === 1 ? "settings.phases.one" : "settings.phases.three");

  const appendCurrent = (): void => {
    // A charger given a power (a DC charger) is shown in kW: the stored value stays the current per phase it is
    // written from, and phases do not apply to it.
    const kwPerA = form.currentRange.kwPerA;
    const power = element(doc, "p", C.settingsPower);
    power.setAttribute("aria-live", "polite");
    const paintPower = (): void => {
      if (kwPerA !== undefined) {
        power.hidden = true;
        return;
      }
      const amps = storedNumber(currentValue);
      const phases = form.phases;
      const nominal = nominalPowerKw(amps, phases);
      power.dataset["phases"] = phases === null ? "" : String(phases);
      if (phases !== 1 && phases !== 3) {
        // A count this release does not know: no phases and no power are named.
        power.textContent = translate(language, "settings.current.powerUnknown");
        return;
      }
      power.textContent =
        nominal === null
          ? translate(language, "settings.phases.lineUnknown", { phases: phasesLabel(phases) })
          : translate(language, "settings.phases.line", {
              phases: phasesLabel(phases),
              power: formatNumber(language, nominal, 1),
            });
    };
    const currentRow = sliderRow(doc, {
      id: `${idPrefix}-current`,
      labelText: translate(language, kwPerA === undefined ? "settings.current.label" : "settings.current.labelPower"),
      sliderLabel:
        kwPerA === undefined
          ? translate(language, "settings.current.slider", {
              min: formatNumber(language, form.currentRange.minA, 0),
              max: formatNumber(language, form.currentRange.maxA, 0),
            })
          : translate(language, "settings.current.sliderPower", {
              min: formatNumber(language, form.currentRange.minA * kwPerA, 1),
              max: formatNumber(language, form.currentRange.maxA * kwPerA, 1),
            }),
      minimum: form.currentRange.minA,
      step: CURRENT_SLIDER_STEP_A,
      maximum: form.currentRange.maxA,
      value: storedNumber(currentValue),
      readOnly: form.readOnly,
      part: "current-value",
    });
    // The current as stored, exactly (`10 A`, a stored `80 A` outside the charger's range), or as the slider
    // sets it once moved.
    const showCurrent = (): void => {
      const amps = storedNumber(currentValue);
      currentRow.show(
        Number.isFinite(amps) ? currentText(language, amps, kwPerA, 3) : translate(language, "settings.value.unset"),
      );
    };
    currentRow.slider.addEventListener("input", () => {
      currentValue = currentRow.slider.value;
      showCurrent();
      paintPower();
    });
    showCurrent();
    body.append(currentRow.group);
    body.append(power);
    if (form.limitedBy === "vehicle" && kwPerA === undefined) {
      const reason = element(doc, "p", C.settingsNote, translate(language, "settings.phases.limitedByVehicle"));
      reason.dataset["part"] = "phases-reason";
      body.append(reason);
    }
    paintPower();
  };


  // What the plan is driven by: the target charge level, else the energy to add. The Charge by row toggles it.
  let socMode = form.values.driver === "target_soc";
  // The charge target exactly as stored (80 % for none), until its slider moves: like the energy, it has no
  // number field, and a target off the slider's step is kept as it is by a Save that does not move it.
  let targetValue = form.values.targetPercent === "" ? "80" : form.values.targetPercent;

  let vehicleSelect: HTMLSelectElement | null = null;

  /**
   * The car the popover is about now, by name: in target mode the one the Vehicle select shows (else the
   * record's or the resolved one, as a Save would write it), in energy mode the car the charger plans for.
   */
  const shownVehicleName = (): string | null => {
    const planned = form.plannedVehicleName ?? null;
    if (!socMode) {
      return planned;
    }
    const soc = form.soc;
    const picked = vehicleSelect === null ? "" : vehicleSelect.value;
    const id = picked !== "" ? picked : values.vehicleId !== "" ? values.vehicleId : (soc?.vehicle_id ?? "");
    if (id === "") {
      return planned;
    }
    const names = [
      soc?.vehicles.find((entry) => entry.id === id)?.name,
      soc?.vehicle_id === id ? soc.vehicle_name : null,
      form.vehicles.find((entry) => entry.id === id)?.name,
    ];
    return names.find((name): name is string => typeof name === "string" && name.trim() !== "") ?? null;
  };
  /** Tells the dialog which car the popover is about now (see `onVehicleName`). */
  const announceVehicle = (): void => handlers.onVehicleName?.(shownVehicleName());

  const socRow = (key: string, label: string, value: string): HTMLElement => {
    const row = element(doc, "div", C.capabilityItem);
    row.dataset["socRow"] = key;
    row.append(element(doc, "span", C.capabilityLabel, label), element(doc, "span", summaryValueClass(value), value));
    return row;
  };

  const ageSentence = (seconds: number): string => sharedAgeSentence(language, seconds);

  /**
   * The target mode's block: the vehicle, the slider with what is known about the charge, the energy
   * the target needs (recomputed as the slider moves) and what is missing.
   */
  const socBlock = (): HTMLElement => {
    const block = element(doc, "div");
    block.dataset["part"] = "soc";
    const soc = form.soc;
    const facts = element(doc, "p", C.settingsNote);
    facts.dataset["soc"] = "facts";
    const verdict = element(doc, "p", C.settingsNote);
    verdict.dataset["soc"] = "verdict";
    const need = element(doc, "div");

    const pickedVehicle = (): string => {
      const picked = vehicleSelect === null ? "" : (vehicleSelect as HTMLSelectElement).value;
      return picked !== "" ? picked : values.vehicleId !== "" ? values.vehicleId : (soc?.vehicle_id ?? "");
    };
    const percent = (value: number): string => percentAmount(language, value);

    const paint = (): void => {
      facts.replaceChildren();
      verdict.replaceChildren();
      need.replaceChildren();
      facts.hidden = verdict.hidden = true;
      if (soc === null) {
        nowMark.hidden = limitMark.hidden = true;
        arrangeMarks();
        return;
      }
      // The charge is the resolved vehicle's (the car the charger plans for); another vehicle picked here is not
      // at the charger and a Save does not make it so, so its need is unknown, never the other vehicle's number.
      const picked = pickedVehicle();
      const other = picked !== "" && picked !== (soc.vehicle_id ?? "");
      const own = other ? form.vehicles.find((entry) => entry.id === picked) : undefined;
      const now = other ? null : soc.value;
      const limit = other ? (own?.max_percent ?? null) : soc.vehicle_max_percent;
      // The highest SpotNav raises that limit to for a target above it; `null` when it cannot write it.
      const raiseMax = other ? (own?.charge_limit_range?.max ?? null) : soc.raise_max_percent;
      const capacity = other ? (own?.capacity_kwh ?? null) : soc.capacity_kwh;
      const draft = Number(targetValue.trim().replace(",", "."));
      const draftKnown = targetValue.trim() !== "" && Number.isFinite(draft);

      // One line, as short as it can be said: "Now 92 % · Charge limit 80 % · 8 min ago". An estimate is
      // "≈ 92 %" and always says how old the reading under it is; a reading says so once it is not fresh.
      const parts: string[] = [];
      if (now !== null) {
        const level = `${soc.estimated ? "\u2248 " : ""}${percent(now)}`;
        parts.push(translate(language, "settings.soc.factNow", { value: level }));
      }
      if (limit !== null && chargeCeiling(limit) < 100) {
        parts.push(translate(language, "settings.soc.factLimit", { value: percent(chargeCeiling(limit)) }));
      }
      if (now !== null && soc.age_s !== null && (soc.estimated || soc.age_s >= 90)) {
        parts.push(ageSentence(soc.age_s));
      }
      if (parts.length > 0) {
        // Each part kept whole: a line too long for a phone breaks between them, never inside one.
        parts.forEach((part, index) => {
          if (index > 0) {
            facts.append(doc.createTextNode(" \u00b7 "));
          }
          facts.append(element(doc, "span", C.settingsFact, part));
        });
        facts.dataset["estimated"] = String(soc.estimated);
        facts.hidden = false;
      }
      // The same two facts as ticks on the track, worded under it: "nu" (an estimate says so) and "gräns".
      const ticks = targetTicks(now, limit);
      nowMark.hidden = ticks.now === null;
      limitMark.hidden = ticks.limit === null;
      nowMark.style.setProperty("--spotnav-mark", String(ticks.now ?? 0));
      limitMark.style.setProperty("--spotnav-mark", String(ticks.limit ?? 0));
      nowMark.textContent = translate(language, soc.estimated ? "settings.soc.markNowEstimated" : "settings.soc.markNow");
      arrangeMarks();
      // As the app: a target already met says so and no "0.0 kWh" under it; one above the car's own limit says
      // SpotNav raises the limit for this charge, or, for a limit it cannot write, that the limit caps it; one at
      // the car's own limit says the charge ends there, once.
      let met = false;
      if (draftKnown) {
        const ceiling = targetCeiling(draft, limit, raiseMax);
        if (now !== null && effectiveTarget(draft, ceiling) <= now) {
          verdict.textContent = translate(language, "settings.soc.noNeed");
          verdict.dataset["verdict"] = "none";
          verdict.hidden = false;
          met = true;
        } else if (limit !== null && aboveLimit(draft, limit)) {
          const raised = raiseMax !== null;
          verdict.textContent = raised
            ? translate(language, "settings.soc.raiseLimit", {
                limit: percent(chargeCeiling(limit)),
                value: percent(effectiveTarget(draft, ceiling)),
              })
            : translate(language, "settings.soc.limitCaps", { limit: percent(chargeCeiling(limit)) });
          verdict.dataset["verdict"] = raised ? "raise" : "capped";
          verdict.hidden = false;
        } else if (limit !== null && effectiveTarget(draft, limit) === chargeCeiling(limit)) {
          verdict.textContent = translate(language, "settings.soc.toLimit", { value: percent(chargeCeiling(limit)) });
          verdict.dataset["verdict"] = "limit";
          verdict.hidden = false;
        }
      }

      let kwh: number | null = null;
      if (!other && draftKnown) {
        kwh =
          soc.target_percent !== null && draft === soc.target_percent && soc.need_kwh !== null
            ? soc.need_kwh
            : targetNeedKwh({
                soc: now,
                capacityKwh: capacity,
                targetPercent: draft,
                maxPercent: limit,
                raiseMaxPercent: raiseMax,
                efficiency: soc.efficiency,
              });
      }
      if (!met) {
        need.append(
          socRow(
            "need",
            translate(language, "settings.soc.need"),
            kwh === null ? translate(language, "settings.soc.unknown") : `${formatFixed(language, kwh, 1)} kWh`,
          ),
        );
      }
      if (other && (soc.vehicle_id ?? "") !== "") {
        // Whose target this is, and what a Save does with it: the picked car's own, the plan left as it is. With
        // no car planned for there is nothing to say: the picked one becomes the plan's.
        const note = element(doc, "p", C.settingsNote, translate(language, "settings.soc.needAfterVehicle"));
        note.dataset["soc"] = "other-vehicle";
        need.append(note);
      }
    };

    if (soc !== null) {
      if (soc.vehicles.length > 1) {
        const select = doc.createElement("select") as HTMLSelectElement;
        select.dataset["soc"] = "vehicle-choice";
        select.className = C.settingsInput;
        select.disabled = form.readOnly;
        const current = values.vehicleId !== "" ? values.vehicleId : (soc.vehicle_id ?? "");
        if (current === "") {
          // Only a prompt while no car is chosen: a target is always for a car, so "none" is never a choice.
          const none = doc.createElement("option") as HTMLOptionElement;
          none.value = "";
          none.disabled = true;
          none.textContent = translate(language, "settings.soc.vehicleUnknown");
          select.append(none);
        }
        for (const vehicle of soc.vehicles) {
          const option = doc.createElement("option") as HTMLOptionElement;
          option.value = vehicle.id;
          option.textContent = vehicle.name;
          select.append(option);
        }
        select.value = current;
        select.addEventListener("change", paint);
        select.addEventListener("change", announceVehicle);
        vehicleSelect = select;
        block.append(field(doc, `${idPrefix}-vehicle`, translate(language, "settings.soc.vehicle"), select));
      } else {
        block.append(
          socRow("vehicle", translate(language, "settings.soc.vehicle"), soc.vehicle_name ?? translate(language, "settings.soc.vehicleUnknown")),
        );
      }
      block.append(facts);
    }
    const storedTarget = (): number => {
      const text = targetValue.trim();
      return text === "" ? Number.NaN : Number(text.replace(",", "."));
    };
    const targetRow = sliderRow(doc, {
      id: `${idPrefix}-target`,
      labelText: translate(language, "settings.soc.target"),
      sliderLabel: translate(language, "settings.soc.slider"),
      minimum: TARGET_PERCENT_MIN,
      step: 1,
      maximum: TARGET_PERCENT_MAX,
      value: storedTarget(),
      readOnly: form.readOnly,
      part: "target-value",
    });
    // The car's minimum charge level on the track: 0 to it in a darker tone, "min 30 %" under that part.
    const floorPart = element(doc, "span", C.settingsFloorSegment);
    floorPart.setAttribute("aria-hidden", "true");
    const floorMark = element(doc, "span", `${C.settingsFullMark} ${C.settingsFloorMark}`);
    floorMark.dataset["part"] = "floor-mark";
    floorMark.setAttribute("aria-hidden", "true");
    // The level now and the car's limit: ticks like the kWh slider's "fullt", their words beside "min 30 %".
    const tickMark = (part: string, text: string): HTMLElement => {
      const node = element(doc, "span", C.settingsFullMark, text);
      node.dataset["part"] = part;
      node.setAttribute("aria-hidden", "true");
      node.hidden = true;
      return node;
    };
    const nowMark = tickMark("now-mark", translate(language, "settings.soc.markNow"));
    const limitMark = tickMark("limit-mark", translate(language, "settings.soc.markLimit"));
    targetRow.track.append(floorPart, floorMark, nowMark, limitMark);
    /**
     * The words under the track, as the app places them: each under its tick and inside the track, a word that
     * would touch another a line lower. Measured once the track is laid out; until then all on the first line.
     */
    const arrangeMarks = (): void => {
      const track = targetRow.track;
      const width = track.clientWidth;
      const shown = [floorMark, nowMark, limitMark].filter((node) => !node.hidden);
      const words = shown.map((node) => ({
        node,
        key: node.dataset["part"] ?? "",
        // The track's own inset: half a thumb at each end, as in the marks' `left`.
        center: 8 + (width - 16) * Number(node.style.getPropertyValue("--spotnav-mark") || "0"),
        width: node.offsetWidth,
      }));
      const measured = width > 0 && words.every((word) => word.width > 0);
      const placed = measured ? placeMarks(words, width, 6) : [];
      let lines = 1;
      for (const word of words) {
        const at = placed.find((entry) => entry.key === word.key);
        const level = at?.level ?? 0;
        const shift = at === undefined ? 0 : at.left - (word.center - word.width / 2);
        word.node.style.setProperty("--spotnav-mark-level", String(level));
        word.node.style.setProperty("--spotnav-mark-shift", `${Math.round(shift * 100) / 100}px`);
        lines = Math.max(lines, level + 1);
      }
      track.style.setProperty("--spotnav-mark-lines", String(lines));
    };
    if (typeof ResizeObserver !== "undefined") {
      new ResizeObserver(() => arrangeMarks()).observe(targetRow.track);
    }
    const showFloor = (): void => {
      const picked = pickedVehicle();
      const floor = form.vehicles.find((entry) => entry.id === picked)?.min_percent ?? null;
      const value = storedTarget();
      const segment = floorSegment(floor, Number.isFinite(value) ? value : null);
      floorPart.hidden = floorMark.hidden = segment === null;
      if (segment !== null) {
        floorPart.style.setProperty("--spotnav-mark", String(segment.end));
        floorMark.style.setProperty("--spotnav-mark", String(segment.label));
        floorMark.textContent = translate(language, "settings.soc.floorMark", {
          percent: formatNumber(language, segment.percent, 0),
        });
      }
      arrangeMarks();
    };
    // The target as stored, exactly (`80 %`, `80.5 %`), or as the slider sets it once moved.
    const showTarget = (): void => {
      const value = storedTarget();
      targetRow.show(Number.isFinite(value) ? `${formatNumber(language, value, 3)} %` : "");
      showFloor();
    };
    targetRow.slider.addEventListener("input", () => {
      targetValue = targetRow.slider.value;
      showTarget();
      paint();
    });
    showTarget();
    // The target follows the car: choosing another one shows the target it keeps here, when it has one.
    vehicleSelect?.addEventListener("change", () => {
      const kept = vehicleSelect === null ? undefined : form.vehicleTargets?.[vehicleSelect.value];
      if (kept !== undefined) {
        targetValue = String(kept);
        targetRow.slider.value = String(nearestStep(kept, TARGET_PERCENT_MIN, 1, TARGET_PERCENT_MAX));
        paint();
      }
      showTarget();
    });
    block.append(targetRow.group);
    if (soc !== null) {
      block.append(verdict, need);
      paint();
      if (soc.missing.includes("capacity")) {
        const note = element(doc, "p", C.settingsNote, translate(language, "settings.soc.capacityMissing"));
        note.dataset["soc"] = "capacity-missing";
        block.append(note);
      }
      if (soc.missing.includes("soc")) {
        const note = element(doc, "p", C.settingsNote, translate(language, "settings.soc.needSensor"));
        note.dataset["soc"] = "need-sensor";
        block.append(note);
      }
    }
    return block;
  };

  const appendMode = (): void => {
    // "Charge by", in the value-row style of the app: the label on the left, the mode in the accent colour on
    // the right. With two choices a tap toggles between them; nothing is written until Save. A target needs
    // a charge-level source, so without one (and a record not already on the target) the row is not there.
    const targetSaved = form.values.driver === "target_soc";
    const choosable = form.soc !== null || targetSaved;
    const modeText = (): string =>
      translate(language, socMode ? "settings.plan.mode.soc" : "settings.plan.mode.energy");
    let modeRow: HTMLElement | null = null;
    const paintRow = (): void => {
      if (modeRow === null) {
        return;
      }
      modeRow.dataset["mode"] = socMode ? "target_soc" : "manual_kwh";
      const value = modeRow.querySelector<HTMLElement>(`.${C.settingRowValue}`);
      if (value !== null) {
        value.textContent = modeText();
        if (value.tagName === "BUTTON") {
          value.setAttribute("aria-label", translate(language, "settings.row.changeable", { label, value: modeText() }));
        }
      }
    };
    const label = translate(language, "settings.plan.mode.legend");
    if (form.guest === true) {
      // A guest car is planned by kWh only: its car row in place of "Charge by", and nothing of a car below.
      socMode = false;
      body.append(socRow("vehicle", translate(language, "settings.soc.vehicle"), translate(language, "identify.guest")));
      const energyPart = element(doc, "div");
      energyPart.dataset["part"] = "energy";
      appendEnergy(energyPart);
      body.append(energyPart);
      announceVehicle();
      return;
    }
    if (choosable) {
      const [row] = settingRow(doc, {
        key: "charge_by",
        label,
        value: modeText(),
        ...(form.readOnly
          ? {}
          : {
              onTap: () => {
                socMode = !socMode;
                paintRow();
                paintMode();
                draftChanged();
              },
              changeableText: translate(language, "settings.row.changeable", { label, value: modeText() }),
            }),
      });
      modeRow = row!;
      modeRow.dataset["mode"] = socMode ? "target_soc" : "manual_kwh";
      body.append(modeRow);
    } else {
      socMode = false;
    }
    if (form.soc === null) {
      const note = element(doc, "p", C.settingsNote, translate(language, "settings.soc.needSensor"));
      note.dataset["soc"] = "need-sensor";
      body.append(note);
    }
    const energyPart = element(doc, "div");
    energyPart.dataset["part"] = "energy";
    appendEnergy(energyPart);
    // The target block is built the first time it is shown.
    let socPart: HTMLElement | null = null;
    body.append(energyPart);
    const paintMode = (): void => {
      energyPart.hidden = socMode;
      if (socMode && socPart === null) {
        socPart = socBlock();
        energyPart.after(socPart);
      }
      if (socPart !== null) {
        socPart.hidden = !socMode;
      }
      announceVehicle();
    };
    paintMode();
  };

  // The Plan dialog's draft, told whenever an input may have moved it (set below, once `read` exists).
  let draftChanged = (): void => {};

  /** "If the car cannot be ready in time": ask, release the target, or hold it (`if_not_ready`). */
  const ifNotReadyRadios: HTMLInputElement[] = [];
  const appendIfNotReady = (): void => {
    const shown = form.values.ifNotReady ?? "";
    if (form.importTarget !== true || shown === "") {
      return;
    }
    const group = element(doc, "fieldset", C.siteFieldset);
    group.dataset["part"] = "if-not-ready";
    group.append(element(doc, "legend", C.siteLegend, translate(language, "settings.ifNotReady")));
    for (const choice of ["ask", "release", "hold"] as const) {
      const radio = doc.createElement("input") as HTMLInputElement;
      radio.type = "radio";
      radio.name = `${idPrefix}-if-not-ready`;
      radio.value = choice;
      radio.checked = shown === choice;
      radio.disabled = form.readOnly;
      radio.addEventListener("change", () => draftChanged());
      ifNotReadyRadios.push(radio);
      // The same row as the departure's "Every day / On a date" choice above it.
      radio.id = `${idPrefix}-if-not-ready-${choice}`;
      const label = element(doc, "label", C.siteChoice);
      label.append(radio, doc.createTextNode(translate(language, `settings.ifNotReady.${choice}` as TranslationKey)));
      group.append(label);
    }
    body.querySelector<HTMLElement>("[data-part='departure']")?.append(group) ?? body.append(group);
  };

  if (form.kind === "plan") {
    appendMode();
    appendDeadline();
    appendIfNotReady();
    appendCurrent();
  } else if (form.kind === "energy") {
    appendEnergy();
  } else if (form.kind === "deadline") {
    appendDeadline();
  } else if (form.kind === "current") {
    appendCurrent();
  }

  const read = (): SettingsFormValues => {
    values.energy = energyValue;
    values.deadlineEnabled = enabledInput.checked;
    values.deadlineTime = timeInput.value;
    // The calendar alone decides: no date is sent, so none is kept behind the hidden control.
    values.departureDate = calendarAlone() ? "" : dateInput.value;
    if (weekdayChecks.length > 0) {
      values.departureWeekdays = weekdayChecks
        .filter((check) => check.checked)
        .map((check) => check.value)
        .join("");
    }
    values.current = currentValue;
    if (calendarSelect !== null) {
      values.departureCalendar = calendarSelect.value;
    }
    if (calendarOnlyInput !== null) {
      values.departureCalendarOnly = calendarOnlyInput.checked;
    }
    const chosenIfNotReady = ifNotReadyRadios.find((radio) => radio.checked);
    if (chosenIfNotReady !== undefined) {
      values.ifNotReady = chosenIfNotReady.value;
    }
    if (form.kind === "plan") {
      values.driver = socMode ? "target_soc" : "manual_kwh";
      values.targetPercent = targetValue;
      // The picked vehicle, else the record's, else the resolved one: the car a target-mode Save is for. The
      // plan's car is written as `target.vehicle_id` as it was; another car gets the target as its own
      // (`replacementFor`).
      const picked = vehicleSelect === null ? "" : (vehicleSelect as HTMLSelectElement).value;
      values.vehicleId = picked !== "" ? picked : values.vehicleId !== "" ? values.vehicleId : (form.soc?.vehicle_id ?? "");
    }
    return { ...values };
  };

  if (form.conflict !== null) {
    body.append(element(doc, "p", C.settingsConflict, translate(language, "settings.conflict.intro")));
  }

  // A read-only dialog, or an energy editor whose driver is target-SoC, has no Save.
  const editable =
    !form.readOnly && !(form.kind === "energy" && form.energyReadOnly);
  // The live preview: only where Save is, so only for whoever may plan.
  let preview: HTMLElement | null = null;
  const onDraft = handlers.onDraft;
  if (editable && form.kind === "plan" && onDraft !== undefined) {
    preview = element(doc, "div", C.planPreview);
    preview.hidden = true;
    preview.setAttribute("aria-live", "polite");
    body.append(preview);
    draftChanged = () => onDraft(read());
    body.addEventListener("input", draftChanged);
    body.addEventListener("change", draftChanged);
  }
  if (editable) {
    const actions = element(doc, "div", C.settingsActions);
    if (form.conflict === null) {
      const save = doc.createElement("button") as HTMLButtonElement;
      save.type = "button";
      save.className = `${C.button} ${C.settingsSave}`;
      save.textContent = translate(language, "settings.save");
      save.addEventListener("click", () => handlers.onSave(read()));
      const cancel = doc.createElement("button") as HTMLButtonElement;
      cancel.type = "button";
      cancel.className = C.button;
      cancel.dataset["action"] = "cancel";
      cancel.textContent = translate(language, "settings.cancel");
      cancel.addEventListener("click", () => handlers.onCancel?.());
      actions.append(save, cancel);
    } else {
      // A conflict offers only the two conflict choices: a plain Save would be built on the revision the
      // server already rejected, and only Reapply carries the server's updated base.
      const reapply = doc.createElement("button") as HTMLButtonElement;
      reapply.type = "button";
      reapply.className = `${C.button} ${C.settingsReapply}`;
      reapply.textContent = translate(language, "settings.reapply");
      reapply.addEventListener("click", () => handlers.onReapply(read()));
      const reload = doc.createElement("button") as HTMLButtonElement;
      reload.type = "button";
      reload.className = `${C.button} ${C.settingsReload}`;
      reload.textContent = translate(language, "settings.reload");
      reload.addEventListener("click", () => handlers.onReload());
      actions.append(reapply, reload);
    }
    body.append(actions);
  }
  draftChanged();

  return { body, values: read, preview };
}

/** A weekday's short name, Monday (1) to Sunday (7), in the card's language. */
function weekdayName(language: Language, day: number): string {
  try {
    // 2024-01-01 was a Monday.
    return new Intl.DateTimeFormat(language, { weekday: "short", timeZone: "UTC" }).format(
      new Date(Date.UTC(2024, 0, day)),
    );
  } catch {
    return String(day);
  }
}
