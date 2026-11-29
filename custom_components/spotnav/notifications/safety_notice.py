"""The site's safety notices on the phones: a protection SpotNav runs that cannot be verified (the rules are pure,
`notifications/safety.py`; the owner's decision of 2026-11-30). One per site, owned by its `SiteCapacityController`.

**What it tells.** Every `SAFETY_LOOK_S` each control of the site is asked what it cannot verify now (`sources`: the
heat control's contacts, the water heater, the pool, the spa and the sauna, the battery, load balancing's unread
charger). Each case is told once when it first stands, again once a day while it lasts, and taken off the phones when
it no longer stands. A source that fails is asked again at the next look: what it said last stands meanwhile.

**To whom.** The phones that are on and want `safety` (`phone_store.py`; a charger's case only those that follow that
charger), each by one route: its SpotNav app where the app shows `safety` (woken, it reads the cases from the heat
answer's notes), else its Companion service, under the tag `spotnav_site_<site>_safety_<case>` in the channel
"SpotNav". At most `HOURLY_LIMIT` an hour on the Companion route; a case not told for that is tried at the next look.

**The card and the app** read the same cases (`view`): the heat answer's notes carry each as `{code: "safety", params:
{case, key, title, message, since, urgent}}` and the battery's status its own as `safety`, with the words the phones
got, in Home Assistant's language.

Kept across a restart (`spotnav.safety_notice.<site>`): each case, since when, when it was last told and the phones it
is on. Nothing is kept that an earlier release reads.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any, Final

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..runtime import entry_task
from ..texts import language_of
from .messages import safety_text
from .notifier import DEFAULT_URL, is_quiet
from .phone_store import phone_store
from .phones import EVENT_SAFETY
from .push import async_wake_refs
from .safety import URGENT, Row, SafetyCase, step, told
from .site_notice import async_send

_LOGGER = logging.getLogger(__name__)

STORE_VERSION: Final = 1
#: How often the controls are asked.
SAFETY_LOOK_S: Final = 60.0
HOURLY_LIMIT: Final = 12

#: One source: what a control cannot verify now.
Source = Callable[[datetime], Iterable[SafetyCase]]


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.safety_notice.{entry_id}"


class SafetyNotice:
    """The site's safety notices (see the module). Never raises into the site."""

    def __init__(self, hass: HomeAssistant, site_entry_id: str, sources: dict[str, Source]) -> None:
        self._hass = hass
        self._entry_id = site_entry_id
        self._sources = sources
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(site_entry_id))
        self._rows: dict[str, Row] = {}
        #: What each source said last (a source that fails keeps its last answer).
        self._said: dict[str, tuple[SafetyCase, ...]] = {}
        self._sent: deque[datetime] = deque()
        self._timer: CALLBACK_TYPE | None = None
        self._closed = False

    def tag(self, case: SafetyCase) -> str:
        return f"spotnav_site_{self._entry_id}_safety_{case.id}"

    async def async_load(self) -> None:
        try:
            raw = await self._store.async_load()
        except (HomeAssistantError, OSError, TypeError, ValueError):
            # A site never fails to start on what a notice kept: a case that still stands is told anew.
            _LOGGER.debug("SpotNav site %s: the safety notices' record could not be read", self._entry_id, exc_info=True)
            raw = None
        rows = raw.get("rows") if isinstance(raw, dict) else None
        for item in rows if isinstance(rows, list) else ():
            row = Row.from_stored(item)
            if row is not None:
                self._rows[row.case.id] = row

    @callback
    def async_start(self) -> None:
        @callback
        def _look(_now: datetime) -> None:
            self.update(dt_util.utcnow())

        self._timer = async_track_time_interval(self._hass, _look, timedelta(seconds=SAFETY_LOOK_S))

    @callback
    def async_shutdown(self) -> None:
        self._closed = True
        if self._timer is not None:
            self._timer()
            self._timer = None

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {"rows": [row.stored() for row in self._rows.values()]}, 1.0)

    def diagnostics(self) -> dict[str, Any]:
        return {"rows": [row.stored() for row in self._rows.values()]}

    # ------------------------------------------------------------------ deciding

    def _standing(self, now: datetime) -> list[SafetyCase]:
        cases: dict[str, SafetyCase] = {}
        for name, source in self._sources.items():
            try:
                self._said[name] = tuple(source(now))
            except (AttributeError, HomeAssistantError, KeyError, LookupError, TypeError, ValueError):
                # Asked again at the next look; what it said last stands (never cleared by a look that failed).
                _LOGGER.debug("SpotNav site %s: the %s could not be asked for its safety cases", self._entry_id, name, exc_info=True)
            for case in self._said.get(name, ()):
                cases.setdefault(case.id, case)
        return list(cases.values())

    @callback
    def update(self, now: datetime) -> None:
        """One look: tell what is new or due for its reminder, take off what no longer stands."""
        if self._closed:
            return
        before = {key: row.stored() for key, row in self._rows.items()}
        found = step(self._rows, self._standing(now), now, quiet=is_quiet(now))
        self._rows = found.rows
        for row in found.clear:
            self._clear(row)
        for case, reminder in found.tell:
            self._tell(case, now, reminder=reminder)
        if {key: row.stored() for key, row in self._rows.items()} != before:
            self._save()

    def _within_limit(self, now: datetime) -> bool:
        while self._sent and (now - self._sent[0]).total_seconds() >= 3600:
            self._sent.popleft()
        return len(self._sent) < HOURLY_LIMIT

    def _tell(self, case: SafetyCase, now: datetime, *, reminder: bool) -> None:
        store = phone_store(self._hass)
        phones, refs = ((), ()) if store is None else store.recipients(EVENT_SAFETY, charger=case.charger)
        if phones and not self._within_limit(now):
            _LOGGER.debug("SpotNav site %s: hourly limit of the safety notices reached", self._entry_id)
            return
        # Told from here on, also where no phone wants it: the card and the app show it, and a phone that turns the
        # event on later hears of it at the next reminder.
        self._rows = told(self._rows, case, now, phones)
        _LOGGER.warning(
            "SpotNav site %s: %s%s: %s", self._entry_id, "still " if reminder else "", case.id,
            safety_text("en", case.code, case.name)[1],
        )
        if refs:
            entry_task(self._hass, self._entry_id, async_wake_refs(self._hass, refs), "spotnav site app wake")
        if not phones:
            return
        self._sent.append(now)
        title, message = safety_text(language_of(self._hass.config.language), case.code, case.name)
        url = (None if store is None else store.url) or DEFAULT_URL
        data: dict[str, Any] = {"url": url, "clickAction": url, "tag": self.tag(case), "group": "spotnav", "channel": "SpotNav"}
        if case.code in URGENT:
            # Delivered at once, also to a phone that sleeps.
            data |= {"ttl": 0, "priority": "high"}
        payload = {"title": title, "message": message, "data": data}
        for target in phones:
            entry_task(self._hass, self._entry_id, async_send(self._hass, target, payload), "spotnav safety notification")

    def _clear(self, row: Row) -> None:
        _LOGGER.info("SpotNav site %s: %s no longer stands", self._entry_id, row.case.id)
        store = phone_store(self._hass)
        if store is not None and row.told_at is not None:
            # The apps take their own notice off when they read that it is gone.
            refs = store.recipients(EVENT_SAFETY, charger=row.case.charger)[1]
            if refs:
                entry_task(self._hass, self._entry_id, async_wake_refs(self._hass, refs), "spotnav site app wake")
        payload = {"message": "clear_notification", "data": {"tag": self.tag(row.case)}}
        for target in row.phones:
            entry_task(self._hass, self._entry_id, async_send(self._hass, target, payload), "spotnav safety notification")

    # ------------------------------------------------------------------ what the card and the app read

    def view(self, *, codes: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """The cases standing now, oldest first, with the words the phones got (`codes`: only those)."""
        wanted = None if codes is None else frozenset(codes)
        language = language_of(self._hass.config.language)
        out = []
        for row in sorted(self._rows.values(), key=lambda item: item.since):
            if row.gone_since is not None or (wanted is not None and row.case.code not in wanted):
                continue
            title, message = safety_text(language, row.case.code, row.case.name)
            out.append(
                {
                    "case": row.case.code,
                    "key": row.case.id,
                    "title": title,
                    "message": message,
                    "since": row.since.isoformat(),
                    "urgent": row.case.code in URGENT,
                }
            )
        return out
