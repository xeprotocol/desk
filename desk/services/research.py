"""Researchers, for a `read:researchers` token: who has filed, what of theirs is public, how they file,
and how to reach them. The token is the outreach team's; nothing here is served to anyone else, and
`listing` and `one` ask that themselves, so no route can answer without it.

What a row is made of, and the rule for each part:

- **Contact.** The account's name and GitHub login, which its public reports show if it has any,
  and the email the account holds: one its owner gave, one GitHub gave at sign-in, or the sender's
  address of a report that came by mail. Read from the reporter's row when asked and never kept in
  the snapshot, so an address its owner removed is gone from the next answer. `contact` is the one
  function that puts a reporter's email in an answer to a token. No payout address, no sign-in
  key, no chat id.
- **Public reports**, counted as an anonymous reader is shown them and by the rules `stats` counts
  by: a tier only once the assessment is published, an award only once the ticket is `awarded`.
- **Pace.** How many reports the account has filed and how close together. Every report counts,
  sealed or public: four in five are sealed, and an account's pace is all of them. It carries no
  report's title, state or tier. It does say that an account has filed in private, which no public
  page does; the token's brief says so to whoever reads with it.
- **Text.** How the account's public reports are laid out, read from the first 20,000 characters
  of each. A sealed body is not opened. This is every public body, once per snapshot: the cost a
  route anyone may call must never have, and the reason nobody but this token may call these.
- **Signal.** `likely-automated`, `likely-hand-run` or `unclear`, from the pace and the text, with
  the reasons. An estimate: the desk does not record how a report was written.

Every answer is logged against the token and its owner (`token.researchers`, a kind the log serves
to the team only). The numbers are collected at most once in ten minutes (`snapshot`).
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..authz import Principal, require
from ..context import Context
from ..models import RESEARCH_SCOPE, Reporter, Ticket
from . import tickets as tsvc

TTL = 600.0  # seconds a collected snapshot is served for
PAGE = 500  # public bodies read per statement
SCAN = 20_000  # characters of a body its layout is read from
SHORTEST = 40  # a body under this says nothing about how it was written (the form's own minimum)

# The pace no person keeps. One of these is enough.
BURST = 11  # reports in any 24 hours: more than the daily cap of ten the desk queues an account at
QUICK_S, QUICK = 300, 3  # this many reports filed within five minutes of the account's one before
CLOCK_HOURS, CLOCK_REPORTS = 18, 20  # filing in this many of the day's hours, over this many reports

# Of the six marks `layout_marks` counts: this many and the report is laid out the way agents lay
# one out; this few and it reads as typed.
LAID_OUT, PLAIN = 3, 1

AUTOMATED, HAND_RUN, UNCLEAR = "likely-automated", "likely-hand-run", "unclear"
SIGNALS = (AUTOMATED, HAND_RUN, UNCLEAR)
UNTIERED = "untiered"

# Bounded on purpose: a body is a reporter's text and these are run over every public one. Every run
# is counted, and a match begins only at the start of a line, at the start of a path or at a
# backtick, so no stretch of text is walked from each of its own characters.
_HEAD = re.compile(r"^#{1,4} ", re.M)
_LABEL = re.compile(r"^[ \t]{0,8}(?:[-*][ \t]{1,4})?\*\*[^*\n]{2,40}\*\*", re.M)
_CITE = re.compile(
    r"(?<![\w/.-])[\w/.-]{1,80}\.(?:go|ts|js|py|rs|sol):\d|`[\w/.-]{1,80}\.(?:go|ts|js|py|rs|sol|md)`"
)


@dataclass(frozen=True)
class _Row:
    """The columns of a ticket this reads, shaped as `assessment_held` and `award_published` read a
    ticket, so the public counts ask them and keep no rule of their own."""

    kind: str
    visibility: str
    status: str
    closed_reason: str | None
    assessed_tier: str | None
    reporter_id: int
    award_xe: int | None
    award_approved_at: datetime | None
    filed: datetime


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


# ---- the signal -------------------------------------------------------------------------------------


def layout_marks(body: str, length: int | None = None) -> int:
    """How many of six marks a report's text carries: three or more headings, three or more bold
    labels, three or more long dashes, four or more cited files, a fenced block, 2,500 characters.
    `length` is the whole body's, where `body` is only its start."""
    text = body[:SCAN]
    length = len(body) if length is None else length
    return sum(
        (
            len(_HEAD.findall(text)) >= 3,
            len(_LABEL.findall(text)) >= 3,
            text.count("\u2014") >= 3,
            len(_CITE.findall(text)) >= 4,
            text.count("```") >= 2,
            length >= 2500,
        )
    )


def pace(times: list[datetime]) -> dict:
    """An account's filing times as the numbers the signal reads. `times` is not empty."""
    ts = sorted(_utc(t) for t in times)
    most, j = 0, 0
    for i, t in enumerate(ts):
        while t - ts[j] > timedelta(hours=24):
            j += 1
        most = max(most, i - j + 1)
    return {
        "reports": len(ts),
        "first": ts[0].date().isoformat(),
        "last": ts[-1].date().isoformat(),
        "most_in_24h": most,
        "within_5_min": sum(1 for a, b in zip(ts, ts[1:]) if (b - a).total_seconds() < QUICK_S),
        "hours_of_day": len({t.hour for t in ts}),
    }


def signal_of(p: dict, text: dict) -> tuple[str, list[str]]:
    """The label and its reasons, from `pace` and the text counts."""
    why = []
    if p["most_in_24h"] >= BURST:
        why.append(f"{p['most_in_24h']} reports in one 24 hours")
    if p["within_5_min"] >= QUICK:
        why.append(f"{p['within_5_min']} reports filed within five minutes of the one before")
    if p["hours_of_day"] >= CLOCK_HOURS and p["reports"] >= CLOCK_REPORTS:
        why.append(f"files in {p['hours_of_day']} of the day's 24 hours")
    if why:
        return AUTOMATED, why
    if text["read"] and text["plain"] * 2 >= text["read"]:
        return HAND_RUN, [
            f"{text['plain']} of {text['read']} public reports read as typed, and no burst of filing"
        ]
    if not text["read"]:
        return UNCLEAR, ["no burst of filing, and no public report to read"]
    return UNCLEAR, [
        f"no burst of filing; {text['laid_out']} of {text['read']} public reports are laid out the "
        "way agents lay one out, which a careful person's are too"
    ]


# ---- collecting -------------------------------------------------------------------------------------


def _public(rows: list[_Row]) -> dict:
    pub = [r for r in rows if r.visibility == "public"]
    fixed = [r for r in pub if r.status in tsvc.FIXED_STATUSES]
    by_tier = Counter(r.assessed_tier or UNTIERED for r in fixed if not tsvc.assessment_held(r))
    # the leaderboard's filter, a row at a time
    awarded = [r for r in pub if tsvc.award_published(r) and r.award_approved_at is not None]
    closed = Counter(r.closed_reason or "other" for r in pub if r.status == "closed")
    return {
        "reports": len(pub),
        "open": sum(1 for r in pub if r.status in tsvc.OPEN_STATUSES),
        "fixed": len(fixed),
        "fixed_by_tier": dict(sorted(by_tier.items())),
        "closed": dict(sorted(closed.items())),
        "awarded": len(awarded),
        "award_xe": sum(int(r.award_xe or 0) for r in awarded),
    }


async def _layouts(db: AsyncSession) -> dict[int, list[int]]:
    """Each reporter's public bodies as their mark counts. Read a page at a time, by id, the start
    of each body and its length and no more of it, and marked off the event loop."""
    out: dict[int, list[int]] = defaultdict(list)
    last = ""
    while True:
        q = (
            select(
                Ticket.id, Ticket.reporter_id, func.left(Ticket.body, SCAN), func.char_length(Ticket.body)
            )
            .where(
                Ticket.kind == "bounty", Ticket.visibility == "public", Ticket.reporter_id.isnot(None),
                Ticket.id > last,
            )
            .order_by(Ticket.id.asc())
            .limit(PAGE)
        )
        page = [(tid, rid, start or "", int(n or 0)) for tid, rid, start, n in (await db.execute(q)).all()]
        if not page:
            return out
        marks = await asyncio.to_thread(lambda: [layout_marks(start, n) for _, _, start, n in page])
        for (_, rid, _start, n), m in zip(page, marks):
            if n >= SHORTEST:
                out[rid].append(m)
        last = page[-1][0]


async def collect(db: AsyncSession, now: datetime | None = None) -> dict:
    """Every account that has filed a bounty report, as its counts and its signal. No contact details:
    those are read when a row is served. JSON all the way down, keyed by reporter id."""
    now = _utc(now) if now else datetime.now(timezone.utc)
    filed = func.coalesce(Ticket.source_created_at, Ticket.created_at)
    q = select(
        Ticket.kind, Ticket.visibility, Ticket.status, Ticket.closed_reason, Ticket.assessed_tier,
        Ticket.reporter_id, Ticket.award_xe, Ticket.award_approved_at, filed,
    ).where(Ticket.kind == "bounty", Ticket.reporter_id.isnot(None))
    by: dict[int, list[_Row]] = defaultdict(list)
    for r in (await db.execute(q)).all():
        row = _Row(*r)
        by[row.reporter_id].append(row)
    layouts = await _layouts(db)
    out: dict[int, dict] = {}
    for rid, rows in by.items():
        p = pace([r.filed for r in rows])
        marks = layouts.get(rid, [])
        text = {
            "read": len(marks),
            "laid_out": sum(1 for m in marks if m >= LAID_OUT),
            "plain": sum(1 for m in marks if m <= PLAIN),
        }
        label, why = signal_of(p, text)
        out[rid] = {
            "signal": {"label": label, "why": why}, "pace": p, "text": text, "public": _public(rows),
        }
    return {"as_of": now.isoformat(timespec="seconds"), "researchers": out}


_cached: tuple[float, dict] | None = None
_collecting = asyncio.Lock()


async def snapshot(db: AsyncSession) -> dict:
    """`collect`, at most once in ten minutes, whoever asks and however often."""
    global _cached
    if _cached and time.monotonic() - _cached[0] < TTL:
        return _cached[1]
    async with _collecting:
        if _cached and time.monotonic() - _cached[0] < TTL:
            return _cached[1]
        data = await collect(db)
        _cached = (time.monotonic(), data)
        return data


# ---- serving ----------------------------------------------------------------------------------------


def _asked(p: Principal) -> None:
    """Who may be answered: a token holding the scope, and nothing else. The desk itself may do
    everything (`authz.SYSTEM`) and is still not answered here: an answer is logged against a token
    and its owner, and without a token there is nobody to log it against."""
    require(p, RESEARCH_SCOPE)
    if p.token is None:
        raise HTTPException(403, f"{RESEARCH_SCOPE} is asked with a token")


def contact(r: Reporter) -> dict:
    """How a researcher is named and reached, from their row as it is now. The one place a reporter's
    email is put in an answer to a token."""
    login = r.github_login or None
    return {
        "name": r.display_name or login,
        "github_login": login,
        "github_url": f"https://github.com/{login}" if login else None,
        "email": r.email or None,
    }


def _row(r: Reporter, counted: dict) -> dict:
    return {"id": r.id, **contact(r), **counted, "reports_url": f"/v1/researchers/{r.id}"}


async def _logged(ctx: Context, db: AsyncSession, p: Principal, what: dict) -> None:
    """Who was given contact details, and which: the question as it was asked, so the rows served
    can be named afterwards. Caller commits."""
    payload = {"token": p.token.id, "owner": p.token.owner_id, **what}
    await ctx.events.append(db, "token.researchers", p.actor, payload, public=False)


def _order(counted: dict[int, dict]):
    """Most awarded first, then most fixed, then most public reports; the id last, so a page boundary
    never falls between two rows with no order of their own."""

    def key(rid: int):
        pub = counted[rid]["public"]
        return (-pub["award_xe"], -pub["fixed"], -pub["reports"], rid)

    return key


async def listing(
    ctx: Context,
    db: AsyncSession,
    p: Principal,
    *,
    signal: str | None = None,
    has_email: bool | None = None,
    offset: int = 0,
    limit: int = 100,
) -> dict:
    """A page of researchers, each with contact details. Logged; caller commits."""
    _asked(p)
    if signal is not None and signal not in SIGNALS:
        raise HTTPException(400, f"signal is one of {', '.join(SIGNALS)}")
    snap = await snapshot(db)
    counted = snap["researchers"]
    ids = [rid for rid, c in counted.items() if signal is None or c["signal"]["label"] == signal]
    if has_email is not None:
        q = select(Reporter.id).where(Reporter.email != "")
        reachable = set((await db.execute(q)).scalars().all())
        ids = [rid for rid in ids if (rid in reachable) == has_email]
    ids.sort(key=_order(counted))
    offset, limit = max(offset, 0), min(max(limit, 1), 500)
    page = ids[offset : offset + limit]
    people: dict[int, Reporter] = {}
    if page:
        found = (await db.execute(select(Reporter).where(Reporter.id.in_(page)))).scalars().all()
        people = {r.id: r for r in found}
    rows = [_row(people[rid], counted[rid]) for rid in page if rid in people]
    asked = {"signal": signal, "has_email": has_email, "offset": offset, "limit": limit}
    # the ids themselves: the order is the snapshot's, which is not kept, so a page number alone
    # would not say afterwards whose address was in it
    served = {"reporters": [r["id"] for r in rows], "emails": sum(1 for r in rows if r["email"])}
    await _logged(ctx, db, p, {**asked, **served})
    return {
        "researchers": rows, "count": len(rows), "offset": offset, "total": len(ids),
        "as_of": snap["as_of"],
    }


async def one(
    ctx: Context, db: AsyncSession, p: Principal, rid: int, *, offset: int = 0, limit: int = 100
) -> dict:
    """One researcher and their public reports, newest first, each as the ticket list serves it to
    this reader (`tickets.to_dict`). Logged; caller commits."""
    _asked(p)
    snap = await snapshot(db)
    counted = snap["researchers"].get(rid)  # asked of the snapshot first: an id nobody holds asks nothing
    r = None
    if counted is not None:
        r = (await db.execute(select(Reporter).where(Reporter.id == rid))).scalar_one_or_none()
    if r is None:
        raise HTTPException(404, "no such researcher")
    theirs = (Ticket.reporter_id == rid, Ticket.kind == "bounty", Ticket.visibility == "public")
    filed = func.coalesce(Ticket.source_created_at, Ticket.created_at)
    offset, limit = max(offset, 0), min(max(limit, 1), 500)
    q = select(Ticket).where(*theirs).order_by(filed.desc(), Ticket.id.asc()).offset(offset).limit(limit)
    tickets = list((await db.execute(q)).scalars().all())
    total = int((await db.execute(select(func.count()).select_from(Ticket).where(*theirs))).scalar_one())
    hidden = await tsvc.hidden_targets(db, p, tickets)
    await _logged(ctx, db, p, {"reporter": rid, "emails": 1 if r.email else 0})
    return {
        "researcher": _row(r, counted),
        "reports": [tsvc.to_dict(ctx, t, p, hidden=hidden) for t in tickets],
        "count": len(tickets), "offset": offset, "total": total, "as_of": snap["as_of"],
    }
