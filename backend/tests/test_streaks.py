"""Tests for the streak rules (services/streaks.py; SPEC §5: forgiving
streaks, never punishing).

Three things are pinned here:

- the rules the completion path applies (update_streak): the grace day,
  the quiet restart, vacation days being neutral;
- live_streak, the read-side answer to "what is her streak right now".
  The stored number only moves when she completes something, so after a
  few idle days it is stale; a surface that shows it without a
  completion (Hearth's personal tile) has to apply the same rules to her
  last active day;
- that the two never disagree: live_streak is non-zero exactly when a
  completion at that same moment would carry the streak on rather than
  start a new one.

The owner fixture pins her timezone to UTC, so a "day" below is a UTC
day unless a test sets a zone itself.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import settings_service, streaks

TODAY = date(2026, 7, 8)  # a Wednesday
NOW = datetime(2026, 7, 8, 12, 0, 0, tzinfo=timezone.utc)

#: The stored streak every test starts from, so "carried on" (6), "left
#: alone" (5) and "started over" (1) can't be confused with each other.
STORED = 5


def days_before(days: int) -> date:
    return TODAY - timedelta(days=days)


def _stored(db, user, last_active: date | None, current: int = STORED, longest: int = 12):
    """Put the member's stored streak in a known state, as the completion
    path would have left it on `last_active`."""
    user.current_streak = current
    user.longest_streak = longest
    user.last_active_date = last_active
    db.flush()


def _set(db, user, **values):
    """Write settings through the real upsert (the owner fixture already
    has a timezone row)."""
    settings_service.set_settings(db, user.id, values)


# ---------------------------------------------------------------------------
# The completion path (update_streak)
# ---------------------------------------------------------------------------

class TestUpdateStreakRules:
    def test_one_missed_day_is_forgiven(self, db, owner):
        _stored(db, owner, days_before(2))  # yesterday missed
        streaks.update_streak(db, owner, NOW)
        assert owner.current_streak == STORED + 1
        assert owner.last_active_date == TODAY

    def test_two_missed_days_start_over_quietly(self, db, owner):
        _stored(db, owner, days_before(3))
        streaks.update_streak(db, owner, NOW)
        assert owner.current_streak == 1
        assert owner.longest_streak == 12  # the best run is never lost
        assert owner.last_active_date == TODAY

    def test_a_vacation_that_ran_its_course_is_neutral(self, db, owner):
        # Away for eight days, back today: reads what it did, plus today.
        _stored(db, owner, days_before(10))
        _set(db, owner, vacation_until=days_before(1).isoformat())
        streaks.update_streak(db, owner, NOW)
        assert owner.current_streak == STORED + 1

    def test_the_grace_day_still_applies_after_a_vacation(self, db, owner):
        _stored(db, owner, days_before(10))
        _set(db, owner, vacation_until=days_before(2).isoformat())  # yesterday missed
        streaks.update_streak(db, owner, NOW)
        assert owner.current_streak == STORED + 1

    def test_two_missed_days_after_a_vacation_start_over(self, db, owner):
        _stored(db, owner, days_before(10))
        _set(db, owner, vacation_until=days_before(3).isoformat())
        streaks.update_streak(db, owner, NOW)
        assert owner.current_streak == 1

    def test_a_vacation_ended_early_is_neutral_too(self, db, owner):
        # "I'm back" clears vacation_until and records the days already
        # spent away in streak_frozen_until.
        _stored(db, owner, days_before(6))
        _set(db, owner, streak_frozen_until=days_before(1).isoformat())
        streaks.update_streak(db, owner, NOW)
        assert owner.current_streak == STORED + 1

    def test_a_completion_on_vacation_changes_nothing(self, db, owner):
        _stored(db, owner, days_before(4))
        _set(db, owner, vacation_until=(TODAY + timedelta(days=3)).isoformat())
        streaks.update_streak(db, owner, NOW)
        assert owner.current_streak == STORED
        assert owner.last_active_date == days_before(4)


# ---------------------------------------------------------------------------
# The read side (live_streak)
# ---------------------------------------------------------------------------

class TestLiveStreak:
    def test_never_active_is_zero(self, db, owner):
        assert streaks.live_streak(db, owner, NOW) == 0

    def test_active_today(self, db, owner):
        _stored(db, owner, TODAY)
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_active_yesterday(self, db, owner):
        _stored(db, owner, days_before(1))
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_within_the_grace_day(self, db, owner):
        # Yesterday missed: still her streak, a completion today grows it.
        _stored(db, owner, days_before(2))
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_lapsed_is_zero(self, db, owner):
        # Two missed days: the stored 5 is stale, the next completion
        # starts a new streak at 1.
        _stored(db, owner, days_before(3))
        assert streaks.live_streak(db, owner, NOW) == 0

    def test_long_lapsed_is_zero(self, db, owner):
        _stored(db, owner, days_before(40))
        assert streaks.live_streak(db, owner, NOW) == 0

    def test_frozen_days_are_neutral(self, db, owner):
        # Eight days away, back today with nothing done yet.
        _stored(db, owner, days_before(10))
        _set(db, owner, vacation_until=days_before(1).isoformat())
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_frozen_days_then_the_grace_day(self, db, owner):
        _stored(db, owner, days_before(10))
        _set(db, owner, vacation_until=days_before(2).isoformat())
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_frozen_days_then_two_missed_days_is_zero(self, db, owner):
        _stored(db, owner, days_before(10))
        _set(db, owner, vacation_until=days_before(3).isoformat())
        assert streaks.live_streak(db, owner, NOW) == 0

    def test_a_vacation_ended_early_is_neutral(self, db, owner):
        _stored(db, owner, days_before(6))
        _set(db, owner, streak_frozen_until=days_before(1).isoformat())
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_on_vacation_reads_what_it_did_when_she_left(self, db, owner):
        _stored(db, owner, days_before(6))
        _set(db, owner, vacation_until=(TODAY + timedelta(days=3)).isoformat())
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_last_day_of_a_vacation_still_counts_as_away(self, db, owner):
        _stored(db, owner, days_before(6))
        _set(db, owner, vacation_until=TODAY.isoformat())
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_the_day_is_her_local_day_not_utc(self, db, owner):
        _set(db, owner, timezone="America/New_York")  # UTC-4 in July
        _stored(db, owner, date(2026, 7, 5))
        # 03:30 UTC on the 8th is still 23:30 on the 7th for her: one
        # missed day (the 6th), inside the grace day.
        late_on_the_7th = datetime(2026, 7, 8, 3, 30, tzinfo=timezone.utc)
        assert streaks.live_streak(db, owner, late_on_the_7th) == STORED
        # An hour later it is the 8th for her: two missed days.
        early_on_the_8th = datetime(2026, 7, 8, 4, 30, tzinfo=timezone.utc)
        assert streaks.live_streak(db, owner, early_on_the_8th) == 0

    def test_a_last_active_day_ahead_of_today_is_still_her_streak(self, db, owner):
        # Possible after a timezone change; the completion path treats it
        # as "already counted".
        _stored(db, owner, TODAY + timedelta(days=1))
        assert streaks.live_streak(db, owner, NOW) == STORED

    def test_works_for_a_kid(self, db, kid):
        # The completion path keeps a streak for every member; a kid has
        # no settings rows, so the defaults (no vacation) apply.
        _stored(db, kid, days_before(1), current=3, longest=3)
        assert streaks.live_streak(db, kid, NOW) == 3

    def test_reads_only(self, db, owner):
        # A lapsed streak reads 0 without the stored number being touched:
        # only a completion ever moves it.
        _stored(db, owner, days_before(9))
        db.commit()
        assert streaks.live_streak(db, owner, NOW) == 0
        assert not db.new and not db.dirty and not db.deleted
        assert owner.current_streak == STORED
        assert owner.longest_streak == 12
        assert owner.last_active_date == days_before(9)


# ---------------------------------------------------------------------------
# The two agree
# ---------------------------------------------------------------------------

#: Settings that shape the freeze, as offsets in days from TODAY (None =
#: the key is left unset).
FREEZES = {
    "no vacation": {},
    "vacation ended yesterday": {"vacation_until": -1},
    "vacation ended three days ago": {"vacation_until": -3},
    "on vacation": {"vacation_until": 2},
    "came back early": {"streak_frozen_until": -2},
}


class TestLiveStreakAgreesWithTheCompletionPath:
    @pytest.mark.parametrize("freeze", FREEZES, ids=list(FREEZES))
    @pytest.mark.parametrize("gap", range(0, 9))
    def test_zero_exactly_when_a_completion_would_start_over(
        self, db, owner, gap, freeze
    ):
        _stored(db, owner, days_before(gap))
        _set(
            db,
            owner,
            **{
                key: (TODAY + timedelta(days=offset)).isoformat()
                for key, offset in FREEZES[freeze].items()
            },
        )
        live = streaks.live_streak(db, owner, NOW)
        streaks.update_streak(db, owner, NOW)
        # After a completion the stored streak is 6 (carried on), 5 (today
        # already counted, or a vacation day) or 1 (started over).
        started_over = owner.current_streak == 1
        assert (live == 0) == started_over
        if not started_over:
            assert live == STORED
