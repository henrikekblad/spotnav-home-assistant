Subject: SpotNav: testing Sungrow battery control

Hi,

Thank you for signing up to test SpotNav's control of your Sungrow hybrid. Here is what happens next.

**Before the test.** SpotNav controls a Sungrow only through mkaiser's Sungrow Modbus YAML package, and only while
nothing else runs the battery: EMS mode must read "Self-consumption mode (default)" and Battery forced charge discharge
"Stop (default)". If an aggregator or a VPP (EMS mode "VPP"), an outside EMS or a schedule in iSolarCloud runs your
battery, SpotNav only watches it and writes nothing; the test then waits. Please do not set Forced mode by hand around
the test: SpotNav takes that for another system and stays away for two days (an administrator can clear that in the
card's battery section).

**The hardware test.** In the SpotNav card: Settings → Support → Hardware test, then Start. That is all: there is
nothing else to do or to watch. The test waits by itself for a suitable moment (the house using more than the sun
gives, the battery between its limits, no car charging) and runs only in waking hours, 08–21. It takes about fifteen
minutes. While it runs, your phones with SpotNav's notices get a message with a "Stop the test" button.

What it does, through the package's entities:

1. Hold: Battery max discharge power to 10 W; the battery stops discharging (it still stores sun).
2. A small grid charge: Battery forced charge discharge power at the test's power (at most 2 kW, less if the fuse
   needs it), EMS mode "Forced mode", Battery forced charge discharge "Forced charge". The test fails this step if
   the inverter turns Forced mode back by itself, or if the battery charges far above the power asked for.
3. Cover the house: Battery forced charge discharge "Stop (default)", EMS mode "Self-consumption mode (default)",
   Battery max discharge power back.
4. A small sale: the forced power at 1 kW (less if the export side needs it), EMS mode "Forced mode", Battery
   forced charge discharge "Forced discharge", then "Stop (default)" and self-consumption again. Checked the same
   way as the charge.
5. Hand back: everything as it was before the test.

It stops at once and hands back if a write does not read back, if the battery does not do as told or if a phase
comes near the main fuse. The result is sent to me by itself when the test ends, while Beta tester is on.

**A few questions**, if you have a moment (a reply to this e-mail is fine):

1. Your inverter model (SH-RS, SH-RT or SH-T, and its size), your battery model, and the firmware strings the
   package shows (Inverter Firmware Version, ARM and DSP software, Communication Module Firmware Version).
2. The package's release date (top of modbus_sungrow.yaml), whether you use the multi-inverter files (`_inv_1`), and
   whether Home Assistant reaches the inverter over its LAN port or a WiNet-S, with or without a Modbus proxy.
3. Does Battery level match the percentage in the iSolarCloud app, also when your min and max SoC are not 0 and 100?
4. While the app shows the battery charging, is Battery power negative?
5. With sun on the panels, does a forced charge of a given power take all of it from the grid, or does the sun count
   towards it? Are "Max. permitted charging power from AC" or "Import power limit" set in iSolarCloud?
6. Three-phase only: during the test's grid charge, how much did your meter show on L1, L2 and L3?
7. Does anything else write to the inverter: an iSolarCloud schedule, the installer's forced charge windows, an
   aggregator, another EMS or charger controller?
8. After an inverter restart, does Battery max discharge power keep its value?
9. Has Modbus polling ever made the inverter restart? Which polling interval do you use?

**Stopping.** Press "Stop the test" in the notice or in the card's hardware test, at any time. To stop testing
altogether (nothing more is sent), untick Beta tester under Support.

**If something is left behind** (Home Assistant restarted mid-test, say), restore by hand in Home Assistant: Battery
forced charge discharge to "Stop (default)", then EMS mode to "Self-consumption mode (default)", Battery max discharge
power to your value (often the battery's full power), then turn SpotNav's battery switch off.

I read the test's log and answer you by e-mail.

SpotNav

---8<--- code
Subject: SpotNav: your control code for Sungrow

Hi,

Thank you for running the hardware test. I have read its log and it looks right, so here is the control code for
your installation:

{code}

Paste it in the SpotNav card: Settings → Support → Hardware test → Control code, then Enter. Spaces and line breaks
do not matter. It works only on your Home Assistant installation and your Sungrow. After that you can switch control
on in the home battery section ("Battery control").

What control does on your Sungrow: a hold sets Battery max discharge power to 10 W; a grid charge sets the forced
power, EMS mode "Forced mode" and "Forced charge"; a sale (only in a mode that sells) the same with "Forced
discharge"; every hand-back sets "Stop (default)", then "Self-consumption mode
(default)", and the powers back. The inverter has no dead-man in Forced mode: a forced charge goes on until it is
told otherwise, so SpotNav caps every grid charge for the case that Home Assistant stops, counting all of it on one
phase. A sale left standing that way goes on until the battery's min SoC: it never adds import, but it sells at
whatever price the hours bring. Whenever another system (a VPP, an outside EMS, a schedule) runs the battery, SpotNav only watches.

After a firmware or package update SpotNav checks the battery again by itself; no new code is needed. If that check
fails, the card asks for the hardware test again.

For 30 days from now beta testing keeps sending one report a night, so I can see how control runs. Untick Beta tester
under Support to stop them at any time; the code keeps working.

**Restore by hand** if you ever need to: Battery forced charge discharge to "Stop (default)", EMS mode to
"Self-consumption mode (default)", Battery max discharge power to your value, then turn SpotNav's battery switch off.

SpotNav
