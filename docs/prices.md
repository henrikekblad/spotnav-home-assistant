---
title: Prices
description: Where the spot prices come from, what you pay on top, and how SpotNav uses them.
order: 61
section: Settings
---

# Prices

## In short

- **What it does for you.** SpotNav plans on the spot price of every interval, with your own fees, taxes and VAT
  added, so a plan shows what you really pay.
- **What you need.** A price source in Home Assistant for your area: Nord Pool (built in) for most of Europe, PVPC in
  Spain, Octopus Energy in Great Britain, Zonneplan in the Netherlands, or your own free ENTSO-E key elsewhere
  ([Where prices come from](#where-prices-come-from)).
- **What to do.** Add the source once, then check your fees in the card's **Settings → Electricity price**
  ([What you pay](#what-you-pay)).

Where SpotNav's prices come from, what is added to them, and how the integration uses them. The
last part describes the day document SpotNav keeps and hands to the app, for anyone who reads it
directly.

- [Where prices come from](#where-prices-come-from)
- [What you pay](#what-you-pay)
- [How the integration uses the prices](#how-the-integration-uses-the-prices)
- [The day document](#the-day-document)

## Where prices come from

Your Home Assistant fetches the prices itself, for its own use, from a source you add once. Which
source an area uses follows from what you have set up; there is no setting to choose it:

| Area | Source | What you add |
|---|---|---|
| Sweden, Norway, Denmark, Finland, Estonia, Latvia, Lithuania, Germany/Luxembourg, the Netherlands, Belgium, France, Austria, Poland, Romania, Bulgaria | Nord Pool, through Home Assistant's built-in [Nord Pool](https://www.home-assistant.io/integrations/nordpool/) integration | The Nord Pool integration (**Settings → Devices & services → Add integration → Nord Pool**) |
| Spain – PVPC (regulated) | Red Eléctrica, through Home Assistant's built-in [PVPC](https://www.home-assistant.io/integrations/pvpc_hourly_pricing/) integration | The PVPC integration |
| Great Britain – Octopus Energy (14 regions) | Your own rates on any Octopus tariff (Agile, Flux, Go, fixed), through the [Octopus Energy](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy) integration | The Octopus Energy integration, from HACS, with your meter |
| Netherlands (day-ahead) | EnergyZero, through Home Assistant's built-in [EnergyZero](https://www.home-assistant.io/integrations/energyzero/) integration (also listed as ANWB Energie; Home Assistant 2026.10 or later; no key needed) | The EnergyZero integration, if Nord Pool is not set up |
| Spain (day-ahead), Portugal | OMIE, through Home Assistant's built-in [OMIE](https://www.home-assistant.io/integrations/omie/) integration (no key needed) | The OMIE integration, or your own ENTSO-E key |
| Netherlands – Zonneplan | Zonneplan's dynamic tariff, through Home Assistant's built-in [Zonneplan](https://www.home-assistant.io/integrations/zonneplan/) integration (Home Assistant 2026.12 or later) or the [Zonneplan](https://github.com/fsaris/home-assistant-zonneplan-one) integration from HACS | One of the two Zonneplan integrations |
| Netherlands – easyEnergy | easyEnergy's dynamic tariff as billed, through Home Assistant's built-in [easyEnergy](https://www.home-assistant.io/integrations/easyenergy/) integration | The easyEnergy integration |
| Sweden – Tibber, Norway – Tibber, Germany – Tibber, Netherlands – Tibber | Your Tibber home's own price, through Home Assistant's built-in [Tibber](https://www.home-assistant.io/integrations/tibber/) integration | The Tibber integration (its *Electricity price* sensor on) |
| Every other area: Switzerland, Czechia, Slovakia, Hungary, Slovenia, Croatia, Greece, Italy (all zones), Spain (day-ahead) and Portugal | The ENTSO-E Transparency Platform | Your own free ENTSO-E key |

- **Nord Pool.** SpotNav asks the integration's `nordpool.get_prices_for_date` for each day of the area it
  needs, in euro. The area and currency you pick when adding the integration do not matter. Nord Pool's
  day is the CET day, so a Finnish, Baltic, Romanian or Bulgarian day is cut from two of Nord Pool's days.
  Nord Pool keeps about two months of past days.
- **Nord Pool from HACS is not this one.** The HACS integration called Nord Pool has the same name inside
  Home Assistant and replaces the built-in one, but it has no `nordpool.get_prices_for_date`, so SpotNav cannot read
  prices from it. SpotNav says so in the card (**Settings → Electricity price**). You can keep it for your own
  charts and automations and add your ENTSO-E key: the prices then come from ENTSO-E. Without a key the area has
  no source, as without Nord Pool.
- **Your ENTSO-E key** works for every area the platform publishes, the Nord Pool areas included; where
  both are there, Nord Pool is used. To get one: register at
  [transparency.entsoe.eu](https://transparency.entsoe.eu/), then e-mail transparency@entsoe.eu with the
  subject "Restful API access" and your account's e-mail address in the text. Once access is granted (it can
  take a few days), generate the security token under **My Account → Web API Access**. Enter it in the card under
  **Settings → Electricity price**, or in the electricity price's **Configure**. There is one key for the
  whole installation. It is stored in Home Assistant, never logged and never shown in diagnostics; ENTSO-E
  checks it once when you save it.
- **OMIE** is the Iberian market's own day-ahead price, the same figure ENTSO-E publishes for Spain and Portugal,
  without a key. SpotNav asks the integration's `omie.get_prices_for_date` for each CET day it needs, in quarter-hours
  and euro, and adds your own fees as for any spot area. Where both are there, OMIE is used before your ENTSO-E key.
- **EnergyZero** answers the Dutch day-ahead price too. SpotNav asks its `energyzero.get_energy_prices` for the
  market price without VAT, in quarter-hours, and files it as the area *Netherlands* (`NL`) with your own fees. Its
  "all-in" price is only that market price plus the energy tax (no supplier's fee), which `NL`'s own VAT and tax
  suggestions already add, so it is not read. Nord Pool comes first where both are set up; EnergyZero comes before
  your ENTSO-E key.
- **easyEnergy** gives the area *Netherlands – easyEnergy* (`NL-EASYENERGY`): SpotNav asks its
  `easyenergy.get_energy_usage_prices` for the invoice price in quarter-hours, which is what an easyEnergy customer
  is billed per kWh (the market price, energy tax and easyEnergy's purchase fee, all with VAT). VAT and tax show as
  *Included in the price* and nothing is added. Like Zonneplan's area it never shares days with *Netherlands*.
  easyEnergy's integration reports "no prices yet" and "cannot reach easyEnergy" alike, so tomorrow that fails is
  taken as not out yet.
- **Tibber** gives one area per country it sells in (`SE-TIBBER`, `NO-TIBBER`, `DE-TIBBER`, `NL-TIBBER`), priced at
  your home's own Tibber price in quarter-hours, through `tibber.get_prices`. That price is Tibber's total, so what
  it already holds is locked as *Included in the price*: in Sweden VAT; in Norway VAT; in the Netherlands VAT and energy tax; in Germany VAT, taxes and grid fees. Add what your
  grid bill charges per kWh on top yourself, with VAT (see [What you pay](#what-you-pay)). For the Swedish energy
  tax, SpotNav suggests 45 öre: 36 öre plus 25 % VAT. Sources disagree on whether Tibber's price already holds the
  tax, and SpotNav has not been able to confirm either. Tibber's API reference says it does, while a comparison of
  the API's price with the market price ([switsys/Home-Energy, pull request
  22](https://github.com/switsys/Home-Energy/pull/22)) found it missing. Swedish grid companies have collected the
  tax since 2018. Check your grid bill: if the tax is there, enter that figure with VAT (some municipalities in
  northern Sweden have a lower tax); if it is not, compare your Tibber invoice and turn the tax off if its price
  holds it. The home is the one whose *Electricity price* sensor is in the area's
  currency; with two such homes their prices must be the same. The price is kept in euro with the day's ECB rate,
  like every non-euro area. Tibber holds only today and tomorrow, so there is no history to fetch.
- **PVPC** reads the prices the PVPC integration already holds. **Octopus Energy** reads your meter's rates
  from the Octopus Energy integration, whatever the tariff, so they are your own tariff's prices; with an export
  meter there, its rates are what a sold kWh earns. On a tariff with the same rates every day (Flux, Go, Cosy,
  fixed), tomorrow's rates reach the integration only in the afternoon, so until then the battery plan repeats
  today's rates for tomorrow (import and export) and sees tonight's cheap hours; these provisional prices are
  replaced as soon as the real ones arrive and never count in the day's record or review. The battery plan's inputs
  in the diagnostics (`provisional`) say from when until when the plan is priced on today's pattern, and the log says
  once when a day needs it and once when its real rates replace it. Agile and Intelligent
  Octopus wait for the published rates. See [Great Britain](supported.md#great-britain-octopus-energy).
- **Zonneplan** reads the tariff a Zonneplan integration already holds, for the area
  *Netherlands – Zonneplan*: Home Assistant's built-in [Zonneplan](https://www.home-assistant.io/integrations/zonneplan/)
  integration (its action `zonneplan.get_electricity_prices`, from Home Assistant 2026.12) or the one from HACS (its
  sensor *Current quarter hourly electricity tariff*). With both, the built-in one is used. That tariff already contains Zonneplan's purchase fee, energy tax and VAT, so
  VAT and tax show as *Included in the price* and nothing is added. The area *Netherlands* stays the spot
  price with your own fees: the two areas never share days or a price history, and when the Zonneplan
  integration is down there is no fallback to the spot price. While the Zonneplan integration is loaded and
  the area *Netherlands* has prices of its own, it shows a hint to choose *Netherlands – Zonneplan*. See
  [the Netherlands](supported.md#netherlands-zonneplan).

- **A price sensor of your own.** For a price integration SpotNav does not read directly (Frank Energie, Nord Pool
  or ENTSO-E from HACS, EPEX Spot, Energi Data Service, Ostrom, ...), pick its price sensor in the electricity
  price's **Configure**, on its second page after the area (*Price sensor*). It then comes before every other source for that area. While it is picked,
  only that sensor's prices count: if it is missing, as a template sensor can be just after a start, SpotNav waits
  for it and never falls back to another source. Picking, changing or removing the sensor drops the prices and the
  price history of the source before it. Removing an area's last electricity price also forgets its sensor. SpotNav reads
  only shapes it can read without guessing: one attribute holding a list of slots with a start (`start`,
  `start_time`, `startsAt`, `from`, `time`), optionally an end (`end`, `end_time`, `till`, `until`) and a number
  (`value`, `price`, `price_per_kwh`, `total`), or a `raw_today`/`raw_tomorrow` or `prices_today`/`prices_tomorrow`
  pair of such lists (`prices` beside the latter pair, as ENTSO-E from HACS has it, is read when the lists share slots
  and agree on every one of them), or plain `today`/`tomorrow` number lists from local midnight in hours or quarter-hours. The
  sensor's unit must be the area's currency or that currency's own minor unit (cent, öre in Sweden, øre in Norway and
  Denmark, penny) per kWh or MWh. A sensor with two different such lists, another unit, or less than the whole of
  today (a list that starts now) is refused when you pick it, and so are SpotNav's own sensors. SpotNav cannot tell from the attributes whether the price
  is the spot price or already all-in: for an all-in sensor (Frank Energie's *current electricity price*), turn the
  area's VAT, tax and grid fee off below it in the same step, or they are added twice.

An area with no source of its own shows a notice in the card (**Settings → Electricity price**) with the
one step that gives it one ("Add Nord Pool", "Add your ENTSO-E key", "Add PVPC", "Add Octopus Energy",
"Add Zonneplan", "Add easyEnergy", "Add Tibber"),
and the electricity price device names it as its problem. Prices it already holds keep showing. Once
there is nothing priced for today, Home Assistant also raises a Repairs issue; it goes away by itself
when prices arrive. See [Troubleshooting](troubleshooting.md#prices-are-missing).

The SpotNav relay no longer delivers prices (since SpotNav 2.0); it only wakes the app for its
notifications.

**What SpotNav contacts for prices.** Only Home Assistant's own integrations that you added (which
contact Nord Pool, OMIE, EnergyZero, easyEnergy, Tibber, Red Eléctrica, Octopus Energy or Zonneplan themselves), the ENTSO-E platform
(`web-api.tp.entsoe.eu`) when you have entered a key, and the European Central Bank's public reference
rates (`www.ecb.europa.eu`, once a day) for an area priced in another currency than the euro. Nothing
about your charging is sent anywhere.

You choose the price area in the card (**Settings, Electricity price**; see [the card](card.md#electricity-price)). It belongs to
the installation's [electricity price](price-device.md), so every charger that uses it follows. A country with several
bidding zones (Sweden, Norway, Denmark, Italy) has one area per zone. The card names each area's
price source under the area's prices.

### Currency

Every day is stored in euro per kWh, together with the ECB reference rate for the area's currency
and the date of that rate (the newest rate at most a week before the day). Home Assistant converts with
that rate, the one in the day's own file, and shows the price in the area's currency: kronor and öre in Sweden, pounds and pence in Great
Britain, euro and cent in the euro areas. If a day's file has no rate for a non-euro area, SpotNav
does not guess one: the card says the prices cannot be converted.

### Resolution

Most areas publish quarter-hour prices. Some still publish hourly prices, Great Britain publishes
half-hours, and an area can change from one to the other. The graph shows each interval as it was
published. The planner always works in quarter-hours: an hourly price becomes four equal
quarter-hours and a half-hour price two.

### When prices are published

Prices for tomorrow are published once a day, at a time that depends on the source:

| Source | Expected publication |
|---|---|
| Nord Pool through Home Assistant | about 12:45 Brussels time |
| ENTSO-E day-ahead (your key) | about 13:00 Brussels time |
| OMIE through Home Assistant (Spain, Portugal) | about 13:00 Brussels time |
| EnergyZero through Home Assistant (Netherlands) | after the 13:00 Brussels auction |
| easyEnergy (Netherlands – easyEnergy) | after the 13:00 Brussels auction |
| Tibber (the Tibber areas) | shortly after the 13:00 Brussels auction |
| Octopus Energy (Great Britain) | Agile about 16:00 UK time; a tariff known in advance (Flux, Go, fixed) in the afternoon, planned on today's rates until then |
| Zonneplan (Netherlands – Zonneplan) | in the afternoon, after the 13:00 Brussels auction |
| Red Eléctrica PVPC (Spain, regulated) | about 20:15 Madrid time |

SpotNav knows each source's time, so it knows when to look and how long to wait. Until then only today's prices are known. SpotNav never plans on prices that are not published (the one exception is the battery plan on an Octopus tariff with the same rates every day, above); see
[Waiting for tomorrow's prices](#waiting-for-tomorrows-prices).

## What you pay

A spot price has no VAT, tax or grid fee. You can add each of them in the card, and the enabled
additions are applied as:

```text
(spot price + supplier markup + electricity tax + grid fee) × (1 + VAT)
```

VAT is applied last because it is charged on the markup, the tax and the grid fee too. The supplier markup is off
until you set it (see [The supplier's markup, and what a sold kWh earns](#the-suppliers-markup-and-what-a-sold-kwh-earns)). The electricity tax and
the grid fee are in the area's smallest currency unit per kWh (öre, cent, pence); VAT is a
percentage.

- **Each addition is off, the suggestion, or your own value.** All three are off on a new area, so
  the plan starts on the bare spot price. Switch on the ones that apply to you.
- **Suggestions are per area and editable.** SpotNav suggests a VAT rate and an electricity tax
  where they are known, and a grid fee for a few areas (the Swedish ones). The household figures and their
  sources are in [Country notes](#country-notes). An area without a suggestion leaves the
  field for you to fill in. A suggested zero is a real value: northern Norway (NO4) has no VAT.
- **Grid fees are yours to check.** They depend on your network operator and your agreement, and a
  suggestion is only a typical figure.
- **Fixed monthly charges are not included**: subscription and standing charges are not part of a
  plan or a charge's cost.
- **Included in the price.** Where the published price already contains a part of the bill, that
  part is shown as *Included in the price*, checked and locked, and nothing is added for it again.
  Spain's PVPC includes the network charges (grid fee), so VAT is still added. Great Britain's Octopus
  price includes VAT, tax and network charges, so nothing is added.
- **Where VAT is included, enter every other figure with VAT.** VAT is locked there, so SpotNav adds none to what
  you add yourself: the energy tax, the grid fee (its high-load fee and time bands too) and the supplier markup. This
  goes for the Tibber areas, Zonneplan and easyEnergy. A grid company's 36 öre before 25 % VAT is entered as 45.

### A grid fee that is a percentage of spot, or higher in high-load hours

Some network operators charge part of the grid fee as a percentage of the spot price, and some charge more in
the hours the grid is busiest. The electricity price device has two more additions for these, both off until you
set them. The card's Settings shows them under the grid fee, with the high-load hours on one line while that fee is
on. Tapping *Grid fee in high-load hours* or *High-load hours* opens one dialog with the fee and its hours (the days,
the first and last month and the hours); with no hours set they are filled in with weekdays 07-19, November to March
for you to check, marked as a suggestion. One *Save* stores the fee and the hours together, and nothing is stored
before it. *Remove the high-load fee* in the same dialog turns the fee off and clears the hours (the figure is kept
for next time):

- **Grid fee, % of spot.** A percentage of each interval's spot price, added before VAT. It follows the spot
  price's sign: when the spot price is negative, this part is negative too.
- **Grid fee in high-load hours.** The grid fee inside the high-load window, in place of the ordinary grid fee
  there. You set the window first (it is never made up): whole hours of the area's own clock, on every day, on
  weekdays (Monday to Friday) or Monday to Saturday, in a run of months. The months are both included and may
  run over the new year: November to March, October to March, or January to December for all year. The hours may
  run over midnight, such as 22-06; those night hours belong to the day the window starts on, so weekdays 22-06
  holds Friday night until Saturday 06:00 but not Sunday night, and 31 March 22-06 in a November-to-March window
  holds the morning of 1 April too. In Home Assistant its entities start from weekdays 07-19, November to March.
  A window on weekdays or Monday to Saturday leaves public holidays out (see below); one on every day keeps them.
  There is one window and one high-load fee: where the peak fee differs by season, set the window and fee of the
  season that matters (for example October to March), and the other months pay the ordinary grid fee.

**Public holidays** (no setting). Operators bill weekday hours without public holidays (*helgfri vardag*), so a
window on weekdays or Monday to Saturday, the high-load fee's and a demand charge part's alike, leaves a public
holiday out as it leaves out a Sunday: the high-load fee is not charged then and the hours set no peak. A window
that runs over midnight leaves out the night that starts on the holiday (its morning hours too) and keeps the
night that ends on it. SpotNav finds the holidays itself, in this order:

1. A **Workday** binary sensor (Home Assistant's Workday integration), so its own settings count: the one for Home
   Assistant's country when there are several, else the only one; a sensor with a day offset is not used. A day it
   calls no workday although its weekday is one of its work days is a holiday. Christmas Eve, Midsummer Eve and New
   Year's Eve are only in its *de facto* holidays category, which the sensor leaves out unless chosen. Where your
   operator counts Christmas Eve and New Year's Eve as red days (Göteborg Energi does), add the *de facto*
   category in the sensor's options, or add the dates as holidays of their own.
2. Else the **holiday calendar** the house load forecast reads (Home Assistant's Holiday integration). For Sweden,
   Christmas Eve and New Year's Eve are added: Göteborg Energi counts both as red days, and the Holiday
   integration leaves them out unless its de facto category is chosen.
3. Else none: a holiday counts as the weekday it falls on.

The dates (about forty days back and ahead) are read once a day and are in the site's diagnostics (`holidays`).

With both, the price of each interval is:

```text
(spot × (1 + % / 100) + electricity tax + grid fee of that hour) × (1 + VAT)
```

For example, a fixed grid fee of 20 öre/kWh including VAT (16 öre without it) plus 5 % of spot, with 36 öre of
tax and 25 % VAT, makes a spot price of 80 öre cost (1.05 × 80 + 36 + 16) × 1.25 = 170 öre, and a spot price of
-10 öre cost (1.05 × -10 + 36 + 16) × 1.25 = 51.9 öre. The percentage keeps the cheapest hours the cheapest; the
high-load fee can move a plan out of the window. Neither has a suggestion, and both are locked where the area's
published price already includes the grid fee. The day documents, the history profile and the price files stay
spot prices; the additions are applied wherever a price with fees is shown or planned, at each interval's start.

A few operators take the percentage of the month's average spot price rather than each hour's. SpotNav uses each
interval's own spot price: the price shown differs by a few öre, and the order of the hours does not change.

A charger's own VAT, tax and grid fee are kept per area, so switching areas and back keeps what you entered. The
percentage, the high-load fee and the window belong to the electricity price, not to an area: moving it to another
area switches the high-load fee off (its figure is in the old area's unit) but keeps the figure, so switching it on
again is one step; the percentage and the window stay as they are. Check the values against your contract. The cost of past charges in the charge history is recalculated with your
current values every time it is shown (see [Charge history](card.md#charge-history)).

### A grid fee by time band

Many grid operators in Europe charge their energy fee in fixed time bands: Germany's §14a Module 3 (a high, a
standard and a low band, set per grid operator and per quarter), Spain's 2.0TD periods (P1, P2, P3), Italy's F1-F3,
Austria's cheaper summer midday (SNAP) and, from October 2027, winter night (WiNAP), Denmark's winter evening peak,
Poland's G12/G13 and the Swiss HT/NT. An electricity price can hold such a schedule, **fee bands**, beside the grid
fee. Each band has:

- **Days**: every day, weekdays, Monday to Saturday, weekends, Saturdays or Sundays. A public holiday (found as
  [below](#a-grid-fee-that-is-a-percentage-of-spot-or-higher-in-high-load-hours)) counts as a Sunday, as Spain's P3
  and Italy's F3 bill it.
- **Months**: a first and a last month, both included, running over the new year if needed (10 to 3 is October to
  March; a calendar quarter is three months).
- **Start and end**: quarter hours of the area's own clock (`17:00`, `20:45`, `24:00` for midnight). An end before
  the start runs over midnight, and those hours belong to the day the band starts on.
- **Fee**: the grid fee in the band, in the area's smallest unit per kWh **without VAT**, in place of the ordinary
  grid fee (and of the high-load fee).

The first band that holds an interval sets its fee; an interval in no band pays the ordinary grid fee. The bands are
tried before the high-load hours, which SpotNav prices as one more band. They are part of every price with fees:
plans, the battery plan, the house card and the day's review. On the clock-change days the band is read on the local
clock: the repeated October hour is in the same band twice, the missing March hour in none.

The card shows the bands read-only, under the grid fee, one row each (*Grid fee band HT · Every day 17:00–20:45,
Oct–Mar: 14 cent/kWh*). They are set with `spotnav/update_grid_tariff` (`fee_bands`, see [the API](api.md)); a band
editor in the card is not there yet. Moving the electricity price to another area removes them (their fees and hours
belong to the old area's operator). They are locked, like the other grid fees, where the area's price already
includes the grid fee.

A German §14a Module 3 shape, as an example (the hours and fees are your operator's; these are made up):

```json
[
  {"name": "NT", "days": "all", "from_month": 1, "to_month": 3, "start": "00:00", "end": "06:00", "fee": 2.0},
  {"name": "HT", "days": "all", "from_month": 1, "to_month": 3, "start": "17:00", "end": "21:00", "fee": 14.0},
  {"name": "NT", "days": "all", "from_month": 10, "to_month": 12, "start": "00:00", "end": "06:00", "fee": 2.0},
  {"name": "HT", "days": "all", "from_month": 10, "to_month": 12, "start": "17:00", "end": "21:00", "fee": 14.0}
]
```

with the ordinary grid fee (the ST band) as the *Grid fee*. Spain's 2.0TD periods on the peninsula are P3 all day on
weekends and national holidays and 00:00-08:00 on weekdays, P1 10:00-14:00 and 18:00-22:00 on weekdays, and P2 the
rest; list the weekend P3 band first, then the night P3, then P1, then P2 for 08:00-24:00 on weekdays (the first that
holds wins).

### The supplier's markup, and what a sold kWh earns

Two more figures make SpotNav's costs match your invoice. Both belong to the electricity price, both are in the
area's smallest currency unit per kWh (öre, cent, pence), and both are off until you set them in the card's
Settings, below the grid fees. Neither has a suggestion: take them from your contract or invoice.

- **Supplier markup** (*påslag*). What your electricity supplier adds to each bought kWh on top of the spot price,
  **without VAT**, like the tax and the grid fee: VAT is added on top. It is a real cost, so it is in every plan's
  price, in what a charge cost and in the charge history; it adds the same to every hour, so it hardly moves when a
  plan charges. A grid fee that is a percentage of spot stays a percentage of the spot price alone.
- **Extra for sold power**. What each kWh you sell earns beyond the spot price, **as it is paid out,
  without VAT** (a private seller charges none): your grid operator's credit for production (*nätnytta*, a few öre
  in Sweden) plus or minus what your supplier adds or deducts for bought-back power. A deduction is a negative
  figure. A sold kWh earns spot + this figure, and nothing else is added to it. The home battery's plan, the
  house card's sell price, the day's review and the rule that stops exporting when a sold kWh would earn less than
  nothing all use it: with a credit of 5 öre, export stops only when the spot price is below -5 öre.
  Where the supplier's own export rates are read (an Octopus export meter in Great Britain), a half-hour they
  cover earns that rate instead, and this figure is not added to it.

For example, with a markup of 4 öre, 36 öre of tax, a grid fee of 16 öre and 25 % VAT, a spot price of 80 öre costs
(80 + 4 + 36 + 16) × 1.25 = 170 öre; with a sale figure of 5 öre a sold kWh at the same spot price earns 85 öre.
**Fixed price for sold power** (a feed-in tariff). Where a sold kWh earns a fixed price whatever the spot price (the
German EEG feed-in tariff, a French or Swiss purchase tariff, a Dutch contract after net metering ends on 1 January
2027), set it here, in the area's smallest unit per kWh as it is paid out, without VAT. While it is on, every sold kWh
earns it, in place of the spot price and the *Extra for sold power*; the battery plan, the house card, the day's review
and the rule that stops exporting at a negative sell price all use it (with a fixed price above zero, that rule never
stops the export). A supplier's own export rates, where they are read, still win. Some German systems built since
February 2025 are paid nothing in hours with a negative spot price; SpotNav does not model that yet (unverified rule,
Solarspitzengesetz).

**Where the price is all-in, a sold kWh's price is not known.** A price that already holds VAT, tax or grid fees
says nothing of what a sold kWh earns, with *Extra for sold power* or without. That is every area where something
shows as *Included in the price* (Zonneplan, easyEnergy, Tibber, Spain's PVPC, Great Britain's Octopus regions), and
an area whose prices come from a sensor you picked while its VAT is off (a household pays VAT, so such a price holds
it). On these, SpotNav knows the sell price only where the supplier's own export rates cover the hour, or once you
set **Fixed price for sold power**. Until then:

- the battery never sells to the grid, in any mode, and its plan counts the sun's surplus as worth 0, so the sun is
  stored or used first (a heat pump, hot-water, pool or spa plan counts it the same way);
- *No export at negative prices* does nothing;
- the card and the app show no sell price, and what you sell counts as 0 in the costs and savings. The year's review
  claims nothing for those hours;
- the foot of the house card's history says so, with the one thing to do.

This changes what 3.0.0b9 did on Zonneplan, on PVPC and on Octopus without export rates: it took the price you buy
at as what a sold kWh earns. If you use one of these areas and want the battery to sell, set the fixed price. Days
b9 has already counted keep their figures. Dutch net metering (*salderen*) ends on 1 January 2027. Until then, on
such an area, you can set what a sold kWh is worth to you as the fixed price; SpotNav does not work out net metering
itself.

Moving the electricity price to another area switches the three off and keeps the figures, as for the high-load fee. The
sold-kWh rows show in the card only on a price used by a site with a home battery, solar production, a solar forecast or a
separate export meter, or where it already has a figure.

### A demand charge

Some network operators charge per kW of the month's highest hourly mean of import (a demand charge, *effektavgift*)
on top of the energy fees. SpotNav measures it on the site's meter and shows it, so you can compare it with your
operator's figures, and from 3.1 the plans keep the month's peaks low where a part counts three or more peaks
([The demand charge in the plans](#the-demand-charge-in-the-plans-31)). In the card's Settings the price section has one row,
*Demand charge: None*, until you add a part. A demand charge has up to three parts, each with:

- **Hours that count**: all hours, or only certain hours, set like the high-load hours (the days, the first and
  last month, from and to hour; an end before the start runs over midnight and the night counts as the day it
  starts on). A part on weekdays or Monday to Saturday leaves public holidays out, found as for the high-load
  hours ([Public holidays](#a-grid-fee-that-is-a-percentage-of-spot-or-higher-in-high-load-hours)): a holiday
  hour sets no peak, as on the bill.
- **Peaks per month**: the highest hour, or the mean of the 3 or 5 highest hours, each on a different day.
- **Price per kW** in November to March and in April to October, in the area's currency. Either may stay empty: a
  season without a price is measured and shown, and the plans leave it alone.

Linköping's alternative tariff (Tekniska verken) is two parts with one peak each: every day 06-23 all year at
45 / 23 kr/kW, and every day 23-06 all year at 12 / 8 kr/kW. Göteborg Energi's standard tariff is one part: all
hours, the mean of the 3 highest days. A tariff that stacks a winter weekday part on an all-hours part (Karlstad,
Borås) is two parts.

SpotNav counts the hours on the area's own clock. Göteborg Energi counts its hours in standard time (*normaltid*):
07-20 in winter time is 08-21 in summer time, so in the last days of March, after the clocks go forward, SpotNav
may count one hour off (07-08 instead of 20-21) for a part that runs to March.

Under each part the card shows this month's figure and its peaks, for example *This month: 7.0 kW – Tue 22 Sep
09:00 · 7.0 kW*. An hour is the meter's net import over a clock hour of the area (export in the same hour counts
against it, as on the bill); see [Demand charge and import target](site-and-load-balancing.md#demand-charge-and-import-target)
for how it is measured. The parts belong to the electricity price, so every site and charger using it shows the
same parts; they are kept when the area changes. The month on the bill and in SpotNav may differ by the hours the
site was not measuring: an hour with more than ten minutes without a reading is shown but never sets a peak.

The month day by day is in the charge history's [Power view](card.md#power): each day's highest hour, with the
days that hold each part's counted peak outlined and numbered, and a tapped day's hours.

### A power level

Some grid companies sell a **power level** (Göteborg Energi's *tidsindelad* tariff, for one): an hourly mean you stay
under in its hours, which you may exceed a few times a year before you are moved to another tariff. Add it in the
price section beside the demand charge (**Power level**). SpotNav holds the chargers under it in its hours, as it
holds them under an [import target](site-and-load-balancing.md#holding-the-chargers-under-the-import-target), never
plans above it, and counts its exceedances over the last 12 months ("Exceedances: 1 of 3 in the last 12 months");
allowing the peak for a charge says which exceedance it would be.

### The demand charge in the plans (3.1)

From the month's peaks so far and the house's own forecast, SpotNav works out per hour a level that each counted
hour should stay under: the lowest peak the month will most likely pay for anyway. Raising an hour above it costs the
part's price per kW, divided by its number of peaks. SpotNav's own loads then **don't add** to the peak: they move
energy to other hours rather than lift an hour above that level or above what the house alone imports there.

* **The car** is planned under the level: in each counted hour it takes the room the level leaves above the house's
  expected load and the other cars. Where that would miss the departure, the level is raised as little as needed,
  the same in every counted hour, and the car is ready in time. While it charges, the hour is held at the level: the
  car is lowered when the house uses more than forecast, never below what its departure needs spread over the plan's
  time left, and never at all where holding it would make it miss its departure.
* **The home battery** is planned so that its grid charge never lifts a counted hour above the level, and while it
  charges from the grid it is held to what the hour (or quarter hour) has left. The sun's surplus is always stored.
  It does not discharge to cut a peak in 3.1.
* **The water heater** under SpotNav's control is paused in a cheap window when the hour would go over the level,
  under the same rules as for an import target.
* **Heat** is not held back for it.

When this starts:

* Only for a part that counts the **3 or 5 highest** days. A part that bills **the single highest hour or quarter**
  of the month (Flanders, Austria, Linköping's alternative tariff) is shown only: one peak a month is decided by one
  hour the forecast cannot place, and a backtest on a real house showed that the plans cost more than they saved there
  in some months. Its figures are still worked out, so you can see what the plans would have done.
* **14 days after the price is entered**: the card's part row says the date. Adding a part starts the 14 days again;
  a new price on the same part does not. The site also needs 14 days of its own measurements.
* Not while an import target or a power level holds the hour: those come first, as before.

Under each part the card shows the level the plans keep it under (*The plans keep the peak under 5.0 kW*), or why
they only show it. The demand charge never sends a notice, never asks and is never a "does not fit": what it
changes is in the plans and their reasons. The fuse's rules always come first, and it only ever lowers what the fuse
allows.

**Belgium (Flanders) and Austria.** A part added in the Belgian area takes Flanders' capacity tariff rules by
itself: the month's highest **quarter-hour** peak, at least **2.5 kW** billed (VREG). Add one part, all hours, the
highest peak, and enter your network area's yearly price per kW divided by 12, with VAT, as the price for both seasons.
VREG's 2026 prices for a digital meter, in €/kW per year (without VAT / with 6 % VAT): Antwerpen 49.40 / 52.37,
Halle-Vilvoorde 56.04 / 59.41, Imewo 54.20 / 57.45, Kempen 56.21 / 59.58, Limburg 49.05 / 51.99, Midden-Vlaanderen
50.12 / 53.13, West 57.10 / 60.53, Zenne-Dijle 56.12 / 59.49 (2027 without VAT: 53.87, 59.77, 57.56, 61.24, 54.21,
55.68, 62.45, 58.86). The bill charges the mean of the last twelve monthly peaks; a kW more in one month's peak costs a
twelfth of the yearly price for twelve months, which is what one part at the yearly price ÷ 12 prices. A part in the
Austrian area takes the new household *Leistungspreis* rules from 1 January 2027: the month's highest quarter hour.
Until 30 November 2027 (each network area may move this to 30 June 2028 at the latest) it is one price per kW for the
whole peak; after that the part up to 10 kW and the part above it have two prices, with at least 2 kW billed. E-Control's
draft tariff regulation has the upper price at 1.5 times the lower in every network area (press reports of "double"
do not match it); SpotNav keeps 1.5 until the regulation is final. The prices per network area are still a draft, so
enter yours from your bill.

Both countries bill one peak a month, so in 3.1 their parts are shown only (see above). A part can also carry its grid company's peak rules as data (a quarter-hour peak period, a least billed kW, a
price step above a kW, and a power level counted on quarter hours): where a tariff counts quarter hours, the import
target holds the running quarter hour instead of the hour. The card does not edit these rules; it keeps them as
they are stored.

## Country notes

The VAT and tax suggestions, without VAT, per kWh, for a household (checked 2026-11-28):

| Area | VAT | Electricity tax | Source and notes |
|---|---|---|---|
| DE-LU | 19 % | 2.05 cent | UStG §12, StromStG §3 (20.50 €/MWh). The Bundestag voted on 27 Nov 2026 to cut it to 0.1 cent for 2027 only; the Bundesrat has not voted yet, so 2.05 stays until the law is final. Luxembourg's VAT is 8 %: override it there. Grid fees are your operator's (*Netzentgelt*); §14a Module 3 bands go in [fee bands](#a-grid-fee-by-time-band). |
| NL | 21 % | 9.161 cent | Energy tax 2026, first bracket. The 2027 figure (8.80 cent in the Finance Ministry's key-figure table) is not final until the Eerste Kamer passes the 2027 tax plan in December; the suggestion changes once it is. After 1 January 2027 net metering ends: see [the fixed price for sold power](#the-suppliers-markup-and-what-a-sold-kwh-earns) or a negative *Extra for sold power* for feed-in costs. |
| BE | 6 % | none | Flanders' capacity tariff: see [A demand charge](#a-demand-charge). |
| AT | 20 % | 0.1 cent | Elektrizitätsabgabe cut for 2026; recheck for 2027. The 2027 *Leistungspreis*: see [A demand charge](#a-demand-charge). |
| PL | 23 % | 0.5 grosz | Excise 5 zł/MWh, on the sale to the household. |
| EE | 24 % | 0.21 cent | Excise 2.10 €/MWh; a rise is still scheduled for May 2027. |
| LV | 21 % | 0 | Households are exempt from the electricity tax. |
| LT | none | 0 | Households are exempt from the excise. VAT is left for you: 21 % is the standard rate, and a reduced rate for household electricity from 2026 is reported but not confirmed. |
| SK | 19 % | 0 | The reduced VAT rate covers electricity; households are exempt from the excise. |

A suggestion is a figure per area: a change on 1 January needs a new release, and until then enter the new figure as
your own value.

**Grid operator throttling** (Germany's §14a control box, Austria's flexible tariff): SpotNav does not read a
throttling signal yet. When the grid operator limits the chargers or the heat pump, the operator wins; SpotNav sees
the lower power and plans around it.

## How the integration uses the prices

The same prices, with the same fees, are there for automations that have nothing to do with a car:
see [The electricity price](price-device.md).

### Plans only on published prices

A plan is placed only in intervals that have a published price. With no departure time the plan
covers the priced horizon: today, and tomorrow once it is published.

### Waiting for tomorrow's prices

When a departure needs hours that are not priced yet (for example a 07:00 departure before the
afternoon publication), SpotNav works out how much of the charge can still be done after the
publication, at the charger's rate with a margin, before the departure.

- If all of it fits, nothing is bought now. The card says *Waiting for tomorrow's prices (~13:45),
  will plan then.*
- If not all of it fits, only the part that cannot wait is bought now, in the cheapest published
  intervals, and the rest is planned when the prices arrive. The card says *Buying 12 kWh now, the
  rest when the prices are published.*
- If the prices are late and the latest safe start arrives, the remainder is charged at once. The
  departure is kept; only the price is given up. A plan bought without published prices is flagged.

The expected publication is the area's own publication time plus a 45-minute margin, worked out
in that time's zone, so a clock change cannot shift it. An area that states no time is expected at
13:00 Brussels time. Until the expected time the card says when the prices are due ("Waiting for
tomorrow's prices (~16:45)" in Great Britain); after it, the card names no time and SpotNav treats the
prices as able to arrive at any moment.

### The history profile

For a departure on a particular day ("Sun 4 Oct", up to seven days ahead) or on chosen weekdays, the
plan can reach past the last published price. SpotNav keeps a profile of the last four weeks for
each area, built in Home Assistant from the day prices it has stored: the median price and its spread
for every weekday and hour. It compares the cheapest published intervals with what the profile
expects for the hours that are not published yet.

If the unpublished hours were clearly cheaper (by more than one standard deviation of the spread,
after your tax, grid fee and VAT), it waits and says so: *Waiting for Sunday's prices (at 13:00), which have
been 30 % cheaper over the last 4 weeks*. It only waits while the charge can still be finished in time, buys what cannot wait, and
plans again each time prices are published. The profile only ever argues for waiting; what is
charged is always decided on published prices. Without a usable profile, or without a clear saving,
it plans on the published prices.

For an ordinary daily departure the profile only explains a wait for tomorrow's prices, or ends it
when the published hours are clearly cheaper than the expected unpublished ones.

The profile needs at least 21 of the last 28 days stored; until then there is no profile and the plan
uses the published prices. After you add a source, SpotNav fills the missing past days from it in the
background, one request at a time and two seconds apart, so a profile is usually there within minutes.
With an ENTSO-E key it then also fills a year of past days, for statistics, one request every two minutes.

### Fetching and caching

There is one price cache per Home Assistant instance, shared by every charger: two chargers on the
same area make one set of requests.

- Today's prices are asked for when they are missing, and tomorrow's from 5 minutes before the source's
  expected publication, until they arrive. Once both days are held, a check asks nothing.
- It checks every 30 minutes, every 5 minutes from 5 minutes before an area's expected publication until
  two hours after it while that area's tomorrow is still missing, and every hour once tomorrow is in hand.
  Each interval varies by ±10 % so installations do not ask at the same moment. After a failure it backs off
  from one minute up to 30 minutes.
- The area list comes with SpotNav itself; it is never fetched.
- Everything fetched is stored in Home Assistant, so after a restart the last prices are there at once.
  Day prices are kept for 400 days and then dropped, so the stored file stays a bounded size. Days stored
  before 2.0 (fetched from the SpotNav relay) are kept the same way and count for the profile and the
  charge history.

### When a source cannot be reached

The last good prices are kept and never relabelled as fresh. A plan already calculated is kept as it
stands, and the card says *The prices are stale: the last successful fetch is still being used.*
Nothing new is calculated from stale data. Once the source answers again, the prices and the plan update
by themselves. A source that is there but failing (Nord Pool unreachable, ENTSO-E asking to wait) shows no
notice: there is nothing to do but wait.

## The day document

This part is technical. Every source's day is kept as one JSON document per area and market day, in
one format, whatever the source. It is the format the app reads through the webhook's `price_days`
([API](api.md#charger-webhook)) and the format the SpotNav relay published before 2.0, so a reader of
those files reads these unchanged.

### A day

```json
{
  "v": 1,
  "area": "SE3",
  "date": "2026-10-05",
  "tz": "Europe/Stockholm",
  "start": "2026-10-05T00:00:00+02:00",
  "res": 15,
  "unit": "EUR/kWh",
  "prices": [0.00501, 0.00495, 0.003, 0.00271],
  "fx": { "SEK": 11.29 },
  "fx_date": "2026-10-02",
  "fx_src": "ECB",
  "src": "entsoe.eu",
  "published": "2026-10-04T13:06:23+02:00",
  "retrieved": "2026-10-04T13:06:23+02:00"
}
```

The real file has 96 prices; it is cut to four here. A Great Britain day looks the same with
`"market_tz": "Europe/Paris"`, `"res": 30`, `"fx": { "GBP": 0.85033 }`, `"src": "octopus.energy"` and
`"published": null`. A Netherlands – Zonneplan day has `"src": "zonneplan.nl"` and prices that already
include energy tax and VAT (`included: ["vat", "tax"]`).

| Field | Meaning |
| --- | --- |
| `v` | Always `1` for a day file. |
| `area`, `date` | The area and the market day. |
| `tz` | The day's calendar zone. A file may also carry `market_tz`; when present, that is the calendar. |
| `start` | The first interval's start, with the market calendar's offset. |
| `res` | Minutes per interval: 15, 30 or 60. It can differ between days of the same area. |
| `unit` | Always `EUR/kWh`. |
| `prices` | One price per interval. Element *n* starts at `start + n × res` minutes. There are no per-element timestamps. Prices can be negative. |
| `fx` | Exchange rates from EUR: local price = EUR price × rate. Empty for a euro area, and for an old day with no rate from near that day. |
| `fx_date`, `fx_src` | The date of the rate and where it comes from (`ECB`). Absent when `fx` is empty. |
| `src` | The source that produced the prices: `nordpool`, `entsoe.eu`, `octopus.energy`, `esios.ree.es` or `zonneplan.nl`. |
| `published` | When the source published the prices, or `null` when the source does not say. |
| `retrieved` | When they were fetched. |

Clock changes need no special case. Walk `start + n × res` in absolute time, not local wall time: a
23-hour spring day has 92 quarter-hours and a 25-hour autumn day has 100.

The prices are what the source published, converted to EUR/kWh. They contain only what the area's
`included` says. For Great Britain Octopus's pence are converted to EUR with the ECB rate in `fx`, so
multiplying back by `fx.GBP` gives Octopus's price.

### The history profile document

```json
{
  "v": 1,
  "area": "SE3",
  "tz": "Europe/Stockholm",
  "unit": "EUR/kWh",
  "generated": "2026-10-05T13:05:36+02:00",
  "from": "2026-09-08",
  "to": "2026-10-05",
  "weeks": 4,
  "hours": [
    { "weekday": 1, "hour": 0, "median": 0.01261, "std": 0.04668, "n": 16 },
    { "weekday": 1, "hour": 1, "median": 0.00916, "std": 0.04849, "n": 16 }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `tz` | The zone the hours are grouped in. |
| `generated` | When the profile was calculated. |
| `from`, `to`, `weeks` | The local dates the profile covers (the last 28 days) and how many weeks that is. |
| `hours` | One entry per ISO weekday (1 is Monday) and local hour (0 to 23). |
| `median`, `std` | The median price and the population standard deviation of that weekday and hour, in EUR/kWh. |
| `n` | How many prices went into it (four per hour for a quarter-hour area). |

A weekday and hour with too few prices is left out. An area with too little history has no profile
(`null` in `price_days`). The profile is built in Home Assistant from the stored days and recalculated as
days arrive.
