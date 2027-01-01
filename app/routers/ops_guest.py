"""
Get-Me for visitors. No account: each request, booking, ticket or visit
comes back with a private code, and only that code opens it again.
"""
import datetime as dt
import json
import re
from typing import List, Literal, Optional

from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import door_models as d, ops_core as core, ops_models as m
from ..auth import limiter
from ..database import get_db

# Limits are per internet address, and a full waiting hall can share one Wi-Fi address.
router = APIRouter(prefix="/facilities/{facility_id}/ops/guest", tags=["get-me, visitors"])

Name = Field("", max_length=120)
Contact = Field("", max_length=160)


def opened(facility_id: int, db: Session, module: str = ""):
    """The facility and its settings, if it uses Get-Me operations (and this part of it)."""
    facility = core.find_facility(facility_id, db)
    _, config = core.load_config(facility, db)
    if not config["on"] or (module and not config["modules"].get(module)):
        raise HTTPException(404, "This building hasn't switched that on")
    return facility, config


@router.get("")
def overview(facility_id: int, db: Session = Depends(get_db)):
    facility = core.find_facility(facility_id, db)
    _, config = core.load_config(facility, db)
    if not config["on"]:
        return {"on": False}
    on = config["modules"]
    out = {
        "on": True, "modules": on, "timezone": config["timezone"], "links": config["links"], "ask_contact": config["ask_contact"],
        "emergency_number": config["emergency_number"], "visitor_rules": config["visitor_rules"], "keep_days": config["keep_days"],
        "categories": [{"name": c["name"], "icon": c["icon"]} for c in config["categories"]] if on["requests"] else [],
        "resources": [], "lines": [], "emergency": core.live_emergency(facility_id), "mark": core.marks(facility_id)["guest"], "outages": [],
    }
    from .ops_outages import known  # it builds on this file
    out["outages"] = known(db, facility_id)
    if on["bookings"]:
        rows = db.query(m.Resource).filter(m.Resource.facility_id == facility_id, m.Resource.active.is_(True)).order_by(m.Resource.name).all()
        out["resources"] = [{"id": r.id, "name": r.name, "kind": r.kind, "place_id": r.place_id, "info": r.info or "", "minutes": r.minutes,
                             "seats": r.seats, "ahead_days": r.ahead_days, "approval": r.approval,
                             "days": [int(d) for d, h in json.loads(r.hours_json).items() if h]} for r in rows]
    if on["queues"]:
        rows = db.query(m.Line).filter(m.Line.facility_id == facility_id, m.Line.active.is_(True)).order_by(m.Line.name).all()
        out["lines"] = [{"id": l.id, "name": l.name, "info": l.info or "", "open": l.open, "place_id": l.place_id, **core.line_state(db, l)} for l in rows]
    return out


@router.get("/pulse")
def pulse(facility_id: int):
    """Asked every few seconds by open phones; answered without the database."""
    return {"mark": core.marks(facility_id)["guest"], "emergency": core.live_emergency(facility_id)}


@router.post("/photo", status_code=201)
@limiter.limit("60/minute")
async def add_photo(request: Request, facility_id: int, db: Session = Depends(get_db)):
    facility, _ = opened(facility_id, db)
    content = await core.read_photo(request)
    recent = db.query(func.count(m.OpsFile.id)).filter(m.OpsFile.facility_id == facility_id, m.OpsFile.created_at > core.now() - dt.timedelta(hours=1)).scalar()
    if recent >= 300:
        raise HTTPException(429, "Too many pictures just now. Send your request without one.")
    row = core.add(db, m.OpsFile(facility_id=facility_id, mime=core.image_type(content), content=content))
    db.commit()
    return {"photo": core.photo_ref(row.id)}


def picture(row: m.OpsFile, wanted: str = "") -> Response:
    headers = {"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"}
    if row.mime.startswith(("audio/", "video/")):  # iPhones only play what can be sent in parts
        headers["Accept-Ranges"], size = "bytes", len(row.content)
        part = re.match(r"^bytes=(\d*)-(\d*)$", wanted or "")
        if part and any(part.groups()):
            a, b = part.groups()
            first, last = (int(a), min(int(b or size - 1), size - 1)) if a else (max(0, size - int(b)), size - 1)
            if first > last:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            return Response(row.content[first:last + 1], 206, media_type=row.mime, headers={**headers, "Content-Range": f"bytes {first}-{last}/{size}"})
    elif not row.mime.startswith("image/"):  # documents are saved, never opened inside our own page
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(row.name or 'file')}"
    return Response(row.content, media_type=row.mime, headers=headers)


# ---------- Requests ----------

class JobIn(BaseModel):
    kind: Literal["request", "incident", "lost", "feedback"] = "request"
    category: str = Field("", max_length=60)
    text: str = Field(..., min_length=1, max_length=2000)
    place_id: Optional[int] = None
    place_text: str = Field("", max_length=160)
    name: str = Name
    contact: str = Contact
    photo: Optional[str] = Field(None, max_length=60)


def job_view(db: Session, job: m.Job) -> dict:
    events = db.query(m.JobEvent).filter(m.JobEvent.job_id == job.id, m.JobEvent.public.is_(True)).order_by(m.JobEvent.id).all()
    return {"type": "job", "code": job.code, "number": job.number, "kind": job.kind, "title": job.title, "detail": job.detail or "", "category": job.category or "",
            "place": job.place_text or "", "status": job.status, "at": core.iso(job.created_at), "due_at": core.iso(job.due_at), "done_at": core.iso(job.done_at),
            "rating": job.rating, "photo": core.photo_ref(job.photo_id),
            "events": [{"at": core.iso(e.at), "who": e.who or "", "kind": e.kind, "text": e.text or "", "photo": core.photo_ref(e.photo_id)} for e in events]}


@router.post("/jobs", status_code=201)
@limiter.limit("60/minute")
def send_job(request: Request, facility_id: int, payload: JobIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    module = {"lost": "lost", "feedback": "feedback"}.get(payload.kind, "requests")
    facility, config = opened(facility_id, db, module)
    recent = db.query(func.count(m.Job.id)).filter(m.Job.facility_id == facility_id, m.Job.source == "visitor", m.Job.created_at > core.now() - dt.timedelta(hours=1)).scalar()
    if recent >= 400:
        raise HTTPException(429, "The team is getting a lot of requests. Please go to the front desk.")
    place = core.check_place(db, facility_id, payload.place_id)
    text = payload.text.strip()
    if not text:
        raise HTTPException(422, "Say what you need")
    first = text.splitlines()[0]
    title = payload.category if payload.kind == "request" and payload.category else {"lost": "Lost: ", "feedback": ""}.get(payload.kind, "") + (first if len(first) <= 90 else first[:87] + "...")
    data = dict(kind=payload.kind, category=payload.category, title=title[:200], detail=text, source="visitor", by_name=payload.name.strip(), contact=payload.contact.strip(),
                place_id=payload.place_id, place_text=place.name if place else payload.place_text.strip(), photo_id=core.photo_from_ref(db, facility_id, payload.photo))
    if payload.kind == "lost":
        data["team"] = "Front desk" if "Front desk" in config["teams"] else config["teams"][0]
    if payload.kind == "feedback":
        data["team"] = "Management" if "Management" in config["teams"] else config["teams"][0]
    job = core.make_job(db, facility, config, **data)
    keys = core.team_keys(db, facility, job.team, managers=job.priority == "urgent")
    alert = core.job_alert(job, f"{'URGENT' if job.priority == 'urgent' else 'New'}: job {job.number}")
    out = job_view(db, job)
    out["urgent"] = job.priority == "urgent"
    db.commit()
    core.touch(facility_id)
    if job.kind != "feedback":
        background.add_task(core.send_alerts, facility_id, keys, **alert)
    return out


@router.get("/jobs/{code}")
def see_job(facility_id: int, code: str, db: Session = Depends(get_db)):
    return job_view(db, core.by_code(db, m.Job, facility_id, code))


class ReplyIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)


@router.post("/jobs/{code}/reply")
@limiter.limit("20/minute")
def reply(request: Request, facility_id: int, code: str, payload: ReplyIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    job = core.by_code(db, m.Job, facility_id, code)
    if db.query(func.count(m.JobEvent.id)).filter(m.JobEvent.job_id == job.id).scalar() > 200:
        raise HTTPException(429, "This conversation is full. Please go to the front desk.")
    core.job_event(db, job, job.by_name or "Visitor", payload.text.strip(), public=True)
    if job.status in ("done", "cancelled"):  # still not right: open it again
        job.status, job.done_at, job.escalated_at = "new", None, None
        _, config = core.load_config(core.find_facility(facility_id, db), db)
        job.due_at = core.now() + dt.timedelta(minutes=config["minutes"][job.priority])
        core.job_event(db, job, "Get-Me", "Opened again", "status", public=True)
    facility = core.find_facility(facility_id, db)
    keys = [f"m{job.assignee_id}"] if job.assignee_id else core.team_keys(db, facility, job.team, managers=False)
    alert = core.job_alert(job, f"Visitor replied: job {job.number}")
    out = job_view(db, job)
    db.commit()
    core.touch(facility_id)
    background.add_task(core.send_alerts, facility_id, keys, **alert)
    return out


class RateIn(BaseModel):
    stars: int = Field(..., ge=1, le=5)
    note: str = Field("", max_length=500)


@router.post("/jobs/{code}/rate")
@limiter.limit("20/minute")
def rate(request: Request, facility_id: int, code: str, payload: RateIn, db: Session = Depends(get_db)):
    job = core.by_code(db, m.Job, facility_id, code)
    if job.status != "done":
        raise HTTPException(409, "You can rate this when it is done")
    job.rating, job.rating_note = payload.stars, payload.note
    db.commit()
    core.touch(facility_id)
    return job_view(db, job)


@router.get("/photo/{ref}")
def see_photo(request: Request, facility_id: int, ref: str, db: Session = Depends(get_db)):
    """The reference is signed and is only ever given to people allowed to see the picture."""
    return picture(core.get_row(db, m.OpsFile, facility_id, core.photo_from_ref(db, facility_id, ref)), request.headers.get("range", ""))


# ---------- Bookings ----------

def booking_view(b: m.Booking, r: m.Resource) -> dict:
    return {"type": "booking", "code": b.code, "resource": r.name, "resource_id": r.id, "place_id": r.place_id, "start_at": core.iso(b.start_at), "end_at": core.iso(b.end_at),
            "name": b.name, "people": b.people, "note": b.note or "", "status": b.status, "at": core.iso(b.created_at)}


@router.get("/resources/{resource_id}/slots")
def slots(facility_id: int, resource_id: int, day: dt.date, db: Session = Depends(get_db)):
    _, config = opened(facility_id, db, "bookings")
    r = core.get_row(db, m.Resource, facility_id, resource_id)
    tz = core.zone(config)
    if not r.active or not 0 <= (day - core.today(tz)).days <= r.ahead_days:
        return {"slots": []}
    t = core.now()
    return {"slots": [{"at": core.iso(a), "label": local.strftime("%H:%M"), "left": left if a > t else 0, "past": a <= t} for local, a, b, left in core.slots_for(db, r, day, tz)]}


class BookingIn(BaseModel):
    start_at: dt.datetime
    name: str = Field(..., min_length=1, max_length=120)
    contact: str = Contact
    people: int = Field(1, ge=1, le=1000)
    note: str = Field("", max_length=1000)


def book(db: Session, facility, config, resource_id: int, payload: BookingIn, by_staff: bool = False) -> tuple:
    # Locking the resource makes two people after the last place take turns.
    r = core.get_row(db, m.Resource, facility.id, resource_id, lock=True)
    tz = core.zone(config)
    start = payload.start_at
    start = start.astimezone(dt.timezone.utc).replace(tzinfo=None) if start.tzinfo else start
    day = core.to_local(start, tz).date()
    if not r.active or not 0 <= (day - core.today(tz)).days <= r.ahead_days:
        raise HTTPException(409, "That day can't be booked")
    if payload.people > r.seats:
        raise HTTPException(409, f"This takes up to {r.seats} people")
    slot = next((s for s in core.slots_for(db, r, day, tz) if s[1] == start), None)
    if not slot or (start <= core.now() and not by_staff):
        raise HTTPException(409, "That time isn't available")
    if slot[3] < 1:
        raise HTTPException(409, "Someone just took that time. Please pick another.")
    b = core.add(db, m.Booking(facility_id=facility.id, resource_id=r.id, start_at=slot[1], end_at=slot[2], name=payload.name.strip(), contact=payload.contact.strip(), people=payload.people,
                               note=payload.note.strip(), status="pending" if r.approval and not by_staff else "confirmed", code=core.new_code()))
    return b, r


@router.post("/resources/{resource_id}/book", status_code=201)
@limiter.limit("60/minute")
def add_booking(request: Request, facility_id: int, resource_id: int, payload: BookingIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db, "bookings")
    if not payload.name.strip():
        raise HTTPException(422, "Add your name")
    b, r = book(db, facility, config, resource_id, payload)
    out = booking_view(b, r)
    keys = core.team_keys(db, facility, "Front desk")
    when = core.to_local(b.start_at, core.zone(config)).strftime("%a %d %b, %H:%M")
    db.commit()
    core.touch(facility_id, guest=True)
    background.add_task(core.send_alerts, facility_id, keys, "Booking to approve" if b.status == "pending" else "New booking", f"{r.name} · {when} · {b.name}", "desk=bookings", f"b{b.id}")
    return out


@router.get("/bookings/{code}")
def see_booking(facility_id: int, code: str, db: Session = Depends(get_db)):
    b = core.by_code(db, m.Booking, facility_id, code)
    return booking_view(b, db.get(m.Resource, b.resource_id))


@router.post("/bookings/{code}/cancel")
@limiter.limit("20/minute")
def cancel_booking(request: Request, facility_id: int, code: str, db: Session = Depends(get_db)):
    b = core.by_code(db, m.Booking, facility_id, code, lock=True)
    if b.status in ("pending", "confirmed"):
        b.status = "cancelled"
    out = booking_view(b, db.get(m.Resource, b.resource_id))
    db.commit()
    core.touch(facility_id, guest=True)
    return out


# ---------- Waiting lines ----------

def ticket_view(db: Session, t: m.Ticket) -> dict:
    line = db.get(m.Line, t.line_id)
    ahead, minutes = 0, 0
    if t.status == "waiting":
        ahead = db.query(m.Ticket).filter(m.Ticket.line_id == t.line_id, m.Ticket.status == "waiting", m.Ticket.id < t.id).count()
        counters = db.query(m.Ticket).filter(m.Ticket.line_id == t.line_id, m.Ticket.status == "called").count()
        minutes = core.wait_minutes(line, ahead + (1 if counters else 0), counters)
    return {"type": "ticket", "code": t.code, "label": t.label, "line": line.name, "line_id": line.id, "place_id": line.place_id, "status": t.status, "counter": t.counter or "",
            "ahead": ahead, "minutes": minutes, "at": core.iso(t.created_at), "called_at": core.iso(t.called_at)}


class JoinIn(BaseModel):
    name: str = Name


def take_ticket(db: Session, facility_id: int, config: dict, line_id: int, name: str, by_staff: bool = False) -> m.Ticket:
    line = core.get_row(db, m.Line, facility_id, line_id, lock=True)
    if not line.active or not (line.open or by_staff):
        raise HTTPException(409, "This line is closed at the moment")
    day = core.today(core.zone(config))
    if line.day != day:
        line.day, line.last_no = day, 0
    line.last_no += 1
    return core.add(db, m.Ticket(facility_id=facility_id, line_id=line.id, label=f"{line.prefix}{line.last_no:02d}", name=name.strip(), code=core.new_code()))


@router.post("/lines/{line_id}/join", status_code=201)
@limiter.limit("150/minute")
def join_line(request: Request, facility_id: int, line_id: int, payload: JoinIn, db: Session = Depends(get_db)):
    _, config = opened(facility_id, db, "queues")
    t = take_ticket(db, facility_id, config, line_id, payload.name)
    out = ticket_view(db, t)
    db.commit()
    core.touch(facility_id, guest=True)
    return out


@router.get("/tickets/{code}")
def see_ticket(facility_id: int, code: str, db: Session = Depends(get_db)):
    return ticket_view(db, core.by_code(db, m.Ticket, facility_id, code))


@router.post("/tickets/{code}/leave")
@limiter.limit("90/minute")
def leave_line(request: Request, facility_id: int, code: str, db: Session = Depends(get_db)):
    t = core.by_code(db, m.Ticket, facility_id, code, lock=True)
    if t.status == "waiting":
        t.status, t.done_at = "left", core.now()
    out = ticket_view(db, t)
    db.commit()
    core.touch(facility_id, guest=True)
    return out


@router.get("/board")
def board(facility_id: int, db: Session = Depends(get_db)):
    """For the screen in a waiting room: numbers only, never names."""
    facility, _ = opened(facility_id, db, "queues")
    called = db.query(m.Ticket).filter(m.Ticket.facility_id == facility_id, m.Ticket.called_at > core.now() - dt.timedelta(hours=3), m.Ticket.status.in_(("called", "done"))).order_by(m.Ticket.called_at.desc()).limit(8).all()
    names = dict(db.query(m.Line.id, m.Line.name).filter(m.Line.facility_id == facility_id).all())
    lines = db.query(m.Line).filter(m.Line.facility_id == facility_id, m.Line.active.is_(True), m.Line.open.is_(True)).order_by(m.Line.name).all()
    return {"called": [{"label": t.label, "counter": t.counter or "", "line": names.get(t.line_id, ""), "at": core.iso(t.called_at), "now": t.status == "called"} for t in called],
            "lines": [{"name": l.name, **core.line_state(db, l)} for l in lines], "mark": core.marks(facility_id)["guest"]}


# ---------- Visiting someone ----------

def visit_view(v: m.Visit) -> dict:
    return {"type": "visit", "code": v.code, "name": v.name, "company": v.company or "", "host": v.host or "", "purpose": v.purpose or "", "status": v.status, "place_id": v.place_id,
            "expected_at": core.iso(v.expected_at), "plate": v.plate or "", "in_at": core.iso(v.in_at), "out_at": core.iso(v.out_at), "at": core.iso(v.created_at)}


class VisitIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    company: str = Field("", max_length=120)
    contact: str = Contact
    host: str = Field("", max_length=120)
    purpose: str = Field("", max_length=300)
    plate: str = Field("", max_length=20)
    agreed: bool = False


@router.post("/visits", status_code=201)
@limiter.limit("90/minute")
def sign_in(request: Request, facility_id: int, payload: VisitIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db, "visitors")
    if config["visitor_rules"] and not payload.agreed:
        raise HTTPException(422, "Please read and accept the visitor rules")
    v = core.add(db, m.Visit(facility_id=facility_id, name=payload.name.strip(), company=payload.company.strip(), contact=payload.contact.strip(), host=payload.host.strip(),
                             purpose=payload.purpose.strip(), plate=payload.plate.strip().upper(), status="waiting", in_at=core.now(), code=core.new_code(), by_name="Visitor"))
    host = db.query(m.Member).filter(m.Member.facility_id == facility_id, m.Member.active.is_(True), func.lower(m.Member.name) == v.host.lower()).first() if v.host else None
    if host:
        v.host_member_id = host.id
    keys = core.team_keys(db, facility, "Front desk", managers=False) + ([f"m{host.id}"] if host else [])
    out, body = visit_view(v), f"{v.name}{', ' + v.company if v.company else ''}{' for ' + v.host if v.host else ''}"
    db.commit()
    core.touch(facility_id)
    background.add_task(core.send_alerts, facility_id, keys, "Visitor at the door", body, "desk=visitors", f"v{v.id}")
    return out


@router.get("/visits/{code}")
def see_visit(facility_id: int, code: str, db: Session = Depends(get_db)):
    return visit_view(core.by_code(db, m.Visit, facility_id, code))


@router.post("/visits/{code}/{step}")
@limiter.limit("90/minute")
def visit_step(request: Request, facility_id: int, code: str, step: Literal["here", "out"], background: BackgroundTasks, db: Session = Depends(get_db)):
    """An invited guest says "I'm here", or a visitor signs out."""
    v = core.by_code(db, m.Visit, facility_id, code, lock=True)
    told = []
    if step == "here" and v.status == "expected":
        v.status, v.in_at = "waiting", core.now()
        told = core.team_keys(db, core.find_facility(facility_id, db), "Front desk", managers=False) + ([f"m{v.host_member_id}"] if v.host_member_id else [])
    elif step == "out" and v.status in ("inside", "waiting"):
        v.status, v.out_at = "left", core.now()
    out, who = visit_view(v), v.name
    db.commit()
    core.touch(facility_id)
    background.add_task(core.send_alerts, facility_id, told, "Your visitor is here", who, "desk=visitors", f"v{v.id}")
    return out


# ---------- Contractors ----------

PERMIT_KINDS = ("Hot work", "Work at height", "Electrical", "Confined space", "Plumbing", "Fit-out", "Delivery out of hours", "Event set-up", "Other")


def permit_view(p: m.Permit) -> dict:
    return {"type": "permit", "code": p.code, "number": p.number, "kind": p.kind, "company": p.company, "person": p.person, "work": p.work, "place": p.place_text or "",
            "start_at": core.iso(p.start_at), "end_at": core.iso(p.end_at), "status": p.status, "note": p.note or "", "decided_by": p.decided_by or "", "at": core.iso(p.created_at)}


class PermitIn(BaseModel):
    kind: Literal[PERMIT_KINDS]
    company: str = Field(..., min_length=1, max_length=160)
    person: str = Field(..., min_length=1, max_length=120)
    contact: str = Field(..., min_length=3, max_length=160)
    place_id: Optional[int] = None
    place_text: str = Field("", max_length=160)
    work: str = Field(..., min_length=3, max_length=3000)
    start_at: dt.datetime
    end_at: dt.datetime
    insured_until: Optional[dt.date] = None
    safety: str = Field("", max_length=3000)


def plain(value: dt.datetime) -> dt.datetime:
    return value.astimezone(dt.timezone.utc).replace(tzinfo=None) if value.tzinfo else value


@router.post("/permits", status_code=201)
@limiter.limit("10/minute")
def ask_permit(request: Request, facility_id: int, payload: PermitIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db, "permits")
    start, end = plain(payload.start_at), plain(payload.end_at)
    if end <= start or end < core.now() or end - start > dt.timedelta(days=60):
        raise HTTPException(422, "Check the start and finish times")
    place = core.check_place(db, facility_id, payload.place_id)
    row = core.ensure_config(facility, db, lock=True)
    row.job_no += 1
    data = payload.model_dump(exclude={"start_at", "end_at", "place_text"})
    p = core.add(db, m.Permit(facility_id=facility_id, number=row.job_no, code=core.new_code(), start_at=start, end_at=end, place_text=place.name if place else payload.place_text.strip(), **data))
    out, body = permit_view(p), f"{p.kind} · {p.company}"
    keys = core.team_keys(db, facility, roles=("manager",))
    db.commit()
    core.touch(facility_id)
    background.add_task(core.send_alerts, facility_id, keys, "Permit to approve", body, f"permit={p.id}", f"p{p.id}")
    return out


@router.get("/permits/{code}")
def see_permit(facility_id: int, code: str, db: Session = Depends(get_db)):
    return permit_view(core.by_code(db, m.Permit, facility_id, code))


# ---------- Everything this phone has asked for ----------

class Mine(BaseModel):
    codes: List[str] = Field(..., max_length=60)


def letter_view(r: m.Record) -> dict:
    """What the sender of a letter may know: where it is, not who is handling it or what was said about it."""
    return {"type": "letter", "code": r.code, "number": r.number, "title": r.subject, "status": {"open": "working"}.get(r.status, "done"), "with": r.with_team or "", "at": core.iso(r.created_at), "done_at": core.iso(r.closed_at)}


def knock_view(k: d.Knock, door: d.Door) -> dict:
    """What the person at the door sees."""
    return {"type": "knock", "code": k.code, "title": f"At {door.name}", "what": k.what, "text": k.text or "", "status": "answered" if k.replied_at else "rung", "reply": k.reply or "", "at": core.iso(k.created_at), "replied_at": core.iso(k.replied_at)}


def parcel_view(p: d.Parcel) -> dict:
    """What the person it is for sees. The number is theirs to show when they collect it."""
    return {"type": "parcel", "code": p.code, "number": p.number, "title": p.what, "carrier": p.carrier or "", "kept_at": p.kept_at or "", "status": p.status, "pin": p.pin if p.status == "waiting" else "", "photo": core.photo_ref(p.photo_id),
            "at": core.iso(p.created_at), "given_at": core.iso(p.given_at), "given_to": p.given_to or ""}


@router.post("/mine")
@limiter.limit("1500/minute")
def mine(request: Request, facility_id: int, payload: Mine, db: Session = Depends(get_db)):
    codes, out = [c for c in payload.codes if 10 <= len(c) <= 40], []
    if not codes:
        return {"items": []}
    pick = lambda model: db.query(model).filter(model.facility_id == facility_id, model.code.in_(codes)).all()
    out += [job_view(db, j) for j in pick(m.Job)]
    out += [booking_view(b, db.get(m.Resource, b.resource_id)) for b in pick(m.Booking)]
    out += [ticket_view(db, t) for t in pick(m.Ticket)]
    visits = pick(m.Visit)
    wifi = []
    if any(v.status == "inside" for v in visits):  # the office's guest Wi-Fi is for people who signed in, not for the wall
        for g in db.query(d.DoorGuide).filter(d.DoorGuide.facility_id == facility_id, d.DoorGuide.kind.in_(("office", "gate"))).all():
            wifi += [c for c in json.loads(g.data).get("cards", []) if c["k"] == "wifi"]
    out += [{**visit_view(v), "wifi": wifi if v.status == "inside" else []} for v in visits]
    out += [permit_view(p) for p in pick(m.Permit)]
    out += [letter_view(r) for r in pick(m.Record)]
    out += [knock_view(k, db.get(d.Door, k.door_id)) for k in pick(d.Knock)]
    out += [parcel_view(p) for p in pick(d.Parcel)]
    from .ops_outages import report_view  # it builds on this file
    out += [report_view(db, r) for r in pick(d.Report)]
    return {"items": sorted(out, key=lambda x: x["at"], reverse=True)}


# ---------- Alerts on this phone ----------

class PushIn(BaseModel):
    endpoint: str = Field(..., max_length=700)
    p256dh: str = Field(..., min_length=20, max_length=200)
    auth: str = Field(..., min_length=8, max_length=60)


def save_sub(db: Session, facility_id: int, who_key: str, payload: PushIn):
    if not core.push_host_ok(payload.endpoint):
        raise HTTPException(422, "This browser's alert service isn't supported")
    row = db.query(m.PushSub).filter(m.PushSub.endpoint == payload.endpoint).first()
    if not row:
        row = m.PushSub(endpoint=payload.endpoint)
        db.add(row)
    row.facility_id, row.who_key, row.p256dh, row.auth = facility_id, who_key, payload.p256dh, payload.auth
    db.commit()


@router.get("/push-key")
def push_key(facility_id: int, db: Session = Depends(get_db)):
    core.find_facility(facility_id, db)
    return {"key": core.vapid_keys(db)[1]}


@router.post("/push/{code}", status_code=204)
@limiter.limit("150/minute")
def follow(request: Request, facility_id: int, code: str, payload: PushIn, db: Session = Depends(get_db)):
    """Tells this phone when a request moves on, or a number is called."""
    for model in (m.Job, m.Ticket, m.Booking, m.Visit, m.Permit, m.Record, d.Stay, d.Knock, d.Parcel, d.Report):
        if db.query(model.id).filter(model.facility_id == facility_id, model.code == code).first():
            return save_sub(db, facility_id, f"c{code}", payload)
    raise HTTPException(404, "Not found")
