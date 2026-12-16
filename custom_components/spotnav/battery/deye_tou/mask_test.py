"""The hardware test's time-of-use steps (`tou_mask`, `tou_persist`): whether the inverter obeys the weekday mask
that SpotNav's dead-man rests on, and keeps what was written (see the package).

Run after the battery's own steps passed, on the hardware test's moment (the house drawing more than the sun gives,
so the battery discharges): SpotNav takes the table, writes one small grid charge slot over now (SoC target 100 %,
the grid charge current at the test's power under the HA-down cap) and then only changes the mask:

1. `excluded`: the mask on with yesterday's bit alone (`excluded_days`), as control's own mask reads once it
   lapsed (its days are past). The battery must **not** charge from the grid (`EXCLUDED_S`); if it does the inverter
   ignores the mask and the dead-man would never lapse: the step fails `not_obeyed:tou_mask_ignored`. One bit, never
   the week's other six: the mask repeats every week, so a test table left by a hand-back that failed runs on one
   weekday at most, not six.
2. `included`: today's bit alone. The battery must charge within `ACT_S`, and never far over the test's power
   (`not_obeyed:tou_charge_over`: the grid charge current ignored, which bounds every charge with Home Assistant
   down); if it does not charge the slot itself is not obeyed (`not_obeyed:tou_slot_not_obeyed`) and nothing about
   the mask can be said.
3. `excluded_again`: yesterday's bit alone again while it charges, the dead-man's own case (a day without its bit).
   The charge must stop within `ACT_S`, else `not_obeyed:tou_mask_ignored`.
4. `tou_persist`: the table read again before each change of the mask and at least `PERSIST_S` after the first
   write must read as written (`not_obeyed:tou_table_lost`). Whether it survives a power cycle is asked of the tester (the mail), never tried.

Then the snapshot is handed back and read back. Any failure hands back at once. A reading missing or a battery too
full is `not_judgeable:*`, never a pass."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Final

from ..plan_model import ACTION_GRID_CHARGE
from .owner import TouIOError, TouOwner, TouWriteNotTaken
from .registers import TouMap
from .table import GRID_BIT, MASK_ON, Table, with_mask_days
from .windows import Limits, Window, build

EXCLUDED_S: Final = 180.0
ACT_S: Final = 300.0
#: Readings are judged only this long after a write was taken (s).
SETTLE_S: Final = 30.0
PERSIST_S: Final = 300.0
#: A charge this large (kW) counts as the battery charging; under `STOP_KW` as not.
CHARGE_SEEN_KW: Final = 0.3
STOP_KW: Final = 0.2
#: A charge over the test's power by more than this (kW, or a quarter of it) ignores the grid charge current.
CHARGE_OVER_KW: Final = 0.5
#: Readings in a row a verdict needs.
IN_A_ROW: Final = 2
#: The highest SoC the test starts at (%): above it a charge may not show.
SOC_MAX_PCT: Final = 90.0
#: The test's slot (minutes before and after now).
SLOT_BEFORE_MIN: Final = 10
SLOT_AFTER_MIN: Final = 45
#: The sale step's power (kW) at most, and the least it runs at (under the export side's fuse rule).
SALE_KW: Final = 1.0
SALE_MIN_KW: Final = 0.5
#: SoC points above the floor the sale step needs, and the points its slot's target is set under the SoC now.
SALE_SOC_ROOM_PCT: Final = 10.0
#: A sale is seen once the battery discharges this share of the sale's power more than it did covering the house;
#: it is over the power asked for beyond `SALE_OVER_KW` (or a quarter of it) more; stopped within `STOP_KW` of that.
SALE_SEEN_SHARE: Final = 0.5
SALE_OVER_KW: Final = 0.5
#: The whole test's length at most (s): for the hardware test's deadline: the mask steps, and the sale's two tries and
#: its stop.
TOTAL_S: Final = EXCLUDED_S + 2 * ACT_S + 3 * 60.0 + 3 * ACT_S

MODE_MASK: Final = "tou_mask"
MODE_PERSIST: Final = "tou_persist"
#: The sale step: the hardware test's generic `sale` mode (`gate.MODE_SALE`), run here on the time-of-use table.
MODE_SALE: Final = "sale"
SALE_IGNORED: Final = "aborted:not_obeyed:tou_sale_not_obeyed"
SALE_OVER: Final = "aborted:not_obeyed:tou_sale_over"
SALE_NOT_STOPPED: Final = "aborted:not_obeyed:tou_sale_not_stopped"
MASK_IGNORED: Final = "aborted:not_obeyed:tou_mask_ignored"
SLOT_IGNORED: Final = "aborted:not_obeyed:tou_slot_not_obeyed"
CHARGE_OVER: Final = "aborted:not_obeyed:tou_charge_over"
TABLE_LOST: Final = "aborted:not_obeyed:tou_table_lost"


def excluded_days(today: date) -> tuple[date, ...]:
    """The days a mask without today's bit is on for in the test: yesterday alone (see the module)."""
    return (today - timedelta(days=1),)


@dataclass(slots=True)
class MaskTest:
    """One run of the steps (see the module), stepped once per look by the shell (`async_step`)."""

    owner: TouOwner
    tou_map: TouMap
    test_kw: float
    floor_pct: float
    started: datetime
    stage: str = "start"
    since: datetime | None = None
    seen: int = 0
    first_write: datetime | None = None
    expected: Table | None = None
    outcomes: dict[str, str] = field(default_factory=dict)
    log: list[dict[str, Any]] = field(default_factory=list)
    done: bool = False
    #: Why the sale step does not apply on this plant (`deye_tou.sale_refusal`), from the snapshot; `None`: it runs.
    sale_refused: str | None = None
    #: The battery's power covering the house just before the sale (kW, + charging), and the sale's power.
    baseline_kw: float | None = None
    sale_kw: float = 0.0
    #: The test's grid charge (kW), set when its slot is written.
    charge_kw: float = 0.0
    #: Readings in a row over the test's charge (`CHARGE_OVER_KW`).
    over: int = 0
    #: Whether the slot carried the sell flag (`TouMap.sell_bit`) in the try now; and what the step found: `needed`
    #: (only the try with it sold), `not_needed`, or `None` (not told).
    with_flag: bool = False
    sell_flag: str | None = None

    def report(self) -> dict[str, Any]:
        return {"modes": {mode: {"outcome": outcome} for mode, outcome in self.outcomes.items()},
                "stage": self.stage, "log": list(self.log), "sell_flag": self.sell_flag}

    @property
    def current(self) -> str | None:
        if self.done:
            return None
        if self.stage.startswith("sale"):
            return MODE_SALE
        return MODE_PERSIST if self.stage in ("persist", "hand_back") else MODE_MASK

    def _to(self, now: datetime, stage: str) -> None:
        self.log.append({"at": now.isoformat(), "stage": stage})
        self.stage, self.since, self.seen = stage, now, 0

    async def _async_mask(self, now: datetime, day: date, days: tuple[date, ...]) -> bool:
        """The mask changed to `days`, only on a table that still reads as written (`False`, the persist step failed,
        when it does not: a word lost is never written again unseen)."""
        reading = await self.owner.async_read(self.tou_map)
        assert self.expected is not None
        if reading.table != self.expected:
            await self.async_fail(now, TABLE_LOST, MODE_PERSIST)
            return False
        wanted = replace(self.expected, mask=with_mask_days(self.expected.mask, days))
        await self.owner.async_apply(now, day, self.tou_map, reading, wanted, test=True)
        self.expected = wanted
        return True

    async def async_fail(self, now: datetime, outcome: str, mode: str = MODE_MASK) -> None:
        self.outcomes.setdefault(mode, outcome)
        for other in (MODE_MASK, MODE_PERSIST, MODE_SALE):
            self.outcomes.setdefault(other, "aborted:stopped" if other != mode else outcome)
        await self._async_hand_back(now, "tou_test_failed")

    async def _async_hand_back(self, now: datetime, reason: str) -> None:
        self._to(now, "hand_back")
        handed = await self.owner.async_hand_back(now, self.tou_map, reason)
        self.log.append({"at": now.isoformat(), "stage": "handed_back" if handed else "restore_failed"})
        self.done = handed

    async def async_stop(self, now: datetime, reason: str) -> None:
        """Ended from outside (the deadline, a stop): open steps stay not shown, the table is handed back."""
        for mode in (MODE_MASK, MODE_PERSIST, MODE_SALE):
            self.outcomes.setdefault(mode, f"aborted:{reason}")
        await self._async_hand_back(now, reason)

    async def async_step(
        self, now: datetime, today: date, power_kw: float | None, soc_pct: float | None, charge_cap_kw: float | None,
        sale_cap_kw: float | None = None,
    ) -> None:
        """One look: `today` by the inverter's clock, the battery's power (+ charging), its SoC, the HA-down cap and
        the sale's bound now (the export side's fuse rule and the battery's rating; `None`: no sale). Never raises: an
        I/O error ends the run with the table handed back."""
        if self.done:
            return
        try:
            if self.stage.startswith("sale"):
                await self._async_sale_step(now, today, power_kw, soc_pct, sale_cap_kw)
                return
            await self._async_step(now, today, power_kw, soc_pct, charge_cap_kw)
        except (TouIOError, TouWriteNotTaken) as err:
            self.log.append({"at": now.isoformat(), "stage": "error", "error": str(err)})
            if self.stage == "hand_back":
                await self._async_hand_back(now, "tou_test_error")
            else:
                await self.async_fail(now, "aborted:write_not_taken")

    async def _async_step(
        self, now: datetime, today: date, power_kw: float | None, soc_pct: float | None, charge_cap_kw: float | None,
    ) -> None:
        if self.stage == "hand_back":
            await self._async_hand_back(now, "tou_test_done")
            return
        if self.stage == "start":
            await self._async_start(now, today, soc_pct, charge_cap_kw)
            return
        assert self.since is not None
        elapsed = (now - self.since).total_seconds()
        if self.stage != "persist" and elapsed < SETTLE_S:
            return
        if self.stage != "persist" and (power_kw is None or soc_pct is None):
            if elapsed > ACT_S:
                await self.async_fail(now, "not_judgeable:no_reading")
            return
        charging = power_kw is not None and power_kw >= CHARGE_SEEN_KW
        if self.stage == "excluded":
            self.seen = self.seen + 1 if charging else 0
            if self.seen >= IN_A_ROW:
                await self.async_fail(now, MASK_IGNORED)
            elif elapsed >= EXCLUDED_S and await self._async_mask(now, today, (today,)):
                self._to(now, "included")
        elif self.stage == "included":
            assert power_kw is not None  # judged above: no reading is never a verdict here
            charge_kw = self.charge_kw or self.test_kw
            self.over = self.over + 1 if power_kw > charge_kw + max(CHARGE_OVER_KW, 0.25 * charge_kw) else 0
            if self.over >= IN_A_ROW:
                await self.async_fail(now, CHARGE_OVER)
                return
            wanted_kw = max(min(0.5 * charge_kw, 1.0), CHARGE_SEEN_KW)
            self.seen = self.seen + 1 if power_kw >= wanted_kw else 0
            if self.seen >= IN_A_ROW:
                if await self._async_mask(now, today, excluded_days(today)):
                    self._to(now, "excluded_again")
            elif elapsed >= ACT_S:
                await self.async_fail(now, SLOT_IGNORED)
        elif self.stage == "excluded_again":
            self.seen = self.seen + 1 if power_kw is not None and power_kw < STOP_KW else 0
            if self.seen >= IN_A_ROW:
                self.outcomes[MODE_MASK] = "obeyed"
                self._to(now, "persist")
            elif elapsed >= ACT_S:
                await self.async_fail(now, MASK_IGNORED)
        elif self.stage == "persist":
            assert self.first_write is not None
            if (now - self.first_write).total_seconds() < PERSIST_S:
                return
            reading = await self.owner.async_read(self.tou_map)
            if reading.table != self.expected:
                await self.async_fail(now, TABLE_LOST, MODE_PERSIST)
                return
            self.outcomes[MODE_PERSIST] = "obeyed"
            self.baseline_kw = power_kw
            self._to(now, "sale_start")

    async def _async_start(
        self, now: datetime, today: date, soc_pct: float | None, charge_cap_kw: float | None
    ) -> None:
        if soc_pct is None or soc_pct > SOC_MAX_PCT:
            self.outcomes = {MODE_MASK: "not_judgeable:soc_high", MODE_PERSIST: "not_judgeable:soc_high"}
            self.done = True
            return
        kw = min(self.test_kw, charge_cap_kw if charge_cap_kw is not None else 0.0)
        local = now.astimezone(self.started.tzinfo)
        minute = local.hour * 60 + local.minute
        if kw < 0.5 or minute < SLOT_BEFORE_MIN or minute + SLOT_AFTER_MIN >= 1440:
            why = "not_judgeable:grid_charge_cap" if kw < 0.5 else "not_judgeable:near_midnight"
            self.outcomes = {MODE_MASK: why, MODE_PERSIST: why}
            self.done = True
            return
        plant = await self.owner.async_plant()
        reading = await self.owner.async_read(self.tou_map)
        why = await self.owner.async_take(now, self.tou_map, reading, plant.firmware)
        if why is not None:
            self.outcomes = {MODE_MASK: f"aborted:{why}", MODE_PERSIST: f"aborted:{why}"}
            self.done = True
            return
        assert self.owner.snapshot is not None
        start = (minute - SLOT_BEFORE_MIN) // 5 * 5
        window = Window(ACTION_GRID_CHARGE, start, start + SLOT_BEFORE_MIN + SLOT_AFTER_MIN, 100.0, kw, kw)
        table = build(
            self.owner.snapshot, self.tou_map, [window],
            Limits(charge_cap_kw=kw, sale_cap_kw=0.0, export_bound_w=0, floor_pct=self.floor_pct), local,
        )
        self.expected = replace(table, mask=with_mask_days(table.mask, excluded_days(today)))
        self.charge_kw = kw
        self.first_write = now
        await self.owner.async_apply(now, today, self.tou_map, reading, self.expected, test=True)
        self._to(now, "excluded")

    # ---- the sale step

    def _test_slot(self) -> int:
        """The index of the slot written over now in the mask steps (the one with the grid bit)."""
        assert self.expected is not None
        return next(index for index, source in enumerate(self.expected.sources) if source & GRID_BIT)

    async def _async_sale_write(self, now: datetime, today: date, soc_pct: float) -> bool:
        """The test's slot as a sale (no grid bit, its target under the SoC now, the sale's power, the sell flag in
        the try with it) under today's mask; `False` when the table no longer reads as written."""
        reading = await self.owner.async_read(self.tou_map)
        assert self.expected is not None
        if reading.table != self.expected:
            await self.async_fail(now, TABLE_LOST, MODE_PERSIST)
            return False
        index = self._test_slot() if self.stage == "sale_start" else self._sale_slot
        source = self.expected.sources[index] & ~GRID_BIT & 0xFFFF
        sell_bit = self.tou_map.sell_bit
        source = (source | sell_bit) if self.with_flag else (source & ~sell_bit & 0xFFFF)
        target = max(int(self.floor_pct), int(soc_pct - SALE_SOC_ROOM_PCT))
        wanted = replace(
            self.expected,
            sources=tuple(source if i == index else s for i, s in enumerate(self.expected.sources)),
            socs=tuple(target if i == index else s for i, s in enumerate(self.expected.socs)),
            powers=tuple(int(self.sale_kw * 1000) if i == index else p for i, p in enumerate(self.expected.powers)),
            mask=with_mask_days(self.expected.mask, (today,)),
        )
        await self.owner.async_apply(now, today, self.tou_map, reading, wanted, test=True)
        self.expected = wanted
        self._sale_slot = index
        return True

    async def _async_sale_step(
        self, now: datetime, today: date, power_kw: float | None, soc_pct: float | None, sale_cap_kw: float | None,
    ) -> None:
        """The sale step (`MODE_SALE`): one small sale slot over now, under today's mask. The battery must discharge
        about the sale's power more than it did covering the house (`SALE_SEEN_SHARE`), never far more (`SALE_OVER_KW`),
        and stop when today's bit is taken off again. Tried without the sell flag first, then with it: which try sold
        says whether the flag is needed on this firmware (`sell_flag`)."""
        if self.stage == "sale_start":
            why = self._sale_refusal(soc_pct, sale_cap_kw)
            if why is not None:
                self.outcomes[MODE_SALE] = why
                await self._async_hand_back(now, "tou_test_done")
                return
            assert soc_pct is not None and sale_cap_kw is not None
            self.sale_kw = min(SALE_KW, sale_cap_kw)
            if await self._async_sale_write(now, today, soc_pct):
                self._to(now, "sale")
            return
        assert self.since is not None
        elapsed = (now - self.since).total_seconds()
        if elapsed < SETTLE_S:
            return
        base = self.baseline_kw if self.baseline_kw is not None else 0.0
        if power_kw is None:
            if elapsed > ACT_S:
                await self.async_fail(now, "not_judgeable:no_reading", MODE_SALE)
            return
        extra = base - power_kw  # the discharge beyond the house's cover
        if self.stage == "sale":
            if extra > self.sale_kw + max(SALE_OVER_KW, 0.25 * self.sale_kw):
                self.seen += 1
                if self.seen >= IN_A_ROW:
                    await self.async_fail(now, SALE_OVER, MODE_SALE)
                return
            self.seen = self.seen + 1 if extra >= SALE_SEEN_SHARE * self.sale_kw else 0
            if self.seen >= IN_A_ROW:
                self.sell_flag = "needed" if self.with_flag else "not_needed"
                if await self._async_mask(now, today, excluded_days(today)):
                    self._to(now, "sale_stop")
            elif elapsed >= ACT_S:
                if self.with_flag or not self.tou_map.sell_bit:
                    await self.async_fail(now, SALE_IGNORED, MODE_SALE)
                    return
                # A second try with the slot's sell flag set: newer firmware may sell only so.
                self.with_flag = True
                if soc_pct is not None and await self._async_sale_write(now, today, soc_pct):
                    self._to(now, "sale")
        elif self.stage == "sale_stop":
            self.seen = self.seen + 1 if extra < STOP_KW else 0
            if self.seen >= IN_A_ROW:
                self.outcomes[MODE_SALE] = "obeyed"
                await self._async_hand_back(now, "tou_test_done")
            elif elapsed >= ACT_S:
                await self.async_fail(now, SALE_NOT_STOPPED, MODE_SALE)

    _sale_slot: int = 0

    def _sale_refusal(self, soc_pct: float | None, sale_cap_kw: float | None) -> str | None:
        """Why the sale step is not run (`not_applicable:*`: a plant whose sale is refused, as control refuses it;
        `not_judgeable:*`: no room now), `None` when it runs."""
        from . import sale_refusal  # noqa: PLC0415 - the package's rule, imported late (the package imports this)

        snapshot = self.owner.snapshot
        mode = self.owner.found_work_mode
        refused = self.sale_refused or (
            None if snapshot is None or mode is None else sale_refusal(self.tou_map, mode, bool(snapshot.mask & MASK_ON))
        )
        if refused is not None:
            return f"not_applicable:{refused}"
        if sale_cap_kw is None or sale_cap_kw < SALE_MIN_KW:
            return "not_judgeable:export_cap"
        if soc_pct is None or soc_pct < self.floor_pct + 2 * SALE_SOC_ROOM_PCT:
            return "not_judgeable:soc_low"
        return None
