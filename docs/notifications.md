---
title: Notifications
description: What SpotNav tells your phone, through the Home Assistant app or the SpotNav app.
order: 55
section: App and notifications
---

# Notifications

SpotNav can tell a phone when something about a charge needs attention, through the Home Assistant
Companion app (the iOS and Android app). It uses the app's own notify service, `notify.mobile_app_<phone>`,
which exists for every phone signed in to Home Assistant with the app. Nothing else has to be set up.

The paired [SpotNav app](https://play.google.com/store/apps/details?id=se.sensnology.spotnav) can show the same
notifications itself, woken instantly (see [Instant notifications in the SpotNav app](#instant-notifications-in-the-spotnav-app)), so a phone with only the SpotNav app
needs no Companion app. Until either is set up, the card's *Get started* list asks you to choose phones.

## Choosing phones and events

Every card's settings have one **Notifications** section for the whole home: the charger card's Settings, and the
settings of the house and heat cards. It lists the **phones**. Tap a phone to choose:

- whether it gets anything at all (*Send to this phone*);
- the events it hears about, grouped *Charging*, *Pool*, *Spa* and *Sauna* (a group shows only where the home has
  that load) and *Safety*;
- with more than one charger, **which chargers it follows** (all of them by default, also a charger added later), so
  the driver of each car can follow their own charger.

Only an administrator changes the phones in the card. In the SpotNav app a person changes their own phone.

![The Notifications section: two phones, each with how many of its events are on and which app reaches it](images/settings-notifications.png)

![One phone opened: Send to this phone, the Charging events and the Pool season, ticked as by default](images/settings-notification-phone.png)

**One phone, one entry.** A phone can reach Home Assistant through the Companion app, the SpotNav app, or both. With
both, they are one entry and SpotNav tells that phone through the SpotNav app only, never twice; see
[Which app tells the phone](#which-app-tells-the-phone). When the SpotNav app is paired, it is joined to its Companion
phone by itself: the one phone of the same name (also "Anna Pixel" and "Pixel"), else the one phone of the same
model. Two phones of one model are never guessed. Otherwise open the phone and choose *Same phone as …* once. A phone
split with *Split up* stays split, also after the SpotNav app's row is forgotten. When joined, the phone keeps what
both rows heard (on if either was on, the events and chargers of both). Two people whose phones have the same name
or model may be joined by mistake: *Split up* parts them for good.

**A new phone.** A phone that appears in the Companion app is listed but gets nothing until someone turns it on (a
guest's phone stays quiet). A SpotNav app that is paired starts on, since pairing it is a choice of its own. Either
starts with the defaults below, never with another phone's choice.

| Event | On by default | When |
|---|---|---|
| Charging stopped or did not start as planned | yes | see below |
| Not ready in time | yes | the departure cannot be met with the time left; once each time it becomes so ; where the site's [import target](site-and-load-balancing.md#holding-the-chargers-under-the-import-target) is what makes it miss (and the plan asks), it says what does not fit under the ceiling instead, with *Take what fits*, *Later departure (17:00)* (where a later whole hour fits) and *Allow the peak* buttons for that departure: once per departure, never between 22:00 and 07:00 (one from the night is told at 07:00 if it still stands), and taken off the phones once it fits again or a choice is made. Where more than the one car is not ready in time, it is [one notice for the whole site](#not-ready-in-time-across-the-site) |
| Charging complete | yes | the target state of charge was reached, the requested energy was delivered, the car stopped by itself when full after the plan's last window, or the plan's last window (or the hour after it that a car still charging to its own limit gets) ended while the car was charging |
| Charging started | no | the charger starts charging, for whatever reason |
| Car plugged in / Car unplugged | no | for a charger that can say whether a car is connected |
| New plan | no | a plan different from the one last told is installed, with its start, energy and estimated cost ([when](#when-a-new-plan-is-told)) |
| Which car is plugged in? | yes | at a charger more than one car can charge at, when SpotNav cannot tell which car was plugged in: a question with one button per car ([vehicle identification](vehicle-identification.md)) |
| Pool season | yes | once a season, when the pool's water has been cold for days ([below](#the-pool-season)) |
| Safety notices | yes | a protection SpotNav runs cannot be verified ([below](#safety-notices)) |
| The charger's own current cannot be read | yes | load balancing has lowered or paused the charge because the charger's current sensor gives no usable value ([Repairs](site-and-load-balancing.md) names the sensor); in the daytime, once and then once a day while it lasts |

*Not ready in time* is one event for the car, the spa's bath and the sauna's session.

With no phone on nothing is sent. A phone that is later removed from Home Assistant stays in the
list, marked as not found, and is skipped.

### Which app tells the phone

Each notice reaches a phone one way:

1. **The SpotNav app**, when the phone has it with *Instant notifications* on and the app can show that notice
   itself: Home Assistant wakes the app, which shows it.
2. Otherwise **the Companion app**, when the phone has it.

An app from before SpotNav 3.0 shows no spa, sauna or pool notice: those go to the phone's Companion app. When the
SpotNav server says the app's registration is gone (the app was removed, or its notifications turned off), the phone
falls to its Companion app from the next notice on. A wake-up that is merely lost is not sent again on the Companion
app: the SpotNav app checks Home Assistant every 15 minutes by itself, and a second copy would be a duplicate.

### From the per-charger choice before SpotNav 3.0

The first start of SpotNav 3.0 turns each charger's choice and the heat card's into phones, so nobody loses a
notification they got: a phone chosen on one charger for some events and on another for others follows both chargers
with all of those events (it may therefore hear a few more on one of them), and a phone that heard a car's *Not
ready in time* now also hears the spa's and the sauna's. A phone only the heat card had follows no charger. The
SpotNav app on a phone is its own entry until it is joined to its Companion phone (*Same phone as …*).

### When a new plan is told

SpotNav plans again whenever something changes, but a phone hears of a new plan only when it is news. The same
rules hold for the Companion phones and for the SpotNav app's instant notifications:

- **Not while the car is away.** While the charger says no car is plugged in, SpotNav keeps planning (the card
  and the app stay up to date) but tells no new plan. After a plug-in it tells the first plan made for the car,
  or, if none comes, the plan that stands 45 minutes after the plug-in (or when its first window opens, if that
  is sooner). A charger that cannot tell whether a car is there tells as before; a moment when a charger that
  can tell says neither (a fault, an offline charger) counts as the last thing it did say.
- **One plan per burst.** A new plan is told 30 seconds after it was made, and only if no other plan came in
  the meantime: a few quick changes give one notification, for the plan they ended in. A plan that keeps
  changing is told two minutes after the first. Problems, a completed charge and the question which car is
  plugged in are never held back this way.
- **Not the same plan again.** A plan that is the one last told (after a restart too) is not told, nor is what
  is left of it: when the first window has ended, or the plan is calculated again partway through, with the
  same windows still ahead and no more energy. A real change to what is left is told.
- **Not your own change.** A new plan that SpotNav calculates within a minute after someone changed that
  charger's settings (in the app, the card or a SpotNav entity) is not told, nor does it wake the app, because
  the person already sees it.
- **Not a held Start.** A charge someone started by hand that the site's import target holds or pauses is said
  in the card's status (with *Release the import target for this charge*), never on the phones: the person who pressed
  Start sees it there.

The SpotNav app's own check every 15 minutes follows the same decision: it tells a new plan when Home
Assistant counted one (`plan_notice` in the [dashboard](api.md#the-dashboard-document)), not by comparing plans
itself. The [Charger events](api.md#home-assistant-events) entity still fires for every new plan, for automations.

### Not about a charge with no car

While the charger says no car is plugged in, a plan is kept for the car but nothing about its charge is told: not
that it will not be ready by the departure, not that a window did not start and not that it is complete. A window
that opens with no car starts nothing; plugging the car in inside it starts the charge. A departure that cannot be
met is told after the plug-in, with the plan made for the car, if it still cannot be met then. As for a new plan, a
charger that cannot tell whether a car is there tells as before, and a moment when it says neither counts as the
last thing it did say.

A charger can tell when it is an OCPP connector, or when its status sensor says it the way the card's connection
shows it (*disconnected*): Easee, Wallbox, Zaptec, go-e, Wattpilot, Peblar, NRGkick, Charge Amps, Lektrico,
OpenEVSE, Alfen, Heidelberg, GARO, DEFA, ABB Terra AC, Ohme, Monta and NexBlue. A status that does not prove the car is away
counts as neither: Charge Amps says *Unavailable* while its switch has the connector off, so a window opening then
still starts it (a car plugged in meanwhile would not be seen), and nothing is told once it says *Available*.
SmartEVSE's *Ready to Charge* is also said with a car plugged in while the charger is paused, so a SmartEVSE cannot
tell. A plain switch cannot tell.

## "Charging stopped or did not start as planned"

This is told only for a charge SpotNav expected: a window of the installed plan is open now. It is told
when, for three minutes, the charger:

- did not start the window's charge (the start failed, or the charger did not take it);
- stopped it, by something other than SpotNav (the charger's own app, a button on the charger, a fault);
- is unavailable in Home Assistant;
- is held by its own schedule or load balancer, or has its own enable switch off;
- charges, but the car takes no current.

It is **not** told for a window's planned end, a target or energy that was reached, a person's Start or
Stop in the card, the app or a button (it pauses Auto for the plug-in), a paused Auto, solar or hybrid running the charger, load balancing
pausing the charge for want of headroom (the card's status says that), or a car that was unplugged. Nor
is "did not start" told while a charger that can say whether a car is there says neither (a fault, an
offline charger, or a Wallbox showing `Ready`, which the Wallbox integration reports with or without a
car), a plan of kWh whose car
was read full since the window opened (read, not estimated, at its own charge limit, or at 100 % when that is not
known; a charger that is unavailable or switched off is still told), and a car that takes no current because it sits at its own charge limit, below the plan's target,
is not a fault.
It is told once while it lasts; if the charge recovers and stops again, it is told again.

A charge that already ran in the window and then stops or is held by the charger, with the charger still there
and enabled, may be a short pause from a service such as Tibber Grid Rewards (up to five pauses a session of about
ten minutes each). Such a stop is told only after **twenty** minutes instead of three. A shorter pause tells
nothing, SpotNav keeps its plan, and the pause is logged and counted in the charger's diagnostics
(`outside_pauses`).

A window's start that does not take (a cloud error, an Easee left at *awaiting start*) is sent again
by itself, 90 seconds, 5 minutes and 10 minutes after it (once only for a Webasto, whose start presses
its stop first). Those retries tell nothing of their own: "did not start" is still told after three
minutes, once, and a retry that gets the charge going later counts as the charge recovering. Nothing
is sent again while the charger's own schedule or load balancer holds the charge, while its enable
switch is off, once it says the car finished or the car refuses the charge (`SuspendedEV`), while its
charge control already reads on, or after
the window ended, the car was unplugged, a person pressed Stop, load balancing paused the charge or
solar took the charger.

The same event also tells when SpotNav gives up stopping a charger under a person's **Stop**: a charger
that keeps charging, or begins again, after three stops within ten minutes is left alone, and the
phones hear "The charger keeps charging although it was stopped". The card's status says so until the
person presses Start, Stop or Resume, or the car is unplugged. This one is not held back by a "did not
start" told shortly before it.

The same event also tells when **the car takes no current** the charger offers in a charge SpotNav runs (the plan's,
a person's Start, the sun's, a catch-up after a missed departure, the car's minimum level), below both its target and
its own charge limit, and SpotNav could not get it to take the charge: "The car is not taking current at 65 % though
the target is 80 %. Start the charge in the car's app." It is told once per plug-in (also across a restart), from any
charge, and in place of "the car takes no current" above. It is only for a Tesla whose charge SpotNav can start
([target state of charge](target-soc.md#starting-the-charge-in-the-car)), confirmed to be the car at the charger:
SpotNav first starts the charge in the car, and the notice comes only when the car still takes nothing two minutes
after that, or the start cannot be made. Any other car gets "the car takes no current" as before.

## Not ready in time across the site

A car's departure is not the only deadline: a [spa's](heat-pumps.md) booked bath and a sauna's session are too, and
under the import target or the main fuse they compete for the same room. When more than one car's charge, or any bath
or session, will not be ready in time, the phones get **one** notice for the whole site, titled *Not ready in time*,
instead of one per load:

> **SpotNav · Not ready in time**
> Spa 19:00: reaches 35 °C
> Garage 07:30: 4 kWh short under the 6.0 kW import target

- **One per phone.** It goes to the phones with *Not ready in time* on that follow a charger in it, and, when a bath or
  a session is in it, every phone with *Not ready in time* on. A phone gets it once.
- **The three choices that free the most** are its buttons (Android shows at most three): *Allow the peak* (sets the
  ceiling aside for every load in the notice at once, never the main fuse), *Later bath (20:00)*, *Later session
  (20:00)*, *Later departure (08:00)* and *Take what fits*, each named by its load. At a tie the choice that costs
  nothing comes first, then the load lower in the site's priority list (by default the bath gives way before the
  car). Tapping the notice opens the card's choice sheet (the house card's Plan tab) with every choice.
- **When.** Once per deadline: a new deadline joining tells it again, listing all that stand; never between 22:00 and
  07:00 (one from the night is told at 07:00 if it still stands). Taken off once nothing in it asks any more (it
  fits, or a choice was made on the phone, in the card or in the app). Unanswered, the site's priority list decides
  and each car's lasting *If the car cannot be ready in time* stands.
- A car alone keeps its own notice as above, with the same words and buttons. The plain *the departure cannot be met
  with the time left* stays each charger's own.

### The pool season

When the pool's water has stayed at about 10 °C or below for three days in autumn, the phones with *Pool season* on
are told once a season, in the daytime: *The water has been around 10 °C for three days: time to close the
pool season?*, with a *Close the season* button that closes it as the Pool tab's switch does.

## Safety notices

SpotNav runs a few protections for the hardware and the water: the spa's frost floor, the water heater's daily full
heat, the pool's circulation before its heat pump, the sauna's lock and longest run, the heat pump's relay opened
after a lowering, the fuse during a grid charge. When one of them **cannot be verified after SpotNav's own retries
have failed**, the phones with *Safety notices* on are told, and the card shows the same words as a warning (the
house card's face and the heat card's Now tab). It is never told for one lost answer.

| What | When it is told | What the message asks |
|---|---|---|
| The spa's frost floor | the water is at 10 °C or below and the heat has not come on after three writes | check the spa's power and connection, turn the heat on by hand |
| Legionella | the water heater's full heat has not been seen for two days while SpotNav switched it; SpotNav then stops switching it and leaves it on | check that it heats and that its thermostat is at 60 °C or more |
| The pool | the heat pump is on without circulation (or flow, or with a fault) and three offs have not shown | turn the heat pump off by hand, check the circulation pump |
| The sauna | it is still on after its lock or its longest run and three offs have not shown | turn it off by hand |
| The water heater | SpotNav has held it off for 8 hours and two ons have not shown, or its switch does not read; also a switch no longer chosen that stays off | turn it on by hand, check the switch |
| The heat pump's relay, SG Ready, curve offset | a lowering or a raise is still on after three openings were not read back, or its contact has not read since before its longest run (3 hours) ended | set it back by hand |
| A relay SpotNav can no longer reach | a contact SpotNav held closed was removed, replaced by another device under the same entity id, or would not open; told for a day at most, or until it reads open | check that the heat pump's relay is open |
| The battery, with "If Home Assistant stops" accepted | contact with the battery was lost during a grid charge and its hand-back is not taken after a retry; or SpotNav has given up stopping the charge | stop the charge in the inverter's app ([grid charging](battery-grid-charging.md)) |

- **Once, then once a day.** Each is told once when it begins and again once a day while it lasts, under the same tag,
  so the reminder replaces the first notice. A battery's two cases are one occurrence: "contact lost" may change to
  "cannot stop" once, never back.
- **It clears itself.** When the protection works again (the heat came on, the relay reads open, the battery's
  hand-back is read back), the notice is taken off the phones and the warning leaves the card, a few minutes after.
  A case that was told stays until then: a switch that answers again but is still off is still told.
- **A device that does not answer.** A spa below its floor, a sauna SpotNav started that is past its lock or longest
  run, a pool heat pump last read on without circulation, a water heater's switch and a heat pump's relay are also
  told when the device has not answered for a while (ten minutes; five for the water heater's switch; a relay once
  it is past its longest run). The message then says what SpotNav last did and asks you to look on site or in the
  device's own app: SpotNav cannot know what the device does. A spa whose heat reads on while its water stays cold
  is not told.
- **Legionella after an outage.** When the water heater's switch was left off and told, the want of full heat that
  follows from it is not a second message: it is told only if full heat is still not seen four hours after the
  switch worked again.
- **At night.** Frost, a pump without water, a sauna left on, a heat pump held lowered and a battery are told at once,
  also between 22:00 and 07:00. The water heater and a raise wait for 07:00. No reminder is sent at night: a
  reminder that falls due then comes at 07:00.
- **Who.** On by default for a new phone. When SpotNav is updated from a version before them, they are turned on for
  every phone that hears *Not ready in time* or *Pool season*. *Not ready in time* is on by default for every phone,
  so in practice nearly every phone gets them; only a phone where both were turned off does not. Each phone can turn
  them off. (Going back to 3.0.0b10 and then forward again turns them on again by the same rule: that version does
  not keep the choice.)
- **Told means taken.** A case counts as told once the Home Assistant app's service or the SpotNav server took the
  message; neither proves that the phone showed it. While none does (the service is not ready after a start, no
  network), it is tried again every five minutes. A phone that turns the event on while a case stands hears of it
  within a minute.
- **A restart.** A case that stands is kept: Home Assistant's restart neither takes it off nor sends it again, and
  its daily reminder keeps its time.
- **Home Assistant must be running.** A notice is sent by Home Assistant: if Home Assistant itself stops, none can be.
  The phone's editor says so beside the switch.

A charger whose own current cannot be read, once load balancing has lowered or paused it for that, is told by the
same rules but as the charger's own event, *The charger's own current cannot be read* (in the daytime, to the phones
that follow that charger, on by default where the phone hears *Charging stopped or did not start as planned*).

The house card shows every case of the site as a warning line above its tabs, the heat card on its Now tab, and the
battery's also in the battery settings.

A SpotNav app that shows these itself says so (`safety` and `charger_unread` in its `shows`): it reads them from the
house page and the heat page at its check, shows them as warnings on its house page, and is woken at once with
instant notifications on. An older app's phone gets them through the Home Assistant app, where it has one.

## What a notification says

A short line in Home Assistant's language (English, Swedish, Danish, Norwegian, Finnish, German, Dutch, French or Spanish), titled
with the charger's name, for example:

> **SpotNav · Garage**
> Charging complete: the target 80 % was reached (the car shows 81 %). 12.4 kWh charged, 18.30 kr.

A target's completion says what the stop was taken on. On the car's reading it gives the target and the
level the car shows. On the estimate from delivered energy (no fresh reading came after the car was asked,
see [Target state of charge](target-soc.md)) it never says the target was reached: *Charging stopped at 83 %
(estimated), the target is 80 %.* A car that ended the charge itself just short of the target is told as
*The car stopped charging at 79 %, just below the target 80 %.* A car that ended the plan's charge on an estimate
short of the target is told then, on the estimate (*Charging stopped at 86 % (estimated), the target is 91 %.*), while
the plan waits for the car's level; the period's end that follows is not told again. When the car's own level then
says it is full, the end is told once more with that level.

Charging complete gives the energy and the cost of that charge from its session, a new plan its start
time, planned energy and estimated cost. Tapping the notification opens Home Assistant on the dashboard
the settings were saved from.

The same event for the same charger is not sent again within 15 minutes, and a charger sends at most
twelve notifications an hour. Each kind has its own tag, so a phone replaces an older notification of
the same kind instead of stacking them. On Android they arrive in a notification channel named
**SpotNav**, which can be given its own sound or importance in the phone's settings.

## Instant notifications in the SpotNav app

The SpotNav Android app can tell its own phone about the same events without the Companion app. It
checks Home Assistant every 15 minutes by itself; with **Instant notifications** turned on in the app,
Home Assistant also wakes it at once through the SpotNav server when one of the events the app chose
happens. The wake-up carries nothing but an opaque reference to the phone: the app then reads what
happened from Home Assistant, as it always does. The Home Assistant diagnostics of a charger say
whether an app is registered and how the last wake-up went.

**Testing.** The action `spotnav.send_test_notification` (Developer tools → Actions), optionally for
one charger, sends each phone that is on and follows the charger a test: through its SpotNav app where the app can be
woken, else through its Companion app. It is
refused when no charger has the app's instant notifications turned on, and the result per charger is
logged. Only an administrator may run it.

## For the paired app and automations

The phones are read and changed with `spotnav/notification_phones` and `spotnav/update_notification_phone`, the app's
own phone with the webhook action `phone_notifications` (see [Apps and API](api.md)). The settings record's
`notifications` field still answers older clients, read from the phones. The
[Charger events](api.md#home-assistant-events) entity fires for automations whatever is chosen here.
