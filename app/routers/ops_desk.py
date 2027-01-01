"""
Get-Me desk work: bookings, waiting lines, visitors, permits, lost and found,
shifts, the shop's own page, set-up, and the figures for the day.
"""
import csv
import datetime as dt
import io
import json
import unicodedata
from typing import Dict, List, Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import models, ops_core as core, ops_models as m, ops_people as people, schemas
from ..database import get_db
from ..ops_core import Actor, get_actor, get_boss, get_crew, get_head
from .ops_guest import BookingIn, book, booking_view, permit_view, take_ticket, ticket_view, visit_view
from .ops_work import HHMM, runs_for

router = APIRouter(prefix="/facilities/{facility_id}/ops/work", tags=["get-me, desk"])


def _tz(actor: Actor, db: Session):
    return core.zone(core.load_config(actor.facility, db)[1])


# ---------- Set-up ----------

class CategoryIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    team: str = Field("", max_length=60)
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    icon: str = Field("help", max_length=40, pattern="^[a-z-]+$")


class LinkIn(BaseModel):
    label: str = Field(..., min_length=1, max_length=40)
    url: str = Field(..., max_length=300, pattern=r"^https?://[^\s\"'<>]+$")


class OfficeIn(BaseModel):
    days: Optional[List[int]] = Field(None, max_length=7)
    start: Optional[str] = Field(None, pattern=HHMM)
    end: Optional[str] = Field(None, pattern=HHMM)
    late_after: Optional[int] = Field(None, ge=0, le=240)
    place: Optional[Literal["off", "note", "must"]] = None
    metres: Optional[int] = Field(None, ge=50, le=20000)
    report: Optional[Literal["daily", "weekly", "off"]] = None
    report_by: Optional[str] = Field(None, pattern=HHMM)
    leave_days: Optional[int] = Field(None, ge=0, le=366)
    holidays: Optional[List[dt.date]] = Field(None, max_length=200)

    @field_validator("days")
    @classmethod
    def real_days(cls, v):
        if v is not None and any(not 0 <= d <= 6 for d in v):
            raise ValueError("Choose the working days")
        return sorted(set(v)) if v is not None else v


class SafeIn(BaseModel):
    two_step: Optional[bool] = None
    sso_only: Optional[bool] = None


class ConfigIn(BaseModel):
    safe: Optional[SafeIn] = None
    office: Optional[OfficeIn] = None
    on: Optional[bool] = None
    modules: Optional[Dict[Literal[core.MODULES], bool]] = None
    teams: Optional[List[str]] = Field(None, min_length=1, max_length=40)
    categories: Optional[List[CategoryIn]] = Field(None, max_length=60)
    minutes: Optional[Dict[Literal[core.PRIORITIES], int]] = None
    timezone: Optional[str] = Field(None, max_length=60)
    emergency_number: Optional[str] = Field(None, max_length=60)
    assembly_point: Optional[str] = Field(None, max_length=200)
    keep_days: Optional[int] = Field(None, ge=7, le=730)
    visitor_rules: Optional[str] = Field(None, max_length=3000)
    links: Optional[List[LinkIn]] = Field(None, max_length=12)
    ask_contact: Optional[bool] = None

    @field_validator("timezone")
    @classmethod
    def real_zone(cls, v):
        if v is not None:
            try:
                ZoneInfo(v)
            except Exception:
                raise ValueError("Unknown time zone")
        return v

    @field_validator("minutes")
    @classmethod
    def sane(cls, v):
        if v and any(not 1 <= x <= 43200 for x in v.values()):
            raise ValueError("Deadlines go from 1 minute to 30 days")
        return v

    @field_validator("teams")
    @classmethod
    def named(cls, v):
        if v is None:
            return v
        seen = list(dict.fromkeys(t.strip()[:60] for t in v if t.strip()))
        if not seen:
            raise ValueError("Keep at least one team")
        return seen


@router.put("/config")
def save_config(payload: ConfigIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    first = db.query(m.OpsConfig.id).filter(m.OpsConfig.facility_id == actor.fid).first() is None
    row = core.ensure_config(actor.facility, db, lock=True)
    _, config = core.load_config(actor.facility, db)
    data = payload.model_dump(exclude_none=True, mode="json")
    if data.get("safe", {}).get("two_step") and not (actor.member or db.get(models.User, int(actor.key[1:]))).two_step:
        raise HTTPException(409, "Turn it on for yourself first, or you would lock yourself out")
    if data.get("safe", {}).get("sso_only") and not config["sso"]["issuer"]:
        raise HTTPException(409, "Connect your company's sign-in first")
    for key in ("modules", "minutes", "office", "safe"):
        config[key].update(data.pop(key, {}))
    config.update(data)
    row.data = json.dumps(config)
    if first:  # a head start: lists most buildings need, theirs to change
        for c in core.STARTER_CHECKLISTS:
            db.add(m.Checklist(facility_id=actor.fid, items_json=json.dumps(c["items"]), **{k: v for k, v in c.items() if k != "items"}))
    db.commit()
    core.set_live(actor.fid, db)
    core.touch(actor.fid, guest=True)
    people.forget(actor.fid)
    return config


# ---------- Things that can be booked ----------

class ResourceIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    kind: Literal["room", "person", "table", "service"] = "room"
    place_id: Optional[int] = None
    info: str = Field("", max_length=600)
    minutes: int = Field(60, ge=5, le=1440)
    capacity: int = Field(1, ge=1, le=500)
    seats: int = Field(10, ge=1, le=1000)
    hours: Dict[Literal["0", "1", "2", "3", "4", "5", "6"], List[List[str]]]
    ahead_days: int = Field(30, ge=0, le=365)
    approval: bool = False
    active: bool = True

    @field_validator("hours")
    @classmethod
    def ordered(cls, v):
        import re
        for spans in v.values():
            if len(spans) > 6:
                raise ValueError("Too many opening times in one day")
            last = ""
            for span in spans:
                if len(span) != 2 or not re.match(HHMM, span[0]) or not (re.match(HHMM, span[1]) or span[1] == "24:00") or span[0] >= span[1] or span[0] < last:
                    raise ValueError("Check the opening times")
                last = span[1]
        return v


def resource_view(r: m.Resource) -> dict:
    return {"id": r.id, "name": r.name, "kind": r.kind, "place_id": r.place_id, "info": r.info or "", "minutes": r.minutes, "capacity": r.capacity, "seats": r.seats,
            "hours": json.loads(r.hours_json), "ahead_days": r.ahead_days, "approval": r.approval, "active": r.active}


@router.get("/resources")
def resources(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    return [resource_view(r) for r in db.query(m.Resource).filter(m.Resource.facility_id == actor.fid).order_by(m.Resource.name).all()]


def _fill_resource(r: m.Resource, payload: ResourceIn):
    for k, v in payload.model_dump(exclude={"hours"}).items():
        setattr(r, k, v)
    r.hours_json = json.dumps(payload.hours)


@router.post("/resources", status_code=201)
def add_resource(payload: ResourceIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    core.check_place(db, actor.fid, payload.place_id)
    r = m.Resource(facility_id=actor.fid)
    _fill_resource(r, payload)
    db.add(r)
    db.commit()
    core.touch(actor.fid, guest=True)
    return resource_view(r)


@router.put("/resources/{resource_id}")
def edit_resource(resource_id: int, payload: ResourceIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    core.check_place(db, actor.fid, payload.place_id)
    r = core.get_row(db, m.Resource, actor.fid, resource_id)
    _fill_resource(r, payload)
    db.commit()
    core.touch(actor.fid, guest=True)
    return resource_view(r)


@router.get("/bookings")
def bookings(day: Optional[dt.date] = None, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """One day, plus everything still waiting for a yes or no."""
    tz = _tz(actor, db)
    a, b = core.day_bounds(day or core.today(tz), tz)
    q = db.query(m.Booking, m.Resource).join(m.Resource, m.Resource.id == m.Booking.resource_id).filter(m.Booking.facility_id == actor.fid)
    view = lambda rows: [{**booking_view(x, r), "id": x.id, "contact": x.contact or ""} for x, r in rows]
    for_day = q.filter(m.Booking.start_at >= a, m.Booking.start_at < b).order_by(m.Booking.start_at).all()
    pending = q.filter(m.Booking.status == "pending", m.Booking.end_at > core.now()).order_by(m.Booking.start_at).limit(100).all()
    return {"day": (day or core.today(tz)).isoformat(), "bookings": view(for_day), "pending": view(pending)}


@router.post("/resources/{resource_id}/book", status_code=201)
def book_for(resource_id: int, payload: BookingIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    _, config = core.load_config(actor.facility, db)
    b, r = book(db, actor.facility, config, resource_id, payload, by_staff=True)
    out = {**booking_view(b, r), "id": b.id, "contact": b.contact}
    db.commit()
    core.touch(actor.fid, guest=True)
    return out


class BookingStep(BaseModel):
    status: Literal["confirmed", "declined", "cancelled", "arrived", "noshow"]


BOOKING_SAY = {"confirmed": "Your booking is confirmed", "declined": "Sorry, your booking could not be accepted", "cancelled": "Your booking was cancelled"}


@router.post("/bookings/{booking_id}/step")
def booking_step(booking_id: int, payload: BookingStep, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    b = core.get_row(db, m.Booking, actor.fid, booking_id)
    r = core.get_row(db, m.Resource, actor.fid, b.resource_id, lock=True)
    db.refresh(b)
    if payload.status in core.BUSY and b.status not in core.BUSY:  # taking a freed place back: is it still free?
        slot = db.query(func.count(m.Booking.id)).filter(m.Booking.resource_id == r.id, m.Booking.id != b.id, m.Booking.status.in_(core.BUSY), m.Booking.start_at < b.end_at, m.Booking.end_at > b.start_at).scalar()
        if slot >= r.capacity:
            raise HTTPException(409, "That time has been given to someone else")
    changed, b.status = b.status != payload.status, payload.status
    out, code = {**booking_view(b, r), "id": b.id, "contact": b.contact or ""}, b.code
    when = core.to_local(b.start_at, _tz(actor, db)).strftime("%d %b, %H:%M")
    db.commit()
    core.touch(actor.fid, guest=True)
    if changed and payload.status in BOOKING_SAY:
        background.add_task(core.send_alerts, actor.fid, [f"c{code}"], BOOKING_SAY[payload.status], f"{r.name} · {when}", f"r={code}", f"b{booking_id}")
    return out


# ---------- Waiting lines ----------

class LineIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    prefix: str = Field("A", pattern="^[A-Z]{1,3}$")
    place_id: Optional[int] = None
    info: str = Field("", max_length=600)
    minutes: int = Field(5, ge=1, le=240)  # a first guess; real times take over
    active: bool = True


def line_view(db: Session, l: m.Line) -> dict:
    return {"id": l.id, "name": l.name, "prefix": l.prefix, "place_id": l.place_id, "info": l.info or "", "open": l.open, "active": l.active, "each": max(1, round(l.avg_seconds / 60)), **core.line_state(db, l)}


@router.get("/lines")
def lines(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    out = []
    for l in db.query(m.Line).filter(m.Line.facility_id == actor.fid).order_by(m.Line.name).all():
        live = db.query(m.Ticket).filter(m.Ticket.line_id == l.id, m.Ticket.status.in_(("waiting", "called"))).order_by(m.Ticket.id).limit(200).all()
        out.append({**line_view(db, l), "tickets": [{"id": t.id, "label": t.label, "name": t.name or "", "status": t.status, "counter": t.counter or "", "by": t.served_by or "", "at": core.iso(t.created_at), "called_at": core.iso(t.called_at)} for t in live]})
    return out


@router.post("/lines", status_code=201)
def add_line(payload: LineIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    core.check_place(db, actor.fid, payload.place_id)
    l = core.add(db, m.Line(facility_id=actor.fid, avg_seconds=payload.minutes * 60, **payload.model_dump(exclude={"minutes"})))
    out = line_view(db, l)
    db.commit()
    core.touch(actor.fid, guest=True)
    return out


@router.put("/lines/{line_id}")
def edit_line(line_id: int, payload: LineIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    core.check_place(db, actor.fid, payload.place_id)
    l = core.get_row(db, m.Line, actor.fid, line_id, lock=True)
    if payload.minutes != max(1, round(l.avg_seconds / 60)):
        l.avg_seconds = payload.minutes * 60
    for k, v in payload.model_dump(exclude={"minutes"}).items():
        setattr(l, k, v)
    if not l.active:
        l.open = False
    out = line_view(db, l)
    db.commit()
    core.touch(actor.fid, guest=True)
    return out


class OpenIn(BaseModel):
    open: bool


@router.post("/lines/{line_id}/open")
def open_line(line_id: int, payload: OpenIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    l = core.get_row(db, m.Line, actor.fid, line_id, lock=True)
    l.open = payload.open and l.active
    out = line_view(db, l)
    db.commit()
    core.touch(actor.fid, guest=True)
    return out


class WalkIn(BaseModel):
    name: str = Field("", max_length=120)


@router.post("/lines/{line_id}/join", status_code=201)
def add_walk_in(line_id: int, payload: WalkIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """For someone at the desk without a phone."""
    t = take_ticket(db, actor.fid, core.load_config(actor.facility, db)[1], line_id, payload.name, by_staff=True)
    out = ticket_view(db, t)
    db.commit()
    core.touch(actor.fid, guest=True)
    return out


class CallIn(BaseModel):
    counter: str = Field("", max_length=40)


def _finish(l: m.Line, t: m.Ticket):
    t.status, t.done_at = "done", core.now()
    took = (t.done_at - t.called_at).total_seconds() if t.called_at else 0
    if 5 <= took <= 4 * 3600:  # each real visit nudges the estimate
        l.avg_seconds = round(l.avg_seconds * 0.8 + took * 0.2)


@router.post("/lines/{line_id}/next")
def call_next(line_id: int, payload: CallIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """Finishes whoever is at this counter and calls the next number."""
    l = core.get_row(db, m.Line, actor.fid, line_id, lock=True)  # two counters pressing together take turns
    counter = payload.counter.strip()
    here = db.query(m.Ticket).filter(m.Ticket.line_id == l.id, m.Ticket.status == "called", m.Ticket.counter == counter).all()
    for t in here:
        if counter or t.served_by == actor.name:
            _finish(l, t)
    t = db.query(m.Ticket).filter(m.Ticket.line_id == l.id, m.Ticket.status == "waiting").order_by(m.Ticket.id).first()
    if not t:
        db.commit()
        core.touch(actor.fid, guest=True)
        return {"called": None}
    t.status, t.called_at, t.counter, t.served_by = "called", core.now(), counter, actor.name
    after = db.query(m.Ticket).filter(m.Ticket.line_id == l.id, m.Ticket.status == "waiting", m.Ticket.id > t.id).order_by(m.Ticket.id).limit(3).all()
    out, code, soon = {"called": {"id": t.id, "label": t.label, "name": t.name or "", "counter": counter}}, t.code, (after[2].code, after[2].label) if len(after) == 3 else None
    db.commit()
    core.touch(actor.fid, guest=True)
    background.add_task(core.send_alerts, actor.fid, [f"c{code}"], f"It's your turn: {t.label}", f"Please go to {counter or l.name}", f"r={code}", f"t{t.id}", True)
    if soon:
        background.add_task(core.send_alerts, actor.fid, [f"c{soon[0]}"], f"Nearly your turn: {soon[1]}", "Two people are ahead of you. Please come back now.", f"r={soon[0]}", "soon")
    return out


class TicketStep(BaseModel):
    status: Literal["done", "noshow", "waiting", "called"]


@router.post("/tickets/{ticket_id}/step")
def ticket_step(ticket_id: int, payload: TicketStep, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    t = core.get_row(db, m.Ticket, actor.fid, ticket_id)
    l = core.get_row(db, m.Line, actor.fid, t.line_id, lock=True)
    db.refresh(t)
    if payload.status == "done":
        _finish(l, t)
    elif payload.status == "called":  # call the same number again
        t.status, t.called_at, t.served_by = "called", core.now(), actor.name
        background.add_task(core.send_alerts, actor.fid, [f"c{t.code}"], f"It's your turn: {t.label}", f"Please go to {t.counter or l.name}", f"r={t.code}", f"t{t.id}", True)
    else:
        t.status, t.done_at = payload.status, core.now() if payload.status == "noshow" else None
    out = ticket_view(db, t)
    db.commit()
    core.touch(actor.fid, guest=True)
    return out


# ---------- Visitors ----------

class InviteIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    company: str = Field("", max_length=120)
    contact: str = Field("", max_length=160)
    host: str = Field("", max_length=120)
    place_id: Optional[int] = None
    purpose: str = Field("", max_length=300)
    expected_at: Optional[dt.datetime] = None
    plate: str = Field("", max_length=20)
    inside: bool = False  # the desk signs someone straight in


def _visit(v: m.Visit) -> dict:
    return {**visit_view(v), "id": v.id, "contact": v.contact or "", "by": v.by_name or ""}


@router.get("/visits")
def visits(actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    q = db.query(m.Visit).filter(m.Visit.facility_id == actor.fid)
    if not actor.crew:  # a tenant sees their own guests
        q = q.filter(m.Visit.host_member_id == actor.member.id)
    a, _ = core.day_bounds(core.today(_tz(actor, db)), _tz(actor, db))
    live = q.filter(m.Visit.status.in_(("waiting", "inside"))).order_by(m.Visit.in_at.desc()).limit(500).all()
    coming = q.filter(m.Visit.status == "expected", (m.Visit.expected_at.is_(None)) | (m.Visit.expected_at >= a)).order_by(m.Visit.expected_at).limit(200).all()
    gone = q.filter(m.Visit.status.in_(("left", "refused")), m.Visit.created_at >= a).order_by(m.Visit.id.desc()).limit(100).all()
    return {"waiting": [_visit(v) for v in live if v.status == "waiting"], "inside": [_visit(v) for v in live if v.status == "inside"], "expected": [_visit(v) for v in coming], "gone": [_visit(v) for v in gone]}


@router.post("/visits", status_code=201)
def invite_visitor(payload: InviteIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    core.check_place(db, actor.fid, payload.place_id)
    data = payload.model_dump(exclude={"inside", "expected_at"})
    when = payload.expected_at
    when = when.astimezone(dt.timezone.utc).replace(tzinfo=None) if when and when.tzinfo else when
    v = m.Visit(facility_id=actor.fid, code=core.new_code(), by_name=actor.name, expected_at=when, **data)
    if not actor.crew or not v.host:
        v.host, v.host_member_id = v.host or actor.name, actor.member.id if actor.member else None
        v.place_id = v.place_id or actor.place_id
    if payload.inside and actor.crew:
        v.status, v.in_at = "inside", core.now()
    core.add(db, v)
    out = _visit(v)
    db.commit()
    core.touch(actor.fid)
    return out


class VisitStep(BaseModel):
    status: Literal["inside", "left", "refused"]


@router.post("/visits/{visit_id}/step")
def visit_step(visit_id: int, payload: VisitStep, background: BackgroundTasks, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    v = core.get_row(db, m.Visit, actor.fid, visit_id, lock=True)
    if not actor.crew and v.host_member_id != actor.member.id:
        raise HTTPException(404, "Not found")
    v.status = payload.status
    if payload.status == "inside":
        v.in_at, v.out_at = v.in_at or core.now(), None
    else:
        v.out_at = core.now()
    out, code = _visit(v), v.code
    db.commit()
    core.touch(actor.fid, guest=True)
    if payload.status == "inside":
        background.add_task(core.send_alerts, actor.fid, [f"c{code}"], "You can come in", actor.facility.name, f"r={code}", f"v{visit_id}")
    return out


# ---------- Permits ----------

def _permit(p: m.Permit) -> dict:
    return {**permit_view(p), "id": p.id, "contact": p.contact, "safety": p.safety or "", "insured_until": core.iso(p.insured_until),
            "uninsured": p.insured_until is None or p.insured_until < p.end_at.date(), "expired": p.status in ("approved", "active") and p.end_at < core.now()}


@router.get("/permits")
def permits(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    q = db.query(m.Permit).filter(m.Permit.facility_id == actor.fid)
    live = q.filter(m.Permit.status.in_(("requested", "approved", "active"))).order_by(m.Permit.start_at).all()
    old = q.filter(m.Permit.status.in_(("declined", "closed"))).order_by(m.Permit.id.desc()).limit(50).all()
    out = [_permit(p) for p in live + old]
    for a, p in zip(out, live):  # two crews in the same place at the same time
        a["clash"] = [o.number for o in live if o.id != p.id and o.start_at < p.end_at and o.end_at > p.start_at and ((o.place_id and o.place_id == p.place_id) or (o.place_text and o.place_text.lower() == (p.place_text or "").lower()))]
    return out


class PermitStep(BaseModel):
    status: Literal["approved", "declined", "active", "closed"]
    note: str = Field("", max_length=1000)


ALLOWED = {"approved": ("requested", "declined"), "declined": ("requested", "approved"), "active": ("approved",), "closed": ("active", "approved")}


@router.post("/permits/{permit_id}/step")
def permit_step(permit_id: int, payload: PermitStep, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    if payload.status in ("approved", "declined"):
        actor.need_boss()
    p = core.get_row(db, m.Permit, actor.fid, permit_id, lock=True)
    if p.status not in ALLOWED[payload.status]:
        raise HTTPException(409, f"This permit is {p.status}")
    if payload.status == "declined" and not payload.note.strip():
        raise HTTPException(422, "Say why, so they can put it right")
    if payload.status == "active" and not p.start_at - dt.timedelta(hours=2) <= core.now() <= p.end_at:
        raise HTTPException(409, "This permit isn't valid at this time")
    p.status = payload.status
    if payload.note.strip():
        p.note = payload.note.strip()
    if payload.status in ("approved", "declined"):
        p.decided_by, p.decided_at = actor.name, core.now()
    out, code = _permit(p), p.code
    db.commit()
    core.touch(actor.fid, guest=True)
    background.add_task(core.send_alerts, actor.fid, [f"c{code}"], f"Permit {p.number}: {payload.status}", payload.note.strip() or p.kind, f"r={code}", f"p{p.id}")
    return out


# ---------- Lost and found ----------

class FoundIn(BaseModel):
    what: str = Field(..., min_length=1, max_length=200)
    detail: str = Field("", max_length=1000)
    place_text: str = Field("", max_length=160)
    kept_at: str = Field("", max_length=160)
    photo: Optional[str] = Field(None, max_length=60)


class FoundStep(BaseModel):
    status: Literal["kept", "returned", "passed"]
    given_to: str = Field("", max_length=200)
    job_id: Optional[int] = None


def _found(f: m.FoundItem) -> dict:
    return {"id": f.id, "what": f.what, "detail": f.detail or "", "place": f.place_text or "", "kept_at": f.kept_at or "", "photo": core.photo_ref(f.photo_id), "status": f.status, "given_to": f.given_to or "",
            "by": f.by_name or "", "at": core.iso(f.created_at), "closed_at": core.iso(f.closed_at), "closed_by": f.closed_by or ""}


STOP = {"the", "and", "with", "lost", "found", "black", "white", "near", "from", "have", "that", "this", "une", "avec", "los", "una", "con"}


def _words(text: str) -> set:
    """Words to compare. Languages written without spaces (Chinese, Japanese, Thai...) are cut into pairs of letters."""
    out = set()
    for w in "".join(c if c.isalnum() or unicodedata.category(c)[0] == "M" else " " for c in unicodedata.normalize("NFKC", text).lower()).split():
        if any("\u0e00" <= c <= "\u0eff" or "\u3040" <= c <= "\u30ff" or "\u3400" <= c <= "\u9fff" for c in w):
            out |= {w[i:i + 2] for i in range(len(w) - 1)}
        elif len(w) > 2 and w not in STOP:
            out.add(w.rstrip("s") if w.isascii() else w)
    return out


@router.get("/found")
def found(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """Found things, people's reports, and likely matches between them."""
    kept = db.query(m.FoundItem).filter(m.FoundItem.facility_id == actor.fid).order_by(m.FoundItem.status != "kept", m.FoundItem.id.desc()).limit(300).all()
    lost = db.query(m.Job).filter(m.Job.facility_id == actor.fid, m.Job.kind == "lost", m.Job.status.in_(core.OPEN)).order_by(m.Job.id.desc()).limit(200).all()
    have = [(f, _words(f"{f.what} {f.detail or ''}")) for f in kept if f.status == "kept"]
    out = []
    for j in lost:
        w = _words(j.detail or j.title)
        ranked = sorted(((len(w & fw), f) for f, fw in have if w & fw), key=lambda x: (-x[0], -x[1].id))
        out.append({"id": j.id, "number": j.number, "text": j.detail or j.title, "by": j.by_name or "", "contact": j.contact or "", "place": j.place_text or "", "at": core.iso(j.created_at), "matches": [f.id for _, f in ranked[:4]]})
    return {"found": [_found(f) for f in kept], "lost": out}


@router.post("/found", status_code=201)
def add_found(payload: FoundIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    f = core.add(db, m.FoundItem(facility_id=actor.fid, by_name=actor.name, photo_id=core.photo_from_ref(db, actor.fid, payload.photo), **payload.model_dump(exclude={"photo"})))
    out = _found(f)
    db.commit()
    core.touch(actor.fid)
    return out


@router.post("/found/{item_id}/step")
def found_step(item_id: int, payload: FoundStep, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    f = core.get_row(db, m.FoundItem, actor.fid, item_id, lock=True)
    if payload.status == "returned" and not payload.given_to.strip():
        raise HTTPException(422, "Write who collected it")
    f.status, f.given_to = payload.status, payload.given_to.strip()
    f.closed_at, f.closed_by = (core.now(), actor.name) if payload.status != "kept" else (None, "")
    if payload.status == "returned" and payload.job_id:
        j = core.get_row(db, m.Job, actor.fid, payload.job_id)
        if j.kind == "lost" and j.status in core.OPEN:
            j.status, j.done_at = "done", core.now()
            core.job_event(db, j, actor.name, "Found and returned", "status", public=True)
            background.add_task(core.send_alerts, actor.fid, [f"c{j.code}"], "Found and returned", j.title, f"r={j.code}", f"j{j.id}")
    out = _found(f)
    db.commit()
    core.touch(actor.fid, guest=True)
    return out


# ---------- Shifts and handover ----------

class ShiftIn(BaseModel):
    member_id: int
    start_at: dt.datetime
    end_at: dt.datetime
    post: str = Field("", max_length=120)


def _utc(v: dt.datetime) -> dt.datetime:
    return v.astimezone(dt.timezone.utc).replace(tzinfo=None) if v.tzinfo else v


@router.get("/shifts")
def shifts(start: dt.date, days: int = 7, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    tz = _tz(actor, db)
    a, _ = core.day_bounds(start, tz)
    _, b = core.day_bounds(start + dt.timedelta(days=min(max(days, 1), 31) - 1), tz)
    rows = db.query(m.Shift, m.Member).join(m.Member, m.Member.id == m.Shift.member_id).filter(m.Shift.facility_id == actor.fid, m.Shift.start_at < b, m.Shift.end_at > a).order_by(m.Shift.start_at).all()
    names = dict(db.query(m.Member.id, m.Member.name).filter(m.Member.facility_id == actor.fid).all())
    return [{"id": s.id, "member_id": p.id, "name": p.name, "team": p.team or "", "start_at": core.iso(s.start_at), "end_at": core.iso(s.end_at), "post": s.post or "", "mine": actor.key == f"m{p.id}", "offered": bool(s.offered), "taker_id": s.taker_id, "taker": names.get(s.taker_id, "")} for s, p in rows]


@router.post("/shifts", status_code=201)
def add_shift(payload: ShiftIn, background: BackgroundTasks, actor: Actor = Depends(get_head), db: Session = Depends(get_db)):
    p = core.get_row(db, m.Member, actor.fid, payload.member_id)
    if not actor.leads(p):
        raise HTTPException(403, "They are not in your team")
    a, b = _utc(payload.start_at), _utc(payload.end_at)
    if not dt.timedelta(0) < b - a <= dt.timedelta(hours=24):
        raise HTTPException(422, "Check the start and finish times")
    if db.query(m.Shift.id).filter(m.Shift.member_id == p.id, m.Shift.start_at < b, m.Shift.end_at > a).first():
        raise HTTPException(409, f"{p.name} already has a shift at that time")
    s = core.add(db, m.Shift(facility_id=actor.fid, member_id=p.id, start_at=a, end_at=b, post=payload.post.strip()))
    people.forget(actor.fid)
    when = core.to_local(a, _tz(actor, db)).strftime("%a %d %b, %H:%M")
    sid = s.id
    db.commit()
    core.touch(actor.fid)
    background.add_task(core.send_alerts, actor.fid, [f"m{p.id}"], "New shift", f"{when}{' · ' + payload.post if payload.post else ''}", "shifts=1", f"s{sid}")
    return {"id": sid}


@router.delete("/shifts/{shift_id}", status_code=204)
def drop_shift(shift_id: int, actor: Actor = Depends(get_head), db: Session = Depends(get_db)):
    s = core.get_row(db, m.Shift, actor.fid, shift_id)
    if not actor.leads(db.get(m.Member, s.member_id)):
        raise HTTPException(403, "They are not in your team")
    db.delete(s)
    db.commit()
    people.forget(actor.fid)
    core.touch(actor.fid)


class SwapIn(BaseModel):
    step: Literal["offer", "keep", "take", "yes", "no"]


@router.post("/shifts/{shift_id}/swap", status_code=204)
def swap_shift(shift_id: int, payload: SwapIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """Someone offers their shift, a colleague takes it, a manager says yes."""
    s = core.get_row(db, m.Shift, actor.fid, shift_id, lock=True)
    owner, step, told, text = db.get(m.Member, s.member_id), payload.step, [], ""
    when = core.to_local(s.start_at, _tz(actor, db)).strftime("%d %b, %H:%M")
    me = actor.member.id if actor.member else None
    if step in ("offer", "keep"):
        if me != s.member_id:
            raise HTTPException(403, "Only the person on this shift can do that")
        if s.start_at < core.now():
            raise HTTPException(409, "This shift has started")
        s.offered, s.taker_id = step == "offer", None
        told, text = ([k for k in core.team_keys(db, actor.facility, owner.team or "", managers=False)], f"{owner.name} asks who can take {when}") if s.offered else ([], "")
    elif step == "take":
        if not me or me == s.member_id or not s.offered or s.taker_id:
            raise HTTPException(409, "This shift can't be taken now")
        if db.query(m.Shift.id).filter(m.Shift.member_id == me, m.Shift.start_at < s.end_at, m.Shift.end_at > s.start_at).first():
            raise HTTPException(409, "You already work at that time")
        s.taker_id = me
        told, text = people.heads(db, actor.facility, owner), f"{actor.name} can take {owner.name}'s shift on {when}. Is that all right?"
    else:
        if not actor.leads(owner):
            raise HTTPException(403, "Ask a manager to do this")
        taker = db.get(m.Member, s.taker_id) if s.taker_id else None
        if not taker:
            raise HTTPException(409, "Nobody has offered to take this shift")
        if step == "yes":
            if not taker.active or db.query(m.Shift.id).filter(m.Shift.member_id == taker.id, m.Shift.start_at < s.end_at, m.Shift.end_at > s.start_at).first():
                raise HTTPException(409, f"{taker.name} can't work at that time any more")
            s.member_id, s.offered = taker.id, False
        s.taker_id = None
        told, text = [f"m{owner.id}", f"m{taker.id}"], f"{when}: {taker.name if step == 'yes' else owner.name} works this shift"
    db.commit()
    people.forget(actor.fid)
    core.touch(actor.fid)
    background.add_task(core.send_alerts, actor.fid, [k for k in told if k != actor.key], "Shift", text, "shifts=1", f"s{shift_id}")


class HandoverIn(BaseModel):
    text: str = Field("", max_length=4000)


def _facts(db: Session, actor: Actor) -> dict:
    opened = db.query(m.Job).filter(m.Job.facility_id == actor.fid, m.Job.status.in_(core.OPEN), m.Job.kind != "feedback").order_by(m.Job.id).all()
    rank = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
    return {"jobs": [{"number": j.number, "title": j.title, "place": j.place_text or "", "priority": j.priority} for j in sorted(opened, key=lambda j: (rank[j.priority], j.id))[:40]], "open": len(opened),
            "late": sum(1 for j in opened if j.due_at and j.due_at < core.now()),
            "inside": db.query(m.Visit).filter(m.Visit.facility_id == actor.fid, m.Visit.status == "inside").count(),
            "lists": db.query(m.ChecklistRun).filter(m.ChecklistRun.facility_id == actor.fid, m.ChecklistRun.day == core.today(_tz(actor, db)), m.ChecklistRun.done_at.is_(None)).count()}


@router.get("/handovers")
def handovers(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    rows = db.query(m.Handover).filter(m.Handover.facility_id == actor.fid).order_by(m.Handover.id.desc()).limit(30).all()
    return {"now": _facts(db, actor), "notes": [{"id": h.id, "by": h.by_name or "", "team": h.team or "", "text": h.text or "", "facts": json.loads(h.facts_json or "{}"), "at": core.iso(h.at)} for h in rows]}


@router.post("/handovers", status_code=201)
def hand_over(payload: HandoverIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """What the next shift needs to know. The open work is attached by itself."""
    h = core.add(db, m.Handover(facility_id=actor.fid, by_name=actor.name, team=actor.team, text=payload.text.strip(), facts_json=json.dumps(_facts(db, actor))))
    hid = h.id
    db.commit()
    core.touch(actor.fid)
    return {"id": hid}


# ---------- A shop runs its own page ----------

def _shop(actor: Actor, db: Session) -> models.DirectoryItem:
    place = db.query(models.DirectoryItem).filter(models.DirectoryItem.id == actor.place_id, models.DirectoryItem.facility_id == actor.fid).first() if actor.role == "tenant" and actor.place_id else None
    if not place:
        raise HTTPException(404, "No shop or office is linked to you")
    return place


class ShopIn(BaseModel):
    description: Optional[str] = Field(None, max_length=4000)
    hours: Optional[str] = Field(None, max_length=200)
    phone: Optional[str] = Field(None, max_length=60)
    status: Optional[Literal["", "open", "busy", "available"]] = None


class GoodsIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    price: str = Field("", max_length=40)
    shelf: str = Field("", max_length=120)
    in_stock: bool = True


@router.get("/shop")
def shop(actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    p = _shop(actor, db)
    goods = db.query(models.Product).filter(models.Product.directory_item_id == p.id).order_by(models.Product.name).all()
    return {"place": schemas.DirectoryItemOut.model_validate(p).model_dump(), "goods": [schemas.ProductOut.model_validate(g).model_dump() for g in goods]}


@router.put("/shop")
def edit_shop(payload: ShopIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    p = _shop(actor, db)
    for k, v in payload.model_dump(exclude_none=True).items():
        setattr(p, k, v or None if k == "status" else v)
    db.commit()
    core.touch(actor.fid, guest=True)
    return schemas.DirectoryItemOut.model_validate(p).model_dump()


@router.post("/shop/goods", status_code=201)
def add_goods(payload: GoodsIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    p = _shop(actor, db)
    if db.query(func.count(models.Product.id)).filter(models.Product.directory_item_id == p.id).scalar() >= 5000:
        raise HTTPException(409, "That is the most goods one shop can list")
    g = core.add(db, models.Product(facility_id=actor.fid, directory_item_id=p.id, **payload.model_dump()))
    db.commit()
    return schemas.ProductOut.model_validate(g).model_dump()


def _goods(actor: Actor, db: Session, goods_id: int) -> models.Product:
    g = db.query(models.Product).filter(models.Product.id == goods_id, models.Product.directory_item_id == _shop(actor, db).id).first()
    if not g:
        raise HTTPException(404, "Not found")
    return g


@router.put("/shop/goods/{goods_id}")
def edit_goods(goods_id: int, payload: GoodsIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    g = _goods(actor, db, goods_id)
    for k, v in payload.model_dump().items():
        setattr(g, k, v)
    db.commit()
    return schemas.ProductOut.model_validate(g).model_dump()


@router.delete("/shop/goods/{goods_id}", status_code=204)
def drop_goods(goods_id: int, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    db.delete(_goods(actor, db, goods_id))
    db.commit()


# ---------- Today, and how we are doing ----------

@router.get("/today")
def today(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    _, config = core.load_config(actor.facility, db)
    tz = core.zone(config)
    a, b = core.day_bounds(core.today(tz), tz)
    jobs = db.query(m.Job).filter(m.Job.facility_id == actor.fid, m.Job.status.in_(core.OPEN), m.Job.kind != "feedback").all()
    runs = runs_for(db, actor.fid, core.today(tz), tz)
    count = lambda model, *f: db.query(func.count(model.id)).filter(model.facility_id == actor.fid, *f).scalar()
    on = config["modules"]
    return {
        "jobs": {"open": len(jobs), "urgent": sum(j.priority == "urgent" for j in jobs), "late": sum(bool(j.due_at and j.due_at < core.now()) for j in jobs), "unassigned": sum(j.assignee_id is None for j in jobs),
                 "mine": sum(bool(actor.member and j.assignee_id == actor.member.id) for j in jobs), "team": sum(bool(actor.team and j.team == actor.team) for j in jobs), "done": count(m.Job, m.Job.done_at >= a, m.Job.kind != "feedback")},
        "lists": {"total": len(runs), "done": sum(bool(r.done_at) for r, _ in runs), "late": sum(not r.done_at and r.due_at < core.now() for r, _ in runs)},
        "bookings": {"today": count(m.Booking, m.Booking.start_at >= a, m.Booking.start_at < b, m.Booking.status.in_(core.BUSY)), "pending": count(m.Booking, m.Booking.status == "pending", m.Booking.end_at > core.now())} if on["bookings"] else None,
        "lines": {"waiting": count(m.Ticket, m.Ticket.status == "waiting"), "open": count(m.Line, m.Line.open.is_(True))} if on["queues"] else None,
        "visitors": {"inside": count(m.Visit, m.Visit.status == "inside"), "waiting": count(m.Visit, m.Visit.status == "waiting"), "expected": count(m.Visit, m.Visit.status == "expected", m.Visit.expected_at >= a, m.Visit.expected_at < b)} if on["visitors"] else None,
        "permits": {"requested": count(m.Permit, m.Permit.status == "requested"), "active": count(m.Permit, m.Permit.status == "active")} if on["permits"] else None,
        "found": count(m.FoundItem, m.FoundItem.status == "kept"), "on_duty": count(m.Member, m.Member.on_duty.is_(True)), "mark": core.work_mark(actor.fid, actor.key),
    }


def _mean(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


@router.get("/report")
def report(days: int = 7, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    days = min(max(days, 1), 366)
    _, config = core.load_config(actor.facility, db)
    tz = core.zone(config)
    end = core.today(tz)
    since, _ = core.day_bounds(end - dt.timedelta(days=days - 1), tz)
    before = since - dt.timedelta(days=days)

    def figures(a, b):
        jobs = db.query(m.Job).filter(m.Job.facility_id == actor.fid, m.Job.kind != "feedback", m.Job.created_at >= a, m.Job.created_at < b).all()
        done = [j for j in jobs if j.status == "done"]
        timed = [j for j in jobs if j.due_at and (j.done_at or j.due_at < core.now()) and j.status != "cancelled"]
        rated = [r for (r,) in db.query(m.Job.rating).filter(m.Job.facility_id == actor.fid, m.Job.rating.isnot(None), m.Job.done_at >= a, m.Job.done_at < b).all()]
        tickets = db.query(m.Ticket).filter(m.Ticket.facility_id == actor.fid, m.Ticket.created_at >= a, m.Ticket.created_at < b).all()
        books = db.query(m.Booking.status).filter(m.Booking.facility_id == actor.fid, m.Booking.start_at >= a, m.Booking.start_at < b).all()
        runs = db.query(m.ChecklistRun.done_at).filter(m.ChecklistRun.facility_id == actor.fid, m.ChecklistRun.due_at >= a, m.ChecklistRun.due_at < min(b, core.now())).all()
        return jobs, {
            "jobs": len(jobs), "done": len(done), "on_time": round(100 * sum(bool(j.done_at and j.done_at <= j.due_at) for j in timed) / len(timed)) if timed else None,
            "respond_minutes": _mean([(j.accepted_at - j.created_at).total_seconds() / 60 for j in jobs if j.accepted_at]), "finish_minutes": _mean([(j.done_at - j.created_at).total_seconds() / 60 for j in done if j.done_at]),
            "rating": _mean(rated), "ratings": len(rated), "incidents": sum(j.kind == "incident" for j in jobs), "served": sum(t.status == "done" for t in tickets), "gave_up": sum(t.status in ("left", "noshow") for t in tickets),
            "wait_minutes": _mean([(t.called_at - t.created_at).total_seconds() / 60 for t in tickets if t.called_at]), "bookings": sum(s in core.BUSY + ("noshow",) for (s,) in books), "noshows": sum(s == "noshow" for (s,) in books),
            "visitors": db.query(func.count(m.Visit.id)).filter(m.Visit.facility_id == actor.fid, m.Visit.in_at >= a, m.Visit.in_at < b).scalar(), "checks": round(100 * sum(d is not None for (d,) in runs) / len(runs)) if runs else None}

    jobs, now_figures = figures(since, core.now() + dt.timedelta(days=1))
    _, was = figures(before, since)
    spare = {"lost": "Lost items", "incident": "Incidents", "task": "Tasks", "tenant": "Shop requests"}

    def by(key):
        count = {}
        for j in jobs:
            name = getattr(j, key) or (spare.get(j.kind) if key == "category" else None) or "Other"
            count[name] = count.get(name, 0) + 1
        return [{"name": k, "count": c} for k, c in sorted(count.items(), key=lambda x: -x[1])[:8]]

    daily = {(end - dt.timedelta(days=i)).isoformat(): 0 for i in range(min(days, 31))}
    hours = [0] * 24
    for j in jobs:
        local = core.to_local(j.created_at, tz)
        hours[local.hour] += 1
        if local.date().isoformat() in daily:
            daily[local.date().isoformat()] += 1
    words = [{"text": j.detail or j.title, "at": core.iso(j.created_at), "type": j.category or "Suggestion"} for j in db.query(m.Job).filter(m.Job.facility_id == actor.fid, m.Job.kind == "feedback").order_by(m.Job.id.desc()).limit(10).all()]
    return {"days": days, "now": now_figures, "before": was, "by_category": by("category"), "by_team": by("team"), "by_place": [x for x in by("place_text") if x["name"] != "Other"],
            "daily": [{"day": d, "count": c} for d, c in sorted(daily.items())], "hours": hours, "feedback": words}


def _safe(value):
    """A cell that starts like a formula would run when the file is opened in Excel."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/export/{what}")
def export(what: Literal["jobs", "bookings", "visitors", "lines", "checks", "permits", "emergencies"], days: int = 30, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    since, tz = core.now() - dt.timedelta(days=min(max(days, 1), 730)), _tz(actor, db)
    t = lambda v: core.to_local(v, tz).strftime("%Y-%m-%d %H:%M") if v else ""
    get = lambda model, when: db.query(model).filter(model.facility_id == actor.fid, when >= since).order_by(model.id).limit(50000).all()
    if what == "jobs":
        names = dict(db.query(m.Member.id, m.Member.name).filter(m.Member.facility_id == actor.fid).all())
        head = ["Number", "Kind", "Category", "Title", "Detail", "Place", "Priority", "Status", "Team", "Given to", "From", "Created", "Accepted", "Deadline", "Finished", "Rating"]
        rows = [[j.number, j.kind, j.category, j.title, j.detail, j.place_text, j.priority, j.status, j.team, names.get(j.assignee_id, ""), j.source, t(j.created_at), t(j.accepted_at), t(j.due_at), t(j.done_at), j.rating] for j in get(m.Job, m.Job.created_at)]
    elif what == "bookings":
        names = dict(db.query(m.Resource.id, m.Resource.name).filter(m.Resource.facility_id == actor.fid).all())
        head, rows = ["What", "Start", "End", "Name", "Contact", "People", "Status", "Note"], [[names.get(b.resource_id), t(b.start_at), t(b.end_at), b.name, b.contact, b.people, b.status, b.note] for b in get(m.Booking, m.Booking.start_at)]
    elif what == "visitors":
        head, rows = ["Name", "Company", "Contact", "Host", "Purpose", "Status", "In", "Out"], [[v.name, v.company, v.contact, v.host, v.purpose, v.status, t(v.in_at), t(v.out_at)] for v in get(m.Visit, m.Visit.created_at)]
    elif what == "lines":
        names = dict(db.query(m.Line.id, m.Line.name).filter(m.Line.facility_id == actor.fid).all())
        head, rows = ["Line", "Number", "Status", "Counter", "Served by", "Joined", "Called", "Finished"], [[names.get(x.line_id), x.label, x.status, x.counter, x.served_by, t(x.created_at), t(x.called_at), t(x.done_at)] for x in get(m.Ticket, m.Ticket.created_at)]
    elif what == "checks":
        names = dict(db.query(m.Checklist.id, m.Checklist.name).filter(m.Checklist.facility_id == actor.fid).all())
        head, rows = ["Checklist", "Day", "Due", "Finished", "Item", "Result", "Checked by", "Job"], [[names.get(r.checklist_id), r.day, t(r.due_at), t(r.done_at), i["t"], {"ok": "OK", "problem": "Problem"}.get(i["s"], "Not checked"), i["by"], i.get("job")] for r in get(m.ChecklistRun, m.ChecklistRun.due_at) for i in json.loads(r.items_json)]
    elif what == "permits":
        head, rows = ["Number", "Kind", "Company", "Person", "Contact", "Place", "Work", "Start", "End", "Insured until", "Status", "Decided by", "Note"], [[p.number, p.kind, p.company, p.person, p.contact, p.place_text, p.work, t(p.start_at), t(p.end_at), p.insured_until, p.status, p.decided_by, p.note] for p in get(m.Permit, m.Permit.created_at)]
    else:
        head, rows = ["Alert", "Drill", "Time", "Who", "Entry", "Text"], []
        for e in get(m.Emergency, m.Emergency.started_at):
            for x in db.query(m.EmergencyEvent).filter(m.EmergencyEvent.emergency_id == e.id).order_by(m.EmergencyEvent.id).all():
                rows.append([e.kind, "Yes" if e.drill else "No", t(x.at), x.who, x.kind, x.text])
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(head)
    w.writerows([[_safe(c) for c in r] for r in rows])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{actor.facility.slug}-{what}.csv"'})
