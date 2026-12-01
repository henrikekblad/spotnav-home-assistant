"""What was told, or held back, of a charger's or a site's notices over the last days, for the debug report (pure).

Field reports could not say whether a notice went out (1 December: "I think it pinged at five"). Each attempt is kept:
when, the event and its reason code, a few figures it was about (levels, kWh, times; never the words sent nor a
phone's name), what came of it (`sent`, or why not) and how many phones it went to, with how many of those failed.
At most `KEEP` entries and `KEEP_DAYS` days. Kept across a restart in the notifier's own record. Only a record: it
changes nothing that is sent.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final

from homeassistant.util import dt as dt_util

KEEP: Final = 50
KEEP_DAYS: Final = 7
#: The figures kept from a notice's attributes: numbers, short codes and times, never free text.
FIGURE_KEYS: Final = (
    "reason", "level_percent", "target_percent", "soc_percent", "target", "kwh", "requested_kwh", "delivered_kwh",
    "departure", "time", "until", "case", "key",
)

SENT: Final = "sent"


class NoticeLog:
    """The kept attempts, oldest first."""

    def __init__(self) -> None:
        self._entries: list[dict[str, Any]] = []
        self._next = 1

    def note(
        self, at: datetime, event: str, attributes: Mapping[str, Any] | None, outcome: str, phones: int = 0
    ) -> int:
        """Keep one attempt; returns its id, for `failed`."""
        entry: dict[str, Any] = {"id": self._next, "at": at.isoformat(), "event": event, "outcome": outcome}
        figures = {
            key: value
            for key, value in (attributes or {}).items()
            if key in FIGURE_KEYS and _plain(value)
        }
        if figures:
            entry["figures"] = figures
        if phones:
            entry["phones"] = phones
        self._next += 1
        self._entries.append(entry)
        self._prune(at)
        return entry["id"]

    def failed(self, entry_id: int) -> None:
        """One phone of that attempt could not be reached."""
        for entry in self._entries:
            if entry["id"] == entry_id:
                entry["failed"] = entry.get("failed", 0) + 1
                return

    def _prune(self, now: datetime) -> None:
        cutoff = now - timedelta(days=KEEP_DAYS)
        kept = [entry for entry in self._entries if (_at(entry) or now) >= cutoff]
        self._entries = kept[-KEEP:]

    def as_list(self) -> list[dict[str, Any]]:
        """For the diagnostics and the stored record, oldest first."""
        return [dict(entry, figures=dict(entry["figures"])) if "figures" in entry else dict(entry) for entry in self._entries]

    def restore(self, raw: Any) -> None:
        """Take back `as_list`; anything of another shape is dropped."""
        if not isinstance(raw, list):
            return
        entries = []
        for item in raw:
            if (
                isinstance(item, dict)
                and isinstance(item.get("id"), int)
                and not isinstance(item.get("id"), bool)
                and isinstance(item.get("event"), str)
                and isinstance(item.get("outcome"), str)
                and _at(item) is not None
            ):
                entries.append(dict(item))
        self._entries = entries
        self._next = max((entry["id"] for entry in entries), default=0) + 1
        self._prune(dt_util.utcnow())


def _at(entry: Mapping[str, Any]) -> datetime | None:
    raw = entry.get("at")
    parsed = dt_util.parse_datetime(raw) if isinstance(raw, str) else None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _plain(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return True
    if isinstance(value, (int, float)):
        return True
    return isinstance(value, str) and len(value) <= 40
