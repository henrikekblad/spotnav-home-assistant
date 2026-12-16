"""The notices kept for the debug report: what was told or held back, never the words nor a phone (`notice_log.py`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from freezegun import freeze_time

from custom_components.spotnav.notifications.notice_log import KEEP, KEEP_DAYS, NoticeLog, SENT

T0 = datetime(2026, 12, 1, 4, 5, tzinfo=timezone.utc)


def test_an_attempt_keeps_its_figures_its_outcome_and_its_failures_but_no_words() -> None:
    log = NoticeLog()
    noted = log.note(
        T0, "plan_stopped", {"reason": "not_started", "level_percent": 100.0, "message": "x" * 80, "phone": None}, SENT, 2
    )
    log.failed(noted)
    log.note(T0, "plan_at_risk", {"departure": "08:00"}, "held_person_stop")
    first, second = log.as_list()
    assert first == {
        "id": 1, "at": T0.isoformat(), "event": "plan_stopped", "outcome": SENT, "phones": 2, "failed": 1,
        "figures": {"reason": "not_started", "level_percent": 100.0},
    }
    assert second["outcome"] == "held_person_stop" and "phones" not in second


# A restore drops what is older than a week from now: the clock stands where the test's notices are.
@freeze_time(T0 + timedelta(days=KEEP_DAYS, hours=3))
def test_at_most_fifty_and_a_week_are_kept_and_a_restart_reads_them_back() -> None:
    log = NoticeLog()
    for minute in range(KEEP + 5):
        log.note(T0 + timedelta(minutes=minute), "plan_stopped", {}, SENT, 1)
    assert len(log.as_list()) == KEEP and log.as_list()[0]["id"] == 6
    log.note(T0 + timedelta(days=KEEP_DAYS, hours=2), "plan_stopped", {}, SENT, 1)
    assert [entry["id"] for entry in log.as_list()] == [KEEP + 6]
    again = NoticeLog()
    again.restore(log.as_list() + [{"id": "x"}, "junk", {"id": 3, "event": "e", "outcome": SENT, "at": "bad"}])
    assert again.as_list() == log.as_list()
    assert again.note(T0 + timedelta(days=KEEP_DAYS, hours=3), "e", None, SENT) == KEEP + 7
    again.restore(None)
    assert len(again.as_list()) == 2, "nothing stored keeps what is there"
