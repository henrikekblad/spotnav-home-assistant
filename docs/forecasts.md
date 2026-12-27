---
title: Forecasts
description: The house load forecast, the solar forecast correction, SpotNav's own solar forecast and departures from a calendar.
order: 51
section: Solar and forecasts
---

# Forecasts, the calendar and the switched load

What SpotNav 3.0 does today beside charging cars. Each part below says whether it **acts** or is only **shadow**
(computed and shown, never sent to a device). None of it adds a setting except where said.

| Part | Today |
| --- | --- |
| House load forecast | Acts on car plans under an import target and on the sun the Hybrid strategy counts on (and on the switched load's shadow plan); shown on the site |
| Solar forecast correction | Acts on the Hybrid strategy's car plans once it has learnt; the battery plan (shadow) reads it too; logged and scored |
| Expected solar surplus | A read-only sensor for your own automations; SpotNav acts on nothing from it |
| Calendar departure | Acts: it moves a car's departure and target |
| Switched load | Shadow: SpotNav shows when it would switch it and never does |

## The house load forecast

SpotNav learns what your house draws, hour by hour, and forecasts the next 48 hours.

**What it reads.** The house's measured load per hour over the last six weeks, newer days counting more (a day two weeks ago
counts half as much as yesterday), with weekdays and weekends kept apart. A day that is a public holiday counts as a weekend
day where Home Assistant's Holiday integration provides a calendar. A car's plan counts on a figure with some room (three in four hours the load is below it), not the average:
counting on too little room costs a late car, counting on too much a slightly more expensive plan. The battery plan counts on the
typical hour instead, the median, without the in-day adjustment below; the cars use the figure with room and with it. On a site with a home battery or
solar production in the Energy dashboard it uses the house's *whole* load (the grid less the car less the battery, plus what
the sun produced), so the battery's own cycling is not mistaken for the house. With a battery it uses that from the first
hour; with solar only, until it has three days of that it uses the import less the chargers.

An hour that counted a car as the house is corrected by itself. Where the Energy dashboard's statistics and a charger's
own energy register show that the car took energy in an hour, but the hour's whole load still holds it (a charger
SpotNav could not read yet, for example), the hour is worked out again from the statistics with the car taken out.
SpotNav checks the last eight weeks after each start of Home Assistant and each new hour as it comes in. It only ever
lowers an hour, only where the charger's own register says the car charged while SpotNav saw no charging, and
only for two hours in a row or more, so a register that books its energy late changes nothing.

It also uses, without any setting:

* the **temperature**: the weather entity's hourly forecast (`weather.forecast_home`, else the only weather entity) and
  the measured outdoor temperature: the outdoor sensor chosen in the heat settings where one is set and reads, else a
  heat pump's own outdoor sensor where one is found, else the weather entity. The forecast adjusts for a colder or warmer hour only when the
  temperature really explains your load (an electrically heated house), and has at least a week of hours with a
  temperature; otherwise it leaves temperature out and the card says why.
* **today so far**: once three hours of today are in, a day that runs higher or lower than expected moves the rest of today,
  and fades out over tomorrow.

**How long until it is useful.** It uses what it has from the first day: an hour needs three matching days (the same hour on
three weekdays, or on three weekend days) for its own figure, and until then falls back to the same hour over all days, and
then to a flat figure. So a weekday hour has its own figure after three weekdays and a weekend hour after three weekend days,
which takes two weekends. The first review of how well it did comes the night after its first whole day.

**What it does.** A plan for a car counts on it when an import target is set: the room left for the car is the target less
the house's expected load for each hour, so an evening peak is planned around. On a site where the house is measured as its
whole load (a battery or solar production), the car's room uses a separate forecast of the net import, which already holds
what the battery and the sun really did in each hour. Under the Hybrid strategy the house's whole load is also taken off
the sun a car's plan counts on, hour by hour, where the site knows it (see [Hybrid](strategies.md#hybrid)). The hold and
the main fuse never use it; they stay on what is measured. It is shown as the site's *House load forecast* sensor (diagnostic) and in the
[house card](house-card.md).

How this model was tested, and the alternatives we rejected: [How the forecasts are tested](forecast-experiments.md).

## The solar forecast correction

A solar forecast is often off in the same way every day at one site: shade, a wrong tilt, an optimistic provider. On a site
with a solar forecast chosen, SpotNav learns a factor for **clear** hours and one for **cloudy** hours (60 % cloud cover or
more, from the weather entity) and multiplies the forecast by it.

**What it reads.** The solar forecast the Hybrid strategy uses; the solar production in the Energy dashboard's statistics
and the grid export; the weather entity's cloud cover; and the price area's prices (to see negative-price hours).

**How it learns.** From the last seven days, yesterday counting most, only hours where more than 0.2 kWh was forecast. Once a
night each factor moves a fifth of the way towards what the week showed, and stays between 0.3 and 2.0. A kind of hour
needs three days with such hours before it moves.

**Guard rails.**

* A day with almost no production (under a tenth of the forecast) is skipped: the system was off, not the forecast wrong.
* An hour where production sat flat at the inverter's ceiling is counted as if the forecast was right, so an inverter limit
  is not learned as a weak forecast.
* The corrected forecast never exceeds the larger of the raw forecast and the highest hour ever seen, nor the size of the
  array where the forecast integration states it.
* It never learns from its own output.
* On a site that curtails (an export limit, zero export, or production falling away in negative-price hours) it switches
  itself off and passes the raw forecast through.

**How long until it is useful.** At least three days: the status is *learning* until either clear or cloudy hours have three
days of evidence, and *shadow* from then on. The other kind keeps its factor at 1 until it has three days of its own. Each
factor moves a fifth of the way towards the week's
ratio every night, so it takes some more days to settle.

**What it does.** The corrected and the raw forecast are both logged and scored each night. The battery plan and the
Hybrid strategy read the corrected one once it has learnt. Hybrid then counts on 70 % of the sun it expects, in place of
the half it counts on of a forecast as the provider gives it. The corrected forecast appears as the
site's *Solar forecast* sensor (diagnostic, `basis` is `raw` until learnt, then `corrected`, and `own` on SpotNav's own
forecast) and as an option for the Energy
dashboard (see [Home batteries](home-battery.md#forecasts-for-other-energy-tools)).

## SpotNav's own solar forecast

On a site with solar production in the Energy dashboard, SpotNav also makes its own solar forecast and a second correction
of the provider's forecast, in the background. Both are logged and scored each night beside the forecast the plan uses, and
shown in the diagnostics. Why and how they were tested: [How the forecasts are tested](forecast-experiments.md#the-solar-forecast).

**As your forecast source.** Where you have no forecast integration, choose **SpotNav (own)** as the site's forecast source.
It is SpotNav's own forecast, learnt from your site's production and an open weather forecast. In tests it was about as
good as a corrected provider forecast, and it reads low rather than high, so Hybrid holds back a little less grid energy,
never more. It is used as made: no correction is learnt on top of it, and Hybrid counts on half the sun it expects, as with
a raw provider forecast. It reaches as far ahead as the weather forecast, up to 48 hours. If you choose a provider too,
the provider wins and SpotNav (own) is not stored. The choice is offered only on a site that can run Sol and Hybrid.

* **What it reads.** The solar production statistics (a year back where they exist), and an irradiance forecast from
  [Open-Meteo](https://open-meteo.com/) (weather data by Open-Meteo.com, CC BY 4.0), fetched by your own Home Assistant four
  times a day, plus once a short archive of past forecasts to start from your history. Only Home Assistant's home position,
  rounded to 0.1° (about 10 km), is sent; nothing else leaves your installation. Without a plausible home position it does
  not fetch. If Open-Meteo cannot be reached, it uses the weather entity's cloud cover instead.
* **What it learns.** The direction and tilt of your panels from their own history, and how much less they give at each sun
  height and direction: a tree, a house or the horizon that shades the panels when the sun is low is learnt without any
  setting.
* There is no setting beyond the choice above. It does nothing on a site without solar production.

## The expected solar surplus

The site has an **Expected solar surplus** sensor: how much of the sun the house is not expected to use. It is the sun
forecast (as corrected once the correction has learnt, else as read) less the house's whole-load median, in kWh over the next
four hours. The attributes give the next two hours, the rest of today and one row per hour (`hours`), for blueprints and
automations.

It is unknown while the site has no whole-load figure for the house (a solar or battery site that has not kept enough hours
yet), and a sun forecast older than three hours is not used. It is a prediction: several automations that act on it can
overbook the same sun, so let one of them own it. SpotNav itself acts on nothing from the sensor; the Hybrid strategy
counts on the same sun and house, read again at each plan.

## Departure from a calendar

In a charger's Plan dialog, under the departure, you can choose one of Home Assistant's calendars. SpotNav reads it every 15
minutes, up to seven days ahead.

* **Only the first event of a day counts.** It is that day's departure, in place of the daily one. Later events that day are
  not departures, also once the first has gone.
* **The target is in the event's text.** Write it in the title or description: `mål: 80`, `target: 80 %`, `80%` or
  `30 kWh`. A percentage is used where the charger plans to a level and kWh where it plans an amount; the other kind is
  not used and the dialog says so. While the event is ahead the card shows its target and need, in the car line and the
  Plan cell; your stored target stays as it is and counts again after the event.
* **Two shorter forms.** The word for percent counts as the sign, as dictation writes it: `80 procent`, `80 percent`,
  `80 Prozent`. A title that is nothing but a number, such as `50`, is the target in the charger's own unit: a level
  where it plans to one, kWh where it plans an amount. It is dropped outside the same bounds as a written target
  (1-100 % or up to 200 kWh), and a number anywhere else in the title or in the description is not a target.
* An all-day event is a departure at the daily time (unless a timed event that day starts earlier). A multi-day event is a
  departure at its start.
* Tick **Only the calendar decides** and a day without an event has no departure. Otherwise such days keep the daily
  departure.
* A date you pick yourself still comes first, unless only the calendar decides (then it is cleared on save). If the calendar cannot be read, the daily departure is used until it can.

More detail is in [Charging strategies](strategies.md) ("Departures from a calendar").

## The switched load (shadow)

In the site's options (**Next: switched load (water heater)**) you can name one switch, its rated power, how long it must run
within any 28 hours and, optionally, a temperature sensor and a lowest temperature. SpotNav works out when it would switch
the load on: in the cheapest hours, within the main fuse and the import target (beside the house's expected load and the
cars' plans), always on when a deadline leaves no slack, and on whatever the price below the lowest temperature. The
fuse comes first.

**In this version it never switches anything.** It writes what it would have done to the site's diagnostics and compares
that with what the switch really did. See [Site and load balancing](site-and-load-balancing.md#a-switched-load-water-heater-in-shadow).
