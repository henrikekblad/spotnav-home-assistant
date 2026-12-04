"""The Deye / Sunsynk / Sol-Ark registers the time-of-use path reads and writes, per family, and which plants it
refuses (see the package).

Holding registers, decimal. Read 2026-11-23 and 2026-12-03 from Deye's Modbus protocol (V118/V119, single phase) and
the `solarman` integration's Deye profiles (`deye_hybrid.yaml` for `SG0*LP1`, `deye_p3.yaml` for `SG0*LP3` and the
HV models) (`plans/research_integrations/deye_flash_2026-12-03.md`, section 1 and 5). Nothing here was read on a plant: the
first tester's hardware test is the check (`mask_test.py`), and every snapshot is checked for values a time-of-use
table can hold before anything is written (`table.plausible`), so a map that is wrong for a plant refuses instead of
writing over it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class TouMap:
    """One family's registers (decimal holding registers)."""

    family: str
    #: The weekday mask of the time-of-use table: bit 0 on, bit 1 Monday ... bit 7 Sunday; bits 8-15 are other
    #: settings (V116's "work mode 3") and are always written back as read.
    mask: int
    #: The six slots' start times (HHMM, 0-2359), powers (W), SoC targets (%) and charge sources (bit 0 grid,
    #: bit 1 generator, bits 2-4 a mode, bit 5 or 6 a sell flag on newer firmware: only bit 0 is ever changed).
    times: int
    powers: int
    socs: int
    sources: int
    #: Work mode (0 selling first, 1 zero export to load, 2 zero export to CT): read, never written.
    work_mode: int
    #: Max sell power (W): lowered to the export bound while SpotNav sells, handed back as found.
    max_sell: int
    #: Grid charge current (A): the grid charge's power bound, set by SpotNav while it owns the table.
    grid_current: int
    #: Grid charge switch (1 on): read, never written; a grid charge window needs it on.
    grid_switch: int
    #: The battery's own low SoC (%): the floor a slot's target is never set below.
    low_soc: int
    #: The inverter's clock: three words (year-2000 << 8 | month, day << 8 | hour, minute << 8 | second).
    clock: int
    #: The control board firmware's words, in the profile's order.
    firmware: tuple[int, ...]
    #: The one block read for everything above but the clock and the header (`low_soc` .. last source).
    settings_from: int
    settings_count: int
    #: Whether a sale is mapped on this family (only the single phase map: the three-phase "newer generation" has a
    #: per-slot sell flag whose need is not known).
    sale: bool
    #: The charge source's per-slot sell flag on newer firmware (unverified; whether a sale needs it is what the
    #: hardware test's sale step tells, `mask_test.MaskTest.sell_flag`).
    sell_bit: int = 0


#: Single phase LV hybrids (`SUN-*-SG0*LP1`): V119 registers 219-279 and 22-24.
LP1: Final = TouMap(
    family="1p_lv", mask=248, times=250, powers=256, socs=268, sources=274, work_mode=244, max_sell=245,
    grid_current=230, grid_switch=232, low_soc=219, clock=22, firmware=(13, 12, 11),
    settings_from=219, settings_count=61, sale=True, sell_bit=0x0040,
)
#: Three phase LV hybrids (`SUN-*-SG04LP3`, `SG05LP3` LV): `deye_p3.yaml` 0x75-0xB1 and 0x3E-0x40.
LP3: Final = TouMap(
    family="3p_lv", mask=146, times=148, powers=154, socs=166, sources=172, work_mode=142, max_sell=143,
    grid_current=128, grid_switch=130, low_soc=117, clock=62, firmware=(14, 15, 11),
    settings_from=117, settings_count=61, sale=False, sell_bit=0x0020,
)

#: Register 0, the device type (`solarman`'s "Device"), both maps; the high byte form is newer firmware's.
DEVICE_TYPE_REGISTER: Final = 0
#: The header read first: the device type, the firmware and both families' clocks (0-64).
HEADER_COUNT: Final = 65
_FAMILY_BY_TYPE: Final = {0x0003: LP1, 0x0300: LP1, 0x0005: LP3, 0x0500: LP3}
#: Device types with a time-of-use table whose map is not settled: HV three phase (10 W and 0.1 V units on some
#: firmware, firmware 1098 and later changes scales again) and the HV inverters without a battery map read.
_REFUSED_TYPES: Final = {
    0x0006: "hv_three_phase", 0x0007: "hv_three_phase", 0x0600: "hv_three_phase", 0x0008: "hv_three_phase",
    0x0601: "hv_three_phase", 0x0002: "no_battery", 0x0200: "no_battery", 0x0004: "no_battery",
    0x0400: "no_battery", 0x0103: "off_grid", 0x0104: "ess_unmapped",
}
#: Slots in the table.
SLOTS: Final = 6
#: The table's time resolution (minutes): the inverter keeps 0-287 inside.
STEP_MIN: Final = 5
#: The highest LV battery voltage counted when a power becomes a grid charge current (V): a 16-cell LFP pack at its
#: charge voltage. A current sized at it never gives more power at a lower voltage.
LV_MAX_V: Final = 58.4
#: The grid charge current's range on each family (A): the profiles' own (1p 0-240, 3p LV 0-350).
CURRENT_MAX_A: Final = {"1p_lv": 240, "3p_lv": 350}


def family_for(device_type: int | None) -> tuple[TouMap | None, str | None]:
    """The map for a device type read from register 0, or the named reason it is refused."""
    if device_type is None:
        return None, "device_type_unread"
    found = _FAMILY_BY_TYPE.get(device_type)
    if found is not None:
        return found, None
    return None, _REFUSED_TYPES.get(device_type, f"device_type_unknown:{device_type:#06x}")


def firmware_text(words: dict[int, int], tou_map: TouMap) -> str | None:
    """The control board firmware as its words in hex (`xxxx-xxxx-xxxx`), the key a hardware test's pass is kept
    under (a firmware update tests again); `None` while a word is unread."""
    out = []
    for register in tou_map.firmware:
        value = words.get(register)
        if value is None:
            return None
        out.append(f"{value:04x}")
    return "-".join(out)
