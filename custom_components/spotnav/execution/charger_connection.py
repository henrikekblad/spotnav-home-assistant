"""The charger's connection status in one vocabulary, whichever way the charger says it.

`normalise_status(platform, raw)` maps a raw status value to one of `CONNECTION_STATES`. Every raw
value that is mapped is listed in a table here; a value that is not listed is `unknown`, never a
guess. The tables compare lower-case text.

* `disconnected`: no vehicle is connected;
* `connected`: a vehicle is connected and nothing is charging (waiting to start, awaiting
  authorisation, ready);
* `charging`: energy is flowing;
* `paused`: a vehicle is connected and the charge is suspended (by the charger, the vehicle or us);
* `finished`: the vehicle stopped (full or target reached) and is still plugged in;
* `error`: the charger reports a fault;
* `unknown`: the charger cannot say, or says something not listed.
"""

from __future__ import annotations

from typing import Final

DISCONNECTED: Final = "disconnected"
CONNECTED: Final = "connected"
CHARGING: Final = "charging"
PAUSED: Final = "paused"
FINISHED: Final = "finished"
ERROR: Final = "error"
UNKNOWN: Final = "unknown"
CONNECTION_STATES: Final = (DISCONNECTED, CONNECTED, CHARGING, PAUSED, FINISHED, ERROR, UNKNOWN)

#: OCPP's connector status, also what Charge Amps and the OCPP-like DEFA sensor say.
OCPP_STATUS: Final[dict[str, str]] = {
    "available": DISCONNECTED,
    "preparing": CONNECTED,
    "charging": CHARGING,
    "suspendedev": PAUSED,
    "suspendedevse": PAUSED,
    "finishing": FINISHED,
    "faulted": ERROR,
    # Reserved and Unavailable say nothing about a vehicle or a charge.
}

_GOE: Final[dict[str, str]] = {
    "1": DISCONNECTED,
    "idle": DISCONNECTED,
    "ready no vehicle": DISCONNECTED,
    "2": CHARGING,
    "charging": CHARGING,
    "laden": CHARGING,
    "3": PAUSED,
    "wait car": PAUSED,
    "waiting for vehicle": PAUSED,
    "4": FINISHED,
    "complete": FINISHED,
    "charge finished": FINISHED,
    "5": ERROR,
    "error": ERROR,
}

#: Per integration platform (`charger_profiles.PlatformProfile.platform`): its status sensor's values.
PLATFORM_STATUS: Final[dict[str, dict[str, str]]] = {
    "easee": {
        "disconnected": DISCONNECTED,
        "awaiting_start": CONNECTED,
        "awaiting_authorization": CONNECTED,
        "ready_to_charge": CONNECTED,
        "awaiting_scheduled_start": PAUSED,
        "awaiting_smart_start": PAUSED,
        "awaiting_load_balancing": PAUSED,
        "paused_due_to_equalizer": PAUSED,
        "charging": CHARGING,
        "completed": FINISHED,
        "error": ERROR,
    },
    # Sigenergy's DC charger (the TypQxQ "Sigenergy ESS" integration's `dc_charger_running_state`). `ended` is left
    # out on purpose: a session SpotNav stopped may read it with the car still plugged in, so it is neither a
    # plug-in nor an unplug until the tester has said what it shows (`docs/setup.md`, Sigenergy DC charger).
    # `charger_unavailable` says nothing about a car.
    "sigen": {
        "idle": DISCONNECTED,
        "occupied": CONNECTED,
        "preparing_comm": CONNECTED,
        "preparing_insulation": CONNECTED,
        "scheduled": CONNECTED,
        "discharging": CONNECTED,
        "charging": CHARGING,
        "fault": ERROR,
        "alarm": ERROR,
    },
    # Sigenergy's AC charger (`ac_charger_system_state`, IEC 61851): A is no car, B1 a car the charger offers nothing,
    # B2 a car that takes nothing of what is offered, C1 a car that asks while the charger offers nothing (a Stop of
    # ours), C2 charging. `initializing` says nothing about a car.
    "sigen_ac": {
        "not_connected": DISCONNECTED,
        "reserving": CONNECTED,
        "preparing": PAUSED,
        "ev_ready": PAUSED,
        "charging": CHARGING,
        "fault": ERROR,
        "error": ERROR,
    },
    "wallbox": {
        "disconnected": DISCONNECTED,
        "ready": CONNECTED,
        "locked, car connected": CONNECTED,
        "charging": CHARGING,
        "waiting for car demand": PAUSED,
        "paused": PAUSED,
        "scheduled": PAUSED,
        "waiting in queue by power sharing": PAUSED,
        "waiting in queue by power boost": PAUSED,
        "waiting in queue by eco-smart": PAUSED,
        "error": ERROR,
    },
    "zaptec": {
        "disconnected": DISCONNECTED,
        "connected_requesting": CONNECTED,
        "connected_charging": CHARGING,
        "connected_finished": FINISHED,
    },
    "goecharger_api2": _GOE,
    "goecharger_mqtt": _GOE,
    "goecharger": {
        "ready no vehicle": DISCONNECTED,
        "charging": CHARGING,
        "waiting for vehicle": PAUSED,
        "charge finished": FINISHED,
    },
    "wattpilot": {
        "idle": DISCONNECTED,
        "charging": CHARGING,
        "wait car": PAUSED,
        "complete": FINISHED,
        "error": ERROR,
    },
    "peblar": {
        "no_ev_connected": DISCONNECTED,
        "ev_connected": CONNECTED,
        "charging": CHARGING,
        "suspended": PAUSED,
        "error": ERROR,
        "fault": ERROR,
    },
    "nrgkick": {
        "standby": DISCONNECTED,
        "connected": CONNECTED,
        "charging": CHARGING,
        "error": ERROR,
    },
    # The chargeamps integration words its connector's OCPP status, or the Charge Amps API's own
    # (`Available`, `Charging`, `Connected`, `Error`) where it has no OCPP one. A connector turned off
    # says `Unavailable`, with or without a car.
    "chargeamps": {**OCPP_STATUS, "connected": CONNECTED, "error": ERROR},
    "lektrico": {
        "available": DISCONNECTED,
        "connected": CONNECTED,
        "need_auth": CONNECTED,
        "charging_candidate": CONNECTED,
        "charging": CHARGING,
        "paused": PAUSED,
        "paused_by_scheduler": PAUSED,
        "error": ERROR,
    },
    "openevse": {
        "not connected": DISCONNECTED,
        "not_connected": DISCONNECTED,
        "connected": CONNECTED,
        "charging": CHARGING,
        "sleeping": PAUSED,
        "disabled": PAUSED,
        "error": ERROR,
    },
    "alfen_modbus": {
        "a": DISCONNECTED,
        "b1": CONNECTED,
        "b2": CONNECTED,
        "c1": PAUSED,
        "c2": CHARGING,
        "d1": PAUSED,
        "d2": CHARGING,
        "e": ERROR,
        "f": ERROR,
    },
    "heidelberg_energy_control": {
        "a": DISCONNECTED,
        "a1": DISCONNECTED,
        "a2": DISCONNECTED,
        "b": CONNECTED,
        "b1": CONNECTED,
        "b2": CONNECTED,
        "c": CHARGING,
        "c2": CHARGING,
        "e": ERROR,
        "f": ERROR,
    },
    "garo_wallbox": {
        "disconnected": DISCONNECTED,
        "not_connected": DISCONNECTED,
        "connected": CONNECTED,
        "charging": CHARGING,
        "charging_paused": PAUSED,
        "charging_finished": FINISHED,
        "error": ERROR,
    },
    "smaev": {
        "active_mode": CHARGING,
        "sleep_mode": PAUSED,
    },
    "smartevse": {
        "ready to charge": DISCONNECTED,
        "connected to ev": CONNECTED,
        "charging": CHARGING,
        "error": ERROR,
    },
    "defa_power": {
        "disconnected": DISCONNECTED,
        "ev_connected": CONNECTED,
        "charging": CHARGING,
        "suspended_ev": PAUSED,
        "error": ERROR,
    },
    "webasto_next_modbus": {
        "charging": CHARGING,
        "error": ERROR,
    },
    "abb_terra_ac": {
        "state a - idle": DISCONNECTED,
        "state b1 - ev plug in, pending authorization": CONNECTED,
        "state b2 - ev plug in, charging complete": FINISHED,
        "state c1 - ev ready for charge": PAUSED,
        "state c2 - charging": CHARGING,
        "state e - error": ERROR,
        "state f - fault": ERROR,
    },
    "ohme": {
        "unplugged": DISCONNECTED,
        "plugged_in": CONNECTED,
        "pending_approval": CONNECTED,
        "charging": CHARGING,
        "paused": PAUSED,
        "finished": FINISHED,
    },
    "monta": {
        "available": DISCONNECTED,
        "busy-charging": CHARGING,
        "busy-non-charging": PAUSED,
        "busy-scheduled": PAUSED,
        "error": ERROR,
    },
    # myenergi zappi's `plug_status` (pymyenergi's `PLUG_STATES`, the pilot's IEC 61851 states as Alfen's are read).
    "myenergi": {
        "ev disconnected": DISCONNECTED,
        "ev connected": CONNECTED,
        "waiting for ev": CONNECTED,
        "ev ready to charge": PAUSED,
        "charging": CHARGING,
        "fault": ERROR,
    },
    # NexBlue's `charging_state` (core `nexblue`, `CHARGING_STATE_MAP`).
    "nexblue": {
        "idle": DISCONNECTED,
        "connected": CONNECTED,
        "charging": CHARGING,
        "lb_waiting": PAUSED,
        "delay_waiting": PAUSED,
        "ev_waiting": PAUSED,
        "finished": FINISHED,
        "error": ERROR,
    },
}


#: Status values the tables word as disconnected that do not prove no vehicle is there: SmartEVSE stays
#: in `Ready to Charge` (state A) with a car plugged in while its access is off, as its Off and Pause
#: modes (SpotNav's stop) leave it.
NO_VEHICLE_UNSURE: Final = frozenset({("smartevse", "ready to charge")})


def no_vehicle_values(platform: str | None) -> tuple[str, ...]:
    """The raw status values of a platform that say no vehicle is plugged in: its table's disconnected
    ones, less those that do not prove it (`NO_VEHICLE_UNSURE`)."""
    table = PLATFORM_STATUS.get(platform or "", {})
    return tuple(
        raw for raw, state in table.items() if state == DISCONNECTED and (platform, raw) not in NO_VEHICLE_UNSURE
    )


def normalise_status(platform: str | None, raw: str | None) -> str:
    """The connection state a platform's raw status value means; `unknown` for anything not listed."""
    if raw is None:
        return UNKNOWN
    table = PLATFORM_STATUS.get(platform or "")
    if table is None:
        return UNKNOWN
    return table.get(raw.strip().lower(), UNKNOWN)


def normalise_ocpp(raw: str | None) -> str:
    """The connection state an OCPP connector status means; `unknown` for anything not listed."""
    if raw is None:
        return UNKNOWN
    return OCPP_STATUS.get(raw.strip().lower(), UNKNOWN)
