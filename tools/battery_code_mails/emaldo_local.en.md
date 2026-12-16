Subject: SpotNav: testing Emaldo control with Local control for Emaldo

Hi,

Thank you for signing up to test SpotNav's control of your Emaldo Power Core under the community firmware Local
control for Emaldo. Here is what happens next.

**Please write to me first.** Reply to this e-mail before you start anything below, and wait for my answer. This
control has never run on a box, and I want to go through your setup with you before the first test.

**Before the test.** SpotNav controls the box only through the firmware's driver role, version 0.5.5 to 0.6.x or
0.9.x (0.7.x and 0.8.x are not controlled: please update to 0.9.0; a newer release is only watched until SpotNav names
it), over MQTT (Home Assistant's MQTT integration with the box's discovery), and only while:

- the box's work mode (the Optimizer) reads auto, and the driver's writes are on (not read-only). From 0.9.0 the box's
  own planner (Quick or Optimal) works too, once you accept the takeover in the card: SpotNav's hold and grid charge
  then go before the planner for the quarter hours they run, and the planner runs every other quarter hour. Please
  run the hardware test in auto all the same, so that each step shows on its own;
- the box's own role topic says driver, and no bridge role publishes on the same MQTT prefix;
- the box's own table is a daily table that covers the house in every quarter (96 slots of 101, repeating). That
  table is the box's normal under SpotNav: it covers the house and stores the sun, and every hand-back writes it
  back. SpotNav's documentation (home battery brands, Emaldo) shows the one MQTT message that sets it. From 0.9.0 the
  setting override_default at 101 with an empty table does the same;
- Max charge power is set on the box (SpotNav cannot set it; a grid charge runs at the charge power, and it must fit
  under the fuse cap, else it is refused).

SpotNav does not sell from the box yet: a discharge slot would run at the box's own discharge power, which SpotNav
cannot bound by an export cap.

If any of these is not so, SpotNav only watches the box and writes nothing; the card says why.

**The hardware test.** In the SpotNav card: Settings → Support → Hardware test, then Start. The test waits by itself
for a suitable moment (the house using more than the sun gives, the battery between its limits, no car charging) and
runs only in waking hours, 08–21. It takes about fifty minutes, most of it the last step. While it runs, your phones
with SpotNav's notices get a message with a "Stop the test" button.

What it does: every write is one table sent to the box, counted as taken only when the box answered it ok and
published it back. Each of SpotNav's tables is one-shot and ends by itself: the action stops at a quarter boundary at
least three minutes before its deadline, 30 minutes after it was sent, then the box idles and clears the table.
SpotNav sends it again every five minutes while it runs.

Step 1, hold: a table with the idle slot; the battery must stop covering the house.

Step 2, a small grid charge: a table with a charge slot, at the box's own charge power.

Step 3, cover the house: the box's daily table (nothing new is written).

Step 4, the deadline: SpotNav holds, sends the table once more, then stops sending it and times how long the box
takes to clear it by itself (about 30 minutes), and checks that the box drove the battery at 0 W before the clear.

Step 5, hand back: the box's daily table.

It stops at once and hands back if the box does not answer, if the battery does not do as told or if a phase comes
near the main fuse. The result is sent to me by itself when the test ends, while Beta tester is on.

**Stopping.** Press "Stop the test" in the notice or in the card's hardware test, at any time. To stop testing
altogether (nothing more is sent), untick Beta tester under Support.

**If something is left behind** (Home Assistant restarted mid-test, say): the box clears SpotNav's table by itself
within 30 minutes and then idles. Set the daily table again as in the documentation, then turn SpotNav's battery switch
off.

I read the test's log and answer you by e-mail.

SpotNav

---8<--- code
Subject: SpotNav: your control code for Emaldo (Local control for Emaldo)

Hi,

Thank you for running the hardware test. I have read its log and it looks right, so here is the control code for
your installation:

{code}

Paste it in the SpotNav card: Settings → Support → Hardware test → Control code, then Enter. Spaces and line breaks
do not matter. It works only on your Home Assistant installation and your box. After that you can switch control on
in the home battery section ("Battery control").

What control does on your box: a hold and a grid charge are one-shot tables (the idle slot, a charge slot at the
box's charge power), sent again every five minutes; it does not sell from the box yet; covering the house
and every hand-back are your daily table. If Home Assistant stops, the action ends by itself within 27 minutes, the
box then idles and clears the table. A grid charge always stays under the cap for the fuse, counted as if all of it
were on one phase. If someone else's table is standing, or the box runs charge, discharge or idle, SpotNav does not
start; in the box's own planner (Quick or Optimal, from 0.9.0) it starts only once you accepted the takeover in the
card, and the planner runs again by itself whenever SpotNav hands back.

After a firmware or integration update SpotNav checks the battery again by itself; no new code is needed. If that
check fails, the card asks for the hardware test again.

For 30 days from now beta testing keeps sending one report a night, so I can see how control runs. Untick Beta tester
under Support to stop them at any time; the code keeps working.

**Restore by hand** if you ever need to: set the daily table again as in the documentation, then turn SpotNav's
battery switch off.

SpotNav
