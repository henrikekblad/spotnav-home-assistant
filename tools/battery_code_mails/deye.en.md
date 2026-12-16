Subject: SpotNav: testing Deye / Sunsynk battery control

Hi,

Thank you for signing up to test SpotNav's control of your Deye / Sunsynk battery. Here is what happens next.

**Please reach out first.** Deye control is tested one plant at a time, in order. If you have not been in touch with
me yet, reply to this e-mail before you run the test, and I will tell you when it suits. Nothing is written for
control until I have read your test and sent you a control code for your installation.

**Before the test.** SpotNav takes the battery only while the inverter's *Time of Use* reads Disabled (off): with
Time of Use on, the inverter runs its own programmes and SpotNav only watches. If you use the Sunsynk add-on
(kellerza), add the sensor group "battery" (or "advanced") to its SENSORS option, so that *Battery Max Charge
current* and *Battery Max Discharge current* reach Home Assistant. With the Solarman integration (davidrapan) they
are there already.

**The hardware test.** In the SpotNav card: Settings → Support → Hardware test, then Start. That is all: there is
nothing else to do or to watch. The test waits by itself for a suitable moment (the house using more than the sun
gives, the battery between its limits, no car charging) and runs only in waking hours, 08–21. It takes about ten
minutes. While it runs, your phones with SpotNav's notices get a message with a "Stop the test" button.

What it does on a Deye / Sunsynk, and only while Time of Use is off:

1. Hold: Battery Max Discharging Current to 0 A, so the battery stops covering the house.
2. The grid charge is skipped here: the current limits never charge a Deye from the grid (that is only the
   optional time-of-use part below).
3. Cover the house: the discharge limit back and Battery Max Charging Current to 0 A, so the battery covers the
   house and stores nothing.
4. Hand back: Battery Max Charging Current and Battery Max Discharging Current to the values they had.

It stops at once and hands back if a write does not read back, if the battery does not do as told or if a phase
comes near the main fuse. The result is sent to me by itself when the test ends, while Beta tester is on.

**Grid charge and sale through the time-of-use table (Solarman only).** With the Solarman integration the hardware
test adds two steps, about 15 minutes more, after the four above (there is nothing to turn on; on a model whose table
SpotNav has not mapped they are skipped):

5. tou_mask: SpotNav keeps your time-of-use table, the weekdays, the grid charge current and max sell power, then
   writes one small grid charge slot over the current time (about 1.5 kW, under the fuse). First with only yesterday
   in the Time of Use weekdays: the battery must not charge from the grid. Then with only today: it must, and not
   much faster than asked. Then only yesterday again: the charge must stop. This is what makes a table SpotNav wrote
   lapse by itself if Home Assistant stops.
6. tou_persist: the table must still read as written after five minutes.
7. sale (single phase, only in Selling First with your own time-of-use table on; skipped otherwise): one small sale
   slot over the current time (about 1 kW, under the fuse), with today in the weekdays. The battery must discharge
   about that much more than it did for the house, then stop when only yesterday is left in again. It is tried without
   the programme's sell flag first and then with it, so the log tells whether your firmware needs it.

Then your own table, weekdays, current and max sell power are written back exactly. A sale through the table opens
only once step 7 passed.

A grid charge needs the inverter's own *Battery Grid Charging* switch on; SpotNav never turns it on. Afterwards,
please check in the app that your time-of-use page looks as it did before the test.

What would help me most on the time-of-use part, if you can:

* The firmware of both boards (*Device Control Board Firmware Version* and *Communication Board*), 1-phase or
  3-phase, LV or HV battery, and the logger (Wi-Fi stick model).
* A power cut test, only if you are comfortable with it: change one programme's SoC in the app, switch the inverter
  off (AC and DC) and on again, and tell me whether the value was kept. The same for *Battery Grid Charging Current*
  and *Export Surplus Power*.
* If Home Assistant has ever been off for two days: was Time of Use off by itself afterwards, and did the battery
  still cover the house or stand idle?
* On a single phase inverter in Selling First: does a programme with a SoC below the battery's level export at the
  programme's power, up to *Export Surplus Power*? Does your app show a sell flag per programme?
* How far the inverter's clock is from Home Assistant's, and whether it drifts.
* Whether any setting was ever lost or the Wi-Fi stick stopped answering after several writes in a row.

**Stopping.** Press "Stop the test" in the notice or in the card's hardware test, at any time. To stop testing
altogether (nothing more is sent), untick Beta tester under Support.

**If something is left behind** (Home Assistant restarted mid-test, say), restore by hand in Home Assistant: set
Battery Max Charging Current and Battery Max Discharging Current back to your values (often the battery's maximum),
then turn SpotNav's battery switch off.

Three things that help me read the log, if you know them: the inverter's model (for example SUN-12K-SG04LP3-EU) and
firmware, which integration and version you use, and whether anything else writes to the inverter (the Deye or
Sunsynk app's schedule, Predbat, evcc, Solar Assistant). If you know it, or can ask your installer: does Deye say
whether the time-of-use settings are kept in flash memory, and how many writes it takes?

I read the test's log and answer you by e-mail.

SpotNav

---8<--- code
Subject: SpotNav: your control code for Deye / Sunsynk

Hi,

Thank you for running the hardware test. I have read its log and it looks right, so here is the control code for
your installation:

{code}

Paste it in the SpotNav card: Settings → Support → Hardware test → Control code, then Enter. Spaces and line breaks
do not matter. It works only on your Home Assistant installation and your Deye / Sunsynk. After that you can switch
control on in the home battery section ("Battery control").

What control does on your Deye / Sunsynk: it only sets the two current limits (Battery Max Charging Current and
Battery Max Discharging Current), and only while Time of Use is off. Without the time-of-use part below it never
charges from the grid, never sells and never changes your time-of-use programmes. It writes only when the plan
changes what the battery should do, at most 48 writes a day (putting a limit back counts too), since nobody states
how often the inverter may be written. If Home Assistant stops, a limit SpotNav set stays until Home Assistant is
back; the battery then covers less of the house, it never takes more from the grid because of it.

After a firmware or integration update SpotNav checks the battery again by itself; no new code is needed. If that
check fails, the card asks for the hardware test again.

For 30 days from now beta testing keeps sending one report a night, so I can see how control runs. Untick Beta tester
under Support to stop them at any time; the code keeps working.

If the hardware test also passed its two time-of-use steps, SpotNav may also charge from the grid (not in Selling
First, where the other programmes would sell what was bought) and (single phase, Selling First) sell through the
time-of-use table. It then owns the whole table: it writes only what changes, at
most 64 registers a day, keeps Time of Use on for today and tomorrow only so the table lapses by itself within two
days if Home Assistant stops, and writes your own table back when it stops. If you or another tool change the table
or the work mode meanwhile, SpotNav stops writing it and leaves yours as you set it.

**Restore by hand** if you ever need to: Battery Max Charging Current and Battery Max Discharging Current back to
your values, then turn SpotNav's battery switch off. With the time-of-use part: your programmes, Time of Use
weekdays, Battery Grid Charging Current and Export Surplus Power back in the app.

SpotNav
