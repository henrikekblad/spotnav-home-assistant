"""SpotNav owning a Deye's time-of-use table: the snapshot, the writes by block with their read-backs, the day's
write budget, the second writer and the hand-back (see the package). No Home Assistant here: the plant is a
`Transport` (`transport.py` is `solarman`'s services), so every path is tested against a fake inverter."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any, Final, Literal, Protocol

from .registers import HEADER_COUNT, TouMap, family_for, firmware_text
from .table import Reading, Table, Write, apply, block_start, block_words, diff, plausible, read_table, registers

_LOGGER = logging.getLogger(__name__)

#: Registers written a day outside hand-backs and brakes (both counted, never refused): a whole table is 24, a
#: typical change about 10, the mask's renewal 1. Reaching it hands the table back and nothing is taken again that
#: day. At 64 a day a part rated for 100 000 cycles per cell lasts more than four years even if every write were to
#: one cell; a typical day is about 20 (`plans/deye_tou_build.md`).
DAY_REGISTERS: Final = 64
#: Plans written a day that change slots (the first take included); one more hands the table back.
DAY_PLANS: Final = 4
#: The wait between two writes and before a read-back (s): writes close together are lost on some loggers.
WRITE_GAP_S: Final = 5.0
#: A write that does not read back is sent once more, then given up (the table handed back).
WRITE_TRIES: Final = 2
#: The days kept in the register tally (diagnostics: the 7-day average).
TALLY_DAYS: Final = 7
EVENTS_MAX: Final = 40

#: The blocks written back when another writer changed the table, each only where every word of it is still
#: SpotNav's (`TouOwner.async_hand_back_untouched`): what makes the table charge from the grid, sell, or run on
#: SpotNav's weekdays. The times, SoC targets and powers stay as the other writer left them.
UNTOUCHED_BLOCKS: Final = ("sources", "grid_current", "max_sell", "mask")

Phase = Literal["idle", "owning", "external", "restore_failed"]


class TouIOError(Exception):
    """A read or write the transport could not make."""


class TouWriteNotTaken(Exception):
    """A write that did not read back after `WRITE_TRIES`."""


class Transport(Protocol):
    async def read(self, address: int, count: int) -> dict[int, int]:
        """Holding registers `address`.. as `{register: word}`; raises `TouIOError`."""
        ...

    async def write(self, address: int, values: tuple[int, ...]) -> None:
        """One FC16 write; raises `TouIOError`."""
        ...


@dataclass(slots=True)
class Budget:
    """The day's register writes (by the inverter's date)."""

    day: str = ""
    registers: int = 0
    plans: int = 0
    #: `{day: registers}` of the last `TALLY_DAYS`, hand-backs and brakes included.
    tally: dict[str, int] = field(default_factory=dict)

    def roll(self, day: date) -> None:
        text = day.isoformat()
        if text != self.day:
            self.day, self.registers, self.plans = text, 0, 0
        for old in sorted(self.tally)[:-TALLY_DAYS]:
            self.tally.pop(old, None)

    def count(self, day: date, count: int, *, budgeted: bool) -> None:
        self.roll(day)
        if budgeted:
            self.registers += count
        self.tally[self.day] = self.tally.get(self.day, 0) + count

    def average(self) -> float:
        return sum(self.tally.values()) / max(len(self.tally), 1)

    def as_dict(self) -> dict[str, Any]:
        return {"day": self.day, "registers": self.registers, "plans": self.plans, "tally": dict(self.tally)}

    @classmethod
    def from_dict(cls, data: Any) -> Budget:
        if not isinstance(data, Mapping):
            return cls()
        tally = data.get("tally")
        return cls(
            day=str(data.get("day") or ""), registers=_int(data.get("registers")), plans=_int(data.get("plans")),
            tally={str(k): _int(v) for k, v in tally.items()} if isinstance(tally, Mapping) else {},
        )


def _int(value: Any) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True, slots=True)
class Plant:
    """What the header read says of the plant: its map (or why there is none) and its firmware."""

    tou_map: TouMap | None
    refused: str | None
    firmware: str | None
    header: Mapping[int, int]


class TouOwner:
    """The table's owner for one plant. Its state is stored by the shell (`as_dict`) **before** the first write of a
    take (`save`), so a restart in the middle hands back what was found."""

    def __init__(
        self, transport: Transport, *, save: Callable[[], Awaitable[None]] | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self.transport = transport
        self._save = save
        self._sleep = sleep
        self.phase: Phase = "idle"
        self.family: str | None = None
        self.firmware: str | None = None
        #: The owner's table as found before the first write, and the work mode then (never written).
        self.snapshot: Table | None = None
        self.found_work_mode: int | None = None
        #: What SpotNav last wrote and read back, write by write (a sequence cut short leaves what did read back):
        #: any other reading while it owns is another writer's.
        self.written: Table | None = None
        #: The table the sequence of writes under way aims at (a plan or a hand-back), stored before its first write
        #: and cleared once it all read back: a sequence cut short (a write not taken, an error, a restart) may have
        #: left any of its words, so a reading whose every word is SpotNav's own (`ours`) is still SpotNav's to hand
        #: back, never taken for another writer's.
        self.pending: Table | None = None
        self.budget = Budget()
        self.reason: str | None = None
        self.events: list[dict[str, Any]] = []
        self.last_read: Reading | None = None
        #: The blocks the last hand-back to another writer wrote back (`async_hand_back_untouched`).
        self.untouched: list[str] = []
        #: Why the last hand-back failed: `io` (a read or write that did not reach the inverter, no flash written),
        #: `not_taken` (a write that did not read back), `write_budget` (a retry over the day's budget); `None`
        #: before one failed (or after a restart).
        self.failure: str | None = None

    # ---- state

    def as_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase, "family": self.family, "firmware": self.firmware,
            "snapshot": None if self.snapshot is None else self.snapshot.as_dict(),
            "found_work_mode": self.found_work_mode,
            "written": None if self.written is None else self.written.as_dict(),
            "pending": None if self.pending is None else self.pending.as_dict(),
            "budget": self.budget.as_dict(), "reason": self.reason, "events": list(self.events),
        }

    def load(self, data: Any) -> None:
        """From the store (untrusted): a phase that needs a snapshot without one is idle."""
        if not isinstance(data, Mapping):
            return
        phase = data.get("phase")
        self.snapshot = Table.from_dict(data.get("snapshot"))
        self.written = Table.from_dict(data.get("written"))
        self.pending = Table.from_dict(data.get("pending"))
        self.phase = phase if phase in ("owning", "external", "restore_failed") and self.snapshot else "idle"
        self.family = data.get("family") if isinstance(data.get("family"), str) else None
        self.firmware = data.get("firmware") if isinstance(data.get("firmware"), str) else None
        mode = data.get("found_work_mode")
        self.found_work_mode = mode if isinstance(mode, int) else None
        self.budget = Budget.from_dict(data.get("budget"))
        self.reason = data.get("reason") if isinstance(data.get("reason"), str) else None
        events = data.get("events")
        self.events = [dict(event) for event in events if isinstance(event, Mapping)][-EVENTS_MAX:] if isinstance(
            events, list) else []

    def holds(self) -> bool:
        """Whether a snapshot is still to be handed back."""
        return self.phase in ("owning", "restore_failed")

    def _event(self, now: datetime, kind: str, **extra: Any) -> None:
        self.events.append({"at": now.isoformat(), "kind": kind, **extra})
        del self.events[:-EVENTS_MAX]
        _LOGGER.debug("Deye time of use: %s %s", kind, extra)

    # ---- reads

    async def async_plant(self) -> Plant:
        """The header (device type, firmware, clocks): the map, or why there is none."""
        header = await self.transport.read(0, HEADER_COUNT)
        tou_map, refused = family_for(header.get(0))
        firmware = None if tou_map is None else firmware_text(header, tou_map)
        return Plant(tou_map, refused, firmware, header)

    async def async_read(self, tou_map: TouMap) -> Reading:
        words = await self.transport.read(tou_map.settings_from, tou_map.settings_count)
        reading = read_table(words, tou_map)
        if reading is None:
            raise TouIOError("settings block incomplete")
        self.last_read = reading
        return reading

    def ours(self, table: Table, *, handing_back: bool = False) -> bool:
        """Whether every word of `table` is one SpotNav left there: as last read back (`written`), or as the
        sequence under way or cut short wanted it (`pending`), and in a hand-back also as found (`snapshot`). A
        sequence cut short leaves a mix of these, never another writer's word. `True` while nothing written is known
        (a store from before `written` was kept)."""
        if self.written is None:
            return True
        known = [item for item in (self.written, self.pending, self.snapshot if handing_back else None) if item]
        return all(word in column for word, column in zip(_words(table), zip(*(_words(item) for item in known))))

    def foreign(self, reading: Reading) -> str | None:
        """Why a reading while SpotNav owns the table is another writer's: a word that is none of SpotNav's (`ours`),
        or the work mode (never written) changed. `None` when it is SpotNav's own."""
        if self.phase != "owning" or self.written is None:
            return None
        if not self.ours(reading.table):
            return "table_changed"
        if self.found_work_mode is not None and reading.work_mode != self.found_work_mode:
            return "work_mode_changed"
        return None

    # ---- writes

    async def _async_write(self, tou_map: TouMap, current: Table, write: Write, day: date, *, budgeted: bool) -> Table:
        """One write, its gap and its read-back (sent once more if it does not show); the table it reads as."""
        want = apply(current, tou_map, write)
        for _attempt in range(WRITE_TRIES):
            await self.transport.write(write.address, write.values)
            self.budget.count(day, len(write.values), budgeted=budgeted)
            await self._sleep(WRITE_GAP_S)
            words = await self.transport.read(write.address, len(write.values))
            if all(words.get(write.address + i) == value for i, value in enumerate(write.values)):
                return want
        raise TouWriteNotTaken(f"{write.block}@{write.address}")

    async def _async_writes(
        self, tou_map: TouMap, current: Table, writes: list[Write], day: date, *, budgeted: bool, target: Table
    ) -> Table:
        """The writes in order, `written` moved on with each one that reads back. `target` (`pending`) is stored
        before the first: were the sequence cut short here or by a restart, what it may have left is known. A write
        not taken raises with `written` and `pending` kept for the hand-back."""
        if not writes:
            return current
        self.pending = target
        if self._save is not None:
            await self._save()
        table = current
        for write in writes:
            table = await self._async_write(tou_map, table, write, day, budgeted=budgeted)
            self.written = table
        self.pending = None
        return table

    def refusal(self, writes: list[Write], day: date, *, plan: bool) -> str | None:
        """Why these writes would pass the day's budget (`DAY_REGISTERS`, `DAY_PLANS`); `None` when they fit."""
        self.budget.roll(day)
        if self.budget.registers + registers(writes) > DAY_REGISTERS:
            return "write_budget"
        if plan and self.budget.plans >= DAY_PLANS:
            return "plans_a_day"
        return None

    async def async_take(self, now: datetime, tou_map: TouMap, reading: Reading, firmware: str | None) -> str | None:
        """Take the table over: the reading becomes the snapshot, stored before anything is written. Answers why
        it cannot (`map_mismatch:*`), `None` once owned (nothing written yet)."""
        if self.holds():
            return None
        why = plausible(reading)
        if why is not None:
            return why
        self.phase, self.family, self.firmware = "owning", tou_map.family, firmware
        self.snapshot, self.written, self.found_work_mode = reading.table, reading.table, reading.work_mode
        self.reason = None
        self._event(now, "taken", family=tou_map.family, firmware=firmware)
        if self._save is not None:
            await self._save()
        return None

    async def async_apply(
        self, now: datetime, day: date, tou_map: TouMap, reading: Reading, wanted: Table, *, test: bool = False,
        plan: bool | None = None,
    ) -> str | None:
        """Write what differs from the table as read (`table.diff`), within the day's budget, each write read back.
        A change of slots counts as a plan (`plan`: the caller's own word, a window that only ended is none); a
        change of the mask or the grid charge current alone is not. A brake
        (only the grid charge current, lowered) is never refused. A test (`test`) is counted, never refused.
        Answers why nothing was written (`write_budget`, `plans_a_day`; the caller then hands back), `None` when the
        table reads as wanted."""
        writes = diff(tou_map, reading.table, wanted)
        if not writes:
            return None
        brake = all(write.block == "grid_current" for write in writes) and wanted.grid_current < reading.table.grid_current
        if plan is None:
            plan = any(write.block in ("times", "socs", "sources", "powers") for write in writes)
        why = None if (brake or test) else self.refusal(writes, day, plan=plan)
        if why is not None:
            return why
        if plan:
            self.budget.plans += 1
        self.written = reading.table if self.ours(reading.table) else self.written
        try:
            # Cut short, part of it may stand: `written` holds what read back and `pending` what was wanted, so the
            # hand-back the caller makes now still knows every word as SpotNav's (`ours`).
            await self._async_writes(tou_map, reading.table, writes, day, budgeted=not brake, target=wanted)
        finally:
            self._event(now, "brake" if brake else "written", registers=registers(writes),
                        blocks=[write.block for write in writes])
        return None

    async def async_hand_back(self, now: datetime, tou_map: TouMap, reason: str, *, retry: bool = False) -> bool:
        """Write the snapshot back over what SpotNav wrote (never over another writer: `external` writes nothing),
        read back; `True` once nothing is held. Counted, never refused, except a `retry` of one that did not read
        back: that one is inside the day's budget (`DAY_REGISTERS`), and over it nothing is written. A hand-back
        that fails stays held (`restore_failed`, why in `failure`) and is tried again by the shell."""
        if self.phase == "external":
            return True
        if not self.holds() or self.snapshot is None:
            self.phase = "idle"
            return True
        try:
            reading = await self.async_read(tou_map)
            day = now.date()
            if not self.ours(reading.table, handing_back=True):
                # Someone else changed it meanwhile: theirs now, nothing written back over their words; the blocks
                # they left wholly SpotNav's are written back.
                self.give_up(now, "table_changed")
                try:
                    await self.async_hand_back_untouched(now, tou_map, reading)
                except (TouIOError, TouWriteNotTaken) as err:
                    self._event(now, "untouched_not_handed_back", error=str(err))
                return True
            # What reads now is SpotNav's own, word by word: the hand-back moves on from it.
            self.written = reading.table
            writes = diff(tou_map, reading.table, self.snapshot)
            if retry and self.refusal(writes, day, plan=False) is not None:
                self.phase, self.reason, self.failure = "restore_failed", reason, "write_budget"
                self._event(now, "restore_failed", reason=reason, error="write_budget")
                return False
            await self._async_writes(tou_map, reading.table, writes, day, budgeted=retry, target=self.snapshot)
        except (TouIOError, TouWriteNotTaken) as err:
            self.phase = "restore_failed"
            self.reason = reason
            self.failure = "io" if isinstance(err, TouIOError) else "not_taken"
            self._event(now, "restore_failed", reason=reason, error=str(err))
            return False
        self.failure = None
        self._event(now, "handed_back", reason=reason, registers=registers(writes))
        self.phase, self.snapshot, self.written, self.pending, self.reason = "idle", None, None, None, reason
        return True

    async def async_hand_back_untouched(self, now: datetime, tou_map: TouMap, reading: Reading) -> list[str]:
        """A table another writer changed (`external`): each of `UNTOUCHED_BLOCKS` whose every word still reads as
        SpotNav's (as written, as wanted by a sequence cut short, or as found) is written back to the snapshot, so
        SpotNav's grid charge, sale and weekday mask do not recur every week; a block the other writer touched is
        left as it is. `written` and `pending` are kept as they were (the other writer's words never become
        SpotNav's). Counted, never refused. Answers the blocks written back; raises `TouIOError` or
        `TouWriteNotTaken`."""
        self.untouched = []
        snapshot = self.snapshot
        if snapshot is None:
            return []
        known = [item for item in (self.written, self.pending, snapshot) if item is not None]
        wanted = reading.table
        blocks: list[str] = []
        for name in UNTOUCHED_BLOCKS:
            have = block_words(reading.table, name)
            if have == block_words(snapshot, name):
                continue
            columns = zip(*(block_words(item, name) for item in known))
            if all(word in column for word, column in zip(have, columns)):
                wanted = replace(wanted, **{name: getattr(snapshot, name)})
                blocks.append(name)
        table = reading.table
        for write in diff(tou_map, reading.table, wanted):
            table = await self._async_write(tou_map, table, write, now.date(), budgeted=False)
        self.last_read = replace(reading, table=table)
        self.untouched = blocks
        if blocks:
            self._event(now, "untouched_handed_back", blocks=blocks)
        return blocks

    def give_up(self, now: datetime, why: str) -> None:
        """Another writer changed the table: it is theirs; nothing is written over their words again. SpotNav's own
        blocks they did not touch are written back (`async_hand_back_untouched`); what else SpotNav left lapses by the
        weekday mask (`windows.build`) within two days. A changed work mode alone is handed back
        instead (the shell's `_async_tou_release`), since every word of the table is still SpotNav's."""
        self.phase, self.reason = "external", why
        self._event(now, "externally_controlled", reason=why)

    def reclaim(self) -> None:
        """A table given up to another writer that reads as SpotNav's own again (`ours`): held again, so the
        hand-back writes the snapshot back rather than forgetting it."""
        if self.phase == "external" and self.snapshot is not None:
            self.phase = "owning"

    def release_external(self) -> None:
        """The person cleared the verdict (or the plant was set up again): idle, the old snapshot forgotten."""
        if self.phase == "external":
            self.phase, self.snapshot, self.written, self.pending = "idle", None, None, None


def _words(table: Table) -> tuple[int, ...]:
    """Every word of a table, in one row (what `TouOwner.ours` compares word by word)."""
    return (table.mask, *table.times, *table.powers, *table.socs, *table.sources, table.grid_current, table.max_sell)


def with_current(table: Table, current_a: int) -> Table:
    return replace(table, grid_current=current_a)


__all__ = [
    "DAY_PLANS", "DAY_REGISTERS", "WRITE_GAP_S", "Budget", "Plant", "TouIOError", "TouOwner", "TouWriteNotTaken",
    "Transport", "block_start", "with_current",
]
