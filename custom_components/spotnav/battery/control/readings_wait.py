"""Telling the person when the battery control waits for the site's phase readings for long.

The battery control never takes the battery while the site's measurement is unusable (`stale_data`): the fuse could
not be protected. That is right, but it was said only in the log, and a plan could wait for hours with nothing on the
battery and no word (an EcoFlow whose phase currents went missing for five hours at night). Once the plan has wanted to
act and the readings have been missing for `WAIT_TOLD_S`, a Repairs issue names the sensors and says what the battery
waits for. It goes as soon as the readings are back, or the plan no longer wants anything. Only that: no notification,
and nothing is changed.

Never raises: words only, never in the way of a step.
"""

from __future__ import annotations

import contextlib
from datetime import datetime
from typing import Any, Final, Iterable

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from ...const import BATTERY_READINGS_MISSING_ISSUE, DOMAIN

#: How long the plan must have waited for the readings before it is told (a meter that reconnects, an inverter that
#: wakes, is not).
WAIT_TOLD_S: Final = 30 * 60.0


def issue_id(entry_id: str) -> str:
    return f"{BATTERY_READINGS_MISSING_ISSUE}_{entry_id}"


def waits_for_readings(events: Iterable[dict[str, Any]], measurement_ok: bool) -> bool:
    """Whether this look's start was held back for the site's measurement: a `stale_data` start, measurement unusable."""
    return not measurement_ok and any(
        event.get("kind") == "not_started" and event.get("reason") == "stale_data" for event in events
    )


class ReadingsWait:
    """One site's wait: when it began, and whether the person has been told."""

    def __init__(self) -> None:
        self.since: datetime | None = None
        self.told = False
        self._entry_id: str | None = None

    def look(
        self, hass: HomeAssistant, entry_id: str, site: str, now: datetime, waiting: bool, entities: list[str]
    ) -> None:
        """One step's look: `waiting` when the start was held back for the readings now."""
        self._entry_id = entry_id
        if not waiting:
            self.since = None
            if self.told:
                self.told = False
                with contextlib.suppress(Exception):
                    ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id))
            return
        if self.since is None:
            self.since = now
        if self.told or (now - self.since).total_seconds() < WAIT_TOLD_S:
            return
        self.told = True
        with contextlib.suppress(Exception):
            ir.async_create_issue(
                hass, DOMAIN, issue_id(entry_id), is_fixable=False, is_persistent=False,
                severity=ir.IssueSeverity.WARNING, translation_key=BATTERY_READINGS_MISSING_ISSUE,
                translation_placeholders={
                    "site": site,
                    "entities": ", ".join(entities) if entities else "-",
                    "minutes": str(int((now - self.since).total_seconds() // 60)),
                },
            )

    def stop(self, hass: HomeAssistant) -> None:
        """The control left "on" (off, shadow only, a start wait): nothing is waited for, and a notice already told
        goes, as it would when the readings return."""
        self.since = None
        if self.told:
            self.clear(hass)

    def clear(self, hass: HomeAssistant) -> None:
        """The control stops (an unload): nothing is waited for any more."""
        self.since = None
        self.told = False
        if self._entry_id is not None:
            with contextlib.suppress(Exception):
                ir.async_delete_issue(hass, DOMAIN, issue_id(self._entry_id))

    def snapshot(self) -> dict[str, Any]:
        return {"since": None if self.since is None else self.since.isoformat(), "told": self.told}


def look_step(control: Any, inputs: Any, events: Any) -> None:
    """One step of a battery control (`write_path`): its wait looked at, the sensors named from the site's lasting
    measurement problem. Never raises."""
    with contextlib.suppress(Exception):
        site = control.site
        problem = site.lasting_measurement_problem
        entities: list[str] = []
        if problem is not None:
            entities = list(problem.unavailable_entities) or [
                phase.entity_id or phase.phase for phase in problem.phases
            ]
        entry = control.hass.config_entries.async_get_entry(site.entry_id)
        control.phase_wait.look(
            control.hass, site.entry_id, entry.title if entry is not None else site.entry_id, inputs.now,
            waits_for_readings(events, inputs.measurement_ok), entities,
        )
