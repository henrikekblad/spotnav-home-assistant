"""A hard rule's write that is lost (`loads/hold.py`, `loads/hold_part.py`, `pool/control.py`, `spa/control.py`): the
pool interlock's off to a heat pump that heats without the water moving, and the spa floor's start. Neither is taken
for the person's change, and each is made again until it shows, soon not at every look. `Scripted` drops a command
("lost": the call answers, "raise": it fails) as told, then takes the next. Nothing reaches a device."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.spotnav.loads.hold import OBSERVED_FAILED, OBSERVED_FOREIGN, READ_BACK_LOCAL, Held
from custom_components.spotnav.loads.hold_part import HARD_TRIES, HOME_RETRY, STATE_HANDED_BACK

from .pool_spa_fakes import H, MIN, NOW, S, Devices, looks, make_control
from .test_pool_control import CIRC, PUMP, _pool
from .test_spa_control import SAUNA, SPA, _sauna, _spa

PRESET = "climate.set_preset_mode"
MODE = "climate.set_hvac_mode"


class Scripted(Devices):
    def __init__(self, hass: HomeAssistant) -> None:
        #: Per entity, how its next commands are taken; `always`: every command to it.
        self.how: dict[str, list[str]] = {}
        self.always: dict[str, str] = {}
        super().__init__(hass)

    def _handler(self, domain: str, service: str) -> Any:
        take = super()._handler(domain, service)

        async def handle(call: ServiceCall) -> None:
            entity = call.data["entity_id"]
            how = self.always.get(entity) or (self.how[entity].pop(0) if self.how.get(entity) else "ok")
            if how == "ok":
                await take(call)
                return
            self.ignore.add(entity)
            await take(call)
            self.ignore.discard(entity)
            if how == "raise":
                raise HomeAssistantError("no answer")
            if how == "refuse":
                raise ServiceValidationError("not now")

        return handle


def _pool_devices(hass: HomeAssistant, *, mode: str, circ: str = "on") -> Scripted:
    devices = Scripted(hass)
    devices.add(PUMP, mode, temperature=27.0, current_temperature=24.0, min_temp=12, max_temp=40, hvac_modes=["off", "heat", "cool"])
    devices.add(CIRC, circ)
    return devices


def _balboa(hass: HomeAssistant, preset: str = "rest") -> Scripted:
    devices = Scripted(hass)
    devices.add(SPA, "off" if preset == "rest" else "heat", preset_mode=preset, temperature=38.0, current_temperature=9.5, min_temp=26.5, max_temp=40.0)
    return devices


async def _pump_found_heating(hass: HomeAssistant, *, circulation: bool = False) -> tuple[Scripted, Any, Any]:
    """A heat pump that heated before SpotNav took over (nothing held), the circulation the person's own or
    SpotNav's."""
    devices = _pool_devices(hass, mode="heat")
    control, shadow, _order = make_control(hass, _pool(control_circulation=circulation))
    shadow.pool_action("heat")
    await looks(control, NOW, NOW + 10 * MIN)
    assert devices.state(PUMP) == "heat" and not control.pool.hp.holds()
    devices.calls.clear()
    return devices, control, shadow


# ---- the pool's interlock


@pytest.mark.parametrize("found", ["found_on", "started_by_spotnav"])
@pytest.mark.parametrize("how", [[], ["lost"], ["raise"], ["lost", "raise"]], ids=["taken", "lost", "refused", "lost_then_refused"])
@pytest.mark.parametrize("circulation", ["the_person_s", "spotnav_s_and_stuck"])
async def test_the_interlock_s_off_is_written_until_the_pump_reads_off(
    hass: HomeAssistant, circulation: str, how: list[str], found: str
) -> None:
    """The circulation stops under a heat pump that heats, and the interlock's first offs do not get through."""
    devices = _pool_devices(hass, mode="heat" if found == "found_on" else "off")
    control, shadow, _order = make_control(hass, _pool(control_circulation=circulation != "the_person_s"))
    shadow.pool_action("heat")
    await looks(control, NOW, NOW + 10 * MIN)
    assert devices.state(PUMP) == "heat" and control.pool.hp.holds() is (found != "found_on")
    devices.calls.clear()
    devices.how[PUMP] = list(how)
    devices.set(CIRC, "off")
    devices.ignore.add(CIRC)
    # Each lost off costs its read-back, each refused one a look.
    allowed = sum((READ_BACK_LOCAL + 30 * S if item == "lost" else 30 * S for item in how), MIN)
    await looks(control, NOW + 10 * MIN + 30 * S, NOW + 10 * MIN + allowed)
    assert devices.state(PUMP) == "off", "the heat pump runs without the water moving"
    assert devices.writes(PUMP) == [(MODE, PUMP, "off")] * (len(how) + 1)
    await looks(control, NOW + 10 * MIN + allowed + 30 * S, NOW + 2 * H)
    assert devices.state(PUMP) == "off" and len(devices.writes(PUMP)) == len(how) + 1


async def test_an_off_that_never_shows_is_written_three_times_at_once_and_then_every_ten_minutes(hass: HomeAssistant) -> None:
    devices, control, _shadow = await _pump_found_heating(hass)
    devices.always[PUMP] = "lost"
    devices.set(CIRC, "off")
    end = await looks(control, NOW + 11 * MIN, NOW + 11 * MIN + 8 * MIN)
    assert len(devices.writes(PUMP)) == HARD_TRIES and control.pool.hp.reason == "interlock"
    end = await looks(control, end + 30 * S, NOW + 3 * H + 11 * MIN)
    count = len(devices.writes(PUMP))
    assert HARD_TRIES + 12 <= count <= HARD_TRIES + 3 * H // HOME_RETRY, f"{count} offs in three hours"
    # It takes at last: off, and nothing more.
    del devices.always[PUMP]
    end = await looks(control, end + 30 * S, end + HOME_RETRY + 2 * MIN)
    assert devices.state(PUMP) == "off" and len(devices.writes(PUMP)) == count + 1
    # The person's heat is written back once the water moves again.
    devices.set(CIRC, "on")
    await looks(control, end + 30 * S, end + 5 * MIN)
    assert devices.state(PUMP) == "heat" and devices.writes(PUMP)[-1] == (MODE, PUMP, "heat")


async def test_the_circulation_spotnav_runs_is_not_stopped_while_the_pump_s_off_has_not_shown(hass: HomeAssistant) -> None:
    """The plan ends; the heat pump's off is lost twice. The circulation runs on until the pump has read off for the
    run-on."""
    devices = _pool_devices(hass, mode="off", circ="off")
    control, shadow, _order = make_control(hass, _pool())
    shadow.pool_action("heat")
    await looks(control, NOW, NOW + 40 * MIN)
    assert devices.state(PUMP) == "heat" and devices.state(CIRC) == "on"
    devices.always[PUMP] = "lost"
    shadow.pool_action("off")
    moment = await looks(control, NOW + 40 * MIN + 30 * S, NOW + 70 * MIN)
    assert devices.state(PUMP) == "heat" and devices.state(CIRC) == "on"
    assert devices.writes(CIRC) == [("switch.turn_on", CIRC, "on")]
    del devices.always[PUMP]
    while devices.state(PUMP) == "heat" and moment < NOW + 2 * H:
        moment += 30 * S
        await control.async_look(moment)
    assert devices.state(PUMP) == "off" and devices.state(CIRC) == "on"
    await looks(control, moment + 30 * S, moment + 4 * MIN)
    assert devices.state(CIRC) == "on", "the run-on"
    await looks(control, moment + 4 * MIN + 30 * S, moment + 10 * MIN)
    assert devices.state(CIRC) == "off"


async def test_a_restart_while_the_interlock_s_off_has_not_shown_goes_on_with_it(hass: HomeAssistant) -> None:
    devices, control, _shadow = await _pump_found_heating(hass)
    devices.how[PUMP] = ["lost"]
    devices.set(CIRC, "off")
    await looks(control, NOW + 11 * MIN, NOW + 11 * MIN + READ_BACK_LOCAL)
    assert devices.state(PUMP) == "heat" and len(devices.writes(PUMP)) == 1
    kept = json.loads(json.dumps(control._data()))  # noqa: SLF001
    fresh, shadow, _order = make_control(hass, _pool(control_circulation=False))
    fresh.pool.restore(kept["pool"])
    shadow.pool_action("heat")
    await looks(fresh, NOW + 14 * MIN, NOW + 16 * MIN)
    assert devices.state(PUMP) == "off"


async def test_a_pump_handed_back_to_the_person_is_not_turned_off_by_the_interlock(hass: HomeAssistant) -> None:
    """The person turned the pump SpotNav runs off and on again: theirs to the next day, also without circulation."""
    devices = _pool_devices(hass, mode="off")
    control, shadow, _order = make_control(hass, _pool(control_circulation=False))
    shadow.pool_action("heat")
    await looks(control, NOW, NOW + 10 * MIN)
    assert devices.state(PUMP) == "heat" and control.pool.hp.holds()
    devices.set(PUMP, "off")
    await looks(control, NOW + 10 * MIN + 30 * S, NOW + 13 * MIN)
    assert control.pool.hp.state == STATE_HANDED_BACK
    devices.calls.clear()
    devices.set(PUMP, "heat")
    devices.set(CIRC, "off")
    await looks(control, NOW + 14 * MIN, NOW + H)
    assert devices.writes(PUMP) == [] and devices.state(PUMP) == "heat"


@pytest.mark.parametrize("change", ["control_off", "removed"])
async def test_nothing_more_is_written_to_a_pump_no_longer_controlled(hass: HomeAssistant, change: str) -> None:
    """The interlock's off was lost on the person's own pump; then its control is turned off, or the pool removed."""
    devices, control, shadow = await _pump_found_heating(hass)
    devices.how[PUMP] = ["lost"]
    devices.set(CIRC, "off")
    await control.async_look(NOW + 11 * MIN)
    assert len(devices.writes(PUMP)) == 1
    shadow.raw = _pool(control_circulation=False, control_heat_pump=False) if change == "control_off" else {}
    await looks(control, NOW + 11 * MIN + 30 * S, NOW + H)
    assert len(devices.writes(PUMP)) == 1 and devices.state(PUMP) == "heat"


async def test_the_tries_start_over_once_the_pump_has_read_off_whoever_turned_it_off(hass: HomeAssistant) -> None:
    """Three refused offs; then the person turns the pump off at its panel, and on again without circulation."""
    devices, control, _shadow = await _pump_found_heating(hass)
    devices.always[PUMP] = "refuse"
    devices.set(CIRC, "off")
    end = await looks(control, NOW + 11 * MIN, NOW + 13 * MIN)
    assert len(devices.writes(PUMP)) == HARD_TRIES
    devices.set(PUMP, "off")
    end = await looks(control, end + 30 * S, end + MIN)
    del devices.always[PUMP]
    devices.set(PUMP, "heat")
    await looks(control, end + 30 * S, end + MIN)
    assert devices.state(PUMP) == "off" and len(devices.writes(PUMP)) == HARD_TRIES + 1


# ---- the spa's floor


@pytest.mark.parametrize("held", ["nothing_held", "rest_held"])
@pytest.mark.parametrize("how", [[], ["lost"], ["raise"], ["raise", "lost"]], ids=["taken", "lost", "refused", "refused_then_lost"])
async def test_the_floor_s_start_is_written_until_it_shows(hass: HomeAssistant, how: list[str], held: str) -> None:
    """Water at 9.5 °C, Balboa in Rest, and the floor's first Ready does not get through."""
    devices = _balboa(hass, "rest" if held == "nothing_held" else "ready")
    control, shadow, _order = make_control(hass, _spa())
    at = NOW
    if held == "rest_held":
        shadow.spa.set("idle", current=35.0)
        at = await looks(control, NOW, NOW + 5 * MIN) + MIN
        assert devices.attr(SPA, "preset_mode") == "rest" and control.spa.part.holds()
    devices.calls.clear()
    shadow.spa.set("idle", current=9.5)
    devices.how[SPA] = list(how)
    allowed = sum((READ_BACK_LOCAL + 30 * S if item == "lost" else 30 * S for item in how), MIN)
    end = await looks(control, at, at + allowed)
    assert devices.attr(SPA, "preset_mode") == "ready", "no floor heat with the water at 9.5 °C"
    assert control.spa.part.state != STATE_HANDED_BACK
    end = await looks(control, end + 30 * S, at + 6 * H, MIN)
    assert devices.attr(SPA, "preset_mode") == "ready"
    assert [call for call in devices.writes() if call[0] == PRESET] == [(PRESET, SPA, "ready")] * (len(how) + 1)
    # Warm again: the floor's run ends with the Rest that was there before it.
    shadow.spa.set("idle", current=35.0)
    await looks(control, end + MIN, end + 5 * MIN)
    if held == "nothing_held":
        assert devices.attr(SPA, "preset_mode") == "rest"


async def test_a_floor_start_that_never_shows_is_written_three_times_at_once_and_then_every_ten_minutes(
    hass: HomeAssistant,
) -> None:
    devices = _balboa(hass)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.5)
    devices.always[SPA] = "lost"
    end = await looks(control, NOW, NOW + 8 * MIN)
    assert len(devices.writes()) == HARD_TRIES
    end = await looks(control, end + 30 * S, NOW + 3 * H)
    count = len(devices.writes())
    assert HARD_TRIES + 12 <= count <= HARD_TRIES + 3 * H // HOME_RETRY, f"{count} writes in three hours"
    assert control.spa.part.state != STATE_HANDED_BACK and control.spa.part.reason == "floor"
    del devices.always[SPA]
    await looks(control, end + 30 * S, end + HOME_RETRY + 2 * MIN)
    assert devices.attr(SPA, "preset_mode") == "ready" and len(devices.writes()) == count + 1


async def test_the_person_s_own_rest_during_the_floor_s_run_is_still_theirs(hass: HomeAssistant) -> None:
    """The floor's Ready showed; the person sets Rest at the panel: handed back, nothing more written that day."""
    devices = _balboa(hass)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.5)
    await looks(control, NOW, NOW + 3 * MIN)
    assert devices.attr(SPA, "preset_mode") == "ready"
    devices.calls.clear()
    devices.set(SPA, "off", preset_mode="rest")
    await looks(control, NOW + 4 * MIN, NOW + 2 * H)
    assert control.spa.part.state == STATE_HANDED_BACK and devices.writes() == []


async def test_a_restart_after_a_lost_floor_start_makes_it_again(hass: HomeAssistant) -> None:
    devices = _balboa(hass)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.5)
    devices.how[SPA] = ["lost"]
    await looks(control, NOW, NOW + READ_BACK_LOCAL)
    assert devices.attr(SPA, "preset_mode") == "rest" and len(devices.writes()) == 1
    kept = json.loads(json.dumps(control._data()))  # noqa: SLF001
    fresh, shadow, _order = make_control(hass, _spa())
    fresh.spa.restore(kept["spa"])
    shadow.spa.set("idle", current=9.5)
    await looks(fresh, NOW + 3 * MIN, NOW + 5 * MIN)
    assert devices.attr(SPA, "preset_mode") == "ready"


@pytest.mark.parametrize("change", ["control_off", "removed"])
async def test_no_floor_start_is_written_to_a_spa_no_longer_controlled(hass: HomeAssistant, change: str) -> None:
    devices = _balboa(hass)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.5)
    devices.how[SPA] = ["lost"]
    await control.async_look(NOW)
    assert len(devices.writes()) == 1
    shadow.raw = _spa(control=False) if change == "control_off" else {}
    await looks(control, NOW + 30 * S, NOW + H)
    assert len(devices.writes()) == 1 and devices.attr(SPA, "preset_mode") == "rest"


# ---- the sauna's off for its lock


def _bastu(hass: HomeAssistant) -> Scripted:
    devices = Scripted(hass)
    devices.add(SAUNA, "off", temperature=80, current_temperature=22, min_temp=40, max_temp=110, hvac_modes=["off", "heat"])
    return devices


async def _locked_while_heating(hass: HomeAssistant, how: list[str], always: str | None = None) -> tuple[Scripted, Any, Any]:
    """The sauna SpotNav started is locked at `NOW` + 10 min 30 s; its offs are taken as `how` says."""
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=3 * H, locked=False)
    await looks(control, NOW, NOW + 10 * MIN)
    assert devices.state(SAUNA) == "heat"
    devices.calls.clear()
    devices.how[SAUNA] = list(how)
    if always is not None:
        devices.always[SAUNA] = always
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=3 * H, locked=True)
    return devices, control, NOW + 10 * MIN + 30 * S


@pytest.mark.parametrize("how", [[], ["raise"], ["raise", "raise"], ["lost"], ["lost", "lost"]], ids=["taken", "1_refused", "2_refused", "1_lost", "2_lost"])
async def test_the_lock_s_off_is_written_again_at_once_when_it_does_not_show(hass: HomeAssistant, how: list[str]) -> None:
    devices, control, locked = await _locked_while_heating(hass, how)
    # Each lost off costs its read-back, each refused one a look.
    allowed = sum((READ_BACK_LOCAL if item == "lost" else 30 * S for item in how), timedelta(0))
    await looks(control, locked, locked + allowed)
    assert devices.state(SAUNA) == "off", "on while locked"
    assert devices.writes() == [(MODE, SAUNA, "off")] * (len(how) + 1)


async def test_a_lock_s_off_that_never_shows_is_written_three_times_at_once_and_then_every_ten_minutes(hass: HomeAssistant) -> None:
    devices, control, locked = await _locked_while_heating(hass, [], always="raise")
    end = await looks(control, locked, locked + 8 * MIN)
    assert len(devices.writes()) == HARD_TRIES
    end = await looks(control, end + 30 * S, locked + 2 * H)
    count = len(devices.writes())
    assert HARD_TRIES + 9 <= count <= HARD_TRIES + 2 * H // HOME_RETRY, f"{count} offs in two hours"
    del devices.always[SAUNA]
    await looks(control, end + 30 * S, end + HOME_RETRY + MIN)
    assert devices.state(SAUNA) == "off" and len(devices.writes()) == count + 1


# ---- the hold


def _failed(held: Held, value: str, at: Any = NOW) -> None:
    held.wrote(value, at)
    assert held.observe(held.person, at + READ_BACK_LOCAL, READ_BACK_LOCAL) == OBSERVED_FAILED


def test_the_value_that_read_before_a_write_that_never_showed_is_no_one_s_change() -> None:
    held = Held("heat")
    assert held.observe("rest", NOW, READ_BACK_LOCAL) is None and held.person == "rest"
    _failed(held, "ready")
    assert held.holds() and held.unseen
    at = NOW + READ_BACK_LOCAL
    for step in range(1, 10):
        assert held.observe("rest", at + step * 30 * S, READ_BACK_LOCAL) is None
    assert not held.holds() and held.person == "rest" and held.target("rest") == "rest"
    # The write may still show, and is SpotNav's then.
    assert held.observe("ready", at + 10 * MIN, READ_BACK_LOCAL) == "late" and held.written == "ready"


def test_a_value_that_is_neither_spotnav_s_nor_the_one_before_is_still_the_person_s_change() -> None:
    held = Held("heat")
    held.observe("rest", NOW, READ_BACK_LOCAL)
    _failed(held, "ready")
    at = NOW + READ_BACK_LOCAL
    assert held.observe("away", at + 30 * S, READ_BACK_LOCAL) is None
    assert held.observe("away", at + 30 * S + timedelta(seconds=60), READ_BACK_LOCAL) == OBSERVED_FOREIGN
    assert held.person == "away" and not held.holds()


def test_the_person_s_value_back_over_a_write_that_showed_is_still_their_change() -> None:
    """Held before the lost write (Rest read back), the person's Ready reads: theirs, as before."""
    held = Held("heat")
    held.observe("ready", NOW, READ_BACK_LOCAL)
    held.wrote("rest", NOW)
    assert held.observe("rest", NOW + 30 * S, READ_BACK_LOCAL) == "confirmed"
    held.wrote("auto", NOW + MIN)
    assert held.observe("rest", NOW + MIN + READ_BACK_LOCAL, READ_BACK_LOCAL) == OBSERVED_FAILED and not held.unseen
    at = NOW + MIN + READ_BACK_LOCAL
    assert held.observe("ready", at + 30 * S, READ_BACK_LOCAL) is None
    assert held.observe("ready", at + 30 * S + timedelta(seconds=60), READ_BACK_LOCAL) == OBSERVED_FOREIGN
