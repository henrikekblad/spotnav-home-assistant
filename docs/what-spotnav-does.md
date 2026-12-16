---
title: What SpotNav does
description: Charging, the house, the home battery, heating, hot water and solar. What each part does, what it needs, and whether it acts or runs in shadow.
order: 3
section: Get started
---

# What SpotNav does

SpotNav plans each part of your home on the same prices and the same forecasts, under the same main fuse. A part
that controls a device runs in **shadow** first: it shows what it would do and what that would have saved, and
writes nothing until you turn it on and a check has passed.

## EV charging

**Acts.** SpotNav starts and stops your charger and sets its current.

- Tell it the energy or the charge level you want and when you leave. It charges in the cheapest quarter-hours
  before that time, fees and tax included.
- It learns your car's real charging power and how much energy one percent of its battery takes.
- With a site, it keeps every phase under your main fuse and shares the room between chargers.
- With several cars at one charger, it works out which car is plugged in and asks only when it cannot tell.

Read more: [The charging card](card.md), [Charging strategies](strategies.md),
[Target state of charge](target-soc.md), [Which car is plugged in?](vehicle-identification.md),
[Site and load balancing](site-and-load-balancing.md).

## The house

**Shows only.** The house card writes to nothing.

- Live flows between the sun, the grid, the battery, the house, the car and the heat.
- A forecast of the house's own load for the next two days, learned from your meter and the outdoor temperature.
- What the battery earned and what SpotNav saved, per day, month and year.

Read more: [The house card](house-card.md), [Forecasts](forecasts.md).

## Home battery

**Shadow by default.** Control is opt-in and still in testing.

- SpotNav plans the battery for the next day or two: when to charge from the grid, when to hold, when to cover the
  house. You choose the mode: **Self-consumption**, **Balanced** (the default) or **Max profit**. Balanced sells from
  the battery back to the grid only when it is highly profitable, such as a price peak, and only what the house will not
  need before the next cheap hours; Max profit sells whenever the price gap is worth the battery's wear.
- Each night it compares the plan with what the battery really did. If your battery has its own optimiser (such as
  Sigenergy's AI mode), this is a benchmark against it.
- **Battery control** lets SpotNav run the plan on the battery. It starts only after a check that the battery obeys
  every command. No brand is marked as field-tested yet, so control stays in test mode (it logs what it would do)
  for everyone except [beta testers](beta-testing.md).
- On plants that take a power target per phase, a grid charge can use each phase's own room under the fuse.
- Without control, SpotNav can still tell another planner (Predbat, EMHASS, your own automation) when the car charges
  from the grid.

Read more: [Home batteries](home-battery.md), [The battery plan](battery-plan.md).

## Heating

**Shadow by default.** Control is opt-in.

- The heat card shows the wanted temperature, **Home** or **Away**, the coldest room and the heat plan for the day.
- SpotNav plans to lower the heat in expensive hours, within fixed comfort rules: never for more than 3 hours in a
  row, at most 6 hours a day, never at −15 °C or colder outdoors, and released at once when a room falls below the
  comfort band.
- **Control the heat** turns control on. SpotNav can steer through a relay on the pump's input, SG Ready, or, on some
  pumps, the pump's own integration. A short check runs first. It never writes a setpoint.
- The paths through the pump's own integration have not yet run on a real pump.

Read more: [Heat pumps](heat-pumps.md).

## Hot water

**Shadow by default.** Goes live only behind **Control the heat**, and only after its own gate.

- SpotNav learns when your household uses hot water and plans the tank's reheat into the cheap hours before it.
- In shadow it shows each planned run and what it would have saved.
- It starts steering after at least a week of shadow in which it hit at least 70 % of your peaks and saved money.
- Where the pump can start a hot-water run that ends by itself, the heat card has a **Hot water now** button. It
  works from the start and is yours: SpotNav never stops it.

Read more: [Hot water](hot-water.md).

## Solar

**Acts for charging.** The forecasts behind it run in the background.

- The **Solar** strategy charges the car from surplus only. **Hybrid** mixes the sun with cheap grid hours and holds
  back when the forecast promises sun.
- SpotNav corrects your solar forecast against what your panels really produced.
- SpotNav also makes its own solar forecast. It is logged and scored each night but does not feed any plan yet.

Read more: [Solar](solar.md).

## What SpotNav never does

- It never takes over a device that another controller runs. It watches and says so.
- It never skips a safety rule: the fuse, the write limits, the comfort band and the read-back of every write.
- It never stops a boost or a charge you started yourself.
- When it stops controlling something, it puts back what it found, as below.
- It never switches a relay on and off within minutes (short-cycle protection, below).

## Short-cycle protection

Every relay SpotNav switches on its own plan keeps a minimum on time, a minimum off time and a cap on starts. A device
with stricter rules of its own keeps them; the table is the floor. These are conservative defaults chosen for the kind
of load, not figures from a standard: a compressor needs time for its oil to return and its pressures to even out (a
common anti-short-cycle delay is 3 to 5 minutes), and a contactor wears with every switching.

| Load | Minimum on | Minimum off | Starts | Its own rules (stricter, kept) |
|------|-----------|-------------|--------|--------------------------------|
| Heat pump relay (lowering) | 10 min | 10 min | 3 an hour | 45 min lowered, 1 h between, 6 writes a day |
| SG Ready raise | 10 min | 10 min | 3 an hour | 30 min raised, 1 h between |
| Pool heat pump | 10 min | 10 min | 3 an hour | 30 min on, 10 min off, 6 starts a day |
| Pool circulation | 5 min | 5 min | 4 an hour | 30 min on, 15 min off, 2 an hour, 8 a day |
| Water heater, spa heater, sauna | 2 min | 2 min | 6 an hour | the water heater's 8 planned switchings a day |
| Charger switched whole (a resume after a load-balancing pause) | | 2 min | | 2 resumes in 10 minutes, then 15 minutes none |

A safety stop is never held back: the main fuse, the import target, the pool's interlock and faults, the sauna's door,
the longest run, a cold house or a cold tank, and the water heater's fail-safe on. Neither is anything you do
yourself: a "now" press, a change at the panel, a hand-back.

## When SpotNav lets go

What SpotNav hands back, and when:

- **Turning a control off, disabling, reloading or removing the site, and Home Assistant's stop.** The heat
  relay and the SG Ready contacts SpotNav holds are opened, a heat curve offset it lowered is written back, the
  zones' thermostats get your setpoint back, a water heater it held off is turned on, and the pool, spa and sauna
  get your values back. Only where the device still reads SpotNav's value: a change you made yourself wins. What
  could not be handed back in time (a switch that did not answer, the pool's circulation running on after its heat
  pump) is handed back at the next start. If the site is removed before that, the log says what to set back by
  hand. A hot-water boost always ends by itself and is never stopped.
- **Turning load balancing off, taking a charger off the site, disabling or removing the site.** A charge that
  load balancing held back is started again while it is still wanted. After a reload or a restart, load balancing
  resumes it by its own rules. Its safety stop is resumed by load balancing itself, 5 minutes after the first stop
  of a plug-in, twice as long after each further one, at most 30 minutes.
- **Removing or disabling a charger in SpotNav.** The charger is started again only if the stop was SpotNav's own
  and its control still reads off: waiting for a cheap hour, held by load balancing, the sun gone, a target
  reached. A stop by you, the charger's app or anything else stays. The current the charger had before SpotNav first
  set one is written back, where SpotNav knows it. A zappi that rests in its Eco+ in place of a stop (one that
  needs a PIN or a charge card for each session, see [Solar](strategies.md#solar)) is set to Stopped. Nothing else
  is changed. While a charger is disabled, load
  balancing leaves it out; enabled again, SpotNav takes it on afresh, with your settings, as a new charger.
  A charger removed while it is still disabled is not written to again: it was handed back when it was disabled.
- **Reloading a charger, and restarting Home Assistant.** The charger is left as it is, and SpotNav takes it up
  again where it left off when it comes back.
