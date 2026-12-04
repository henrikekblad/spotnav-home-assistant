"""The water heater is never left off by SpotNav's own off (`heat/water_heater_control.py`): an off that shows only
after a link was down, an old "on" as the first reading after a time unreadable or a start, and an on that is never
seen. `Plug` is a switch behind a link: `real` is the contact, Home Assistant's state is what was last reported, and
while the link is down commands are lost and the last reading stays. Nothing reaches a device."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import Context, HomeAssistant, ServiceCall

from custom_components.spotnav.const import CONF_HEAT
from custom_components.spotnav.heat.water_heater_control import RETRY_ON, WaterHeaterControl
from custom_components.spotnav.loads.hold import LATE

from .test_heat_water_heater_control import H, HEATER, MIN, _outside_windows, _site

pytestmark = pytest.mark.usefixtures("offline_relay")
S = timedelta(seconds=1)
#: SpotNav's own longest off stretch, and the looks it takes to act on it.
LONGEST_OFF = 8 * H + 10 * MIN


class Plug:
    def __init__(self, hass: HomeAssistant, state: str = "on") -> None:
        self.hass, self.real, self.up = hass, state, True
        self.calls: list[str] = []
        #: The link goes down right after the next command has reached the contact (its report is lost).
        self.down_after = False
        #: Commands dropped from now on (the call answers).
        self.lost = False
        hass.states.async_set(HEATER, state)
        for name, value in (("turn_on", "on"), ("turn_off", "off")):
            hass.services.async_register("switch", name, self._handler(value))

    def _handler(self, value: str) -> Any:
        async def handle(call: ServiceCall) -> None:
            if call.data["entity_id"] != HEATER:
                return
            self.calls.append(value)
            if not self.up or self.lost:
                return
            self.real = value
            if self.down_after:
                self.up = self.down_after = False
                return
            self.report()

        return handle

    def report(self) -> None:
        if self.up:
            self.hass.states.async_set(HEATER, self.real)

    def back(self) -> None:
        self.up = True
        self.report()


class Run:
    """Looks with the clock moved along, and the longest time the contact was really off in a row."""

    def __init__(self, freezer: Any, heater: WaterHeaterControl, plug: Plug, at: datetime) -> None:
        self.freezer, self.heater, self.plug, self.at = freezer, heater, plug, at
        self.longest = timedelta(0)
        self.off_since: datetime | None = None

    async def look(self) -> None:
        self.freezer.move_to(self.at)
        await self.heater.async_look(self.at)
        if self.plug.real == "off":
            self.off_since = self.off_since or self.at
            self.longest = max(self.longest, self.at - self.off_since)
        else:
            self.off_since = None

    async def go(self, for_: timedelta, step: timedelta = 30 * S) -> None:
        end = self.at + for_
        while self.at < end:
            self.at += step
            await self.look()

    async def until_written(self) -> None:
        while not self.plug.calls:
            await self.go(30 * S)


async def _start(hass: HomeAssistant, freezer: Any, *, passed: bool = True) -> tuple[Any, Run]:
    """Controlled, at a moment where the next look writes the off; every hour costs the same."""
    site, heater, _switch, now = await _site(hass, freezer)
    plug = Plug(hass)
    heater._prices = lambda at: {  # type: ignore[method-assign]  # noqa: SLF001
        at.replace(minute=0, second=0, microsecond=0) + i * H: 100.0 for i in range(-12, 40)
    }
    heater.rules.kept.last_full = now
    if passed:
        heater.check = {"entity": HEATER, "result": "passed", "at": now.isoformat()}
    run = Run(freezer, heater, plug, now)
    await run.look()
    assert plug.calls == []
    outside = _outside_windows(heater, now)
    run.at = outside - 30 * S if outside > now else now
    return site, run


def _control_off(hass: HomeAssistant, site: Any) -> None:
    block = {"entity_id": HEATER, "control": False, "tank_sensor": None}
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {"water_heater": block}})


def _restarted(run: Run) -> WaterHeaterControl:
    """Home Assistant killed and started again: only what was kept goes on."""
    old = run.heater
    kept = json.loads(json.dumps(old.stored()))
    old.halt()
    fresh = WaterHeaterControl(old.hass, old.shadow, old.control)
    fresh._prices = old._prices  # type: ignore[method-assign]  # noqa: SLF001
    fresh.restore(kept)
    fresh._started = True  # noqa: SLF001
    run.heater = fresh
    return fresh


# ---- an off that shows only after the link was down


@pytest.mark.parametrize("state", ["first_check", "check_passed", "control_off"])
async def test_an_off_that_shows_after_an_outage_is_turned_on_whatever_the_check_or_the_opt_in(
    hass: HomeAssistant, freezer: Any, state: str
) -> None:
    """The off reaches the contact, then the link is down for three minutes: its report and the on that follows are
    lost, and the old "on" still reads. When the off shows it is SpotNav's own."""
    site, run = await _start(hass, freezer, passed=state != "first_check")
    plug = run.plug
    plug.down_after = True
    await run.until_written()
    if state == "control_off":
        _control_off(hass, site)
    await run.go(3 * MIN)
    assert plug.calls == ["off", "on"] and hass.states.get(HEATER).state == "on" and plug.real == "off"
    plug.back()
    await run.go(10 * MIN)
    assert plug.real == "on" and any(item["what"] == "late_off" for item in run.heater.log)
    await run.go(25 * H, 2 * MIN)
    assert run.longest <= LONGEST_OFF
    if state == "control_off":
        assert plug.real == "on" and plug.calls.count("off") == 1


# ---- an old "on" as the first reading


@pytest.mark.parametrize("control", [True, False], ids=["control_on", "control_off"])
@pytest.mark.parametrize("back_with", ["off", "old_on"])
async def test_an_old_on_after_a_time_unreadable_is_no_proof_the_off_is_over(
    hass: HomeAssistant, freezer: Any, back_with: str, control: bool
) -> None:
    """Held off and read back. The switch is unavailable for five minutes and comes back with the "on" its integration
    kept, then reports its real "off" 30 s later. The contact never moved: the off is still SpotNav's."""
    site, run = await _start(hass, freezer)
    plug = run.plug
    await run.until_written()
    await run.go(5 * MIN)
    assert run.heater.held_off and plug.real == "off"
    if not control:
        _control_off(hass, site)
    plug.up = False
    hass.states.async_set(HEATER, "unavailable")
    await run.go(5 * MIN)
    plug.up = True
    if back_with == "old_on":
        hass.states.async_set(HEATER, "on")
        await run.go(30 * S)
        assert plug.calls == ["off"]
    plug.report()
    await run.go(2 * MIN)
    if not control:
        assert plug.calls == ["off", "on"] and plug.real == "on"
    await run.go(26 * H, 2 * MIN)
    assert run.longest <= LONGEST_OFF
    if not control:
        assert plug.real == "on" and plug.calls == ["off", "on"]


async def test_an_old_on_at_the_start_after_a_stop_that_could_not_turn_it_on(hass: HomeAssistant, freezer: Any) -> None:
    """Held off and read back, then Home Assistant is killed. With control off at the start, the first reading is an
    old "on" and the real "off" shows 45 s later: turned on."""
    site, run = await _start(hass, freezer)
    plug = run.plug
    await run.until_written()
    await run.go(5 * MIN)
    assert run.heater.stored()["held_off"] is True and run.heater.stored()["late_off"] is False
    _control_off(hass, site)
    hass.states.async_set(HEATER, "on")
    fresh = _restarted(run)
    run.at += 2 * MIN
    await run.look()
    assert plug.calls == ["off"] and not fresh.held_off and fresh.stored()["late_off"] is True
    run.at += 45 * S
    plug.report()
    await run.go(2 * MIN)
    assert plug.calls == ["off", "on"] and plug.real == "on"


async def test_a_switch_that_really_is_on_after_a_time_unreadable_is_left_alone(hass: HomeAssistant, freezer: Any) -> None:
    """Turned on by a person while it could not be read: nothing is written, and the wait for a late off ends."""
    site, run = await _start(hass, freezer)
    plug = run.plug
    await run.until_written()
    await run.go(5 * MIN)
    _control_off(hass, site)
    hass.states.async_set(HEATER, "unavailable")
    await run.go(5 * MIN)
    plug.real = "on"
    plug.report()
    await run.go(LATE + 5 * MIN, MIN)
    assert plug.calls == ["off"] and run.heater.late_off is None and not run.heater.held_off
    # An off after that time is the person's.
    plug.real = "off"
    plug.report()
    await run.go(30 * MIN, MIN)
    assert plug.calls == ["off"] and plug.real == "off"


async def test_a_user_s_own_off_after_a_time_unreadable_is_theirs(hass: HomeAssistant, freezer: Any) -> None:
    """A user's off in Home Assistant says whose it is, also while SpotNav's own off may still show."""
    site, run = await _start(hass, freezer)
    plug = run.plug
    await run.until_written()
    await run.go(5 * MIN)
    _control_off(hass, site)
    hass.states.async_set(HEATER, "unavailable")
    await run.go(5 * MIN)
    plug.real = "on"
    plug.report()
    await run.go(2 * MIN)
    plug.real = "off"
    hass.states.async_set(HEATER, "off", context=Context(user_id="someone"))
    await run.go(30 * MIN, MIN)
    assert plug.calls == ["off"] and plug.real == "off"


async def test_a_switch_removed_while_held_off_and_unreadable_is_turned_on_when_it_is_back(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Taken out of the settings while it cannot be read; it comes back with an old "on", then its real "off"."""
    site, run = await _start(hass, freezer)
    plug = run.plug
    await run.until_written()
    await run.go(5 * MIN)
    plug.up = False
    hass.states.async_set(HEATER, "unavailable")
    await run.go(2 * MIN)
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {"water_heater": None}})
    await run.go(3 * MIN)
    plug.up = True
    hass.states.async_set(HEATER, "on")
    await run.go(30 * S)
    plug.report()
    await run.go(5 * MIN)
    assert plug.real == "on"


# ---- an on that is never seen


async def test_an_on_that_is_never_seen_is_written_again_every_five_minutes(hass: HomeAssistant, freezer: Any) -> None:
    """The longest off stretch's on is dropped every time: written again every `RETRY_ON`, also while paused."""
    _site_entry, run = await _start(hass, freezer)
    plug = run.plug
    await run.until_written()
    await run.go(5 * MIN)
    run.heater.rules.kept.off_since = run.at - 8 * H
    plug.lost = True
    await run.go(H)
    ons = plug.calls.count("on")
    assert 8 <= ons <= H // RETRY_ON, f"{ons} ons in an hour"
    plug.lost = False
    await run.go(RETRY_ON + MIN)
    assert plug.real == "on" and not run.heater.held_off


async def test_the_first_on_after_an_off_never_waits_for_the_retry(hass: HomeAssistant, freezer: Any) -> None:
    """An on dropped once, then control is turned off: the next on is the retry's, within `RETRY_ON`."""
    site, run = await _start(hass, freezer)
    plug = run.plug
    await run.until_written()
    await run.go(5 * MIN)
    _control_off(hass, site)
    await run.go(30 * S)
    assert plug.calls == ["off", "on"] and plug.real == "on"


# ---- an owed switch already seen on, and a second time away


async def _owed_and_seen_on(hass: HomeAssistant, freezer: Any) -> tuple[Run, datetime]:
    """An off not seen, then the switch is taken out of the settings: its on is written and read. It stays owed while
    the off may still show; when that began."""
    site, run = await _start(hass, freezer)
    plug = run.plug
    plug.lost = True
    await run.until_written()
    plug.lost = False
    began = run.at
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {"water_heater": None}})
    await run.go(3 * MIN)
    assert plug.calls == ["off", "on"] and len(run.heater.owed) == 1 and run.heater.owed[0].seen_on
    return run, began


async def test_a_time_unreadable_gives_an_owed_switch_already_seen_on_no_further_hour(hass: HomeAssistant, freezer: Any) -> None:
    run, began = await _owed_and_seen_on(hass, freezer)
    await run.go(7 * MIN)
    hass.states.async_set(HEATER, "unavailable")
    await run.go(5 * MIN)
    hass.states.async_set(HEATER, "on")
    while run.at < began + LATE + 3 * MIN:
        await run.go(MIN)
    assert run.heater.owed == [], "owed for an hour more after the time away"


@pytest.mark.parametrize("seen", [True, False])
async def test_a_restart_gives_an_owed_switch_already_seen_on_no_further_hour(hass: HomeAssistant, freezer: Any, seen: bool) -> None:
    """Kept as owed with no off on its way. Seen on before the restart: its "on" ends it. Not seen: that reading may
    be an old one, so one on and an hour more."""
    site, run = await _start(hass, freezer)
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {"water_heater": None}})
    kept = json.loads(json.dumps(run.heater.stored()))
    kept.update(entity=None, registry_id=None, held_off=False)
    kept["owed"] = [{"entity": HEATER, "registry_id": None, "since": run.at.isoformat(), "late_off": False, "seen_on": seen}]
    fresh = WaterHeaterControl(hass, run.heater.shadow, run.heater.control)
    fresh.restore(kept)
    fresh._started = True  # noqa: SLF001
    run.heater.halt()
    run.heater = fresh
    await run.go(2 * MIN)
    assert run.plug.calls == ([] if seen else ["on"]) and len(fresh.owed) == (0 if seen else 1)


async def test_an_owed_switch_gets_one_on_after_each_time_unreadable(hass: HomeAssistant, freezer: Any) -> None:
    """Held off, taken out of the settings, and its ons are dropped: one on at once after every time away."""
    site, run = await _start(hass, freezer)
    plug = run.plug
    await run.until_written()
    await run.go(5 * MIN)
    plug.lost = True
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {"water_heater": None}})
    await run.go(4 * MIN)
    assert plug.calls.count("on") == 2
    for spell in (1, 2):
        hass.states.async_set(HEATER, "unavailable")
        await run.go(2 * MIN)
        hass.states.async_set(HEATER, "off")
        await run.go(MIN)
        assert plug.calls.count("on") == 2 + spell, f"no on after time away number {spell}"
