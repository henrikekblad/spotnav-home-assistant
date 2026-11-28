"""`start_pending` and `self_started_charge` are pure reads (charger refactor finding 9): a diagnostics read, the card's
poll or the golden recorder can read them without changing what the next decision sees. A start is forgotten as
answered where the charger's state is observed, and a stop of ours the charger answered where solar execution looks at
the charger (`forget_answered_stop`)."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .pause_world import pause_world
from .relay import FakeScheduler

pytestmark = pytest.mark.usefixtures("offline_relay")


async def test_reading_the_start_and_the_self_started_charge_changes_nothing(
    hass: HomeAssistant, timers: FakeScheduler, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await pause_world(hass, timers)
    controller = world.controller
    sent = dt_util.utcnow()
    controller._start_sent_at = sent  # noqa: SLF001
    controller._stop_sent_at = sent  # noqa: SLF001
    with monkeypatch.context() as patch:
        # Charging, with no report observed: the start reads answered, and stays on record.
        patch.setattr(type(controller), "charging", property(lambda self: True))
        assert not controller.start_pending
        assert not controller.self_started_charge()  # the stop of ours is still recent
        assert controller._start_sent_at == sent  # noqa: SLF001
    with monkeypatch.context() as patch:
        patch.setattr(type(controller), "charging", property(lambda self: False))
        assert controller.start_pending, "not charging within the timeout: still on its way"
        assert not controller.self_started_charge()
        assert controller._start_sent_at == sent  # noqa: SLF001
        assert controller._stop_sent_at == sent, "a read while not charging forgets no stop"  # noqa: SLF001
    await world.shutdown()


async def test_a_start_seen_answered_stays_answered_once_the_charge_stops_again(
    hass: HomeAssistant, timers: FakeScheduler
) -> None:
    world = await pause_world(hass, timers)
    controller = world.controller
    controller._start_sent_at = dt_util.utcnow()  # noqa: SLF001
    await world.switch("on")
    assert controller._start_sent_at is None  # noqa: SLF001
    await world.switch("off")
    assert not controller.start_pending, "the start was answered; it is not on its way again"
    await world.shutdown()


async def test_only_an_answered_stop_is_forgotten(
    hass: HomeAssistant, timers: FakeScheduler, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = await pause_world(hass, timers)
    controller = world.controller
    sent = dt_util.utcnow()
    controller._stop_sent_at = sent  # noqa: SLF001
    with monkeypatch.context() as patch:
        patch.setattr(type(controller), "charging", property(lambda self: True))
        controller.forget_answered_stop()
        assert controller._stop_sent_at == sent, "still charging: the stop is still on its way"  # noqa: SLF001
    controller.forget_answered_stop()
    assert controller._stop_sent_at is None  # noqa: SLF001
    await world.shutdown()
