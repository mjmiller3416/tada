"""Tests for the Hearth wall API (docs/hearth-integration.md).

Router-level tests drive the real FastAPI app through TestClient with the
in-memory SQLite session injected via a get_db override, plus a pure
service test for next_task_for_scope (SPEC §4: ranking changes need
tests). The device token is monkeypatched on the shared settings
singleton — the same object both the router dependency and
auth_service.verify_device_token read.
"""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import settings as app_settings
from app.database import get_db
from app.main import app
from app.models import Badge, CompletionLog, Room, Setting, Task, User, UserBadge
from app.routers import hearth as hearth_router
from app.routers.auth import require_owner
from app.services import badges as badge_service
from app.services import completion, scheduling, settings_service
from app.services import hearth as hearth_service

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def ago(days: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


@pytest.fixture()
def client(db, monkeypatch):
    """The real app, wired to the test session, with the integration
    configured (a non-empty device token)."""
    monkeypatch.setattr(app_settings, "hearth_device_token", TOKEN)
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _room(db, name, sort_order=0):
    room = Room(name=name, sort_order=sort_order)
    db.add(room)
    db.flush()
    return room


def _task(db, make_task, **overrides):
    task = make_task(**overrides)
    db.add(task)
    db.flush()
    return task


# ---------------------------------------------------------------------------
# Device auth (gap #1)
# ---------------------------------------------------------------------------

class TestDeviceAuth:
    def test_missing_header_is_401(self, client):
        assert client.get("/api/hearth/rooms").status_code == 401

    def test_wrong_token_is_401(self, client):
        r = client.get("/api/hearth/rooms", headers={"Authorization": "Bearer nope"})
        assert r.status_code == 401

    def test_non_bearer_is_401(self, client):
        r = client.get("/api/hearth/rooms", headers={"Authorization": TOKEN})
        assert r.status_code == 401

    def test_unconfigured_is_503(self, client, monkeypatch):
        # No token set anywhere = integration off, even with a bearer header.
        monkeypatch.setattr(app_settings, "hearth_device_token", "")
        r = client.get("/api/hearth/rooms", headers=AUTH)
        assert r.status_code == 503

    def test_valid_token_passes(self, client):
        assert client.get("/api/hearth/rooms", headers=AUTH).status_code == 200


# ---------------------------------------------------------------------------
# GET /rooms (gap #4)
# ---------------------------------------------------------------------------

def test_rooms_projected_to_string_ids(client, db):
    b = _room(db, "Bathroom", sort_order=2)
    k = _room(db, "Kitchen", sort_order=1)
    db.commit()
    rooms = client.get("/api/hearth/rooms", headers=AUTH).json()["rooms"]
    # ordered by sort_order; ids are stringified Tada ints
    assert rooms == [
        {"id": str(k.id), "name": "Kitchen"},
        {"id": str(b.id), "name": "Bathroom"},
    ]


# ---------------------------------------------------------------------------
# GET /next (gap #4, SPEC D4)
# ---------------------------------------------------------------------------

class TestNext:
    def test_returns_the_dirtiest_head_only(self, client, db, make_task, owner):
        kitchen = _room(db, "Kitchen")
        _task(db, make_task, name="Barely aging", cadence_days=7, last_done_at=ago(4))
        top = _task(
            db, make_task, name="Wipe counters", cadence_days=7,
            last_done_at=ago(14), room_id=kitchen.id,
        )
        db.commit()
        body = client.get(
            f"/api/hearth/next?member={owner.id}", headers=AUTH
        ).json()
        assert body["task"]["id"] == str(top.id)
        assert body["task"]["name"] == "Wipe counters"
        assert body["task"]["room"] == "Kitchen"
        # SPEC D4: id/name/room only — the decay score never crosses the wire.
        assert set(body["task"].keys()) == {"id", "name", "room"}

    def test_null_when_everything_is_fresh(self, client, db, make_task, owner):
        _task(db, make_task, last_done_at=ago(0), cadence_days=7)  # ratio ~0
        db.commit()
        assert client.get(
            f"/api/hearth/next?member={owner.id}", headers=AUTH
        ).json() == {"task": None}

    def test_room_scope_overrides_global_priority(self, client, db, make_task, owner):
        r1 = _room(db, "Kitchen")
        r2 = _room(db, "Garage")
        in_r1 = _task(db, make_task, name="R1", last_done_at=ago(8), room_id=r1.id)
        _task(db, make_task, name="R2 dirtier", last_done_at=ago(40), room_id=r2.id)
        db.commit()
        body = client.get(
            f"/api/hearth/next?member={owner.id}&room={r1.id}", headers=AUTH
        ).json()
        assert body["task"]["id"] == str(in_r1.id)

    def test_bad_room_is_400(self, client, db, owner):
        db.commit()
        r = client.get(
            f"/api/hearth/next?member={owner.id}&room=abc", headers=AUTH
        )
        assert r.status_code == 400

    def test_unknown_member_is_404(self, client, db):
        db.commit()
        assert client.get("/api/hearth/next?member=999", headers=AUTH).status_code == 404


# ---------------------------------------------------------------------------
# GET /done-today (gap #5)
# ---------------------------------------------------------------------------

def test_done_today_filters_to_one_member(client, db, make_task, owner, kid):
    mine = _task(db, make_task, name="Mine", last_done_at=ago(14))
    theirs = _task(db, make_task, name="Theirs", last_done_at=ago(14))
    scheduling.complete_task(db, mine, owner, "hearth")
    scheduling.complete_task(db, theirs, kid, "hearth")
    db.commit()

    names = [
        c["taskName"]
        for c in client.get(
            f"/api/hearth/done-today?member={owner.id}", headers=AUTH
        ).json()["completions"]
    ]
    assert names == ["Mine"]  # the kid's completion is filtered out


# ---------------------------------------------------------------------------
# GET /kids (gap #6)
# ---------------------------------------------------------------------------

class TestKids:
    def test_outstanding_and_completed(self, client, db, make_task, owner, kid):
        outstanding = _task(
            db, make_task, name="Make bed", assignee_id=kid.id, last_done_at=ago(14)
        )
        done = _task(
            db, make_task, name="Feed dog", assignee_id=kid.id, last_done_at=ago(14)
        )
        log = scheduling.complete_task(db, done, kid, "hearth")
        db.commit()

        kids = client.get("/api/hearth/kids", headers=AUTH).json()["kids"]
        assert len(kids) == 1
        chores = {c["name"]: c for c in kids[0]["chores"]}
        assert kids[0]["memberId"] == str(kid.id)
        assert chores["Make bed"]["done"] is False
        assert chores["Make bed"]["id"] == str(outstanding.id)
        assert "completionId" not in chores["Make bed"] or chores["Make bed"]["completionId"] is None
        assert chores["Feed dog"]["done"] is True
        assert chores["Feed dog"]["completionId"] == str(log.id)

    def test_completed_wins_over_re_aged_outstanding(self, client, db, make_task, owner, kid):
        # A chore that reads dirty (in `mine`) AND was completed today must
        # appear once, done — never as both outstanding and done.
        chore = _task(
            db, make_task, name="Tidy", assignee_id=kid.id,
            cadence_days=7, last_done_at=ago(5),  # ratio ~0.71 -> in `mine`
        )
        log = CompletionLog(
            task_id=chore.id, completed_by=kid.id,
            completed_at=datetime.now(timezone.utc), source="hearth",
        )
        db.add(log)
        db.commit()

        chores = client.get("/api/hearth/kids", headers=AUTH).json()["kids"][0]["chores"]
        tidy = [c for c in chores if c["name"] == "Tidy"]
        assert len(tidy) == 1
        assert tidy[0]["done"] is True


# ---------------------------------------------------------------------------
# POST /complete (gaps #2, #3)
# ---------------------------------------------------------------------------

class TestComplete:
    def test_attributes_to_member_with_hearth_source(self, client, db, make_task, owner, kid):
        task = _task(db, make_task, name="Sweep", assignee_id=kid.id, last_done_at=ago(14))
        db.commit()
        r = client.post(
            "/api/hearth/complete",
            headers=AUTH,
            json={"taskId": str(task.id), "memberId": str(kid.id), "source": "hearth"},
        )
        assert r.status_code == 200
        completion_id = int(r.json()["completionId"])
        log = db.get(CompletionLog, completion_id)
        assert log.completed_by == kid.id
        assert log.source == "hearth"
        assert task.last_done_at is not None  # decay curve reset

    def test_kid_completion_notifies_owner(self, client, db, make_task, owner, kid, monkeypatch):
        calls = []
        monkeypatch.setattr(
            completion, "notify_owners", lambda db, title, body: calls.append((title, body))
        )
        task = _task(db, make_task, name="Trash", assignee_id=kid.id, last_done_at=ago(14))
        db.commit()
        client.post(
            "/api/hearth/complete",
            headers=AUTH,
            json={"taskId": str(task.id), "memberId": str(kid.id)},
        )
        assert len(calls) == 1 and "Ta-da" in calls[0][0]

    def test_owner_completion_does_not_notify(self, client, db, make_task, owner, monkeypatch):
        calls = []
        monkeypatch.setattr(
            completion, "notify_owners", lambda db, title, body: calls.append(1)
        )
        task = _task(db, make_task, name="Mop", last_done_at=ago(14))
        db.commit()
        client.post(
            "/api/hearth/complete",
            headers=AUTH,
            json={"taskId": str(task.id), "memberId": str(owner.id)},
        )
        assert calls == []

    def test_kid_cannot_complete_someone_elses_task(self, client, db, make_task, owner, kid):
        other = User(name="Other Kid", password_hash="x", role="kid")
        db.add(other)
        db.flush()
        task = _task(db, make_task, name="Not yours", assignee_id=other.id, last_done_at=ago(14))
        db.commit()
        r = client.post(
            "/api/hearth/complete",
            headers=AUTH,
            json={"taskId": str(task.id), "memberId": str(kid.id)},
        )
        assert r.status_code == 403

    def test_unknown_task_is_404(self, client, db, owner):
        db.commit()
        r = client.post(
            "/api/hearth/complete",
            headers=AUTH,
            json={"taskId": "999", "memberId": str(owner.id)},
        )
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# POST /undo
# ---------------------------------------------------------------------------

class TestUndo:
    def test_reverses_todays_completion(self, client, db, make_task, owner):
        task = _task(db, make_task, name="Dishes", last_done_at=ago(14))
        original = task.last_done_at
        log = scheduling.complete_task(db, task, owner, "hearth")
        completion_id = log.id
        db.commit()
        r = client.post(
            "/api/hearth/undo",
            headers=AUTH,
            json={"completionId": str(completion_id), "memberId": str(owner.id)},
        )
        assert r.status_code == 204
        assert db.get(CompletionLog, completion_id) is None
        # SQLite returns naive UTC; _aware normalizes both to compare the instant.
        assert scheduling._aware(task.last_done_at) == scheduling._aware(original)

    def test_out_of_window_is_409(self, client, db, make_task, owner):
        task = _task(db, make_task, name="Old", last_done_at=ago(14))
        log = CompletionLog(
            task_id=task.id, completed_by=owner.id,
            completed_at=datetime.now(timezone.utc) - timedelta(days=1),
            source="hearth", previous_last_done_at=ago(14),
        )
        db.add(log)
        db.commit()
        r = client.post(
            "/api/hearth/undo",
            headers=AUTH,
            json={"completionId": str(log.id), "memberId": str(owner.id)},
        )
        assert r.status_code == 409

    def test_member_cannot_undo_another_members_completion(self, client, db, make_task, owner, kid):
        other = User(name="Other Kid", password_hash="x", role="kid")
        db.add(other)
        db.flush()
        task = _task(db, make_task, name="Theirs", last_done_at=ago(14))
        log = scheduling.complete_task(db, task, other, "hearth")
        db.commit()
        r = client.post(
            "/api/hearth/undo",
            headers=AUTH,
            json={"completionId": str(log.id), "memberId": str(kid.id)},
        )
        assert r.status_code == 403


# ---------------------------------------------------------------------------
# Service: next_task_for_scope (SPEC §4 — ranking changes need tests)
# ---------------------------------------------------------------------------

class TestNextTaskForScope:
    NOW = datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)

    def test_returns_priority_head(self, db, make_task, owner):
        low = _task(db, make_task, name="Low", cadence_days=7,
                    last_done_at=self.NOW - timedelta(days=4))
        _ = low
        high = _task(db, make_task, name="High", cadence_days=7,
                     last_done_at=self.NOW - timedelta(days=20))
        head = scheduling.next_task_for_scope(
            db, for_user_id=owner.id, now=self.NOW
        )
        assert head is high

    def test_none_when_all_fresh(self, db, make_task, owner):
        _task(db, make_task, cadence_days=7, last_done_at=self.NOW - timedelta(hours=1))
        assert scheduling.next_task_for_scope(db, for_user_id=owner.id, now=self.NOW) is None


# ---------------------------------------------------------------------------
# GET /focus (Home Base: focus cards + the single most-overdue chore)
# ---------------------------------------------------------------------------

def _focus(client, member):
    return client.get(f"/api/hearth/focus?member={member}", headers=AUTH)


def _set(db, user, **values):
    for key, value in values.items():
        db.add(Setting(user_id=user.id, key=key, value=value))
    db.flush()


class TestFocusRoute:
    def test_requires_device_token(self, client, owner):
        assert client.get(f"/api/hearth/focus?member={owner.id}").status_code == 401
        r = client.get(
            f"/api/hearth/focus?member={owner.id}",
            headers={"Authorization": "Bearer nope"},
        )
        assert r.status_code == 401

    def test_unknown_member_is_404(self, client, db):
        db.commit()
        assert _focus(client, 999).status_code == 404

    def test_bad_member_is_400(self, client, db):
        db.commit()
        assert _focus(client, "abc").status_code == 400

    def test_tasks_match_api_focus_in_order(self, client, db, make_task, owner):
        kitchen = _room(db, "Kitchen")
        for i, days in enumerate([4, 30, 9, 14, 20]):
            _task(
                db, make_task, name=f"T{i}", cadence_days=7,
                last_done_at=ago(days), room_id=kitchen.id,
                estimated_minutes=5 + i,
            )
        _task(db, make_task, name="Fresh", cadence_days=7, last_done_at=ago(0))
        db.commit()

        app.dependency_overrides[require_owner] = lambda: owner
        expected = client.get("/api/focus").json()["tasks"]
        body = _focus(client, owner.id).json()

        assert [t["id"] for t in body["tasks"]] == [str(t["id"]) for t in expected]
        assert len(body["tasks"]) == 3  # daily_focus_count default
        first = body["tasks"][0]
        assert first == {
            "id": str(expected[0]["id"]),
            "name": "T1",
            "room": "Kitchen",
            "estimated_minutes": 6,
        }

    def test_honours_daily_focus_count(self, client, db, make_task, owner):
        _set(db, owner, daily_focus_count="1")
        for days in (10, 20, 30):
            _task(db, make_task, cadence_days=7, last_done_at=ago(days))
        db.commit()
        assert len(_focus(client, owner.id).json()["tasks"]) == 1

    def test_calm_home_is_empty_and_null(self, client, db, make_task, owner):
        _task(db, make_task, cadence_days=7, last_done_at=ago(0))
        db.commit()
        assert _focus(client, owner.id).json() == {"tasks": [], "top_overdue": None}

    def test_due_but_not_overdue_is_null(self, client, db, make_task, owner):
        # ratio ~1.0: "due", on the home screen, but not overdue (< 1.2)
        due = _task(db, make_task, cadence_days=10, last_done_at=ago(10))
        db.commit()
        body = _focus(client, owner.id).json()
        assert [t["id"] for t in body["tasks"]] == [str(due.id)]
        assert body["top_overdue"] is None

    def test_top_overdue_shape_and_rounding(self, client, db, make_task, owner):
        bath = _room(db, "Bathroom")
        worst = _task(
            db, make_task, name="Scrub tub", cadence_days=3, last_done_at=ago(7),
            room_id=bath.id, estimated_minutes=15,
        )
        _task(db, make_task, name="Less", cadence_days=7, last_done_at=ago(10))
        db.commit()
        top = _focus(client, owner.id).json()["top_overdue"]
        assert top["id"] == str(worst.id)
        assert top["name"] == "Scrub tub"
        assert top["room"] == "Bathroom"
        assert top["estimated_minutes"] == 15
        assert top["band"] == "overdue"
        assert top["ratio"] == 2.33  # 7 / 3, two decimals
        done = datetime.fromisoformat(top["last_done_at"])
        assert done.utcoffset() == timedelta(0)
        assert abs(done - ago(7)) < timedelta(minutes=1)

    def test_never_done_counts_as_overdue(self, client, db, make_task, owner):
        never = _task(db, make_task, name="Never", last_done_at=None)
        db.commit()
        top = _focus(client, owner.id).json()["top_overdue"]
        assert top["id"] == str(never.id)
        assert top["ratio"] == scheduling.NEVER_DONE_RATIO
        assert top["last_done_at"] is None

    def test_snoozed_is_excluded(self, client, db, make_task, owner):
        _task(
            db, make_task, name="Resting", cadence_days=7, last_done_at=ago(70),
            snoozed_until=datetime.now(timezone.utc) + timedelta(days=1),
        )
        next_worst = _task(db, make_task, name="Next", cadence_days=7, last_done_at=ago(14))
        db.commit()
        body = _focus(client, owner.id).json()
        assert body["top_overdue"]["id"] == str(next_worst.id)
        assert "Resting" not in [t["name"] for t in body["tasks"]]

    def test_only_her_recurring_chores(self, client, db, make_task, owner, kid):
        # Far dirtier than the winner, but not "an active chore of hers":
        _task(db, make_task, name="Kid's", assignee_id=kid.id, last_done_at=ago(90))
        _task(db, make_task, name="Project", task_type="project", last_done_at=ago(90))
        _task(db, make_task, name="Maint", task_type="maintenance", last_done_at=ago(90))
        _task(db, make_task, name="Zone", task_type="zone", last_done_at=ago(90))
        _task(db, make_task, name="Off", is_active=False, last_done_at=ago(90))
        mine = _task(db, make_task, name="Mine", assignee_id=owner.id, last_done_at=ago(14))
        db.commit()
        assert _focus(client, owner.id).json()["top_overdue"]["id"] == str(mine.id)

    def test_writes_nothing(self, client, db, make_task, owner):
        task = _task(db, make_task, cadence_days=7, last_done_at=ago(30))
        db.commit()
        before = (task.last_done_at, task.snoozed_until)
        settings_before = db.scalars(select(Setting)).all()
        assert _focus(client, owner.id).status_code == 200
        assert not db.new and not db.dirty and not db.deleted
        db.expire_all()
        assert db.scalars(select(CompletionLog)).all() == []
        assert len(db.scalars(select(Setting)).all()) == len(settings_before)
        assert (task.last_done_at, task.snoozed_until) == before


# ---------------------------------------------------------------------------
# GET /me (the personal tile: streak, today, this week, badges)
# ---------------------------------------------------------------------------

#: The whole response. COUNTS UP ONLY: a new key here is a decision about
#: the design rule (see schemas/hearth.HearthMeResponse), not a detail.
ME_KEYS = {
    "first_name",
    "streak",
    "longest_streak",
    "done_today",
    "done_this_week",
    "minutes_this_week",
    "badges",
}

NEW_YORK = ZoneInfo("America/New_York")  # UTC-4 in July


def ny(day: int, hour: int = 12, minute: int = 0) -> datetime:
    """A wall-clock moment in New York in July 2026, as the UTC instant
    the database stores. The 6th and the 13th are Mondays."""
    local = datetime(2026, 7, day, hour, minute, tzinfo=NEW_YORK)
    return local.astimezone(timezone.utc)


def _me(client, member):
    return client.get(f"/api/hearth/me?member={member}", headers=AUTH)


def _clock(monkeypatch, instant: datetime) -> None:
    """Pin the Hearth router's clock to `instant`, so a week boundary can
    be tested on any day the suite runs. The route reads the time once
    and hands it to the services."""

    class Pinned(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return instant.replace(tzinfo=None)
            return instant.astimezone(tz)

    monkeypatch.setattr(hearth_router, "datetime", Pinned)


def _log(db, task, member, at: datetime, **fields) -> CompletionLog:
    """A completion written straight to the log at a chosen instant. It
    skips the completion path on purpose: streaks and badges stay exactly
    as the test set them."""
    log = CompletionLog(
        task_id=task.id, completed_by=member.id, completed_at=at,
        source="direct", **fields,
    )
    db.add(log)
    db.flush()
    return log


def _earn(db, member, code: str, at: datetime) -> None:
    badge = db.scalar(select(Badge).where(Badge.code == code))
    db.add(UserBadge(user_id=member.id, badge_id=badge.id, earned_at=at))
    db.flush()


class TestMeRoute:
    def test_requires_device_token(self, client, owner):
        assert client.get(f"/api/hearth/me?member={owner.id}").status_code == 401
        r = client.get(
            f"/api/hearth/me?member={owner.id}",
            headers={"Authorization": "Bearer nope"},
        )
        assert r.status_code == 401

    def test_unconfigured_is_503(self, client, owner, monkeypatch):
        monkeypatch.setattr(app_settings, "hearth_device_token", "")
        assert _me(client, owner.id).status_code == 503

    def test_unknown_member_is_404(self, client, db):
        db.commit()
        assert _me(client, 999).status_code == 404

    def test_bad_member_is_400(self, client, db):
        db.commit()
        assert _me(client, "abc").status_code == 400

    def test_nothing_done_yet_is_all_zeros(self, client, db, owner):
        db.commit()
        assert _me(client, owner.id).json() == {
            "first_name": "Maryann",
            "streak": 0,
            "longest_streak": 0,
            "done_today": 0,
            "done_this_week": 0,
            "minutes_this_week": 0,
            "badges": [],
        }

    def test_response_is_exactly_the_seven_fields(self, client, db, make_task, owner):
        # With everything populated, so an optional extra can't hide.
        badge_service.seed_badges(db)
        scheduling.complete_task(db, _task(db, make_task), owner, "direct")
        db.commit()
        body = _me(client, owner.id).json()
        assert set(body) == ME_KEYS
        assert body["badges"]  # the first completion earned at least one
        for badge in body["badges"]:
            assert set(badge) == {"code", "name", "description", "emoji", "earned_at"}

    def test_first_name_is_the_first_word(self, client, db):
        member = User(name="Maryann Miller", password_hash="x", role="owner")
        db.add(member)
        db.commit()
        assert _me(client, member.id).json()["first_name"] == "Maryann"

    def test_counts_today_and_this_week_in_her_zone(
        self, client, db, make_task, owner, kid, monkeypatch
    ):
        settings_service.set_settings(db, owner.id, {"timezone": "America/New_York"})
        a = _task(db, make_task, name="A", estimated_minutes=10)
        b = _task(db, make_task, name="B", estimated_minutes=25)
        c = _task(db, make_task, name="C", estimated_minutes=15)
        d = _task(db, make_task, name="D", estimated_minutes=60)
        _log(db, a, owner, ny(8, 9))        # Wednesday morning: today
        _log(db, b, owner, ny(7, 23, 59))   # Tuesday night: this week, not today
        _log(db, c, owner, ny(6, 0, 0))     # the first minute of her Monday
        # Sunday 23:59 for her is already Monday in UTC. It belongs to the
        # week before.
        _log(db, d, owner, ny(5, 23, 59))
        _log(db, d, owner, ny(1))           # last week
        _log(db, d, kid, ny(8, 10))         # someone else's
        db.commit()

        _clock(monkeypatch, ny(8, 15))      # Wednesday afternoon
        body = _me(client, owner.id).json()
        assert body["done_today"] == 1
        assert body["done_this_week"] == 3
        assert body["minutes_this_week"] == 10 + 25 + 15

    def test_the_week_turns_over_at_her_monday_midnight(
        self, client, db, make_task, owner, monkeypatch
    ):
        settings_service.set_settings(db, owner.id, {"timezone": "America/New_York"})
        task = _task(db, make_task, estimated_minutes=20)
        _log(db, task, owner, ny(6, 8))     # Monday the 6th
        _log(db, task, owner, ny(12, 21))   # Sunday the 12th, 9 pm (Monday 01:00 UTC)
        db.commit()

        # Sunday 10 pm for her, Monday already in UTC: still the old week.
        _clock(monkeypatch, ny(12, 22))
        body = _me(client, owner.id).json()
        assert (body["done_today"], body["done_this_week"]) == (1, 2)
        assert body["minutes_this_week"] == 40  # the same task twice counts twice

        # Half past midnight on her Monday: a new week, nothing done yet.
        _clock(monkeypatch, ny(13, 0, 30))
        body = _me(client, owner.id).json()
        assert (body["done_today"], body["done_this_week"]) == (0, 0)
        assert body["minutes_this_week"] == 0

    def test_sent_back_completions_are_left_out(self, client, db, make_task, kid):
        chore = _task(db, make_task, assignee_id=kid.id, estimated_minutes=10)
        now = datetime.now(timezone.utc)
        _log(db, chore, kid, now, check_status="ready")
        _log(db, chore, kid, now, check_status="checked")
        _log(db, chore, kid, now, check_status="sent_back")  # wasn't done
        db.commit()
        body = _me(client, kid.id).json()
        assert (body["done_today"], body["done_this_week"]) == (2, 2)
        assert body["minutes_this_week"] == 20

    def test_done_today_agrees_with_the_done_today_route(
        self, client, db, make_task, owner
    ):
        for name in ("One", "Two", "Three"):
            scheduling.complete_task(db, _task(db, make_task, name=name), owner, "hearth")
        db.commit()
        listed = client.get(
            f"/api/hearth/done-today?member={owner.id}", headers=AUTH
        ).json()["completions"]
        assert _me(client, owner.id).json()["done_today"] == len(listed) == 3

    def test_streak_is_live_not_the_stored_number(self, client, db, owner):
        today = datetime.now(timezone.utc).date()  # the owner fixture is on UTC
        owner.current_streak = 4
        owner.longest_streak = 12
        owner.last_active_date = today - timedelta(days=1)
        db.commit()
        body = _me(client, owner.id).json()
        assert (body["streak"], body["longest_streak"]) == (4, 12)

        # Five idle days later the stored 4 is stale: nothing to show.
        owner.last_active_date = today - timedelta(days=5)
        db.commit()
        body = _me(client, owner.id).json()
        assert (body["streak"], body["longest_streak"]) == (0, 12)
        db.refresh(owner)
        assert owner.current_streak == 4  # read-only: the route didn't reset it

    def test_a_completion_from_the_wall_shows_up(self, client, db, make_task, owner):
        task = _task(db, make_task, estimated_minutes=12)
        db.commit()
        r = client.post(
            "/api/hearth/complete",
            headers=AUTH,
            json={"taskId": str(task.id), "memberId": str(owner.id)},
        )
        assert r.status_code == 200
        body = _me(client, owner.id).json()
        assert body["streak"] == 1
        assert body["done_today"] == 1
        assert body["minutes_this_week"] == 12
        # (early_bird joins it when the suite runs before 8am UTC)
        assert "first_task" in [b["code"] for b in body["badges"]]

    def test_badges_newest_first(self, client, db, owner):
        badge_service.seed_badges(db)
        december_1 = datetime(2026, 12, 1, 15, 4, 5, tzinfo=timezone.utc)
        _earn(db, owner, "first_task", datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc))
        _earn(db, owner, "streak_3", datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc))
        # Two earned in the same moment: the later award comes first.
        _earn(db, owner, "tasks_10", december_1)
        _earn(db, owner, "early_bird", december_1)
        db.commit()

        badges = _me(client, owner.id).json()["badges"]
        assert [b["code"] for b in badges] == [
            "streak_3", "early_bird", "tasks_10", "first_task",
        ]
        assert badges[2] == {
            "code": "tasks_10",
            "name": "Perfect Ten",
            "description": "Ten tasks checked off. Quietly unstoppable.",
            "emoji": "✨",
            "earned_at": "2026-12-01T15:04:05Z",
        }

    def test_only_her_own_badges(self, client, db, owner):
        other = User(name="Mitchell", password_hash="x", role="owner")
        db.add(other)
        db.flush()
        badge_service.seed_badges(db)
        _earn(db, other, "first_task", datetime(2026, 11, 1, tzinfo=timezone.utc))
        db.commit()
        assert _me(client, owner.id).json()["badges"] == []

    def test_kid_gets_counts_and_no_badges(self, client, db, make_task, owner, kid):
        # Through the real completion path, which keeps a streak for every
        # member and awards badges to owners only.
        chore = _task(db, make_task, assignee_id=kid.id, estimated_minutes=5)
        scheduling.complete_task(db, chore, kid, "hearth")
        db.commit()
        assert _me(client, kid.id).json() == {
            "first_name": "Sam",
            "streak": 1,
            "longest_streak": 1,
            "done_today": 1,
            "done_this_week": 1,
            "minutes_this_week": 5,
            "badges": [],
        }

    def test_undone_work_changes_nothing(self, client, db, make_task, owner):
        # The rule the route exists to keep: the backlog cannot be read
        # from this response. A house full of overdue chores answers
        # exactly as an empty one does.
        db.commit()
        calm = _me(client, owner.id).json()
        for days in (10, 30, 90):
            _task(db, make_task, cadence_days=7, last_done_at=ago(days))
        _task(db, make_task, name="Never done", last_done_at=None)
        _task(db, make_task, name="Hers", assignee_id=owner.id, last_done_at=ago(60))
        db.commit()
        assert _me(client, owner.id).json() == calm

    def test_writes_nothing(self, client, db, make_task, owner):
        task = _task(db, make_task, cadence_days=7, last_done_at=ago(30))
        last_active = datetime.now(timezone.utc).date() - timedelta(days=9)
        owner.current_streak = 4  # stale: the route reads 0 and leaves it be
        owner.longest_streak = 12
        owner.last_active_date = last_active
        db.commit()
        before = task.last_done_at
        settings_before = len(db.scalars(select(Setting)).all())
        assert _me(client, owner.id).status_code == 200
        assert not db.new and not db.dirty and not db.deleted
        db.expire_all()
        assert db.scalars(select(CompletionLog)).all() == []
        assert db.scalars(select(UserBadge)).all() == []
        assert len(db.scalars(select(Setting)).all()) == settings_before
        assert task.last_done_at == before
        assert (owner.current_streak, owner.longest_streak) == (4, 12)
        assert owner.last_active_date == last_active


class TestMemberWinsService:
    NOW = datetime(2026, 7, 8, 12, 0, 0, tzinfo=timezone.utc)  # a Wednesday

    def _wins(self, db, member, now=None, tz=timezone.utc):
        return hearth_service.member_wins(db, member.id, tz, now or self.NOW)

    def test_nothing_done(self, db, owner):
        wins = self._wins(db, owner)
        assert (wins.done_today, wins.done_this_week, wins.minutes_this_week) == (0, 0, 0)

    def test_week_starts_on_monday(self, db, make_task, owner):
        task = _task(db, make_task, estimated_minutes=10)
        monday = datetime(2026, 7, 6, 0, 0, tzinfo=timezone.utc)
        _log(db, task, owner, monday)                         # in
        _log(db, task, owner, monday - timedelta(seconds=1))  # Sunday: out
        wins = self._wins(db, owner)
        assert (wins.done_today, wins.done_this_week, wins.minutes_this_week) == (0, 1, 10)

    def test_on_a_monday_the_week_is_just_today(self, db, make_task, owner):
        task = _task(db, make_task, estimated_minutes=10)
        monday_noon = datetime(2026, 7, 6, 12, 0, tzinfo=timezone.utc)
        _log(db, task, owner, monday_noon - timedelta(hours=2))
        _log(db, task, owner, monday_noon - timedelta(days=1))  # Sunday
        wins = self._wins(db, owner, now=monday_noon)
        assert (wins.done_today, wins.done_this_week) == (1, 1)

    def test_today_is_never_more_than_the_week(self, db, make_task, owner):
        # Sunday, the last day of the week: all seven days are in.
        task = _task(db, make_task, estimated_minutes=10)
        sunday_night = datetime(2026, 7, 12, 23, 0, tzinfo=timezone.utc)
        for days in range(7):
            _log(db, task, owner, sunday_night - timedelta(days=days))
        wins = self._wins(db, owner, now=sunday_night)
        assert (wins.done_today, wins.done_this_week, wins.minutes_this_week) == (1, 7, 70)

    def test_zone_east_of_utc(self, db, make_task, owner):
        # Auckland is UTC+12 in July: her Monday starts on Sunday noon UTC.
        auckland = ZoneInfo("Pacific/Auckland")
        task = _task(db, make_task, estimated_minutes=10)
        _log(db, task, owner, datetime(2026, 7, 5, 12, 0, tzinfo=timezone.utc))   # Mon 00:00
        _log(db, task, owner, datetime(2026, 7, 5, 11, 59, tzinfo=timezone.utc))  # Sun 23:59
        wins = self._wins(db, owner, tz=auckland)
        assert wins.done_this_week == 1

    def test_a_completion_with_no_task_estimate_adds_zero_minutes(self, db, owner):
        # estimated_minutes is required on a task, so "missing" only
        # happens to a completion whose task row is gone (SQLite here
        # doesn't enforce the foreign key). Still a completion; no minutes.
        db.add(
            CompletionLog(
                task_id=9999, completed_by=owner.id,
                completed_at=self.NOW, source="direct",
            )
        )
        db.flush()
        wins = self._wins(db, owner)
        assert (wins.done_today, wins.done_this_week, wins.minutes_this_week) == (1, 1, 0)


class TestTopOverdueService:
    NOW = datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)

    def _top(self, db, owner):
        return hearth_service.top_overdue(db, owner.id, timezone.utc, self.NOW)

    def test_highest_ratio_wins(self, db, make_task, owner):
        _task(db, make_task, cadence_days=7, last_done_at=self.NOW - timedelta(days=10))
        worst = _task(db, make_task, cadence_days=2, last_done_at=self.NOW - timedelta(days=5))
        assert self._top(db, owner) is worst

    def test_tie_goes_to_longest_since_done(self, db, make_task, owner):
        # both exactly ratio 2.0; the one done longer ago wins
        _task(db, make_task, cadence_days=1, last_done_at=self.NOW - timedelta(days=2))
        older = _task(db, make_task, cadence_days=2, last_done_at=self.NOW - timedelta(days=4))
        assert self._top(db, owner) is older

    def test_never_done_beats_an_equal_ratio(self, db, make_task, owner):
        # cadence 2, done 3 days ago = 1.5 = NEVER_DONE_RATIO
        _task(db, make_task, cadence_days=2, last_done_at=self.NOW - timedelta(days=3))
        never = _task(db, make_task, cadence_days=2, last_done_at=None)
        assert self._top(db, owner) is never

    def test_full_tie_goes_to_lowest_id(self, db, make_task, owner):
        first = _task(db, make_task, name="A", last_done_at=None)
        _task(db, make_task, name="B", last_done_at=None)
        assert self._top(db, owner) is first

    def test_lanes_active_admits_maintenance(self, db, make_task, owner):
        _set(db, owner, zone_lane_enabled="true", zones_enabled="true")
        maint = _task(
            db, make_task, task_type="maintenance", cadence_days=30,
            last_done_at=self.NOW - timedelta(days=90),
        )
        _task(db, make_task, cadence_days=7, last_done_at=self.NOW - timedelta(days=10))
        assert self._top(db, owner) is maint
