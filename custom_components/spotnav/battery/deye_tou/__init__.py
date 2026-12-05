"""Grid charge and sale on Deye / Sunsynk / Sol-Ark hybrids through the inverter's time-of-use table, under the
battery's own opt-in with no setting of its own, behind a passed hardware test (**mapped, never run on a device**;
research and design: `plans/research_integrations/deye_flash_2026-12-03.md`, `plans/deye_tou_build.md`).

A Deye has no power setpoint and no dead-man: grid charge and sale exist only as the six slots of its time-of-use
table (a start time, a power, a SoC target and a grid-charge bit each), which **repeat every day** and stay in the
inverter if Home Assistant stops. So this path is built around that:

* **SpotNav owns the whole table while it runs it** (`owner.TouOwner`). The table, the weekday mask, the grid
  charge current and max sell power are read and kept (the snapshot, stored before the first write) and written
  back exactly on every way out: control turned off, shadow only, the plan without a grid charge or
  sale in the next day, readings lost (`STALE_S`), an unload, an error, the day's write budget spent. A work mode
  someone else changed while every word of the table is SpotNav's is handed back. A table someone else changed while
  SpotNav owns it is theirs: given up, nothing written over their words (`owner.TouOwner.give_up`), only SpotNav's own
  blocks they left untouched written back (`owner.UNTOUCHED_BLOCKS`), reported as controlled from outside.
* **A day plan of at most six slots** (`windows.py`): the plan's grid charges and sales in the next 24 hours, rounded
  inward to five minutes; elsewhere the owner's own slot at that hour (where the owner's table was on) or the
  battery's floor. Written by block and only what differs from a fresh read (`table.diff`), each write read back
  after `owner.WRITE_GAP_S`, the grid bits that go away first and the mask last; packed bits (the mask's bits 8-15,
  a source's generator, mode and sell bits) are read, modified and written back.
* **A budget** (`owner.DAY_REGISTERS` registers and `owner.DAY_PLANS` plans a day by the inverter's date): spent, the
  table is handed back and nothing taken again that day. Nobody states how many writes the inverter's memory takes;
  the budget keeps the worst case at years even for 100 000 cycles a cell.
* **The weekday mask as the dead-man**: the mask is on for today and tomorrow only (by the inverter's clock) and
  renewed each day, so a table SpotNav stopped writing lapses by itself within one to two days (the inverter then
  runs its plain work mode). The hardware test checks this on the plant (`mask_test.py`): without a passed
  `tou_mask` and `tou_persist` on the plant's firmware there is no grid charge and no sale (`gate.tou_actions`).
* **Bounds that stand with Home Assistant down**: a grid charge slot's power is the grid charge current, sized at
  the HA-down cap counted as standing (the slot repeats: the acceptance of the HA-down risk never lifts it here) and
  at the highest LV voltage; a sale's slot power is at most the export side's fuse rule now, and max sell power is
  lowered to the fuse less the margin on the inverter's phase (never raised), so sun and battery together stay
  under it. A live cap that falls below the charge written lowers the grid charge current at once (the brake, never
  refused). The limits recipe (`commands.DEYE_CONTROL`: max charge or discharge current at 0 A) runs as before.
* **Refused rather than guessed** (`registers.family_for`, `table.plausible`): HV three phase models, devices without
  a battery map, a firmware whose words are no time-of-use table, the kellerza add-on (no raw register service), a
  clock off by more than `CLOCK_MAX_S`, a sale on the three phase map, or where the owner's work mode is not
  Selling First with the owner's own table on (`sale_refusal`), and a grid charge in Selling First
  (`grid_charge_refusal`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from .owner import DAY_PLANS, DAY_REGISTERS, WRITE_GAP_S
from .registers import LP1, LP3, LV_MAX_V, TouMap

#: On since 3.1.0b2 (held back in 3.1.0b1). Turned off, the time-of-use table is inert (no look, no write, no take or
#: hand-back, no hardware-test steps, the Deye recipe at its 3.0.0 revision with the limits alone). Read at each use
#: (`deye_tou.DEYE_TOU_ENABLED`), so tests may turn it off.
DEYE_TOU_ENABLED: Final = True

#: How long readings may fail while SpotNav owns the table before it is handed back (s).
STALE_S: Final = 600.0
#: How often the table is read while owned, to see another writer (s).
READ_EVERY_S: Final = 120.0
#: The largest offset between the inverter's clock and Home Assistant's (s) the windows are written with.
CLOCK_MAX_S: Final = 300.0
#: The hardware test's grid charge (kW) at most: under the HA-down cap.
TEST_KW: Final = 1.5


@dataclass(frozen=True, slots=True)
class TouSpec:
    """What the time-of-use path writes, for the recipe's fingerprint (`tools/recipe_fingerprints.py`): its maps,
    its budget and its pacing. Data only."""

    maps: tuple[TouMap, ...]
    day_registers: int
    day_plans: int
    write_gap_s: float
    lv_max_v: float
    clock_max_s: float


DEYE_TOU: Final = TouSpec(
    maps=(LP1, LP3), day_registers=DAY_REGISTERS, day_plans=DAY_PLANS, write_gap_s=WRITE_GAP_S, lv_max_v=LV_MAX_V,
    clock_max_s=CLOCK_MAX_S,
)


def grid_charge_refusal(work_mode: int | None) -> str | None:
    """Why a grid charge cannot run on this plant (`None` when it may): a work mode not read yet, and Selling First
    (0), in which every slot without the grid bit sells the battery down to its target: the slots after SpotNav's
    charge (the owner's own, or the floor where the owner's table was off) would sell what the plan just bought."""
    if work_mode is None:
        return "work_mode_unread"
    if work_mode == 0:
        return "grid_charge_in_selling_first"
    return None


def sale_refusal(tou_map: TouMap, work_mode: int, owner_table_on: bool) -> str | None:
    """Why a sale cannot run on this plant (`None` when it may): the three phase map (its per-slot sell flag is not
    known), a work mode other than Selling First (0: a zero-export mode never sells), and an owner's table that was
    off, since in Selling First every slot sells down to its target and only the owner's own slots say what the
    owner wants outside SpotNav's windows."""
    if not tou_map.sale:
        return "sale_unmapped_three_phase"
    if work_mode != 0:
        return "sale_needs_selling_first"
    if not owner_table_on:
        return "sale_needs_own_table"
    return None
