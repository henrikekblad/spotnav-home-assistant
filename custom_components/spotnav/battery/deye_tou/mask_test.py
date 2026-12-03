"""The hardware test's time-of-use steps (`tou_mask`, `tou_persist`): whether the inverter obeys the weekday mask
that SpotNav's dead-man rests on, and keeps what was written (see the package).

Run after the battery's own steps passed, on the hardware test's moment (the house drawing more than the sun gives,
so the battery discharges): SpotNav takes the table, writes one small grid charge slot over now (SoC target 100 %,
the grid charge current at the test's power under the HA-down cap) and then only changes the mask:

1. `excluded`: the mask on for every weekday but today's. The battery must **not** charge from the grid
   (`EXCLUDED_S`); if it does the inverter ignores the mask and the dead-man would never lapse: the step fails
   `not_obeyed:tou_mask_ignored`.
2. `included`: today's bit alone. The battery must charge within `ACT_S`; if not the slot itself is not obeyed
   (`not_obeyed:tou_slot_not_obeyed`) and nothing about the mask can be said.
3. `excluded_again`: today's bit off again while it charges, the dead-man's own case (a day without its bit). The
   charge must stop within `ACT_S`, else `not_obeyed:tou_mask_ignored`.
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
from .table import Table, with_mask_days
from .windows import Limits, Window, build

EXCLUDED_S: Final = 180.0
ACT_S: Final = 300.0
#: Readings are judged only this long after a write was taken (s).
SETTLE_S: Final = 30.0
PERSIST_S: Final = 300.0
#: A charge this large (kW) counts as the battery charging; under `STOP_KW` as not.
CHARGE_SEEN_KW: Final = 0.3
STOP_KW: Final = 0.2
#: Readings in a row a verdict needs.
IN_A_ROW: Final = 2
#: The highest SoC the test starts at (%): above it a charge may not show.
SOC_MAX_PCT: Final = 90.0
#: The test's slot (minutes before and after now).
SLOT_BEFORE_MIN: Final = 10
SLOT_AFTER_MIN: Final = 45
#: The whole test's length at most (s): for the hardware test's deadline (`hardware_test.TOU_EXTRA`).
TOTAL_S: Final = EXCLUDED_S + 2 * ACT_S + 3 * 60.0

MODE_MASK: Final = "tou_mask"
MODE_PERSIST: Final = "tou_persist"
MASK_IGNORED: Final = "aborted:not_obeyed:tou_mask_ignored"
SLOT_IGNORED: Final = "aborted:not_obeyed:tou_slot_not_obeyed"
TABLE_LOST: Final = "aborted:not_obeyed:tou_table_lost"


def other_days(today: date) -> tuple[date, ...]:
    return tuple(today + timedelta(days=offset) for offset in range(1, 7))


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

    def report(self) -> dict[str, Any]:
        return {"modes": {mode: {"outcome": outcome} for mode, outcome in self.outcomes.items()},
                "stage": self.stage, "log": list(self.log)}

    @property
    def current(self) -> str | None:
        if self.done:
            return None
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
        for other in (MODE_MASK, MODE_PERSIST):
            self.outcomes.setdefault(other, "aborted:stopped" if other != mode else outcome)
        await self._async_hand_back(now, "tou_test_failed")

    async def _async_hand_back(self, now: datetime, reason: str) -> None:
        self._to(now, "hand_back")
        handed = await self.owner.async_hand_back(now, self.tou_map, reason)
        self.log.append({"at": now.isoformat(), "stage": "handed_back" if handed else "restore_failed"})
        self.done = handed

    async def async_stop(self, now: datetime, reason: str) -> None:
        """Ended from outside (the deadline, a stop): open steps stay not shown, the table is handed back."""
        for mode in (MODE_MASK, MODE_PERSIST):
            self.outcomes.setdefault(mode, f"aborted:{reason}")
        await self._async_hand_back(now, reason)

    async def async_step(
        self, now: datetime, today: date, power_kw: float | None, soc_pct: float | None, charge_cap_kw: float | None,
    ) -> None:
        """One look: `today` by the inverter's clock, the battery's power (+ charging), its SoC and the HA-down cap
        now. Never raises: an I/O error ends the run with the table handed back."""
        if self.done:
            return
        try:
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
            wanted_kw = max(min(0.5 * self.test_kw, 1.0), CHARGE_SEEN_KW)
            self.seen = self.seen + 1 if power_kw is not None and power_kw >= wanted_kw else 0
            if self.seen >= IN_A_ROW:
                if await self._async_mask(now, today, other_days(today)):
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
            await self._async_hand_back(now, "tou_test_done")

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
        self.expected = replace(table, mask=with_mask_days(table.mask, other_days(today)))
        self.first_write = now
        await self.owner.async_apply(now, today, self.tou_map, reading, self.expected, test=True)
        self._to(now, "excluded")
