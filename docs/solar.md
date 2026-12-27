---
title: Solar
description: How SpotNav uses your solar panels and the solar forecast, for the car, the battery plan and the house.
order: 50
section: Solar and forecasts
---

# Solar

SpotNav uses the sun in three ways: it charges the car from surplus, it plans around the solar forecast, and it
learns how good that forecast is at your house.

## What you need

- A [site](site-and-load-balancing.md) with a grid meter that measures export as well as import.
- For surplus charging: the meter's **total grid power** (or per-phase power and voltage). The card says when
  something is missing.
- For planning around the sun: a solar forecast in Home Assistant's Energy dashboard, such as Forecast.Solar or
  Solcast. Choose it under the site's **Solar** settings. Without one, choose **SpotNav (own)**: SpotNav's own forecast,
  learnt from your production and an open weather forecast. It reads low rather than high. A provider wins when both
  are chosen. See [SpotNav's own solar forecast](forecasts.md#spotnavs-own-solar-forecast).

## Charging the car on the sun

**Acts.** Choose the strategy on the charging card:

| Strategy | What it does |
| --- | --- |
| **Cheapest** | Ignores the sun. Charges in the cheapest hours. |
| **Solar** | Charges only from surplus, and follows it with the charger's current. |
| **Hybrid** | Plans the cheapest hours but holds back grid energy when the forecast promises sun. It never holds back more than it could still buy if the sun failed, so the car is never late. |

A charger that can switch between one and three phases can follow a small surplus on one phase. This is a charger
setting, off by default, and only some chargers can do it. See [Charging strategies](strategies.md#solar).

## The solar forecast correction

**Used by the Hybrid strategy and the battery plan.** A forecast is often off in the same way every day: shade, a
wrong tilt, an optimistic provider. SpotNav learns one factor for clear hours and one for cloudy hours, and corrects the
forecast with them. It needs at least three days. The Hybrid strategy and the battery plan use the corrected forecast
once it has learned, and the raw one until then.

Details: [Forecasts](forecasts.md#the-solar-forecast-correction).

## SpotNav's own solar forecast

On a site with solar production in the Energy dashboard, SpotNav also makes its own forecast.
It learns the direction and tilt of your panels and the shade at low sun from their own history, and reads an
irradiance forecast from Open-Meteo. It is logged and scored each night beside the forecast in use. It feeds the
plans only where you choose **SpotNav (own)** as the site's forecast source, which is offered for a site with no
forecast integration. It reads low rather than high. A provider wins when both are chosen.

Only your home position, rounded to about 10 km, is sent to Open-Meteo. Details:
[Forecasts](forecasts.md#spotnavs-own-solar-forecast).

## No export at a negative price

**Off by default, in testing.** When an exported kWh would cost you money, SpotNav can set the inverter's export
limit to zero and put it back afterwards. It has its own switch in **Settings → Solar**, shown where SpotNav finds
an export limit it can run (Sigenergy, Victron, Sungrow, Solis, GoodWe, SolaX), with or without a battery. While it
is off, the row shows what exporting at negative prices cost you in the last 30 days. See
[No export at negative prices](solar-export.md).

## Solar surplus for other loads

A ready-made automation runs a pool pump, a water heater or another load on solar surplus. See
[Automations](automations.md#run-on-solar-surplus).
