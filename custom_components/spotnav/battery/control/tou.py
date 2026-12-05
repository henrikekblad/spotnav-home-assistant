"""A Deye's time-of-use table run by the plan (`battery/deye_tou/`): each look, after the limits recipe's own step,
the windows the plan wants are written or the table handed back; the hardware test's time-of-use steps after its
battery steps; the hand-back on every stop. Only for a plant whose brand is `deye`, and only what `gate.tou_actions`
allows."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from homeassistant.util import dt as dt_util

from ...core.electric import phase_volts
from ...planning.grid_voltage import stored_voltage_between_phases_v
from .. import deye_tou, gate
from ..adapters import DEYE
from ..deye_tou import CLOCK_MAX_S, READ_EVERY_S, STALE_S, TEST_KW, grid_charge_refusal, sale_refusal
from ..deye_tou.mask_test import MODE_MASK, MODE_PERSIST, TOTAL_S, MaskTest
from ..deye_tou.owner import Plant, TouIOError, TouOwner, TouWriteNotTaken
from ..deye_tou.registers import LP1, LP3, TouMap
from ..deye_tou.table import MASK_ON, Reading, Table, clock_of
from ..deye_tou.transport import SolarmanTransport, solarman_device
from ..deye_tou.windows import Limits, PlanStep, Window, build, charge_current_a, windows
from ..executor import HEADROOM_MARGIN_A
from ..facts import BatteryFacts, Management
from ..plan_model import ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE
from ..runtime import plant_entity_id
from .const import LOOK_WAIT_S

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ...site.site_capacity_controller import SiteCapacityController

_LOGGER = logging.getLogger(__package__)

#: How often the header (device type, firmware, clock) is read while nothing is owned (s).
HEADER_EVERY_S: Final = 3600.0
#: A window moved by less than this (minutes) or a target by less than `SIMILAR_PCT` is the one written.
SIMILAR_MIN: Final = 15
SIMILAR_PCT: Final = 5.0
#: A grid charge current is raised again (never lowered: the brake is at once) by at least this (A), at most once in
#: `RAISE_GAP_S`.
RAISE_MIN_A: Final = 3
RAISE_GAP_S: Final = 1800.0
#: The mode rule's label of the Deye adapter (`adapters.DEYE`): SpotNav's own table on is not the owner's schedule.
TOU_RULE: Final = "time of use"
#: How long an owned table is kept neutral without a window before it is handed back (s).
EMPTY_HAND_BACK_S: Final = 26 * 3600.0
#: Looks of the table in a row that fail (an error, not a read) before what is held is handed back.
FAILED_LOOKS_HAND_BACK: Final = 3
#: How long a table given up to another writer (`external`) must read unchanged before SpotNav may take it again,
#: as the owner's table then (s): past the two days SpotNav's own last mask runs, with no other writer seen since.
EXTERNAL_QUIET_S: Final = 48 * 3600.0
#: The gaps before each retry of a hand-back that did not read back (s): the last one repeats. A read or write that
#: did not reach the inverter writes no flash and is tried again each `READ_EVERY_S` instead.
RESTORE_RETRY_S: Final = (120.0, 600.0, 3600.0)
#: Retries a day (by Home Assistant's date) of a hand-back that did not read back; then none until the next day.
RESTORE_RETRIES_A_DAY: Final = 6
#: The maps by family, for a hand-back while the header cannot be read (the family is stored with the snapshot).
MAPS: Final = {tou_map.family: tou_map for tou_map in (LP1, LP3)}


def _similar(old: Window, new: Window) -> bool:
    return (
        old.kind == new.kind and abs(old.start - new.start) <= SIMILAR_MIN and abs(old.end - new.end) <= SIMILAR_MIN
        and abs(old.soc_pct - new.soc_pct) <= SIMILAR_PCT
    )


def _window_rows(items: list[Window]) -> list[list[Any]]:
    return [[item.kind, item.start, item.end, item.soc_pct, item.kw, item.energy_kwh] for item in items]


def _windows_from(rows: Any) -> list[Window]:
    out: list[Window] = []
    for row in rows if isinstance(rows, list) else ():
        try:
            kind, start, end, soc, kw, energy = row
            out.append(Window(str(kind), int(start), int(end), float(soc), float(kw), float(energy)))
        except (TypeError, ValueError):
            continue
    return out


class TouRun:
    """The time-of-use table's shell. A mixin of `BatteryControl`, on its state."""

    hass: HomeAssistant
    facts: BatteryFacts
    hardware_report: dict[str, Any] | None

    if TYPE_CHECKING:
        # `BatteryControl`'s own, which this mixin works on (seen by the type checker only).
        site: SiteCapacityController

        async def _async_save(self) -> None: ...
        def _grid_charge_cap_kw(
            self, now: datetime, options: gate.Options, *, peaks: Any = True, held_off: bool = False,
            no_cars: bool = False,
        ) -> float | None: ...
        def _export_cap_kw(self) -> float: ...
        def _main_fuse_a(self) -> float | None: ...
        def _look_failed(self, kind: str) -> None: ...
        def control_report(self) -> Mapping[str, Any] | None: ...
        def _log(self, events: Any) -> None: ...
        def options(self) -> gate.Options: ...
        verification: Any
        trial: Any
        waiting_for: str | None
        _loaded: bool
        _stored: dict[str, Any]

    # ---- state

    def _tou_init(self) -> None:
        self.tou_owner: TouOwner | None = None
        self._tou_stored: Any = None
        self.tou_passes: dict[str, dict[str, str]] = {}
        self.tou_test: MaskTest | None = None
        self._tou_test_due = False
        self._tou_applied: list[Window] = []
        self._tou_plant: Plant | None = None
        self._tou_plant_at: datetime | None = None
        self._tou_read_at: datetime | None = None
        self._tou_fail_since: datetime | None = None
        self._tou_raised_at: datetime | None = None
        self._tou_empty_since: datetime | None = None
        self.tou_reason: str | None = None
        self._tou_held_logged = False
        #: Every read or write of the table is made under this lock, never under the battery's own (`_lock`): its
        #: writes wait `owner.WRITE_GAP_S` each, and the battery's looks and the fuse's must go on meanwhile. The look
        #: of the table runs as its own task (`_tou_kick`).
        self._tou_lock = asyncio.Lock()
        self._tou_task: asyncio.Task[None] | None = None
        self._tou_failed_looks = 0
        self._tou_retry_at: datetime | None = None
        self._tou_restore_told = False
        #: Retries today of a hand-back that did not read back (`RESTORE_RETRIES_A_DAY`), and their day.
        self._tou_retries = 0
        self._tou_retries_day: str | None = None
        self._tou_retries_told = False
        self._tou_mode_at: datetime | None = None
        #: A table given up to another writer, as last read, and since when it reads so (`EXTERNAL_QUIET_S`).
        self._tou_external_table: Table | None = None
        self._tou_external_since: datetime | None = None
        #: Why the verdict of another writer ended (`tou_release_external`), ended at the table's next look.
        self._tou_release_due: str | None = None

    def _tou_enabled(self) -> bool:
        """Whether the time-of-use table runs in this release (`deye_tou.DEYE_TOU_ENABLED`). Held back, a stored owner
        that still holds the table is left as it is: nothing is written, not even the hand-back (the weekday mask
        lapses on the inverter by itself), and this is logged once."""
        if deye_tou.DEYE_TOU_ENABLED:
            return True
        stored = self._tou_stored
        if (
            not self._tou_held_logged and isinstance(stored, Mapping)
            and stored.get("phase") in ("owning", "restore_failed")
        ):
            self._tou_held_logged = True
            _LOGGER.warning(
                "SpotNav battery control: a stored Deye time-of-use state (%s) was found, but the time-of-use table is"
                " held back in this release; nothing is written to it", stored.get("phase"),
            )
        return False

    def _tou_data(self) -> dict[str, Any] | None:
        """What the store keeps (`status._data`); before the store was read, what it held."""
        if not self._loaded:
            stored = self._stored.get("deye_tou")
            return dict(stored) if isinstance(stored, Mapping) else None
        owner = self.tou_owner
        data = owner.as_dict() if owner is not None else self._tou_stored
        if data is None and not self.tou_passes:
            return None
        return {"owner": data, "passes": dict(self.tou_passes), "applied": _window_rows(self._tou_applied)}

    def _tou_load(self, data: Any) -> None:
        if not isinstance(data, Mapping):
            return
        passes = data.get("passes")
        self.tou_passes = {
            str(firmware): {str(mode): str(outcome) for mode, outcome in row.items()}
            for firmware, row in passes.items() if isinstance(row, Mapping)
        } if isinstance(passes, Mapping) else {}
        self._tou_stored = data.get("owner")
        self._tou_applied = _windows_from(data.get("applied"))

    def _tou_owner(self) -> TouOwner | None:
        """The owner, made on the plant's `solarman` device (`None`, with `tou_reason`, where there is none)."""
        if self.tou_owner is not None:
            return self.tou_owner
        entity_id = plant_entity_id(self.hass, self.site.config, DEYE.facts["soc"])
        device_id, why = solarman_device(self.hass, entity_id)
        if device_id is None:
            self.tou_reason = why
            return None
        owner = TouOwner(SolarmanTransport(self.hass, device_id), save=self._async_save)
        owner.load(self._tou_stored)
        self.tou_owner = owner
        return owner

    def _tou_holds(self) -> bool:
        if not self._tou_enabled():
            return False
        owner = self.tou_owner
        if owner is not None:
            return owner.holds()
        stored = self._tou_stored
        return isinstance(stored, Mapping) and stored.get("phase") in ("owning", "restore_failed")

    def _tou_busy(self) -> bool:
        """Whether a look of the table is under way (its own task, `_tou_kick`)."""
        task = self._tou_task
        return task is not None and not task.done()

    def _tou_facts(self, facts: BatteryFacts) -> BatteryFacts:
        """While SpotNav owns the table, its own time of use on is not the owner's schedule: a management that only
        the time-of-use rule makes self-managed reads free (as `BrandControl.own_states` does for other brands)."""
        management = facts.management
        owner = self.tou_owner
        if (
            not deye_tou.DEYE_TOU_ENABLED or owner is None or owner.phase != "owning" or facts.control_brand != "deye"
            or management.state != "self_managed" or not management.reason.startswith(f"{TOU_RULE}:")
            or "," in management.reason
        ):
            return facts
        return replace(facts, management=Management("free", "spotnav_time_of_use", dict(management.settings)))

    # ---- the plant

    async def _async_tou_plant(self, owner: TouOwner, now: datetime, *, fresh: bool = False) -> Plant | None:
        at = self._tou_plant_at
        if fresh or self._tou_plant is None or at is None or (now - at).total_seconds() >= HEADER_EVERY_S:
            self._tou_plant = await owner.async_plant()
            self._tou_plant_at = now
        return self._tou_plant

    def _tou_clock(self, plant: Plant, tou_map: TouMap, now: datetime) -> tuple[datetime | None, str | None]:
        """The inverter's clock now, or why it cannot be used (`clock_unread`, `clock_off`)."""
        clock = clock_of(plant.header, tou_map, now.tzinfo)
        if clock is None:
            return None, "clock_unread"
        read_at = self._tou_plant_at or now
        clock = clock + (now - read_at)
        if abs((clock - now).total_seconds()) > CLOCK_MAX_S:
            return clock, "clock_off"
        return clock, None

    # ---- a look

    def _tou_steps(self, allowed: frozenset[str]) -> list[PlanStep]:
        plan = self.site.battery_shadow.plan
        out: list[PlanStep] = []
        for slot in plan.plan or ():
            action = slot.action
            if action not in allowed:
                continue
            if action == ACTION_EXPORT_DISCHARGE and not plan.may_sell(slot.start):
                continue
            out.append(PlanStep(slot.start, slot.end, action, slot.battery_kw, slot.soc_end_pct))
        return out

    def _tou_limits(self, now: datetime, options: gate.Options, reading: Reading) -> Limits:
        cap = self._grid_charge_cap_kw(now, replace(options, accept_ha_down=False))
        charge_cap = 0.0 if cap is None or not math.isfinite(cap) else max(cap, 0.0)
        rated = self.facts.rated_discharge_kw
        sale_cap = self._export_cap_kw()
        if rated is not None and math.isfinite(rated):
            sale_cap = min(sale_cap, rated)
        fuse = self._main_fuse_a()
        volts = phase_volts(stored_voltage_between_phases_v(self.site.config))
        bound_w = 0 if fuse is None else int(max(fuse - HEADROOM_MARGIN_A, 0.0) * volts)
        floor = max(float(reading.low_soc), self.facts.reserve_soc_pct or 0.0)
        return Limits(charge_cap_kw=charge_cap, sale_cap_kw=max(sale_cap, 0.0), export_bound_w=bound_w, floor_pct=floor)

    def _tou_kick(self, now: datetime, options: gate.Options) -> None:
        """The battery's look starts the table's look as its own task, so the table's paced writes never hold the
        battery's lock (the fuse's looks wait for that lock). One at a time: while one runs, this look's is skipped."""
        if not self._tou_enabled() or (self.facts.control_brand != "deye" and not self._tou_holds()):
            return
        task = self._tou_task
        if task is not None and not task.done():
            return
        self._tou_task = self.hass.async_create_background_task(
            self._async_tou_look(now, options), f"spotnav_battery_deye_tou_{self.site.entry_id}"
        )

    async def _async_tou_task_end(self) -> None:
        """An unload: the table's look in progress may finish within `LOOK_WAIT_S`, else it is cancelled (a sequence
        cut short is known by `owner.pending`, so the hand-back after it still knows every word as SpotNav's)."""
        task = self._tou_task
        if task is None or task.done():
            return
        _done, pending = await asyncio.wait({task}, timeout=LOOK_WAIT_S)
        for item in pending:
            item.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await item

    async def _async_tou_look(self, now: datetime, options: gate.Options) -> None:
        """One look of the table (see the module), under the table's lock. Never raises. Looks that keep failing
        while SpotNav holds the table hand it back (`FAILED_LOOKS_HAND_BACK`)."""
        if not self._tou_enabled():
            return
        if self.facts.control_brand != "deye" and not self._tou_holds():
            return
        async with self._tou_lock:
            try:
                await self._async_tou_look_locked(now, options)
            except Exception:  # noqa: BLE001 - the site runs on; looks that keep failing hand the table back
                self._look_failed("deye_tou")
                self._tou_failed_looks += 1
                if self._tou_failed_looks >= FAILED_LOOKS_HAND_BACK and self._tou_holds():
                    try:
                        await self._async_tou_hand_back_locked("look_failed", now=now, paced=True)
                    except Exception:  # noqa: BLE001 - held and stored: tried again at the next look
                        self._look_failed("deye_tou_hand_back")
            else:
                self._tou_failed_looks = 0

    async def _async_tou_look_locked(self, now: datetime, options: gate.Options) -> None:
        verification = self.verification
        if (
            (verification is not None and not verification.done) or self.trial is not None
            or self.waiting_for == "time_of_use"
        ):
            # Never beside a routine or a test action, which judge the battery; a routine that waits for the table
            # (`_async_maybe_verify`) has it handed back and starts at the next look.
            if self._tou_holds():
                await self._async_tou_hand_back_locked("verifying", now=now, paced=True)
            return
        if self.tou_test is not None or self._tou_test_due:
            await self._async_tou_test_look(now)
            return
        await self._async_tou_plan_look(now, options)

    async def _async_tou_plan_look(self, now: datetime, options: gate.Options) -> None:
        owner = self._tou_owner()
        if owner is None:
            return
        try:
            plant = await self._async_tou_plant(owner, now)
        except TouIOError:
            await self._async_tou_unread(now, owner, MAPS.get(owner.family or ""))
            return
        assert plant is not None
        tou_map = plant.tou_map
        if tou_map is None:
            self.tou_reason = plant.refused
            return
        if owner.phase == "external":
            await self._async_tou_external_look(now, owner, tou_map)
            return
        if owner.phase == "restore_failed":
            # A hand-back that failed is tried again (`_tou_retry_due`) before anything else is written.
            self.tou_reason = f"restore_failed:{owner.reason}"
            if self._tou_retry_due(now, owner):
                await self._async_tou_retry(now, owner, tou_map)
            return
        allowed, why = gate.tou_actions(
            self.control_report(), options, tou_passed_here=gate.tou_passed(self.tou_passes, plant.firmware),
            sale_refused=None, sale_passed_here=gate.tou_sale_passed(self.tou_passes, plant.firmware),
        )
        if not allowed:
            self.tou_reason = why
            if owner.holds():
                await self._async_tou_release(now, owner, tou_map, why or "not_allowed")
            return
        items = windows(self._tou_steps(allowed), now)
        if not items and not owner.holds():
            # The work mode is read now and then, so the plan knows whether the table may charge from the grid.
            await self._async_tou_mode_look(now, owner, tou_map)
            self.tou_reason = "no_windows"
            return
        due = self._tou_read_at is None or (now - self._tou_read_at).total_seconds() >= READ_EVERY_S
        if owner.holds() and not due and self._tou_same(items) and not self._tou_brake_due(now, options, tou_map):
            return  # nothing to change; another writer is looked for every `READ_EVERY_S`
        try:
            reading = await owner.async_read(tou_map)
            if plant.firmware is None:
                raise TouIOError("firmware unread")
        except TouIOError:
            await self._async_tou_unread(now, owner, tou_map)
            return
        self._tou_read_at, self._tou_fail_since, self._tou_mode_at = now, None, now
        foreign = owner.foreign(reading)
        if foreign is not None:
            # Another writer's change. The hand-back reads the table again and writes the owner's table back only
            # over SpotNav's own words (`TouOwner.ours`): a work mode changed while every word of the table is still
            # SpotNav's hands it all back, and the next take reads the real table and the new work mode. A table
            # someone else changed is theirs (`external`), nothing written over it.
            await self._async_tou_release(now, owner, tou_map, foreign)
            if owner.phase == "external":
                self._log([{"at": now.isoformat(), "kind": "tou_external", "reason": owner.reason}])
            elif foreign == "work_mode_changed":
                _LOGGER.warning("SpotNav battery control: the Deye's work mode was changed outside SpotNav; its own"
                                " time of use table was handed back and is read again before anything is written")
            return
        clock, clock_why = self._tou_clock(plant, tou_map, now)
        if clock is None or clock_why is not None:
            self.tou_reason = clock_why
            if owner.holds():
                await self._async_tou_release(now, owner, tou_map, clock_why or "clock_unread")
            return
        items, refused = self._tou_refused(owner, tou_map, reading, items)
        if not items:
            # Nothing to run: an owned table is kept neutral (slots cleared, times kept) for up to a day, so a plan
            # that has its next window only after the evening's prices does not cost a hand-back and a new take.
            self.tou_reason = refused or "no_windows"
            if not owner.holds():
                return
            if self._tou_empty_since is None:
                self._tou_empty_since = now
            if (now - self._tou_empty_since).total_seconds() >= EMPTY_HAND_BACK_S:
                await self._async_tou_release(now, owner, tou_map, "no_windows")
                return
        else:
            self._tou_empty_since = None
        limits = self._tou_limits(now, options, reading)
        if not owner.holds():
            why_take = await owner.async_take(now, tou_map, reading, plant.firmware)
            if why_take is not None:
                self.tou_reason = why_take
                return
            self._tou_applied = []
            self._log([{"at": now.isoformat(), "kind": "tou_taken", "reason": plant.firmware}])
        wanted, plan, applied = self._tou_wanted(owner, tou_map, items, limits, clock, reading)
        try:
            refusal = await owner.async_apply(clock, clock.date(), tou_map, reading, wanted, plan=plan)
        except (TouIOError, TouWriteNotTaken) as err:
            self._log([{"at": now.isoformat(), "kind": "tou_write_failed", "reason": str(err)}])
            await self._async_tou_release(now, owner, tou_map, "write_not_taken")
            return
        if refusal is not None:
            self._log([{"at": now.isoformat(), "kind": "tou_budget", "reason": refusal}])
            await self._async_tou_release(now, owner, tou_map, refusal)
            return
        self._tou_applied = applied
        self.tou_reason = refused

    def _tou_refused(
        self, owner: TouOwner, tou_map: TouMap, reading: Reading, items: list[Window]
    ) -> tuple[list[Window], str | None]:
        """The windows this plant may run now: no sale where `sale_refusal` says so (by the owner's table and work
        mode as found), no grid charge while the inverter's own grid charge switch is off (the owner's: never turned
        on by SpotNav) or in Selling First (`grid_charge_refusal`). The reason for the last thing left out."""
        found = owner.snapshot if owner.holds() and owner.snapshot is not None else reading.table
        mode = owner.found_work_mode if owner.holds() and owner.found_work_mode is not None else reading.work_mode
        refused = None
        if any(item.kind == ACTION_EXPORT_DISCHARGE for item in items):
            refused = sale_refusal(tou_map, mode, bool(found.mask & MASK_ON))
            if refused is not None:
                items = [item for item in items if item.kind != ACTION_EXPORT_DISCHARGE]
        if any(item.kind == ACTION_GRID_CHARGE for item in items):
            why = "grid_charge_switch_off" if reading.grid_switch != 1 else grid_charge_refusal(mode)
            if why is not None:
                items = [item for item in items if item.kind != ACTION_GRID_CHARGE]
                refused = why
        return items, refused

    def _tou_brake_due(self, now: datetime, options: gate.Options, tou_map: TouMap) -> bool:
        """Whether the grid charge current written is above what the HA-down cap allows now (a car began to charge,
        the house's peak rose): the next write lowers it at once."""
        owner = self.tou_owner
        written = None if owner is None else owner.written
        if written is None or written.grid_current <= 0:
            return False
        cap = self._grid_charge_cap_kw(now, replace(options, accept_ha_down=False))
        cap_kw = 0.0 if cap is None or not math.isfinite(cap) else max(cap, 0.0)
        return charge_current_a(cap_kw, tou_map) < written.grid_current

    def _tou_sell_bit(self, tou_map: TouMap) -> int:
        """The sell flag a sale slot carries: the map's, where the hardware test's sale step sold only with it."""
        plant = self._tou_plant
        row = self.tou_passes.get(plant.firmware or "") if plant is not None else None
        return tou_map.sell_bit if isinstance(row, Mapping) and row.get("sell_flag") == "needed" else 0

    def _tou_same(self, items: list[Window]) -> bool:
        applied = self._tou_applied
        return len(applied) == len(items) and all(_similar(old, new) for old, new in zip(applied, items))

    def _tou_wanted(
        self, owner: TouOwner, tou_map: TouMap, items: list[Window], limits: Limits, clock: datetime,
        reading: Reading,
    ) -> tuple[Table, bool, list[Window]]:
        """The table to write, whether it is a plan, and the windows it runs: the windows written stay while the
        plan's are like them (`SIMILAR_MIN`, `SIMILAR_PCT`), and a window that only ended or went is cleared in its
        slots without moving a time (no plan); the grid charge current falls at once with the cap and rises only by
        `RAISE_MIN_A` and at most once in `RAISE_GAP_S` between plans (a plan writes the cap as it is)."""
        assert owner.snapshot is not None
        written = owner.written or reading.table
        matched = [next((old for old in self._tou_applied if _similar(old, new)), None) for new in items]
        if all(old is not None for old in matched):
            kept = [old for old in matched if old is not None]
            wanted = build(
                owner.snapshot, tou_map, kept, limits, clock, keep_times=written.times,
                sell_bit=self._tou_sell_bit(tou_map),
            )
            applied = kept
        else:
            wanted = build(
                owner.snapshot, tou_map, items, limits, clock, keep_times=written.times,
                sell_bit=self._tou_sell_bit(tou_map),
            )
            applied = list(items)
        plan = wanted.times != written.times or any(
            old is None for old in matched
        )
        current = written.grid_current
        if not plan and 0 < current < wanted.grid_current:
            raised = self._tou_raised_at
            if wanted.grid_current - current < RAISE_MIN_A or (
                raised is not None and (clock - raised).total_seconds() < RAISE_GAP_S
            ):
                wanted = replace(wanted, grid_current=current)
            else:
                self._tou_raised_at = clock
        return wanted, plan, applied

    async def _async_tou_unread(self, now: datetime, owner: TouOwner, tou_map: TouMap | None) -> None:
        """A read that failed: after `STALE_S` of them while SpotNav owns the table, it is handed back."""
        if self._tou_fail_since is None:
            self._tou_fail_since = now
        self.tou_reason = "unread"
        if owner.holds() and tou_map is not None and (now - self._tou_fail_since).total_seconds() >= STALE_S:
            await self._async_tou_release(now, owner, tou_map, "stale")

    def _tou_retry_due(self, now: datetime, owner: TouOwner) -> bool:
        """Whether a hand-back that failed is tried again now. One that did not reach the inverter (`io`, no flash
        written; or unknown after a restart): each `READ_EVERY_S`. One whose write did not read back (a firmware that
        clamps a word) or was over the day's budget: after the gaps of `RESTORE_RETRY_S`, at most
        `RESTORE_RETRIES_A_DAY` times a day; past that it is left for the day, said once in the log with the table
        to set by hand."""
        at = self._tou_retry_at
        since = None if at is None else (now - at).total_seconds()
        if owner.failure in (None, "io"):
            return since is None or since >= READ_EVERY_S
        day = now.date().isoformat()
        if self._tou_retries_day != day:
            self._tou_retries_day, self._tou_retries, self._tou_retries_told = day, 0, False
        if self._tou_retries >= RESTORE_RETRIES_A_DAY:
            if not self._tou_retries_told:
                self._tou_retries_told = True
                snapshot = owner.snapshot
                _LOGGER.warning(
                    "SpotNav battery control: the Deye's own time of use table could not be written back after %d"
                    " tries today (%s); it is not tried again today. Set the table by hand: %s",
                    self._tou_retries + 1, owner.failure, None if snapshot is None else snapshot.as_dict(),
                )
            return False
        gap = RESTORE_RETRY_S[min(self._tou_retries, len(RESTORE_RETRY_S) - 1)]
        return since is None or since >= gap

    async def _async_tou_retry(self, now: datetime, owner: TouOwner, tou_map: TouMap) -> None:
        """One retry of a hand-back that failed (`_tou_retry_due` said it is due)."""
        flash = owner.failure not in (None, "io")
        if flash:
            self._tou_retries += 1
        self._tou_retry_at = now
        await self._async_tou_release(now, owner, tou_map, owner.reason or "restore_failed", retry=flash)

    async def _async_tou_release(
        self, now: datetime, owner: TouOwner, tou_map: TouMap, reason: str, *, retry: bool = False,
    ) -> bool:
        handed = await owner.async_hand_back(now, tou_map, reason, retry=retry)
        if handed:
            self._tou_applied = []
            self._tou_restore_told = False
            self._tou_retries, self._tou_retries_told = 0, False
            self._log([{"at": now.isoformat(), "kind": "tou_handed_back", "reason": reason}])
            if owner.phase == "external":
                # Changed by someone else meanwhile: theirs, nothing written over their words (SpotNav's own blocks
                # they left untouched were written back). The owner's table as found, to set by hand.
                read = owner.last_read
                self._tou_external_table, self._tou_external_since = None if read is None else read.table, now
                snapshot = owner.snapshot
                _LOGGER.warning(
                    "SpotNav battery control: someone else changed the Deye's time of use table (%s); SpotNav no"
                    " longer writes it. Written back where untouched: %s. The owner's table as SpotNav found it, to"
                    " set by hand if wanted: %s", owner.reason, ", ".join(owner.untouched) or "nothing",
                    None if snapshot is None else snapshot.as_dict(),
                )
        else:
            self._log([{"at": now.isoformat(), "kind": "tou_restore_failed", "reason": reason}])
            self._tou_retry_at = now
            if not self._tou_restore_told:
                self._tou_restore_told = True
                snapshot = owner.snapshot
                _LOGGER.warning(
                    "SpotNav battery control: the Deye's own time of use table could not be written back (%s, %s); it"
                    " is tried again, with growing gaps where a write did not read back (at most %d times a day). The"
                    " table to set by hand if it never is: %s", reason, owner.failure, RESTORE_RETRIES_A_DAY,
                    None if snapshot is None else snapshot.as_dict(),
                )
        await self._async_save()
        return handed

    async def _async_tou_external_look(self, now: datetime, owner: TouOwner, tou_map: TouMap) -> None:
        """A table given up to another writer: read now and then (`HEADER_EVERY_S`); once it has read the same for
        `EXTERNAL_QUIET_S` (SpotNav's own last mask has run out, and no other writer changed anything since), it is
        the owner's table again and may be taken as such (`TouOwner.release_external`)."""
        self.tou_reason = f"external:{owner.reason}"
        if self._tou_release_due is not None:
            await self._async_tou_end_external(now, owner, tou_map, self._tou_release_due)
            return
        at = self._tou_read_at
        if at is not None and (now - at).total_seconds() < HEADER_EVERY_S and self._tou_external_since is not None:
            return
        try:
            reading = await owner.async_read(tou_map)
        except TouIOError:
            return
        self._tou_read_at = now
        if self._tou_external_table != reading.table or self._tou_external_since is None:
            self._tou_external_table, self._tou_external_since = reading.table, now
            return
        if (now - self._tou_external_since).total_seconds() >= EXTERNAL_QUIET_S:
            self.tou_release_external(now, "quiet")
            await self._async_tou_end_external(now, owner, tou_map, "quiet")

    def tou_release_external(self, now: datetime, why: str) -> bool:
        """The table given up to another writer is the owner's again (it read unchanged for `EXTERNAL_QUIET_S`, or
        an administrator said it was them): ended at the table's next look (`_async_tou_end_external`), after which
        SpotNav may take it with what reads then as the snapshot. Whether one was released."""
        owner = self.tou_owner
        if owner is None or owner.phase != "external" or self._tou_release_due is not None:
            return False
        self._tou_release_due = why
        return True

    async def _async_tou_end_external(self, now: datetime, owner: TouOwner, tou_map: TouMap, why: str) -> None:
        """The verdict ended (`tou_release_external`). A table that reads as SpotNav's own again, word by word
        (`TouOwner.ours`), is handed back: the snapshot is never forgotten while SpotNav's words are what stands, so
        a later take never adopts SpotNav's leftover as the owner's table. Otherwise the snapshot is forgotten. A
        read or write that fails is tried again at the next look."""
        try:
            reading = await owner.async_read(tou_map)
        except TouIOError:
            return
        if owner.ours(reading.table, handing_back=True):
            owner.reclaim()
            await self._async_tou_release(now, owner, tou_map, f"external_{why}")
            if owner.phase == "restore_failed":
                self._tou_release_due = None
                return
        owner.release_external()
        self._tou_release_due = None
        self._tou_external_table = self._tou_external_since = None
        self.tou_reason = None
        self._log([{"at": now.isoformat(), "kind": "tou_external_ended", "reason": why}])
        await self._async_save()

    async def _async_tou_mode_look(self, now: datetime, owner: TouOwner, tou_map: TouMap) -> None:
        """The plant's work mode read (with its table) at most each `HEADER_EVERY_S` while nothing is held: the plan
        plans a grid charge for the table only where one may run (`grid_charge_refusal`, `_tou_plan_cap`)."""
        at = self._tou_mode_at
        if owner.last_read is not None and at is not None and (now - at).total_seconds() < HEADER_EVERY_S:
            return
        self._tou_mode_at = now
        with contextlib.suppress(TouIOError):
            await owner.async_read(tou_map)

    def _tou_work_mode(self) -> int | None:
        """The work mode the table's grid charge is judged by: as found while SpotNav holds the table, else as last
        read; `None` before a read."""
        owner = self.tou_owner
        if owner is None:
            return None
        if owner.holds() and owner.found_work_mode is not None:
            return owner.found_work_mode
        return None if owner.last_read is None else owner.last_read.work_mode

    async def _async_tou_hand_back(self, reason: str) -> None:
        """Every stop: the table handed back (tried once here; a failure stays stored, tried again at the next look
        and the next start). Waits for a look of the table in progress (the table's lock)."""
        if not self._tou_enabled():
            return
        async with self._tou_lock:
            await self._async_tou_hand_back_locked(reason)

    async def _async_tou_hand_back_locked(
        self, reason: str, *, now: datetime | None = None, paced: bool = False,
    ) -> None:
        """`paced`: a hand-back asked at every look (a routine running, looks failing) of a table whose hand-back
        already failed is only the retry when one is due (`_tou_retry_due`); a stop tries once whatever."""
        owner = self.tou_owner if self.tou_owner is not None else (self._tou_owner() if self._tou_holds() else None)
        now = now or dt_util.now()
        if self.tou_test is not None:
            await self._async_tou_test_end(now, reason)
        if owner is None or not owner.holds():
            return
        try:
            plant = await self._async_tou_plant(owner, now)
            tou_map = plant.tou_map if plant is not None else None
        except TouIOError:
            # The header unread: the stored family's map (the hand-back reads the table back before it writes).
            tou_map = MAPS.get(owner.family or "")
        if tou_map is None:
            return
        if paced and owner.phase == "restore_failed":
            if self._tou_retry_due(now, owner):
                await self._async_tou_retry(now, owner, tou_map)
            return
        await self._async_tou_release(now, owner, tou_map, reason)

    def _tou_plan_cap(self, now: datetime) -> float | None:
        """The grid charge cap the plan plans under where the table may charge from the grid now (the plant read,
        `gate.tou_actions` allowing it): the HA-down cap without the acceptance. `None` elsewhere (the recipe's own
        rule)."""
        plant = self._tou_plant
        if (
            not self._tou_enabled() or self.facts.control_brand != "deye" or plant is None or plant.tou_map is None
        ):
            return None
        options = self.options()
        allowed, _why = gate.tou_actions(
            self.control_report(), options, tou_passed_here=gate.tou_passed(self.tou_passes, plant.firmware),
            sale_refused=None, sale_passed_here=gate.tou_sale_passed(self.tou_passes, plant.firmware),
        )
        if ACTION_GRID_CHARGE not in allowed or grid_charge_refusal(self._tou_work_mode()) is not None:
            return None
        cap = self._grid_charge_cap_kw(now, replace(options, accept_ha_down=False))
        return 0.0 if cap is None or not math.isfinite(cap) or cap < gate.MIN_RATE_KW else cap

    # ---- the hardware test's time-of-use steps

    def _tou_test_wanted(self) -> bool:
        """Whether a hardware test that passed its battery steps goes on with the time-of-use steps: a Deye read
        through `solarman` (no setting of its own: the battery's opt-in and the test are the gate)."""
        return (
            self._tou_enabled() and self.facts.control_brand == "deye" and self._tou_owner() is not None
            and not self._tou_holds()
        )

    def _tou_after_battery_steps(self, passed: bool) -> None:
        """Called as the hardware test's battery steps end: the time-of-use steps follow a pass."""
        self._tou_test_due = passed and self._tou_test_wanted()

    async def _async_tou_test_look(self, now: datetime) -> None:
        if not self._tou_enabled():
            self._tou_test_due = False
            return
        owner = self._tou_owner()
        if owner is None:
            self._tou_test_due = False
            return
        test = self.tou_test
        if test is None:
            self._tou_test_due = False
            try:
                plant = await self._async_tou_plant(owner, now, fresh=True)
            except TouIOError:
                self._tou_test_report({MODE_MASK: "aborted:unread", MODE_PERSIST: "aborted:unread"}, None)
                return
            assert plant is not None
            if plant.tou_map is None:
                # A model or firmware whose table is not mapped: the steps do not apply (shown as skipped).
                why = f"not_applicable:{plant.refused}"
                self._tou_test_report({MODE_MASK: why, MODE_PERSIST: why}, None)
                return
            reading = owner.last_read
            floor = max(float(reading.low_soc) if reading else 0.0, self.facts.reserve_soc_pct or 0.0)
            test = self.tou_test = MaskTest(owner, plant.tou_map, TEST_KW, floor, now)
        try:
            plant = await self._async_tou_plant(owner, now)
        except TouIOError:
            plant = None
        if plant is None or plant.tou_map is None:
            await test.async_stop(now, "unread")
            self.tou_test = None
            self._tou_test_report(test.outcomes, None)
            await self._async_save()
            return
        clock, why = self._tou_clock(plant, plant.tou_map, now)
        if clock is None or why is not None:
            await test.async_stop(now, why or "clock_unread")
        else:
            cap = self._grid_charge_cap_kw(now, replace(self.options(), accept_ha_down=False), held_off=True)
            sale_cap = self._export_cap_kw()
            rated = self.facts.rated_discharge_kw
            if rated is not None and math.isfinite(rated):
                sale_cap = min(sale_cap, rated)
            await test.async_step(now, clock.date(), self.facts.power_kw, self.facts.soc_pct, cap, sale_cap)
        if test.done:
            self.tou_test = None
            self._tou_test_report(test.outcomes, plant.firmware, test.sell_flag)
            self._log([{"at": now.isoformat(), "kind": "tou_test_done", "modes": dict(test.outcomes)}])
        await self._async_save()

    def _tou_test_report(
        self, outcomes: Mapping[str, str], firmware: str | None, sell_flag: str | None = None,
    ) -> None:
        """The steps' outcomes into the hardware test's report, and a pass kept by the firmware it ran on."""
        report = dict(self.hardware_report or {})
        modes = dict(report.get("modes") or {})
        for mode, outcome in outcomes.items():
            modes[mode] = {"outcome": outcome}
        report["modes"] = modes
        self.hardware_report = report
        if firmware:
            self.tou_passes[firmware] = {**outcomes, **({"sell_flag": sell_flag} if sell_flag else {})}

    async def async_tou_test_stop(self, now: datetime, reason: str) -> None:
        """A person's hardware test ends from outside (its deadline, a stop): the time-of-use steps end and the table
        is handed back, under the table's lock."""
        async with self._tou_lock:
            await self._async_tou_test_end(now, reason)

    async def _async_tou_test_end(self, now: datetime, reason: str) -> None:
        test = self.tou_test
        self._tou_test_due = False
        if test is None:
            return
        await test.async_stop(now, reason)
        self.tou_test = None
        self._tou_test_report(test.outcomes, None)

    def tou_test_running(self) -> bool:
        return self.tou_test is not None or self._tou_test_due

    def tou_test_mode(self) -> str | None:
        test = self.tou_test
        return MODE_MASK if test is None and self._tou_test_due else (None if test is None else test.current)

    def tou_test_report(self, report: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """`report` with the running steps' outcomes so far."""
        test = self.tou_test
        if test is None:
            return None if report is None else dict(report)
        out = dict(report or {})
        modes = dict(out.get("modes") or {})
        for mode, outcome in test.outcomes.items():
            modes[mode] = {"outcome": outcome}
        out["modes"] = modes
        return out

    def hardware_test_tou_s(self) -> float | None:
        """How long the time-of-use steps add to a hardware test here (s), `None` where they do not run."""
        try:
            return TOTAL_S + 120.0 if self._tou_test_wanted() else None
        except Exception:  # noqa: BLE001 - no plant read: no steps
            return None

    # ---- diagnostics

    def tou_snapshot(self) -> dict[str, Any] | None:
        owner = self.tou_owner
        if owner is None and self._tou_stored is None and not self.tou_passes:
            return None
        return {
            "owner": owner.as_dict() if owner is not None else self._tou_stored,
            "reason": self.tou_reason, "passes": dict(self.tou_passes),
            "applied": _window_rows(self._tou_applied),
            "average_registers_a_day": None if owner is None else round(owner.budget.average(), 1),
            "test": None if self.tou_test is None else self.tou_test.report(),
        }


async def async_tou_hand_back_stored(hass: HomeAssistant, config: dict[str, Any], data: dict[str, Any]) -> bool:
    """A removed site's stored time-of-use owner (`deye_tou` in its store) that still holds the table: handed back
    on the plant's own `solarman` device, without a site (its unload's hand-back did not finish). `data` is updated in
    place; answers whether the table is still held, so the store with the owner's table in it is kept. Held back
    (`deye_tou.DEYE_TOU_ENABLED` off) nothing is written and a held owner stays held."""
    part = data.get("deye_tou")
    stored = part.get("owner") if isinstance(part, Mapping) else None
    if not isinstance(stored, Mapping) or stored.get("phase") not in ("owning", "restore_failed"):
        return False
    if not deye_tou.DEYE_TOU_ENABLED:
        return True
    device_id, _why = solarman_device(hass, plant_entity_id(hass, config, DEYE.facts["soc"]))
    if device_id is None:
        return True
    owner = TouOwner(SolarmanTransport(hass, device_id))
    owner.load(stored)
    if not owner.holds():
        return False
    try:
        plant = await owner.async_plant()
        tou_map = plant.tou_map
    except TouIOError:
        tou_map = MAPS.get(owner.family or "")
    if tou_map is None:
        return True
    handed = await owner.async_hand_back(dt_util.now(), tou_map, "removed")
    if isinstance(part, dict):
        part["owner"] = owner.as_dict()
    return not handed
