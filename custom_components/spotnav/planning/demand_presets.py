"""A capacity tariff's peak rules by area: what a demand-charge part written without them takes. Pure.

Where an area's households have exactly one kind of capacity tariff, its rules (the period a peak is measured over,
the least billed kW, a price step) are the country's, not the person's, so they are no setting: a part written
without its `peak` rules (`planning/auto_settings.py:DemandComponent`, the card's demand-charge editor never sends
them for a new part) takes the area's (`with_area_rules`). A part that states its rules keeps them. The price per kW
is the grid operator's and stays the person's to enter (`docs/prices.md`).

* **BE, Flanders' capaciteitstarief** (VREG): "de hoogste kwartierpiek van je elektriciteitsverbruik in een maand",
  at least 2.5 kW ("Die bijdrage komt overeen met een piek van 2,5 kW"),
  https://www.vlaamsenutsregulator.be/elektriciteit-en-aardgas/nettarieven/capaciteitstarief (read 2026-11-28). The
  bill charges the mean of the last 12 monthly peaks; a kW more in one month's peak costs the same as a twelfth of the
  yearly price for twelve months, so a part of `top_n` 1, all hours, 15 minutes, at least 2.5 kW, priced at the
  yearly price per kW / 12 per month, prices the next kW right. Wallonia and Brussels have no capacity tariff for
  households, so every Belgian household demand part is this one.
* **AT, the household Leistungspreis from 1 January 2027** (Systemnutzungsentgelte-Grundsätze, BGBl. II Nr.
  299/2026, §3(1) "basierend auf dem höchsten monatlichen Viertelstundenleistungswert"): the month's highest quarter
  hour. From 1 January to 30 November 2027 (each network area may move these dates up to 30 June 2028, §6(3b)) it is
  one uniform price per network area (§6(3a)), so no minimum and no step. After that the price splits at 10 kW
  ("für den 10 kW nicht übersteigenden Anteil", §6(2)) with at least 2 kW billed (§6(3) Z 2). The factor between the
  two prices is not in the regulation; E-Control's draft tariff regulation (SNE-T-V 2027 Begutachtungsentwurf) has
  1.5 in every network area (Burgenland 340/510, Wien 246/369, Vorarlberg 200/300 cent/kW/month). Press reports of a
  doubled price (factor 2) do not match the draft. So the AT rules here are those in force first (uniform, no
  minimum); `AT_FROM_SPLIT` is the later shape, applied by the person (or a later release) once the area's split date
  is known and the tariff regulation is final.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Final

from .auto_settings import DemandComponent

#: The rules each area's household capacity tariff bills by: `(period_min, min_kw, step_kw, step_factor)`.
AREA_PEAK_RULES: Final[dict[str, tuple[int, float, float | None, float]]] = {
    "BE": (15, 2.5, None, 1.0),
    "AT": (15, 0.0, None, 1.0),
}

#: Austria's household Leistungspreis once the price splits at 10 kW (from 1 December 2027 by default, by 30 June 2028
#: at the latest): at least 2 kW, the part above 10 kW at 1.5 times the price (E-Control's 2027 draft; unverified until
#: the tariff regulation is final).
AT_FROM_SPLIT: Final = (15, 2.0, 10.0, 1.5)


def with_area_rules(component: DemandComponent, area_id: str) -> DemandComponent:
    """[component] with the area's peak rules where it states none of its own (`plain_peak`), else as it is."""
    rules = AREA_PEAK_RULES.get(area_id)
    if rules is None or not component.plain_peak:
        return component
    period, min_kw, step_kw, factor = rules
    return replace(component, period_min=period, min_kw=min_kw, step_kw=step_kw, step_factor=factor)
