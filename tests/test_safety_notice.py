"""The safety notices (`notifications/safety.py`, `notifications/safety_notice.py`): a protection that cannot be
verified is told once, reminded once a day, cleared when it works again, not told at night where it can wait, and
only to the phones that want the event; the card's and the app's view; what is kept."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.notifications import safety
from custom_components.spotnav.notifications.phone_store import PhoneStore
from custom_components.spotnav.notifications.phones import AppLink, Phone
from custom_components.spotnav.notifications.safety import CLEAR_AFTER, REMIND, Row, SafetyCase, step, told
from custom_components.spotnav.notifications.safety_notice import (
    HOURLY_LIMIT, MAX_BACKOFF, RETRY, UNJUDGED_FOR, SafetyNotice, store_key,
)
from custom_components.spotnav.runtime import domain_data

#: 2026-11-30 in Stockholm (UTC+1): 13:00, 23:30 and the next morning's 07:00.
_DAY = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
_NIGHT = datetime(2026, 11, 30, 22, 30, tzinfo=timezone.utc)
_MORNING = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
_SITE = "site1"
_MIN = timedelta(minutes=1)

_SPA = SafetyCase(safety.CASE_SPA_FROST, "Hot tub")
_HEATER = SafetyCase(safety.CASE_WATER_HEATER_OFF, "Water heater")


# ------------------------------------------------------------------------------------------------- the rules, pure


def test_a_case_is_told_once_and_reminded_after_a_day() -> None:
    first = step({}, [_SPA], _DAY, quiet=False)
    assert first.tell == ((_SPA, False),) and not first.clear
    rows = told(first.rows, _SPA, _DAY, ("mobile_app_pixel",))
    for minutes in (1, 60, 23 * 60 + 59):
        again = step(rows, [_SPA], _DAY + timedelta(minutes=minutes), quiet=False)
        assert not again.tell and not again.clear, "told once while it stands"
        rows = again.rows
    due = step(rows, [_SPA], _DAY + REMIND, quiet=False)
    assert due.tell == ((_SPA, True),), "a reminder once a day"
    rows = told(due.rows, _SPA, _DAY + REMIND, ("mobile_app_pixel",))
    assert not step(rows, [_SPA], _DAY + REMIND + _MIN, quiet=False).tell
    assert rows[_SPA.id].since == _DAY, "when it began is kept through a reminder"


def test_a_case_not_told_is_tried_again() -> None:
    first = step({}, [_SPA], _DAY, quiet=False)
    assert step(first.rows, [_SPA], _DAY + _MIN, quiet=False).tell == ((_SPA, False),), "not marked told: again"


def test_a_case_clears_itself_only_after_it_has_been_gone_a_while() -> None:
    rows = told(step({}, [_SPA], _DAY, quiet=False).rows, _SPA, _DAY, ("mobile_app_pixel",))
    blink = step(rows, [], _DAY + _MIN, quiet=False)
    assert not blink.clear and blink.rows[_SPA.id].gone_since == _DAY + _MIN
    back = step(blink.rows, [_SPA], _DAY + 2 * _MIN, quiet=False)
    assert not back.tell and not back.clear and back.rows[_SPA.id].gone_since is None, "one occurrence, not two"
    gone = step(back.rows, [], _DAY + 3 * _MIN, quiet=False)
    done = step(gone.rows, [], _DAY + 3 * _MIN + CLEAR_AFTER, quiet=False)
    assert [row.case for row in done.clear] == [_SPA] and done.clear[0].phones == ("mobile_app_pixel",)
    assert done.rows == {}
    assert step(done.rows, [_SPA], _DAY + timedelta(hours=1), quiet=False).tell == ((_SPA, False),), "a new occurrence"


def test_a_case_that_can_wait_is_not_told_at_night_and_an_urgent_one_is() -> None:
    night = step({}, [_SPA, _HEATER], _NIGHT, quiet=True)
    assert night.tell == ((_SPA, False),)
    rows = told(night.rows, _SPA, _NIGHT, ())
    assert not step(rows, [_SPA, _HEATER], _NIGHT + _MIN, quiet=True).tell
    morning = step(rows, [_SPA, _HEATER], _MORNING, quiet=False)
    assert morning.tell == ((_HEATER, False),), "told in the morning if it still stands"
    # A reminder is never sent at night, an urgent case's neither: at the first look after 07:00.
    old = told(step({}, [_SPA], _NIGHT - REMIND, quiet=True).rows, _SPA, _NIGHT - REMIND, ())
    assert not step(old, [_SPA], _NIGHT + _MIN, quiet=True).tell
    assert step(old, [_SPA], _MORNING, quiet=False).tell == ((_SPA, True),)
    assert not step(rows, [_SPA], _MORNING, quiet=False).tell, "gone by the morning: never told"


def test_two_of_one_code_are_two_cases_and_a_row_survives_the_store() -> None:
    a = SafetyCase(safety.CASE_RELAY_LEFT, "switch.a", key="switch.a")
    b = SafetyCase(safety.CASE_RELAY_LEFT, "switch.b", key="switch.b")
    found = step({}, [a, b], _DAY, quiet=False)
    assert [case.id for case, _ in found.tell] == ["relay_left:switch.a", "relay_left:switch.b"]
    row = told(found.rows, a, _DAY, ("mobile_app_pixel",))[a.id]
    assert Row.from_stored(row.stored()) == row
    assert Row.from_stored({**row.stored(), "code": "a_later_release's"}) is None
    assert Row.from_stored({"code": safety.CASE_SPA_FROST}) is None and Row.from_stored("x") is None
    assert all(code in safety.CASES for code in safety.URGENT | safety.BATTERY_CASES)


# ---------------------------------------------------------------------------------------------------- the shell


class _Phones(PhoneStore):
    def __init__(self, hass: HomeAssistant, phones: tuple[Phone, ...]) -> None:
        super().__init__(hass)
        self._phones = phones


def _phone(service: str, *, events: tuple[str, ...] = ("safety",), chargers: tuple[str, ...] | None = None, on: bool = True) -> Phone:
    return Phone(id=f"ph_{abs(hash(service)) % 16**12:012x}", name=service, notify=service, on=on, events=events, chargers=chargers)


class _World:
    def __init__(self, hass: HomeAssistant, phones: tuple[Phone, ...]) -> None:
        self.cases: list[SafetyCase] | None = []
        self.other: list[SafetyCase] = []
        self.fails = False
        domain_data(hass).phones = _Phones(hass, phones)
        self.hass = hass
        self.notice = SafetyNotice(hass, _SITE, {"spa": self._source, "heater": lambda _now: list(self.other)})
        self.pixel = async_mock_service(hass, "notify", "mobile_app_pixel")
        self.ipad = async_mock_service(hass, "notify", "mobile_app_ipad")

    def _source(self, _now: datetime) -> list[SafetyCase]:
        if self.fails:
            raise ValueError("a control that cannot be asked")
        return None if self.cases is None else list(self.cases)

    async def look(self, now: datetime) -> None:
        self.notice.update(now)
        await self.hass.async_block_till_done()

    async def restart(self) -> SafetyNotice:
        """Home Assistant restarted: a new notice on what the old one kept."""
        await self.notice._store.async_save({"rows": [row.stored() for row in self.notice._rows.values()]})  # noqa: SLF001
        self.notice.async_shutdown()
        self.notice = SafetyNotice(self.hass, _SITE, {"spa": self._source, "heater": lambda _now: list(self.other)})
        return self.notice


def _sent(calls: list[Any]) -> list[dict]:
    return [call.data for call in calls if call.data.get("message") != "clear_notification"]


def _cleared(calls: list[Any]) -> list[dict]:
    return [call.data for call in calls if call.data.get("message") == "clear_notification"]


async def _world(hass: HomeAssistant, *phones: Phone) -> _World:
    from custom_components.spotnav import texts

    await texts.async_load(hass)
    await hass.config.async_set_time_zone("Europe/Stockholm")
    return _World(hass, phones or (_phone("mobile_app_pixel"),))


async def test_told_once_reminded_after_a_day_and_taken_off_when_it_works_again(hass: HomeAssistant) -> None:
    world = await _world(hass)
    world.notice.update(_DAY)
    await hass.async_block_till_done()
    assert not world.pixel, "nothing stands: nothing told"
    world.cases = [_SPA]
    for minutes in (1, 2, 30, 600):
        world.notice.update(_DAY + timedelta(minutes=minutes))
    await hass.async_block_till_done()
    sent = _sent(world.pixel)
    assert len(sent) == 1, "once"
    assert sent[0]["title"] == "SpotNav · Safety"
    assert sent[0]["message"].startswith("The spa's water is at 10 °C or below") and "Hot tub" in sent[0]["message"]
    assert sent[0]["data"]["tag"] == f"spotnav_site_{_SITE}_safety_spa_frost"
    assert sent[0]["data"]["channel"] == "SpotNav" and sent[0]["data"]["priority"] == "high"
    world.notice.update(_DAY + _MIN + REMIND)
    await hass.async_block_till_done()
    assert len(_sent(world.pixel)) == 2, "a reminder after a day"
    assert _sent(world.pixel)[1]["data"]["tag"] == sent[0]["data"]["tag"], "the same tag: it replaces the first"
    world.cases = []
    later = _DAY + 2 * REMIND
    world.notice.update(later)
    await hass.async_block_till_done()
    assert not _cleared(world.pixel), "not at the first look without it"
    world.notice.update(later + CLEAR_AFTER)
    await hass.async_block_till_done()
    assert [call["data"]["tag"] for call in _cleared(world.pixel)] == [sent[0]["data"]["tag"]]
    assert world.notice.view() == []
    world.notice.update(later + 2 * CLEAR_AFTER)
    await hass.async_block_till_done()
    assert len(_cleared(world.pixel)) == 1 and len(_sent(world.pixel)) == 2


async def test_not_told_to_a_phone_that_turned_the_event_off_or_is_off(hass: HomeAssistant) -> None:
    world = await _world(
        hass,
        _phone("mobile_app_pixel", events=("plan_at_risk", "pool_season")),
        _phone("mobile_app_ipad", on=False),
    )
    world.cases = [_SPA]
    world.notice.update(_DAY)
    world.notice.update(_DAY + _MIN)
    await hass.async_block_till_done()
    assert not world.pixel and not world.ipad
    assert [item["case"] for item in world.notice.view()] == ["spa_frost"], "the card still shows it"


async def test_a_chargers_case_goes_to_the_phones_that_follow_that_charger(hass: HomeAssistant) -> None:
    both = ("safety", "charger_unread")
    world = await _world(
        hass, _phone("mobile_app_pixel", events=both, chargers=("garage",)), _phone("mobile_app_ipad", events=both, chargers=("carport",))
    )
    world.cases = [SafetyCase(safety.CASE_CHARGER_UNREAD, "Garage", key="garage", charger="garage"), _SPA]
    world.notice.update(_DAY)
    await hass.async_block_till_done()
    assert sorted(item["message"][:6] for item in _sent(world.pixel)) == ["SpotNa", "The sp"]
    assert [item["message"][:6] for item in _sent(world.ipad)] == ["The sp"]
    garage = next(item for item in _sent(world.pixel) if item["message"].startswith("SpotNav cannot read"))
    assert "priority" not in garage["data"] and garage["title"] == "SpotNav · Garage", "titled as the charger's notices"
    # It is the charger's own event, not a safety notice: a phone hears it by that switch alone.
    assert [(item["case"], item["event"]) for item in world.notice.view()] == [("charger_unread", "charger_unread"), ("spa_frost", "safety")]
    only = await _world(hass, _phone("mobile_app_pixel", events=("safety",)))
    only.cases = [SafetyCase(safety.CASE_CHARGER_UNREAD, "Garage", key="garage", charger="garage")]
    await only.look(_DAY)
    assert not _sent(only.pixel)
    assert safety.CASE_CHARGER_UNREAD not in safety.URGENT, "in the daytime only"


async def test_the_night_holds_what_can_wait(hass: HomeAssistant) -> None:
    world = await _world(hass)
    world.cases = [_HEATER]
    world.notice.update(_NIGHT)
    await hass.async_block_till_done()
    assert not world.pixel
    assert [item["urgent"] for item in world.notice.view()] == [False], "shown in the card meanwhile"
    world.notice.update(_MORNING)
    await hass.async_block_till_done()
    assert len(_sent(world.pixel)) == 1


async def test_a_source_that_fails_keeps_what_it_said_last(hass: HomeAssistant) -> None:
    world = await _world(hass)
    world.cases = [_SPA]
    world.notice.update(_DAY)
    world.fails = True
    world.notice.update(_DAY + 10 * _MIN)
    world.notice.update(_DAY + 20 * _MIN)
    await hass.async_block_till_done()
    assert len(_sent(world.pixel)) == 1 and not _cleared(world.pixel), "never cleared by a look that failed"


async def test_the_app_is_woken_where_it_shows_safety_and_companion_is_used_where_it_does_not(hass: HomeAssistant, monkeypatch) -> None:
    woken: list[tuple[str, ...]] = []

    async def wake(_hass: HomeAssistant, refs: tuple[str, ...]) -> None:
        woken.append(refs)

    monkeypatch.setattr("custom_components.spotnav.notifications.safety_notice.async_wake_refs", wake)
    new = replace(_phone("mobile_app_pixel"), app=AppLink(key="a" * 64, push_ref="r" * 20, shows=("safety",)))
    old = replace(_phone("mobile_app_ipad"), app=AppLink(key="b" * 64, push_ref="s" * 20))
    world = await _world(hass, new, old)
    world.cases = [_SPA]
    world.notice.update(_DAY)
    await hass.async_block_till_done()
    assert woken == [("r" * 20,)], "the app that shows it is woken"
    assert not world.pixel and len(_sent(world.ipad)) == 1, "an older app's phone hears it on Companion"


async def test_the_hourly_limit_holds_a_case_back_until_there_is_room(hass: HomeAssistant) -> None:
    world = await _world(hass)
    world.cases = [SafetyCase(safety.CASE_RELAY_RAISED, f"switch.r{n}", key=f"switch.r{n}") for n in range(HOURLY_LIMIT + 1)]
    world.notice.update(_DAY)
    await hass.async_block_till_done()
    assert len(_sent(world.pixel)) == HOURLY_LIMIT
    world.notice.update(_DAY + timedelta(hours=1))
    await hass.async_block_till_done()
    assert len(_sent(world.pixel)) == HOURLY_LIMIT + 1, "told once there is room"


async def test_the_view_and_what_is_kept_across_a_restart(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    hass_storage[store_key(_SITE)] = {
        "version": 1,
        "key": store_key(_SITE),
        "data": {"rows": [
            Row(_SPA, _DAY, _DAY, None, ("mobile_app_pixel",), (), "spa").stored(),
            Row(_HEATER, _DAY, _DAY, None, ("mobile_app_pixel",), (), "a source this release does not have").stored(),
            {"code": "unknown", "since": _DAY.isoformat()}, 7,
        ]},
    }
    world = await _world(hass)
    await world.notice.async_load()
    world.cases = [_SPA]
    world.notice.update(_DAY + timedelta(hours=1))
    await hass.async_block_till_done()
    assert not world.pixel, "told before the restart: not again"
    view = world.notice.view()
    assert view == [
        {
            "case": "spa_frost",
            "event": "safety",
            "key": "spa_frost",
            "title": "SpotNav · Safety",
            "message": view[0]["message"],
            "since": _DAY.isoformat(),
            "told_at": _DAY.isoformat(),
            "urgent": True,
        }
    ]
    assert world.notice.view(codes=safety.BATTERY_CASES) == []
    world.notice.update(_DAY + REMIND)
    await hass.async_block_till_done()
    assert len(_sent(world.pixel)) == 1, "its reminder counts from when it was told before the restart"


async def test_every_case_has_its_words_in_every_language(hass: HomeAssistant) -> None:
    from custom_components.spotnav import texts
    from custom_components.spotnav.notifications.messages import safety_text

    await texts.async_load(hass)
    files = await hass.async_add_executor_job(texts.read_files)
    assert len(files) == 9
    for language, file in files.items():
        for code in safety.CASES:
            assert f"safety.{code}" in file["notifications"], f"{language} lacks {code}"
            title, message = safety_text(language, code, "Thing")
            assert title.startswith("SpotNav · ") and "{" not in message and message.endswith(".")
            named = "{name}" in file["notifications"][f"safety.{code}"]
            # (A charger's notice is titled with its name: not named again in the message.)
            assert named == (code not in safety.BATTERY_CASES | {safety.CASE_CHARGER_UNREAD}), f"{language} {code}"
        for code in (safety.CASE_RELAY_LOWERED, safety.CASE_RELAY_RAISED):
            # What to check is off is the contact itself, by its name, not "it".
            assert file["notifications"][f"safety.{code}.unreachable"].count("{name}") == 3, f"{language} {code}"
        assert "smart" not in " ".join(file["notifications"][f"safety.{code}"] for code in safety.CASES).lower()


# ------------------------------------------------------------------------------------ a restart, and who was told


async def test_a_restart_neither_clears_nor_tells_again_nor_loses_the_reminder(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    world = await _world(hass)
    world.cases = [_SPA]
    await world.look(_DAY)
    assert len(_sent(world.pixel)) == 1
    notice = await world.restart()
    assert hass_storage[store_key(_SITE)]["data"]["rows"][0]["source"] == "spa"
    await notice.async_load()
    world.cases = None
    for minutes in range(1, 40):
        await world.look(_DAY + timedelta(minutes=minutes))
    assert len(_sent(world.pixel)) == 1 and not _cleared(world.pixel), "not judged is not the same as fine"
    assert [item["case"] for item in notice.view()] == ["spa_frost"] and "spa" in notice.diagnostics()["not_judged"]
    # It judges again and says the same: one occurrence, its reminder a day after the first telling.
    world.cases = [_SPA]
    await world.look(_DAY + timedelta(minutes=41))
    await world.look(_DAY + REMIND - _MIN)
    assert len(_sent(world.pixel)) == 1
    await world.look(_DAY + REMIND)
    assert len(_sent(world.pixel)) == 2, "the reminder survived the restart"
    # And once it says all is well, the normal rule clears it.
    world.cases = []
    await world.look(_DAY + REMIND + _MIN)
    await world.look(_DAY + REMIND + _MIN + CLEAR_AFTER)
    assert len(_cleared(world.pixel)) == 1 and notice.view() == []


async def test_a_source_that_stops_judging_keeps_its_case_told_once_as_no_longer_checked(
    hass: HomeAssistant, hass_storage: dict[str, Any], caplog: Any
) -> None:
    """A case is never taken off because its control stopped judging or keeps failing: to the person that looks like
    "fixed". It stands, and is told once more with the words that SpotNav can no longer check it, until the control
    judges again."""
    world = await _world(hass)
    world.cases = [_SPA]
    await world.look(_DAY)
    world.fails = True
    await world.look(_DAY + _MIN)
    await world.look(_DAY + _MIN + UNJUDGED_FOR - _MIN)
    assert len(_sent(world.pixel)) == 1
    for minutes in range(0, 600, 10):
        await world.look(_DAY + _MIN + UNJUDGED_FOR + timedelta(minutes=minutes))
    assert not _cleared(world.pixel), "taken off the phone as if it were fixed"
    sent = _sent(world.pixel)
    assert len(sent) == 2 and sent[1]["message"].endswith("SpotNav can no longer check this.")
    assert sent[1]["data"]["tag"] == sent[0]["data"]["tag"]
    assert world.notice.view()[0]["message"].endswith("SpotNav can no longer check this.")
    assert world.notice.diagnostics()["unchecked"] == ["spa"]
    assert caplog.text.count("has not judged its safety cases for an hour") == 1
    # Kept so across a restart, and not told again for it.
    notice = await world.restart()
    await notice.async_load()
    await world.look(_DAY + 12 * UNJUDGED_FOR)
    assert len(_sent(world.pixel)) == 2 and notice.view()[0]["message"].endswith("SpotNav can no longer check this.")
    # It judges again: the words are its own again, and all is well clears it.
    world.fails = False
    await world.look(_DAY + 12 * UNJUDGED_FOR + _MIN)
    assert not notice.view()[0]["message"].endswith("check this.") and len(_sent(world.pixel)) == 2
    world.cases = []
    await world.look(_DAY + 12 * UNJUDGED_FOR + 2 * _MIN)
    await world.look(_DAY + 12 * UNJUDGED_FOR + 2 * _MIN + CLEAR_AFTER)
    assert len(_cleared(world.pixel)) == 1


async def test_one_failing_source_is_logged_once_and_does_not_silence_the_others(hass: HomeAssistant, caplog: Any) -> None:
    world = await _world(hass)
    world.fails = True
    world.other = [_HEATER]
    for minutes in range(3):
        await world.look(_DAY + timedelta(minutes=minutes))
    assert [item["message"][:16] for item in _sent(world.pixel)] == ["The water heater"]
    assert caplog.text.count("could not be asked for its safety cases") == 1
    assert world.notice.diagnostics()["failing"] == {"spa": "ValueError"}
    world.fails = False
    await world.look(_DAY + 5 * _MIN)
    assert world.notice.diagnostics()["failing"] == {}


async def test_a_case_is_told_only_once_a_phone_took_it(hass: HomeAssistant, caplog: Any) -> None:
    world = await _world(hass, _phone("mobile_app_broken"))
    calls: list[datetime] = []
    state = {"up": False}

    async def notify(call: Any) -> None:
        calls.append(call)
        if not state["up"]:
            raise HomeAssistantError("the phone's service is not ready")

    hass.services.async_register("notify", "mobile_app_broken", notify)
    world.cases = [_SPA]
    await world.look(_DAY)
    await world.look(_DAY + _MIN)
    assert len(calls) == 1 and world.notice.view()[0]["told_at"] is None, "not told: nobody took it"
    await world.look(_DAY + RETRY)
    await world.look(_DAY + 2 * RETRY)
    await world.look(_DAY + 3 * RETRY)
    assert len(calls) == 3, "after RETRY, then twice as long"
    assert caplog.text.count("no phone could be told of spa_frost") == 1
    state["up"] = True
    at = _DAY + 7 * RETRY
    await world.look(at - _MIN)
    assert len(calls) == 3
    await world.look(at)
    assert len(calls) == 4 and world.notice.view()[0]["told_at"] == at.isoformat()
    await world.look(at + _MIN)
    await world.look(at + REMIND - _MIN)
    assert len(calls) == 4
    await world.look(at + REMIND)
    assert len(calls) == 5, "its day counts from when a phone took it"


async def test_a_phone_that_turns_the_event_on_later_hears_of_it_at_the_next_look(hass: HomeAssistant) -> None:
    world = await _world(hass, _phone("mobile_app_pixel", events=("plan_at_risk",)), _phone("mobile_app_ipad", events=()))
    store = domain_data(hass).phones
    world.cases = [_SPA]
    await world.look(_DAY)
    await world.look(_DAY + 30 * _MIN)
    assert not world.pixel and not world.ipad and world.notice.view()[0]["told_at"] is None
    store._phones = (_phone("mobile_app_pixel"), _phone("mobile_app_ipad", events=()))  # noqa: SLF001
    await world.look(_DAY + 31 * _MIN)
    assert len(_sent(world.pixel)) == 1, "at its next look, not a day later"
    # Another phone joins while it stands and was told: it hears of it too, the first one not again.
    store._phones = (_phone("mobile_app_pixel"), _phone("mobile_app_ipad"))  # noqa: SLF001
    await world.look(_DAY + 40 * _MIN)
    await world.look(_DAY + 41 * _MIN)
    assert len(_sent(world.pixel)) == 1 and len(_sent(world.ipad)) == 1
    world.cases = []
    await world.look(_DAY + 50 * _MIN)
    await world.look(_DAY + 50 * _MIN + CLEAR_AFTER)
    assert len(_cleared(world.pixel)) == 1 and len(_cleared(world.ipad)) == 1


async def test_two_cases_of_one_occurrence_are_told_once_each_and_share_the_reminder(hass: HomeAssistant) -> None:
    contact = SafetyCase(safety.CASE_BATTERY_CONTACT, group="battery")
    stop = SafetyCase(safety.CASE_BATTERY_STOP, group="battery")
    world = await _world(hass)
    world.cases = [contact]
    await world.look(_DAY)
    world.cases = [stop]
    for minutes in range(20, 600, 15):
        await world.look(_DAY + timedelta(minutes=minutes))
    sent = _sent(world.pixel)
    assert [item["message"][:22] for item in sent] == ["SpotNav lost contact w", "SpotNav cannot confirm"]
    assert sent[0]["data"]["tag"] == sent[1]["data"]["tag"], "the second replaces the first on the phone"
    assert [item["case"] for item in world.notice.view()] == ["battery_stop"]


async def test_changed_words_no_phone_took_are_told_again_until_one_does(hass: HomeAssistant) -> None:
    """The battery's case moves from "contact lost" to "cannot stop" and that delivery fails: tried again as a case not
    yet told, not left with the old words on the phone until the next day's reminder."""
    contact = SafetyCase(safety.CASE_BATTERY_CONTACT, group="battery")
    stop = SafetyCase(safety.CASE_BATTERY_STOP, group="battery")
    world = await _world(hass, _phone("mobile_app_flaky"))
    taken: list[str] = []
    state = {"up": True}

    async def notify(call: Any) -> None:
        if not state["up"]:
            raise HomeAssistantError("the phone's service is down")
        taken.append(call.data["message"][:22])

    hass.services.async_register("notify", "mobile_app_flaky", notify)
    world.cases = [contact]
    await world.look(_DAY)
    state["up"] = False
    world.cases = [stop]
    await world.look(_DAY + 20 * _MIN)
    state["up"] = True
    for minutes in range(21, 30):
        await world.look(_DAY + timedelta(minutes=minutes))
    assert taken == ["SpotNav lost contact w", "SpotNav cannot confirm"], "the new words never reached the phone"
    assert world.notice.view()[0]["told_at"] == (_DAY + 25 * _MIN).isoformat()
    # Taken: not again until the day's reminder.
    for minutes in range(30, 120, 10):
        await world.look(_DAY + timedelta(minutes=minutes))
    assert len(taken) == 2
    # And a row kept by the release before (no told_code) counts its own words as told.
    row = Row.from_stored({**world.notice._rows["battery"].stored(), "told_code": None})  # noqa: SLF001
    assert row is not None and row.told_code == safety.CASE_BATTERY_STOP


async def test_a_phone_that_keeps_failing_backs_off_is_logged_once_and_does_not_use_up_the_limit(
    hass: HomeAssistant, caplog: Any
) -> None:
    """A Companion service that raises for hours: tried after 5 minutes, then twice as long each time up to an hour,
    said once in the log, and its tries never count toward the hourly limit, so a new case to a working phone goes at
    once."""
    world = await _world(
        hass,
        _phone("mobile_app_broken", events=("charger_unread",), chargers=("garage",)),
        _phone("mobile_app_pixel", events=("safety",)),
    )
    calls: list[Any] = []

    async def broken(call: Any) -> None:
        calls.append(call)
        raise HomeAssistantError("the phone's service is gone")

    hass.services.async_register("notify", "mobile_app_broken", broken)
    world.cases = [SafetyCase(safety.CASE_CHARGER_UNREAD, "Garage", key="garage", charger="garage")]
    for minutes in range(0, 59):
        await world.look(_DAY + timedelta(minutes=minutes))
    assert len(calls) == 4, "at 0, 5, 15 and 35 minutes"
    world.other = [_HEATER]
    await world.look(_DAY + 59 * _MIN)
    assert len(_sent(world.pixel)) == 1, "held back by the failing phone's tries"
    for minutes in range(60, 6 * 60):
        await world.look(_DAY + timedelta(minutes=minutes))
    tries = len(calls)
    assert tries <= 4 + 5 + 1, "no more often than hourly"
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert sum("mobile_app_broken could not be told of charger_unread:garage" in line for line in warnings) == 1
    assert not any("SpotNav could not notify" in line for line in warnings)
    assert sum("cannot read the charger's current" in line for line in warnings) == 1, "the case's words once"
    assert MAX_BACKOFF == timedelta(hours=1)


async def test_the_hourly_limit_never_holds_back_an_urgent_cases_first_telling(hass: HomeAssistant) -> None:
    world = await _world(hass)
    world.other = [SafetyCase(safety.CASE_RELAY_RAISED, f"switch.r{n}", key=f"switch.r{n}") for n in range(HOURLY_LIMIT)]
    await world.look(_DAY)
    assert len(_sent(world.pixel)) == HOURLY_LIMIT
    world.cases = [_SPA]
    await world.look(_DAY + _MIN)
    assert len(_sent(world.pixel)) == HOURLY_LIMIT + 1, "frost waited for room in the hour"


async def test_an_app_woken_reads_the_telling_it_is_woken_for(hass: HomeAssistant, monkeypatch: Any) -> None:
    """When it was told is in what the app reads as it wakes, not set after: an app that read the old one would post
    its notice twice. Taken back where no app's wake-up was taken."""
    seen: list[str | None] = []
    state = {"up": True}

    async def wake(_hass: HomeAssistant, refs: tuple[str, ...]) -> tuple[str, ...] | None:
        seen.append(world.notice.view()[0]["told_at"])
        return refs if state["up"] else None

    monkeypatch.setattr("custom_components.spotnav.notifications.safety_notice.async_wake_refs", wake)
    app = replace(_phone("mobile_app_pixel"), app=AppLink(key="a" * 64, push_ref="r" * 20, shows=("safety",)))
    world = await _world(hass, app)
    world.cases = [_SPA]
    state["up"] = False
    await world.look(_DAY)
    assert seen == [_DAY.isoformat()] and world.notice.view()[0]["told_at"] is None, "not taken: not told"
    state["up"] = True
    await world.look(_DAY + RETRY)
    assert seen[-1] == (_DAY + RETRY).isoformat() and world.notice.view()[0]["told_at"] == (_DAY + RETRY).isoformat()


async def test_a_case_no_phone_is_set_to_hear_is_logged_once(hass: HomeAssistant, caplog: Any) -> None:
    world = await _world(hass, _phone("mobile_app_pixel", events=("plan_at_risk",)))
    world.cases = [_SPA]
    for minutes in range(30):
        await world.look(_DAY + timedelta(minutes=minutes))
    assert caplog.text.count("no phone is set to be told of it") == 1


async def test_a_save_pending_at_the_stop_is_written_and_nothing_comes_back_after_a_removal(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    world = await _world(hass)
    world.cases = [_SPA]
    await world.look(_DAY)  # told: a save is pending for a second
    await world.notice.async_close()
    assert hass_storage[store_key(_SITE)]["data"]["rows"], "written at the stop"
    await SafetyNotice.async_remove_stored(hass, _SITE)
    world.notice.update(_DAY + _MIN)  # a late look after the close writes nothing
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done()
    assert store_key(_SITE) not in hass_storage
