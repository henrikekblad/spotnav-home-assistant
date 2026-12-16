"""The time-of-use table as words: read from a block, checked, compared and written back by block (see the
package)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Final

from .registers import SLOTS, TouMap

#: Mask bits: bit 0 on, bit 1 Monday ... bit 7 Sunday.
MASK_ON: Final = 0x0001
MASK_DAYS: Final = 0x00FE
#: The charge source's grid bit: the only bit of it ever changed.
GRID_BIT: Final = 0x0001


def day_bit(day: date) -> int:
    """The mask bit of a weekday (`date.weekday()`: Monday 0)."""
    return 1 << (1 + day.weekday())


@dataclass(frozen=True, slots=True)
class Table:
    """Everything SpotNav may write while it owns the table, as read or as wanted (native words)."""

    mask: int
    times: tuple[int, ...]
    powers: tuple[int, ...]
    socs: tuple[int, ...]
    sources: tuple[int, ...]
    grid_current: int
    max_sell: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "mask": self.mask, "times": list(self.times), "powers": list(self.powers), "socs": list(self.socs),
            "sources": list(self.sources), "grid_current": self.grid_current, "max_sell": self.max_sell,
        }

    @classmethod
    def from_dict(cls, data: Any) -> Table | None:
        """From the store (untrusted): `None` for anything that is not a whole table of integers."""
        if not isinstance(data, Mapping):
            return None
        try:
            rows = {name: tuple(int(value) for value in data[name]) for name in ("times", "powers", "socs", "sources")}
            if any(len(row) != SLOTS for row in rows.values()):
                return None
            return cls(
                mask=int(data["mask"]), grid_current=int(data["grid_current"]), max_sell=int(data["max_sell"]),
                **rows,
            )
        except (KeyError, TypeError, ValueError):
            return None


@dataclass(frozen=True, slots=True)
class Reading:
    """One read of the plant's settings block: the table, and what is read but never written."""

    table: Table
    work_mode: int
    grid_switch: int
    low_soc: int


def read_table(words: Mapping[int, int], tou_map: TouMap) -> Reading | None:
    """The table from a read of the settings block (`TouMap.settings_from`), `None` while a word is missing."""
    try:
        def row(start: int) -> tuple[int, ...]:
            return tuple(int(words[start + index]) for index in range(SLOTS))

        table = Table(
            mask=int(words[tou_map.mask]), times=row(tou_map.times), powers=row(tou_map.powers),
            socs=row(tou_map.socs), sources=row(tou_map.sources), grid_current=int(words[tou_map.grid_current]),
            max_sell=int(words[tou_map.max_sell]),
        )
        return Reading(
            table=table, work_mode=int(words[tou_map.work_mode]), grid_switch=int(words[tou_map.grid_switch]),
            low_soc=int(words[tou_map.low_soc]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def valid_time(value: int) -> bool:
    return 0 <= value <= 2359 and value % 100 < 60


def plausible(reading: Reading) -> str | None:
    """Why a read cannot be a time-of-use table on the map in use (a wrong map, a firmware that encodes a field
    otherwise), `None` when every value is one such a table holds. Checked before the first write and on every read."""
    table = reading.table
    if not all(valid_time(value) for value in table.times):
        return "map_mismatch:times"
    if not all(0 <= value <= 100 for value in table.socs):
        return "map_mismatch:socs"
    if not all(0 <= value <= 0xFFFF for value in (*table.powers, *table.sources, table.mask)):
        return "map_mismatch:words"
    if reading.work_mode not in (0, 1, 2):
        return "map_mismatch:work_mode"
    if reading.grid_switch not in (0, 1):
        return "map_mismatch:grid_switch"
    if not 0 <= reading.low_soc <= 100:
        return "map_mismatch:low_soc"
    return None


def hhmm(minute: int) -> int:
    """A minute of the day as the table's HHMM word."""
    minute %= 1440
    return (minute // 60) * 100 + minute % 60


def minute_of(value: int) -> int:
    return (value // 100) * 60 + value % 100


def with_mask_days(mask: int, days: tuple[date, ...]) -> int:
    """`mask` on, with only these weekdays' bits, every other bit (8-15) as it was."""
    bits = 0
    for day in days:
        bits |= day_bit(day)
    return (mask & ~(MASK_ON | MASK_DAYS) & 0xFFFF) | MASK_ON | bits


def with_grid_bits(read_sources: tuple[int, ...], grid: tuple[bool, ...]) -> tuple[int, ...]:
    """The sources with only bit 0 set as wanted (read-modify-write: the generator, mode and sell bits stay)."""
    return tuple((source & ~GRID_BIT & 0xFFFF) | (GRID_BIT if on else 0) for source, on in zip(read_sources, grid))


#: The blocks of a table, in the order they are written when a grid charge may start (`write_order`).
BLOCKS: Final = ("sources", "socs", "times", "powers", "grid_current", "max_sell", "mask")


def block_start(tou_map: TouMap, name: str) -> int:
    return {
        "mask": tou_map.mask, "times": tou_map.times, "powers": tou_map.powers, "socs": tou_map.socs,
        "sources": tou_map.sources, "grid_current": tou_map.grid_current, "max_sell": tou_map.max_sell,
    }[name]


def block_words(table: Table, name: str) -> tuple[int, ...]:
    value = getattr(table, name)
    return tuple(value) if isinstance(value, tuple) else (int(value),)


@dataclass(frozen=True, slots=True)
class Write:
    """One FC16 write: the first register and its words."""

    block: str
    address: int
    values: tuple[int, ...]


def diff(tou_map: TouMap, current: Table, wanted: Table) -> list[Write]:
    """The writes that turn `current` into `wanted`: per block only the span from its first to its last changed word
    (one write each, nothing for a block that is equal), in a safe order: the sources that lose their grid bit first,
    then SoC targets, times and powers, the sources that gain it, the grid charge current, max sell, and the mask
    last. A table half written never charges from the grid in a window not yet meant to."""
    writes: list[Write] = []

    def span(name: str, have: tuple[int, ...], want: tuple[int, ...], start: int) -> None:
        changed = [index for index, (old, new) in enumerate(zip(have, want)) if old != new]
        if changed:
            first, last = changed[0], changed[-1]
            writes.append(Write(name, start + first, tuple(want[first:last + 1])))

    # Grid bits taken away (and every other change of a source with them), before anything that could widen them.
    lowered = tuple(
        new if (new & GRID_BIT) <= (old & GRID_BIT) else (old & GRID_BIT) | (new & ~GRID_BIT & 0xFFFF)
        for old, new in zip(current.sources, wanted.sources)
    )
    span("sources", current.sources, lowered, tou_map.sources)
    lowered_current = min(current.grid_current, wanted.grid_current)
    if lowered_current != current.grid_current:
        writes.append(Write("grid_current", tou_map.grid_current, (lowered_current,)))
    for name in ("socs", "times", "powers"):
        span(name, block_words(current, name), block_words(wanted, name), block_start(tou_map, name))
    span("sources", lowered, wanted.sources, tou_map.sources)
    if wanted.grid_current != lowered_current:
        writes.append(Write("grid_current", tou_map.grid_current, (wanted.grid_current,)))
    if wanted.max_sell != current.max_sell:
        writes.append(Write("max_sell", tou_map.max_sell, (wanted.max_sell,)))
    if wanted.mask != current.mask:
        writes.append(Write("mask", tou_map.mask, (wanted.mask,)))
    return writes


def apply(table: Table, tou_map: TouMap, write: Write) -> Table:
    """`table` with `write` taken (what a read-back should show)."""
    start = block_start(tou_map, write.block)
    words = list(block_words(table, write.block))
    for offset, value in enumerate(write.values):
        words[write.address - start + offset] = value
    if write.block in ("grid_current", "max_sell", "mask"):
        return replace(table, **{write.block: words[0]})
    return replace(table, **{write.block: tuple(words)})


def registers(writes: list[Write]) -> int:
    """The registers a list of writes writes (the day's budget counts these, not the calls)."""
    return sum(len(write.values) for write in writes)


def clock_of(words: Mapping[int, int], tou_map: TouMap, tz: Any) -> datetime | None:
    """The inverter's clock (`TouMap.clock`), in `tz`; `None` while unread or not a date."""
    try:
        first, second, third = (int(words[tou_map.clock + index]) for index in range(3))
        return datetime(
            2000 + (first >> 8), first & 0xFF, second >> 8, second & 0xFF, third >> 8, third & 0xFF, tzinfo=tz
        )
    except (KeyError, TypeError, ValueError):
        return None
