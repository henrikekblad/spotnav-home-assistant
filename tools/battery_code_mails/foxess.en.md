Subject: SpotNav: testing FoxESS battery control

Hi,

Thank you for signing up to test SpotNav's control of your FoxESS battery. Here is what happens next.

**Before the test.** SpotNav controls a FoxESS only through the foxess_modbus integration (nathanmarlor), and only
while the work mode reads Self Use. If the Fox app or cloud runs a schedule or a mode of its own, SpotNav only watches
and the test waits. Please do not set Back-up or Force Discharge by hand around the test: SpotNav takes that for
another system and stays away. Be near Home Assistant or the Fox app while it runs, in case something needs setting
back by hand.

**The hardware test.** In the SpotNav card: Settings → Support → Hardware test, then Start. That is all: there is
nothing else to do or to watch. The test waits by itself for a suitable moment (the house using more than the sun
gives, the battery between its limits, no car charging) and runs only in waking hours, 08–21. It takes about fifteen
minutes. While it runs, your phones with SpotNav's notices get a message with a "Stop the test" button.

What it does on a FoxESS, through the integration's entities:

1. Hold: Max Discharge Current to 0, so the battery stops covering the house.
2. A small grid charge: Max Charge Current to the current of about 2 kW (less if the fuse needs it), then the work
   mode Back-up, which charges from the grid at that current. This is also what would be left if Home Assistant
   stopped during a charge, so the test fails this step by name if the battery charges far above what was asked
   (Back-up ignoring Max Charge Current), or not at all.
3. Cover the house: the work mode back to Self Use, Max Charge Current to 0, so the battery covers the house.
4. A small sale: Max Discharge Current to the current of about 1 kW, Force Discharge Power to 1 kW, the work mode Force
   Discharge (the integration's remote control). Checked the same way as the charge.
5. Hand back: the work mode to Self Use first, then Max Charge Current, Max Discharge Current and Force Discharge Power
   to the values they had.

It stops at once and hands back if a write does not read back, if the battery does not do as told or if a phase
comes near the main fuse. The result is sent to me by itself when the test ends, while Beta tester is on.

**A few questions**, if you have a moment (a reply to this e-mail is fine):

1. Your inverter model and size (H1, KH, H3, H3-Pro, H3-Smart, AC, or a 1KOMMA5 unit), your battery packs, and the
   firmware the integration shows (Master, Slave and Manager versions). How Home Assistant reaches it (RS485, LAN,
   W610 dongle) and the integration's poll rate.
2. During the test's grid charge, how much did the battery take, and how much did your meter show on each phase?
3. Two battery packs (H3-Pro, H3-Smart): does Max Charge Current limit each pack or both together?
4. Does anything else write to the inverter: a schedule in the Fox app or cloud, 1KOMMA5's Heartbeat, an
   aggregator, another EMS?
5. After a restart of Home Assistant, what does the work mode read, and does it match the Fox app?

**Stopping.** Press "Stop the test" in the notice or in the card's hardware test, at any time. To stop testing
altogether (nothing more is sent), untick Beta tester under Support.

**If something is left behind** (Home Assistant restarted mid-test, say), restore by hand in Home Assistant or the Fox
app: the work mode to Self Use first, then Max Charge Current and Max Discharge Current back to your values (often the
battery's maximum), then turn SpotNav's battery switch off.

I read the test's log and answer you by e-mail.

SpotNav

---8<--- code
Subject: SpotNav: your control code for FoxESS

Hi,

Thank you for running the hardware test. I have read its log and it looks right, so here is the control code for
your installation:

{code}

Paste it in the SpotNav card: Settings → Support → Hardware test → Control code, then Enter. Spaces and line breaks
do not matter. It works only on your Home Assistant installation and your FoxESS. After that you can switch control
on in the home battery section ("Battery control").

What control does on your FoxESS, only from the work mode Self Use: a hold sets Max Discharge Current to 0, covering
the house without storing sets Max Charge Current to 0, a grid charge sets Max Charge Current to the current of the
charge and the work mode to Back-up, a sale (in Balanced or Max profit only) uses the integration's Force Discharge
with Max Discharge Current at the current of the sale. Each is handed back with Self Use first.

**If Home Assistant stops** during a grid charge, the battery keeps charging in Back-up at the current SpotNav set,
which is sized for that case under your main fuse, until it is full. During a sale the inverter falls back to Feed-in
First after half a minute: that costs a little money, never more export than the inverter's rating. When Home
Assistant is back, SpotNav hands back by itself; if it stays down, set the work mode to Self Use in the Fox app.

After a firmware or integration update SpotNav checks the battery again by itself; no new code is needed. If that
check fails, the card asks for the hardware test again.

For 30 days from now beta testing keeps sending one report a night, so I can see how control runs. Untick Beta tester
under Support to stop them at any time; the code keeps working.

**Restore by hand** if you ever need to: the work mode to Self Use, Max Charge Current and Max Discharge Current back
to your values, then turn SpotNav's battery switch off.

SpotNav
