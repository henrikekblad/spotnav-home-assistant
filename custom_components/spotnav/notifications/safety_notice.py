"""The site's safety notices on the phones: a protection SpotNav runs that cannot be verified (the rules are pure,
`notifications/safety.py`; the owner's decision of 2026-11-30). One per site, owned by its `SiteCapacityController`.

**What it tells.** Every `SAFETY_LOOK_S` each control of the site is asked what it cannot verify now (`sources`: the
heat control's contacts, the water heater, the pool, the spa and the sauna, the battery, load balancing's unread
charger). Each case is told once when it first stands, again once a day while it lasts, and taken off the phones when
it no longer stands.

**A source answers one of three things.** Its cases (none: all is well); `None`: it has **not judged yet** (a control
before its first look after a start); or it fails. Not judged and failing both keep what the source said last, which
after a restart is what was kept: a restart never clears a case, tells it anew or loses its daily reminder. Each
control keeps what its case rests on (the tries that failed, since when a switch is held off) and so says the same
from its first look. A source that has not judged for `UNJUDGED_FOR` (logged once) keeps its cases as they stood,
told once more with the words that SpotNav can no longer check them (`SafetyCase.unchecked`): to the person, a notice
taken off looks like "fixed". They end only when the source judges again (a control judges a feature or device
removed as nothing to tell) or the site is removed. A case of a source this release does not have is
dropped at the start. A failing source is logged once and shown in the diagnostics; the other sources are asked all
the same.

**To whom.** The phones that are on and want the case's event (`SafetyCase.event`: `safety`, or `charger_unread` for
a charger's unread current, which only the phones that follow that charger hear; `phone_store.py`), each by one route: its SpotNav app where the app shows `safety` (woken, it reads the cases from the heat
answer's notes), else its Companion service, under the tag `spotnav_site_<site>_safety_<case>` in the channel
"SpotNav". At most `HOURLY_LIMIT` tellings a phone took an hour on the Companion route (a case's first telling where
it is urgent is never held back); a case not told for that is tried at the next look.

**Told means taken.** A case counts as told (its reminder's day starts) only once a Companion service took the
notification or the relay took an app's wake-up; neither proves that the phone showed it. While none does (no phone
wants the event, the notify service is not up yet, the relay cannot be reached) the case is tried again: at each look
while no phone wants it, every `RETRY` after a delivery that failed (logged once). A Companion service that raises is
tried again for that case after `RETRY`, then after twice as long each time up to `MAX_BACKOFF` (logged once per case
and phone). A phone that turns the event on while a case stands hears of it at the next look.

**The card and the app** read the same cases (`view`): the heat answer's notes and the house answer carry each as
`{case, event, key, title, message, since, told_at, urgent}` and the battery's status its own, with the words the phones got,
in Home Assistant's language.

Kept across a restart (`spotnav.safety_notice.<site>`): each case, its source, since when, when it was last told and
the phones it is on. Nothing is kept that an earlier release reads.
"""

from __future__ import annotations

import hashlib
import logging
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import replace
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
from .push import async_wake_refs
from .safety import URGENT, Row, SafetyCase, step, told
from .site_notice import async_send

_LOGGER = logging.getLogger(__name__)

STORE_VERSION: Final = 1
#: How often the controls are asked.
SAFETY_LOOK_S: Final = 60.0
HOURLY_LIMIT: Final = 12
#: A delivery nobody took is tried again this often.
RETRY: Final = timedelta(minutes=5)
#: A Companion service that keeps raising is tried for a case at most this seldom (`RETRY`, doubled at each failure).
MAX_BACKOFF: Final = timedelta(hours=1)
#: A source that has not judged for this long: its cases stand, told as no longer checked.
UNJUDGED_FOR: Final = timedelta(hours=1)

#: One source: what a control cannot verify now; `None` while it has not judged yet.
Source = Callable[[datetime], Iterable[SafetyCase] | None]
#: What a source may raise without the others going unasked (every kind a control's own code raises).
_SOURCE_ERRORS: Final = (
    ArithmeticError, AssertionError, AttributeError, HomeAssistantError, LookupError, OSError, RuntimeError, TypeError,
    ValueError,
)


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.safety_notice.{entry_id}"


def _app(ref: str) -> str:
    """A wake-up reference as kept: a short hash, never the reference."""
    return hashlib.sha256(ref.encode()).hexdigest()[:16]


class SafetyNotice:
    """The site's safety notices (see the module). Never raises into the site."""

    def __init__(self, hass: HomeAssistant, site_entry_id: str, sources: dict[str, Source]) -> None:
        self._hass = hass
        self._entry_id = site_entry_id
        self._sources = sources
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(site_entry_id))
        self._rows: dict[str, Row] = {}
        #: What each source said last (kept through a look at which it has not judged or failed).
        self._said: dict[str, tuple[SafetyCase, ...]] = {}
        #: Per source: since when it has not judged (since the first look), and the failure logged for it.
        self._unjudged: dict[str, datetime] = {}
        self._failing: dict[str, str] = {}
        #: The sources whose cases are standing unchecked (logged once).
        self._unchecked: set[str] = set()
        #: The cases standing with no phone set to be told of them (logged once).
        self._nobody: set[str] = set()
        #: The cases a delivery is on its way for, and when one that nobody took may be tried again.
        self._busy: set[str] = set()
        self._retry_at: dict[str, datetime] = {}
        self._undelivered: set[str] = set()
        self._sent: deque[datetime] = deque()
        #: Per case and Companion service that raised: the wait before the next try and when it is over.
        self._backoff: dict[tuple[str, str], tuple[timedelta, datetime]] = {}
        self._timer: CALLBACK_TYPE | None = None
        self._closed = False
        self._flushed = False
        self._save_pending = False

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
            # (A case whose source this release does not have is nobody's to end: dropped.)
            if row is not None and row.source in self._sources:
                self._rows[row.case.id] = row
        for name in self._sources:
            kept = tuple(row.case for row in self._rows.values() if row.source == name)
            if kept:
                self._said[name] = kept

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

    @staticmethod
    async def async_remove_stored(hass: HomeAssistant, entry_id: str) -> None:
        """Forget the record when the site is removed."""
        await Store(hass, STORE_VERSION, store_key(entry_id)).async_remove()

    def _stored(self) -> dict[str, Any]:
        return {"rows": [row.stored() for row in self._rows.values()]}

    def _save(self) -> None:
        if self._flushed:
            return  # closed: nothing may write the record again (a removal must not see it come back)
        self._save_pending = True
        self._store.async_delay_save(self._stored, 1.0)

    async def async_close(self) -> None:
        """Write a save still pending at the stop now (a store's own save cancels its delayed one), and write
        nothing after it: an unload is followed by a load of a new instance, or by the record's removal."""
        self.async_shutdown()
        if self._flushed:
            return
        self._flushed = True
        if self._save_pending:
            await self._store.async_save(self._stored())

    def diagnostics(self) -> dict[str, Any]:
        return {
            "rows": [{**row.stored(), "apps": len(row.apps), "phones": len(row.phones)} for row in self._rows.values()],
            "failing": dict(self._failing),
            "not_judged": {name: since.isoformat() for name, since in self._unjudged.items()},
            "unchecked": sorted(self._unchecked),
            "undelivered": sorted(self._undelivered),
        }

    # ------------------------------------------------------------------ deciding

    def _ask(self, name: str, source: Source, now: datetime) -> tuple[SafetyCase, ...]:
        """One source's cases now: its answer, or what it said last while it has not judged or fails."""
        try:
            answer = source(now)
            found = None if answer is None else tuple(answer)
        except _SOURCE_ERRORS as err:
            if name not in self._failing:
                _LOGGER.warning(
                    "SpotNav site %s: the %s could not be asked for its safety cases; what it said last stands",
                    self._entry_id, name, exc_info=True,
                )
            self._failing[name] = type(err).__name__
            found = None
        else:
            self._failing.pop(name, None)
        if found is not None:
            self._unjudged.pop(name, None)
            self._unchecked.discard(name)
            self._said[name] = found
            return found
        since = self._unjudged.setdefault(name, now)
        said = self._said.get(name, ())
        if said and not timedelta(0) <= now - since < UNJUDGED_FOR:
            if name not in self._unchecked:
                self._unchecked.add(name)
                _LOGGER.warning(
                    "SpotNav site %s: the %s has not judged its safety cases for an hour; they stand as they were, "
                    "told as no longer checked", self._entry_id, name,
                )
            said = tuple(case if case.unchecked else replace(case, unchecked=True) for case in said)
            self._said[name] = said
        return said

    def _standing(self, now: datetime) -> dict[str, tuple[str, SafetyCase]]:
        cases: dict[str, tuple[str, SafetyCase]] = {}
        for name, source in self._sources.items():
            for case in self._ask(name, source, now):
                cases.setdefault(case.id, (name, case))
        return cases

    @callback
    def update(self, now: datetime) -> None:
        """One look: tell what is new or due for its reminder, take off what no longer stands."""
        if self._closed:
            return
        before = {key: row.stored() for key, row in self._rows.items()}
        standing = self._standing(now)
        found = step(self._rows, [case for _name, case in standing.values()], now, quiet=is_quiet(now))
        self._rows = {
            key: row if key not in standing or row.source == standing[key][0] else replace(row, source=standing[key][0])
            for key, row in found.rows.items()
        }
        for row in found.clear:
            self._clear(row)
        due = {case.id for case, _reminder in found.tell}
        for case, reminder in found.tell:
            self._tell(case, now, reminder=reminder)
        for key, row in self._rows.items():
            if key not in due and row.told_at is not None and row.gone_since is None:
                # A phone that turned the event on since: told at this look, not at the next reminder.
                self._tell(row.case, now, reminder=False, joined=True)
        if {key: row.stored() for key, row in self._rows.items()} != before:
            self._save()

    def _within_limit(self, now: datetime) -> bool:
        while self._sent and (now - self._sent[0]).total_seconds() >= 3600:
            self._sent.popleft()
        return len(self._sent) < HOURLY_LIMIT

    def _due(self, key: str, target: str, now: datetime) -> bool:
        """Whether a Companion service that raised for this case may be tried again (`MAX_BACKOFF`)."""
        wait = self._backoff.get((key, target))
        return wait is None or not timedelta(0) < wait[1] - now <= MAX_BACKOFF

    def _tell(self, case: SafetyCase, now: datetime, *, reminder: bool, joined: bool = False) -> None:
        key = case.id
        row = self._rows.get(key)
        if row is None or key in self._busy:
            return
        retry = self._retry_at.get(key)
        if retry is not None and timedelta(0) < retry - now <= RETRY:
            return
        store = phone_store(self._hass)
        phones, refs = ((), ()) if store is None else store.recipients(case.event, charger=case.charger)
        if joined:
            phones = tuple(phone for phone in phones if phone not in row.phones)
            refs = tuple(ref for ref in refs if _app(ref) not in row.apps)
        if not phones and not refs:
            # Nobody to tell: the card shows it, and it is tried at every look until a phone wants it.
            if not joined and key not in self._nobody:
                self._nobody.add(key)
                _LOGGER.warning(
                    "SpotNav site %s: %s: %s (no phone is set to be told of it; the card shows it)", self._entry_id,
                    key, safety_text("en", case.code, case.name, case.unreachable, case.unchecked)[1],
                )
            return
        self._nobody.discard(key)
        # A Companion service that raised waits out its back-off for this case.
        phones = tuple(phone for phone in phones if self._due(key, phone, now))
        if not phones and not refs:
            return
        first_urgent = case.code in URGENT and row.told_at is None
        if phones and not first_urgent and not self._within_limit(now):
            _LOGGER.debug("SpotNav site %s: hourly limit of the safety notices reached", self._entry_id)
            return
        if not joined and key not in self._undelivered:
            # (Said once per telling: not again at each try of one no phone took.)
            _LOGGER.warning(
                "SpotNav site %s: %s%s: %s", self._entry_id, "still " if reminder else "", key,
                safety_text("en", case.code, case.name, case.unreachable, case.unchecked)[1],
            )
        if phones:
            # Counted now so one look cannot pass the limit; given back where no phone took it.
            self._sent.append(now)
        title, message = safety_text(
            language_of(self._hass.config.language), case.code, case.name, case.unreachable, case.unchecked
        )
        url = (None if store is None else store.url) or DEFAULT_URL
        data: dict[str, Any] = {"url": url, "clickAction": url, "tag": self.tag(case), "group": "spotnav", "channel": "SpotNav"}
        if case.code in URGENT:
            # Delivered at once, also to a phone that sleeps.
            data |= {"ttl": 0, "priority": "high"}
        payload = {"title": title, "message": message, "data": data}
        self._busy.add(key)
        entry_task(
            self._hass, self._entry_id,
            self._async_deliver(case, None if joined else now, now, phones, refs, payload), "spotnav safety notification",
        )

    async def _async_deliver(
        self, case: SafetyCase, told_at: datetime | None, now: datetime, phones: tuple[str, ...], refs: tuple[str, ...],
        payload: dict[str, Any],
    ) -> None:
        """Send one case; it is told only where a Companion service or the relay took it (see the module)."""
        key = case.id
        taken: list[str] = []
        woken: tuple[str, ...] = ()
        try:
            for target in phones:
                if await async_send(self._hass, target, payload, log_failure=False):
                    taken.append(target)
                    self._backoff.pop((key, target), None)
                else:
                    self._back_off(key, target, now)
            if refs:
                woken = await self._async_wake(case, told_at, taken, refs)
        finally:
            self._busy.discard(key)
        if phones and not taken and now in self._sent:
            # Only a telling a phone took counts toward the hourly limit.
            self._sent.remove(now)
        if not taken and not woken:
            self._retry_at[key] = now + RETRY
            if key not in self._undelivered:
                self._undelivered.add(key)
                _LOGGER.warning(
                    "SpotNav site %s: no phone could be told of %s; it is tried again", self._entry_id, key,
                )
            return
        self._retry_at.pop(key, None)
        self._undelivered.discard(key)
        if key not in self._rows:
            # Over while it was on its way: taken off again.
            for target in taken:
                await async_send(self._hass, target, {"message": "clear_notification", "data": {"tag": self.tag(case)}})
            return
        self._rows = told(self._rows, case, told_at, taken, [_app(ref) for ref in woken])
        self._save()

    async def _async_wake(
        self, case: SafetyCase, told_at: datetime | None, taken: list[str], refs: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Wake the apps, with when it was told already in what they read (`view`): an app that read the telling
        before would post its notice again once it changed. Taken back if neither a phone nor the relay took it."""
        key = case.id
        before = self._rows.get(key)
        if before is not None:
            self._rows = told(self._rows, case, told_at, taken)
        woken: tuple[str, ...] = ()
        try:
            woken = tuple(await async_wake_refs(self._hass, refs) or ())
        finally:
            current = self._rows.get(key)
            if not taken and not woken and before is not None and current is not None:
                self._rows = {
                    **self._rows,
                    key: replace(
                        current, told_at=before.told_at, told_code=before.told_code, told_unchecked=before.told_unchecked
                    ),
                }
        return woken

    def _back_off(self, key: str, target: str, now: datetime) -> None:
        """A Companion service raised for this case: its next try waits twice as long as the last, up to an hour."""
        wait = self._backoff.get((key, target))
        if wait is None:
            _LOGGER.warning(
                "SpotNav site %s: %s could not be told of %s; it is tried again less and less often, at least hourly",
                self._entry_id, target, key,
            )
        delay = RETRY if wait is None else min(2 * wait[0], MAX_BACKOFF)
        self._backoff[(key, target)] = (delay, now + delay)

    def _clear(self, row: Row) -> None:
        _LOGGER.info("SpotNav site %s: %s no longer stands", self._entry_id, row.case.id)
        self._retry_at.pop(row.case.id, None)
        self._nobody.discard(row.case.id)
        for pair in [pair for pair in self._backoff if pair[0] == row.case.id]:
            del self._backoff[pair]
        self._undelivered.discard(row.case.id)
        store = phone_store(self._hass)
        if store is not None and row.apps:
            # The apps take their own notice off when they read that it is gone.
            refs = store.recipients(row.case.event, charger=row.case.charger)[1]
            if refs:
                entry_task(self._hass, self._entry_id, async_wake_refs(self._hass, refs), "spotnav site app wake")
        payload = {"message": "clear_notification", "data": {"tag": self.tag(row.case)}}
        for target in row.phones:
            entry_task(self._hass, self._entry_id, async_send(self._hass, target, payload), "spotnav safety notification")

    # ------------------------------------------------------------------ what the card and the app read

    def view(self, *, codes: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """The cases standing now, oldest first, with the words the phones got (`codes`: only those). `told_at`: when
        the phones were last told (`None` until one took it); a client shows its own notice again when it changes."""
        wanted = None if codes is None else frozenset(codes)
        language = language_of(self._hass.config.language)
        out = []
        for row in sorted(self._rows.values(), key=lambda item: item.since):
            if row.gone_since is not None or (wanted is not None and row.case.code not in wanted):
                continue
            title, message = safety_text(language, row.case.code, row.case.name, row.case.unreachable, row.case.unchecked)
            out.append(
                {
                    "case": row.case.code,
                    "event": row.case.event,
                    "key": row.case.id,
                    "title": title,
                    "message": message,
                    "since": row.since.isoformat(),
                    "told_at": None if row.told_at is None else row.told_at.isoformat(),
                    "urgent": row.case.code in URGENT,
                }
            )
        return out
