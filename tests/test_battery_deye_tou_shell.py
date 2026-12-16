"""The shell of a Deye's time-of-use table (`battery/control/tou.py`) on a stub of `BatteryControl` and a fake
inverter: what the plan writes and when, what is kept, the brake, another writer, the clock, the hand-back on every
way out, the battery's management while SpotNav owns the table, and the hardware test's time-of-use steps."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from custom_components.spotnav.battery import deye_tou, gate
from custom_components.spotnav.battery.commands import control_for
from custom_components.spotnav.battery.control.const import NEED_CONTROL_CODE
from custom_components.spotnav.battery.control.gate_record import GateRecord
from custom_components.spotnav.battery.control.report import Report
from custom_components.spotnav.battery.executor import HEADROOM_MARGIN_A
from custom_components.spotnav.core.electric import phase_volts
from custom_components.spotnav.planning.grid_voltage import stored_voltage_between_phases_v
from custom_components.spotnav.battery.control.tou import EMPTY_HAND_BACK_S, RESTORE_RETRIES_A_DAY, TouRun
from custom_components.spotnav.battery.deye_tou.owner import DAY_REGISTERS
from custom_components.spotnav.battery.deye_tou.mask_test import MODE_MASK, MODE_PERSIST
from custom_components.spotnav.battery.deye_tou.registers import LP1
from custom_components.spotnav.battery.facts import BatteryFacts, Management
from custom_components.spotnav.battery.plan_model import (
    ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE, ACTION_HOLD, ACTION_SELF_CONSUME,
)
from tests import battery_patch
from tests.test_battery_deye_tou import NOW, FakeInverter, Plant, _owner

FW = "1100-1101-1102"
PASSES = {FW: {MODE_MASK: "obeyed", MODE_PERSIST: "obeyed", "sale": "obeyed"}}


@dataclass
class Slot:
    start: datetime
    end: datetime
    action: str
    battery_kw: float
    soc_end_pct: float


class Plan:
    def __init__(self) -> None:
        self.plan: list[Slot] = []

    def may_sell(self, _now: datetime) -> bool:
        return True


class Shadow:
    def __init__(self) -> None:
        self.plan = Plan()


class Site:
    def __init__(self) -> None:
        self.battery_shadow = Shadow()
        self.config: dict[str, Any] = {}


class Host(TouRun):
    """What `TouRun` reads of `BatteryControl`."""

    def __init__(self, inverter: FakeInverter) -> None:
        self.hass = None  # type: ignore[assignment]
        self.site = Site()
        self.facts = BatteryFacts(brand="deye", soc_pct=50.0, power_kw=-0.8, reserve_soc_pct=10.0,
                                  rated_discharge_kw=5.0)
        self.hardware_report: dict[str, Any] | None = None
        self.opts = gate.Options(enabled=True, shadow_only=False, mode="max_profit")
        self.cap_kw = 3.0
        self.logged: list[dict[str, Any]] = []
        self.saves = 0
        self.verification = None
        self.trial = None
        self.waiting_for: str | None = None
        self._loaded = True
        self._stored: dict[str, Any] = {}
        self._tou_init()
        self.tou_owner = _owner(inverter)
        self.tou_passes = dict(PASSES)

    def options(self) -> gate.Options:
        return self.opts

    def control_report(self) -> None:
        return None

    def _grid_charge_cap_kw(self, _now: datetime, options: gate.Options, **_kw: Any) -> float:
        assert options.accept_ha_down is False  # never lifted for a slot that repeats
        return self.cap_kw

    def _export_cap_kw(self) -> float:
        return 4.0

    def _main_fuse_a(self) -> float:
        return 25.0

    def _log(self, events: Any) -> None:
        self.logged.extend(events)

    async def _async_save(self) -> None:
        self.saves += 1

    def _look_failed(self, kind: str) -> None:
        raise AssertionError(f"look failed: {kind}")


@pytest.fixture(autouse=True)
def _limits_passed(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    monkeypatch.setattr(gate, "allowed_actions", lambda report, options, **_kw: frozenset({ACTION_HOLD}))
    # The table runs since 3.1.0b2 (`deye_tou.DEYE_TOU_ENABLED`); the tests that check it held back (as in 3.1.0b1)
    # turn it off.
    monkeypatch.setattr(deye_tou, "DEYE_TOU_ENABLED", "held_back" not in request.node.name)


def _slot(hour: float, hours: float, action: str = ACTION_GRID_CHARGE, kw: float = 3.0, soc: float = 80.0) -> Slot:
    start = NOW.replace(hour=0, minute=0) + timedelta(hours=hour)
    return Slot(start, start + timedelta(hours=hours), action, kw, soc)


def _look(host: Host, inverter: FakeInverter, now: datetime) -> None:
    inverter.set_clock(now)
    host._tou_plant = None  # the header (and its clock) read at each look of the test
    asyncio.run(host._async_tou_look(now, host.opts))


def _setup(plan: list[Slot] | None = None) -> tuple[Host, FakeInverter]:
    inverter = FakeInverter()
    host = Host(inverter)
    host.site.battery_shadow.plan.plan = plan if plan is not None else [_slot(22, 2)]
    return host, inverter


def test_a_planned_grid_charge_takes_the_table_and_writes_it_once() -> None:
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    owner = host.tou_owner
    assert owner is not None and owner.holds() and owner.snapshot == found
    table = inverter.table()
    index = table.times.index(2200)
    assert table.sources[index] & 1 and table.socs[index] == 80 and table.grid_current == 51
    count = len(inverter.writes)
    # Looks within `READ_EVERY_S` and later ones with the same plan write nothing.
    for minutes in (1, 5, 30):
        _look(host, inverter, NOW + timedelta(minutes=minutes))
    assert len(inverter.writes) == count
    # A plan that moved a little is the one written.
    host.site.battery_shadow.plan.plan = [_slot(22.1, 1.9, soc=82.0)]
    _look(host, inverter, NOW + timedelta(minutes=40))
    assert len(inverter.writes) == count


def test_nothing_is_taken_without_the_gate_and_a_closed_gate_hands_back() -> None:
    host, inverter = _setup()
    host.tou_passes = {}
    _look(host, inverter, NOW)
    assert inverter.writes == [] and host.tou_reason == "hardware_test_tou"
    host.tou_passes = dict(PASSES)
    found = inverter.table()
    _look(host, inverter, NOW)
    assert host.tou_owner.holds()
    host.opts = replace(host.opts, enabled=False)
    _look(host, inverter, NOW + timedelta(minutes=1))
    assert not host.tou_owner.holds() and inverter.table() == found


def test_a_pass_on_another_firmware_opens_nothing() -> None:
    host, inverter = _setup()
    host.tou_passes = {"other": PASSES[FW]}
    _look(host, inverter, NOW)
    assert inverter.writes == []


def test_a_window_that_ended_is_cleared_without_moving_a_time_and_is_no_plan() -> None:
    host, inverter = _setup([_slot(15, 1), _slot(22, 2)])
    _look(host, inverter, NOW)
    written = inverter.table()
    plans = host.tou_owner.budget.plans
    host.site.battery_shadow.plan.plan = [_slot(22, 2)]
    _look(host, inverter, NOW.replace(hour=16, minute=1))
    table = inverter.table()
    assert table.times == written.times
    assert not table.sources[table.times.index(1500)] & 1
    assert host.tou_owner.budget.plans == plans


def test_without_windows_the_table_is_kept_neutral_then_handed_back() -> None:
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    host.site.battery_shadow.plan.plan = []
    later = NOW + timedelta(hours=1)
    _look(host, inverter, later)
    assert host.tou_owner.holds() and not any(source & 1 for source in inverter.table().sources)
    _look(host, inverter, later + timedelta(seconds=EMPTY_HAND_BACK_S - 120))
    assert host.tou_owner.holds()
    _look(host, inverter, later + timedelta(seconds=EMPTY_HAND_BACK_S + 60))
    assert not host.tou_owner.holds() and inverter.table() == found


def test_the_brake_lowers_the_grid_current_at_once_and_raises_it_only_later() -> None:
    host, inverter = _setup()
    _look(host, inverter, NOW)
    assert inverter.regs[LP1.grid_current] == 51
    host.cap_kw = 1.0  # a car began to charge
    _look(host, inverter, NOW + timedelta(seconds=10))
    assert inverter.regs[LP1.grid_current] == 17
    host.cap_kw = 3.0
    _look(host, inverter, NOW + timedelta(minutes=3))
    assert inverter.regs[LP1.grid_current] == 51
    host.cap_kw = 1.0
    _look(host, inverter, NOW + timedelta(minutes=4))
    host.cap_kw = 3.0
    _look(host, inverter, NOW + timedelta(minutes=7))
    assert inverter.regs[LP1.grid_current] == 17  # raised at most once in `RAISE_GAP_S`


def test_another_writer_is_given_up_and_never_written_over() -> None:
    host, inverter = _setup()
    _look(host, inverter, NOW)
    inverter.regs[LP1.socs + 1] = 99
    _look(host, inverter, NOW + timedelta(minutes=3))
    assert host.tou_owner.phase == "external" and inverter.regs[LP1.socs + 1] == 99
    count = len(inverter.writes)  # SpotNav's own untouched blocks were written back; nothing after
    asyncio.run(host._async_tou_hand_back("stop"))
    _look(host, inverter, NOW + timedelta(minutes=6))
    assert len(inverter.writes) == count and host.tou_reason == "external:table_changed"
    assert any(event["kind"] == "tou_external" for event in host.logged)


def test_a_work_mode_changed_by_the_owner_hands_the_owners_table_back_intact() -> None:
    """The owner switches the work mode in the Deye app while every word of the table is still SpotNav's: the table
    is handed back at once (nothing of another writer's stands in it), never left with SpotNav's grid charge slot,
    its two weekday bits and its current, to be adopted later as the owner's own table."""
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    assert host.tou_owner.holds() and inverter.table() != found
    inverter.regs[LP1.work_mode] = 2  # the owner, in the Deye app
    _look(host, inverter, NOW + timedelta(minutes=3))
    owner = host.tou_owner
    assert owner.phase == "idle" and inverter.table() == found
    assert inverter.table().mask == 0x0100 and inverter.table().grid_current == 40
    # Taken again later with the real table and the new work mode as found.
    _look(host, inverter, NOW + timedelta(minutes=6))
    assert owner.holds() and owner.snapshot == found and owner.found_work_mode == 2
    asyncio.run(host._async_tou_hand_back("stop"))
    assert inverter.table() == found


def test_a_table_that_reads_as_spotnavs_again_is_handed_back_never_forgotten() -> None:
    """Given up to another writer, who then set their change back: the table reads as SpotNav's own again. Ending the
    verdict (a person's "it was me", or two quiet days) hands the owner's table back rather than forgetting it, so
    the next take never snapshots SpotNav's own leftover as the owner's table."""
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    ours = inverter.regs[LP1.socs + 1]
    inverter.regs[LP1.socs + 1] = 99
    _look(host, inverter, NOW + timedelta(minutes=3))
    assert host.tou_owner.phase == "external"
    inverter.regs[LP1.socs + 1] = ours  # set back by the other writer
    assert host.tou_release_external(NOW + timedelta(minutes=4), "person") is True
    _look(host, inverter, NOW + timedelta(minutes=5))
    assert host.tou_owner.phase == "idle" and inverter.table() == found
    host.site.battery_shadow.plan.plan = []
    _look(host, inverter, NOW + timedelta(minutes=8))
    assert inverter.table() == found


def test_another_writers_change_hands_back_spotnavs_untouched_blocks_and_logs_the_owners_table(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The owner changes one SoC in the app while SpotNav owns the table: the block they touched is theirs, but
    SpotNav's grid bits, grid charge current, max sell and two-weekday mask, which they did not touch, are handed
    back at once rather than left to recur every week and be adopted later as the owner's."""
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    assert inverter.table().mask != found.mask and inverter.table().grid_current != found.grid_current
    inverter.regs[LP1.socs + 1] = 99  # the owner, in the Deye app
    theirs_socs = inverter.table().socs
    _look(host, inverter, NOW + timedelta(minutes=3))
    table = inverter.table()
    assert host.tou_owner.phase == "external"
    assert table.sources == found.sources and table.grid_current == found.grid_current
    assert table.max_sell == found.max_sell and table.mask == found.mask
    assert table.socs == theirs_socs  # the block they touched: nothing written over it
    assert str(found.as_dict()) in caplog.text  # the owner's table as found, to set by hand


def test_a_block_the_other_writer_touched_is_never_written_over() -> None:
    host, inverter = _setup()
    _look(host, inverter, NOW)
    inverter.regs[LP1.mask] = 0x01FF  # the owner turned the table on for every day
    inverter.regs[LP1.socs + 1] = 99
    _look(host, inverter, NOW + timedelta(minutes=3))
    assert host.tou_owner.phase == "external"
    assert inverter.regs[LP1.mask] == 0x01FF and inverter.regs[LP1.socs + 1] == 99
    count = len(inverter.writes)
    _look(host, inverter, NOW + timedelta(minutes=6))
    asyncio.run(host._async_tou_hand_back("stop"))
    assert len(inverter.writes) == count


def test_a_clock_off_hands_back() -> None:
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    later = NOW + timedelta(minutes=3)
    inverter.set_clock(later + timedelta(minutes=9))
    host._tou_plant = None
    asyncio.run(host._async_tou_look(later, host.opts))
    assert not host.tou_owner.holds() and host.tou_reason == "clock_off" and inverter.table() == found


def test_readings_lost_hand_back_after_the_stale_time() -> None:
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    inverter.fail_reads = True
    _look(host, inverter, NOW + timedelta(minutes=3))
    assert host.tou_owner.holds() and host.tou_owner.phase == "owning"
    _look(host, inverter, NOW + timedelta(minutes=14))
    # The header unread too: the hand-back tried on the stored family's map; its own read fails: held, stored.
    assert host.tou_owner.phase == "restore_failed"
    inverter.fail_reads = False
    _look(host, inverter, NOW + timedelta(minutes=15))
    assert host.tou_owner.phase == "restore_failed"  # tried again each `READ_EVERY_S`, nothing else written
    _look(host, inverter, NOW + timedelta(minutes=17))
    # Readings back: the hand-back that failed is tried again before anything else is written.
    assert not host.tou_owner.holds() and inverter.table() == found


def test_a_failed_hand_back_is_tried_again_at_later_looks() -> None:
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    inverter.fail_writes = True
    host.opts = replace(host.opts, enabled=False)
    _look(host, inverter, NOW + timedelta(minutes=1))
    assert host.tou_owner.phase == "restore_failed"
    host.opts = replace(host.opts, enabled=True)
    inverter.fail_writes = False
    count = len(inverter.writes)
    _look(host, inverter, NOW + timedelta(minutes=1, seconds=30))
    assert len(inverter.writes) == count  # at most each `READ_EVERY_S`
    _look(host, inverter, NOW + timedelta(minutes=4))
    assert not host.tou_owner.holds() and inverter.table() == found
    assert any(event["kind"] == "tou_handed_back" for event in host.logged)


def test_a_hand_back_that_does_not_read_back_is_retried_with_growing_gaps_and_a_cap_a_day(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A word the inverter does not keep as written (a firmware that clamps it): the hand-back is tried again after
    2 min, 10 min, then hourly, at most `RESTORE_RETRIES_A_DAY` times a day and inside the day's write budget, then
    left for the day with the table to set by hand in the log: never every two minutes for ever on the same cells."""
    host, inverter = _setup()
    _look(host, inverter, NOW)
    inverter.drop.add(LP1.mask)
    host.opts = replace(host.opts, enabled=False)
    _look(host, inverter, NOW + timedelta(minutes=1))
    owner = host.tou_owner
    assert owner.phase == "restore_failed"
    tries = [NOW + timedelta(minutes=1)]
    count = len([w for w in inverter.writes if w[0] == LP1.mask])
    minute = 1
    while minute < 9 * 60 + 50:  # until just before midnight
        minute += 2
        _look(host, inverter, NOW + timedelta(minutes=minute))
        now_count = len([w for w in inverter.writes if w[0] == LP1.mask])
        if now_count != count:
            tries.append(NOW + timedelta(minutes=minute))
            count = now_count
    gaps = [(later - earlier).total_seconds() for earlier, later in zip(tries, tries[1:])]
    assert len(tries) == 1 + RESTORE_RETRIES_A_DAY
    assert gaps[0] >= 120 and gaps[1] >= 600 and all(gap >= 3600 for gap in gaps[2:])
    assert owner.phase == "restore_failed" and owner.budget.registers <= DAY_REGISTERS
    assert "not tried again today" in caplog.text
    # The next day it is tried again; once the word is kept it goes through.
    inverter.drop.clear()
    tomorrow = (NOW + timedelta(days=1)).replace(hour=1, minute=0)
    _look(host, inverter, tomorrow)
    assert not owner.holds()


def test_a_hand_back_that_cannot_reach_the_inverter_keeps_the_short_interval() -> None:
    """A read or write that does not reach the inverter writes no flash: tried again each `READ_EVERY_S`, no cap."""
    host, inverter = _setup()
    _look(host, inverter, NOW)
    inverter.fail_writes = True
    host.opts = replace(host.opts, enabled=False)
    _look(host, inverter, NOW + timedelta(minutes=1))
    assert host.tou_owner.phase == "restore_failed"
    attempts = 0
    for step in range(1, 30):
        before = len(host.logged)
        _look(host, inverter, NOW + timedelta(minutes=1 + 2 * step))
        attempts += any(event["kind"] == "tou_restore_failed" for event in host.logged[before:])
    assert attempts == 29


def test_looks_that_keep_failing_hand_the_table_back(monkeypatch: pytest.MonkeyPatch) -> None:
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    failures: list[str] = []
    host._look_failed = failures.append  # type: ignore[method-assign]

    def broken(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("a bug")

    monkeypatch.setattr(host, "_tou_steps", broken)
    for minutes in (3, 6):
        _look(host, inverter, NOW + timedelta(minutes=minutes))
        assert host.tou_owner.holds()
    _look(host, inverter, NOW + timedelta(minutes=9))
    assert not host.tou_owner.holds() and inverter.table() == found
    assert failures.count("deye_tou") == 3


def test_a_routine_check_waiting_for_the_table_has_it_handed_back_and_not_taken_again() -> None:
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    assert host.tou_owner.holds()
    host.waiting_for = "time_of_use"
    _look(host, inverter, NOW + timedelta(minutes=3))
    assert not host.tou_owner.holds() and inverter.table() == found
    count = len(inverter.writes)
    _look(host, inverter, NOW + timedelta(minutes=6))
    assert len(inverter.writes) == count


def test_a_stop_hands_back() -> None:
    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    asyncio.run(host._async_tou_hand_back("unload"))
    assert not host.tou_owner.holds() and inverter.table() == found


def test_no_grid_charge_while_the_owners_grid_switch_is_off() -> None:
    host, inverter = _setup()
    inverter.regs[LP1.grid_switch] = 0
    _look(host, inverter, NOW)
    assert inverter.writes == [] and host.tou_reason == "grid_charge_switch_off"


def test_no_grid_charge_in_selling_first() -> None:
    """Selling First sells every slot without the grid bit down to its target: the owner's slots (or the floor)
    after SpotNav's charge would sell what the plan just bought. No take, and the plan plans no grid charge here."""
    host, inverter = _setup()
    inverter.regs[LP1.work_mode] = 0
    inverter.regs[LP1.mask] = 0x01FF  # the owner's own table on, as a sale needs
    _look(host, inverter, NOW)
    assert inverter.writes == [] and not host.tou_owner.holds()
    assert host.tou_reason == "grid_charge_in_selling_first"
    host._tou_plant = asyncio.run(host.tou_owner.async_plant())
    assert host._tou_plan_cap(NOW) is None
    # A zero-export mode: the charge runs, and the plan may plan one.
    inverter.regs[LP1.work_mode] = 1
    _look(host, inverter, NOW + timedelta(hours=2))
    assert host.tou_owner.holds()
    assert host._tou_plan_cap(NOW) == 3.0


def test_the_plan_learns_the_work_mode_before_it_plans_a_grid_charge() -> None:
    host, inverter = _setup([])
    _look(host, inverter, NOW)
    assert host.tou_reason == "no_windows" and inverter.writes == []
    host._tou_plant = asyncio.run(host.tou_owner.async_plant())
    assert host._tou_plan_cap(NOW) == 3.0  # read without a window: a zero-export mode
    inverter.regs[LP1.work_mode] = 0
    _look(host, inverter, NOW + timedelta(minutes=10))
    assert host._tou_plan_cap(NOW) == 3.0  # read again only each hour
    _look(host, inverter, NOW + timedelta(hours=1, minutes=1))
    assert host._tou_plan_cap(NOW) is None


def test_a_table_given_up_to_another_writer_is_taken_again_after_two_quiet_days() -> None:
    host, inverter = _setup()
    _look(host, inverter, NOW)
    inverter.regs[LP1.socs + 1] = 99  # the vendor app
    _look(host, inverter, NOW + timedelta(minutes=3))
    assert host.tou_owner.phase == "external"
    theirs = inverter.table()
    count = len(inverter.writes)
    _look(host, inverter, NOW + timedelta(hours=30))
    assert host.tou_owner.phase == "external"
    inverter.regs[LP1.socs + 2] = 98  # changed again: the quiet starts over
    later = NOW + timedelta(hours=40)
    _look(host, inverter, later)
    _look(host, inverter, later + timedelta(hours=47))
    assert host.tou_owner.phase == "external" and len(inverter.writes) == count
    _look(host, inverter, later + timedelta(hours=49))
    assert host.tou_owner.phase == "idle"
    assert any(event["kind"] == "tou_external_ended" for event in host.logged)
    # Taken again with what reads now as the owner's table.
    theirs = inverter.table()
    again = later + timedelta(hours=50)
    host.site.battery_shadow.plan.plan = [Slot(again + timedelta(hours=2), again + timedelta(hours=4),
                                               ACTION_GRID_CHARGE, 3.0, 80.0)]
    _look(host, inverter, again)
    assert host.tou_owner.holds() and host.tou_owner.snapshot == theirs


def test_a_person_may_end_the_other_writers_verdict() -> None:
    host, inverter = _setup()
    _look(host, inverter, NOW)
    inverter.regs[LP1.socs + 1] = 99
    _look(host, inverter, NOW + timedelta(minutes=3))
    assert host.tou_release_external(NOW + timedelta(minutes=4), "person") is True
    assert host.tou_release_external(NOW, "person") is False  # one ending at a time
    host.site.battery_shadow.plan.plan = []
    _look(host, inverter, NOW + timedelta(minutes=5))  # ended at the table's next look
    assert host.tou_owner.phase == "idle" and host.tou_release_external(NOW, "person") is False


def test_the_tables_look_holds_its_own_lock_not_the_batterys() -> None:
    """The table's paced writes (`owner.WRITE_GAP_S` each) run under the table's lock in their own task: a stop
    waits for a sequence under way, never interleaves with it, and the battery's own lock is free meanwhile."""
    host, inverter = _setup()
    order: list[str] = []
    gate_open = asyncio.Event()

    async def slow_sleep(_s: float) -> None:
        order.append("gap")
        await gate_open.wait()

    host.tou_owner._sleep = slow_sleep  # type: ignore[attr-defined]
    found = inverter.table()

    async def go() -> None:
        inverter.set_clock(NOW)
        look = asyncio.ensure_future(host._async_tou_look(NOW, host.opts))
        await asyncio.sleep(0)
        while "gap" not in order:
            await asyncio.sleep(0)
        assert host._tou_lock.locked()
        stop = asyncio.ensure_future(host._async_tou_hand_back("stop"))
        await asyncio.sleep(0)
        assert not stop.done()  # waits for the sequence under way
        order.append("stop_waits")
        gate_open.set()
        await look
        await stop

    asyncio.run(go())
    assert order[:2] == ["gap", "stop_waits"]
    assert not host.tou_owner.holds() and inverter.table() == found


def test_a_sale_needs_selling_first_and_the_owners_own_table() -> None:
    host, inverter = _setup([_slot(18, 1, ACTION_EXPORT_DISCHARGE, 2.0, 30.0)])
    _look(host, inverter, NOW)
    assert inverter.writes == [] and host.tou_reason == "sale_needs_selling_first"
    inverter.regs[LP1.work_mode] = 0
    inverter.regs[LP1.mask] = 0x01FF
    _look(host, inverter, NOW + timedelta(minutes=1))
    table = inverter.table()
    index = table.times.index(1800)
    assert table.powers[index] == 2000 and table.socs[index] == 30
    volts = phase_volts(stored_voltage_between_phases_v({}))
    assert table.max_sell == int((25.0 - HEADROOM_MARGIN_A) * volts) < 8000


def test_self_consumption_and_holds_are_no_windows() -> None:
    host, inverter = _setup([_slot(18, 1, ACTION_HOLD), _slot(19, 1, ACTION_SELF_CONSUME)])
    _look(host, inverter, NOW)
    assert inverter.writes == [] and host.tou_reason == "no_windows"


def test_spotnavs_own_table_is_not_the_owners_schedule() -> None:
    host, inverter = _setup()
    managed = BatteryFacts(brand="deye", management=Management("self_managed", "time of use:Wednesday"))
    assert host._tou_facts(managed).management.state == "self_managed"
    _look(host, inverter, NOW)
    assert host._tou_facts(managed).management.state == "free"
    both = replace(managed, management=Management("self_managed", "time of use:Week, other:x"))
    assert host._tou_facts(both).management.state == "self_managed"


def test_the_state_is_kept_and_read_back() -> None:
    host, inverter = _setup()
    _look(host, inverter, NOW)
    data = host._tou_data()
    again = Host(inverter)
    again.tou_owner = None
    again._tou_load(data)
    assert again._tou_holds() and again.tou_passes == host.tou_passes
    assert [w.start for w in again._tou_applied] == [w.start for w in host._tou_applied]


def test_the_hardware_tests_time_of_use_steps_run_after_the_battery_steps() -> None:
    host, inverter = _setup()
    host.tou_passes = {}
    host.hardware_report = {"modes": {"hold": {"outcome": "obeyed"}}}
    host._tou_test_due = True
    plant = Plant(inverter)
    found = inverter.table()
    now = NOW
    for _ in range(200):
        host.facts = replace(host.facts, power_kw=plant.power_kw(now))
        _look(host, inverter, now)
        if not host.tou_test_running():
            break
        assert host.tou_test_mode() in (MODE_MASK, MODE_PERSIST, "sale")
        now += timedelta(seconds=10)
    assert not host.tou_test_running()
    assert host.hardware_report["modes"][MODE_MASK] == {"outcome": "obeyed"}
    assert host.hardware_report["modes"]["hold"] == {"outcome": "obeyed"}
    assert gate.tou_passed(host.tou_passes, FW)
    assert inverter.table() == found and not host.tou_owner.holds()


def test_a_stopped_hardware_test_hands_the_table_back() -> None:
    host, inverter = _setup()
    host.tou_passes = {}
    host._tou_test_due = True
    found = inverter.table()
    _look(host, inverter, NOW)
    _look(host, inverter, NOW + timedelta(seconds=10))
    assert host.tou_owner.holds()
    asyncio.run(host._async_tou_test_end(NOW + timedelta(seconds=20), "hardware_test_deadline"))
    assert not host.tou_test_running() and inverter.table() == found
    assert host.tou_passes == {}
    assert host.hardware_report["modes"][MODE_MASK] == {"outcome": "aborted:hardware_test_deadline"}


def test_the_plan_plans_a_grid_charge_only_where_the_table_may_run_one() -> None:
    host, inverter = _setup()
    assert host._tou_plan_cap(NOW) is None  # the plant not read yet
    _look(host, inverter, NOW)
    host._tou_plant = asyncio.run(host.tou_owner.async_plant())
    assert host._tou_plan_cap(NOW) == 3.0
    host.cap_kw = 0.2
    assert host._tou_plan_cap(NOW) == 0.0  # under the least rate: none
    host.tou_passes = {}
    assert host._tou_plan_cap(NOW) is None


def test_a_plant_whose_table_is_not_mapped_skips_the_time_of_use_steps() -> None:
    inverter = FakeInverter(device_type=0x0006)  # HV three phase
    host = Host(inverter)
    host.hardware_report = {"modes": {}}
    host._tou_test_due = True
    _look(host, inverter, NOW)
    assert not host.tou_test_running() and inverter.writes == []
    assert host.hardware_report["modes"][MODE_MASK] == {"outcome": "not_applicable:hv_three_phase"}
    from custom_components.spotnav.hardware_test import battery_steps

    rows = battery_steps(host.hardware_report, None, False)
    assert [row["status"] for row in rows if row["step"].startswith("tou_")] == ["skipped", "skipped"]


def test_a_sale_waits_for_its_own_hardware_test_step() -> None:
    host, inverter = _setup([_slot(18, 1, ACTION_EXPORT_DISCHARGE, 2.0, 30.0)])
    inverter.regs[LP1.work_mode] = 0
    inverter.regs[LP1.mask] = 0x01FF
    host.tou_passes = {FW: {MODE_MASK: "obeyed", MODE_PERSIST: "obeyed"}}
    _look(host, inverter, NOW)
    assert inverter.writes == [] and host.tou_reason == "no_windows"
    host.tou_passes = {FW: {MODE_MASK: "obeyed", MODE_PERSIST: "obeyed", "sale": "obeyed", "sell_flag": "needed"}}
    _look(host, inverter, NOW + timedelta(minutes=1))
    table = inverter.table()
    assert table.sources[table.times.index(1800)] & LP1.sell_bit


# ---- the control code


class CodedHost(Host):
    """`Host` with the real gate of a recipe that waits for a person's hardware test and the developer's control
    code (`Report.options`, `GateRecord.hardware_test_due`): Deye is such a recipe."""

    def __init__(self, inverter: FakeInverter, *, code: bool) -> None:
        super().__init__(inverter)
        self.hardware_brands = ["deye"]
        self.control_codes = {"deye": {"entered_at": NOW.isoformat()}} if code else {}
        self.hardware_failed: list[str] = []
        self.reports: dict[str, Any] = {}

    def options(self) -> gate.Options:
        return Report.options(self)  # type: ignore[arg-type]

    def hardware_test_due(self) -> str | None:
        return GateRecord.hardware_test_due(self)  # type: ignore[arg-type]

    def _modes_unshown(self, _control: Any) -> frozenset[str]:
        return frozenset()  # the person's test passed with every kind of command the recipe has

    def _stored_options(self) -> gate.Options:
        return self.opts

    def _gated_control(self) -> Any:
        control = control_for("deye")
        assert control is not None and control.hardware_test_first and not control.field_tested
        return control

    def firmware_key(self) -> str:
        return "deye|fw"

    def recipe_blocked(self) -> bool:
        return False

    def integration_blocks(self) -> bool:
        return False


def _coded_look(host: CodedHost, inverter: FakeInverter, now: datetime) -> None:
    inverter.set_clock(now)
    host._tou_plant = None
    asyncio.run(host._async_tou_look(now, host.options()))


def test_no_time_of_use_write_without_the_control_code() -> None:
    from tools.battery_codes import GATED_BRANDS

    assert "deye" in GATED_BRANDS
    for plan in ([_slot(22, 2)], [_slot(18, 1, ACTION_EXPORT_DISCHARGE, 2.0, 30.0)]):
        inverter = FakeInverter()
        # Selling First for the sale; a grid charge runs only outside it (`grid_charge_refusal`).
        inverter.regs[LP1.work_mode] = 0 if plan[0].action == ACTION_EXPORT_DISCHARGE else 1
        inverter.regs[LP1.mask] = 0x01FF
        host = CodedHost(inverter, code=False)
        host.site.battery_shadow.plan.plan = plan
        assert host.hardware_test_due() == NEED_CONTROL_CODE
        assert host.options().writes is False  # shadow only while the code is missing, whatever is stored
        for minutes in range(0, 30, 3):
            _coded_look(host, inverter, NOW + timedelta(minutes=minutes))
        assert inverter.writes == [] and host.tou_reason == "control_off"
        host._tou_plant = asyncio.run(host.tou_owner.async_plant())
        assert host._tou_plan_cap(NOW) is None  # nor does the plan plan a grid charge for the table
        # The code entered: the same plant writes its table.
        host.control_codes = {"deye": {"entered_at": NOW.isoformat()}}
        _coded_look(host, inverter, NOW + timedelta(hours=1))
        assert inverter.writes and host.tou_owner.holds()


# --- held back (`deye_tou.DEYE_TOU_ENABLED` off, as shipped in 3.1.0b1) ------------------------------------------------


def test_held_back_a_planned_grid_charge_reads_and_writes_nothing() -> None:
    assert deye_tou.DEYE_TOU_ENABLED is False
    host, inverter = _setup()
    _look(host, inverter, NOW)
    assert inverter.writes == [] and not host.tou_owner.holds() and host.logged == []
    assert host._tou_plan_cap(NOW) is None and not host._tou_test_wanted()
    host._tou_after_battery_steps(True)
    assert not host.tou_test_running() and host.hardware_test_tou_s() is None


def test_held_back_a_stored_owner_writes_nothing_not_even_the_hand_back(caplog: pytest.LogCaptureFixture) -> None:
    host, inverter = _setup()
    host.tou_owner = None
    host._tou_stored = {"phase": "owning"}
    _look(host, inverter, NOW)
    asyncio.run(host._async_tou_hand_back("stopped"))
    _look(host, inverter, NOW + timedelta(minutes=5))
    assert inverter.writes == [] and not host._tou_holds()
    assert host.tou_owner is None and host._tou_stored == {"phase": "owning"}
    assert sum("held back" in record.getMessage() for record in caplog.records) == 1


def test_a_removed_site_hands_the_table_back_and_keeps_its_copy_until_then(monkeypatch: pytest.MonkeyPatch) -> None:
    """A site deleted while SpotNav still holds the table (its unload's hand-back failed): the copy of the owner's
    table is the only one, so the store stays until the hand-back on removal has written it back."""
    from custom_components.spotnav.battery.control import tou as tou_module
    from custom_components.spotnav.battery.deye_tou import owner as owner_module

    host, inverter = _setup()
    found = inverter.table()
    _look(host, inverter, NOW)
    data: dict[str, Any] = {"deye_tou": host._tou_data()}
    battery_patch.patch(monkeypatch, "plant_entity_id", lambda *_a: "sensor.deye_soc")
    battery_patch.patch(monkeypatch, "solarman_device", lambda _hass, _entity: ("device", None))
    battery_patch.patch(monkeypatch, "SolarmanTransport", lambda _hass, _device: inverter)
    monkeypatch.setattr(owner_module, "WRITE_GAP_S", 0.0)
    inverter.fail_writes = True
    assert asyncio.run(tou_module.async_tou_hand_back_stored(None, {}, data)) is True  # type: ignore[arg-type]
    assert data["deye_tou"]["owner"]["phase"] == "restore_failed" and data["deye_tou"]["owner"]["snapshot"]
    inverter.fail_writes = False
    assert asyncio.run(tou_module.async_tou_hand_back_stored(None, {}, data)) is False  # type: ignore[arg-type]
    assert inverter.table() == found and data["deye_tou"]["owner"]["phase"] == "idle"
    # Nothing held: nothing to keep.
    assert asyncio.run(tou_module.async_tou_hand_back_stored(None, {}, {"deye_tou": None})) is False  # type: ignore[arg-type]


def test_the_switch_is_on_and_a_plant_tested_before_the_table_writes_nothing_to_it_until_a_persons_test() -> None:
    """A Deye whose person's hardware test passed before the table existed (hold and house): those run on, but the
    table's grid charge and sale stay closed (no take, no plan cap) until a person's test runs its time-of-use steps on
    this firmware. The unattended routine never runs them: they follow only a person's test's battery steps."""
    from custom_components.spotnav.battery.commands import DEYE_CONTROL, RECIPE_EXTRAS  # noqa: PLC0415
    from custom_components.spotnav.battery.verify import supported_modes  # noqa: PLC0415

    assert "deye" in RECIPE_EXTRAS and DEYE_CONTROL.recipe_rev == 3
    # The table adds no kind of command to the recipe itself: its own steps are its gate (`gate.tou_actions`).
    assert supported_modes(DEYE_CONTROL) & {"charge", "sale"} == frozenset()
    host, inverter = _setup([_slot(22, 2), _slot(18, 1, ACTION_EXPORT_DISCHARGE, 2.0, 30.0)])
    host.tou_passes = {}
    for minutes in range(0, 30, 3):
        _look(host, inverter, NOW + timedelta(minutes=minutes))
    host._tou_plant = asyncio.run(host.tou_owner.async_plant())
    assert inverter.writes == [] and host._tou_plan_cap(NOW) is None and host.tou_reason == "hardware_test_tou"
    host._tou_after_battery_steps(False)
    assert not host.tou_test_running()
