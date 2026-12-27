---
title: "Target state of charge"
description: "Charge to a level instead of an amount of energy: what it needs and how it stops at the target."
order: 12
section: Charging
---

# Target state of charge

Instead of a fixed number of kWh, a charger can plan from a target charge level, for example
"80 % by 07:00". SpotNav then works out the energy the car needs from the wall, including
charging losses.

## What it needs

- A **vehicle** for the charger, with a charge-level sensor and the battery capacity (kWh).
  Vehicles are detected from Home Assistant devices that report a battery percentage and, on the
  same device, a distance (range) sensor. The [supported hardware page](supported.md) lists the
  integrations the detection was checked against; if a
  device reports several battery readings SpotNav ranks them by what the integration calls them:
  health, target, limit, 12 V, arrival and predicted readings are never the state of charge, and
  a "usable" level only loses to a plain one. If exactly one reading is left it is used;
  otherwise SpotNav will not guess and raises a repair asking you to choose which one is the
  state of charge (or to say the device is not a vehicle). A choice you confirmed always wins.
  Detection re-runs after setup and whenever entities are added or changed, so cars whose
  integration creates entities late (for example after a cloud connection comes up) are picked up. Capacity
  and consumption are set per vehicle in the card.
- The charger reads the car's own level when the charger reports it, and otherwise the
  vehicle's sensor.

### Several vehicles

Several vehicles can be detected, and you choose which one the charger plans for, in the card's
vehicle settings. Chargers do not report which car is plugged in, so at a charger more than one car can
charge at SpotNav reads the cars' own plug sensors and positions and asks you when they cannot tell: see
[Which car is plugged in?](vehicle-identification.md). Each car has its own charge target, the same at every charger. Without
a vehicle integration, charge a fixed number of kWh instead.

## How it behaves

- **Stopping.** With a target, the charge stops when the level reaches it, in addition to
  ending with its last period. A target only ever stops a charge; it never extends or restarts
  one. It is checked when a plan is installed, when a period opens, and whenever the reading
  changes.
- **Stale readings.** Cloud-polled car sensors can be an hour old in the middle of a charge.
  When the reading is older than three minutes, SpotNav estimates the level forward from the
  charger's energy register (set or found automatically on the charger) and marks it as
  estimated. A fresh reading always replaces the estimate. Many registers book energy late (an Easee's
  lifetime register can post an hour's charge at once), so a reading is carried forward only from the first
  value the register posts at or after it: energy charged before the reading and booked later is never
  counted on top of it, and energy charged between the reading and that value is left out, so the estimate
  can fall short of the car, never run ahead of it. Until that value comes the estimate stays at the reading.
  A reading taken while the register could not be read yet (a restart before the charger's integration is
  up) is carried forward from the register's first value. When Home Assistant restarts, the car's integration
  writes its last value again, stamped with the start; SpotNav takes that first value with the last reading's
  level as the last reading set again, keeps its time and the register value it is measured from, and the
  energy delivered before and after the restart both count. When the car's sensor only comes back later (its
  integration reloaded) with the value of the last reading, and the charger saw the car plugged in all the
  while, that is the last reading set again too. Otherwise (the car was unplugged, or the charger could not
  say for a while) the value is a new reading and the energy delivered before it is no longer counted: when
  in doubt SpotNav may charge again, never leave the car short. A value that moved is always a new reading.
  A register that starts counting again (a per-session register at a plug-in or a restart, a meter that
  reads 0 while its charger reboots) keeps what it had counted; one back at its old count was a glitch, and
  nothing is counted twice. When the register itself changes (found again, or chosen in the card), counting
  starts again from the new register's first value.
- **When the car reported.** Many car integrations put the car's own report time on the same device: Kia
  and Hyundai's "Last updated at", Renault's "Last battery activity", Polestar's battery data time, VW's
  "Last connected", Ford's "Last refresh", or a generic "Last updated" or "Last communication". When
  exactly one such timestamp sensor is found on the car's device, a reading's age is taken from it instead
  of from when Home Assistant wrote the value, so an hours-old value is never taken as fresh. A report time
  newer than the last reading is a new reading even with the same value. A sensor that names something
  else (a trip, a position, a service date, a charge's end), an unknown or unavailable one, or two that
  match alike are not used, and the age comes from Home Assistant as before. The charger's diagnostics
  show which one was used (`soc.last_reading.time_basis`). The estimate never goes past the car's own charge limit (100 % when the car
  states none). Showing another car (the card's list of the cars at a charger, a site's overview) never
  touches the estimate of the car the charger plans for.
- **An estimate at the target asks the car first.** When only an estimate says the target is reached,
  SpotNav keeps charging and asks the car's integration once to read the car again (the same re-read as the
  app's refresh; a wake-up only for a car that [opted in](#waking-the-car-for-a-reading)). A reading at or above the target then stops the charge as a reading. A
  reading below it lets the charge go on, and the car is asked again only once the estimate has moved
  another percentage point, never on every step of the register. When no reading comes within ten minutes,
  or the car has nothing to re-read, the estimate alone stops the charge once it is 3 percentage points above
  the target. Ten minutes is about the time a small battery takes to gain those 3 points, so the wait costs
  little overshoot.
- **One stop per charge.** A plan installed straight after a target's stop (Auto calculating again) that the
  same stop still satisfies ends on that stop's record: the charge is told complete once.
- **After a charge, before the car reports.** Where the level cannot be carried forward (no register
  then, or one that started again), a target whose charge has ended and delivered, as measured by the
  charger's register or a smart plug's power, at least what the car's last reading needed is not
  planned again on that reading. This needs a charger that reports the car connected, and counts only
  that plug-in's charges recorded for this car; a car found connected after Home Assistant restarted,
  or after the charger could not say for a while (offline), counts from then, since another may have
  been plugged in meanwhile. The status says *Waiting for the car to report its new level after
  the charge*, and SpotNav asks the car's integration once to read it again (the same re-read as the
  app's refresh, never a wake-up). A newer reading plans at once (even the same value, if the car
  really did not take the energy), an unplug ends the wait, and with a departure the need is planned
  again in time to still fit. Energy that was only estimated from the charger's current changes nothing.
  Once the car has ended the charge by itself (below), a period still ahead or a charge control still on
  no longer keeps this wait from starting, and an estimate that says the car is full waits the same way
  instead of planning the last percent or two again and again.
- **The car ends the charge.** When, inside a planned period with the plan's charge on, the car takes
  nothing for five minutes (the charger measures at most 1 A, or an OCPP charger says `SuspendedEV`), the
  car has ended the charge. Load balancing pausing it, the charger holding it back itself
  (`SuspendedEVSE`, however the charger spells it) and a Start not yet answered are not the car.
  Before the charge has drawn at all, only the car's own refusal counts (`SuspendedEV`, or the
  charger's status for a car asking for nothing: a full car refusing at once): a charge control that
  reads on while the charger side idles (ready, awaiting a start) is a start that did not take. While load balancing holds the
  plan's charge back for a home battery charging from the grid, a car that refuses two of its battery
  probes in a row (it takes nothing at its minimum current, and the charger says `SuspendedEV`) has
  ended the charge the same way ([load balancing](site-and-load-balancing.md)). If the car's level then says it is full
  for the plan (a reading within 1 percentage point of the target, or of the car's own limit when that is
  lower; an estimate within 3), the plan ends there as a reached target: the charge is stopped, the
  periods still ahead are cleared, the card shows the level it stopped at (*Stopped at 100 % (estimated)*)
  and a charge to the car's own limit is told as *Charging complete: the car is full.* When the level
  then is one nobody read at the end (the estimate from delivered energy, or a reading from before the
  end), the plan waits for the car's level: no period starts the car again, neither the one open nor a
  later one, the status says *The car ended the charge at ~86 % (estimated); waiting for the car's level*
  (without "~" and "(estimated)" on an older reading), and the end is told once, on the estimate:
  *Charging stopped at 86 % (estimated), the target is 91 %.* No departure ends this wait. A reading made
  after the end decides: below the target (by more than the 1 point above) the car is charged as planned,
  at the target the plan ends as above and is told with the car's own level. Unplugging or plugging in
  again, raising the target above the one the car ended at, or a person's Start ends the wait too. (On 14
  October a car full at 100 % read 86 % by the estimate against a target of 91 %, and the next period
  started a car that drew nothing while the status said it charged.) Only a reading made just before the
  end (within three minutes) that is below the target means the car stopped for a reason of its own (its
  own timer, a fault): the charge and the plan stay, the period open then does not start it again, and a
  later period charges as planned. With no level to read at all, or on a plan with no target (a kWh amount),
  a car that drew and then stopped taking the plan's charge (or that the charger says finished) is done for
  the day: no later period starts it again before midnight, unless a level read after the end shows it has
  room (on a plan with no target that starts it at once in an open period), the plan's need or departure
  changes, it is unplugged and plugged in again, or a person presses Start (which always charges it). The
  card says so: *The car stopped charging by itself. The plan charges it again after midnight or once its
  level shows room; press Start to charge now.* A car that refuses the charge before it has drawn anything
  (its own charge timer or departure schedule) and a car that refuses load balancing's battery tests only
  skip the period open then; a later period charges as planned. Either way SpotNav asks the car's integration once to read its level
  again (and, while the plan waits for the level, wakes a car that [opted in](#waking-the-car-for-a-reading)); a
  fresh reading below the target is planned again at once.
  The car having stopped by itself is what lets a level within that margin count: no reading or estimate
  ever stops a car that is still drawing short of its target.
- **To the car's own limit.** A target at or above the car's own charge limit (or 100 % when the car
  states none) is the car's to end: SpotNav keeps the charge on within the planned periods and never
  stops it on a reading or an estimate while the car draws, and a car that stops taking current there is
  full, not a fault: the plan ends then, as above.
  The status says *Charging until the car stops at its own limit (100 %)* while it runs. A car still
  drawing when the last planned period ends is let finish: the charge stays on until the car stops by
  itself, at most an hour past the period and never past the departure (*Charging until the car is full
  (at most until 06:40)*). A target below the car's limit still ends with its last period. When the car
  has stopped by itself at its limit, the charger is left on rather than stopped, so preconditioning and
  cell balancing draw from the grid (see [A full car is left on](strategies.md)).
- **After a missed departure.** A car still below its target (by the rule above: a reading more than 1
  percentage point short, an estimate more than 3) and plugged in when its departure passes is charged on
  at once, at most three hours, until the target's stop ends it as any plan's
  ([strategies](strategies.md), *Charging on after a missed departure*). The
  top-off is not needed then: the catch-up covers a car charging to its own limit, and a top-off after it
  never runs past its three hours.
- **Unreadable levels never stop a charge and never prevent one.** A sleeping car reports
  nothing; the period's own end remains the guard. While the car's level sensor reads nothing (an expired
  login of the car's integration, a cloud outage), the target is still planned: from the estimate carried
  from the last reading by the energy the charger delivered since, else from the last reading the charger
  holds while it is under 24 hours old (the car may have been driven since an older one), else as a full charge from empty to the target (the most the target can ask for; the car ends it
  when full). The status says so calmly, as a notice, never as a missing setting: *The car's charge level
  can't be read; planning from the estimated 88 %* or *…from the last known 88 % (Mon 20:30)*. It waits 15
  minutes without a value before saying so, so a cloud poll that drops out says nothing, and it says nothing
  while the charger shows the car unplugged. When the car's integration waits for a new login, or failed to
  start, it is named at once (*Kia Connect needs you to sign in again, so the car's charge level can't be
  read*) with a button to **Settings → Devices & services** for an administrator. The notice ends by itself
  when the level reads again.
- **Manual Start** is a decision by a person and is not vetoed by a level at or above the
  target.
- A reached target overshoots slightly: the reading that crossed it describes where the car was
  a moment ago. The card shows the level the charge stopped at and how old or estimated it was, and
  the notification says the same: *the target 80 % was reached (the car shows 81 %)* on a reading,
  *Charging stopped at 83 % (estimated), the target is 80 %* on an estimate, and *The car stopped
  charging at 79 %, just below the target 80 %* for a car that ended the charge within a point of it.

## Minimum charge level

Each car can have a minimum charge level, **Minimum charge level** in the card's car settings (off by default, 10-80 %
in steps of 5, set with a slider that stops at the car's charge target). It is the car's own, like its target: the car the charger plans for brings its floor with it to
every charger. While the car's known level is below it, SpotNav charges at once at the full current set (your
amps, capped by load balancing as any charge), whatever the strategy: cheapest periods, the sun and hybrid do not
hold it back, and a charge the plan or the sun runs is taken over at full current. The status says *Charging to the
minimum level (30 %)* while it runs.

- **A person's pause or Stop wins.** A pause you chose, or a Stop, holds the minimum level too: you decided. A
  charge you started is yours.
- **At the floor the strategy takes over**, with no stop and start: a planned period open now goes on with the
  charge, the sun (solar, hybrid) keeps it while its surplus does, and otherwise the charge stops. With a target,
  the plan is made for the rest of the need, from the minimum level to the target. A floor charge that ended at the
  floor starts again only when the level is a couple of percent below it, so a reading that wobbles never cycles
  the charger.
- **It needs the car's level.** A fresh reading, an estimate carried forward from the charger's energy register,
  or a reading the car reported while plugged in counts. A reading from before the plug-in counts too when it is
  already below the minimum and at most a day old: driving since only lowers it. With none of these (no level
  sensor, or only an older reading at or above the minimum) the minimum level does nothing, and the setting says it needs the car's charge
  level.
- It never charges past the target or the car's own charge limit: a minimum above either is capped there.
- No notification of its own: *Charging started* and *Charge complete* are sent as for any charge.

## Waking the car for a reading

Many car integrations answer a re-read from their cloud's copy of the car, and a sleeping car's copy can be hours
old: a Kia EV6 that had charged to 100 % read 86 % to SpotNav all night. **Wake the car for a reading** in the
car's settings (off by default, an administrator's setting) lets SpotNav ask the car itself to report at a charge's
end, when the cheap re-read brought nothing fresh (no reading made in the last three minutes):

- when only an estimate says the target is reached, inside the ten-minute wait for the asked reading (a car
  answers a wake in one to three minutes; SpotNav waits at most five for it, then reads the car's entities again);
- when the car ended a plan's charge and the plan waits for its level, or the car drew, ended it and no level shows it
  has room (a plan of kWh, say; never for a guest's car);
- when a plan's window has been open two minutes, or has ended, and the car took nothing in it (the charger says a car
  is plugged in and is not charging, and SpotNav held none of it back) while the level the plan counts on was read
  before the window opened. A car full by its own charge limit never starts a charge, so it never ends one: without
  this its old level stood all night. Asked once per plug-in, however many windows the night has; the plan is made
  again with what the car reports, and no "charging did not start" or "not ready by the departure" notice is sent on
  the old level while the answer is awaited (one that still holds with the new level is sent then).

A plan of kWh that the car ended is made again once the car has answered. A car read full just then (read, not
estimated, at its own charge limit, or at 100 % when that is not known, with a known battery size) has nothing left
to charge: its plan is cleared, so no window starts it for the kWh left. That takes a car that ended a charge by
itself in this plug-in and was read after that, a charger that says a car is plugged in, and a charge that reads
stopped: a full level alone may be another car's and clears nothing, and a charge that runs is left to the car. A
lower level or a raised limit plans it again.

It costs the car's 12 V battery and a request from the maker's limit, so SpotNav wakes a car at most once per
charge end (once per plug-in for a window it took nothing in) and never within 30 minutes of its last wake, whatever
answered; the last wake is stored, so a restart cannot wake it again sooner. A wake that fails or times out is only noted: SpotNav goes on as without it (the
estimate with its margin). A person's refresh from the app never wakes the car. The charger's diagnostics show each
car's last wake (`vehicle_wake`: when, through which integration, for which charge end, and the result).

The setting is offered only for a car whose integration has a wake, or a fresh read at a plug-in, that SpotNav
knows:

| Integration | Wake at a charge's end | Fresh read at a plug-in |
| --- | --- | --- |
| Kia Uvo / Hyundai Bluelink (`kia_uvo`) | `kia_uvo.force_update` with the car's device. It asks every car on that account to report. | None. |
| Tesla Fleet (`tesla_fleet`) | The car's **Wake** button. | None. |
| Teslemetry (`teslemetry`) | The car's **Wake** button. | None. |
| Tessie (`tessie`) | The car's **Wake** button. | None. |
| Tesla Custom Integration (`tesla_custom`) | The car's **Force data update** button. It wakes the car and reads it. | The same button. |

### A fresh read at a plug-in

The same setting covers one more moment. A car that was just plugged in is told by its own plug sensor
([vehicle identification](vehicle-identification.md#what-happens-at-a-plug-in)), and an integration that polls
seldom answers a re-read from what it has: the Tesla Custom Integration polls every 11 minutes, so the sensor that
would decide can be that old and the question goes to your phone. That integration has a read of its own, the
car's **Force data update** button, which reads the car now and wakes one that sleeps. SpotNav presses it when
the charger reports a plug-in, at a charger more than one car can charge at, in the **Automatic** mode, while
nothing has decided the car:

- **A car with the setting on** is read, asleep or not. This can wake it.
- **A car with the setting off** is read only while its asleep sensor says it is awake and its online sensor says it
  answers, and SpotNav saw the asleep sensor go to "awake" since Home Assistant started. An "awake" that was already
  there at the start, or that the integration wrote again after a reload, may be a sleeping car's old reading, so
  it reads nothing. A car that reads asleep, or out of reach, is left alone. The asleep sensor is itself only as
  new as the integration's last poll, up to eleven minutes old: a car that fell asleep in that time still reads
  awake, so it can be read, and the read wakes it.

Every car that can charge here and may be read is read, not only the one that arrived. The car that just left is
pressed too, in the same second: its plug sensor still reads plugged in from the last poll, so nothing has ruled
it out yet. That read is useful, since the car then says it is not plugged in and is ruled out at once. But it
uses up that car's 30 minutes: it is not woken at a charge's end, nor read at another plug-in, until they have
passed.

It is pressed once per car per plug-in, and never within 30 minutes of the car's last wake or fresh read; the two
share one record, so a wake at a charge's end counts against it and the other way round. A plug-in SpotNav sees
only at a restart, or makes up for an unplug the charger never reported, reads no car. A read that fails or times
out is only noted, and the question is asked as before. It shows in the diagnostics as the car's last wake, for
`plug_in:` and the time of the plug-in.

The cars are read the same way once more within a plug-in when the car SpotNav chose says itself that its plug
went out ([vehicle identification](vehicle-identification.md#when-the-chosen-car-says-its-plug-went-out)): the
chosen car and every other car that is not ruled out, each under the two rules above and the same 30 minutes. That
read shows in the diagnostics for `plug_out:` and the time the car's plug sensor went out.

## Starting the charge in the car

A car can stop its own charge: a Tesla stopped from the Tesla app, or by a service linked to the car, stays stopped
whatever the charger does. The charger offers current, the car asks for none, and only a start from the car's side
clears it.

SpotNav turns the car's charge switch **on** once when all of these hold:

- the charge is one SpotNav runs (the plan's charge in an open window, a person's Start, a solar or hybrid charge with
  enough sun, the catch-up after a missed departure, the car's minimum level) and the charger offers current: not
  held by load balancing or by the charger itself, no phase switch settling, the start answered, and the current it
  offers at least 6 A where SpotNav reads it (Easee: its *Dynamic charger limit* sensor when enabled, else the limit
  SpotNav set, and the circuit's dynamic limit when read; a value that cannot be read holds nothing back, one read
  below 6 A does);
- for two minutes the car has taken nothing while the charger says the car refuses the offer. Only statuses verified
  to mean that count: an OCPP connector's `SuspendedEV`, and Easee's *Ready to charge* and *Completed*. Any other
  charger never starts the car;
- the car is confirmed to be the car at this charger: its identification is settled for this plug-in (no question
  open, not a guess, not claimed at another charger), and, where the car has them, its own plug sensor says plugged in
  and its tracker says home (a sensor that reads nothing or is unavailable is no confirmation);
- the car's level is at least 2 percentage points below both the target and the car's own limit, 5 points when the
  level is an estimate or a reading older than six hours (a full car, or one at its own limit, is never poked);
- the car has a charge switch SpotNav knows:

| Integration | Switch |
| --- | --- |
| Tesla Fleet (`tesla_fleet`) | The car's **Charge** switch (`<vin>-charge_state_user_charge_enable_request`). |
| Teslemetry (`teslemetry`) | The car's **Charge** switch (`<vin>-charge_state_user_charge_enable_request`). |
| Tessie (`tessie`) | The car's **Charge** switch (`<vin>-charge_state_charge_enable_request`). |

The card's status says *The car took no current; SpotNav started the charge in the car* until the car draws. SpotNav
never turns the switch off and restores nothing: the switch reads on only while the car charges, so it cannot say what
the car's own setting was, and a stop from the car's side is exactly what made the charger's current go unused. The
charger keeps all control of starting and stopping, as before. There is no setting.

It is done at most once per plug-in, never within 30 minutes of the last start in the same car and at most three times
a day per car; the start is stored first, so a restart does not repeat it, and with no plug-in time known (no plug-in
seen yet) nothing is started. A plug-in made while Home Assistant was down may read as the plug-in before and get no
start. The call may wake the car, and Teslemetry bills commands. A call that fails or times out is only logged.

When the car still takes nothing two minutes after the call has answered, or the start cannot be made (used up for
the plug-in, too soon, the switch unavailable), and the car's level, read again, still allows it, the person is told
once per plug-in (*The car is not taking current at 65 % though the target is 80 %. Start the charge in the car's
app.*, [notifications](notifications.md)), and the card's status says the same until the car draws or is unplugged,
also after a restart while the car is still plugged in. A call that has not answered after five minutes counts as
timed out. The car ending the charge is handled as before, its five minutes counted from the call's answer.
A car with no such switch, or not confirmed to be here, keeps what it had: the plain notice that the car takes no
current, and the car's end. The charger's diagnostics show each car's last start (`vehicle_charge_start`: when, which
switch, for which plug-in, the result, the starts of the last day, and the notice told for the plug-in).

## A target above the car's own limit

Most people keep the car's own charge limit at what its maker recommends for every day (80 % on a Tesla). A target
above it is your own ask, so SpotNav reaches it rather than stop at the limit, for a car whose limit it can write
(see below):

- The target is planned as it stands, up to the highest the limit can be written to, while the car is plugged in
  at the charger, confirmed to be the car there, and its raise can still come in this plug-in. Otherwise the limit
  caps the target, as for any car.
- **The latest change wins.** The limit is raised only when you set the target after the car's own limit last
  changed. If you change the limit later, in the car or its app, that limit is your ceiling: it caps the target,
  and nothing is raised, until you set a target in SpotNav again. SpotNav's own raise and putting the limit back are
  not counted as a change. A car whose limit SpotNav has never seen change, or a target set before this release,
  is raised as before.
- While the plan's charge runs, once the car's level (read or estimated) comes within 5 points of its limit, SpotNav
  raises the limit to the target, once per plug-in and at most three times a day. A car that already stopped at its
  limit in the plan's charge is raised too, within ten minutes of the plan seeing it stop, while it is still awake.
  A charge that does not get near the limit writes nothing, and nor does a charge that is not the plan's (the sun's,
  a person's Start, a stop the plan did not see). Only the car confirmed to be at this charger is raised.
- SpotNav calls no wake of its own for the raise, but the write goes through the car's own integration, and some
  wake a sleeping car to deliver it (Tesla's do). A car already within 5 points of its limit when a window opens is
  raised as soon as the window's charge starts, so a Tesla asleep at its limit is woken then. That is meant: at its
  limit the car takes nothing until the limit is raised, and waiting for it to wake by itself would lose the window.
- The target stays SpotNav's to reach, as one below the limit: the plan's need and stop use the raised limit from
  the write on, also before the car reads it back, and a car that stops at the raised limit has reached the target.
  The charge is stopped then, not left on as for a charge to the car's own limit. Once the raise is made it stands
  until the charger reports the unplug: a location or plug reading of the car that drops out afterwards (a car
  asleep, its cloud out) changes nothing.
- If the limit has not read the raised value six minutes after SpotNav asked for the write (it reads nothing, or
  still the old value), SpotNav no longer counts on the raise. The six minutes run from when the write was asked,
  not from its answer, so a write that took a minute to answer has five left. Then the car's own limit caps the
  target again, the status says *Charging until the car stops at its own limit (80 %)*, and the charge ends as any
  charge to the car's limit does. The plan does not wait for energy the car will not take. If the limit reads the
  raised value later, the raise counts again from then.
- A raise whose write does not answer within two minutes is not counted as made, and the car's own limit caps the
  target. If the limit reads the value SpotNav asked for later in the same plug-in, the car took it after all: the
  target is planned to and stopped at again, and the unplug puts the limit back. SpotNav cannot tell that from you
  setting the limit to exactly that value in the car's app in that plug-in, so that is put back at the unplug too.
  The limit is looked at while a plan for the car is in force. A write that lands after the plan has ended with
  the charger stopped starts nothing by itself: the car's limit reads the raised value, a later plan in the same
  plug-in counts the raise at its first look, and the unplug puts the limit back either way.
- When the car is unplugged (it is awake then), SpotNav puts the limit back to what it was, also when the unplug
  comes while the raise is still on its way (it is put back once the raise answers). A write that fails is tried
  again at the car's next plug-in.
- If the limit has never read the raised value and still reads the old one at the unplug, the write has not landed
  and nothing is written then. The raise stays owed in case it lands afterwards: at the car's next plug-in at a
  charger the limit is put back if it reads the raised value by then. If it still reads the old value there,
  nothing landed and SpotNav writes nothing and owes nothing more. A write that lands later still stays in the car.
- If the limit reads anything else after SpotNav raised it (you moved it in the car or its app) for a minute, it is
  yours: SpotNav raises nothing more in that plug-in and puts nothing back. A limit that still reads the old value
  because it never read the raised one is not that: the write has not landed. A target moved up after the raise is
  capped at the raised limit for the rest of the plug-in.

Where the target is set, the card says so: *Above the vehicle's limit of 80 %: SpotNav raises it to 90 % for this
charge and puts it back when the car is unplugged.* For a car whose limit SpotNav cannot write, the limit still caps
the target and the card says *The vehicle's own limit of 80 % caps this target.*

This applies to every target above the limit, also one stored before this version. A car unplugged while Home
Assistant is not running keeps the raised limit until its next plug-in at a charger. The sun never raises the
limit: under Solar and Hybrid it fills up to the limit the car reads, which is the raised one until the unplug.
The charger's diagnostics show each car's last raise (`vehicle_limit_raise`: the limit replaced, the value
written, when, at which charger and plug-in, the result, when the limit first read the value, whether it was let
go, and how it was put back).

## Vehicle charge limit

If the vehicle's own integration exposes a charge-limit entity, SpotNav shows the limit in the
card's plan settings and plans up to it, or, for a target above it, [raises it](#a-target-above-the-cars-own-limit). An administrator can set it in the card (**Charge limit** in the car's
settings) and any paired SpotNav app can too: the editor is a slider over the range and step the car's
integration takes (50 to 100 % in steps of 10 on a Kia, for example; 1 to 100 % when it does not say). SpotNav
writes at most once a minute per car, and the car takes the new limit when its integration next reads it.

The limit is a number, or a percent picker (a select with options
from 50 to 100); the AC limit is preferred over the DC limit, chosen by its entity, not by what it reads: an AC
limit that reads 0 (some cars report so for a while) leaves the car's ceiling unknown rather than falling back to the
DC limit. A limit that drops below the car's level during a charge (a passing glitch in the car's cloud) is not taken
until the charge ends, so a plan that stopped at its target is not taken for one the car ended. Discharge (V2L), minimum,
profile, solar and share settings are never taken as the limit. A limit that the integration
enforces itself rather than the car (a soft limit with its own on/off switch) is ignored. A
read-only "target" sensor is used to plan up to the car's ceiling but cannot be set. When a
vehicle still reports several limits SpotNav asks you (as a repair) which one a change should
set. The battery capacity is read from an entity named capacity or size (kJ and MJ are
converted); remaining, available or added energy is never taken for it.

Refreshing a vehicle (from the app) re-reads its Home Assistant entities: SpotNav only asks Home
Assistant to update them, which is a request to the vehicle's own integration, and it never calls an
integration's own force-update service, so SpotNav does not wake the car (only a car that
[opted in](#waking-the-car-for-a-reading) is woken, at a charge's end or by a
[fresh read at a plug-in](#a-fresh-read-at-a-plug-in)). One integration does it by
itself: Kia Uvo (`kia_uvo`) answers a re-read by asking the car when its last report is older than the
integration's force-refresh interval, which can wake the car. A sleeping car keeps
reporting what it last knew, and SpotNav asks at most once a minute per vehicle. Between readings
the level is estimated from the charger's energy register.
