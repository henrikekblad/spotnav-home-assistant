"""Raising the car's own limit to a target above it while the plan's charge runs, and putting it back at the
unplug (`vehicles/vehicle_limit_raise.py`)."""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ...runtime import entry_task
from ...vehicles import vehicle_charge_start as _charge_start
from ...vehicles import vehicle_limit_raise as _raise

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)

#: How soon after the plan's watch saw the car end the plan's charge at its own limit the limit may still be raised
#: for it: a car stopped long ago may be asleep, and a write would wake it. With no raise recorded by then, none is
#: expected in that plug-in any more (`_look_at_limit_raise_give_up`).
RAISE_AFTER_PLAN_END_S = 10 * 60.0


class LimitRaise(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    def _limit_raise_plug_in(self, vehicle_id: str | None) -> str | None:
        """This plug-in, when `vehicle_id` is plugged in at this charger, the plug-in is known and the car is
        confirmed to be the one at it; else `None`."""
        if not vehicle_id or self._shut_down or self.adapter.vehicle_connected() is not True:
            return None
        plug_in = self._car_start_plug_in()
        if plug_in is None or not _charge_start.car_here(self.hass, self.entry_id, vehicle_id):
            return None
        return plug_in

    def _limit_raised_here(self, vehicle_id: str | None) -> float | None:
        """The limit SpotNav wrote to `vehicle_id` in this plug-in at this charger while it stands
        (`raised_this_plug_in`), or `None`. The record and the plug-in decide: the raise was made for the car
        confirmed here then (`car_here`), and it stays this plug-in's until the charger says the car is unplugged. A
        location or plug reading of the car that drops out later takes nothing back."""
        if not vehicle_id or self._shut_down or self.adapter.vehicle_connected() is False:
            return None
        record = _raise.limit_raise_record(self.hass, vehicle_id)
        if record is None or record.get("entry_id") != self.entry_id:
            return None
        return _raise.raised_this_plug_in(self.hass, vehicle_id, self._car_start_plug_in())

    def limit_raise_max(self, vehicle_id: str | None, target_percent: float | None = None) -> float | None:
        """What a target above `vehicle_id`'s own limit is planned to here: the limit SpotNav wrote in this plug-in
        while the car may still read the old one (`_limit_raised_here`), else, for the car confirmed here, the
        highest the limit can still be raised to (`raise_possible_max`); `None` when no raise stands or can come,
        also when none is expected for `target_percent` any more (`_limit_raise_given_up_for`)."""
        raised = self._limit_raised_here(vehicle_id)
        if raised is not None:
            return raised
        plug_in = self._limit_raise_plug_in(vehicle_id)
        if plug_in is None or self._limit_raise_given_up_for(vehicle_id, target_percent):
            return None
        return _raise.raise_possible_max(self.hass, vehicle_id, plug_in)

    def _limit_raise_given_up_for(self, vehicle_id: str | None, target_percent: float | None) -> bool:
        """Whether no raise is expected any more for `target_percent` of `vehicle_id` in this plug-in
        (`_look_at_limit_raise_give_up`): given up for that very car and target. Another target, another car or a
        new plug-in expects one again, and so does no target at all."""
        given_up = self._limit_raise_given_up
        return (
            given_up is not None
            and target_percent is not None
            and given_up == (self._session_generation, vehicle_id, float(target_percent))
        )

    def clear_limit_raise_given_up(self) -> None:
        """A raise is expected again in this plug-in (a person's Start): the give-up is dropped, and not given again
        for a car's end of the plan's charge before this Start (`_look_at_limit_raise_give_up`)."""
        self._limit_raise_given_up = None
        self._limit_raise_started_at = dt_util.utcnow()

    def limit_raise_owns_target(self, vehicle_id: str | None, target_percent: float | None) -> bool:
        """Whether `target_percent` is one SpotNav raises (or raised) the car's limit to in this plug-in: at most
        the limit SpotNav wrote (`_limit_raised_here`: the record and the plug-in, whatever the car's location or
        plug reading says now), or, before a raise is recorded, above the car's own limit with a raise still to come
        for the car confirmed here. Such a charge is SpotNav's to stop at the target, not the car's to end at its
        limit."""
        if target_percent is None:
            return False
        raised = self._limit_raised_here(vehicle_id)
        if raised is not None:
            return target_percent <= raised + _raise.SAME_PCT
        plug_in = self._limit_raise_plug_in(vehicle_id)
        if plug_in is None or self._limit_raise_given_up_for(vehicle_id, target_percent):
            return False
        own = self.vehicle_own_limit_percent(vehicle_id)
        return (
            own is not None
            and target_percent > math.floor(own)
            and _raise.raise_possible_max(self.hass, vehicle_id, plug_in) is not None
        )

    def _limit_raise_charge_runs(self) -> bool:
        """SpotNav runs the plan's charge now (the plan's or its top-off, with the charge control on), or the plan's
        watch saw the car end the plan's charge in this plug-in within `RAISE_AFTER_PLAN_END_S` (a car stopped at its
        own limit, which the raise lets charge on). Never a charge a person started, nor long after."""
        if self._control_on and self._is_plan_charge and not self._target_stopping:
            return True
        ended = self._plan_car_ended
        return (
            ended is not None
            and ended[0] == self._session_generation
            and self._car_ended.at is not None
            and (dt_util.utcnow() - ended[1]).total_seconds() <= RAISE_AFTER_PLAN_END_S
        )

    @callback
    def _look_at_limit_raise(self) -> None:
        """One look: this plug-in's raise looked at (read back, landed late, or let go when someone changed the
        limit: by the record and the plug-in, whatever the car's location or plug reading says now); the limit of an
        earlier plug-in put back once the car is here again; and, once per plug-in, the car's limit raised to the
        plan's target above it once the car's level is within `RAISE_WITHIN_PCT` of it. Those two only for the car
        confirmed to be at this charger."""
        if self._shut_down or self.adapter.vehicle_connected() is not True:
            return
        plan = self.plan
        vehicle_id = None if plan is None else plan.vehicle_id
        plug_in = self._car_start_plug_in()
        if not vehicle_id or plug_in is None:
            return
        record = _raise.limit_raise_record(self.hass, vehicle_id)
        if record is not None and record.get("plug_in") == plug_in:
            if record.get("active"):
                entry_task(
                    self.hass,
                    self.entry_id,
                    _raise.async_look_for_change(self.hass, vehicle_id, plug_in),
                    "looking at the car's charge limit",
                )
            return
        if not _charge_start.car_here(self.hass, self.entry_id, vehicle_id):
            return
        if _raise.put_back_due(self.hass, vehicle_id, plug_in):
            entry_task(
                self.hass,
                self.entry_id,
                _raise.async_put_back_at_plug_in(self.hass, vehicle_id),
                "putting the car's charge limit back",
            )
            return
        target = None if plan is None else plan.target_soc_percent
        if self._limit_raise_given_up_for(vehicle_id, target):
            return
        limit = self.vehicle_own_limit_percent(vehicle_id)
        level, _estimated = self._car_start_level(vehicle_id)
        if not _raise.raise_wanted(level, limit, target) or not self._limit_raise_charge_runs():
            return
        assert limit is not None and target is not None
        if _raise.raise_skip_reason(self.hass, vehicle_id, plug_in, limit, target) is not None:
            return
        _LOGGER.info(
            "SpotNav charger %s: the car's level %.0f %% nears its own limit of %.0f %% below the target of %.0f %%",
            self.entry_id,
            level,
            limit,
            target,
        )
        entry_task(
            self.hass,
            self.entry_id,
            self._async_logged(
                _raise.async_raise_limit(self.hass, vehicle_id, self.entry_id, plug_in, target, limit),
                "raising the car's charge limit",
            ),
            "raising the car's charge limit",
        )

    @callback
    def _look_at_limit_raise_give_up(self) -> None:
        """One look: the plan's watch saw the car end the plan's charge in this plug-in more than
        `RAISE_AFTER_PLAN_END_S` ago, the car draws nothing now, no raise is recorded for the plug-in and one is still
        expected (`limit_raise_max`): the window in which a car stopped at its limit is raised is over. So none is
        expected in this plug-in any more: the car's own limit caps the target again, the plan is ended when the car
        reads full at it (`_async_car_full_after_raise_given_up`), and the planner plans again. Not for a car whose
        level reads well below its own limit (by more than `RAISE_WITHIN_PCT`): it stopped for a reason of its own,
        and a later charge of the plan's that nears the limit may still raise it. A new plug-in expects a raise again,
        and so does a person's Start until the car ends the plan's charge again after it (`clear_limit_raise_given_up`)."""
        ended = self._plan_car_ended
        started = self._limit_raise_started_at
        if (
            self._shut_down
            or ended is None
            or ended[0] != self._session_generation
            or (started is not None and ended[1] <= started)
            or (dt_util.utcnow() - ended[1]).total_seconds() <= RAISE_AFTER_PLAN_END_S
            or self._car_drawing_now()
        ):
            return
        plan = self.plan
        vehicle_id = None if plan is None else plan.vehicle_id
        target = None if plan is None else plan.target_soc_percent
        if plan is None or not vehicle_id or target is None or self._limit_raise_given_up_for(vehicle_id, target):
            return
        if self._limit_raised_here(vehicle_id) is not None or self.limit_raise_max(vehicle_id, target) is None:
            return
        limit = self.vehicle_own_limit_percent(vehicle_id)
        if limit is None or target <= math.floor(limit):
            return
        level, _estimated = self._car_start_level(vehicle_id)
        if level is not None and level < limit - _raise.RAISE_WITHIN_PCT:
            return
        self._limit_raise_given_up = (self._session_generation, vehicle_id, float(target))
        _LOGGER.info(
            "SpotNav charger %s: no raise of the car's own limit of %.0f %% came after it ended the charge; the target "
            "of %.0f %% is capped at that limit for this plug-in",
            self.entry_id,
            limit,
            target,
        )
        self._async_spawn(
            self._async_car_full_after_raise_given_up(), "the car's end of the plan's charge, with no raise to come"
        )

    def _put_back_limit_at_unplug(self, *, seen: bool) -> None:
        """The plug-in at this charger ended: the limit raised in it is put back to its car (`seen` `False` after a
        restart: at the car's next plug-in instead)."""
        entry_task(
            self.hass,
            self.entry_id,
            _raise.async_put_back_at_unplug(self.hass, self.entry_id, self._car_start_plug_in(), seen=seen),
            "putting the car's charge limit back",
        )
