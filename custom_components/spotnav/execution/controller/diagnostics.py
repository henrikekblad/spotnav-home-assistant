"""What the charging controller tells the diagnostics and the debug bundle only: the debug day it is given, the car's
plug sensor, an unplug the charger never reported, phase switching, the OCPP identity, an owed command, a window start's retries and a switch-only
charger's learned current."""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

if TYPE_CHECKING:
    from ...debug_day import ChargerDay


class Diagnostics(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    def car_plug_facts(self) -> dict[str, Any]:
        """The car's plug sensor standing in for the charger's reading, for diagnostics."""
        return self._car_plug.diagnostics()

    def missed_unplug_facts(self) -> dict[str, Any]:
        """An unplug the charger never reported, for diagnostics: the per-session register watched for it (`None`: not
        this charger), and the last one told (when, by which signal, and the earliest it can have been)."""
        return {"register_entity": self._session_register_entity, "last": self._last_missed_unplug}

    def phase_switching_facts(self) -> dict[str, Any]:
        """For the diagnostics: whether switching is allowed, what the charger is forced to, the budget's count, the
        last switch, a settle, a give-up and how many were given up."""
        return self._phases.facts(dt_util.utcnow(), allowed=self.phase_switch_allowed())

    def set_debug_day(self, day: ChargerDay | None) -> None:
        """Who keeps this charger's plug-ins for the debug bundle across restarts (`debug_day.ChargerDay`): told each
        phase switch, each command the adapter sends and each event the charge-ownership core decides. Diagnostics
        only; nothing it keeps is read back by a decision."""
        self._debug_day = day
        self.adapter.command_listener = None if day is None else day.note_command
        self._runner.on_record = None if day is None else day.note_ownership

    def ocpp_control_facts(self) -> dict[str, Any]:
        """The OCPP identity and role facts, for diagnostics.

        Facts and role booleans rather than entity id strings: redaction works per key, and an entity id
        string would smuggle the charge point's id past it.
        """
        controls = self.ocpp_controls
        session_entity = controls.session_limit_entity if controls else None
        session_state = self.hass.states.get(session_entity) if session_entity else None
        return {
            "target": None
            if self.ocpp_target is None
            else {
                "charge_point_id": self.ocpp_target.charge_point_id,
                "connector_id": self.ocpp_target.connector_id,
            },
            "target_source": self.ocpp_target_source,
            "station_maximum_present": bool(controls and controls.station_maximum_entity),
            "session_limit_present": bool(session_entity),
            "session_limit_state": None if session_state is None else str(session_state.state),
        }

    @property
    def owed_wait(self) -> dict[str, Any]:
        """A command owed to a charger that is not ready (`_owe`), for the diagnostics: since when it waits, when the
        last wait ended, and the waits of the outage logged last."""
        since, ended = self._owed_since, self._owed_ended_at
        return {
            "since": None if since is None else since.isoformat(),
            "last_ended": None if ended is None else ended.isoformat(),
            "waits_this_outage": self._owed_waits,
        }

    @property
    def window_start_retry(self) -> dict[str, Any]:
        """A window start's retries, for the diagnostics: whether a sequence runs, since when, how many went out of
        how many, whether another is due, and what the last one found."""
        since = self._start_retry_since
        return {
            "active": since is not None,
            "since": None if since is None else since.isoformat(),
            "retries": self._start_retry_count,
            "limit": self._start_retry_limit(),
            "next_due": self._start_retry_cancel is not None,
            "last": None if self._start_retry_last is None else dict(self._start_retry_last),
        }

    def switched_current_snapshot(self) -> dict[str, Any] | None:
        """For the diagnostics: the learned current of a switch-only charger, else `None`."""
        if not self.is_switch_only:
            return None
        return self._switched.snapshot(self.configured_charging_current_a())
