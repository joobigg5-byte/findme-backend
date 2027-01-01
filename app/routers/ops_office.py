"""
Get-Me for the institution itself: attendance, requests for approval, staff
reports, the registry of letters and files, chat, equipment and stores.
"""
import csv
import datetime as dt
import io
import json
import re
from typing import List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from jose import jwt
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import auth, models, ops_core as core, ops_models as m, ops_people as people
from ..auth import limiter
from ..database import get_db
from ..ops_core import Actor, get_actor, get_boss, get_crew, get_head
from .ops_desk import _safe, _tz
from .ops_work import HHMM
from . import ops_track as track

router = APIRouter(prefix="/facilities/{facility_id}/ops/work", tags=["get-me, office"])

Ref = Field(None, max_length=60)
Refs = Field([], max_length=8)


def _me(actor: Actor) -> m.Member:
    if not actor.member:
        raise HTTPException(409, "This is for people on the staff list")
    return actor.member


def _mine(db: Session, actor: Actor) -> list:
    """The people this manager or team leader looks after."""
    return [p for p in people.crew(db, actor.fid) if actor.boss or actor.leads(p)]


def _lead(db: Session, actor: Actor, member_id: int, lock: bool = False) -> m.Member:
    p = core.get_row(db, m.Member, actor.fid, member_id, lock=lock)
    if not actor.leads(p):
        raise HTTPException(403, "They are not in your team")
    return p


def _bosses(db: Session, actor: Actor) -> list:
    return [k for k in core.team_keys(db, actor.facility, roles=("manager",)) if k != actor.key]


def _like(text: str) -> str:
    return "%" + text.strip()[:80].replace("\\", "").replace("%", r"\%").replace("_", r"\_") + "%"


@router.post("/file", status_code=201)
@limiter.limit("300/minute")
async def add_file(request: Request, name: str = "", video: bool = False, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    """A picture, a document, a voice note or a short video, to attach to something."""
    name = re.sub(r"[\x00-\x1f\x7f\"\\/<>|:*?]", " ", name).strip()[-160:]
    if video and not actor.crew:
        raise HTTPException(403, "Videos are for the staff chats")
    content, mime = await core.read_file(request, name, video)
    row = core.add(db, m.OpsFile(facility_id=actor.fid, mime=mime, content=content, name=name))
    if video:
        core.make_room(db, actor.fid)
    db.commit()
    return {"file": core.photo_ref(row.id), "name": name, "mime": mime}


# ---------- Attendance ----------

def _count(rows: list) -> dict:
    n = {}
    for r in rows:
        n[r["state"]] = n.get(r["state"], 0) + 1
    came = n.get("present", 0) + n.get("late", 0)
    return {**{k: n.get(k, 0) for k in ("late", "missing", "absent", "excused", "leave", "sick", "trip", "due", "off")}, "came": came, "here": sum(r["here"] for r in rows),
            "expected": came + sum(n.get(k, 0) for k in ("missing", "absent", "excused", "sick", "due"))}


@router.get("/attendance")
def attendance(day: Optional[dt.date] = None, actor: Actor = Depends(get_head), db: Session = Depends(get_db)):
    """The register for one day."""
    _, config = core.load_config(actor.facility, db)
    day = day or core.today(core.zone(config))
    book = people.Book(db, actor.facility, config, day, day, _mine(db, actor))
    rows = [{"id": p.id, "name": p.name, "team": p.team or "", "title": p.title or "", "phone": p.phone or "", **book.day(p, day)} for p in book.people]
    order = {"missing": 0, "absent": 0, "late": 1, "sick": 2, "excused": 2, "leave": 2, "trip": 2, "due": 3, "present": 4, "off": 5}
    return {"day": day.isoformat(), "today": book.today.isoformat(), "opened": core.iso(book.opened), "count": _count(rows), "rows": sorted(rows, key=lambda r: (order[r["state"]], r["name"].lower()))}


class MarkIn(BaseModel):
    day: dt.date
    mark: Literal["in", "out", "absent", "excused", "clear"]
    time: Optional[str] = Field(None, pattern=HHMM)
    note: str = Field("", max_length=500)


@router.post("/attendance/{member_id}/mark")
def mark(member_id: int, payload: MarkIn, actor: Actor = Depends(get_head), db: Session = Depends(get_db)):
    """A manager fills in or corrects the register. Their name stays on it."""
    if actor.member and member_id == actor.member.id:
        raise HTTPException(403, "Someone else must correct your own register")
    p = _lead(db, actor, member_id, lock=True)
    _, config = core.load_config(actor.facility, db)
    tz, today = core.zone(config), core.today(core.zone(config))
    if payload.day > today:
        raise HTTPException(409, "That day has not come yet")
    book = people.Book(db, actor.facility, config, payload.day, payload.day, [p])
    row, hours, live = people.row_for(db, actor.fid, p.id, payload.day), book.hours(p, payload.day), payload.day == today
    at = core.to_utc(dt.datetime.combine(payload.day, dt.time.fromisoformat(payload.time)), tz) if payload.time else None
    if at and payload.mark == "out" and row.in_at and at < row.in_at and hours and hours[1].date() > hours[0].date():
        at += dt.timedelta(days=1)  # a night shift
    if at and at > core.now() + dt.timedelta(minutes=1):
        raise HTTPException(409, "That time has not come yet")
    if payload.mark == "in":
        at = at or (core.now() if live else hours[0] if hours else core.to_utc(dt.datetime.combine(payload.day, dt.time(9)), tz))
        if row.since:
            row.worked, row.in_at, row.since = 0, at, at
        elif live and not row.out_at:
            row.in_at = row.in_at or at
            row.since, p.on_duty, p.duty_since = at, True, at
        else:
            row.in_at = at
            row.out_at = row.out_at if row.out_at and row.out_at > at else max(at, hours[1] if hours and hours[1] < core.now() else at)
            row.worked = int((row.out_at - row.in_at).total_seconds())
        row.mark, row.how = "", "manager"
    elif payload.mark == "out":
        if not row.in_at:
            raise HTTPException(409, "They have not signed in")
        at = at or (core.now() if row.since else hours[1] if hours else core.now())
        if at < row.in_at:
            raise HTTPException(409, "That is before they signed in")
        row.worked = int((at - row.in_at).total_seconds()) if not row.since or payload.time else row.worked + int((at - row.since).total_seconds())
        if row.since:
            p.on_duty, p.duty_since = False, None
        row.out_at, row.since, row.forgot = at, None, False
    elif payload.mark == "clear":
        if row.since:
            p.on_duty, p.duty_since = False, None
        row.in_at = row.out_at = row.since = row.metres = None
        row.worked, row.mark, row.forgot = 0, "", False
    else:
        if row.in_at:
            raise HTTPException(409, "They signed in that day. Clear the day first.")
        row.mark = payload.mark
    row.note, row.by_name = payload.note.strip() or ("" if payload.mark == "clear" else row.note or ""), actor.name
    db.commit()
    people.forget(actor.fid)
    core.touch(actor.fid)
    return {"id": p.id, "name": p.name, **people.Book(db, actor.facility, config, payload.day, payload.day, [p]).day(p, payload.day)}


def _span(days: int, config: dict):
    end = core.today(core.zone(config))
    return end - dt.timedelta(days=min(max(days, 1), 366) - 1), end


def _days(book: people.Book, p: m.Member, brief: bool = False) -> list:
    return [book.day(p, book.first + dt.timedelta(days=i), brief) for i in range((book.last - book.first).days + 1)]


def _leave_left(db: Session, p: m.Member, config: dict) -> dict:
    year = core.today(core.zone(config)).year
    used = db.query(func.coalesce(func.sum(m.Ask.days), 0)).filter(m.Ask.member_id == p.id, m.Ask.kind == "leave", m.Ask.status == "approved", m.Ask.from_day >= dt.date(year, 1, 1), m.Ask.from_day <= dt.date(year, 12, 31)).scalar()
    total = p.leave_days if p.leave_days is not None else config["office"]["leave_days"]
    return {"total": total, "used": int(used), "left": total - int(used)}


@router.get("/people/{member_id}")
def person(member_id: int, days: int = 30, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """One person's days, work and papers. Staff can open their own page, managers anyone's."""
    p = core.get_row(db, m.Member, actor.fid, member_id)
    if not actor.leads(p) and not (actor.member and actor.member.id == member_id):
        raise HTTPException(403, "Only managers can open this")
    _, config = core.load_config(actor.facility, db)
    first, last = _span(days, config)
    book = people.Book(db, actor.facility, config, first, last, [p])
    rows = _days(book, p)
    since = core.day_bounds(first, book.tz)[0]
    papers = db.query(m.StaffPaper).filter(m.StaffPaper.member_id == p.id).order_by(m.StaffPaper.until).all()
    return {"id": p.id, "key": f"m{p.id}", "name": p.name, "team": p.team or "", "title": p.title or "", "phone": p.phone or "", "days": rows[::-1], "sum": people.tally(rows), "leave": _leave_left(db, p, config), "work": _work(db, actor.fid, since).get(p.id, NO_WORK),
            "reports": db.query(func.count(m.StaffReport.id)).filter(m.StaffReport.member_id == p.id, m.StaffReport.day >= first).scalar(), "span": len(rows),
            "papers": [paper_view(db, x, p) for x in papers]}


NO_WORK = {"done": 0, "open": 0, "late": 0, "on_time": None}


def _work(db: Session, facility_id: int, since: dt.datetime) -> dict:
    """What each person finished, from the job list."""
    out = {}
    for j in db.query(m.Job.assignee_id, m.Job.status, m.Job.due_at, m.Job.done_at).filter(m.Job.facility_id == facility_id, m.Job.assignee_id.isnot(None), m.Job.kind != "feedback", or_(m.Job.done_at >= since, m.Job.status.in_(core.OPEN))).all():
        w = out.setdefault(j.assignee_id, {"done": 0, "open": 0, "late": 0, "on_time": 0})
        if j.status in core.OPEN:
            w["open"] += 1
            w["late"] += bool(j.due_at and j.due_at < core.now())
        elif j.status == "done":
            w["done"] += 1
            w["on_time"] += bool(not j.due_at or j.done_at <= j.due_at)
    for w in out.values():
        w["on_time"] = round(100 * w["on_time"] / w["done"]) if w["done"] else None
    return out


def _everyone(db: Session, actor: Actor, config: dict, days: int) -> list:
    first, last = _span(days, config)
    book = people.Book(db, actor.facility, config, first, last, _mine(db, actor))
    work = _work(db, actor.fid, core.day_bounds(first, book.tz)[0])
    sent = dict(db.query(m.StaffReport.member_id, func.count(m.StaffReport.id)).filter(m.StaffReport.facility_id == actor.fid, m.StaffReport.day >= first).group_by(m.StaffReport.member_id).all())
    return [{"id": p.id, "name": p.name, "team": p.team or "", "title": p.title or "", **people.tally(_days(book, p, brief=True)), "work": work.get(p.id, NO_WORK), "reports": sent.get(p.id, 0)} for p in book.people]


@router.get("/people")
def everyone(days: int = 30, actor: Actor = Depends(get_head), db: Session = Depends(get_db)):
    """How each person and each team is doing over some days."""
    _, config = core.load_config(actor.facility, db)
    rows, teams = _everyone(db, actor, config, days), {}
    for r in rows:
        t = teams.setdefault(r["team"] or "No team", {"name": r["team"] or "No team", "people": 0, "came": 0, "expected": 0, "late": 0, "lost": 0, "done": 0})
        t["people"] += 1
        for k in ("came", "expected", "late", "lost"):
            t[k] += r[k]
        t["done"] += r["work"]["done"]
    for t in teams.values():
        t["rate"] = round(100 * t["came"] / t["expected"]) if t["expected"] else None
    return {"days": days, "people": sorted(rows, key=lambda r: (not r["look"], r["rate"] if r["rate"] is not None else 101, r["name"].lower())), "teams": sorted(teams.values(), key=lambda t: t["name"])}


# ---------- The shared tablet at the staff door ----------

class PinIn(BaseModel):
    pin: str = Field(..., pattern=r"^\d{4,8}$")


@router.post("/pin", status_code=204)
def set_pin(payload: PinIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    if len(set(payload.pin)) == 1 or payload.pin in "0123456789876543210":
        raise HTTPException(422, "Choose a number that is harder to guess")
    _me(actor).pin_hash = auth.hash_password(payload.pin)
    db.commit()


@router.post("/members/{member_id}/pin", status_code=204)
def give_pin(member_id: int, payload: PinIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    """For people without a phone: a manager sets their first number."""
    p = core.get_row(db, m.Member, actor.fid, member_id)
    if p.role == "manager" and actor.role != "owner":
        raise HTTPException(403, "Only the owner can do that for a manager")
    p.pin_hash = auth.hash_password(payload.pin)
    db.commit()


@router.post("/tablet/link")
def tablet_link(actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    """A key that can only sign people in and out. A new one switches the old tablet off."""
    row = core.ensure_config(actor.facility, db, lock=True)
    counters = json.loads(row.counters or "{}")
    counters["tablet"] = counters.get("tablet", 0) + 1
    row.counters = json.dumps(counters)
    db.commit()
    payload = {"kind": "tablet", "fid": actor.fid, "n": counters["tablet"], "exp": core.now() + dt.timedelta(days=730)}
    return {"key": jwt.encode(payload, auth.SECRET_KEY, algorithm=auth.ALGORITHM)}


def get_tablet(facility_id: int, token: str = Depends(core.bearer), db: Session = Depends(get_db)) -> models.Facility:
    payload = auth.decode_access_token(token or "") or {}
    row = db.query(m.OpsConfig).filter(m.OpsConfig.facility_id == facility_id).first()
    if payload.get("kind") != "tablet" or payload.get("fid") != facility_id or not row or json.loads(row.counters or "{}").get("tablet") != payload.get("n"):
        raise HTTPException(403, "This screen was switched off. Ask a manager for a new link.")
    return core.find_facility(facility_id, db)


@router.get("/tablet")
def tablet(facility: models.Facility = Depends(get_tablet), db: Session = Depends(get_db)):
    return [{"id": p.id, "name": p.name, "team": p.team or "", "here": p.on_duty, "pin": bool(p.pin_hash)} for p in people.crew(db, facility.id)]


class TabletIn(PinIn):
    member_id: int


@router.post("/tablet")
@limiter.limit("300/minute")
def tablet_clock(request: Request, payload: TabletIn, facility: models.Facility = Depends(get_tablet), db: Session = Depends(get_db)):
    p = core.get_row(db, m.Member, facility.id, payload.member_id, lock=True)
    if not core.few_tries(f"pin{p.id}", 5, 900):
        raise HTTPException(429, "Too many wrong numbers. Wait 15 minutes, or ask your manager.")
    if not p.active or not p.pin_hash or not auth.verify_password(payload.pin, p.pin_hash):
        core.count_try(f"pin{p.id}")
        raise HTTPException(401, "That number isn't right")
    core.clear_tries(f"pin{p.id}")
    _, config = core.load_config(facility, db)
    people.clock(db, facility, config, p, not p.on_duty, how="tablet")
    on, name = p.on_duty, p.name
    db.commit()
    core.touch(facility.id)
    return {"name": name, "on": on}


# ---------- Requests that need a yes ----------

ASKS = ("leave", "sick", "trip", "supplies", "money", "transport", "letter", "other")
DATED = ("leave", "sick", "trip")


class AskIn(BaseModel):
    kind: Literal[ASKS]
    title: str = Field("", max_length=200)
    detail: str = Field("", max_length=4000)
    amount: str = Field("", max_length=60)
    from_day: Optional[dt.date] = None
    to_day: Optional[dt.date] = None
    files: List[str] = Refs


class DecideIn(BaseModel):
    status: Literal["approved", "declined", "cancelled"]
    note: str = Field("", max_length=1000)


ASK_NAMES = {"leave": "Leave", "sick": "Sick", "trip": "Work trip or training", "supplies": "Supplies", "money": "Money", "transport": "Transport", "letter": "A letter or document", "other": "Request"}


def ask_view(db: Session, x: m.Ask, p: m.Member) -> dict:
    return {"id": x.id, "kind": x.kind, "title": x.title, "detail": x.detail or "", "amount": x.amount or "", "from_day": core.iso(x.from_day), "to_day": core.iso(x.to_day), "days": x.days, "status": x.status, "note": x.note or "", "member_id": p.id, "name": p.name,
            "team": p.team or "", "decided_by": x.decided_by or "", "decided_at": core.iso(x.decided_at), "at": core.iso(x.created_at), "files": core.file_view(db, x.files_json)}


@router.get("/asks")
def asks(view: Literal["mine", "open", "done", "calendar"] = "mine", actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    q = db.query(m.Ask, m.Member).join(m.Member, m.Member.id == m.Ask.member_id).filter(m.Ask.facility_id == actor.fid)
    _, config = core.load_config(actor.facility, db)
    if view == "mine":
        q = q.filter(m.Ask.member_id == _me(actor).id)
    else:
        if not actor.head:
            raise HTTPException(403, "Ask a manager to do this")
        if not actor.boss:
            q = q.filter(m.Ask.member_id.in_([p.id for p in _mine(db, actor)]))
        if view == "calendar":  # who is away in the coming two months
            today = core.today(core.zone(config))
            rows = q.filter(m.Ask.kind.in_(DATED), m.Ask.status.in_(("approved", "pending")), m.Ask.to_day >= today, m.Ask.from_day <= today + dt.timedelta(days=60)).order_by(m.Ask.from_day).all()
            return {"asks": [ask_view(db, x, p) for x, p in rows]}
        q = q.filter(m.Ask.status == "pending" if view == "open" else m.Ask.status != "pending")
    rows = [ask_view(db, x, p) for x, p in q.order_by(m.Ask.id.desc()).limit(200).all()]
    if view == "open":
        for r in rows:  # what a manager wants to know before saying yes
            if r["kind"] in ("leave", "trip"):
                r["left"] = _leave_left(db, db.get(m.Member, r["member_id"]), config)["left"] if r["kind"] == "leave" else None
                r["also"] = [n for (n,) in db.query(m.Member.name).join(m.Ask, m.Ask.member_id == m.Member.id).filter(m.Ask.facility_id == actor.fid, m.Member.team == r["team"], m.Member.id != r["member_id"], m.Ask.kind.in_(DATED), m.Ask.status == "approved", m.Ask.from_day <= r["to_day"], m.Ask.to_day >= r["from_day"]).distinct().all()]
    return {"asks": rows, "leave": _leave_left(db, actor.member, config) if actor.member else None}


@router.post("/asks", status_code=201)
def add_ask(payload: AskIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    p, (_, config), days = _me(actor), core.load_config(actor.facility, db), None
    first, last, today = payload.from_day, payload.to_day or payload.from_day, core.today(core.zone(config))
    if payload.kind in DATED:
        if payload.kind == "sick":
            first, last = first or today, last or first or today
        if not first:
            raise HTTPException(422, "Choose the first day")
        if last < first:
            raise HTTPException(422, "The last day is before the first")
        if (last - first).days > 366 or first < today - dt.timedelta(days=60):
            raise HTTPException(422, "Check the dates")
        db.query(m.Member.id).filter(m.Member.id == p.id).with_for_update().first()  # two phones, one request
        if db.query(m.Ask.id).filter(m.Ask.member_id == p.id, m.Ask.kind == payload.kind, m.Ask.status.in_(("pending", "approved")), m.Ask.from_day <= last, m.Ask.to_day >= first).first():
            raise HTTPException(409, "You already asked for some of these days")
        book = people.Book(db, actor.facility, config, first, last, [p])
        days = sum(book.hours(p, first + dt.timedelta(days=i)) is not None for i in range((last - first).days + 1))
        if payload.kind == "leave" and not days:
            raise HTTPException(409, "You do not work on these days, so you need no leave")
    elif not payload.title.strip():
        raise HTTPException(422, "Say what you need")
    x = core.add(db, m.Ask(facility_id=actor.fid, member_id=p.id, kind=payload.kind, title=payload.title.strip() or ASK_NAMES[payload.kind], detail=payload.detail.strip(), amount=payload.amount.strip(), from_day=first if payload.kind in DATED else None,
                           to_day=last if payload.kind in DATED else None, days=days, files_json=core.keep_files(db, actor.fid, payload.files)))
    out, keys = ask_view(db, x, p), people.heads(db, actor.facility, p)
    db.commit()
    core.touch(actor.fid, only=keys + _bosses(db, actor) + [actor.key])
    background.add_task(core.send_alerts, actor.fid, keys, f"{p.name}: {ASK_NAMES[payload.kind]}", " to ".join(dict.fromkeys(str(d) for d in (first, last))) if days is not None else out["title"], "asks=1", f"ask{out['id']}")
    return out


@router.post("/asks/{ask_id}/decide")
def decide(ask_id: int, payload: DecideIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    x = core.get_row(db, m.Ask, actor.fid, ask_id, lock=True)
    p = db.get(m.Member, x.member_id)
    own = bool(actor.member and actor.member.id == p.id)
    if payload.status == "cancelled":
        _, config = core.load_config(actor.facility, db)
        if not own or x.status not in ("pending", "approved") or (x.status == "approved" and (x.kind not in DATED or x.to_day < core.today(core.zone(config)))):
            raise HTTPException(409, "This can't be taken back now")
    else:
        if own and actor.head:
            raise HTTPException(403, "Someone else must decide about your own request")
        if not actor.leads(p):
            raise HTTPException(403, "Ask a manager to do this")
        if x.status != "pending":
            raise HTTPException(409, f"{x.decided_by or 'Someone'} already answered this")
        if payload.status == "declined" and not payload.note.strip():
            raise HTTPException(422, "Say why, so they understand")
    x.status, x.note, x.decided_by, x.decided_at = payload.status, payload.note.strip() or x.note or "", actor.name, core.now()
    out, keys = ask_view(db, x, p), people.heads(db, actor.facility, p) if own else [f"m{p.id}"]
    db.commit()
    people.forget(actor.fid)
    core.touch(actor.fid, only=keys + _bosses(db, actor) + people.heads(db, actor.facility, p) + [actor.key])
    word = {"approved": "Yes", "declined": "No", "cancelled": "Taken back"}[payload.status]
    background.add_task(core.send_alerts, actor.fid, keys, f"{word}: {out['title']}" if not own else f"{p.name} took back: {out['title']}", payload.note.strip(), "asks=1", f"ask{out['id']}")
    return out


# ---------- Reports to the manager ----------

class ReportIn(BaseModel):
    kind: Literal["daily", "weekly", "special"] = "daily"
    title: str = Field("", max_length=200)
    done: str = Field("", max_length=6000)
    problems: str = Field("", max_length=4000)
    plan: str = Field("", max_length=4000)
    files: List[str] = Refs


def report_view(db: Session, r: m.StaffReport, p: m.Member) -> dict:
    return {"id": r.id, "kind": r.kind, "day": r.day.isoformat(), "title": r.title or "", "done": r.done or "", "problems": r.problems or "", "plan": r.plan or "", "facts": json.loads(r.facts_json or "{}"), "status": r.status, "reply": r.reply or "", "seen_by": r.seen_by or "",
            "seen_at": core.iso(r.seen_at), "member_id": p.id, "name": p.name, "team": p.team or "", "title_job": p.title or "", "at": core.iso(r.created_at), "files": core.file_view(db, r.files_json)}


def _report_facts(db: Session, actor: Actor, config: dict, p: m.Member, kind: str, day: dt.date) -> dict:
    """What the app already knows about their day or week, so they need not type it."""
    first = day - dt.timedelta(days=6) if kind == "weekly" else day
    book = people.Book(db, actor.facility, config, first, day, [p])
    a, b = core.day_bounds(first, book.tz)[0], core.day_bounds(day, book.tz)[1]
    done = db.query(m.Job).filter(m.Job.facility_id == actor.fid, m.Job.assignee_id == p.id, m.Job.status == "done", m.Job.done_at >= a, m.Job.done_at < b).order_by(m.Job.done_at).limit(40).all()
    days, lists = _days(book, p), db.query(m.ChecklistRun.id).filter(m.ChecklistRun.facility_id == actor.fid, m.ChecklistRun.done_by == p.name, m.ChecklistRun.done_at >= a, m.ChecklistRun.done_at < b).count()
    return {"in_at": days[-1]["in_at"], "out_at": days[-1]["out_at"], "worked": sum(d["worked"] for d in days), "jobs": [{"number": j.number, "title": j.title} for j in done], "lists": lists,
            "open": db.query(m.Job.id).filter(m.Job.facility_id == actor.fid, m.Job.assignee_id == p.id, m.Job.status.in_(core.OPEN)).count()}


@router.get("/reports/draft")
def draft(kind: Literal["daily", "weekly", "special"] = "daily", actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    _, config = core.load_config(actor.facility, db)
    return _report_facts(db, actor, config, _me(actor), kind, core.today(core.zone(config)))


@router.get("/reports")
def reports(day: Optional[dt.date] = None, member_id: int = 0, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    _, config = core.load_config(actor.facility, db)
    today = core.today(core.zone(config))
    q = db.query(m.StaffReport, m.Member).join(m.Member, m.Member.id == m.StaffReport.member_id).filter(m.StaffReport.facility_id == actor.fid)
    out = {"today": today.isoformat(), "plan": people.report_plan(actor.member, config) if actor.member else "off", "missing": []}
    if not actor.head or member_id == (actor.member.id if actor.member else -1):
        out["reports"] = [report_view(db, r, p) for r, p in q.filter(m.StaffReport.member_id == _me(actor).id).order_by(m.StaffReport.id.desc()).limit(60).all()]
        return out
    if not actor.boss:
        q = q.filter(m.StaffReport.member_id.in_([p.id for p in _mine(db, actor)]))
    if member_id:
        q = q.filter(m.StaffReport.member_id == member_id)
    elif day:
        q = q.filter(m.StaffReport.day == day)
        book = people.Book(db, actor.facility, config, day, day, _mine(db, actor))
        have = {r.member_id for r, _ in q.all() if r.kind != "special"}
        out["missing"] = [{"id": p.id, "name": p.name, "team": p.team or ""} for p in book.people if p.id not in have and people.report_due(p, config, day) and book.day(p, day)["state"] in people.CAME]
    out["reports"] = [report_view(db, r, p) for r, p in q.order_by(m.StaffReport.id.desc()).limit(300).all()]
    return out


def _fill_report(db: Session, actor: Actor, r: m.StaffReport, payload: ReportIn, config: dict):
    if not (payload.done.strip() or payload.problems.strip()):
        raise HTTPException(422, "Write what you did, or what went wrong")
    if payload.kind == "special" and not payload.title.strip():
        raise HTTPException(422, "Give the report a title")
    r.title, r.done, r.problems, r.plan, r.kind = payload.title.strip(), payload.done.strip(), payload.problems.strip(), payload.plan.strip(), payload.kind
    r.files_json, r.facts_json, r.status = core.keep_files(db, actor.fid, payload.files), json.dumps(_report_facts(db, actor, config, _me(actor), payload.kind, r.day)), "sent"


@router.post("/reports", status_code=201)
def send_report(payload: ReportIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    p, (_, config) = _me(actor), core.load_config(actor.facility, db)
    day = core.today(core.zone(config))
    db.query(m.Member.id).filter(m.Member.id == p.id).with_for_update().first()
    if payload.kind != "special" and db.query(m.StaffReport.id).filter(m.StaffReport.member_id == p.id, m.StaffReport.day == day, m.StaffReport.kind == payload.kind).first():
        raise HTTPException(409, "You already sent this report today. Open it to change it.")
    r = m.StaffReport(facility_id=actor.fid, member_id=p.id, day=day)
    _fill_report(db, actor, r, payload, config)
    core.add(db, r)
    out, keys = report_view(db, r, p), people.heads(db, actor.facility, p)
    db.commit()
    core.touch(actor.fid, only=keys + _bosses(db, actor) + [actor.key])
    background.add_task(core.send_alerts, actor.fid, keys, f"Report from {p.name}", (payload.title or payload.done or payload.problems).strip()[:200], "reports=1", f"r{out['id']}")
    return out


@router.put("/reports/{report_id}")
def change_report(report_id: int, payload: ReportIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    r, p = core.get_row(db, m.StaffReport, actor.fid, report_id, lock=True), _me(actor)
    if r.member_id != p.id:
        raise HTTPException(404, "Not found")
    if r.status == "seen":
        raise HTTPException(409, f"{r.seen_by} has read this report. Send a new one if something changed.")
    again = r.status == "returned"
    _fill_report(db, actor, r, payload, core.load_config(actor.facility, db)[1])
    out, keys = report_view(db, r, p), people.heads(db, actor.facility, p)
    db.commit()
    core.touch(actor.fid, only=keys + _bosses(db, actor) + [actor.key])
    if again:
        background.add_task(core.send_alerts, actor.fid, keys, f"{p.name} sent the report again", "", "reports=1", f"r{out['id']}")
    return out


class SeenIn(BaseModel):
    status: Literal["seen", "returned"]
    reply: str = Field("", max_length=2000)


@router.post("/reports/{report_id}/seen")
def saw_report(report_id: int, payload: SeenIn, background: BackgroundTasks, actor: Actor = Depends(get_head), db: Session = Depends(get_db)):
    r = core.get_row(db, m.StaffReport, actor.fid, report_id, lock=True)
    p = db.get(m.Member, r.member_id)
    if actor.member and p.id == actor.member.id:
        raise HTTPException(403, "Someone else reads your report")
    if not actor.leads(p):
        raise HTTPException(403, "They are not in your team")
    if payload.status == "returned" and not payload.reply.strip():
        raise HTTPException(422, "Say what is missing")
    r.status, r.reply, r.seen_by, r.seen_at = payload.status, payload.reply.strip() or r.reply or "", actor.name, core.now()
    out = report_view(db, r, p)
    db.commit()
    core.touch(actor.fid, only=_bosses(db, actor) + people.heads(db, actor.facility, p) + [actor.key, f"m{p.id}"])
    if payload.reply.strip():
        background.add_task(core.send_alerts, actor.fid, [f"m{p.id}"], f"{actor.name} answered your report", payload.reply.strip()[:200], "reports=1", f"r{out['id']}")
    return out


# ---------- The registry: letters and files ----------

SERIES = {"in": "IN", "out": "OUT", "file": "FILE"}


class RecordIn(BaseModel):
    way: Literal["in", "out", "file"]
    kind: str = Field("", max_length=40)
    subject: str = Field(..., min_length=1, max_length=300)
    detail: str = Field("", max_length=4000)
    party: str = Field("", max_length=200)
    contact: str = Field("", max_length=160)
    their_ref: str = Field("", max_length=80)
    on_day: Optional[dt.date] = None
    kept_at: str = Field("", max_length=160)
    secret: bool = False
    due_on: Optional[dt.date] = None
    to: str = Field("", max_length=70)  # m4, o1 or team:Finance
    message: str = Field("", max_length=2000)
    files: List[str] = Refs


class MoveIn(BaseModel):
    step: Literal["send", "got", "note", "done", "filed", "open"]
    to: str = Field("", max_length=70)
    text: str = Field("", max_length=4000)
    due_on: Optional[dt.date] = None
    kept_at: Optional[str] = Field(None, max_length=160)
    files: List[str] = Refs


def _clerk(actor: Actor) -> bool:
    return actor.boss or bool(actor.member and actor.member.registry)


def _may_see(actor: Actor):
    """Registry staff and managers see the register. Everyone else sees what was sent to them. A secret one opens only for managers, who has it, and who wrote it in."""
    sent = m.Record.id.in_(_sent_to(actor))
    if actor.boss:
        return True
    mine = or_(m.Record.with_key == actor.key, m.Record.by_key == actor.key)
    return or_(mine, and_(m.Record.secret.is_(False), True if _clerk(actor) else or_(sent, and_(m.Record.with_team == actor.team, m.Record.with_key == "") if actor.team else sent)))


def _sent_to(actor: Actor):
    from sqlalchemy import select
    return select(m.RecordMove.record_id).where(m.RecordMove.facility_id == actor.fid, m.RecordMove.to_key == actor.key)


def record_row(r: m.Record, actor: Actor, today: dt.date) -> dict:
    return {"id": r.id, "number": r.number, "way": r.way, "kind": r.kind or "", "subject": r.subject, "party": r.party or "", "secret": r.secret, "due_on": core.iso(r.due_on), "late": bool(r.status == "open" and r.due_on and r.due_on < today), "status": r.status,
            "with": r.with_name or "", "with_team": r.with_team or "", "mine": _holds(actor, r), "got_at": core.iso(r.got_at), "at": core.iso(r.created_at), "on_day": core.iso(r.on_day), "kept_at": r.kept_at or ""}


def _holds(actor: Actor, r: m.Record) -> bool:
    return r.with_key == actor.key or bool(not r.with_key and r.with_team and r.with_team == actor.team and actor.member)


def _record(db: Session, actor: Actor, record_id: int, lock: bool = False) -> m.Record:
    q = db.query(m.Record).filter(m.Record.id == record_id, m.Record.facility_id == actor.fid, _may_see(actor))
    r = (q.with_for_update() if lock else q).first()
    if not r:
        raise HTTPException(404, "Not found")
    return r


def record_full(db: Session, actor: Actor, r: m.Record) -> dict:
    moves = db.query(m.RecordMove).filter(m.RecordMove.record_id == r.id).order_by(m.RecordMove.id).all()
    return {**record_row(r, actor, core.today(_tz(actor, db))), "detail": r.detail or "", "contact": r.contact or "", "their_ref": r.their_ref or "", "by": r.by_name or "", "code": r.code if _clerk(actor) else "", "files": core.file_view(db, r.files_json), "closed_at": core.iso(r.closed_at),
            "can_move": _clerk(actor) or _holds(actor, r), "moves": [{"at": core.iso(x.at), "who": x.who or "", "kind": x.kind, "to": x.to_name or "", "text": x.text or "", "files": core.file_view(db, x.files_json)} for x in moves]}


def _person_or_team(db: Session, actor: Actor, to: str):
    """-> (key, name, team, who to tell)"""
    if to.startswith("team:"):
        team = to[5:]
        return "", "", team, core.team_keys(db, actor.facility, team, managers=False)
    if re.match(r"^m\d+$", to):
        p = core.get_row(db, m.Member, actor.fid, int(to[1:]))
        if p.active and p.role != "tenant":
            return to, p.name, p.team or "", [to]
    if re.match(r"^o\d+$", to) and any(u.id == int(to[1:]) for u in actor.facility.organization.users):
        return to, actor.facility.organization.name, "Management", [to]
    raise HTTPException(422, "Choose who gets it")


@router.get("/records")
def records(view: Literal["mine", "in", "out", "file", "late", "done"] = "mine", q: str = "", before: int = 0, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    today = core.today(_tz(actor, db))
    rows = db.query(m.Record).filter(m.Record.facility_id == actor.fid, _may_see(actor))
    if q.strip():
        like = _like(q)
        rows = rows.filter(or_(*[c.ilike(like, escape="\\") for c in (m.Record.number, m.Record.subject, m.Record.party, m.Record.their_ref, m.Record.detail, m.Record.kept_at, m.Record.with_name, m.Record.with_team)]))
    elif view == "mine":
        rows = rows.filter(m.Record.status == "open", or_(m.Record.with_key == actor.key, and_(m.Record.with_key == "", m.Record.with_team == actor.team, m.Record.with_team != "")))
    elif view == "late":
        rows = rows.filter(m.Record.status == "open", m.Record.due_on < today)
    elif view == "done":
        rows = rows.filter(m.Record.status != "open")
    else:
        rows = rows.filter(m.Record.way == view, m.Record.status == "open")
    if before:
        rows = rows.filter(m.Record.id < before)
    return {"clerk": _clerk(actor), "records": [record_row(r, actor, today) for r in rows.order_by(m.Record.id.desc()).limit(100).all()]}


@router.post("/records", status_code=201)
def add_record(payload: RecordIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    if not _clerk(actor):
        raise HTTPException(403, "The registry does this. Ask a manager if you should be able to.")
    row, tz = core.ensure_config(actor.facility, db, lock=True), _tz(actor, db)  # locked: every number is used once
    series = f"{SERIES[payload.way]}/{core.today(tz).year}"
    counters = json.loads(row.counters or "{}")
    counters[series] = counters.get(series, 0) + 1
    row.counters = json.dumps(counters)
    data = payload.model_dump(exclude={"to", "message", "files"})
    r = core.add(db, m.Record(facility_id=actor.fid, number=f"{series}/{counters[series]:04d}", code=core.new_code(), by_name=actor.name, by_key=actor.key, files_json=core.keep_files(db, actor.fid, payload.files), **data))
    db.add(m.RecordMove(facility_id=actor.fid, record_id=r.id, who=actor.name, kind="new", text={"in": "Received", "out": "Sent out", "file": "File opened"}[payload.way]))
    tell = []
    if payload.to:
        tell = _send(db, actor, r, payload.to, payload.message)
    elif payload.way == "out":  # already gone: nothing left to do but keep the copy
        r.status, r.closed_at = "done", core.now()
    db.flush()
    out = record_full(db, actor, r)
    db.commit()
    core.touch(actor.fid)
    background.add_task(core.send_alerts, actor.fid, [k for k in tell if k != actor.key], f"For you: {out['number']}", "Confidential" if out["secret"] else out["subject"], f"record={out['id']}", f"rec{out['id']}")
    return out


def _send(db: Session, actor: Actor, r: m.Record, to: str, text: str, files=None) -> list:
    key, name, team, tell = _person_or_team(db, actor, to)
    r.with_key, r.with_name, r.with_team, r.got_at = key, name, team, core.now() if key == actor.key else None
    db.add(m.RecordMove(facility_id=actor.fid, record_id=r.id, who=actor.name, kind="sent", to_key=key, to_name=name or team, text=text.strip(), files_json=core.keep_files(db, actor.fid, files)))
    return tell


@router.get("/records/{record_id}")
def see_record(record_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    return record_full(db, actor, _record(db, actor, record_id))


@router.post("/records/{record_id}/move")
def move_record(record_id: int, payload: MoveIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    r = _record(db, actor, record_id, lock=True)
    if not (_clerk(actor) or _holds(actor, r)):
        raise HTTPException(403, "Only the person who has it can do that")
    step, text, tell = payload.step, payload.text.strip(), []
    if r.status != "open" and step not in ("open", "note"):
        raise HTTPException(409, "This is closed. Open it again first.")
    if payload.due_on:
        r.due_on = payload.due_on
    if payload.kept_at is not None:
        r.kept_at = payload.kept_at.strip()
    if step == "send":
        tell = _send(db, actor, r, payload.to, text, payload.files)
    else:
        if step == "note" and not text and not payload.files:
            raise HTTPException(422, "Write something first")
        if step == "got":
            if r.got_at:
                raise HTTPException(409, "Someone already has it")
            if not r.with_key:  # sent to a team: the person who takes it now has it
                r.with_key, r.with_name = actor.key, actor.name
            r.got_at = core.now()
        if step in ("done", "filed"):
            r.status, r.closed_at = step, core.now()
        if step == "open":
            r.status, r.closed_at = "open", None
        tell = [r.by_key] if step in ("done", "filed") else [r.with_key] if step == "note" else []
        db.add(m.RecordMove(facility_id=actor.fid, record_id=r.id, who=actor.name, kind=step, text=text, files_json=core.keep_files(db, actor.fid, payload.files), to_key=actor.key if step == "got" else ""))
    db.flush()
    out, code = record_full(db, actor, r), r.code
    db.commit()
    core.touch(actor.fid, guest=True)
    title = {"send": f"For you: {out['number']}", "note": f"Note on {out['number']}"}.get(step, f"{out['number']} is finished")
    background.add_task(core.send_alerts, actor.fid, [k for k in tell if k and k != actor.key], title, "Confidential" if out["secret"] else out["subject"], f"record={out['id']}", f"rec{out['id']}")
    if step in ("done", "filed"):
        background.add_task(core.send_alerts, actor.fid, [f"c{code}"], actor.facility.name, f"{out['number']} has been dealt with", f"r={code}", f"l{out['id']}")
    return out


# ---------- Chat ----------

class SayIn(BaseModel):
    channel: str = Field(..., max_length=70)
    text: str = Field("", max_length=4000)
    file: Optional[str] = Ref
    seconds: Optional[int] = Field(None, ge=0, le=3600)
    reply_to: Optional[int] = None
    poster: Optional[str] = Ref
    named: List[str] = Field([], max_length=50)
    quiet: bool = False  # one of several pictures: only the last one alerts people
    count: int = Field(1, ge=1, le=20)


class GroupIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    people: List[str] = Field(..., min_length=1, max_length=500)


def _keys(db: Session, actor: Actor) -> dict:
    """Everyone who can chat here: key -> (name, team, title, phone)."""
    rows = db.query(m.Member.id, m.Member.name, m.Member.team, m.Member.title, m.Member.role, m.Member.phone, m.Member.on_duty).filter(m.Member.facility_id == actor.fid, m.Member.active.is_(True), m.Member.role != "tenant").all()
    out = {f"m{p.id}": {"name": p.name, "team": p.team or "", "title": p.title or {"manager": "Manager", "lead": "Team leader"}.get(p.role, ""), "phone": p.phone or "", "here": p.on_duty} for p in rows}
    for u in actor.facility.organization.users:
        out[f"o{u.id}"] = {"name": actor.facility.organization.name, "team": "Management", "title": "Owner", "phone": "", "here": False}
    return out


def _room(db: Session, actor: Actor, channel: str, who: dict) -> dict:
    """Checks this person belongs in the chat. -> name, kind and who is in it."""
    if channel == "all":
        return {"kind": "all", "name": "Everyone", "in": list(who)}
    if channel.startswith("team:") and (actor.boss or channel == f"team:{actor.team}"):
        team = channel[5:]
        return {"kind": "team", "name": team, "in": [k for k, p in who.items() if p["team"] == team]}
    if channel.startswith("g:") and channel[2:].isdigit():
        g = db.query(m.ChatGroup).filter(m.ChatGroup.id == int(channel[2:]), m.ChatGroup.facility_id == actor.fid, m.ChatGroup.active.is_(True)).first()
        if g and actor.key in json.loads(g.people_json):
            return {"kind": "group", "name": g.name, "in": [k for k in json.loads(g.people_json) if k in who], "own": g.by_key == actor.key or actor.boss}
    if channel.startswith("dm:"):
        pair = channel[3:].split("~")
        if len(pair) == 2 and actor.key in pair and pair == sorted(pair) and pair[0] != pair[1]:
            other = pair[1] if pair[0] == actor.key else pair[0]
            if other in who or db.query(m.ChatMessage.id).filter(m.ChatMessage.facility_id == actor.fid, m.ChatMessage.channel == channel).first():
                return {"kind": "dm", "name": who.get(other, {"name": "Someone who left"})["name"], "in": [k for k in pair if k in who], "other": other}
    raise HTTPException(403, "That chat is for other people")


def _last(x: m.ChatMessage) -> str:
    return "Message removed" if x.gone else x.text or {"voice": "Voice note", "file": "Document", "video": "Video"}.get(x.kind, "Picture")


@router.get("/chats")
def chats(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """The list of chats: newest first, with what is unread."""
    _, config = core.load_config(actor.facility, db)
    who = _keys(db, actor)
    rooms = {"all": {"kind": "all", "name": "Everyone"}}
    for t in config["teams"] if actor.boss else [actor.team] if actor.team else []:
        rooms[f"team:{t}"] = {"kind": "team", "name": t}
    for g in db.query(m.ChatGroup).filter(m.ChatGroup.facility_id == actor.fid, m.ChatGroup.active.is_(True)).all():
        if actor.key in json.loads(g.people_json):
            rooms[f"g:{g.id}"] = {"kind": "group", "name": g.name}
    for (c,) in db.query(m.ChatMessage.channel).filter(m.ChatMessage.facility_id == actor.fid, or_(m.ChatMessage.channel.like(f"dm:{actor.key}~%"), m.ChatMessage.channel.like(f"dm:%~{actor.key}"))).distinct().all():
        other = next(k for k in c[3:].split("~") if k != actor.key)
        rooms[c] = {"kind": "dm", "name": who.get(other, {"name": "Someone who left"})["name"], "here": who.get(other, {}).get("here", False)}
    here = (m.ChatMessage.facility_id == actor.fid, m.ChatMessage.channel.in_(list(rooms)))
    newest = db.query(func.max(m.ChatMessage.id)).filter(*here).group_by(m.ChatMessage.channel)
    for x in db.query(m.ChatMessage).filter(m.ChatMessage.id.in_(newest.scalar_subquery())).all():
        rooms[x.channel].update(last=_last(x)[:140], who="" if x.who_key == actor.key else x.who, mine=x.who_key == actor.key, at=core.iso(x.at))
    for c, n in _unread(db, actor).items():
        if c in rooms:
            rooms[c]["unread"] = n
    for c in {c for (c,) in _new(db, actor, db.query(m.ChatMessage.channel)).filter(m.ChatMessage.named.like(f'%"{actor.key}":%')).distinct()} & set(rooms):
        rooms[c]["named"] = True
    out = [{"channel": c, "unread": 0, "last": "", "at": None, **r} for c, r in rooms.items()]
    return {"chats": sorted(out, key=lambda r: r["at"] or "", reverse=True)}


@router.get("/folk")
def folk(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """Everyone who can be written to. Fetched once, not with every message."""
    return [{"key": k, **p} for k, p in sorted(_keys(db, actor).items(), key=lambda x: x[1]["name"].lower()) if k != actor.key]


def _new(db: Session, actor: Actor, q):
    """What this person has not opened yet."""
    since = actor.member.created_at if actor.member else actor.facility.created_at
    seen = m.ChatSeen
    return q.outerjoin(seen, and_(seen.facility_id == m.ChatMessage.facility_id, seen.channel == m.ChatMessage.channel, seen.who_key == actor.key)).filter(
        m.ChatMessage.facility_id == actor.fid, m.ChatMessage.who_key != actor.key, m.ChatMessage.at >= since, m.ChatMessage.id > func.coalesce(seen.last_id, 0))


def _unread(db: Session, actor: Actor) -> dict:
    rows = _new(db, actor, db.query(m.ChatMessage.channel, func.count(m.ChatMessage.id))).group_by(m.ChatMessage.channel).all()
    groups = {f"g:{g.id}" for g in db.query(m.ChatGroup).filter(m.ChatGroup.facility_id == actor.fid, m.ChatGroup.active.is_(True)).all() if actor.key in json.loads(g.people_json)}
    ok = lambda c: c == "all" or (c.startswith("team:") and (c == f"team:{actor.team}")) or c in groups or (c.startswith("dm:") and actor.key in c[3:].split("~"))
    return {c: n for c, n in rows if ok(c)}


@router.get("/chat")
def chat(channel: str = "all", before: int = 0, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    who = _keys(db, actor)
    room = _room(db, actor, channel, who)
    q = db.query(m.ChatMessage).filter(m.ChatMessage.facility_id == actor.fid, m.ChatMessage.channel == channel)
    rows = (q.filter(m.ChatMessage.id < before) if before else q).order_by(m.ChatMessage.id.desc()).limit(80).all()[::-1]
    ids = [x.reply_to for x in rows if x.reply_to]
    quoted = {x.id: x for x in db.query(m.ChatMessage).filter(m.ChatMessage.id.in_(ids)).all()} if ids else {}
    files = {f.id: f for f in db.query(m.OpsFile.id, m.OpsFile.name, m.OpsFile.mime).filter(m.OpsFile.id.in_([x.photo_id for x in rows if x.photo_id])).all()}
    names = lambda x: json.loads(x.named) if x.named and not x.gone else {}
    others = [k for k in room["in"] if k != actor.key]
    if rows and not before and _saw(db, actor, channel, rows[-1].id):
        core.touch(actor.fid, only=list({x.who_key for x in rows[-20:]} | {actor.key}))  # their ticks turn blue
    count, others = len(others), others[:300]  # who has read it is shown up to this many
    seen = dict(db.query(m.ChatSeen.who_key, m.ChatSeen.last_id).filter(m.ChatSeen.facility_id == actor.fid, m.ChatSeen.channel == channel, m.ChatSeen.who_key.in_(others)).all()) if others else {}
    return {"channel": channel, "name": room["name"], "kind": room["kind"], "own": room.get("own", False), "count": count, "in": [{"key": k, **who[k], "seen": seen.get(k, 0)} for k in others], "more": len(rows) == 80,
            "messages": [{"id": x.id, "who": x.who, "mine": x.who_key == actor.key, "text": "" if x.gone else x.text or "", "at": core.iso(x.at), "kind": x.kind or "", "seconds": x.seconds, "gone": bool(x.gone), "poster": core.photo_ref(x.poster_id) if x.poster_id and not x.gone else None,
                          "named": list(names(x).values()), "me": actor.key in names(x),
                          "file": {"ref": core.photo_ref(x.photo_id), "name": files[x.photo_id].name or "", "mime": files[x.photo_id].mime} if x.photo_id in files and not x.gone else None,
                          "quote": {"who": quoted[x.reply_to].who, "text": _last(quoted[x.reply_to])[:140]} if x.reply_to in quoted else None} for x in rows]}


def _saw(db: Session, actor: Actor, channel: str, last_id: int) -> bool:
    q = db.query(m.ChatSeen).filter(m.ChatSeen.facility_id == actor.fid, m.ChatSeen.channel == channel, m.ChatSeen.who_key == actor.key)
    changed = q.filter(m.ChatSeen.last_id < last_id).update({"last_id": last_id}, synchronize_session=False)
    if not changed and not q.first():
        db.add(m.ChatSeen(facility_id=actor.fid, channel=channel, who_key=actor.key, last_id=last_id))
        changed = 1
    try:
        db.commit()
    except IntegrityError:  # their other phone said so first
        db.rollback()
        return False
    return bool(changed)


@router.post("/chat", status_code=201)
@limiter.limit("1500/minute")
def say(request: Request, payload: SayIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    who = _keys(db, actor)
    room = _room(db, actor, payload.channel, who)
    file_id, kind, text = core.photo_from_ref(db, actor.fid, payload.file), None, payload.text.strip()
    if file_id:
        row = db.query(m.OpsFile.mime).filter(m.OpsFile.id == file_id).first()
        kind = "voice" if row.mime.startswith("audio/") else None if row.mime.startswith("image/") else "video" if row.mime.startswith("video/") else "file"
        db.query(m.OpsFile).filter(m.OpsFile.id == file_id).update({"kept": True}, synchronize_session=False)
    if not text and not file_id:
        raise HTTPException(422, "Write something first")
    poster = core.photo_from_ref(db, actor.fid, payload.poster) if kind == "video" else None
    if poster:
        db.query(m.OpsFile).filter(m.OpsFile.id == poster).update({"kept": True}, synchronize_session=False)
    inside = set(room["in"]) - {actor.key}
    named = {k: who[k]["name"] for k in payload.named if k in inside and f"@{who[k]['name']}" in text}
    if payload.reply_to and not db.query(m.ChatMessage.id).filter(m.ChatMessage.id == payload.reply_to, m.ChatMessage.facility_id == actor.fid, m.ChatMessage.channel == payload.channel).first():
        raise HTTPException(404, "Not found")
    x = core.add(db, m.ChatMessage(facility_id=actor.fid, channel=payload.channel, who_key=actor.key, who=actor.name, text=text, photo_id=file_id, kind=kind, seconds=payload.seconds, reply_to=payload.reply_to, poster_id=poster, named=json.dumps(named, ensure_ascii=False) if named else None))
    mid, keys = x.id, room["in"]
    if room["kind"] in ("all", "team"):  # nobody's evening is disturbed by the big rooms
        on = {f"m{i}" for (i,) in db.query(m.Member.id).filter(m.Member.facility_id == actor.fid, m.Member.on_duty.is_(True)).all()}
        keys = [k for k in keys if k in on]
    body = text[:200] or (f"{payload.count} pictures" if payload.count > 1 else _last(x))
    db.commit()
    _saw(db, actor, payload.channel, mid)
    core.touch(actor.fid, only=room["in"] + [actor.key])
    if named:  # called by name: told even when off duty
        background.add_task(core.send_alerts, actor.fid, list(named), f"{actor.name} named you" + ("" if room["kind"] == "dm" else f", {room['name']}"), body, f"chat={payload.channel}", "chat" + payload.channel)
    if not payload.quiet:
        background.add_task(core.send_alerts, actor.fid, [k for k in keys if k != actor.key and k not in named], actor.name if room["kind"] == "dm" else f"{actor.name}, {room['name']}", body, f"chat={payload.channel}", "chat" + payload.channel)
    return {"id": mid}


@router.delete("/chat/{message_id}", status_code=204)
def unsay(message_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    x = core.get_row(db, m.ChatMessage, actor.fid, message_id)
    if x.who_key != actor.key:
        raise HTTPException(403, "You can only remove your own messages")
    x.gone, x.text = True, ""
    old, x.photo_id, x.poster_id, x.named = [i for i in (x.photo_id, x.poster_id) if i], None, None, None
    if old:
        db.flush()
        db.query(m.OpsFile).filter(m.OpsFile.id.in_(old)).delete(synchronize_session=False)
    db.commit()
    core.touch(actor.fid)


def _group_people(db: Session, actor: Actor, keys: list) -> str:
    who = _keys(db, actor)
    return json.dumps([k for k in dict.fromkeys([actor.key] + keys) if k in who])


@router.post("/groups", status_code=201)
def add_group(payload: GroupIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    g = core.add(db, m.ChatGroup(facility_id=actor.fid, name=payload.name.strip(), people_json=_group_people(db, actor, payload.people), by_key=actor.key))
    db.commit()
    core.touch(actor.fid)
    return {"channel": f"g:{g.id}"}


@router.put("/groups/{group_id}", status_code=204)
def edit_group(group_id: int, payload: GroupIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    g = core.get_row(db, m.ChatGroup, actor.fid, group_id)
    if not _room(db, actor, f"g:{g.id}", _keys(db, actor))["own"]:
        raise HTTPException(403, "Only the person who made this group can change it")
    g.name, g.people_json = payload.name.strip(), _group_people(db, actor, payload.people)
    db.commit()
    core.touch(actor.fid)


@router.post("/groups/{group_id}/leave", status_code=204)
def leave_group(group_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    g = core.get_row(db, m.ChatGroup, actor.fid, group_id, lock=True)
    rest = [k for k in json.loads(g.people_json) if k != actor.key]
    g.people_json, g.active = json.dumps(rest), bool(rest)
    db.commit()
    core.touch(actor.fid)


# ---------- Licences, certificates and contracts ----------

class PaperIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    until: Optional[dt.date] = None
    files: List[str] = Refs


def paper_view(db: Session, x: m.StaffPaper, p: m.Member) -> dict:
    return {"id": x.id, "name": x.name, "until": core.iso(x.until), "files": core.file_view(db, x.files_json), "member_id": p.id, "person": p.name}


@router.get("/papers")
def papers(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """What runs out in the next three months, contracts too. Staff see their own."""
    q = db.query(m.StaffPaper, m.Member).join(m.Member, m.Member.id == m.StaffPaper.member_id).filter(m.StaffPaper.facility_id == actor.fid, m.Member.active.is_(True))
    if not actor.boss:
        return {"papers": [paper_view(db, x, p) for x, p in q.filter(m.StaffPaper.member_id == _me(actor).id).order_by(m.StaffPaper.until).all()]}
    limit = core.today(_tz(actor, db)) + dt.timedelta(days=92)
    out = [paper_view(db, x, p) for x, p in q.filter(m.StaffPaper.until <= limit).all()]
    out += [{"id": 0, "name": "Contract", "until": core.iso(p.contract_until), "files": [], "member_id": p.id, "person": p.name} for p in people.crew(db, actor.fid) if p.contract_until and p.contract_until <= limit]
    return {"papers": sorted(out, key=lambda x: x["until"])}


@router.post("/people/{member_id}/papers", status_code=201)
def add_paper(member_id: int, payload: PaperIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    p = core.get_row(db, m.Member, actor.fid, member_id)
    x = core.add(db, m.StaffPaper(facility_id=actor.fid, member_id=p.id, name=payload.name.strip(), until=payload.until, files_json=core.keep_files(db, actor.fid, payload.files)))
    out = paper_view(db, x, p)
    db.commit()
    core.touch(actor.fid)
    return out


@router.delete("/papers/{paper_id}", status_code=204)
def drop_paper(paper_id: int, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    x = core.get_row(db, m.StaffPaper, actor.fid, paper_id)
    db.query(m.OpsFile).filter(m.OpsFile.id.in_(json.loads(x.files_json or "[]"))).delete(synchronize_session=False)
    db.delete(x)
    db.commit()
    core.touch(actor.fid)


# ---------- Equipment ----------

class AssetIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    tag: str = Field("", max_length=60)
    kind: str = Field("", max_length=60)
    place_id: Optional[int] = None
    place_text: str = Field("", max_length=160)
    holder: str = Field("", max_length=120)
    serial: str = Field("", max_length=120)
    bought_on: Optional[dt.date] = None
    cover_until: Optional[dt.date] = None
    every_days: Optional[int] = Field(None, ge=1, le=3660)
    next_on: Optional[dt.date] = None
    team: str = Field("", max_length=60)
    lend: bool = False
    note: str = Field("", max_length=1000)


class AssetSay(BaseModel):
    kind: Literal["note", "service", "broken", "fixed", "gone"]
    text: str = Field("", max_length=1000)
    cost: str = Field("", max_length=60)
    photo: Optional[str] = Ref


def asset_view(a: m.Asset, today: dt.date, places: dict) -> dict:
    return {"id": a.id, "name": a.name, "tag": a.tag or "", "kind": a.kind or "", "lend": bool(a.lend), "place_id": a.place_id, "place_text": a.place_text or "", "place": places.get(a.place_id) or a.place_text or "", "holder": a.holder or "", "serial": a.serial or "", "bought_on": core.iso(a.bought_on), "cover_until": core.iso(a.cover_until),
            "covered": bool(a.cover_until and a.cover_until >= today), "every_days": a.every_days, "next_on": core.iso(a.next_on), "due": bool(a.status != "gone" and a.next_on and a.next_on <= today), "team": a.team or "", "status": a.status, "note": a.note or ""}


def _places(db: Session, actor: Actor) -> dict:
    return dict(db.query(models.DirectoryItem.id, models.DirectoryItem.name).filter(models.DirectoryItem.facility_id == actor.fid).all())


@router.get("/assets")
def assets(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    today, places = core.today(_tz(actor, db)), _places(db, actor)
    out = track.open_loans(db, actor.fid)
    rows = [{**asset_view(a, today, places), "loan": track.loan_view(out[a.id], a) if a.id in out else None} for a in db.query(m.Asset).filter(m.Asset.facility_id == actor.fid).all()]
    return sorted(rows, key=lambda a: (a["status"] == "gone", a["status"] == "ok", not a["due"], a["next_on"] or "9", a["name"].lower()))


def _asset_full(db: Session, actor: Actor, a: m.Asset) -> dict:
    events = db.query(m.AssetEvent).filter(m.AssetEvent.asset_id == a.id).order_by(m.AssetEvent.id.desc()).limit(200).all()
    x = track.open_loans(db, actor.fid).get(a.id)
    return {**asset_view(a, core.today(_tz(actor, db)), _places(db, actor)), "loan": track.loan_view(x, a) if x else None, "events": [{"at": core.iso(e.at), "who": e.who or "", "kind": e.kind, "text": e.text or "", "cost": e.cost or ""} for e in events], "breakdowns": sum(e.kind == "broken" for e in events)}


@router.get("/assets/{asset_id}")
def see_asset(asset_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    return _asset_full(db, actor, core.get_row(db, m.Asset, actor.fid, asset_id))


def _fill_asset(db: Session, actor: Actor, a: m.Asset, payload: AssetIn):
    core.check_place(db, actor.fid, payload.place_id)
    for k, v in payload.model_dump().items():
        setattr(a, k, v.strip() if isinstance(v, str) else v)
    if a.every_days and not a.next_on:
        a.next_on = core.today(_tz(actor, db)) + dt.timedelta(days=a.every_days)


@router.post("/assets", status_code=201)
def add_asset(payload: AssetIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    a = m.Asset(facility_id=actor.fid)
    _fill_asset(db, actor, a, payload)
    core.add(db, a)
    db.add(m.AssetEvent(facility_id=actor.fid, asset_id=a.id, who=actor.name, kind="note", text="Added"))
    db.commit()
    core.touch(actor.fid)
    return _asset_full(db, actor, a)


@router.put("/assets/{asset_id}")
def edit_asset(asset_id: int, payload: AssetIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    a = core.get_row(db, m.Asset, actor.fid, asset_id)
    was = (a.place_id, a.place_text or "", a.holder or "")
    _fill_asset(db, actor, a, payload)
    if was != (a.place_id, a.place_text, a.holder):
        where = _places(db, actor).get(a.place_id) or a.place_text or "no place"
        db.add(m.AssetEvent(facility_id=actor.fid, asset_id=a.id, who=actor.name, kind="moved", text=f"Now at {where}" + (f", with {a.holder}" if a.holder else "")))
    db.commit()
    core.touch(actor.fid)
    return _asset_full(db, actor, a)


@router.post("/assets/{asset_id}/say")
def asset_say(asset_id: int, payload: AssetSay, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    a, text, told = core.get_row(db, m.Asset, actor.fid, asset_id, lock=True), payload.text.strip(), None
    today = core.today(_tz(actor, db))
    if payload.kind == "note" and not text:
        raise HTTPException(422, "Write something first")
    if payload.kind == "gone":
        actor.need_boss()
        a.status = "gone"
    if payload.kind == "service":
        a.status = "ok" if a.status != "gone" else "gone"
        a.next_on = today + dt.timedelta(days=a.every_days) if a.every_days else None
    if payload.kind == "fixed":
        a.status = "ok"
    if payload.kind == "broken" and a.status != "broken":  # a broken thing is a job, so it can't be forgotten
        a.status = "broken"
        _, config = core.load_config(actor.facility, db)
        team = a.team or ("Maintenance" if "Maintenance" in config["teams"] else config["teams"][0])
        j = core.make_job(db, actor.facility, config, kind="task", title=f"Broken: {a.name}"[:200], detail=text or "Reported from the equipment list", team=team, priority="high", source="staff", by_name=actor.name, by_key=actor.key, place_id=a.place_id,
                          place_text=_places(db, actor).get(a.place_id) or a.place_text or "", photo_id=core.photo_from_ref(db, actor.fid, payload.photo))
        text = (text + " " if text else "") + f"(job {j.number})"
        told = (core.team_keys(db, actor.facility, team, managers=j.priority == "urgent"), core.job_alert(j, f"New: job {j.number}"))
    db.add(m.AssetEvent(facility_id=actor.fid, asset_id=a.id, who=actor.name, kind="note" if payload.kind == "gone" else payload.kind, text=text or ("Taken out of use" if payload.kind == "gone" else ""), cost=payload.cost.strip()))
    db.flush()
    out = _asset_full(db, actor, a)
    db.commit()
    core.touch(actor.fid)
    if told:
        background.add_task(core.send_alerts, actor.fid, [k for k in told[0] if k != actor.key], **told[1])
    return out


# ---------- Stores ----------

class StockIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    unit: str = Field("", max_length=40)
    low: float = Field(0, ge=0, le=1e9)
    kept_at: str = Field("", max_length=160)
    qty: Optional[float] = Field(None, ge=0, le=1e9)  # only when it is first added
    active: bool = True


class StockMoveIn(BaseModel):
    change: float = Field(..., ge=-1e9, le=1e9)
    to_whom: str = Field("", max_length=160)
    note: str = Field("", max_length=300)


def stock_view(s: m.StockItem) -> dict:
    return {"id": s.id, "name": s.name, "unit": s.unit or "", "qty": s.qty, "low": s.low, "kept_at": s.kept_at or "", "active": s.active, "short": bool(s.active and s.qty <= s.low and s.low > 0)}


@router.get("/stock")
def stock(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    rows = db.query(m.StockItem).filter(m.StockItem.facility_id == actor.fid).order_by(m.StockItem.name).all()
    return sorted([stock_view(s) for s in rows if s.active or actor.boss], key=lambda s: (not s["active"], not s["short"]))


@router.get("/stock/{stock_id}/moves")
def stock_moves(stock_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    s = core.get_row(db, m.StockItem, actor.fid, stock_id)
    rows = db.query(m.StockMove).filter(m.StockMove.stock_id == s.id).order_by(m.StockMove.id.desc()).limit(100).all()
    return {**stock_view(s), "moves": [{"at": core.iso(x.at), "who": x.who or "", "change": x.change, "left": x.left, "to_whom": x.to_whom or "", "note": x.note or ""} for x in rows]}


@router.post("/stock", status_code=201)
def add_stock(payload: StockIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    s = core.add(db, m.StockItem(facility_id=actor.fid, **payload.model_dump(exclude={"qty"}), qty=payload.qty or 0))
    if payload.qty:
        db.add(m.StockMove(facility_id=actor.fid, stock_id=s.id, who=actor.name, change=payload.qty, left=payload.qty, note="First count"))
    db.commit()
    core.touch(actor.fid)
    return stock_view(s)


@router.put("/stock/{stock_id}")
def edit_stock(stock_id: int, payload: StockIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    s = core.get_row(db, m.StockItem, actor.fid, stock_id)
    for k, v in payload.model_dump(exclude={"qty"}).items():
        setattr(s, k, v)
    db.commit()
    core.touch(actor.fid)
    return stock_view(s)


@router.post("/stock/{stock_id}/move")
def move_stock(stock_id: int, payload: StockMoveIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    s = core.get_row(db, m.StockItem, actor.fid, stock_id, lock=True)
    left = round(s.qty + payload.change, 3)
    if not payload.change:
        raise HTTPException(422, "How many?")
    if left < 0:
        raise HTTPException(409, f"There are only {s.qty:g} left")
    ran_low = s.low > 0 and s.qty > s.low >= left
    s.qty = left
    db.add(m.StockMove(facility_id=actor.fid, stock_id=s.id, who=actor.name, change=payload.change, left=left, to_whom=payload.to_whom.strip(), note=payload.note.strip()))
    out, keys = stock_view(s), _bosses(db, actor) if ran_low else []
    db.commit()
    core.touch(actor.fid)
    if ran_low:
        background.add_task(core.send_alerts, actor.fid, keys, f"Running low: {out['name']}", f"{left:g} {out['unit']} left".strip(), "stock=1", f"st{out['id']}")
    return out


# ---------- The whole institution on one page ----------

@router.get("/office")
def office(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """My own day, and for managers everyone's."""
    _, config = core.load_config(actor.facility, db)
    tz = core.zone(config)
    today = core.today(tz)
    count = lambda model, *f: db.query(func.count(model.id)).filter(model.facility_id == actor.fid, *f).scalar()
    unread = _unread(db, actor)
    out = {"today": today.isoformat(), "unread": sum(unread.values()), "place": config["office"]["place"] if actor.facility.lat is not None else "off",
           "letters": count(m.Record, m.Record.status == "open", or_(m.Record.with_key == actor.key, and_(m.Record.with_key == "", m.Record.with_team == actor.team, m.Record.with_team != ""))) if actor.member or actor.boss else 0}
    if actor.member:
        p = actor.member
        book = people.Book(db, actor.facility, config, today, today, [p])
        d = book.day(p, today)
        if p.on_duty and not d["here"]:  # a night shift that began yesterday
            row = people.open_row(db, p.id)
            if row:
                d = people.Book(db, actor.facility, config, row.day, row.day, [p]).day(p, row.day)
        sent = db.query(m.StaffReport).filter(m.StaffReport.member_id == p.id, m.StaffReport.day == today, m.StaffReport.kind != "special").first()
        back = count(m.StaffReport, m.StaffReport.member_id == p.id, m.StaffReport.status == "returned")
        out["me"] = {**d, "pin": bool(p.pin_hash), "report": "returned" if back else "sent" if sent else "due" if people.report_due(p, config, today) and d["state"] in people.CAME else "", "plan": people.report_plan(p, config), "leave": _leave_left(db, p, config),
                     "tasks": count(m.Job, m.Job.assignee_id == p.id, m.Job.status.in_(core.OPEN)), "answers": count(m.Ask, m.Ask.member_id == p.id, m.Ask.status == "pending")}
    if actor.head:
        mine = _mine(db, actor)
        ids = [p.id for p in mine]
        of = lambda col: True if actor.boss else col.in_(ids)
        only = lambda n: n if actor.boss else 0
        book = people.Book(db, actor.facility, config, today, today, mine)
        rows = [(p, book.day(p, today)) for p in book.people]
        teams = {}
        for p, d in rows:
            t = teams.setdefault(p.team or "No team", [0, 0])
            if d["state"] not in ("off", "leave", "trip"):
                t[1] += 1
                t[0] += d["state"] in people.CAME
        sent = {i for (i,) in db.query(m.StaffReport.member_id).filter(m.StaffReport.facility_id == actor.fid, m.StaffReport.day == today, m.StaffReport.kind != "special").all()}
        out["all"] = {
            "count": _count([d for _, d in rows]), "opened": bool(book.opened), "missing": [{"id": p.id, "name": p.name} for p, d in rows if d["state"] in ("missing", "absent")][:30], "late": [{"id": p.id, "name": p.name, "minutes": d["late"]} for p, d in rows if d["state"] == "late"][:30],
            "teams": [{"name": k, "came": v[0], "expected": v[1]} for k, v in sorted(teams.items()) if v[1]],
            "asks": count(m.Ask, m.Ask.status == "pending", of(m.Ask.member_id)), "reports": count(m.StaffReport, m.StaffReport.status == "sent", of(m.StaffReport.member_id)), "report_missing": sum(p.id not in sent and people.report_due(p, config, today) and d["state"] in people.CAME for p, d in rows),
            "to_check": count(m.Job, m.Job.wants_check.is_(True), m.Job.status == "done", m.Job.checked_at.is_(None), of(m.Job.assignee_id)), "letters_late": only(0) if not actor.boss else count(m.Record, m.Record.status == "open", m.Record.due_on < today), "letters": count(m.Record, m.Record.status == "open"),
            "broken": count(m.Asset, m.Asset.status == "broken"), "service": count(m.Asset, m.Asset.status != "gone", m.Asset.next_on <= today), "low": count(m.StockItem, m.StockItem.active.is_(True), m.StockItem.low > 0, m.StockItem.qty <= m.StockItem.low),
            "swaps": count(m.Shift, m.Shift.taker_id.isnot(None), m.Shift.start_at > core.now(), of(m.Shift.member_id)), "papers": count(m.StaffPaper, m.StaffPaper.until <= today + dt.timedelta(days=30)) if actor.boss else 0}
    out["track"] = track.glance(db, actor, config, tz)
    return out


# ---------- Downloads for Excel ----------

def get_reader(facility_id: int, request: Request, token: str = Depends(core.bearer), db: Session = Depends(get_db)) -> Actor:
    """A manager, or the payroll key: a key that can fetch these lists and nothing else."""
    payload = auth.decode_access_token(token or "") or {}
    if payload.get("kind") == "api":
        row = db.query(m.OpsConfig).filter(m.OpsConfig.facility_id == facility_id).first()
        if payload.get("fid") != facility_id or not row or json.loads(row.counters or "{}").get("api") != payload.get("n"):
            raise HTTPException(401, "This key was switched off")
        request.state.who = (facility_id, None, "api", "Payroll link", "key")
        return Actor(core.find_facility(facility_id, db), "api", "Payroll link", "manager")
    return get_boss(core.get_actor(facility_id, request, token, db), db)


@router.post("/payroll-key")
def payroll_key(actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    """A new key switches the old one off."""
    if actor.role != "owner":
        raise HTTPException(403, "Only the owner can do this")
    row = core.ensure_config(actor.facility, db, lock=True)
    counters = json.loads(row.counters or "{}")
    counters["api"] = counters.get("api", 0) + 1
    row.counters = json.dumps(counters)
    db.commit()
    return {"key": jwt.encode({"kind": "api", "fid": actor.fid, "n": counters["api"], "exp": core.now() + dt.timedelta(days=730)}, auth.SECRET_KEY, algorithm=auth.ALGORITHM)}


@router.get("/office-export/{what}")
def office_export(what: Literal["attendance", "people", "asks", "reports", "records", "assets", "stock", "loans", "rounds", "parcels", "stays", "inventory", "outages"], days: int = 30, form: Literal["csv", "json"] = "csv", actor: Actor = Depends(get_reader), db: Session = Depends(get_db)):
    _, config = core.load_config(actor.facility, db)
    tz, (first, last) = core.zone(config), _span(days, config)
    t = lambda v: core.to_local(dt.datetime.fromisoformat(v.rstrip("Z")) if isinstance(v, str) else v, tz).strftime("%Y-%m-%d %H:%M") if v else ""
    since = core.day_bounds(first, tz)[0]
    get = lambda model, *f: db.query(model).filter(model.facility_id == actor.fid, *f).order_by(model.id).limit(50000).all()
    names = {p.id: p for p in people.crew(db, actor.fid, everyone=True)}
    if what == "attendance":
        head = ["Name", "Staff number", "Team", "Day", "Status", "Should start", "Signed in", "Signed out", "Hours", "Minutes late", "Signed in by", "Metres away", "Did not sign out", "Note", "Changed by"]
        book, rows = people.Book(db, actor.facility, config, first, last), []
        for p in book.people:
            rows += [[p.name, p.staff_no, p.team, d["day"], d["state"], t(d["start"]), t(d["in_at"]), t(d["out_at"]), round(d["worked"] / 3600, 2), d["late"], d["how"], d["metres"], "Yes" if d["forgot"] else "", d["note"], d["by"]] for d in _days(book, p) if d["state"] != "off" or d["in_at"]]
    elif what == "people":
        head = ["Name", "Staff number", "Team", "Job title", "Days expected", "Days came", "Attendance %", "Late", "Minutes late", "Absent", "Sick", "Excused", "Leave", "Work trips", "Times away", "Hours", "Jobs finished", "Finished on time %", "Reports sent"]
        rows = [[r["name"], names[r["id"]].staff_no, r["team"], r["title"], r["expected"], r["came"], r["rate"], r["late"], r["late_minutes"], r["absent"], r["sick"], r["excused"], r["leave"], r["trip"], r["times"], r["hours"], r["work"]["done"], r["work"]["on_time"], r["reports"]] for r in _everyone(db, actor, config, days)]
    elif what == "asks":
        head = ["Name", "Team", "Kind", "What", "Details", "Amount", "From", "Until", "Working days", "Answer", "Note", "Answered by", "Asked", "Answered"]
        rows = [[names[x.member_id].name, names[x.member_id].team, ASK_NAMES[x.kind], x.title, x.detail, x.amount, x.from_day, x.to_day, x.days, x.status, x.note, x.decided_by, t(x.created_at), t(x.decided_at)] for x in get(m.Ask, m.Ask.created_at >= since) if x.member_id in names]
    elif what == "reports":
        head = ["Day", "Name", "Team", "Kind", "Title", "Done", "Problems", "Next", "Status", "Answer", "Read by", "Sent"]
        rows = [[r.day, names[r.member_id].name, names[r.member_id].team, r.kind, r.title, r.done, r.problems, r.plan, r.status, r.reply, r.seen_by, t(r.created_at)] for r in get(m.StaffReport, m.StaffReport.day >= first) if r.member_id in names]
    elif what == "records":
        head = ["Number", "Kind", "Subject", "From or to", "Their reference", "Date on it", "Received", "Status", "With", "Team", "Due", "Kept at", "Confidential", "Closed"]
        rows = [[r.number, r.kind, r.subject, r.party, r.their_ref, r.on_day, t(r.created_at), r.status, r.with_name, r.with_team, r.due_on, r.kept_at, "Yes" if r.secret else "", t(r.closed_at)] for r in get(m.Record, m.Record.created_at >= since)]
    elif what == "assets":
        places = _places(db, actor)
        head = ["Name", "Tag", "Kind", "Serial number", "Place", "With", "Bought", "Guarantee until", "Service every (days)", "Next service", "Status", "Note"]
        rows = [[a.name, a.tag, a.kind, a.serial, places.get(a.place_id) or a.place_text, a.holder, a.bought_on, a.cover_until, a.every_days, a.next_on, a.status, a.note] for a in get(m.Asset)]
    elif what != "stock":
        head, rows = track.export(db, actor.fid, what, since, t)
    else:
        items = {s.id: s for s in get(m.StockItem)}
        head = ["Item", "Unit", "When", "Change", "Left", "Given to", "Note", "By"]
        rows = [[items[x.stock_id].name, items[x.stock_id].unit, t(x.at), x.change, x.left, x.to_whom, x.note, x.who] for x in get(m.StockMove, m.StockMove.at >= since)]
    if form == "json":
        return [dict(zip(head, (str(c) if isinstance(c, (dt.date, dt.datetime)) else c for c in r))) for r in rows]
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(head)
    w.writerows([[c if isinstance(c, (int, float)) else _safe(c) for c in r] for r in rows])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{actor.facility.slug}-{what}.csv"'})
