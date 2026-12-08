"""Request/response shapes for the Hearth wall (docs/hearth-integration.md).

These match Hearth's client (src/lib/tada/client.ts) exactly. Every id is
a STRING on the wire — Tada's integer User/Room/Task/CompletionLog ids
serialized with str(); Hearth treats room ids as opaque round-trip values
and resolves memberId through its own TADA_MEMBERS map. The `room` field
inside a task/completion is the room NAME (display text), not the filter
id — the same split the doc's examples show.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class HearthRoom(BaseModel):
    id: str
    name: str


class HearthRoomsResponse(BaseModel):
    rooms: list[HearthRoom]


class HearthTask(BaseModel):
    """A single task for the Clean view — id/name/room only. The decay
    score is deliberately absent (SPEC D4: the wall shows one task, never
    a priority number)."""

    id: str
    name: str
    room: str | None


class HearthNextResponse(BaseModel):
    task: HearthTask | None


class HearthFocusTask(BaseModel):
    """One home-screen card for Home Base (GET /api/hearth/focus). Field
    names are snake_case: this route's contract is Hearth's Home Base
    aggregator, not the wall client."""

    id: str
    name: str
    room: str | None
    estimated_minutes: int


class HearthOverdueTask(HearthFocusTask):
    """The member's single most-overdue chore. Unlike /next, this one does
    carry the decay ratio: Home Base asked for it to say how overdue."""

    band: str  # always "overdue" (scheduling.band_for_ratio)
    ratio: float  # dirtiness ratio, 2 decimals; never-done = NEVER_DONE_RATIO
    last_done_at: datetime | None  # UTC; null = never done


class HearthFocusResponse(BaseModel):
    tasks: list[HearthFocusTask]
    top_overdue: HearthOverdueTask | None


class HearthBadge(BaseModel):
    """A badge the member has earned (GET /api/hearth/me). Only earned
    badges are ever sent, each with when it was earned (SPEC §5:
    accumulation, never a checklist of the unearned). `code` is the
    stable identity (services/badges.SEED_BADGES); there is no id."""

    code: str
    name: str
    description: str
    emoji: str
    earned_at: datetime  # UTC


class HearthMeResponse(BaseModel):
    """One member's wins, for the personal tile on their own Hearth page
    (GET /api/hearth/me). Snake_case, like /focus.

    COUNTS UP ONLY. Every field is something the member did or earned.
    Nothing here may come from undone work: no backlog size, nothing
    remaining, due or overdue, no ratio or band, no target, no "X of Y".
    This is the rule both apps are built on (Tada's "guide, don't list";
    Hearth spec D4), and a tile with a denominator is the list again.
    Before adding a field, ask whether it could ever tell her how much is
    left; if it could, it doesn't belong. tests/test_hearth.py pins the
    exact key set so an addition is a decision, not an accident."""

    first_name: str
    # Live (services/streaks.live_streak), not the stored number: 0 once
    # the streak has ended, which means "nothing to show", never a loss.
    streak: int
    longest_streak: int
    done_today: int
    done_this_week: int  # Monday-start week in the member's timezone
    minutes_this_week: int  # sum of estimated_minutes of this week's completions
    badges: list[HearthBadge]  # newest first; [] for a kid


class HearthCompletion(BaseModel):
    completionId: str
    taskName: str
    room: str | None
    completedAt: datetime  # in the member's timezone, so the ISO offset is local
    # Parent check (optional, additive): "ready" = waiting for a parent to
    # look, "checked" = a parent inspected it; null = an ordinary completion.
    checkStatus: str | None = None


class HearthDoneTodayResponse(BaseModel):
    completions: list[HearthCompletion]


class HearthKidChore(BaseModel):
    id: str
    name: str
    done: bool
    completionId: str | None = None  # the undo handle, present only when done
    # Parent check (optional, additive): on a done chore "ready" (waiting
    # for a parent to look) or "checked"; on an outstanding one
    # "sent_back" (a parent sent it back for another go); else null.
    checkStatus: str | None = None


class HearthKid(BaseModel):
    memberId: str
    chores: list[HearthKidChore]


class HearthKidsResponse(BaseModel):
    kids: list[HearthKid]


class HearthCompleteRequest(BaseModel):
    taskId: str
    memberId: str
    source: Literal["hearth"] = "hearth"


class HearthCompleteResponse(BaseModel):
    completionId: str
    # "ready" when the chore needs a parent check and now waits for one;
    # null for an ordinary completion. Optional, additive.
    checkStatus: str | None = None


class HearthUndoRequest(BaseModel):
    completionId: str
    memberId: str
