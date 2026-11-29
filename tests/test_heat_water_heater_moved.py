"""The water heater's switch renamed, removed or replaced while SpotNav holds it off (`heat/water_heater_control.py`,
`loads/entity_ref.py`): a rename is followed (also over a reload and a restart), another device is never written for
the old one's sake and is taken up with its own legionella rules, and the old one is turned on once it can be reached.
Every write goes to a fake switch service; nothing reaches a device."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.spotnav import entity_renames
from custom_components.spotnav.const import CONF_HEAT
from custom_components.spotnav.heat.water_heater import Kept
from custom_components.spotnav.loads.hold import LATE
from custom_components.spotnav.heat.water_heater_control import WaterHeaterControl
from custom_components.spotnav.runtime import site_controller_for

from .pool_spa_fakes import Devices
from .test_heat_water_heater_control import H, HEATER, MIN, _outside_windows, _site

pytestmark = pytest.mark.usefixtures("offline_relay")

NEW = "switch.beredare"
DAY = timedelta(days=1)


@pytest.fixture
def unheard(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rename SpotNav's listener does not hear (the site is not loaded): nothing is rewritten or reloaded."""

    async def nothing(*_args: Any) -> list[str]:
        return []

    monkeypatch.setattr(entity_renames, "async_follow_rename", nothing)


def _register(hass: HomeAssistant, entity_id: str, unique_id: str) -> str:
    """`entity_id` in the registry (its state, if any, kept); the registry's own id."""
    state = hass.states.get(entity_id)
    hass.states.async_remove(entity_id)
    entry = er.async_get(hass).async_get_or_create(
        "switch", "demo", unique_id, suggested_object_id=entity_id.split(".", 1)[1]
    )
    assert entry.entity_id == entity_id
    if state is not None:
        hass.states.async_set(entity_id, state.state, state.attributes)
    return entry.id


def _rename(hass: HomeAssistant, devices: Devices, old: str, new: str) -> None:
    """A rename in Home Assistant: the registry's entry changes id and its state moves with it."""
    state, attributes = devices.entities.pop(old)
    hass.states.async_remove(old)
    er.async_get(hass).async_update_entity(old, new_entity_id=new)
    devices.add(new, state, **attributes)


def _gone(hass: HomeAssistant, devices: Devices, entity_id: str) -> None:
    """The device is removed from Home Assistant."""
    hass.states.async_remove(entity_id)
    devices.entities.pop(entity_id)
    if er.async_get(hass).async_get(entity_id) is not None:
        er.async_get(hass).async_remove(entity_id)


async def _held_off(
    hass: HomeAssistant, freezer: Any, *, registered: bool = True
) -> tuple[Any, WaterHeaterControl, Devices, datetime]:
    """The switch held off by SpotNav and read back, outside every window."""
    site, heater, _switch, now = await _site(hass, freezer)
    devices = Devices(hass)
    if registered:
        _register(hass, HEATER, "gammal")
    devices.add(HEATER, "on")
    heater.rules.kept.last_full = now
    await heater.async_look(now)
    moment = _outside_windows(heater, now)
    await heater.async_look(moment)
    await heater.async_look(moment + MIN)
    assert devices.writes() == [("switch.turn_off", HEATER, "off")] and heater.held_off
    devices.calls.clear()
    return site, heater, devices, moment + MIN


def _choose(hass: HomeAssistant, site: Any, entity_id: str | None, *, control: bool = False) -> None:
    block = None if entity_id is None else {"entity_id": entity_id, "control": control, "tank_sensor": None}
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {"water_heater": block}})


def _restarted(hass: HomeAssistant, heater: WaterHeaterControl) -> WaterHeaterControl:
    """A fresh control from what `heater` would have stored."""
    kept = json.loads(json.dumps(heater.stored()))
    fresh = WaterHeaterControl(hass, heater.shadow, heater.control)
    fresh._prices = heater._prices  # type: ignore[method-assign]  # noqa: SLF001
    fresh.restore(kept)
    fresh._started = True  # noqa: SLF001
    return fresh


# ---------------------------------------------------------------------------------------------- renamed


@pytest.mark.parametrize("expected_lingering_timers", [True])
@pytest.mark.parametrize("control", [True, False])
async def test_a_renamed_switch_held_off_is_turned_on_after_the_reload(
    hass: HomeAssistant, freezer: Any, control: bool
) -> None:
    site, heater, devices, _at = await _held_off(hass, freezer)
    if not control:
        # The opt-in is turned off in the same moment: nothing has looked since.
        _choose(hass, site, HEATER, control=False)
    last_full = heater.rules.kept.last_full
    devices.refuse.add(NEW)  # not there yet when the site stops: the next start turns it on
    _rename(hass, devices, HEATER, NEW)
    await hass.async_block_till_done()  # `async_follow_rename`: the settings rewritten, the site reloaded
    assert site.data[CONF_HEAT]["water_heater"]["entity_id"] == NEW
    controller = site_controller_for(hass, site.entry_id)
    assert controller is not None and controller.water_heater_control is not heater
    again = controller.water_heater_control
    devices.refuse.clear()
    now = controller.demand.now()
    for minute in range(3, 12):
        await again.async_look(now + minute * MIN)
    assert devices.writes(NEW) and {call[0] for call in devices.calls} == {"switch.turn_on"}, devices.calls
    assert devices.state(NEW) == "on" and again.entity == NEW and not again.held_off
    assert again.rules.kept.last_full == last_full, "the same water heater: its legionella rules go on"


@pytest.mark.parametrize("control", [True, False])
async def test_a_switch_renamed_while_spotnav_is_not_running_is_followed_from_the_store(
    hass: HomeAssistant, freezer: Any, unheard: None, control: bool
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    heater.check = {"entity": HEATER, "result": "passed"}
    fresh = _restarted(hass, heater)
    _rename(hass, devices, HEATER, NEW)
    _choose(hass, site, NEW, control=control)
    await fresh.async_look(at + H)
    assert devices.calls == [("switch.turn_on", NEW, "on")]
    assert fresh.entity == NEW and fresh.check == {"entity": NEW, "result": "passed"}
    assert fresh.rules.kept.last_full is not None


async def test_the_stop_turns_on_a_switch_renamed_since_the_last_look(
    hass: HomeAssistant, freezer: Any, unheard: None
) -> None:
    _site_entry, heater, devices, _at = await _held_off(hass, freezer)
    heater.halt()
    _rename(hass, devices, HEATER, NEW)
    await heater.async_shutdown()
    assert ("switch.turn_on", NEW, "on") in devices.calls and not heater.held_off


async def test_an_old_switch_renamed_after_another_was_chosen_is_turned_on(hass: HomeAssistant, freezer: Any) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.add("switch.annan", "off")
    devices.set(HEATER, "unavailable")
    _choose(hass, site, "switch.annan")
    await heater.async_look(at + MIN)
    devices.entities[HEATER] = ("off", {})
    _rename(hass, devices, HEATER, NEW)
    fresh = _restarted(hass, heater)
    await fresh.async_look(at + 2 * MIN)
    await fresh.async_look(at + 3 * MIN)
    assert devices.calls == [("switch.turn_on", NEW, "on")]
    assert fresh.entity == "switch.annan" and fresh.stored()["owed"] == []


# ---------------------------------------------------------------------------------------------- removed or replaced


@pytest.mark.parametrize("registered", [True, False])
async def test_a_replaced_switch_never_stops_the_control_and_the_new_one_is_taken_up(
    hass: HomeAssistant, freezer: Any, registered: bool
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer, registered=registered)
    heater.paused_until, heater.paused_reason = at + DAY, "no_read_back"  # the old device's
    _gone(hass, devices, HEATER)
    devices.add(NEW, "on")
    if registered:
        _register(hass, NEW, "ny")
    _choose(hass, site, NEW, control=True)
    await heater.async_look(at + MIN)
    assert devices.calls == [] and heater.entity == NEW and not heater.held_off
    assert heater.rules.kept.last_full is None, "nothing of the old one's heat counts for the new one"
    assert heater.paused_until is None and heater.rules.kept.started is not None
    # Under its own rules it is switched, and never kept off over eight hours.
    off_since: datetime | None = None
    for minute in range(2, 26 * 60, 5):
        moment = at + minute * MIN
        await heater.async_look(moment)
        off_since = (off_since or moment) if devices.state(NEW) == "off" else None
        assert off_since is None or moment - off_since <= 8 * H
    assert {call[1] for call in devices.calls} == {NEW}
    assert ("switch.turn_off", NEW, "off") in devices.calls and ("switch.turn_on", NEW, "on") in devices.calls


@pytest.mark.parametrize("state", ["off", "on"])
async def test_another_device_under_the_old_id_is_never_written_for_the_old_one(
    hass: HomeAssistant, freezer: Any, state: str
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    heater.check = {"entity": HEATER, "result": "passed"}
    _choose(hass, site, HEATER, control=False)
    fresh = _restarted(hass, heater)
    _gone(hass, devices, HEATER)
    devices.add(HEATER, state)
    new_id = _register(hass, HEATER, "ny")
    for control in (heater, fresh):
        for minute in range(1, 60, 5):
            await control.async_look(at + minute * MIN)
        assert devices.calls == [] and not control.held_off
        assert control.stored()["registry_id"] == new_id and control.check is None
        assert control.rules.kept.last_full is None
    # The stop writes nothing either, also before any look saw the new device.
    again = _restarted(hass, heater)
    again.restore({**heater.stored(), "held_off": True, "registry_id": "annan"})
    await again.async_shutdown()
    assert devices.calls == [] and again.held_off, "kept for the next start"


async def test_a_switch_gone_from_home_assistant_is_turned_on_when_it_comes_back(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Home Assistant gives a removed entity its registry id again when its integration adds it back."""
    site, heater, devices, at = await _held_off(hass, freezer)
    _gone(hass, devices, HEATER)
    for minute in range(1, 10):
        await heater.async_look(at + minute * MIN)
    assert heater.state == "waiting" and heater.held_off and devices.calls == []
    _choose(hass, site, None)
    await heater.async_look(at + 10 * MIN)
    assert heater.entity is None and not heater.held_off
    assert [item["entity"] for item in heater.stored()["owed"]] == [HEATER]
    fresh = _restarted(hass, heater)
    await fresh.async_look(at + DAY)
    _register(hass, HEATER, "gammal")
    devices.add(HEATER, "off")
    await fresh.async_look(at + DAY + MIN)
    assert devices.calls == [("switch.turn_on", HEATER, "on")]
    await fresh.async_look(at + DAY + 2 * MIN)
    # It read on: done, and what a person does with it after that is theirs.
    assert fresh.stored()["owed"] == []
    devices.set(HEATER, "off")
    await fresh.async_look(at + DAY + 20 * MIN)
    assert len(devices.calls) == 1


async def test_an_on_read_after_a_time_away_gets_one_on_and_stays_owed_while_an_off_may_show(hass: HomeAssistant, freezer: Any) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.set(HEATER, "unavailable")
    devices.add(NEW, "off")
    _choose(hass, site, NEW)
    await heater.async_look(at + MIN)
    assert heater.entity == NEW
    devices.set(HEATER, "on")
    await heater.async_look(at + 2 * MIN)
    # Its first reading after the time away may be an old one: one on, and an off may still show for `LATE`.
    assert devices.calls == [("switch.turn_on", HEATER, "on")] and len(heater.stored()["owed"]) == 1
    moment = at + 2 * MIN
    while moment < at + LATE + 10 * MIN:
        moment += 5 * MIN
        await heater.async_look(moment)
    assert heater.stored()["owed"] == []
    devices.set(HEATER, "off")
    await heater.async_look(moment + 10 * MIN)
    assert len(devices.calls) == 1


async def test_an_old_switch_that_never_takes_its_on_does_not_hold_the_new_one_up(
    hass: HomeAssistant, freezer: Any
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.add(NEW, "off")
    devices.ignore.add(HEATER)
    _choose(hass, site, NEW)
    await heater.async_look(at + MIN)
    assert heater.entity == NEW and not heater.held_off, "taken up at once"
    assert len(devices.writes(HEATER)) == 1
    await heater.async_look(at + 2 * MIN)
    assert len(devices.writes(HEATER)) == 1
    await heater.async_look(at + 3 * MIN)
    assert len(devices.writes(HEATER)) == 2, "soon tried once more"
    await heater.async_look(at + 10 * MIN)
    assert len(devices.writes(HEATER)) == 2
    # Still tried, not at every look, and not for ever.
    moment = at + 11 * MIN
    while moment < at + 8 * DAY:
        await heater.async_look(moment)
        moment += 10 * MIN
    count = len(devices.writes(HEATER))
    assert 100 < count < 400 and devices.writes(NEW) == [] and heater.stored()["owed"] == []
    await heater.async_look(moment + H)
    assert len(devices.writes(HEATER)) == count


@pytest.mark.parametrize("step", [-3 * DAY, 9 * DAY])
async def test_a_step_of_the_clock_neither_ends_what_is_owed_nor_holds_it_up(
    hass: HomeAssistant, freezer: Any, step: timedelta
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.ignore.add(HEATER)
    _choose(hass, site, None)
    for minute in range(1, 5):
        await heater.async_look(at + minute * MIN)
    devices.set(HEATER, "unavailable")
    now = at + 5 * MIN + step
    for minute in range(20):
        await heater.async_look(now + minute * MIN)
    assert len(heater.stored()["owed"]) == 1
    devices.ignore.clear()
    devices.set(HEATER, "off")
    count = len(devices.calls)
    for minute in range(20, 56):
        await heater.async_look(now + minute * MIN)
    assert len(devices.calls) == count + 1 and devices.state(HEATER) == "on" and heater.stored()["owed"] == []


async def test_an_entity_without_a_registry_entry_replaced_under_its_id_is_taken_for_the_old_one(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A known limit (`loads/entity_ref.py`): the id is all there is to know it by."""
    site, heater, devices, at = await _held_off(hass, freezer, registered=False)
    _gone(hass, devices, HEATER)
    await heater.async_look(at + MIN)
    devices.add(HEATER, "off")
    _register(hass, HEATER, "ny")
    _choose(hass, site, HEATER, control=False)
    await heater.async_look(at + 2 * MIN)
    assert devices.calls == [("switch.turn_on", HEATER, "on")]
    assert heater.rules.kept.last_full is not None and heater.stored()["owed"] == []


@pytest.mark.parametrize("control", [True, False])
async def test_a_state_already_stuck_on_a_lost_id_in_3_0_0b10_lets_the_control_go_on(
    hass: HomeAssistant, freezer: Any, control: bool
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    kept = heater.stored()
    fresh = _restarted(hass, heater)
    fresh.restore({key: kept[key] for key in kept if key not in ("registry_id", "owed")})
    _gone(hass, devices, HEATER)
    devices.add(NEW, "off")
    _register(hass, NEW, "ny")
    _choose(hass, site, NEW, control=control)
    for minute in range(1, 26 * 60, 10):
        await fresh.async_look(at + minute * MIN)
    assert fresh.entity == NEW and [item["entity"] for item in fresh.stored()["owed"]] == [HEATER]
    assert devices.writes(HEATER) == []
    # With control on its own rules turn it on; without, nothing says it is the same one, and it is not written.
    assert (("switch.turn_on", NEW, "on") in devices.calls) is control and (control or devices.calls == [])


ON = ("switch.turn_on", HEATER, "on")


async def _off_sent(
    hass: HomeAssistant, freezer: Any, *, registered: bool = True, error: Exception | None = None
) -> tuple[Any, WaterHeaterControl, Devices, datetime]:
    """SpotNav's off is sent (or its call fails with [error]) and has not landed: the switch still reads on."""
    site, heater, _switch, now = await _site(hass, freezer)
    devices = Devices(hass)
    if registered:
        _register(hass, HEATER, "gammal")
    devices.add(HEATER, "on")
    heater.check = {"entity": HEATER, "result": "passed"}
    heater.rules.kept.last_full = now
    await heater.async_look(now)
    moment = _outside_windows(heater, now)
    devices.ignore.add(HEATER)
    if error is not None:

        async def fails(_call: Any) -> None:
            raise error

        hass.services.async_register("switch", "turn_off", fails)
    await heater.async_look(moment)
    assert heater.pending is not None and heater.pending[0] is False and devices.state(HEATER) == "on"
    devices.calls.clear()
    devices.ignore.clear()
    return site, heater, devices, moment


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("chosen", [NEW, None])
@pytest.mark.parametrize("error", [None, TimeoutError()])
async def test_an_off_that_lands_after_another_switch_was_chosen_is_turned_on_again(
    hass: HomeAssistant, freezer: Any, error: Exception | None, chosen: str | None, restart: bool, registered: bool
) -> None:
    """Also where the first on has read back, or never left: the old "on" is no proof that the off is over."""
    site, heater, devices, at = await _off_sent(hass, freezer, registered=registered, error=error)
    devices.add(NEW, "on")
    _choose(hass, site, chosen)
    await heater.async_look(at + MIN)
    assert devices.calls == [ON], "written whatever it reads"
    for minute in range(2, 20):
        await heater.async_look(at + minute * MIN)
    assert devices.calls == [ON]
    if restart:
        heater = _restarted(hass, heater)
        await heater.async_look(at + 20 * MIN)
        assert devices.calls == [ON, ON]
    count = len(devices.calls)
    devices.set(HEATER, "off")
    for minute in range(22, 26):
        await heater.async_look(at + minute * MIN)
    assert devices.calls[count:] == [ON] and devices.state(HEATER) == "on"
    assert heater.stored()["owed"] == [], "it landed and was turned on: done"
    devices.set(HEATER, "off")
    await heater.async_look(at + 40 * MIN)
    assert len(devices.calls) == count + 1, "what comes after that is someone else's"


async def test_an_off_given_up_before_another_switch_was_chosen_may_still_land(hass: HomeAssistant, freezer: Any) -> None:
    site, heater, devices, at = await _off_sent(hass, freezer)
    for half in range(1, 10):
        await heater.async_look(at + half * MIN / 2)
    assert devices.calls == [ON] and not heater.held_off, "given up, and the old on confirmed the on"
    _choose(hass, site, None)
    await heater.async_look(at + 5 * MIN)
    assert devices.calls == [ON, ON]
    devices.set(HEATER, "off")
    await heater.async_look(at + 7 * MIN)
    assert devices.state(HEATER) == "on"


@pytest.mark.parametrize("late", [True, False])
async def test_the_stop_turns_on_an_old_switch_whose_on_is_owed(hass: HomeAssistant, freezer: Any, late: bool) -> None:
    site, heater, devices, at = await (_off_sent if late else _held_off)(hass, freezer)
    devices.add(NEW, "off")
    devices.ignore.add(HEATER)
    _choose(hass, site, NEW)
    await heater.async_look(at + MIN)
    assert devices.calls == [ON]
    devices.ignore.clear()
    await heater.async_shutdown()
    assert devices.calls == [ON, ON] and devices.state(HEATER) == "on"
    assert [item["entity"] for item in heater.stored()["owed"]] == [HEATER], "judged at the next start"


async def test_an_off_still_away_counts_its_time_from_when_the_old_switch_reads(hass: HomeAssistant, freezer: Any) -> None:
    site, heater, devices, at = await _off_sent(hass, freezer)
    _choose(hass, site, None)
    devices.set(HEATER, "unavailable")
    for minute in range(1, 180, 10):
        await heater.async_look(at + minute * MIN)
    assert devices.calls == []
    devices.set(HEATER, "on")
    start = at + 180 * MIN
    moment = start
    while moment < start + LATE - MIN:
        await heater.async_look(moment)
        moment += 10 * MIN
    assert devices.calls == [ON] and len(heater.stored()["owed"]) == 1
    await heater.async_look(start + LATE)
    assert heater.stored()["owed"] == []
    devices.set(HEATER, "off")
    await heater.async_look(start + LATE + MIN)
    assert devices.calls == [ON], "past the time, an off is someone else's"


async def test_a_user_s_own_off_is_left_alone_while_an_off_may_still_land(hass: HomeAssistant, freezer: Any) -> None:
    site, heater, devices, at = await _off_sent(hass, freezer)
    _choose(hass, site, None)
    await heater.async_look(at + MIN)
    await heater.async_look(at + 2 * MIN)
    assert devices.calls == [ON]
    hass.states.async_set(HEATER, "off", context=Context(user_id="someone"))
    for minute in range(3, 90, 5):
        await heater.async_look(at + minute * MIN)
    assert devices.calls == [ON] and heater.stored()["owed"] == []


async def test_an_off_that_was_refused_cannot_land(hass: HomeAssistant, freezer: Any) -> None:
    site, heater, devices, at = await _off_sent(hass, freezer, error=ServiceValidationError("no"))
    _choose(hass, site, None)
    await heater.async_look(at + MIN)
    assert devices.calls == [] and heater.stored()["owed"] == []


@pytest.mark.parametrize("how", ["chosen_again", "failed_look", "given_up"])
@pytest.mark.parametrize("control", [True, False])
async def test_an_off_that_lands_late_on_the_chosen_switch_is_turned_on_again(
    hass: HomeAssistant, freezer: Any, how: str, control: bool
) -> None:
    site, heater, devices, at = await _off_sent(hass, freezer)
    if how == "chosen_again":
        _choose(hass, site, None)
        await heater.async_look(at + MIN)
    elif how == "failed_look":
        await heater._async_release(at + MIN, "error")  # noqa: SLF001 - what a look that fails does
    else:
        for half in range(1, 10):
            await heater.async_look(at + half * MIN / 2)
    _choose(hass, site, HEATER, control=control)
    heater.paused_until, heater.paused_reason = at + DAY, "no_read_back"  # nothing but the late off is at work
    await heater.async_look(at + 6 * MIN)
    count = len(devices.calls)
    devices.set(HEATER, "off")
    for minute in range(7, 12):
        await heater.async_look(at + minute * MIN)
    assert devices.calls[count:] == [ON] and devices.state(HEATER) == "on" and not heater.held_off
    devices.set(HEATER, "off")
    for minute in range(12, 20):
        await heater.async_look(at + minute * MIN)
    assert len(devices.calls) == count + 1, "the next one is someone else's"


async def test_the_element_learnt_behind_the_old_switch_is_not_the_new_one_s(
    hass: HomeAssistant, freezer: Any, unheard: None
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    heater.kw = 3.0
    heater._draws.extend([3000.0] * 5)  # noqa: SLF001
    _rename(hass, devices, HEATER, NEW)
    _choose(hass, site, NEW, control=True)
    await heater.async_look(at + MIN)
    assert heater.kw == 3.0 and len(heater._draws) == 5  # noqa: SLF001
    devices.add("switch.annan", "on")
    _choose(hass, site, "switch.annan")
    await heater.async_look(at + 2 * MIN)
    assert heater.kw is None and not heater._draws  # noqa: SLF001


async def test_an_on_owed_is_still_tried_after_a_long_time_down(hass: HomeAssistant, freezer: Any) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.set(HEATER, "unavailable")
    _choose(hass, site, None)
    await heater.async_look(at + MIN)
    fresh = _restarted(hass, heater)
    await fresh.async_look(at + 9 * DAY)
    devices.set(HEATER, "off")  # its integration is up
    await fresh.async_look(at + 9 * DAY + 2 * MIN)
    assert devices.calls == [("switch.turn_on", HEATER, "on")]


async def test_the_old_switch_chosen_again_is_the_control_s_again(hass: HomeAssistant, freezer: Any) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.set(HEATER, "unavailable")
    devices.add(NEW, "on")
    _choose(hass, site, NEW)
    await heater.async_look(at + MIN)
    _choose(hass, site, HEATER)
    await heater.async_look(at + 2 * MIN)
    assert heater.entity == HEATER and heater.held_off and heater.stored()["owed"] == []
    devices.set(HEATER, "off")
    await heater.async_look(at + 3 * MIN)
    assert devices.calls == [("switch.turn_on", HEATER, "on")]


async def test_a_switch_owed_its_on_is_named_when_the_site_is_removed(
    hass: HomeAssistant, freezer: Any, hass_storage: dict[str, Any], caplog: Any
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.set(HEATER, "unavailable")
    _choose(hass, site, None)
    await heater.async_look(at + MIN)
    assert await heater.control.async_keep()
    await type(heater.control).async_remove_stored(hass, site.entry_id)
    assert "set it back by hand" in caplog.text and HEATER in caplog.text.split("water heater to turn on", 1)[1]


# ---------------------------------------------------------------------------------------------- stored before


async def test_state_stored_without_a_registry_id_is_the_switch_of_its_id(hass: HomeAssistant, freezer: Any) -> None:
    _site_entry, heater, devices, at = await _held_off(hass, freezer)
    fresh = _restarted(hass, heater)
    fresh.restore({"entity": HEATER, "held_off": True, "rules": Kept(last_full=at).as_dict()})
    await fresh.async_look(at + MIN)
    assert devices.calls == [("switch.turn_on", HEATER, "on")]
    entry = er.async_get(hass).async_get(HEATER)
    assert entry is not None and fresh.stored()["registry_id"] == entry.id
    for broken in ([{"entity": 3}, "x", {"entity": HEATER, "since": "igår"}], "x", None, 3):
        fresh.restore({"entity": HEATER, "registry_id": 7, "owed": broken})
        assert fresh.stored()["owed"] == [] and fresh.stored()["registry_id"] is None
