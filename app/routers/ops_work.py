"""
Get-Me for the people who run the building: sign-in, the job queue, checklists,
messages and emergencies. Desk work (bookings, lines, visitors...) is in ops_desk.py.
"""
import datetime as dt
import hashlib
import json
import secrets
from typing import List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import auth, models, ops_core as core, ops_models as m
from ..auth import limiter
from ..database import get_db
from ..ops_core import Actor, get_actor, get_boss, get_crew
from .ops_guest import PushIn, picture, save_sub

router = APIRouter(prefix="/facilities/{facility_id}/ops/work", tags=["get-me, team"])

INVITE_DAYS = 7


# ---------- Signing in ----------

class LoginIn(BaseModel):
    login: str = Field(..., min_length=1, max_length=120)
    password: str = Field(..., min_length=1, max_length=200)


class AcceptIn(BaseModel):
    invite: str = Field(..., min_length=10, max_length=80)
    password: str = Field(..., min_length=8, max_length=200)


NOBODY = auth.hash_password(secrets.token_hex(8))  # checked when a name doesn't exist, so the answer takes as long


@router.post("/login")
@limiter.limit("10/minute")
def login(request: Request, facility_id: int, payload: LoginIn, db: Session = Depends(get_db)):
    member = db.query(m.Member).filter(m.Member.facility_id == facility_id, m.Member.login == payload.login.strip().lower(), m.Member.active.is_(True)).first()
    good = auth.verify_password(payload.password, member.hashed_password if member and member.hashed_password else NOBODY)
    if not member or not member.hashed_password or not good:
        raise HTTPException(401, "That name or password isn't right")
    return {"token": core.member_token(member), "name": member.name}


def _invite(db: Session, facility_id: int, invite: str) -> m.Member:
    member = db.query(m.Member).filter(m.Member.facility_id == facility_id, m.Member.invite_hash == hashlib.sha256(invite.encode()).hexdigest()).first()
    if not member or not member.active or not member.invite_until or member.invite_until < core.now():
        raise HTTPException(400, "That invitation has expired or was already used. Ask your manager for a new one.")
    return member


@router.get("/invite/{invite}")
@limiter.limit("20/minute")
def see_invite(request: Request, facility_id: int, invite: str, db: Session = Depends(get_db)):
    member = _invite(db, facility_id, invite)
    return {"name": member.name, "login": member.login, "facility": core.find_facility(facility_id, db).name}


@router.post("/accept")
@limiter.limit("10/minute")
def accept(request: Request, facility_id: int, payload: AcceptIn, db: Session = Depends(get_db)):
    member = _invite(db, facility_id, payload.invite)
    member.hashed_password, member.invite_hash, member.invite_until = auth.hash_password(payload.password), None, None
    member.token_no += 1
    db.commit()
    core.forget_tokens(facility_id)
    return {"token": core.member_token(member), "name": member.name}


@router.get("/me")
def me(actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    row, config = core.load_config(actor.facility, db)
    if row:
        core.tidy(db, actor.facility, config, core.zone(config))
    if not actor.boss:
        config.pop("minutes", None)
    unread = 0
    for p in _posts_for(db, actor).limit(100):
        if not db.query(m.PostRead.id).filter(m.PostRead.post_id == p.id, m.PostRead.who_key == actor.key).first():
            unread += 1
    return {"key": actor.key, "name": actor.name, "role": actor.role, "team": actor.team, "place_id": actor.place_id, "facility": {"id": actor.fid, "name": actor.facility.name, "slug": actor.facility.slug},
            "on_duty": bool(actor.member and actor.member.on_duty), "duty_since": core.iso(actor.member.duty_since) if actor.member else None,
            "set_up": bool(row), "config": config, "unread": unread, "mark": core.marks(actor.fid)["work"], "emergency": core.live_emergency(actor.fid)}


@router.get("/pulse")
def pulse(facility_id: int, background: BackgroundTasks, token: str = Depends(core.bearer)):
    core.pulse_allowed(token or "", facility_id)
    if core.due_for_check(facility_id):
        background.add_task(core.check_overdue, facility_id)
    return {"mark": core.marks(facility_id)["work"], "emergency": core.live_emergency(facility_id)}


@router.post("/push", status_code=204)
def alerts_on(payload: PushIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    save_sub(db, actor.fid, actor.key, payload)


@router.post("/push/off", status_code=204)
def alerts_off(payload: PushIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    db.query(m.PushSub).filter(m.PushSub.endpoint == payload.endpoint, m.PushSub.who_key == actor.key).delete()
    db.commit()


class DutyIn(BaseModel):
    on: bool


@router.post("/duty")
def duty(payload: DutyIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    if not actor.member:
        raise HTTPException(409, "The owner is always on duty")
    actor.member.on_duty, actor.member.duty_since = payload.on, core.now() if payload.on else None
    db.commit()
    core.touch(actor.fid)
    return {"on_duty": payload.on, "duty_since": core.iso(actor.member.duty_since)}


@router.post("/photo", status_code=201)
async def add_photo(request: Request, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    content = await core.read_photo(request)
    row = core.add(db, m.OpsFile(facility_id=actor.fid, mime=core.image_type(content), content=content))
    db.commit()
    return {"photo": core.photo_ref(row.id)}


# ---------- The team ----------

class MemberIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    login: str = Field(..., min_length=2, max_length=120)
    role: Literal["manager", "staff", "tenant"] = "staff"
    team: str = Field("", max_length=60)
    place_id: Optional[int] = None


class MemberEdit(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    role: Optional[Literal["manager", "staff", "tenant"]] = None
    team: Optional[str] = Field(None, max_length=60)
    place_id: Optional[int] = None
    active: Optional[bool] = None


def member_view(x: m.Member) -> dict:
    return {"id": x.id, "key": f"m{x.id}", "name": x.name, "login": x.login, "role": x.role, "team": x.team or "", "place_id": x.place_id, "active": x.active,
            "joined": bool(x.hashed_password), "on_duty": x.on_duty, "duty_since": core.iso(x.duty_since)}


def _new_invite(x: m.Member) -> str:
    invite = secrets.token_urlsafe(24)
    x.invite_hash, x.invite_until = hashlib.sha256(invite.encode()).hexdigest(), core.now() + dt.timedelta(days=INVITE_DAYS)
    return invite


def _may_change(actor: Actor, target: Optional[m.Member], role: Optional[str]):
    """Only the owner makes or changes managers."""
    if actor.role != "owner" and (role == "manager" or (target and target.role == "manager" and target.id != (actor.member and actor.member.id))):
        raise HTTPException(403, "Only the owner can do that for a manager")


@router.get("/members")
def members(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    rows = db.query(m.Member).filter(m.Member.facility_id == actor.fid).order_by(m.Member.name).all()
    if actor.boss:
        return [member_view(x) for x in rows]
    return [{k: v for k, v in member_view(x).items() if k not in ("login", "joined")} for x in rows if x.active]


@router.post("/members", status_code=201)
def add_member(payload: MemberIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    _may_change(actor, None, payload.role)
    core.check_place(db, actor.fid, payload.place_id)
    if payload.role == "tenant" and not payload.place_id:
        raise HTTPException(422, "Choose which shop or office they belong to")
    x = m.Member(facility_id=actor.fid, name=payload.name.strip(), login=payload.login.strip().lower(), role=payload.role, team=payload.team, place_id=payload.place_id)
    invite = _new_invite(x)
    db.add(x)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Someone here already uses that phone, email or staff number")
    core.touch(actor.fid)
    return {**member_view(x), "invite": invite}


@router.put("/members/{member_id}")
def edit_member(member_id: int, payload: MemberEdit, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    x = core.get_row(db, m.Member, actor.fid, member_id)
    _may_change(actor, x, payload.role)
    data = payload.model_dump(exclude_unset=True)
    if "place_id" in data:
        core.check_place(db, actor.fid, data["place_id"])
    if data.get("active") is False or (data.get("role") and data["role"] != x.role):
        x.token_no += 1  # signs them out now, not when the token runs out
        x.on_duty = False
        if data.get("active") is False:
            db.query(m.PushSub).filter(m.PushSub.facility_id == actor.fid, m.PushSub.who_key == f"m{x.id}").delete()
            x.invite_hash = None
    for k, v in data.items():
        if v is not None or k == "place_id":
            setattr(x, k, v)
    if x.role == "tenant" and not x.place_id:
        raise HTTPException(422, "Choose which shop or office they belong to")
    db.commit()
    core.forget_tokens(actor.fid)
    core.touch(actor.fid)
    return member_view(x)


@router.post("/members/{member_id}/invite")
def invite_again(member_id: int, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    """A new link: for someone who lost the first, or forgot their password."""
    x = core.get_row(db, m.Member, actor.fid, member_id)
    _may_change(actor, x, None)
    if not x.active:
        raise HTTPException(409, "Switch this person on first")
    invite = _new_invite(x)
    db.commit()
    return {**member_view(x), "invite": invite}


# ---------- Jobs ----------

class JobNew(BaseModel):
    kind: Literal["task", "incident", "request"] = "task"
    category: str = Field("", max_length=60)
    title: str = Field(..., min_length=1, max_length=200)
    detail: str = Field("", max_length=4000)
    place_id: Optional[int] = None
    place_text: str = Field("", max_length=160)
    priority: Optional[Literal["low", "normal", "high", "urgent"]] = None
    team: str = Field("", max_length=60)
    assignee_id: Optional[int] = None
    photo: Optional[str] = Field(None, max_length=60)


class JobEdit(BaseModel):
    status: Optional[Literal["new", "accepted", "working", "waiting", "done", "cancelled"]] = None
    priority: Optional[Literal["low", "normal", "high", "urgent"]] = None
    team: Optional[str] = Field(None, max_length=60)
    assignee_id: Optional[int] = None
    note: str = Field("", max_length=2000)


class NoteIn(BaseModel):
    text: str = Field("", max_length=2000)
    public: bool = False
    photo: Optional[str] = Field(None, max_length=60)


def _names(db: Session, facility_id: int) -> dict:
    return dict(db.query(m.Member.id, m.Member.name).filter(m.Member.facility_id == facility_id).all())


def job_row(j: m.Job, names: dict) -> dict:
    return {"id": j.id, "number": j.number, "kind": j.kind, "category": j.category or "", "title": j.title, "place": j.place_text or "", "place_id": j.place_id, "priority": j.priority,
            "status": j.status, "team": j.team or "", "assignee_id": j.assignee_id, "assignee": names.get(j.assignee_id, ""), "source": j.source, "by": j.by_name or "",
            "at": core.iso(j.created_at), "due_at": core.iso(j.due_at), "done_at": core.iso(j.done_at), "late": bool(j.status in core.OPEN and j.due_at and j.due_at < core.now()),
            "rating": j.rating, "photo": core.photo_ref(j.photo_id)}


def _mine(actor: Actor, q):
    """A tenant sees what they asked for and what is about their own place. The team sees everything."""
    if actor.crew:
        return q
    return q.filter(or_(m.Job.by_key == actor.key, m.Job.place_id == actor.place_id if actor.place_id else m.Job.by_key == actor.key))


def _job(db: Session, actor: Actor, job_id: int, lock: bool = False) -> m.Job:
    q = _mine(actor, db.query(m.Job).filter(m.Job.id == job_id, m.Job.facility_id == actor.fid))
    j = (q.with_for_update() if lock else q).first()
    if not j:
        raise HTTPException(404, "Not found")
    return j


@router.get("/jobs")
def jobs(view: Literal["open", "mine", "team", "done", "feedback"] = "open", q: str = "", before: int = 0, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    rows = _mine(actor, db.query(m.Job).filter(m.Job.facility_id == actor.fid))
    if view == "feedback":
        actor.need_boss()
        rows = rows.filter(m.Job.kind == "feedback")
    else:
        rows = rows.filter(m.Job.kind != "feedback", m.Job.status.in_(core.OPEN) if view != "done" else m.Job.status.in_(("done", "cancelled")))
    if view == "mine" and actor.member and actor.crew:
        rows = rows.filter(m.Job.assignee_id == actor.member.id)
    if view == "team" and actor.team:
        rows = rows.filter(m.Job.team == actor.team)
    if q.strip():
        term = q.strip()[:80].replace("\\", "").replace("%", r"\%").replace("_", r"\_")
        like = [c.ilike(f"%{term}%", escape="\\") for c in (m.Job.title, m.Job.detail, m.Job.place_text, m.Job.category)]
        rows = rows.filter(or_(*like, *([m.Job.number == int(term)] if term.isdigit() and len(term) < 9 else [])))
    if before:
        rows = rows.filter(m.Job.id < before)
    rows = rows.order_by(m.Job.id.desc()).limit(200).all()
    names = _names(db, actor.fid)
    return [job_row(j, names) for j in rows]


def job_full(db: Session, actor: Actor, j: m.Job) -> dict:
    names = _names(db, actor.fid)
    events = db.query(m.JobEvent).filter(m.JobEvent.job_id == j.id).order_by(m.JobEvent.id).all()
    out = {**job_row(j, names), "detail": j.detail or "", "contact": j.contact or "" if actor.crew else "", "rating_note": j.rating_note or "",
           "events": [{"at": core.iso(e.at), "who": e.who or "", "kind": e.kind, "text": e.text or "", "public": e.public, "photo": core.photo_ref(e.photo_id)} for e in events if actor.crew or e.public or e.kind == "status"]}
    if actor.crew and j.status in core.OPEN and (j.place_id or j.place_text):
        same = db.query(m.Job).filter(m.Job.facility_id == actor.fid, m.Job.id != j.id, m.Job.status.in_(core.OPEN), m.Job.category == j.category, m.Job.kind == j.kind, m.Job.kind != "feedback",
                                      m.Job.place_id == j.place_id if j.place_id else m.Job.place_text == j.place_text).limit(5).all()
        out["similar"] = [{"id": s.id, "number": s.number, "title": s.title} for s in same]
    return out


@router.post("/jobs", status_code=201)
def add_job(payload: JobNew, background: BackgroundTasks, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    _, config = core.load_config(actor.facility, db)
    data = payload.model_dump(exclude={"photo", "assignee_id", "team", "priority", "title"})
    if not actor.crew:
        data["kind"] = "tenant"
        if not data["place_id"] and not data["place_text"]:
            data["place_id"] = actor.place_id
    place = core.check_place(db, actor.fid, data["place_id"])
    if place:
        data["place_text"] = place.name
    if actor.crew and payload.priority:
        data["priority"] = payload.priority
    if actor.crew and payload.team:
        data["team"] = payload.team
    if actor.crew and payload.assignee_id:
        who = core.get_row(db, m.Member, actor.fid, payload.assignee_id)
        data["assignee_id"] = who.id
        data.setdefault("team", who.team)
    j = core.make_job(db, actor.facility, config, title=payload.title.strip(), source="staff" if actor.crew else "tenant", by_name=actor.name, by_key=actor.key,
                      photo_id=core.photo_from_ref(db, actor.fid, payload.photo), **data)
    if j.kind == "incident" and not payload.priority and j.priority in ("low", "normal"):
        j.priority, j.due_at = "high", core.now() + dt.timedelta(minutes=config["minutes"]["high"])
    keys = ([f"m{j.assignee_id}"] if j.assignee_id else []) + core.team_keys(db, actor.facility, j.team if not j.assignee_id else "\0", managers=j.priority == "urgent" or j.kind == "incident")
    alert = core.job_alert(j, f"{'URGENT' if j.priority == 'urgent' else 'New'}: job {j.number}")
    out = job_full(db, actor, j)
    db.commit()
    core.touch(actor.fid)
    background.add_task(core.send_alerts, actor.fid, [k for k in keys if k != actor.key], **alert)
    return out


@router.get("/jobs/{job_id}")
def see_job(job_id: int, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    return job_full(db, actor, _job(db, actor, job_id))


SAY = {"new": "Put back in the queue", "accepted": "Accepted", "working": "Work has started", "waiting": "On hold", "done": "Done", "cancelled": "Closed without work"}


@router.put("/jobs/{job_id}")
def edit_job(job_id: int, payload: JobEdit, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    j = _job(db, actor, job_id, lock=True)
    data = payload.model_dump(exclude_unset=True)
    told, guest = set(), None
    _, config = core.load_config(actor.facility, db)
    if "assignee_id" in data and data["assignee_id"] != j.assignee_id:
        if data["assignee_id"]:
            who = core.get_row(db, m.Member, actor.fid, data["assignee_id"])
            if not who.active or who.role == "tenant":
                raise HTTPException(409, "That person can't be given jobs")
            j.assignee_id, told = who.id, told | {f"m{who.id}"}
            core.job_event(db, j, actor.name, f"Given to {who.name}", "status")
        else:
            j.assignee_id = None
            core.job_event(db, j, actor.name, "Nobody is assigned now", "status")
    if data.get("team") is not None and data["team"] != j.team:
        j.team = data["team"]
        core.job_event(db, j, actor.name, f"Moved to {j.team or 'no team'}", "status")
        told |= set(core.team_keys(db, actor.facility, j.team, managers=False)) if j.team else set()
    if data.get("priority") and data["priority"] != j.priority:
        j.priority, j.escalated_at = data["priority"], None
        if j.due_at:
            j.due_at = j.created_at + dt.timedelta(minutes=config["minutes"][j.priority])
        core.job_event(db, j, actor.name, f"Priority is now {j.priority}", "status")
    if data.get("status") and data["status"] != j.status:
        was, j.status = j.status, data["status"]
        if j.status in ("accepted", "working") and not j.accepted_at:
            j.accepted_at = core.now()
        if j.status in ("accepted", "working") and not j.assignee_id and actor.member:
            j.assignee_id = actor.member.id
        if j.status in ("done", "cancelled"):
            j.done_at, j.accepted_at = core.now(), j.accepted_at or core.now()
        elif was in ("done", "cancelled"):
            j.done_at = None
        text = SAY[j.status] + (f": {payload.note.strip()}" if payload.note.strip() else "")
        core.job_event(db, j, actor.name, text, "status", public=True)
        if j.source == "visitor":
            guest = (f"c{j.code}", f"{SAY[j.status]}: {j.title}")
        elif j.by_key and j.by_key != actor.key:
            told.add(j.by_key)
    elif payload.note.strip():
        core.job_event(db, j, actor.name, payload.note.strip())
    out, alert, code = job_full(db, actor, j), core.job_alert(j, f"Job {j.number}: {SAY[j.status]}"), j.code
    db.commit()
    core._next_due.pop(actor.fid, None)
    core.touch(actor.fid, guest=j.source == "visitor")
    background.add_task(core.send_alerts, actor.fid, [k for k in told if k != actor.key], **alert)
    if guest:
        background.add_task(core.send_alerts, actor.fid, [guest[0]], actor.facility.name, guest[1], f"r={code}", f"j{j.id}")
    return out


@router.post("/jobs/{job_id}/notes")
def add_note(job_id: int, payload: NoteIn, background: BackgroundTasks, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    j = _job(db, actor, job_id)
    photo = core.photo_from_ref(db, actor.fid, payload.photo)
    if not payload.text.strip() and not photo:
        raise HTTPException(422, "Write something first")
    public = payload.public or not actor.crew
    core.job_event(db, j, actor.name, payload.text.strip(), public=public, photo_id=photo)
    told = {f"m{j.assignee_id}"} if j.assignee_id else set()
    if public and j.by_key:
        told.add(j.by_key)
    out, alert, code, visitor = job_full(db, actor, j), core.job_alert(j, f"New note on job {j.number}"), j.code, j.source == "visitor"
    db.commit()
    core.touch(actor.fid, guest=public)
    background.add_task(core.send_alerts, actor.fid, [k for k in told if k != actor.key], **alert)
    if public and visitor:
        background.add_task(core.send_alerts, actor.fid, [f"c{code}"], actor.facility.name, payload.text.strip()[:200] or "New picture", f"r={code}", f"j{j.id}")
    return out


# ---------- Checklists ----------

HHMM = r"^([01]\d|2[0-3]):[0-5]\d$"


class ChecklistIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    team: str = Field("", max_length=60)
    place_id: Optional[int] = None
    items: List[str] = Field(..., min_length=1, max_length=60)
    repeat: Literal["daily", "weekly", "monthly"] = "daily"
    on_day: int = Field(0, ge=0, le=31)
    due_time: str = Field("10:00", pattern=HHMM)
    active: bool = True


def checklist_view(c: m.Checklist) -> dict:
    return {"id": c.id, "name": c.name, "team": c.team or "", "place_id": c.place_id, "items": json.loads(c.items_json), "repeat": c.repeat, "on_day": c.on_day, "due_time": c.due_time, "active": c.active}


def _fill(c: m.Checklist, payload: ChecklistIn):
    items = [i.strip()[:300] for i in payload.items if i.strip()]
    if not items:
        raise HTTPException(422, "Add at least one thing to check")
    if payload.repeat == "weekly" and payload.on_day > 6 or payload.repeat == "monthly" and payload.on_day < 1:
        raise HTTPException(422, "Choose the day")
    c.name, c.team, c.place_id, c.repeat, c.on_day, c.due_time, c.active = payload.name.strip(), payload.team, payload.place_id, payload.repeat, payload.on_day, payload.due_time, payload.active
    c.items_json = json.dumps(items)


@router.get("/checklists")
def checklists(actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    return [checklist_view(c) for c in db.query(m.Checklist).filter(m.Checklist.facility_id == actor.fid).order_by(m.Checklist.name).all()]


@router.post("/checklists", status_code=201)
def add_checklist(payload: ChecklistIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    core.check_place(db, actor.fid, payload.place_id)
    c = m.Checklist(facility_id=actor.fid)
    _fill(c, payload)
    db.add(c)
    db.commit()
    core.touch(actor.fid)
    return checklist_view(c)


@router.put("/checklists/{checklist_id}")
def edit_checklist(checklist_id: int, payload: ChecklistIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    c = core.get_row(db, m.Checklist, actor.fid, checklist_id)
    core.check_place(db, actor.fid, payload.place_id)
    _fill(c, payload)
    db.commit()
    core.touch(actor.fid)
    return checklist_view(c)


@router.delete("/checklists/{checklist_id}", status_code=204)
def drop_checklist(checklist_id: int, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    c = core.get_row(db, m.Checklist, actor.fid, checklist_id)
    db.query(m.ChecklistRun).filter(m.ChecklistRun.checklist_id == c.id).delete()
    db.delete(c)
    db.commit()
    core.touch(actor.fid)


def _falls_on(c: m.Checklist, day: dt.date) -> bool:
    if c.repeat == "daily":
        return True
    if c.repeat == "weekly":
        return day.weekday() == c.on_day
    last = (day.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    return day.day == min(c.on_day, last.day)


def runs_for(db: Session, facility_id: int, day: dt.date, tz) -> list:
    """Today's lists, made the first time anyone looks."""
    lists = db.query(m.Checklist).filter(m.Checklist.facility_id == facility_id, m.Checklist.active.is_(True)).all()
    have = {r.checklist_id for r in db.query(m.ChecklistRun).filter(m.ChecklistRun.facility_id == facility_id, m.ChecklistRun.day == day).all()}
    fresh = [c for c in lists if c.id not in have and _falls_on(c, day)]
    for c in fresh:
        db.add(m.ChecklistRun(facility_id=facility_id, checklist_id=c.id, day=day, due_at=core.to_utc(dt.datetime.combine(day, dt.time.fromisoformat(c.due_time)), tz),
                              items_json=json.dumps([{"t": t, "s": "", "by": "", "job": None} for t in json.loads(c.items_json)])))
        try:
            db.commit()
        except IntegrityError:  # a colleague's phone made it a moment ago
            db.rollback()
    names = {c.id: c for c in lists}
    rows = db.query(m.ChecklistRun).filter(m.ChecklistRun.facility_id == facility_id, m.ChecklistRun.day == day).order_by(m.ChecklistRun.due_at).all()
    return [(r, names.get(r.checklist_id) or db.get(m.Checklist, r.checklist_id)) for r in rows]


def run_view(r: m.ChecklistRun, c: m.Checklist) -> dict:
    return {"id": r.id, "name": c.name, "team": c.team or "", "place_id": c.place_id, "due_at": core.iso(r.due_at), "items": json.loads(r.items_json), "done_at": core.iso(r.done_at), "done_by": r.done_by or "",
            "late": not r.done_at and r.due_at < core.now()}


@router.get("/runs")
def runs(day: Optional[dt.date] = None, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    _, config = core.load_config(actor.facility, db)
    tz = core.zone(config)
    now = core.today(tz)
    if day and day != now:  # looking back never creates lists
        rows = db.query(m.ChecklistRun).filter(m.ChecklistRun.facility_id == actor.fid, m.ChecklistRun.day == day).order_by(m.ChecklistRun.due_at).all()
        return [run_view(r, db.get(m.Checklist, r.checklist_id)) for r in rows]
    return [run_view(r, c) for r, c in runs_for(db, actor.fid, now, tz)]


class TickIn(BaseModel):
    index: int = Field(..., ge=0, le=100)
    state: Literal["", "ok", "problem"]
    note: str = Field("", max_length=1000)
    photo: Optional[str] = Field(None, max_length=60)


@router.post("/runs/{run_id}/tick")
def tick(run_id: int, payload: TickIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    r = core.get_row(db, m.ChecklistRun, actor.fid, run_id, lock=True)
    c, items = db.get(m.Checklist, r.checklist_id), json.loads(r.items_json)
    if payload.index >= len(items):
        raise HTTPException(404, "Not found")
    item, alert, keys = items[payload.index], None, []
    item["s"], item["by"] = payload.state, actor.name if payload.state else ""
    if payload.state == "problem" and not item.get("job"):  # a problem found becomes a job, so it can't be forgotten
        _, config = core.load_config(actor.facility, db)
        place = db.get(models.DirectoryItem, c.place_id) if c.place_id else None
        team = "Maintenance" if "Maintenance" in config["teams"] else c.team
        j = core.make_job(db, actor.facility, config, kind="task", title=item["t"][:200], detail=payload.note.strip() or f"Found on the checklist “{c.name}”", team=team, priority="high",
                          source="checklist", by_name=actor.name, by_key=actor.key, place_id=c.place_id, place_text=place.name if place else "", photo_id=core.photo_from_ref(db, actor.fid, payload.photo))
        item["job"], alert, keys = j.number, core.job_alert(j, f"New: job {j.number}"), core.team_keys(db, actor.facility, team, managers=False)
    r.items_json = json.dumps(items)
    finished = all(i["s"] for i in items)
    r.done_at, r.done_by = (r.done_at or core.now(), actor.name) if finished else (None, "")
    out = run_view(r, c)
    db.commit()
    core.touch(actor.fid)
    if alert:
        background.add_task(core.send_alerts, actor.fid, [k for k in keys if k != actor.key], **alert)
    return out


# ---------- Messages from management ----------

class PostIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    text: str = Field("", max_length=6000)
    audience: str = Field("all", max_length=70, pattern=r"^(all|staff|tenants|team:.{1,60})$")
    confirm: bool = False


def _audiences(actor: Actor) -> list:
    return ["all"] + (["staff", f"team:{actor.team}"] if actor.crew else ["tenants"])


def _posts_for(db: Session, actor: Actor):
    q = db.query(m.Post).filter(m.Post.facility_id == actor.fid)
    if not actor.boss:
        q = q.filter(m.Post.audience.in_(_audiences(actor)))
    return q.order_by(m.Post.id.desc())


def _audience_people(db: Session, facility_id: int, audience: str) -> list:
    q = db.query(m.Member).filter(m.Member.facility_id == facility_id, m.Member.active.is_(True))
    if audience == "tenants":
        q = q.filter(m.Member.role == "tenant")
    elif audience != "all":
        q = q.filter(m.Member.role != "tenant")
    if audience.startswith("team:"):
        q = q.filter(m.Member.team == audience[5:])
    return q.all()


@router.get("/posts")
def posts(actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    out = []
    for p in _posts_for(db, actor).limit(60).all():
        reads = db.query(m.PostRead).filter(m.PostRead.post_id == p.id).all()
        row = {"id": p.id, "title": p.title, "text": p.text or "", "audience": p.audience, "confirm": p.confirm, "by": p.by_name or "", "at": core.iso(p.created_at), "read": any(r.who_key == actor.key for r in reads)}
        if actor.boss:
            people = _audience_people(db, actor.fid, p.audience)
            seen = {r.who_key for r in reads}
            row["read_by"], row["people"] = sum(f"m{x.id}" in seen for x in people), len(people)
            row["missing"] = [x.name for x in people if f"m{x.id}" not in seen][:50]
        out.append(row)
    return out


@router.post("/posts", status_code=201)
def add_post(payload: PostIn, background: BackgroundTasks, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    p = core.add(db, m.Post(facility_id=actor.fid, by_name=actor.name, **payload.model_dump()))
    db.add(m.PostRead(post_id=p.id, who_key=actor.key, name=actor.name))
    keys, pid = [f"m{x.id}" for x in _audience_people(db, actor.fid, p.audience)], p.id
    db.commit()
    core.touch(actor.fid)
    background.add_task(core.send_alerts, actor.fid, [k for k in keys if k != actor.key], payload.title, payload.text[:200], "posts=1", f"post{pid}")
    return {"id": pid}


@router.post("/posts/{post_id}/read", status_code=204)
def read_post(post_id: int, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    if not _posts_for(db, actor).filter(m.Post.id == post_id).first():
        raise HTTPException(404, "Not found")
    db.add(m.PostRead(post_id=post_id, who_key=actor.key, name=actor.name))
    try:
        db.commit()
        core.touch(actor.fid)
    except IntegrityError:
        db.rollback()


@router.delete("/posts/{post_id}", status_code=204)
def drop_post(post_id: int, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    p = core.get_row(db, m.Post, actor.fid, post_id)
    db.query(m.PostRead).filter(m.PostRead.post_id == p.id).delete()
    db.delete(p)
    db.commit()
    core.touch(actor.fid)


# ---------- Team chat ----------

class ChatIn(BaseModel):
    channel: str = Field("all", max_length=70, pattern=r"^(all|team:.{1,60})$")
    text: str = Field("", max_length=2000)
    photo: Optional[str] = Field(None, max_length=60)


def _channel(actor: Actor, channel: str) -> str:
    if channel != "all" and not actor.boss and channel != f"team:{actor.team}":
        raise HTTPException(403, "That chat is for another team")
    return channel


@router.get("/chat")
def chat(channel: str = "all", after: int = 0, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    q = db.query(m.ChatMessage).filter(m.ChatMessage.facility_id == actor.fid, m.ChatMessage.channel == _channel(actor, channel), m.ChatMessage.id > after)
    rows = q.order_by(m.ChatMessage.id.desc()).limit(100).all()[::-1]
    return [{"id": x.id, "who": x.who, "mine": x.who_key == actor.key, "text": x.text or "", "at": core.iso(x.at), "photo": core.photo_ref(x.photo_id)} for x in rows]


@router.post("/chat", status_code=201)
def say(payload: ChatIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    channel, photo = _channel(actor, payload.channel), core.photo_from_ref(db, actor.fid, payload.photo)
    if not payload.text.strip() and not photo:
        raise HTTPException(422, "Write something first")
    x = core.add(db, m.ChatMessage(facility_id=actor.fid, channel=channel, who_key=actor.key, who=actor.name, text=payload.text.strip(), photo_id=photo))
    people = db.query(m.Member).filter(m.Member.facility_id == actor.fid, m.Member.active.is_(True), m.Member.role != "tenant", m.Member.on_duty.is_(True)).all()
    keys, mid = [f"m{p.id}" for p in people if channel == "all" or p.team == channel[5:]], x.id
    db.commit()
    core.touch(actor.fid)
    background.add_task(core.send_alerts, actor.fid, [k for k in keys if k != actor.key], actor.name, payload.text.strip()[:200] or "Picture", "chat=1", "chat")
    return {"id": mid}


# ---------- Emergencies ----------

EMERGENCY = {
    "evacuate": "Leave the building now by the nearest safe exit. Do not use the lifts.",
    "inside": "Stay inside and move away from doors and windows.",
    "lockdown": "Go into the nearest room. Close the door, stay quiet and wait for instructions.",
    "medical": "Please keep this area clear. Help is on the way.",
    "other": "Please follow the instructions of our team.",
}


class EmergencyIn(BaseModel):
    kind: Literal["evacuate", "inside", "lockdown", "medical", "other"]
    message: str = Field("", max_length=600)
    drill: bool = False


class EmergencySay(BaseModel):
    kind: Literal["update", "log", "safe", "help"]
    text: str = Field("", max_length=600)


def emergency_view(db: Session, actor: Actor, e: m.Emergency) -> dict:
    events = db.query(m.EmergencyEvent).filter(m.EmergencyEvent.emergency_id == e.id).order_by(m.EmergencyEvent.id).all()
    replies = {}
    for x in events:
        if x.kind in ("safe", "help"):
            replies[x.who_key] = {"name": x.who, "state": x.kind, "text": x.text or "", "at": core.iso(x.at)}
    out = {"id": e.id, "kind": e.kind, "drill": e.drill, "message": e.message or "", "started_at": core.iso(e.started_at), "started_by": e.started_by or "", "ended_at": core.iso(e.ended_at), "ended_by": e.ended_by or "",
           "mine": replies.get(actor.key, {}).get("state", ""), "events": [{"at": core.iso(x.at), "who": x.who or "", "kind": x.kind, "text": x.text or ""} for x in events if actor.crew or x.kind == "update"]}
    if actor.crew:
        end = e.ended_at or core.now()
        people = db.query(m.Member).filter(m.Member.facility_id == actor.fid, m.Member.active.is_(True), or_(m.Member.on_duty.is_(True), m.Member.role == "tenant")).all()
        listed = {f"m{p.id}": p for p in people}
        out["roll"] = [{"name": p.name, "team": p.team or "", "state": replies.get(k, {}).get("state", "")} for k, p in listed.items()] + [{"name": r["name"], "team": "", "state": r["state"]} for k, r in replies.items() if k not in listed]
        out["needs_help"] = [r for r in replies.values() if r["state"] == "help"]
        inside = db.query(m.Visit).filter(m.Visit.facility_id == actor.fid, m.Visit.in_at <= end, or_(m.Visit.out_at.is_(None), m.Visit.out_at > e.started_at), m.Visit.status != "refused").all()
        out["visitors"] = [{"name": v.name, "company": v.company or "", "host": v.host or "", "in_at": core.iso(v.in_at)} for v in inside]
    return out


@router.post("/emergencies", status_code=201)
def start_emergency(payload: EmergencyIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """Any member of the team can raise it: waiting for a manager could cost time."""
    core.ensure_config(actor.facility, db, lock=True)  # one at a time
    if db.query(m.Emergency.id).filter(m.Emergency.facility_id == actor.fid, m.Emergency.ended_at.is_(None)).first():
        raise HTTPException(409, "An alert is already running. Add an update to it.")
    message = payload.message.strip() or EMERGENCY[payload.kind]
    e = core.add(db, m.Emergency(facility_id=actor.fid, kind=payload.kind, drill=payload.drill, message=message, started_by=actor.name))
    db.add(m.EmergencyEvent(emergency_id=e.id, who=actor.name, who_key=actor.key, kind="log", text="Started" + (" (drill)" if payload.drill else "")))
    eid, keys = e.id, core.team_keys(db, actor.facility, roles=("manager", "staff", "tenant"))
    db.commit()
    core.set_live(actor.fid, db)
    core.touch(actor.fid, guest=True)
    background.add_task(core.send_alerts, actor.fid, [k for k in keys if k != actor.key], ("DRILL: " if payload.drill else "EMERGENCY: ") + actor.facility.name, message, "emergency=1", f"e{eid}", True)
    return emergency_view(db, actor, db.get(m.Emergency, eid))


@router.get("/emergencies")
def emergencies(actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    rows = db.query(m.Emergency).filter(m.Emergency.facility_id == actor.fid).order_by(m.Emergency.id.desc()).limit(30).all()
    return [emergency_view(db, actor, e) for e in rows if actor.boss or not e.ended_at]


@router.post("/emergencies/{emergency_id}/say")
def emergency_say(emergency_id: int, payload: EmergencySay, background: BackgroundTasks, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    e = core.get_row(db, m.Emergency, actor.fid, emergency_id)
    if e.ended_at:
        raise HTTPException(409, "This alert has ended")
    text = payload.text.strip()
    if payload.kind in ("update", "log"):
        actor.need_crew()
        if not text:
            raise HTTPException(422, "Write something first")
    db.add(m.EmergencyEvent(emergency_id=e.id, who=actor.name, who_key=actor.key, kind=payload.kind, text=text))
    db.commit()
    if payload.kind == "update":
        core.set_live(actor.fid, db)
        keys = core.team_keys(db, actor.facility, roles=("manager", "staff", "tenant"))
        background.add_task(core.send_alerts, actor.fid, [k for k in keys if k != actor.key], "Update: " + actor.facility.name, text, "emergency=1", f"e{e.id}", True)
    if payload.kind == "help":
        background.add_task(core.send_alerts, actor.fid, [k for k in core.team_keys(db, actor.facility, "Security") if k != actor.key], f"{actor.name} needs help", text, "emergency=1", f"h{actor.key}", True)
    core.touch(actor.fid, guest=payload.kind == "update")
    return emergency_view(db, actor, e)


@router.post("/emergencies/{emergency_id}/end")
def end_emergency(emergency_id: int, background: BackgroundTasks, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    e = core.get_row(db, m.Emergency, actor.fid, emergency_id, lock=True)
    if not e.ended_at:
        e.ended_at, e.ended_by = core.now(), actor.name
        db.add(m.EmergencyEvent(emergency_id=e.id, who=actor.name, who_key=actor.key, kind="log", text="All clear"))
        db.commit()
        core.set_live(actor.fid, db)
        core.touch(actor.fid, guest=True)
        keys = core.team_keys(db, actor.facility, roles=("manager", "staff", "tenant"))
        background.add_task(core.send_alerts, actor.fid, keys, "All clear: " + actor.facility.name, "The alert has ended.", "emergency=1", f"e{e.id}")
    return emergency_view(db, actor, e)
