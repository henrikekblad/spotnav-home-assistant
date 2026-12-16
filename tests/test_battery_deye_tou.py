"""A Deye's time-of-use table run by SpotNav (`battery/deye_tou/`): the maps and what is refused, the table's words,
the plan as windows and slots, the writes by block with their read-backs, the day's budget, another writer, the
hand-back, the hardware test's mask steps and the gate. Against a fake inverter: nothing here ran on a device."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from custom_components.spotnav.battery import gate
from custom_components.spotnav.battery.deye_tou import grid_charge_refusal, sale_refusal
from custom_components.spotnav.battery.deye_tou.mask_test import (
    CHARGE_OVER, MASK_IGNORED, MODE_MASK, MODE_PERSIST, MODE_SALE, SALE_IGNORED, SALE_NOT_STOPPED, SALE_OVER, SLOT_IGNORED,
    TABLE_LOST, MaskTest,
)
from custom_components.spotnav.battery.deye_tou.owner import (
    DAY_PLANS, DAY_REGISTERS, TouIOError, TouOwner, TouWriteNotTaken,
)
from custom_components.spotnav.battery.deye_tou.registers import LP1, LP3, family_for, firmware_text
from custom_components.spotnav.battery.deye_tou.table import (
    Table, day_bit, diff, plausible, read_table, registers, with_mask_days,
)
from custom_components.spotnav.battery.deye_tou.transport import _words
from custom_components.spotnav.battery.deye_tou.windows import (
    Limits, PlanStep, Window, build, charge_current_a, windows,
)
from custom_components.spotnav.battery.plan_model import (
    ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD, ACTION_SELF_CONSUME,
)

TZ = UTC
#: A Wednesday.
NOW = datetime(2026, 12, 2, 14, 3, tzinfo=TZ)


class FakeInverter:
    """Holding registers in a dict; reads and writes as `solarman`'s services would make them."""

    def __init__(self, tou_map=LP1, device_type: int = 0x0003) -> None:
        self.map = tou_map
        self.regs: dict[int, int] = {register: 0 for register in range(0, 400)}
        self.regs[0] = device_type
        for index, register in enumerate(tou_map.firmware):
            self.regs[register] = 0x1100 + index
        self.set_clock(NOW)
        times = (0, 400, 800, 1200, 1600, 2000)
        for index in range(6):
            self.regs[tou_map.times + index] = times[index]
            self.regs[tou_map.powers + index] = 5000
            self.regs[tou_map.socs + index] = 20
            # The mode bits (2-4) and the generator bit are the owner's.
            self.regs[tou_map.sources + index] = 0b0000_1010
        self.regs[tou_map.mask] = 0x0100  # TOU off, bit 8 set (another setting's)
        self.regs[tou_map.work_mode] = 1
        self.regs[tou_map.max_sell] = 8000
        self.regs[tou_map.grid_current] = 40
        self.regs[tou_map.grid_switch] = 1
        self.regs[tou_map.low_soc] = 15
        self.writes: list[tuple[int, tuple[int, ...]]] = []
        self.drop: set[int] = set()
        self.fail_reads = False
        self.fail_writes = False

    def set_clock(self, when: datetime) -> None:
        base = self.map.clock
        self.regs[base] = ((when.year - 2000) << 8) | when.month
        self.regs[base + 1] = (when.day << 8) | when.hour
        self.regs[base + 2] = (when.minute << 8) | when.second

    async def read(self, address: int, count: int) -> dict[int, int]:
        if self.fail_reads:
            raise TouIOError("read")
        return {register: self.regs[register] for register in range(address, address + count)}

    async def write(self, address: int, values: tuple[int, ...]) -> None:
        if self.fail_writes:
            raise TouIOError("write")
        self.writes.append((address, tuple(values)))
        if address in self.drop:
            return
        for offset, value in enumerate(values):
            self.regs[address + offset] = value

    def table(self) -> Table:
        reading = read_table(self.regs, self.map)
        assert reading is not None
        return reading.table


async def _no_sleep(_s: float) -> None:
    return None


def _owner(inverter: FakeInverter, saves: list[int] | None = None) -> TouOwner:
    async def save() -> None:
        if saves is not None:
            saves.append(len(inverter.writes))

    return TouOwner(inverter, save=save, sleep=_no_sleep)


def _run(coro):
    return asyncio.run(coro)


LIMITS = Limits(charge_cap_kw=3.0, sale_cap_kw=2.0, export_bound_w=5520, floor_pct=15.0)


# ---- maps


def test_family_by_device_type_and_refusals() -> None:
    assert family_for(0x0003) == (LP1, None)
    assert family_for(0x0300) == (LP1, None)
    assert family_for(0x0005) == (LP3, None)
    assert family_for(0x0006) == (None, "hv_three_phase")
    assert family_for(0x0601) == (None, "hv_three_phase")
    assert family_for(0x0002) == (None, "no_battery")
    assert family_for(None) == (None, "device_type_unread")
    assert family_for(0x0042)[1] == "device_type_unknown:0x0042"
    assert LP1.sale and not LP3.sale


def test_firmware_text_needs_every_word() -> None:
    assert firmware_text({13: 0x1001, 12: 0x2002, 11: 0x3003}, LP1) == "1001-2002-3003"
    assert firmware_text({13: 1, 12: 2}, LP1) is None


def test_maps_match_the_profiles() -> None:
    # solarman's deye_hybrid.yaml (0xF8, 0xFA, 0x100, 0x10C, 0x112) and deye_p3.yaml (0x92, 0x94, 0x9A, 0xA6, 0xAC).
    assert (LP1.mask, LP1.times, LP1.powers, LP1.socs, LP1.sources) == (0xF8, 0xFA, 0x100, 0x10C, 0x112)
    assert (LP3.mask, LP3.times, LP3.powers, LP3.socs, LP3.sources) == (0x92, 0x94, 0x9A, 0xA6, 0xAC)
    assert (LP1.grid_current, LP1.work_mode, LP1.max_sell, LP1.clock) == (0xE6, 0xF4, 0xF5, 0x16)
    assert (LP3.grid_current, LP3.work_mode, LP3.max_sell, LP3.clock) == (0x80, 0x8E, 0x8F, 0x3E)
    for tou_map in (LP1, LP3):
        last = tou_map.settings_from + tou_map.settings_count - 1
        assert tou_map.settings_from == tou_map.low_soc and last == tou_map.sources + 5


# ---- the table's words


def test_plausible_refuses_a_map_that_reads_no_table() -> None:
    inverter = FakeInverter()
    reading = read_table(inverter.regs, LP1)
    assert reading is not None and plausible(reading) is None
    inverter.regs[LP1.times + 2] = 1275  # 12:75
    assert plausible(read_table(inverter.regs, LP1)) == "map_mismatch:times"
    inverter.regs[LP1.times + 2] = 1200
    inverter.regs[LP1.socs] = 150
    assert plausible(read_table(inverter.regs, LP1)) == "map_mismatch:socs"
    inverter.regs[LP1.socs] = 20
    inverter.regs[LP1.work_mode] = 7
    assert plausible(read_table(inverter.regs, LP1)) == "map_mismatch:work_mode"


def test_mask_keeps_other_bits_and_sets_only_the_days() -> None:
    wednesday, thursday = date(2026, 12, 2), date(2026, 12, 3)
    assert day_bit(date(2026, 11, 30)) == 0x02  # Monday
    assert day_bit(date(2026, 12, 6)) == 0x80  # Sunday
    assert with_mask_days(0x01FF, (wednesday, thursday)) == 0x0100 | 0x01 | 0x08 | 0x10


def test_diff_writes_spans_in_a_safe_order() -> None:
    inverter = FakeInverter()
    current = inverter.table()
    wanted = replace(
        current, sources=(0b1011, 0b1010, 0b1010, 0b1010, 0b1010, 0b1010), socs=(20, 20, 80, 20, 20, 20),
        grid_current=10, mask=0x0119,
    )
    writes = diff(LP1, current, wanted)
    assert [write.block for write in writes] == ["grid_current", "socs", "sources", "mask"]
    assert writes[1].address == LP1.socs + 2 and writes[1].values == (80,)
    assert registers(writes) == 4
    # A grid bit taken away is the first write of all.
    back = diff(LP1, wanted, current)
    assert back[0].block == "sources" and back[-1].block == "mask"
    assert diff(LP1, current, current) == []


def test_diff_raises_the_grid_current_after_the_slots() -> None:
    current = FakeInverter().table()
    wanted = replace(current, grid_current=60, sources=(0b1011, *current.sources[1:]))
    assert [write.block for write in diff(LP1, current, wanted)] == ["sources", "grid_current"]


# ---- the plan as windows


def _step(start_h: float, hours: float, action: str, kw: float, soc: float) -> PlanStep:
    start = NOW.replace(hour=0, minute=0) + timedelta(hours=start_h)
    return PlanStep(start, start + timedelta(hours=hours), action, kw, soc)


def test_windows_merge_split_round_and_drop() -> None:
    steps = [
        _step(22.0, 0.5, ACTION_GRID_CHARGE, 3.0, 40.0),
        _step(22.5, 0.5, ACTION_GRID_CHARGE, 2.0, 55.0),
        _step(23.5, 1.0, ACTION_GRID_CHARGE, 3.0, 70.0),  # runs on past midnight
        _step(17.0, 0.1, ACTION_EXPORT_DISCHARGE, 2.0, 50.0),  # 6 minutes: dropped
        _step(18.0, 1.0, ACTION_HOLD, 0.0, 50.0),
        _step(12.0, 1.0, ACTION_GRID_CHARGE, 3.0, 50.0),  # before now: gone
        _step(14.0, 1.0, ACTION_SELF_CONSUME, 0.0, 50.0),
    ]
    got = windows(steps, NOW)
    assert [(w.kind, w.start, w.end) for w in got] == [
        (ACTION_GRID_CHARGE, 0, 30), (ACTION_GRID_CHARGE, 22 * 60, 23 * 60), (ACTION_GRID_CHARGE, 23 * 60 + 30, 1440),
    ]
    assert got[1].soc_pct == 55.0 and got[1].kw == 3.0


def test_windows_round_inward_to_five_minutes() -> None:
    start = NOW.replace(hour=15, minute=2)
    got = windows([PlanStep(start, start + timedelta(minutes=41), ACTION_GRID_CHARGE, 2.0, 60.0)], NOW)
    assert [(w.start, w.end) for w in got] == [(15 * 60 + 5, 15 * 60 + 40)]


def test_windows_drop_the_least_energy_until_six_slots() -> None:
    steps = [_step(h, 0.5, ACTION_GRID_CHARGE, kw, 60.0) for h, kw in ((15, 3.0), (17, 0.5), (19, 3.0), (21, 2.0))]
    got = windows(steps, NOW)
    assert len({0} | {w.start for w in got} | {w.end % 1440 for w in got}) <= 6
    assert [w.start // 60 for w in got] == [15, 19]  # 17:00 (0.5 kW) and 21:00 (the next least) dropped


# ---- the table built


def test_build_runs_windows_in_six_slots_from_midnight() -> None:
    inverter = FakeInverter()
    items = [Window(ACTION_GRID_CHARGE, 120, 300, 80.0, 3.0, 9.0)]
    table = build(inverter.table(), LP1, items, LIMITS, NOW)
    assert table.times[0] == 0 and len(table.times) == 6 and list(table.times) == sorted(table.times)
    index = table.times.index(200)
    assert table.socs[index] == 80 and table.sources[index] == 0b1011
    assert all(table.sources[i] == 0b1010 for i in range(6) if i != index)
    # The owner's table was off: neutral slots at the floor, the largest power found.
    assert all(table.socs[i] == 15 for i in range(6) if i != index)
    assert table.mask == 0x0100 | 0x01 | day_bit(NOW.date()) | day_bit(NOW.date() + timedelta(days=1))
    assert table.grid_current == charge_current_a(3.0, LP1) == 51  # 3000 W / 58.4 V
    assert table.max_sell == 8000  # no sale: as found


def test_build_neutral_slots_follow_the_owners_table_when_it_ran() -> None:
    inverter = FakeInverter()
    inverter.regs[LP1.mask] = 0x01FF
    inverter.regs[LP1.socs + 4] = 90  # the owner's 16:00-20:00 slot holds 90 %
    inverter.regs[LP1.powers + 4] = 1234
    table = build(inverter.table(), LP1, [Window(ACTION_GRID_CHARGE, 120, 300, 80.0, 3.0, 9.0)], LIMITS, NOW)
    at_1600 = [i for i, t in enumerate(table.times) if 1600 <= t < 2000]
    assert at_1600 and all(table.socs[i] == 90 and table.powers[i] == 1234 for i in at_1600)


def test_build_sale_lowers_max_sell_and_never_raises_it() -> None:
    inverter = FakeInverter()
    items = [Window(ACTION_EXPORT_DISCHARGE, 17 * 60, 19 * 60, 30.0, 4.0, 8.0)]
    table = build(inverter.table(), LP1, items, LIMITS, NOW)
    index = table.times.index(1700)
    assert table.powers[index] == 2000 and table.socs[index] == 30 and table.sources[index] & 1 == 0
    assert table.max_sell == 5520 and table.grid_current == 0
    low = replace(inverter.table(), max_sell=3000)
    assert build(low, LP1, items, LIMITS, NOW).max_sell == 3000


def test_build_keeps_the_times_when_a_window_only_ended() -> None:
    inverter = FakeInverter()
    first = build(inverter.table(), LP1, [
        Window(ACTION_GRID_CHARGE, 120, 300, 80.0, 3.0, 9.0), Window(ACTION_GRID_CHARGE, 900, 960, 60.0, 3.0, 3.0),
    ], LIMITS, NOW)
    later = build(inverter.table(), LP1, [Window(ACTION_GRID_CHARGE, 120, 300, 80.0, 3.0, 9.0)], LIMITS, NOW,
                  keep_times=first.times)
    assert later.times == first.times
    assert [write.block for write in diff(LP1, first, later)] == ["sources", "socs"]


def test_charge_current_is_sized_at_the_highest_voltage_and_bounded() -> None:
    assert charge_current_a(0.0, LP1) == 0
    assert charge_current_a(-1.0, LP1) == 0
    assert charge_current_a(100.0, LP1) == 240
    assert charge_current_a(100.0, LP3) == 350


# ---- the owner


def test_take_stores_the_snapshot_before_any_write_and_hands_back_exactly() -> None:
    inverter = FakeInverter()
    found = dict(inverter.regs)
    saves: list[int] = []
    owner = _owner(inverter, saves)

    async def go() -> None:
        reading = await owner.async_read(LP1)
        assert await owner.async_take(NOW, LP1, reading, "fw") is None
        assert saves == [0] and owner.holds()
        wanted = build(owner.snapshot, LP1, [Window(ACTION_GRID_CHARGE, 120, 300, 80.0, 3.0, 9.0)], LIMITS, NOW)
        assert await owner.async_apply(NOW, NOW.date(), LP1, reading, wanted) is None
        assert inverter.table() == wanted and owner.written == wanted
        # Nothing differs: nothing written.
        count = len(inverter.writes)
        assert await owner.async_apply(NOW, NOW.date(), LP1, await owner.async_read(LP1), wanted) is None
        assert len(inverter.writes) == count
        assert await owner.async_hand_back(NOW, LP1, "stop") is True

    _run(go())
    assert inverter.regs == found
    assert not owner.holds() and owner.snapshot is None


def test_take_refuses_a_table_the_map_cannot_be() -> None:
    inverter = FakeInverter()
    inverter.regs[LP1.socs] = 255
    owner = _owner(inverter)

    async def go() -> str | None:
        return await owner.async_take(NOW, LP1, await owner.async_read(LP1), "fw")

    assert _run(go()) == "map_mismatch:socs"
    assert not owner.holds() and inverter.writes == []


def _take_and_apply(owner: TouOwner, items: list[Window], when: datetime = NOW) -> str | None:
    async def go() -> str | None:
        reading = await owner.async_read(LP1)
        if not owner.holds():
            await owner.async_take(when, LP1, reading, "fw")
        wanted = build(owner.snapshot, LP1, items, LIMITS, when)
        return await owner.async_apply(when, when.date(), LP1, reading, wanted)

    return _run(go())


def test_budget_counts_registers_and_plans_and_refuses_beyond() -> None:
    inverter = FakeInverter()
    owner = _owner(inverter)
    hours = [Window(ACTION_GRID_CHARGE, 60 * h, 60 * h + 30, 50.0 + h, 3.0, 1.0) for h in range(1, 3)]
    assert _take_and_apply(owner, hours) is None
    used = owner.budget.registers
    assert 0 < used <= DAY_REGISTERS and owner.budget.plans == 1
    for n in range(DAY_PLANS - 1):
        assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0 + n, 3.0, 1.0)]) is None
    count = len(inverter.writes)
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 99.0, 3.0, 1.0)]) == "plans_a_day"
    assert len(inverter.writes) == count
    # The next day by the inverter's date: allowed again.
    tomorrow = NOW + timedelta(days=1)
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 99.0, 3.0, 1.0)], tomorrow) is None


def test_register_budget_refuses_and_a_brake_never_is() -> None:
    inverter = FakeInverter()
    owner = _owner(inverter)
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)]) is None
    owner.budget.registers = DAY_REGISTERS
    before = owner.budget.tally[NOW.date().isoformat()]

    async def go() -> tuple[str | None, str | None]:
        reading = await owner.async_read(LP1)
        changed = replace(owner.written, socs=(1, 2, 3, 4, 5, 6))
        refused = await owner.async_apply(NOW, NOW.date(), LP1, reading, changed)
        brake = await owner.async_apply(NOW, NOW.date(), LP1, reading, replace(owner.written, grid_current=5))
        return refused, brake

    assert _run(go()) == ("write_budget", None)
    assert inverter.regs[LP1.grid_current] == 5
    # The brake is counted in the tally, not against the budget.
    assert owner.budget.tally[NOW.date().isoformat()] == before + 1
    assert owner.budget.registers == DAY_REGISTERS


def test_a_write_that_does_not_read_back_is_sent_twice_then_given_up() -> None:
    inverter = FakeInverter()
    owner = _owner(inverter)
    inverter.drop.add(LP1.mask)
    with pytest.raises(TouWriteNotTaken):
        _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)])
    assert sum(1 for address, _ in inverter.writes if address == LP1.mask) == 2
    # What read back is kept, and what was wanted: every word left is SpotNav's, the hand-back writes the snapshot.
    assert owner.written is not None and owner.pending is not None and owner.written.mask == owner.snapshot.mask
    assert owner.ours(inverter.table(), handing_back=True)
    inverter.drop.clear()
    found = owner.snapshot
    assert _run(owner.async_hand_back(NOW, LP1, "write_not_taken")) is True
    assert inverter.table() == found and owner.phase == "idle"


def test_a_sequence_cut_short_is_handed_back_not_abandoned() -> None:
    """A write's read-back lost while the write itself landed (the logger answered late): the plant holds a word
    SpotNav wanted but never saw. The owner still knows it as SpotNav's and the hand-back writes the owner's table
    back, instead of leaving SpotNav's half-written schedule running as if someone else had made it."""
    inverter = FakeInverter()
    owner = _owner(inverter)
    found = inverter.table()
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)]) is None
    first = owner.written
    backs = {"n": 0}
    real_read = inverter.read

    async def flaky_read(address: int, count: int) -> dict[int, int]:
        if address != LP1.settings_from:
            # The second plan's read-backs: the first answers, the next ones are lost.
            backs["n"] += 1
            if backs["n"] > 1:
                raise TouIOError("read")
        return await real_read(address, count)

    inverter.read = flaky_read  # type: ignore[method-assign]
    with pytest.raises(TouIOError):
        _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 600, 700, 90.0, 3.0, 1.0)])
    standing = inverter.table()
    assert standing not in (first, owner.pending, found)  # a mix: part of the new plan stands
    assert owner.phase == "owning" and owner.foreign(_run(owner.async_read(LP1))) is None
    inverter.read = real_read  # type: ignore[method-assign]
    assert _run(owner.async_hand_back(NOW, LP1, "write_not_taken")) is True
    assert owner.phase == "idle" and inverter.table() == found


def test_a_hand_back_cut_short_is_tried_again_not_given_up() -> None:
    """A hand-back whose writes fail half way leaves the owner's words and SpotNav's mixed: the next try writes the
    rest back instead of judging the mix another writer's (and the snapshot survives a restart)."""
    inverter = FakeInverter()
    owner = _owner(inverter)
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)]) is None
    found = owner.snapshot
    calls = {"n": 0}
    real_write = inverter.write

    async def write_once(address: int, values: tuple[int, ...]) -> None:
        calls["n"] += 1
        if calls["n"] > 1:
            raise TouIOError("write")
        await real_write(address, values)

    inverter.write = write_once  # type: ignore[method-assign]
    assert _run(owner.async_hand_back(NOW, LP1, "stop")) is False
    assert owner.phase == "restore_failed" and inverter.table() not in (found, owner.pending)
    again = TouOwner(inverter, sleep=_no_sleep)
    again.load(owner.as_dict())
    inverter.write = real_write  # type: ignore[method-assign]
    assert _run(again.async_hand_back(NOW, LP1, "restart")) is True
    assert again.phase == "idle" and inverter.table() == found


def test_a_word_of_another_writer_in_a_cut_short_sequence_is_still_theirs() -> None:
    inverter = FakeInverter()
    owner = _owner(inverter)
    inverter.drop.add(LP1.mask)
    with pytest.raises(TouWriteNotTaken):
        _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)])
    inverter.drop.clear()
    inverter.regs[LP1.socs + 4] = 77  # the vendor app, meanwhile
    count = len(inverter.writes)
    assert _run(owner.async_hand_back(NOW, LP1, "write_not_taken")) is True
    assert owner.phase == "external"
    _untouched_only(inverter, count, owner, {LP1.socs + 4: 77})


def test_another_writer_is_given_up_and_never_written_over() -> None:
    inverter = FakeInverter()
    owner = _owner(inverter)
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)]) is None
    inverter.regs[LP1.socs + 3] = 77  # the vendor app
    reading = _run(owner.async_read(LP1))
    assert owner.foreign(reading) == "table_changed"
    owner.give_up(NOW, "table_changed")
    count = len(inverter.writes)
    assert _run(owner.async_hand_back(NOW, LP1, "stop")) is True
    assert len(inverter.writes) == count and owner.phase == "external"


def test_a_work_mode_changed_by_someone_else_is_another_writer() -> None:
    inverter = FakeInverter()
    owner = _owner(inverter)
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)]) is None
    inverter.regs[LP1.work_mode] = 0
    assert owner.foreign(_run(owner.async_read(LP1))) == "work_mode_changed"


def test_a_hand_back_over_a_change_meanwhile_gives_up() -> None:
    inverter = FakeInverter()
    owner = _owner(inverter)
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)]) is None
    inverter.regs[LP1.powers] = 1
    count = len(inverter.writes)
    assert _run(owner.async_hand_back(NOW, LP1, "stop")) is True
    assert owner.phase == "external" and owner.untouched == ["sources", "grid_current", "mask"]
    _untouched_only(inverter, count, owner, {LP1.powers: 1})


def _untouched_only(inverter: FakeInverter, count: int, owner: TouOwner, theirs: dict[int, int]) -> None:
    """Since write `count`, only SpotNav's own blocks the other writer left untouched were written, back to the
    snapshot; the other writer's words stand."""
    allowed = {LP1.sources + index for index in range(6)} | {LP1.grid_current, LP1.max_sell, LP1.mask}
    for address, values in inverter.writes[count:]:
        assert set(range(address, address + len(values))) <= allowed
    snapshot = owner.snapshot
    assert snapshot is not None
    table = inverter.table()
    for name in owner.untouched:
        assert getattr(table, name) == getattr(snapshot, name)
    for register, value in theirs.items():
        assert inverter.regs[register] == value


def test_a_hand_back_that_fails_stays_held_and_is_stored() -> None:
    inverter = FakeInverter()
    owner = _owner(inverter)
    assert _take_and_apply(owner, [Window(ACTION_GRID_CHARGE, 60, 90, 60.0, 3.0, 1.0)]) is None
    inverter.fail_writes = True
    assert _run(owner.async_hand_back(NOW, LP1, "stop")) is False
    assert owner.phase == "restore_failed" and owner.holds()
    again = TouOwner(inverter, sleep=_no_sleep)
    again.load(owner.as_dict())
    assert again.holds() and again.snapshot == owner.snapshot and again.budget.tally == owner.budget.tally
    inverter.fail_writes = False
    assert _run(again.async_hand_back(NOW, LP1, "restart")) is True
    assert inverter.table() == owner.snapshot


def test_load_of_a_broken_store_holds_nothing() -> None:
    owner = TouOwner(FakeInverter(), sleep=_no_sleep)
    owner.load({"phase": "owning", "snapshot": {"mask": 1}})
    assert owner.phase == "idle" and not owner.holds()
    owner.load("junk")
    assert owner.phase == "idle"


# ---- the hardware test's mask steps


class Plant:
    """The battery's answer to the table: it charges from the grid only in a slot with the grid bit, under a mask on
    with today's bit (unless the inverter ignores the mask, or the slot)."""

    def __init__(
        self, inverter: FakeInverter, *, ignores_mask: bool = False, ignores_slot: bool = False,
        sells_only_flagged: bool = False, never_sells: bool = False, sells_kw: float | None = None,
        soc: float = 50.0, charge_kw: float = 1.4,
    ) -> None:
        self.charge_kw = charge_kw
        self.inverter = inverter
        self.ignores_mask = ignores_mask
        self.ignores_slot = ignores_slot
        self.sells_only_flagged = sells_only_flagged
        self.never_sells = never_sells
        self.sells_kw = sells_kw
        self.soc = soc

    def power_kw(self, when: datetime) -> float:
        table = self.inverter.table()
        on = bool(table.mask & 1) and (self.ignores_mask or bool(table.mask & day_bit(when.date())))
        minute = when.hour * 60 + when.minute
        starts = [(t // 100) * 60 + t % 100 for t in table.times]
        index = max(i for i, start in enumerate(starts) if start <= minute)
        if on and not self.ignores_slot and table.sources[index] & 1:
            return self.charge_kw
        selling_first = self.inverter.regs[LP1.work_mode] == 0
        flagged = bool(table.sources[index] & LP1.sell_bit) or not self.sells_only_flagged
        if (
            on and selling_first and flagged and not self.never_sells and table.socs[index] < self.soc
            and table.powers[index] <= 2000
        ):
            # Selling First: the slot's power to the house and the grid.
            return -0.8 - (self.sells_kw if self.sells_kw is not None else table.powers[index] / 1000.0)
        return -0.8  # covers the house


def _mask_test(
    inverter: FakeInverter, plant: Plant, *, soc: float = 50.0, lose_at: int | None = None, sale_cap: float = 3.0,
):
    owner = _owner(inverter)
    found = inverter.table()
    test = MaskTest(owner, LP1, 1.5, 15.0, NOW)

    async def go() -> None:
        when = NOW
        for look in range(400):
            if lose_at is not None and look == lose_at:
                inverter.regs[LP1.powers + 5] = 1  # the inverter forgets a word
            await test.async_step(when, when.date(), plant.power_kw(when), soc, 3.0, sale_cap)
            if test.done:
                return
            when += timedelta(seconds=10)

    _run(go())
    return test, found


def test_mask_steps_pass_where_the_inverter_obeys_the_mask() -> None:
    inverter = FakeInverter()
    test, found = _mask_test(inverter, Plant(inverter))
    assert test.done and test.outcomes == {
        MODE_MASK: "obeyed", MODE_PERSIST: "obeyed", MODE_SALE: "not_applicable:sale_needs_selling_first",
    }
    assert inverter.table() == found
    assert gate.mode_verdict(test.outcomes[MODE_MASK]) == "pass"


def test_mask_step_fails_by_name_where_the_mask_is_ignored() -> None:
    inverter = FakeInverter()
    test, found = _mask_test(inverter, Plant(inverter, ignores_mask=True))
    assert test.outcomes[MODE_MASK] == MASK_IGNORED
    assert gate.mode_verdict(MASK_IGNORED) == "fail"
    assert inverter.table() == found


def test_mask_step_fails_where_the_slot_is_not_obeyed() -> None:
    inverter = FakeInverter()
    test, found = _mask_test(inverter, Plant(inverter, ignores_slot=True))
    assert test.outcomes[MODE_MASK] == SLOT_IGNORED
    assert inverter.table() == found


def test_mask_step_fails_where_the_charge_ignores_the_grid_charge_current() -> None:
    inverter = FakeInverter()
    test, found = _mask_test(inverter, Plant(inverter, charge_kw=3.5))
    assert test.outcomes[MODE_MASK] == CHARGE_OVER
    assert gate.mode_verdict(CHARGE_OVER) == "fail"
    assert inverter.table() == found
    # Within the margin it passes.
    inverter = FakeInverter()
    test, _found = _mask_test(inverter, Plant(inverter, charge_kw=1.9))
    assert test.outcomes[MODE_MASK] == "obeyed"


def test_mask_steps_leave_only_yesterdays_bit_without_todays() -> None:
    """The mask repeats every week: without today's bit the test sets yesterday's alone (as control's own mask reads
    once it lapsed), never the week's other six days, so a test table left standing runs on one weekday at most."""
    inverter = FakeInverter()
    masks: list[int] = []
    real_write = inverter.write

    async def write(address: int, values: tuple[int, ...]) -> None:
        if address == LP1.mask:
            masks.append(values[0])
        await real_write(address, values)

    inverter.write = write  # type: ignore[method-assign]
    test, _found = _mask_test(inverter, Plant(inverter))
    assert test.outcomes[MODE_MASK] == "obeyed"
    yesterday = day_bit(NOW.date() - timedelta(days=1))
    today = day_bit(NOW.date())
    days = [mask & 0xFE for mask in masks[:-1]]  # the last write is the hand-back's
    assert days == [yesterday, today, yesterday]


def test_persist_step_fails_where_a_word_is_lost() -> None:
    inverter = FakeInverter()
    test, _found = _mask_test(inverter, Plant(inverter), lose_at=5)
    assert test.outcomes[MODE_PERSIST] == TABLE_LOST


def test_mask_steps_are_not_judged_on_a_full_battery() -> None:
    inverter = FakeInverter()
    test, _found = _mask_test(inverter, Plant(inverter), soc=95.0)
    assert test.outcomes[MODE_MASK] == "not_judgeable:soc_high" and inverter.writes == []


def test_mask_step_stopped_hands_back() -> None:
    inverter = FakeInverter()
    found = inverter.table()
    owner = _owner(inverter)
    test = MaskTest(owner, LP1, 1.5, 15.0, NOW)

    async def go() -> None:
        await test.async_step(NOW, NOW.date(), -0.8, 50.0, 3.0)
        assert owner.holds()
        await test.async_stop(NOW, "hardware_test_deadline")

    _run(go())
    assert test.done and inverter.table() == found
    assert test.outcomes[MODE_MASK] == "aborted:hardware_test_deadline"


# ---- the gate


def _passed_report() -> dict:
    return {"status": "passed", "modes": {m: {"outcome": "obeyed"} for m in ("hold", "discharge_house", "normal")}}


def test_tou_passed_by_firmware_only() -> None:
    passes = {"fw1": {"tou_mask": "obeyed", "tou_persist": "obeyed"}, "fw2": {"tou_mask": MASK_IGNORED}}
    assert gate.tou_passed(passes, "fw1")
    assert not gate.tou_passed(passes, "fw2")
    assert not gate.tou_passed(passes, "fw3")
    assert not gate.tou_passed(passes, None)


def test_tou_actions_need_every_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "allowed_actions", lambda report, options, **_kw: frozenset({ACTION_HOLD}))
    on = gate.Options(enabled=True, shadow_only=False, mode="max_profit")
    assert gate.tou_actions(None, on, tou_passed_here=True, sale_refused=None, sale_passed_here=True) == (
        frozenset({ACTION_GRID_CHARGE, ACTION_EXPORT_DISCHARGE}), None,
    )
    # The sale opens only on its own hardware test step.
    assert gate.tou_actions(None, on, tou_passed_here=True, sale_refused=None)[0] == frozenset({ACTION_GRID_CHARGE})
    assert gate.tou_actions(
        None, on, tou_passed_here=True, sale_refused="sale_needs_selling_first", sale_passed_here=True,
    )[0] == frozenset({ACTION_GRID_CHARGE})
    assert gate.tou_actions(None, on, tou_passed_here=False, sale_refused=None) == (frozenset(), "hardware_test_tou")
    assert gate.tou_actions(None, replace(on, shadow_only=True), tou_passed_here=True, sale_refused=None)[1] == (
        "control_off"
    )
    selfish = replace(on, mode="self_consumption")
    assert gate.tou_actions(None, selfish, tou_passed_here=True, sale_refused=None, sale_passed_here=True)[0] == frozenset(
        {ACTION_GRID_CHARGE}
    )
    monkeypatch.setattr(gate, "allowed_actions", lambda report, options, **_kw: frozenset())
    assert gate.tou_actions(None, on, tou_passed_here=True, sale_refused=None)[1] == "limits_not_passed"


def test_the_table_has_no_setting_of_its_own_and_an_old_stored_key_is_ignored() -> None:
    # An early build's opt-in, if a site stored it, is read by nothing and writable by nobody.
    key = "battery_control_deye_tou"
    assert key not in gate.WRITABLE and not gate.valid_change(key, True)
    stored = gate.Options.from_config({key: False, gate.CONF_ENABLED: True, gate.CONF_SHADOW_ONLY: False})
    assert stored == gate.Options.from_config({gate.CONF_ENABLED: True, gate.CONF_SHADOW_ONLY: False})
    assert not hasattr(stored, "deye_tou")


def test_sale_refusals() -> None:
    assert sale_refusal(LP3, 0, True) == "sale_unmapped_three_phase"
    assert sale_refusal(LP1, 1, True) == "sale_needs_selling_first"
    assert sale_refusal(LP1, 0, False) == "sale_needs_own_table"
    assert sale_refusal(LP1, 0, True) is None


def test_grid_charge_refusals() -> None:
    # Selling First sells every slot without the grid bit down to its target: what the plan bought would be sold.
    assert grid_charge_refusal(0) == "grid_charge_in_selling_first"
    assert grid_charge_refusal(None) == "work_mode_unread"
    assert grid_charge_refusal(1) is None and grid_charge_refusal(2) is None


# ---- the transport's answer


def test_words_from_the_services_answer() -> None:
    assert _words({"248": 3, "249": 0}, 248, 2) == {248: 3, 249: 0}
    assert _words({"response": {248: 70000}}, 248, 1) == {248: 70000 & 0xFFFF}
    with pytest.raises(TouIOError):
        _words({248: 1}, 248, 2)
    with pytest.raises(TouIOError):
        _words(None, 248, 1)


# ---- the hardware test's rows


def test_hardware_test_shows_the_time_of_use_steps() -> None:
    from custom_components.spotnav.hardware_test import battery_steps

    report = {"modes": {"hold": {"outcome": "obeyed"}, "tou_mask": {"outcome": MASK_IGNORED}}}
    rows = battery_steps(report, None, False)
    assert [row["step"] for row in rows][-2:] == ["tou_mask", "tou_persist"]
    assert rows[-2]["status"] == "failed" and rows[-2]["reason"] == "not_obeyed:tou_mask_ignored"
    assert "tou_mask" not in [row["step"] for row in battery_steps({"modes": {}}, None, False)]


# ---- the hardware test's sale step


def _selling_first(inverter: FakeInverter) -> None:
    """A single phase plant in Selling First with the owner's own table on: where a sale may run."""
    inverter.regs[LP1.work_mode] = 0
    inverter.regs[LP1.mask] = 0x01FF


def test_sale_step_passes_without_the_sell_flag_and_hands_back() -> None:
    inverter = FakeInverter()
    _selling_first(inverter)
    test, found = _mask_test(inverter, Plant(inverter))
    assert test.outcomes == {MODE_MASK: "obeyed", MODE_PERSIST: "obeyed", MODE_SALE: "obeyed"}
    assert test.sell_flag == "not_needed"
    assert inverter.table() == found
    assert not any(source & LP1.sell_bit for _address, values in inverter.writes
                   if _address == LP1.sources for source in values)


def test_sale_step_tells_when_the_sell_flag_is_needed() -> None:
    inverter = FakeInverter()
    _selling_first(inverter)
    test, found = _mask_test(inverter, Plant(inverter, sells_only_flagged=True))
    assert test.outcomes[MODE_SALE] == "obeyed" and test.sell_flag == "needed"
    assert inverter.table() == found


def test_sale_step_fails_by_name() -> None:
    for plant_kwargs, outcome in (
        ({"never_sells": True}, SALE_IGNORED),
        ({"sells_kw": 3.0}, SALE_OVER),
    ):
        inverter = FakeInverter()
        _selling_first(inverter)
        test, found = _mask_test(inverter, Plant(inverter, **plant_kwargs))
        assert test.outcomes[MODE_SALE] == outcome, plant_kwargs
        assert gate.mode_verdict(outcome) == "fail"
        assert inverter.table() == found


def test_sale_step_that_does_not_stop_fails() -> None:
    inverter = FakeInverter()
    _selling_first(inverter)

    class Stuck(Plant):
        def power_kw(self, when: datetime) -> float:
            table = self.inverter.table()
            if any(power == 1000 for power in table.powers):
                return -1.8  # sells on, whatever the mask says
            return super().power_kw(when)

    test, found = _mask_test(inverter, Stuck(inverter))
    assert test.outcomes[MODE_SALE] == SALE_NOT_STOPPED
    assert inverter.table() == found


def test_sale_step_is_not_judged_without_room() -> None:
    inverter = FakeInverter()
    _selling_first(inverter)
    test, _found = _mask_test(inverter, Plant(inverter), sale_cap=0.2)
    assert test.outcomes[MODE_SALE] == "not_judgeable:export_cap"
    inverter = FakeInverter()
    _selling_first(inverter)
    test, _found = _mask_test(inverter, Plant(inverter, soc=30.0), soc=30.0)
    assert test.outcomes[MODE_SALE] == "not_judgeable:soc_low"


def test_sale_slots_carry_the_sell_flag_only_where_it_was_needed() -> None:
    inverter = FakeInverter()
    items = [Window(ACTION_EXPORT_DISCHARGE, 17 * 60, 19 * 60, 30.0, 1.0, 2.0),
             Window(ACTION_GRID_CHARGE, 120, 300, 80.0, 3.0, 9.0)]
    plain = build(inverter.table(), LP1, items, LIMITS, NOW)
    flagged = build(inverter.table(), LP1, items, LIMITS, NOW, sell_bit=LP1.sell_bit)
    sale = plain.times.index(1700)
    assert not plain.sources[sale] & LP1.sell_bit and flagged.sources[sale] & LP1.sell_bit
    assert [s & LP1.sell_bit for i, s in enumerate(flagged.sources) if i != sale] == [0] * 5


def test_tou_sale_passed_by_firmware_only() -> None:
    passes = {"fw1": {MODE_SALE: "obeyed"}, "fw2": {MODE_SALE: SALE_IGNORED}}
    assert gate.tou_sale_passed(passes, "fw1")
    assert not gate.tou_sale_passed(passes, "fw2") and not gate.tou_sale_passed(passes, None)
