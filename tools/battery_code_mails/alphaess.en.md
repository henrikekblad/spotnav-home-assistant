Subject: SpotNav: testing Alpha ESS battery control

Hi,

Thank you for signing up to test SpotNav's control of your Alpha ESS battery. Here is what happens next.

**Before the test.** Update the Alpha ESS Modbus integration to 1.17 or later. Set its Inverter AC Limit to your
inverter's size (it starts at 3 kW, which also caps what SpotNav may ask for) and leave Dispatch PV Enabled on. If
another system runs the battery (an energy manager, or a supplier's or AlphaCloud's own dispatch), pause it first:
SpotNav never writes while someone else's dispatch is running, and the test refuses to run.

**The hardware test.** In the SpotNav card: Settings → Support → Hardware test, then Start. That is all: there is
nothing else to do or to watch. The test waits by itself for a suitable moment (the house using more than the sun
gives, the battery between its limits, no car charging) and runs only in waking hours, 08–21. It takes about twenty
minutes. While it runs, your phones with SpotNav's notices get a message with a "Stop the test" button.

What it does, through the integration's Dispatch, only when no dispatch is running:

1. Hold: a dispatch in the mode "Battery only Charges from PV" at 0 kW, Dispatch Duration 5 minutes; the battery
   stops covering the house (it still stores sun).
2. Stops by itself: the hold renewed once, then left alone, timing how long the inverter keeps it before it covers
   the house by itself (about five minutes are expected).
3. A small grid charge: a dispatch in the mode "State of Charge Control" at a low power (at most 2 kW, within the
   Dispatch Power range, less if the fuse needs it), stopping at 100 %.
4. Cover the house: the dispatch stopped, the inverter's own self-consumption.
5. Hand back: the dispatch stopped, then Dispatch Power, Dispatch Mode, Dispatch Stop at SoC and Dispatch Duration
   as they were.

It stops at once and hands back if a write does not read back, if the battery does not do as told or if a phase
comes near the main fuse. The result is sent to me by itself when the test ends, while Beta tester is on.

**Stopping.** Press "Stop the test" in the notice or in the card's hardware test, at any time. To stop testing
altogether (nothing more is sent), untick Beta tester under Support.

**If something is left behind** (Home Assistant restarted mid-test, say), restore by hand in Home Assistant: turn
Dispatch off (or press Dispatch Reset), then turn SpotNav's battery switch off. A dispatch left standing also ends
by itself when its five minutes run out.

I read the test's log and answer you by e-mail.

SpotNav

---8<--- code
Subject: SpotNav: your control code for Alpha ESS

Hi,

Thank you for running the hardware test. I have read its log and it looks right, so here is the control code for
your installation:

{code}

Paste it in the SpotNav card: Settings → Support → Hardware test → Control code, then Enter. Spaces and line breaks
do not matter. It works only on your Home Assistant installation and your Alpha ESS. After that you can switch
control on in the home battery section ("Battery control").

What control does on your Alpha ESS: a hold is a dispatch in the mode "Battery only Charges from PV" at 0 kW, a grid
charge a dispatch in the mode "State of Charge Control" at the rate (within the Dispatch Power range), each with a
Dispatch Duration of 5 minutes; SpotNav renews the dispatch every two minutes, so it ends by itself within five
minutes if Home Assistant stops. Covering the house and every hand-back stop the dispatch, so the inverter runs its
own self-consumption. While someone else's dispatch runs, SpotNav only watches.

After a firmware or integration update SpotNav checks the battery again by itself; no new code is needed. If that
check fails, the card asks for the hardware test again.

For 30 days from now beta testing keeps sending one report a night, so I can see how control runs. Untick Beta tester
under Support to stop them at any time; the code keeps working.

**Restore by hand** if you ever need to: turn Dispatch off (or press Dispatch Reset), then turn SpotNav's battery
switch off.

SpotNav
