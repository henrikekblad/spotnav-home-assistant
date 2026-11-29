"""The safety notices (`notifications/safety.py`, `notifications/safety_notice.py`): a protection that cannot be
verified is told once, reminded once a day, cleared when it works again, not told at night where it can wait, and
only to the phones that want the event; the card's and the app's view; what is kept."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.notifications import safety
from custom_components.spotnav.notifications.phone_store import PhoneStore
from custom_components.spotnav.notifications.phones import AppLink, Phone
from custom_components.spotnav.notifications.safety import CLEAR_AFTER, REMIND, Row, SafetyCase, step, told
from custom_components.spotnav.notifications.safety_notice import HOURLY_LIMIT, SafetyNotice, store_key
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
        self.cases: list[SafetyCase] = []
        self.fails = False
        domain_data(hass).phones = _Phones(hass, phones)
        self.notice = SafetyNotice(hass, _SITE, {"spa": self._source})
        self.pixel = async_mock_service(hass, "notify", "mobile_app_pixel")
        self.ipad = async_mock_service(hass, "notify", "mobile_app_ipad")

    def _source(self, _now: datetime) -> list[SafetyCase]:
        if self.fails:
            raise ValueError("a control that cannot be asked")
        return list(self.cases)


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
    world = await _world(hass, _phone("mobile_app_pixel", chargers=("garage",)), _phone("mobile_app_ipad", chargers=("carport",)))
    world.cases = [SafetyCase(safety.CASE_CHARGER_UNREAD, "Garage", key="garage", charger="garage"), _SPA]
    world.notice.update(_DAY)
    await hass.async_block_till_done()
    assert sorted(item["message"][:6] for item in _sent(world.pixel)) == ["Garage", "The sp"]
    assert [item["message"][:6] for item in _sent(world.ipad)] == ["The sp"]
    assert "priority" not in next(item for item in _sent(world.pixel) if item["message"].startswith("Garage"))["data"]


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
    world.cases = [SafetyCase(safety.CASE_RELAY_LEFT, f"switch.r{n}", key=f"switch.r{n}") for n in range(HOURLY_LIMIT + 1)]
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
        "data": {"rows": [Row(_SPA, _DAY, _DAY, None, ("mobile_app_pixel",)).stored(), {"code": "unknown", "since": _DAY.isoformat()}, 7]},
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
            "key": "spa_frost",
            "title": "SpotNav · Safety",
            "message": view[0]["message"],
            "since": _DAY.isoformat(),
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
            assert named == (code not in safety.BATTERY_CASES), f"{language} {code}"
        assert "smart" not in " ".join(file["notifications"][f"safety.{code}"] for code in safety.CASES).lower()
