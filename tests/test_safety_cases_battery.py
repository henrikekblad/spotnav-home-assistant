"""What cannot be verified of a grid charge on a plant whose administrator accepted the HA-down risk
(`battery/control/status.Status.safety_cases`), for the safety notices: a hand-back whose writes are not taken (contact
lost) and one given up (SpotNav cannot stop the charge). Never for one write not taken, for another action, or where
the risk was not accepted. Nothing reaches a device."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta, timezone
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_mock_service
from homeassistant.util import dt as dt_util

from custom_components.spotnav.notifications.safety import CASE_BATTERY_CONTACT, CASE_BATTERY_STOP

from custom_components.spotnav.battery import commands, gate
from custom_components.spotnav.battery.control import BatteryControl, store_key
from custom_components.spotnav.battery.control import safety as safety_module
from custom_components.spotnav.battery.executor import Executor
from custom_components.spotnav.const import CONF_MAIN_FUSE_A
from custom_components.spotnav.notifications.safety_notice import SafetyNotice
from tests.battery_control_fakes import T0
from tests.battery_control_fakes import inputs as fake_inputs

from .test_battery_control import _accept_ha_down, _looks, _plant_silent, _site, _started
from .test_battery_control_golden_brands import World, _for
from .test_battery_control_golden_brands import world as world  # noqa: PLC0414 - the fixture
from .test_battery_goodwe_tesla import _goodwe
from .test_battery_goodwe_tesla import run as goodwe_run

pytestmark = pytest.mark.usefixtures("offline_relay")


async def _silent_run(hass: Any, monkeypatch: Any, hass_storage: Any, *, accept: bool = True) -> tuple[Any, Any, Any, Any]:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    if accept:
        _accept_ha_down(hass, site)
    now = await _looks(control, dt_util.now(), 6)
    assert not accept or (control.executor.state.phase == "active" and control.executor.state.action == "grid_charge")
    assert control.safety_cases(now) == []
    return site, control, plant, now


# Three hours of a silent plant, look by look: ~3 s alone, but past the default 60 s near the end of the CI's
# hour-long serial run. Three minutes keeps a real hang failing.
@pytest.mark.timeout(180)
async def test_a_long_outage_is_one_occurrence_contact_lost_then_cannot_stop_and_never_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """F3 on the real path and the real notice: every entity of the plant unavailable for three hours. The executor
    rides the silence out, hands back, gives up, and tries the given-up restore again every quarter of an hour: two
    messages in all, under one tag."""
    from custom_components.spotnav import texts
    from custom_components.spotnav.notifications.phone_store import PhoneStore
    from custom_components.spotnav.notifications.phones import Phone
    from custom_components.spotnav.runtime import domain_data

    site, control, plant, now = await _silent_run(hass, monkeypatch, hass_storage)
    await texts.async_load(hass)
    store = PhoneStore(hass)
    store._phones = (Phone(id="ph_000000000001", name="Pixel", notify="mobile_app_pixel", on=True, events=("safety",)),)  # noqa: SLF001
    domain_data(hass).phones = store
    calls = async_mock_service(hass, "notify", "mobile_app_pixel")
    notice = SafetyNotice(hass, "site_b", {"battery control": control.safety_cases})
    back = _plant_silent(hass, monkeypatch, plant)
    seen: list[tuple[int, str]] = []
    phases: set[str] = set()
    for look in range(1, 3 * 360 + 1):
        now = await _looks(control, now, 1)
        phases.add(f"{control.executor.state.phase}:{control.executor.state.reason}")
        codes = [case.code for case in control.safety_cases(now)]
        if codes and (not seen or seen[-1][1] != codes[0]):
            seen.append((look * 10, codes[0]))
        if look % 6 == 0:
            notice.update(now.astimezone(timezone.utc).replace(hour=12))
            await hass.async_block_till_done()
    assert "restoring:restore_again" in phases, "the given-up restore was tried again meanwhile"
    assert [code for _at, code in seen] == [CASE_BATTERY_CONTACT, CASE_BATTERY_STOP], "never back to contact lost"
    assert 240 <= seen[0][0] <= 420, "after the ride-out and one retry: minutes, never one lost answer"
    mine = [call.data for call in calls if "_site_b_" in call.data["data"]["tag"]]
    assert [item["message"][:22] for item in mine] == ["SpotNav lost contact w", "SpotNav cannot confirm"]
    assert len({item["data"]["tag"] for item in mine}) == 1
    # Kept: a restart knows that what is being handed back was the uncapped grid charge.
    kept = hass_storage[store_key(site.entry_id)]["data"]["gate"]["uncapped_charge"]
    assert kept["stage"] == CASE_BATTERY_STOP and safety_module.read_watch(json.loads(json.dumps(kept))) == kept
    # The plant answers again: the hand-back is written again and read back.
    back()
    for _ in range(120):
        now = await _looks(control, now, 1)
        if not control.safety_cases(now):
            break
    assert control.safety_cases(now) == [] and control.uncapped_charge is None
    await control.async_stop()


async def test_nothing_is_told_where_the_risk_was_not_accepted(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    _site_entry, control, plant, now = await _silent_run(hass, monkeypatch, hass_storage, accept=False)
    _plant_silent(hass, monkeypatch, plant)
    for _ in range(200):
        now = await _looks(control, now, 1)
        assert control.safety_cases(now) == [], "the charge is capped for the house: the fuse holds without Home Assistant"
    assert control.uncapped_charge is None
    await control.async_stop()


# ------------------------------------------------------------------------------- the other recipes' real paths


async def _silent_brand(site_world: World, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    """A grid charge with the risk accepted for this brand, then every entity of the plant unavailable for 40 minutes:
    when each case was first told (s)."""
    site_world.plan = ("grid_charge", 3.0, None)
    control = await site_world.running()
    setup = gate.ha_down_setup(site_world.site.data.get(CONF_MAIN_FUSE_A), site_world.brand)
    hass.config_entries.async_update_entry(
        site_world.site, data={**site_world.site.data, gate.CONF_ACCEPT_HA_DOWN: True, gate.CONF_ACCEPT_HA_DOWN_SETUP: setup}
    )
    await site_world.looks(control, 12)
    assert control.executor.state.action == "grid_charge" and control.uncapped_charge is not None
    for entry in list(er.async_get(hass).entities.values()):
        state = hass.states.get(entry.entity_id)
        if entry.platform != "spotnav" and state is not None:
            hass.states.async_set(entry.entity_id, "unavailable", dict(state.attributes))
    monkeypatch.setattr(BatteryControl, "_battery_power", lambda self: (None, None))
    site_world.plant.read_only = True
    fake = getattr(site_world.plant, "fake", None)
    if hasattr(fake, "unread"):
        # A plant that shows its entities again at every look (Solis's): its command role reads nothing from now on.
        fake.unread = True
    seen: list[tuple[int, str]] = []
    for look in range(240):
        await site_world.looks(control, 1)
        codes = [case.code for case in control.safety_cases(site_world.now)]
        if codes and (not seen or seen[-1][1] != codes[0]):
            seen.append((look * 10, codes[0]))
    return seen


@_for("solis")
async def test_a_command_left_alone_because_its_role_does_not_read_is_told_as_contact_lost(
    world: World, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """Solis holds its whole command in one role with a lease (stated by the maker, not measured here): with that
    role unreadable the hand-back writes nothing, waits the lease's five minutes for a reading (after them SpotNav's
    own command has ended by itself) and ends. That the charge ended is not known: told, once the silence's grace
    has passed after that.

    The role must really read nothing here. This plant shows its entities again at every look, so until it was made
    unreadable (`Hybrid.unread`) the stop was in fact written and read back, and the case was told only because a
    hand-back right after a change of rate took SpotNav's own force for someone else's (issue 33)."""
    seen = await _silent_brand(world, hass, monkeypatch)
    assert [code for _at, code in seen] == [CASE_BATTERY_CONTACT] and 400 <= seen[0][0] <= 500


@_for("ecoflow")
async def test_a_recipe_whose_command_ends_by_its_own_silence_tells_nothing(
    world: World, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """EcoFlow's command lives only while it is renewed (the recipe's dead-man, stated: its hardware test is still
    to be run in the field): the executor counts the hand-back as whole, and nothing is told."""
    assert await _silent_brand(world, hass, monkeypatch) == []


class _Shell:
    """What `safety.watch` reads of the `BatteryControl`, around a pure executor."""

    def __init__(self, executor: Any) -> None:
        self.executor, self.uncapped_charge, self.accepted = executor, None, True
        self._started = True
        self.enabled, self.power = True, (None, None)

    def _battery_power(self) -> tuple[float | None, float | None]:
        return self.power

    def options(self) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(enabled=self.enabled)

    def _charge_limits(self, _now: Any, _options: Any, *, phased: bool) -> tuple[float, None]:
        return 5.0, None

    def _cap_rule(self, *_args: Any) -> str:
        return "accepted" if self.accepted else "conservative"


def _steps(shell: _Shell, battery: Any, now: Any, looks: int, action: str, rate: float = 0.0) -> Any:
    for _ in range(looks):
        now, results = goodwe_run(shell.executor, battery, now, 1, action, rate)
        look = fake_inputs(battery, now, action, rate)
        safety_module.watch(shell, shell.executor, look, results[0].events)
    return now


def test_goodwe_a_hand_back_the_plant_does_not_keep_is_told_and_one_it_keeps_is_not() -> None:
    """F4 (GoodWe: its hand-back is watched for 15 minutes, `settle_s`). When the inverter shows SpotNav's charging
    mode again the executor writes the hand-back again with no action, then blocks: the state no longer says that it
    was the grid charge; the watch does."""
    executor, battery = _goodwe()
    shell = _Shell(executor)
    now = _steps(shell, battery, T0, 12, "grid_charge", 3.0)
    assert executor.state.action == "grid_charge" and shell.uncapped_charge is not None
    now = _steps(shell, battery, now + timedelta(hours=1), 12, "self_consume")
    assert executor.state.phase == "idle" and executor.state.settle and battery.states["operation_mode"] == "general"
    for _ in range(100):
        now = _steps(shell, battery, now, 1, "self_consume")
        assert safety_module.cases(shell, now) == [], "handed back whole and being watched: nothing to tell"
    assert not executor.state.settle and shell.uncapped_charge is None, "kept for the watch's 15 minutes: over"

    # Again, and this time the inverter goes back to the charging mode after each hand-back.
    now = _steps(shell, battery, now + timedelta(hours=1), 12, "grid_charge", 3.0)
    charging = dict(battery.states)
    now = _steps(shell, battery, now + timedelta(hours=1), 12, "self_consume")
    for _ in range(40):
        if (executor.state.blocked or "").startswith("restore_not_held"):
            break
        battery.states.update(charging)
        now = _steps(shell, battery, now + timedelta(minutes=1), 12, "self_consume")
    assert (executor.state.blocked or "").startswith("restore_not_held") and executor.state.action is None
    assert [case.code for case in safety_module.cases(shell, now)] == [CASE_BATTERY_STOP]
    # Over a restart: the watch is kept; a record without it (3.0.0b10's) reads as none.
    shell.uncapped_charge = safety_module.read_watch(json.loads(json.dumps(shell.uncapped_charge)))
    assert safety_module.read_watch(None) is None and safety_module.read_watch({"stage": "battery_stop"}) is None
    battery.states.update(charging)
    now = _steps(shell, battery, now, 6, "self_consume")
    assert [case.code for case in safety_module.cases(shell, now)] == [CASE_BATTERY_STOP]
    # Set back by hand: the inverter reads its normal mode, the block ends by itself and so does the case.
    battery.states.update({"operation_mode": "general", "eco_power": "0", "eco_soc": "0"})
    now = _steps(shell, battery, now, 3, "self_consume")
    assert executor.state.phase == "idle" and safety_module.cases(shell, now) == [] and shell.uncapped_charge is None


@pytest.mark.parametrize("control", [c for c in commands.CONTROLS if c.supports("grid_charge")], ids=lambda c: c.brand)
@pytest.mark.parametrize(
    ("state", "told"),
    [
        ({"phase": "restoring", "action": "grid_charge", "retries": {"x": (1, T0)}}, None),
        ({"phase": "restoring", "action": None, "retries": {"x": (2, T0)}}, CASE_BATTERY_CONTACT),
        ({"phase": "blocked", "action": None, "blocked": "restore_not_held:x"}, CASE_BATTERY_STOP),
        ({"phase": "blocked", "action": "grid_charge", "blocked": "restore_failed:x", "unrestored": ("x",)}, CASE_BATTERY_STOP),
        ({"phase": "blocked", "action": None, "blocked": "write_not_taken:x:read_only"}, None),
        ({"phase": "idle", "action": None}, None),
    ],
    ids=["one write not taken", "the hand-back written again with no action", "not kept", "given up", "blocked with nothing standing", "idle"],
)
def test_every_recipe_with_a_grid_charge_is_told_by_the_same_states(control: Any, state: dict[str, Any], told: str | None) -> None:
    """The watch reads only what every recipe's executor has (its phase, its block, its retries), never the action:
    the paths that end with no action (`_settle`, a late write, an unload and a restart) are told as the others."""
    executor = Executor(control)
    shell = _Shell(executor)
    shell.uncapped_charge = safety_module.read_watch({"since": T0.isoformat()})
    executor.state = replace(executor.state, **state)
    assert [case.code for case in safety_module.cases(shell, T0 + timedelta(minutes=1))] == ([] if told is None else [told])
    assert all(case.group == "battery" for case in safety_module.cases(shell, T0 + timedelta(minutes=1)))


async def test_a_plant_silent_for_a_minute_and_a_half_in_a_grid_charge_tells_nothing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    _accept_ha_down(hass, site)
    now = await _looks(control, dt_util.now(), 6)
    back = _plant_silent(hass, monkeypatch, plant)
    for look in range(60):
        if look == 9:
            back()
        now = await _looks(control, now, 1)
        assert control.safety_cases(now) == []
    await control.async_stop()


async def test_the_battery_answers_not_judged_until_its_store_is_read(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """Before the start has read the gate's record, the watch is not known: "not judged", so a case told before the
    restart stands, never an empty answer that takes it off."""
    _site_entry, controller, _plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = BatteryControl(hass, controller)
    assert control.safety_cases(dt_util.now()) is None
    await control.async_start()
    assert control.safety_cases(dt_util.now()) == []
    await control.async_stop()


def _look_at(now: Any, power_kw: float | None) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(now=now, facts=SimpleNamespace(power_kw=power_kw), battery_age_s=5.0)


@pytest.mark.parametrize("control", [c for c in commands.CONTROLS if c.supports("grid_charge")][:1], ids=lambda c: c.brand)
def test_a_hand_back_read_back_in_full_but_blocked_by_the_days_write_cap_is_clean(control: Any) -> None:
    """Every role read back, and the day's write cap blocks what comes next: the watch ends. A later solar charge
    above the rate that counts as charging is never told as contact lost."""
    executor = Executor(control)
    shell = _Shell(executor)
    executor.state = replace(executor.state, phase="active", action="grid_charge")
    safety_module.watch(shell, executor, _look_at(T0, 3.0), [])
    assert shell.uncapped_charge is not None
    executor.state = replace(executor.state, phase="blocked", blocked="daily_write_cap", action=None)
    safety_module.watch(shell, executor, _look_at(T0 + timedelta(minutes=1), 3.0), [{"kind": "handed_back", "clean": False}])
    for minutes in range(2, 30):
        assert safety_module.cases(shell, T0 + timedelta(minutes=minutes)) == [], "a false contact lost"
    assert shell.uncapped_charge is None


@pytest.mark.parametrize("control", [c for c in commands.CONTROLS if c.supports("grid_charge")][:1], ids=lambda c: c.brand)
def test_the_watch_ends_when_another_action_that_replaced_the_grid_charge_is_handed_back_clean(control: Any) -> None:
    executor = Executor(control)
    shell = _Shell(executor)
    executor.state = replace(executor.state, phase="active", action="grid_charge")
    safety_module.watch(shell, executor, _look_at(T0, 3.0), [])
    executor.state = replace(executor.state, action="hold")
    safety_module.watch(shell, executor, _look_at(T0 + timedelta(minutes=1), 2.0), [])
    assert shell.uncapped_charge is not None
    executor.state = replace(executor.state, phase="idle", action=None)
    safety_module.watch(shell, executor, _look_at(T0 + timedelta(minutes=2), 2.0), [{"kind": "handed_back", "clean": True}])
    assert safety_module.cases(shell, T0 + timedelta(minutes=30)) == [] and shell.uncapped_charge is None


@pytest.mark.parametrize("how", ["control_off", "acceptance_withdrawn"])
def test_turning_control_off_or_withdrawing_the_acceptance_keeps_the_case_until_the_battery_reads_not_charging(how: str) -> None:
    control = next(c for c in commands.CONTROLS if c.supports("grid_charge"))
    executor = Executor(control)
    shell = _Shell(executor)
    shell.uncapped_charge = safety_module.read_watch({"since": T0.isoformat(), "stage": CASE_BATTERY_CONTACT})
    executor.state = replace(executor.state, phase="idle", action=None)
    if how == "control_off":
        shell.enabled = False
    else:
        shell.accepted = False
    shell.power = (3.0, 5.0)
    for minutes in range(1, 60):
        assert [case.code for case in safety_module.cases(shell, T0 + timedelta(minutes=minutes))] == [CASE_BATTERY_CONTACT]
    shell.power = (2.0, 600.0)
    assert safety_module.cases(shell, T0 + timedelta(hours=1)) != [], "an old reading says nothing"
    shell.power = (0.0, 5.0)
    assert safety_module.cases(shell, T0 + timedelta(hours=1)) == [] and shell.uncapped_charge is None


async def test_the_case_ends_once_when_its_battery_or_plant_is_gone_from_the_registry(hass: HomeAssistant, caplog: Any) -> None:
    from types import SimpleNamespace

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.spotnav.const import CONF_BATTERY_AGGREGATE_POWER_ENTITY

    control = next(c for c in commands.CONTROLS if c.supports("grid_charge"))
    plant = MockConfigEntry(domain="sigen")
    plant.add_to_hass(hass)
    registry = er.async_get(hass)
    battery = registry.async_get_or_create("sensor", "sigen", "battery_power", config_entry=plant)
    mode = registry.async_get_or_create("select", "sigen", "ems_mode", config_entry=plant)
    for gone in ("battery", "plant"):
        executor = Executor(control)
        shell = _Shell(executor)
        shell.hass, shell.site = hass, SimpleNamespace(config={CONF_BATTERY_AGGREGATE_POWER_ENTITY: battery.entity_id})
        executor.state = replace(executor.state, phase="active", action="grid_charge", entities={"mode": mode.entity_id})
        safety_module.watch(shell, executor, _look_at(T0, 3.0), [])
        assert shell.uncapped_charge["battery"][0] == battery.entity_id and shell.uncapped_charge["plant"] == [plant.entry_id]
        kept = safety_module.read_watch(json.loads(json.dumps({**shell.uncapped_charge, "stage": CASE_BATTERY_STOP})))
        shell.uncapped_charge = kept
        executor.state = replace(executor.state, phase="blocked", action=None, blocked="restore_failed:mode")
        shell.power = (3.0, 5.0)
        assert [case.code for case in safety_module.cases(shell, T0 + timedelta(minutes=5))] == [CASE_BATTERY_STOP]
        if gone == "battery":
            registry.async_remove(battery.entity_id)
        else:
            await hass.config_entries.async_remove(plant.entry_id)
        assert safety_module.cases(shell, T0 + timedelta(minutes=6)) == [] and shell.uncapped_charge is None
        assert safety_module.cases(shell, T0 + timedelta(minutes=7)) == []
        if gone == "battery":
            battery = registry.async_get_or_create("sensor", "sigen", "battery_power_new", config_entry=plant)
    assert caplog.text.count("is gone from Home Assistant") == 2, "once each"


async def test_a_watch_that_raises_anything_never_drops_the_steps_writes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], caplog: Any
) -> None:
    from homeassistant.exceptions import HomeAssistantError

    def broken(*_args: Any) -> None:
        raise HomeAssistantError("a registry that cannot be read")

    from types import SimpleNamespace

    from tests.battery_patch import patch  # noqa: PLC0415

    # The shell reaches the watch through its `safety` global: replace that, with every other name kept.
    patch(monkeypatch, "safety", SimpleNamespace(**{**vars(safety_module), "watch": broken}))
    site, controller, _plant = await _site(hass, monkeypatch, hass_storage, main_fuse_a=20.0)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    _accept_ha_down(hass, site)
    await _looks(control, dt_util.now(), 6)
    assert control.executor.state.phase == "active" and control.executor.state.action == "grid_charge"
    assert control._look_failures == {"safety_watch"}  # noqa: SLF001
    # Said once per control (the site's own and this one), never at each step.
    assert sum("the safety_watch failed" in r.getMessage() for r in caplog.records if r.levelname == "WARNING") <= 2
    await control.async_stop()


def _alphaess_watched(*, fresh: bool, looks: int = 200) -> tuple[_Shell, Any, list[list[str]]]:
    """An Alpha ESS grid charge whose power is refused (above the dispatch power's range): the values before it are
    written, the dispatch is never turned on, the charge is handed back and blocked. The watch follows every step;
    `fresh`: the battery's power is read at every look, else it goes stale once the hand-back is over (contact
    lost)."""
    from tests.test_battery_alphaess import _plant

    executor, plant = _plant(ac_limit_kw=3.0)
    shell = _Shell(executor)
    now, failed = T0, ()
    told: list[list[str]] = []
    for look in range(looks):
        action, rate = ("grid_charge", 4.0) if look < 20 else ("self_consume", 0.0)
        power = plant.at(now).power_kw()
        look_in = replace(
            fake_inputs(plant, now, action, rate, power_kw=power, failed=failed),
            battery_age_s=5.0 if fresh or look < 25 else 900.0,
        )
        result = executor.step(look_in)
        safety_module.watch(shell, executor, look_in, result.events)
        failed = tuple(op.role for op in result.ops if not plant.apply(op))
        told.append([case.code for case in safety_module.cases(shell, now) or []])
        now += timedelta(seconds=10)
    assert plant.blocks == [] and max(plant.charged) == 0.0, "nothing ever started"
    return shell, executor, told


def test_a_grid_charge_that_never_took_tells_no_lost_contact_while_the_battery_reads_not_charging() -> None:
    """A hardware test's charge step aborted on a write not taken before the dispatch was turned on: the hand-back
    ends blocked with a write still watched, and the battery reads as not charging. No lost contact to tell."""
    shell, executor, told = _alphaess_watched(fresh=True)
    assert (executor.state.blocked or "").startswith("write_not_taken")
    assert shell.uncapped_charge is None or shell.uncapped_charge["took"] is False
    assert all(codes == [] for codes in told), "a false contact lost"


def test_a_grid_charge_that_never_took_is_still_told_when_the_battery_no_longer_reads() -> None:
    _shell, executor, told = _alphaess_watched(fresh=False)
    assert (executor.state.blocked or "").startswith("write_not_taken")
    assert [CASE_BATTERY_CONTACT] in told, "no fresh reading: whether a charge runs cannot be told"


def test_a_grid_charge_that_took_is_told_as_before_and_a_kept_watch_without_the_record_counts_as_taken() -> None:
    control = next(c for c in commands.CONTROLS if c.supports("grid_charge"))
    executor = Executor(control)
    shell = _Shell(executor)
    executor.state = replace(executor.state, phase="active", action="grid_charge")
    safety_module.watch(shell, executor, _look_at(T0, 3.0), [])
    assert shell.uncapped_charge["took"] is True, "the battery read as charging"
    executor.state = replace(executor.state, phase="blocked", blocked="write_not_taken:x:service_failed", action=None)
    safety_module.watch(shell, executor, _look_at(T0 + timedelta(minutes=1), 3.0), [{"kind": "handed_back", "clean": False}])
    assert [case.code for case in safety_module.cases(shell, T0 + timedelta(minutes=10))] == [CASE_BATTERY_CONTACT]
    assert safety_module.read_watch({"since": T0.isoformat()})["took"] is True
