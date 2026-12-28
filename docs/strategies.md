---
title: "Charging strategies"
description: "Cheapest, Solar and Hybrid: how SpotNav plans a charge with each."
order: 11
section: Charging
---

# Charging strategies

For everyone who charges with SpotNav: what the cheapest, solar and hybrid strategies do and how to choose between them.

A charger has one strategy at a time, chosen in the card (**Strategy**). A strategy that cannot
work on this installation is listed as unavailable with the reason.

## In short

| Strategy | What it does | What it needs | Choose it when |
| --- | --- | --- | --- |
| [Cheapest](#cheapest) | Buys the energy you asked for in the cheapest quarter hours before your departure. | A charger and a price source. | You charge from the grid and want the lowest price. |
| [Solar](#solar) | Charges only from surplus sun, following it with the charger's current. | A [site](site-and-load-balancing.md) that can measure the surplus (power per phase, or the meter's total grid power). | You have solar panels and no deadline. |
| [Hybrid](#hybrid) | Cheapest, but may hold back grid energy where the forecast expects sun. Never late because of it. | A site and a solar forecast source; without a forecast it plans like Cheapest. | You have solar panels and a departure to meet. |

Whatever the strategy, **Start** and **Stop** hand the charger to you until the car is unplugged, and load
balancing still keeps the main fuse safe.

## What every strategy shares

The plan is calculated from the charger's settings: price area, current in amps, the
energy to charge (or a [target state of charge](target-soc.md)), the charger's **Charge periods**
(automatic by default, see [Cheapest](#cheapest)), and an optional departure time. The card marks what is missing.

- **Automatic execution.** Home Assistant installs the plan and starts and stops the charger at
  the planned times. It survives restarts. **Pause** suspends automatic execution until the next
  period, until tomorrow, or until you resume it.
- **Start and Stop pause Auto for the plug-in.** Pressing **Start** or **Stop** (in the card, the app,
  with a button or any other manual path) hands the charger to you: Auto, schedule and strategy alike,
  is paused until the car is unplugged. Nothing automatic starts or stops the charger meanwhile (no plan
  period, top-off, hold, solar or hybrid); load balancing still keeps the fuse safe, and a site's
  [import target](site-and-load-balancing.md#holding-the-chargers-under-the-import-target) holds a
  Start as it holds a plan, until *Release the import target for this charge* sets it aside until the car is
  unplugged or the charge is done, by noon at the latest. A **Start** also
  ends when the car ends the charge by itself (full, at its limit, or no longer drawing): Auto then
  resumes and plans again without starting the period that is already running. When the car's state of
  charge read then shows it full for the plan (at its target, or at its own limit when the plan charges
  to it), no later period starts it again while it stays plugged in, unless its state of charge drops
  by a couple of percent; a car that only stopped drawing, or whose state of charge cannot be read, is
  charged by the later periods as planned. A **Start** while the charger says no car is
  plugged in is refused. A **Stop** with no car plugged in means "do not charge when I plug in": it
  lasts through the next plug-in (also one made while Home Assistant was down) and ends at the unplug
  after it, and a charge the charger begins by itself meanwhile is stopped at once (at most once every
  30 seconds; a charger that keeps charging, or begins again, after three stops within ten minutes is left
  alone, the status says so and the phones chosen for notifications are told, until the person acts or
  the car is unplugged).
  A **Start** or **Stop** always reaches the charger first, and holds even if the pause cannot be saved
  (the save is tried again); a restart of Home Assistant before the save succeeded loses the pause, and Auto
  goes by what it had saved before the press. **Resume** (or picking another pause)
  gives the charger back to Auto at once.
  The status says *Stopped manually – until the car is unplugged* or *Charging manually – until the car
  is full or unplugged*. The pause survives a restart. On a charger that cannot tell when a car is
  plugged in, only Resume ends it, and the status says so.
- **Settings are one record.** The card, the app and the entities all edit the same settings.
  A write names the revision it edited, so two clients cannot silently overwrite each other.
- **Prices** come from the source your Home Assistant uses for the area (Nord Pool, PVPC or Octopus
  Energy through Home Assistant, or your own ENTSO-E key), exactly as published: EUR per kWh with each
  area's currency, units, time zone and the day's ECB rate, which the planner applies. Home Assistant
  never guesses a price. Fiscal components (VAT, energy tax, grid transfer fee) can each be off, use the
  area's suggestion, or use your own value. See [Prices](prices.md).
- **Tomorrow's prices** are published in the afternoon. If a deadline needs hours that are not
  priced yet, SpotNav buys what it must now and plans the rest when the prices arrive. Part of
  a plan that had to be bought without published prices is flagged.

## Cheapest

Buys the required energy in the cheapest quarter-hours before the departure time. With no departure
time the plan covers the priced horizon.

**How the charge is split into periods.** The charger setting **Charge periods** is **Automatic** by
default. Every start costs something: the car wakes, the contactors close, the onboard charger ramps
up, a cold battery is warmed again, and one more command to the charger or the car can fail. So the
planner counts a start cost for each period, a quarter of a kWh at the average price of the window it
plans in (so it means the same in every currency and at every price level), and picks the plan that is
cheapest with those starts counted. Each period is at least half an hour; a need of only one
quarter-hour is one quarter-hour.

- Two cheap stretches split by a quarter-hour that costs only a little more become one period: at
  11 kW that is up to about 9 % more expensive than the quarter-hour it replaces, at 3.7 kW about 27 %.
- A clearly expensive peak in between is never bridged: the charge stops for it and starts again.

Choose **1 period** to **8 periods** instead and the planner keeps to at most that many periods, with
no start cost and no shortest period: exactly the cheapest quarter-hours that fit, as before. One
period charges in one block. Hybrid's grid part follows the same rule; solar charging starts and stops
with the sun as before.

**Equal prices charge late.** When several quarter-hours cost exactly the same (a flat price, or a
fixed price that does not change through the day), SpotNav picks the latest ones before the
departure. The car stands plugged in, starts as late as the prices allow and leaves with the freshest
charge. Earlier versions picked the earliest of equal quarter-hours, so a flat day started the charge
at once.

**A departure on a particular day.** In the card's Plan dialog, next to the departure time, you can
choose a date up to seven days ahead ("Sun 4 Oct"); clearing it returns to a departure that repeats
every day. With a date the plan reaches that far, but SpotNav still only charges in prices that are
published. If the weeks behind show that the same weekday and hours that are not published yet were
clearly cheaper (more than one standard deviation of the spread, from the prices Home Assistant has stored),
it waits and says so: *Waiting for Sunday's prices (at 13:00), which have been 30 % cheaper over the last 4 weeks*. It only waits while the
charge can still be finished in time, buys what cannot wait, and plans again each time prices are
published. Without a usable history, or without a clear saving, it plans on the published prices.
A date that has gone by is ignored and forgotten the next time the settings are saved.

**Only some weekdays.** In the card's Plan dialog, under **Every day**, the weekday buttons choose
the days a daily departure applies on (all seven by default). On a day that is not chosen there is no
departure and the plan runs to the next chosen day, with the same rules as a departure on a particular
day: it charges in published prices and may wait for cheaper unpublished hours. A date you pick
yourself overrides the weekdays.

**Departures from a calendar.** In the Plan dialog, under the departure, you can choose one of Home
Assistant's calendars (any calendar integration). The first event of a day is that day's departure, in
place of the daily one; later events the same day are not departures (the car leaves once a day), also
when the first has gone. An all-day event is a departure at the daily time, unless a timed event that
day starts earlier. A target in the event's title or description (`mål: 80`, `80%`, `30 kWh`) is used
for that departure. Days without an event keep the daily departure, unless you tick **Only the
calendar decides**: then a day without an event has no departure and the plan runs to the next event
(with no event in the next seven days there is no departure, and the plan uses the cheapest hours
known). With only the calendar deciding, a date you chose is not used and is cleared when you save. Otherwise a date you choose still comes first. If the calendar cannot be read, the daily departure is used
until it can, also when only the calendar decides: a car that must leave is better charged by the daily
time than not at all. In the dialog, ticking **Only the calendar decides** hides the weekdays and the date and calls the time the fallback if the calendar cannot be read. Without a calendar in Home Assistant the dialog says to add one. The dialog says which of these applies.

**Plugging in and unplugging.** SpotNav plans again a few seconds after the car is plugged in or
unplugged, and again the moment the departure passes, without waiting for the next price. While the
charger says the car is unplugged, the car's level moving (a car on the road reports a lower level every
few minutes) does not plan again; the plug-in plans from the latest level. A car
plugged in while a planned period is running starts charging at once, unless Auto is paused (your own
Start or Stop pauses it until the car is unplugged), the car ended a charge you started in that
period (or since it was plugged in, when it was full), solar charging owns the charger or load balancing has no room for the minimum current. A charge the charger starts by itself inside a planned period counts as the plan's, so it stops with the
period or when the need is met. A charger that says the car finished by itself (an Easee's *completed*, for one)
gets a window's start once per plan: if the car takes nothing, no further starts are sent until the plan's target,
departure changes, the car's level drops, or the car is unplugged or charges again. With no level of the car read
since that shows room, not even that one start is sent ([the car ends the charge](target-soc.md)). A charger's finished state after
SpotNav's own stop is read as that stop, also after a restart. A new plan sends no stop to a charger that says no car
is plugged in. A period's end stops only the plan's own charge: one you started (**Charge now**, also on a charger without Auto) or the sun started goes on past it. Plugged in between periods, it waits for the next one as before. Only a
status that shows a car there or gone counts as a plug-in or an unplug: a fault, an offline or updating
charger, OCPP's Unavailable and a Wallbox's Ready (shown with or without a car) say nothing either way. When
the need is met before the plan has run out (the target is reached, or the requested energy has been
delivered, also by **Charge now** or by the sun) the periods still ahead are cleared and the charge a
period started is stopped; a charge you started yourself goes on.
A period's start the charger acknowledges only after 30 seconds, while a new answer to wait lands, drops the plan once the start reads unanswered and off; the charge that then arrives is the charger's own, which SpotNav does not stop.

**Charging on after a missed departure.** When the departure passes with the car still short of what the plan
was for (its target, by the rule that ends a plan as reached: a reading within 1 percentage point, an estimate
within 3; or its requested energy, as counted), still plugged in, and with Auto not paused (your own **Start** or
**Stop** pauses it), SpotNav charges on at once, whatever the price, instead of leaving the car idle until the next
departure's cheapest hours. It goes on until the first of: the need is met (the plan ends as reached, as ever), the
car is unplugged, you press **Stop** or pause Auto, three hours after the departure, or the car ends the charge
itself (full, or its own limit). It is the plan's own charge at your set current: load balancing, the fuse, the
import target and a safety stop's hold and resume apply as to any planned period. An amount counted with an energy
register ends once the missing energy is delivered; without one, the period holds what was missing at the planned
power. A charge you started (**Charge now**) and the car's minimum charge level keep their own rules. Nothing
changes without a departure, when the need was met, or when the car had been unplugged. Only the departure's own
moment starts it: Home Assistant starting again after the departure never does, and a restart while it runs goes on
to the same end, never later. The status says *Charging after the departure: the target was not reached (68 % of
100 %, at most until 09:00)* (the delivered and requested kWh for an amount); one that ends at its three hours still
short says so until the car is unplugged, with no notification (*The charge will not be ready by the departure* was
sent before it). Afterwards the next departure is planned as ever, counting the energy delivered meanwhile. Not for
the **Solar** strategy, which has no departure to miss.

**Counting the requested energy.** With a departure, energy delivered since that departure's
previous occurrence counts toward the request, also across unplugging and plugging in again. With no
departure, each plug-in starts a new count; a charger that cannot report a plug-in starts one with the
first charge after the request was met that neither you (**Charge now**) nor the sun started. The count comes from the charger's energy register; a register
that starts again from zero at each plug-in is counted on. A reading that drops for a moment (a charger
that restarts) or rises by more than the charger can have delivered while it was charging is not
believed, so it never ends a plan; a count that a later reading proves false opens the need again
once it stands at least 0.3 kWh below the request for two minutes, so a register wavering at the
request does not stop and start the charge. If the register cannot be read, the last
remaining energy it showed is kept rather than buying the whole request again, and with no register
at all the charger's recorded charges since the count began are used; the status says so either way,
though a register that was read and is unread for less than half an hour (Home Assistant restarting, a
charger that has not sent its first reading yet) is not reported, and the plan follows its next reading at once.

**A charge that falls behind is planned again.** While a planned period runs, SpotNav compares once a
minute the energy delivered since the period began (the same count as above) with what the plan expected
by now. When the charge is 0.5 kWh or more behind on two checks at least a minute apart (a cold battery, a
car that limits itself), the rest is planned again at once, counting what was delivered, so more
quarter-hours are bought, later or right after the running period; at most once every five minutes. A
period that delivered less than 80 % of what the plan expected of it is planned again just after it ends.
A shortfall SpotNav made itself (load balancing pausing or lowering the current, a home battery's band, a
phase switch, the sun) is not planned again while the period runs, since it may lift any minute, but the
rest is planned again when the period ends. Both sides are counted between two readings of the energy
meter, so a meter that reports every few minutes is not taken for a car falling behind; a period's end is
judged once the meter has reported after it (at most 20 minutes later). Not judged: the first two minutes
of a period (a car waking up), a charger that is not charging or a car that is ending the charge (full, or
no longer drawing), a meter that has not reported for ten minutes or not yet within the period, and a
charger without an energy count. A replan that changed nothing doubles the wait before the next one. Such
a plan is installed quietly: no new notice is sent for it during the plug-in, and the log says it once per
period.

**The plan counts on the power the car really draws.** The plan counts the charger's current times its
phases (16 A on three phases is about 11 kW). A car whose onboard charger takes less gets too few
quarter-hours. SpotNav therefore learns what the car draws at the plan's full current, from the minutes of
a planned period in which nothing of SpotNav's held the current back: the charger at the plan's current,
no load balancing limit or pause, no phase switch, not solar, and the car below 90 % when its level is
known. It is kept per car when the charger knows which car it charges, else per charger, as the median of
the last five plug-ins. Once there are at least 20 such minutes over two plug-ins, the plan counts on the
lower of the learned power and the current's power; the card's plan, its times and its cost follow. It is
never above the current's power, never below the power at the charger's least current (on one phase while
the car's onboard phases are not set), and never lowers the current SpotNav sends. A restart during a
plug-in does not count as another plug-in. A change of the phases the charge uses, the voltage between phases or the
charging current starts the learning again. There is no setting.

**The end of a charge near full is counted at half the power.** Above 90 % a car slows down by itself (a Tesla at
11 kW took 57 % of that from 93 % on, and less towards 100 %). For a target above 90 % on a level the car reported,
the plan counts the part of the need above 90 % at half the power, so its periods are longer by the time that part
takes. The part below 90 % stays at full power, and so does a need in kWh and a level nobody read (a full charge is
then planned). At equal prices the latest quarter-hours are still chosen: the block starts earlier and still ends at
the departure. The plan's cost counts what each quarter-hour delivers. There is no setting.

**A site's import target.** Where the charger's site has an
[import target](site-and-load-balancing.md#holding-the-chargers-under-the-import-target) and load balancing is on,
the plan counts on no more than the target leaves the car: the target less the house's mean over its last 24
measured hours (its load now until an hour is measured), never below the power at the charger's least current. The
plan then buys the quarter-hours the held charge needs. A period the hold keeps short anyway (the house drew more
than usual) is planned again at its end once it is half a kWh behind (not only below the usual 80 %), so what the
target keeps back each period does not add up. When the held power can no longer deliver what the plan needs before
the departure, the plan's *If the car cannot be ready in time* decides: ask (a daytime notification with *Take what fits* and *Allow the peak* for that departure),
release the target by itself (the plan then counts on the car's own power), or hold it and say what will be missing.
The car's minimum level is charged at once whatever the target.

**A target counts on the energy one percent of the car's battery really takes.** A target's need is
the battery size x (target - level) / 100, divided by the charging efficiency (0.9). A battery size that
is off (an aged pack, net against gross capacity, a guess) or a real efficiency far from 0.9 (a cold pack,
one phase, a low current) makes the plan buy too little time or too much. From the energy count and the
car's level only their ratio can be seen, the wall kWh one percent takes, and that is what SpotNav learns
per car, at the same once-a-minute look at a planned period. A sample is a stretch of one plug-in of one
identified car between two fresh readings of its level from the same source, the charger or the car (not an
estimate, at most three minutes old when seen), with the level at least 10 points higher at the end; the
energy is the count's value when each reading was made (a meter that stands still is believed only while
the charger is not charging). A charge over several periods is one sample, counted once the plug-in ends. An
unplug, another car (or none identified), another source of the level, a meter that went back or a level
that fell starts again; a restart keeps the start. A sample must mean an efficiency between 0.70 and 1.0
for the car's battery size (without one, a battery of 5 to 200 kWh at 0.9, so a plug-in hybrid learns too); one outside is not kept, and a
battery size changed later drops the samples that no longer fit. Once at least three of the last five agree
within 10 % of their median, the need, what a plan short of the departure reaches and the level estimated
between the car's readings (which a replan and a stop on an estimate use) count on the median of those that
agree, so a car that really charges at 0.8 gets about 12 % more energy planned and is not stopped early. The card shows the same need, and its target slider works one out the
same way. A fixed amount of kWh is never changed by it, nor is the room a battery has left. There is no
setting.

**No more than the battery has room for.** When the car's level (a reading or an estimate) and its battery
size are known, a requested amount is capped at the room left: battery size x (the car's own charge
limit, else 100 %, minus the level) / 100, divided by the charging efficiency. A car at 96 % with 77.4 kWh
is planned 3.4 kWh, not the 43.5 kWh asked for, and the status says *Limited to 3.4 kWh: the car is almost
full*. Such a charge, like a target at or above the car's own limit (or 100 %), is ended by the car: SpotNav
keeps it on within the planned periods and never stops it on an estimate or the delivered energy; a car
that then stops taking current is full, not a fault. The card's and the app's kWh slider goes no higher
than that room.

**The car finishes, even past the last period.** A car near its own limit lowers the current over the
last half hour or so, so the plan's last period can end while it still draws. For a charge the car ends
itself, SpotNav then keeps the charge on until the car stops drawing by itself (no current, or the car
saying it wants none, for two minutes in a row), at most an hour past the period's end and never past
the departure. The status says *Charging until the car is full (at most until 06:40)* meanwhile, and a
car that stops is told as *Charging complete: the car is full*; reaching the hour ends the charge as the
period's end would have, with no warning that it stopped. A Stop, a pause or the car being unplugged ends
it at once, load balancing still limits and pauses it, and a car that has already stopped drawing when
the period ends is not kept on. A target below the car's limit, or an amount the battery has room for,
still ends with its last period.

**A full car is left on.** When such a charge ends with the car having stopped drawing by itself (it
finished in the top-off, it had already drawn nothing for two minutes when the last period ended, or it
stopped inside a period with its state of charge read full), SpotNav does not stop the charger: it stays on, so what the car draws
on its own afterwards, such as cabin preconditioning before the departure or the cell balancing some cars
do at 98–99 %, comes from the grid and not the car's battery. The status says *The car is full. The
charger is left on, so preconditioning and balancing draw from the grid.* It stays on until the car is
unplugged, you press Stop, the charger is turned off, or the next plan's period takes the charge over;
load balancing still limits and pauses it. When the car is unplugged, or the charger has said nothing about
the car for a while and then reports one again, SpotNav stops the charger once, as the end of the plan
would have, so the next car charges only when a plan or you start it. A car that only paused when the last
period ended is given the top-off's hour instead. A car still drawing when the hour after the last period runs
out is stopped as before, and so is a charge on a charger that cannot tell whether the car draws (no
current, power or status), a target below the car's limit and an amount the battery has room for. A
restart of Home Assistant forgets that the charger was left on: the charge is then treated as one the
charger began by itself.

A daily departure whose morning lies beyond the last published price (before the afternoon
publication) waits for the publication when that is safe. The history only explains that wait
(*Waiting for Saturday's prices (at 13:00), which have been 30 % cheaper over the last 4 weeks*), or ends it when the hours still available
are clearly cheaper than the expected unpublished ones. Without a clear signal nothing changes.

## Solar

Charges only from surplus solar power, modulating the charger's current with the surplus.
Requires a [site](site-and-load-balancing.md) whose measurements let SpotNav compute the
surplus: derived phase measurement from power and voltage, or a direct (current per phase) site
that also has the meter's **total grid power** (see
[Total grid power](site-and-load-balancing.md#total-grid-power)), and optionally the
charger's own measured current and a house battery power sensor. The card says when a site
cannot, and for a direct site without the total it says the meter's total grid power is needed.

- Following the surplus works without active load balancing, on a direct site too and on a
  single-phase charger whose phase is not set. Where active load balancing writes the charger's
  current (a derived site with it turned on), it applies the sun's current through its own damped
  write. Anywhere else SpotNav writes the sun's current itself: never above the charging current
  set in Auto (so never more than a plain start at that current would draw), only when it changes,
  at most once every 20 seconds, never to a paused charger and never while a stop is on its way.
  The site's `solar_surplus` attribute and diagnostics say which writes it (`solar_current_writer`:
  `active_control`, `solar`, or `none` for a charger whose current cannot be set).
- The surplus is computed from the site's energy balance (grid, house battery and the car's
  own draw), never from export alone, so that the car's draw does not count as surplus.
- The sun asks the charger for as much as the surplus carries, up to the charger's own maximum (the
  lowest maximum its current entities state, the same top as the card's current slider; 32 A when
  none states one) and never above the charging current set in Auto, as a planned charge. A 32 A
  single-phase charger thus takes about 7.4 kW of sun, a 32 A three-phase one about 22 kW. On a site
  that knows its main fuse, the sun never asks for more than each phase the car uses can still carry
  within the fuse and its safety margin, whether load balancing is on or not; with it on, load
  balancing also keeps every phase within the fuse. A changed maximum (or a phase switch) is
  followed at the next reading.
- A charger whose current cannot be set (start and stop only) is not modulated: it starts only when the
  surplus covers its whole learned current (its *switched current*, see
  [Chargers that can only be switched on and off](site-and-load-balancing.md#chargers-that-can-only-be-switched-on-and-off)),
  and stops once the surplus, with its own draw added back, stays below that current for the stop delay.
  A fixed 16 A charger therefore waits for about 11 kW of surplus on three phases, instead of starting at
  6 A and importing the rest. Hybrid shares the surplus the same way, and the minimum on and off times
  bound how often it switches.
- Charging starts after the surplus has held for a while and stops after it has faded, to
  avoid rapid switching. With no usable measurement it stops rather than guesses.
- A charge starts at the minimum current and stays there for two minutes while the car's own draw
  shows the surplus is real; only then does the current follow the surplus, by a single amp only once
  the surplus has stayed there for ten seconds. Under *car first* a start that counted a charging house
  battery is stopped at once if the battery then turns to feed the car (judged when the charger's reading
  shows the car drawing at least 70 % of its current, or when the shortfall has lasted 30 seconds, so a
  charger reading that lags the battery's is not taken for it), and a charging battery is not counted again for ten minutes (twice as long after each
  such start, up to four hours). A discharging battery never counts as surplus.
- A charge the charger begins by itself (at plug-in, say) is decided on the first reading: with a
  surplus for the minimum current it is kept as a solar charge at the minimum and checked like a start,
  otherwise (or with no usable reading) it is stopped at once, with no fading time to ride out. A
  charge you start with **Start** is yours and is left alone.
- After you press **Stop** or **Start**, the sun neither starts nor stops the charger until the car is
  unplugged or you resume Auto (see *Start and Stop pause Auto for the plug-in* above), also after a
  restart. A false battery credit's wait also outlasts a restart.
- Solar follows what the charger reports. When the car ends the charge by itself (the connector says
  *Finishing* or *SuspendedEV*, or the car draws nothing for five minutes), the status says
  *the car is full* when it is at its own charge limit, and then nothing starts until the car is plugged
  in again; otherwise it says *the car stopped charging* and when it is tried again: after 30 minutes,
  twice as long after each charge the car ends again, up to four hours. A new plug-in, a state of
  charge that has fallen, or a higher charge limit or target ends the wait at once. The wait, and what
  the car ended at, outlast a restart and a switch to another strategy and back. A charge something
  else turned off is an ordinary stop. A charger that is not charging draws nothing, whatever its
  current sensor still shows. A charger that says no car is plugged in is never started by the sun and
  holds no share of the surplus; a charge the sun ran there simply ends, with no stop sent. Its status
  says *Solar · surplus available (4.2 kW)* while the surplus would start a charge (the same
  minimum a start waits for), else *Solar · no car plugged in*. Hybrid keeps showing its plan.
- Switching strategy while a charge runs hands it over rather than stopping it. To **Solar**: when the
  sun's rules would keep the charge going (the surplus covers the charger's minimum, as for a charge
  that runs), the sun takes it over and sets its current from the surplus; otherwise it is stopped
  once. To a strategy with a plan, inside one of its periods: the plan keeps the charge. Outside the
  plan's periods with no sun to carry it, the charge is stopped once, and the status names the next
  period.
- **Solar charging by the charger itself** (a myenergi zappi, with no setting for it): a zappi cannot be given a
  current, so switched whole it would start on the sun only at a surplus that covers its whole charging power,
  where its own Eco+ follows the surplus from 1.4 kW. SpotNav therefore hands the sun to the zappi and only
  chooses its mode: Eco+ for the sun, Fast for the grid, Stopped. This holds on a site with no home battery (the
  charger and a battery would take the same surplus, each by its own reckoning); beside a home battery the zappi
  is switched whole, as any charger without a current is (but a zappi that has learnt to rest in Eco+, below, rests
  there beside a home battery too). The rules:
  - Under Solar, and under Hybrid outside a planned period, SpotNav selects Eco+ as soon as a car may charge on
    the sun, whatever the surplus. The charger then starts, follows and pauses by itself, and SpotNav sends
    nothing more: no start delay, no stop for want of surplus, no current, no phase switching of SpotNav's. Only
    after a stop does the usual five minutes pass before Eco+ is selected again. Under Solar the status says
    *Solar · the charger follows the surplus itself*, charging or waiting; Hybrid shows its plan's line.
  - A planned period selects Fast, also when the car already charges on the sun, and at its end the charger goes
    back to Eco+ with no stop in between. The car's [minimum charge level](target-soc.md#minimum-charge-level)
    selects Fast too.
  - Stopped is selected when the car has what it needs, when the car ends the charge by itself, when you press
    Stop, and when load balancing pauses the charger. A pause by load balancing comes back to Eco+ by load
    balancing itself, once there is room for the zappi's whole charging current: in Eco+ it may draw all of it
    (its boost, a Minimum Green Level below 100 %). Until then the sun selects nothing, so an overload is never
    answered by Eco+ again two minutes later.
  - **A zappi that needs a PIN or a charge card for each session learns to rest in Eco+.** On a zappi whose
    sessions a charge point operator authorises (OCPP), Stopped ends the session, and no command begins another:
    it leaves Stopped only when the PIN is entered or the card is held at the charger. SpotNav finds that out by
    itself. When such a zappi refuses two starts out of Stopped in a row (the mode that was asked for shows, and
    Stopped reads again at the zappi's next report, twice within half an hour), SpotNav remembers it for that
    charger, and from then on puts it in Eco+ wherever it would have selected Stopped, under every strategy: Eco+
    draws the surplus only and keeps the session open. It costs one restart at the charger, once. There is no setting for
    it, most zappis never learn it, and adding the charger again forgets it. The log says it as a warning when it
    is learnt. It is unlearnt when the zappi later takes two starts out of Stopped in a row (it charges, or the
    mode asked for still shows three minutes on): what read as two refusals was something else, such as Stopped
    chosen twice in the myenergi app, and the zappi is stopped with Stopped again. A start in the first quarter
    of an hour after a plug-in does not count: a PIN typed at the charger just then looks the same.
    - A planned period still selects Fast, and its end goes back to Eco+. So does your own Start.
    - Your Stop rests it in Eco+ too, and the card says the session stays open and the charger may still charge on
      surplus sun. To end a charge on the sun as well, choose Stopped at the charger.
    - A stop ends the zappi's own boost. If a boost (manual, smart or its timer) charges the car when the target
      is reached or you press Stop, SpotNav ends the boost through the myenergi integration and leaves the zappi
      in Eco+. A boost that begins later, while the zappi rests, is not ended, except under your Stop.
    - Under your Stop the first boost that begins is ended too, once, when SpotNav first sees it. A boost you
      start at the charger after that is yours and stays, until the car is unplugged. The zappi's boost timer
      reads the same as a boost started at the charger: once one boost was ended, a timer boost stays as well.
      After a restart of Home Assistant a boost seen under your Stop is ended once more.
    - Ending a boost needs a version of the myenergi integration that has its stop-boost service. With an older
      one SpotNav cannot end a boost, so the car may charge past its target, and the log says so once.
    - Only a pause by load balancing for an overload still selects Stopped: in Eco+ a zappi with a Minimum Green
      Level below 100 % can still import, and the fuse comes before the session. Load balancing puts Eco+ back
      itself when there is room for the whole charging current, and nothing else does before that, also after a
      restart of Home Assistant. The PIN is needed after it.
    - Under Cheapest and after a reached target such a zappi still takes surplus, and a grid share too with a
      Minimum Green Level below 100 %.
    - **Beside a home battery, fit the zappi's storage CT.** Such a zappi rests in Eco+ there too, since a lost
      session is worse. Eco+ then follows what the zappi itself measures: without its own CT on the battery, set
      as storage in the zappi, it takes the battery's discharge for surplus and may drain the house battery into
      the car.
    - Removing or disabling the charger in SpotNav selects Stopped on a zappi that rests in Eco+. A restart of
      Home Assistant leaves it in Eco+.
  - A zappi that does not take Eco+ is asked again after two minutes, then at twice the wait each time, up to
    every half hour, and the status says *Solar · the charger does not take its solar mode. It may first need a
    PIN or a charge card at the charger.* Entering it there puts the charger on Eco+ by itself.
  - A full car is told by the zappi's own status (Completed), which its plug status alone does not say.
  - A mode you choose at the charger is not kept: Fast, Eco or Stopped chosen there is put back to Eco+ while the
    sun has the charger. Start a charge from the grid with **Start** or **Charge now** in SpotNav, and stop one
    with **Stop** there.
  - **Turn off the charger's own boost timers.** In Eco+ a zappi's boost timer charges at full power from the
    grid. SpotNav cannot switch it off (the integration has no entity for it), so the card names it as one of
    the charger's own modes working against SpotNav while it runs. Only on a zappi that has learnt to rest does a
    stop of SpotNav's end a boost that runs then (above); on any other zappi the stop selects Stopped, which ends
    it too.
  - The energy the car took and the share of it that was the sun's are counted from the charger's own power.
    A charge the zappi's boost timer begins while nothing charges is an entry of its own in the charge history,
    started by nothing of SpotNav's, and so is the sun's next charge after it. A boost that begins while the car
    already charges on the sun joins that entry, and after a restart of Home Assistant the sun's next charge joins
    the boost's.
  - Load balancing reckons the charger at its whole switched current while it charges, as before, so it may
    pause it sooner than its draw in Eco+ asks for. The charger's own fuse protection stays in charge of what
    it draws on each phase.
  - **Keep the zappi's Minimum Green Level at 100 % beside an import target.** Below 100 % the zappi starts in
    Eco+ on less surplus than its lowest power and takes the rest from the grid, which the
    [import target](site-and-load-balancing.md#demand-charge-and-import-target) counts. The charger's settings in
    the card say so then.
  - If Home Assistant stops, the charger stays in Eco+ and goes on charging on the sun, past the target.
  - A zappi added before this stores no Eco+ option, and one added before its plug status was read has no status
    sensor: remove it from SpotNav and add it again.
  - A home battery added to the site later ends it: the sun is SpotNav's again, and the zappi is switched whole.
- **Solar charging by a Peblar's Pure solar** (no setting for it either): a Peblar with a power meter configured
  offers the solar modes on its *Smart charging* setting, and Pure solar charges on the surplus alone. SpotNav then
  hands the sun to the Peblar, on a site with no home battery, as it does to a zappi above:
  - Under Solar, and under Hybrid outside a planned period, SpotNav selects Pure solar and turns the charge on as
    soon as a car may charge on the sun, whatever the surplus. The Peblar then starts, follows and pauses by itself,
    and SpotNav sends nothing more. Its own pauses for want of sun are not the three pauses in ten minutes that
    SpotNav keeps to. The status says *Solar · the charger follows the surplus itself*.
  - A planned period, the car's minimum charge level and your own Start select Default, and at the period's end the
    Peblar goes back to Pure solar with no stop in between. A stop turns the charge off and leaves the mode as it is.
  - Pure solar is not named as the charger's own mode working against SpotNav then, whoever chose it. Smart solar,
    Fast solar and Scheduled still are: Smart and Fast solar take part of the charge from the grid. Under Solar
    SpotNav selects Pure solar again in their place.
  - SpotNav's own phase switching is not used while the sun is handed to the Peblar: the phases are the Peblar's
    own then. A Hybrid plan counts on the sun from three phases' minimum (4.1 kW), since *Force single phase* takes
    effect only while smart charging is Default.
  - The Peblar does not say when the car is full in Pure solar: it reads Suspended, as when it waits for sun. A
    full car therefore reads as one waiting for sun, and the charge stays on until the car's target or the
    unplug ends it.
  - Removing or disabling the charger in SpotNav selects Default again where SpotNav had selected Pure solar.
  - A Peblar added before this stores no Pure solar option: remove it from SpotNav and add it again. A home battery
    added to the site later ends it, as for a zappi. Charging on the surplus in Pure solar is untested on real
    hardware.
- **Phase switching for solar** (a charger setting, *Off* by default): a three-phase charge cannot go
  below three times the minimum current (about 4.1 kW at 6 A), so with less sun it either draws the rest
  from the grid until the stop or does not run at all. Set to *Automatic*, SpotNav lets such a charge go on
  one phase instead (1.4 to 3.7 kW). It is offered only for a charger whose integration can switch its phases,
  wired for three phases, on a site with a solar source: Peblar and Lektrico (their *Force single phase* switch;
  Lektrico's three-phase model), NRGkick (its phase count; not with a single-phase connector), go-e through either
  its API v2 or its MQTT integration, and Fronius Wattpilot (their phase switch mode, set to one or three phases,
  never left on Auto), and Easee (see below). Phase switching on these chargers is untested on real hardware; see
  [supported hardware](supported.md). The rules:
  - SpotNav sets the charger's phases itself, to one or three. The charger's own automatic phase mode (go-e's and
    Wattpilot's *Auto*, Easee's *auto phase*) is not used while the setting is on; it is not put back either.
  - **NRGkick**: phase switching must be allowed in the NRGkick app first, or the charger refuses the change
    (SpotNav then logs it and charges on as without switching).
  - **NRGkick and Fronius Wattpilot** have their phases set only right before a solar start, as Easee (below): a
    switch under load faulted a car on an NRGkick, and a Wattpilot may stay paused after one. A charge that runs on
    them follows the rules without switching.
  - **Lektrico** forgets *Force single phase* when it restarts. SpotNav then goes by what the charger reads, three
    phases, from its next look on.
  - Only a solar charge switches. A plan's period, your **Start**, a top-off, the car's minimum charge level
    and Hybrid's grid part always charge on all three phases; when one of them takes over a charge on one
    phase, three phases are set back first, at the minimum current.
  - A charger that reads a flat 0 A on the two phases it does not draw on (Peblar forced to one phase) does not make
    its reading unusable: the sun can still raise it. While the site exports, such a charge is still reckoned on the
    phase with the least room, not on the phase it draws on.
  - A solar start whose surplus carries one phase at the minimum but not three starts on one phase. The phase
    is set right before the start, never while the charger is idle.
  - On three phases at the minimum, when the surplus stays short of three phases for the stop delay (five
    minutes) but carries one, the charge goes to one phase instead of stopping. When one phase is not carried
    either, it stops as before. Back to three phases only when one phase is at its maximum and the surplus has
    carried three phases with 10 % to spare for ten minutes.
  - At most three switches per plug-in, at least 15 minutes apart. After that the charge stays on the phase it
    is on (on three phases it stops by the usual rule).
  - A switch is never made under the car's current, since some cars fault or stay paused when their phases change
    under them. SpotNav stops the charge, switches once the charger reads it stopped, and starts it again one
    minute after the switch. go-e pauses the charge for a switch itself and is switched as it charges. A Peblar
    spends one of its three pauses in ten minutes on it; with none left, the switch waits (at least 15 minutes).
    Load balancing still lowers or stops the charge during the pause, and then gives it back itself; your
    **Stop** or **Start** ends the pause. A restart during the pause starts the charge again.
  - For 90 seconds after a switch (or after the start that ends the pause), a charge that shows nothing is not
    taken for the car ending it or a start that failed, and nothing is learnt from the phases it draws on. While
    the charger itself reports that it is switching (Lektrico, go-e, Wattpilot), that counts the same. A switch
    the charger does not confirm within 30 seconds is given up for the plug-in and only logged.
  - **Easee** applies a phase change only at a pause, and the setting reaches every charger on its circuit. So an
    Easee charger is offered the setting only while it is the one Easee charger on its circuit, and its phases are
    set only right before a solar start, while it is not charging. A charge that runs is never switched: it
    follows the rules without switching (it stops when the sun does not carry it), and three phases are set back at
    the next start that needs them. The start respects Easee's start minimum (7 A). Easee says some sessions stay
    on one phase until the charge is paused or restarted, which is why only a start sets the phases.
  - While a charge is on one phase, the status says so with its power, for example
    *Solar · 1 phase · 2.9 kW*, and the site reckons the charger as a single-phase one.

  Some cars charge badly or stop after a phase change: turn the setting off if yours does.
- **A target does not stop the sun.** Solar charges on surplus until the car ends the charge at its own
  limit. With a target set, once the car is at it and below a limit its integration states, the status
  says so: *Target reached – the sun tops up to the car's limit of 90 %*.
- **Car or home battery first** is the battery's place in the site's
  [priority list](site-and-load-balancing.md#the-priority-list): below the cars (the default, *car first*) the car
  uses surplus before the house battery; above them (*battery first*) the surplus goes to the battery and the car
  charges from what it does not take. A house battery power sensor can be set on the site.
- Several chargers on one site share the surplus down the
  [priority list](site-and-load-balancing.md#the-priority-list): the highest is offered it all, the next only what
  the first cannot use.
- Every site has a **Solar surplus** sensor (in W) on its device: the power a car could
  take from the sun there right now, on the same basis solar charges on. It is the export to the grid,
  plus a charging house battery under *car first*, plus what the site's chargers already draw (a charger
  that is not charging draws nothing), less any import; a discharging battery never counts, and the
  sensor never goes below zero. It is worked out from the site's own readings whatever strategy its
  chargers use, also on a site with no charger. It is *unknown* without a usable grid reading (the same
  freshness rules as solar: a stale or missing total or phase) or with a house battery sensor that
  cannot be read. The attributes `export_w`, `battery_w` (the battery power counted, negative while it
  discharges), `car_w` and `priority` show the parts. To keep the recorder small it is written when it
  moves 50 W or more, at most every 5 seconds, and a smaller change every 10 seconds; going unknown or
  back, or a change of priority, is written at once.

## Hybrid

Cheapest planning that may hold back grid energy in the hope of sun. Choose one or more solar
forecast sources on the site (any integration that feeds the Energy dashboard's solar forecast,
for example Forecast.Solar or Solcast). Without a forecast integration, choose **SpotNav (own)**:
SpotNav's own forecast, learnt from the site's production and an open weather forecast, which reads
low rather than high ([more](forecasts.md#spotnavs-own-solar-forecast)). A provider wins when both
are chosen. Without a forecast source, hybrid plans exactly like cheapest.

- The sun it counts on is the forecast above what the charger needs to start: 6 A on the charger's phases, about
  4.1 kW on three. For a zappi on [its own Eco+](#solar) whose phase setting is one phase or automatic, it is one
  phase's 1.4 kW, so a day of moderate sun counts too.
- What the house is expected to use comes off the forecast first, hour by hour: the house's own learnt load where
  the site knows it (the figure behind the [expected solar surplus](forecasts.md#the-expected-solar-surplus)), and
  500 W in an hour it does not.
- It counts on half of that sun, and on 70 % once the site's
  [solar forecast correction](forecasts.md#the-solar-forecast-correction) has learnt and corrects the forecast.
  The site's diagnostics name what a plan counted on, per charger under `hybrid`: `sun` (`raw` or `corrected`),
  `house` (`learnt` or `assumed`) and `confidence`.
- It never holds back more energy than it could still buy before the deadline if the sun failed
  completely, so hoping for sun can make charging more expensive but never late.
- It holds back energy only when the expected solar saving is worth the price risk.
- Every replan re-reads the remaining need, so a cloudy day moves energy back to the grid.
- When the expected sun covers the whole remaining need, nothing is bought from the grid: the status
  reads *Hybrid · 0 kWh from grid, … kWh expected from sun*, and the next replan buys again if the
  forecast drops.
- Outside a planned period the sun's rules above own the charger, also when there is no plan at all
  because the sun covers the need: a charge the charger began by itself is kept or stopped at once,
  and a Start or Stop pauses Auto for the plug-in, as under Solar.
- **The target is what must be in the car; the sun may fill past it.** The grid part of the plan stops
  at the target. Once the target is reached, surplus keeps charging the car up to its own charge limit
  (the limit its integration states), by the sun's rules above only: the start and stop delays, phase
  switching, load balancing and the priority list all apply, and nothing is bought from the grid
  for it. The status says *Target reached – the sun tops up to the car's limit of 90 %*. When the car
  is at its limit, the sun stands down again. A car whose limit SpotNav cannot read is filled until it
  ends the charge itself, as under Solar, and the status says *Target reached – the sun tops up until the
  car is full*. Without a reading of the car's level, or with an amount of energy instead of a target,
  hybrid stops at the need as before. The energy counts as solar in the charge history.
