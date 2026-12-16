"""Home Assistant's stop hands the battery back in a shutdown job, before the background tasks are cancelled.

Home Assistant runs its shutdown jobs first (stage 1), then cancels every background task, then fires
EVENT_HOMEASSISTANT_STOP (stage 2). A plant integration that sends its writes through a queue whose worker is a
background task never sends a write made from the stop listener. SpotNav's sites hand back from a shutdown job; the
stop listener stays as the backstop and waits for the same, once-only run. The outcome is kept in the battery
control's store and shown at the next start. Every write goes to a fake plant; nothing reaches a device.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, HomeAssistant, ServiceCall

import custom_components.spotnav as integration
from custom_components.spotnav.battery.control import BatteryControl
from custom_components.spotnav.runtime import site_controller_for
from tests.test_battery_control import CHARGE, SWITCH, _held_own

pytestmark = pytest.mark.usefixtures("offline_relay")


class QueuedWrites:
    """The plant's integration sends every write through a queue whose worker is a background task (as some Modbus
    integrations do): a service call only puts the write in the queue."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.queue: asyncio.Queue[tuple[Any, ServiceCall]] = asyncio.Queue()
        self.sent = 0
        for domain, service in (("number", "set_value"), ("select", "select_option"), ("switch", "turn_on"),
                                ("switch", "turn_off")):
            direct = hass.services._services[domain][service].job.target  # noqa: SLF001 - the fake plant's handler
            hass.services.async_register(domain, service, self._enqueue(direct))
        self.worker = hass.async_create_background_task(self._work(), "fake plant write queue")

    def _enqueue(self, direct: Any) -> Any:
        async def handle(call: ServiceCall) -> None:
            await self.queue.put((direct, call))

        return handle

    async def _work(self) -> None:
        while True:
            direct, call = await self.queue.get()
            await direct(call)
            self.sent += 1


async def _home_assistant_stops(hass: HomeAssistant, *, jobs: bool = True) -> None:
    """Home Assistant's stop, stages 1 and 2 as `HomeAssistant.async_stop` runs them, without ending the test's
    Home Assistant: the shutdown jobs (20 s for all), the background tasks cancelled, then the stop event."""
    if jobs:
        async with asyncio.timeout(20):
            tasks = [
                task for job in list(hass._shutdown_jobs)  # noqa: SLF001
                if (task := hass.async_run_hass_job(job.job, *job.args)) is not None
            ]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
    for task in list(hass._background_tasks):  # noqa: SLF001
        task.cancel("Home Assistant is stopping")
    hass.set_state(CoreState.stopping)
    hass.bus.async_fire_internal(EVENT_HOMEASSISTANT_STOP)
    async with asyncio.timeout(30):
        await hass.async_block_till_done()


def _spotnav_job_registered(hass: HomeAssistant) -> bool:
    return any(
        getattr(job.job.target, "func", None) is integration._async_stop_hand_back  # noqa: SLF001
        for job in hass._shutdown_jobs  # noqa: SLF001
    )


async def test_the_hand_back_reaches_a_plant_whose_writer_is_a_background_task(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    assert _spotnav_job_registered(hass)
    queued = QueuedWrites(hass)
    assert hass.states.get(SWITCH).state == "on" and hass.states.get(CHARGE).state == "0"

    await _home_assistant_stops(hass)

    assert queued.worker.cancelled() or queued.worker.done()
    assert queued.sent > 0, "the hand-back was sent before the writer was cancelled"
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(CHARGE).state == "20.6"
    control = site_controller_for(hass, site.entry_id).battery_control
    assert not control.holds_anything()
    record = control.last_stop
    assert record is not None and record["outcome"] == "written" and record["held"] == ["battery"]
    assert record["ha_state"] == CoreState.running.value, "handed back in the shutdown job, before the stop event"


async def test_without_the_shutdown_job_the_queued_hand_back_never_arrives_and_says_so(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cause, kept: from the stop listener alone the writes go into a queue whose worker is gone. The backstop
    still runs; the outcome is a failure, logged as a warning (kept across restarts) and stored."""
    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    QueuedWrites(hass)
    caplog.set_level(logging.WARNING)

    await _home_assistant_stops(hass, jobs=False)

    assert hass.states.get(SWITCH).state == "on", "never sent"
    control = site_controller_for(hass, site.entry_id).battery_control
    assert control.holds_anything()
    assert control.last_stop is not None and control.last_stop["outcome"] == "failed"
    assert control.last_stop["ha_state"] == CoreState.stopping.value
    assert "hand-back at Home Assistant's stop: failed" in caplog.text


async def test_the_stop_s_outcome_is_shown_after_the_restart(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    QueuedWrites(hass)
    await _home_assistant_stops(hass)
    controller = site_controller_for(hass, site.entry_id)
    stored = controller.battery_control.last_stop
    assert stored is not None and stored["outcome"] == "written"

    again = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await again.async_start()
    assert again.last_stop == stored
    assert again.snapshot()["last_stop_hand_back"] == stored
    # Kept by the saves that follow, until the next stop.
    await again.async_save()
    again2 = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await again2.async_start()
    assert again2.last_stop == stored


async def test_the_stop_listener_waits_for_the_shutdown_job_s_run_and_hands_back_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    controller = site_controller_for(hass, site.entry_id)
    runs: list[str] = []
    real = BatteryControl.async_stop

    async def counted(self: BatteryControl, reason: str, *args: Any, **kwargs: Any) -> Any:
        runs.append(reason)
        return await real(self, reason, *args, **kwargs)

    monkeypatch.setattr(BatteryControl, "async_stop", counted)
    async with asyncio.timeout(10):
        await integration._async_stop_hand_back(hass)  # noqa: SLF001
    task = controller._shutdown_task  # noqa: SLF001
    assert task is not None and task.done()
    calls = len(plant.calls)
    async with asyncio.timeout(10):
        await integration._async_stop(hass)  # noqa: SLF001
        await integration._async_stop_hand_back(hass)  # noqa: SLF001
    assert controller._shutdown_task is task, "once only"  # noqa: SLF001
    assert runs == ["unload"] and len(plant.calls) == calls
    assert hass.states.get(SWITCH).state == "off"


async def test_the_shutdown_job_waits_within_its_bound_and_the_stop_listener_waits_for_the_rest(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """A hand-back slower than Home Assistant's shutdown jobs allow: the job lets go in time, the hand-back is not
    cancelled with it, and is neither a background task (cancelled at stage 2) nor restarted by the stop listener."""
    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    controller = site_controller_for(hass, site.entry_id)
    release = asyncio.Event()
    real = BatteryControl.async_stop

    async def slow(self: BatteryControl, reason: str, *args: Any, **kwargs: Any) -> Any:
        await release.wait()
        return await real(self, reason, *args, **kwargs)

    monkeypatch.setattr(BatteryControl, "async_stop", slow)
    monkeypatch.setattr(integration, "SHUTDOWN_JOB_WAIT_S", 0.05)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await integration._async_stop_hand_back(hass)  # noqa: SLF001
    assert loop.time() - started < 1
    task = controller._shutdown_task  # noqa: SLF001
    assert task is not None and not task.done()
    assert task not in hass._background_tasks  # noqa: SLF001
    release.set()
    async with asyncio.timeout(10):
        await integration._async_stop(hass)  # noqa: SLF001
    assert task.done() and not task.cancelled()
    assert hass.states.get(SWITCH).state == "off"
    assert controller.battery_control.last_stop["outcome"] == "written"


async def test_a_reload_keeps_its_path_and_records_no_stop(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, plant = await _held_own(hass, monkeypatch, hass_storage)
    controller = site_controller_for(hass, site.entry_id)
    created: list[str] = []
    real = hass.async_create_background_task

    def background(target: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        created.append(name)
        return real(target, name, *args, **kwargs)

    monkeypatch.setattr(hass, "async_create_background_task", background)
    assert await hass.config_entries.async_unload(site.entry_id)
    await hass.async_block_till_done()
    assert f"spotnav site shutdown {site.entry_id}" in created, "the unload's shutdown is a background task as before"
    assert hass.states.get(SWITCH).state == "off"
    assert not controller.battery_control.at_stop and controller.battery_control.last_stop is None
