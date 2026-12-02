"""Read compositions for the Hearth wall (docs/hearth-integration.md).

Hearth's two aggregate reads — a member's done-today feed and every kid's
chore board — aren't new data, just new lenses over the same CompletionLog
and the same decay-ranked chores the app already serves. Everything here
composes existing pieces (scheduling.chores_for_user, the CompletionLog
day window) rather than adding a parallel chore system.
"""

from datetime import datetime, time, timedelta, timezone, tzinfo

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.models.completion_log import CompletionLog
from app.models.task import Task
from app.models.user import User
from app.services import parent_check, scheduling, settings_service


def _local_day_bounds(tz: tzinfo) -> tuple[datetime, datetime]:
    """The [start, end) of today in the given timezone — her calendar day,
    not UTC's (same boundary routers/done_today.py uses)."""
    local_today = datetime.now(tz).date()
    day_start = datetime.combine(local_today, time.min, tzinfo=tz)
    return day_start, day_start + timedelta(days=1)


def member_completions_today(
    db: Session, member_id: int, tz: tzinfo
) -> list[CompletionLog]:
    """One member's completions from today, newest first — the done-today
    celebration feed for the Hearth Clean view. Task + room eager-loaded
    for the projection."""
    day_start, day_end = _local_day_bounds(tz)
    return list(
        db.scalars(
            select(CompletionLog)
            .options(joinedload(CompletionLog.task).joinedload(Task.room))
            .where(
                CompletionLog.completed_by == member_id,
                CompletionLog.completed_at >= day_start,
                CompletionLog.completed_at < day_end,
                parent_check.counts_as_done(),  # a sent-back chore wasn't done
            )
            .order_by(CompletionLog.completed_at.desc())
        ).all()
    )


def kids_chores(
    db: Session, tz: tzinfo
) -> list[tuple[User, list[dict]]]:
    """Every kid's chore board for today: for each `role=="kid"` member,
    their outstanding chores plus what they've already checked off (gap
    #6 — outstanding + completed).

    Outstanding is `scheduling.chores_for_user(...).mine` — active chores
    assigned to that kid, decay-ranked and already past the shared
    freshness gate (a chore done today drops out until it needs doing
    again). Completed is today's CompletionLog for that kid.

    Deduped by task, completed winning: a daily chore checked off this
    morning can re-age past the freshness gate by evening and reappear in
    `mine`, but "you did it today" is the honest thing to show, so it is
    listed once, done. Each entry is {task, done, completion_id,
    check_status}; the completion_id is the undo handle for a done chore,
    None otherwise. check_status is the parent check (services/
    parent_check.py): "ready" or "checked" on a done chore, "sent_back" on
    an outstanding one a parent sent back, else None. A sent-back
    completion doesn't count as done, so its chore is outstanding again."""
    day_start, day_end = _local_day_bounds(tz)
    kids = db.scalars(
        select(User).where(User.role == "kid").order_by(User.id)
    ).all()

    boards: list[tuple[User, list[dict]]] = []
    for kid in kids:
        logs = db.scalars(
            select(CompletionLog)
            .options(joinedload(CompletionLog.task).joinedload(Task.room))
            .where(
                CompletionLog.completed_by == kid.id,
                CompletionLog.completed_at >= day_start,
                CompletionLog.completed_at < day_end,
                parent_check.counts_as_done(),  # a sent-back chore is due again
            )
            .order_by(CompletionLog.completed_at.desc())
        ).all()
        # Most recent completion per task (desc order → first seen wins), so
        # a chore done twice today shows once with its latest undo handle.
        done_by_task: dict[int, CompletionLog] = {}
        for log in logs:
            done_by_task.setdefault(log.task_id, log)

        mine, _ = scheduling.chores_for_user(db, kid.id, tz=tz)
        pending = parent_check.pending_states(db, [task.id for task in mine])
        entries: list[dict] = [
            {
                "task": task,
                "done": False,
                "completion_id": None,
                "check_status": (
                    parent_check.SENT_BACK
                    if task.id in pending
                    and pending[task.id].check_status == parent_check.SENT_BACK
                    else None
                ),
            }
            for task in mine
            if task.id not in done_by_task  # completed today wins
        ]
        entries += [
            {
                "task": log.task,
                "done": True,
                "completion_id": log.id,
                "check_status": log.check_status,
            }
            for log in done_by_task.values()
        ]
        boards.append((kid, entries))
    return boards


def top_overdue(
    db: Session, member_id: int, tz: tzinfo, now: datetime
) -> Task | None:
    """The member's single most-overdue chore, for Home Base, or None.

    The pool is the recurring part of what her home focus draws from, so
    it is "an active chore of hers" in the app's own terms:
    - lanes active: scheduling.recurring_candidates (routine,
      weekly_blessing, maintenance);
    - lanes off (production today): scheduling.candidate_tasks, which
      already leaves out maintenance and projects, narrowed to
      RECURRING_TYPES — i.e. routine and weekly_blessing.
    Either way: active only, unassigned or assigned to her (a kid's or
    another member's chore is delegated work, not hers), resting
    (snoozed) tasks excluded (`resting_fallback=False`), zone missions
    excluded (their out-of-window ratio is never debt) and projects
    excluded (manual only). List items aren't Tasks.

    Overdue = dirtiness_ratio >= BAND_OVERDUE (never-done counts as
    NEVER_DONE_RATIO). Highest ratio wins; ties go to the longest since
    last_done_at (never done first), then the lowest id. Reads only."""
    if settings_service.lanes_active(db, member_id):
        pool = scheduling.recurring_candidates(
            db, for_user_id=member_id, resting_fallback=False, now=now, tz=tz
        )
    else:
        pool = [
            task
            for task in scheduling.candidate_tasks(
                db, for_user_id=member_id, resting_fallback=False, now=now, tz=tz
            )
            if task.task_type in scheduling.RECURRING_TYPES
        ]
    overdue = [
        task
        for task in pool
        if scheduling.dirtiness_ratio(task, now) >= scheduling.BAND_OVERDUE
    ]
    if not overdue:
        return None
    never = datetime.min.replace(tzinfo=timezone.utc)

    def sort_key(task: Task):
        last = task.last_done_at
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)  # SQLite: naive UTC
        return (-scheduling.dirtiness_ratio(task, now), last or never, task.id)

    return min(overdue, key=sort_key)
