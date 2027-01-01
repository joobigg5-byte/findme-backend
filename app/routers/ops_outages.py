"""
"Something ran out, or stopped": told in two taps, one problem however many people
tell us, and everybody hears when it is back.
"""
import datetime as dt
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .. import door_models as d, ops_core as core, ops_models as m
from ..auth import limiter
from ..database import get_db
from ..ops_core import Actor, get_crew
from .ops_guest import Contact, job_view, opened
from .ops_doors import LIVE, may_see_entry, phase, stay_by_code

guest = APIRouter(prefix="/facilities/{facility_id}/ops/guest", tags=["get-me, outages"])
work = APIRouter(prefix="/facilities/{facility_id}/ops/work", tags=["get-me, outages"])

FIX, CLEAN, IT = ("Maintenance", "Host", "Family"), ("Housekeeping", "Cleaning", "Host", "Family"), ("IT", "Maintenance", "Host", "Family")
# what the whole building shares: {key: (name, teams, {level: words})}
SHARED = {
    "water": ("Water", FIX, {"low": "is running low", "out": "is out", "bad": "is dirty or smells"}), "hot": ("Hot water", FIX, {"low": "is not hot enough", "out": "is out"}), "power": ("Power", FIX, {"low": "comes and goes", "out": "is out", "bad": "is out in some places"}),
    "internet": ("Internet", IT, {"low": "is slow", "out": "is out"}), "gas": ("Gas", FIX, {"low": "is running low", "out": "is out", "bad": "smell"}), "climate": ("Heating or cooling", FIX, {"low": "is too weak", "out": "is out"}),
    "lift": ("The lift", FIX, {"low": "is slow or noisy", "out": "has stopped", "bad": "has someone stuck inside"}), "drink": ("Drinking water", CLEAN, {"low": "is running low", "out": "is finished"}),
}
# what is wrong in one spot: {key: (words, teams, priority)}
LOCAL = {"paper": ("No toilet paper or soap", CLEAN, "normal"), "leak": ("Water leak", FIX, "high"), "toilet": ("Toilet is blocked", FIX, "high"), "light": ("Light is broken", FIX, "normal"), "waste": ("Rubbish is full", CLEAN, "normal"), "pests": ("Insects or rats", CLEAN, "high"),
         "smell": ("Bad smell", CLEAN, "normal"), "noise": ("Noise", ("Security", "Front desk", "Host"), "high"), "parking": ("Parking problem", ("Security", "Front desk", "Host"), "normal")}
DANGER = {("gas", "bad"), ("lift", "bad")}
WORSE = {"low": 1, "bad": 2, "out": 3}


def words(o) -> str:
    name, _, levels = SHARED[o.what]
    return f"{name} {levels.get(o.level, 'has a problem')}"


def team_of(config: dict, wanted: tuple) -> str:
    return next((t for t in wanted if t in config["teams"]), config["teams"][0])


def over(o: d.Outage) -> bool:
    return bool(o.fixed_at or (o.planned and o.until_at and o.until_at <= core.now()))


def live(db: Session, facility_id: int, *more) -> list:
    rows = db.query(d.Outage).filter(d.Outage.facility_id == facility_id, d.Outage.fixed_at.is_(None), *more).order_by(d.Outage.from_at).all()
    return [o for o in rows if not over(o)]


def public_view(o: d.Outage) -> dict:
    return {"id": o.id, "what": o.what, "level": o.level, "title": words(o), "place": o.place or "", "planned": o.planned, "from_at": core.iso(o.from_at), "until_at": core.iso(o.until_at), "note": o.note or ""}


def known(db: Session, facility_id: int) -> list:
    """For everybody: only what the team has confirmed, so a prank stays between the prankster and the team."""
    return [public_view(o) for o in live(db, facility_id, d.Outage.known_at.isnot(None))]


def report_view(db: Session, r: d.Report) -> dict:
    o = db.get(d.Outage, r.outage_id)
    n = db.query(func.count(d.Report.id)).filter(d.Report.outage_id == o.id).scalar()
    return {"type": "report", "code": r.code, "title": words(o), "status": "fixed" if over(o) else "known" if o.known_at else "sent", "place": r.place or "", "text": r.text or "", "photo": core.photo_ref(r.photo_id), "others": n - 1, "note": o.note or "", "until_at": core.iso(o.until_at),
            "fixed_at": core.iso(o.fixed_at), "at": core.iso(r.at), "danger": (o.what, r.level) in DANGER}


def sum_up(db: Session, o: d.Outage) -> str:
    rows = db.query(d.Report).filter(d.Report.outage_id == o.id).order_by(d.Report.id.desc()).limit(25).all()
    n = db.query(func.count(d.Report.id)).filter(d.Report.outage_id == o.id).scalar()
    said = [" · ".join(x for x in (r.place, r.text, r.name) if x) for r in rows]
    return "\n".join([f"{n} {'person has' if n == 1 else 'people have'} told us."] + [x for x in said if x])[:4000]


class ReportIn(BaseModel):
    what: Literal[tuple(SHARED) + tuple(LOCAL)]
    level: Literal["low", "out", "bad"] = "out"
    place: str = Field("", max_length=160)
    text: str = Field("", max_length=1000)
    name: str = Field("", max_length=120)
    contact: str = Contact
    photo: Optional[str] = Field(None, max_length=60)
    stay: str = Field("", max_length=40)


def tell_us(db: Session, facility, config: dict, p: ReportIn) -> tuple:
    """-> (what they see, alerts)"""
    stay, name, contact, place = None, p.name.strip(), p.contact.strip(), p.place.strip()
    if p.stay:
        stay, door = stay_by_code(db, facility.id, p.stay)
        if phase(stay) == "over":
            raise HTTPException(409, "This stay has ended")
        name, contact, place = stay.name, stay.contact or "", door.name + (f", {place}" if place else "")
    photo = core.photo_from_ref(db, facility.id, p.photo)
    if p.what in LOCAL:
        title, teams, priority = LOCAL[p.what]
        team = team_of(config, teams)
        job = core.make_job(db, facility, config, kind="request", title=(f"{title}: {place}" if place else title)[:200], detail=p.text.strip() or title, source="visitor", by_name=name, contact=contact, team=team, priority=priority, place_text=place, photo_id=photo, stay_id=stay.id if stay else None)
        return job_view(db, job), [(core.team_keys(db, facility, team, managers=job.priority == "urgent"), core.job_alert(job, f"New: job {job.number}"))]
    if p.level not in SHARED[p.what][2]:
        raise HTTPException(422, "Choose what is wrong")
    row = core.ensure_config(facility, db, lock=True)  # a hundred people at once still make one problem
    del row
    # someone stuck in the lift is never filed under "the lift is slow"
    danger = (p.what, p.level) in DANGER
    o = next((x for x in live(db, facility.id, d.Outage.what == p.what, d.Outage.planned.is_(False)) if ((x.what, x.level) in DANGER) == danger), None)
    told, team = [], team_of(config, SHARED[p.what][1])
    if not o:
        o = core.add(db, d.Outage(facility_id=facility.id, what=p.what, level=p.level, from_at=core.now()))
        job = core.make_job(db, facility, config, kind="incident" if danger else "request", title=words(o), detail=p.text.strip() or words(o), source="staff", by_name=name or "Visitors", contact=contact, team=team, priority="urgent" if danger else "high" if p.level != "low" else "normal", place_text=place, photo_id=photo)
        o.job_id, fresh, worse = job.id, True, False
    else:
        job, fresh, worse = db.get(m.Job, o.job_id) if o.job_id else None, False, WORSE[p.level] > WORSE[o.level]
        if worse:
            o.level = p.level
    r = core.add(db, d.Report(facility_id=facility.id, outage_id=o.id, level=p.level, place=place, text=p.text.strip(), name=name, contact=contact, photo_id=photo, stay_id=stay.id if stay else None, code=core.new_code()))
    n = db.query(func.count(d.Report.id)).filter(d.Report.outage_id == o.id).scalar()
    if job:
        job.detail = sum_up(db, o)
        if worse:
            job.title = words(o)
            if job.priority == "normal":
                job.priority = "high"
                job.due_at = core.now() + dt.timedelta(minutes=config["minutes"]["high"])
    if fresh:
        told.append((core.team_keys(db, facility, team, managers=True), core.job_alert(job, f"{'URGENT' if job.priority == 'urgent' else 'New'}: {words(o)}")))
    elif worse or danger or n in (3, 10, 25, 50, 100, 250, 500, 1000):
        told.append((core.team_keys(db, facility, team, managers=True), {"title": words(o), "body": f"{n} people have told us", "link": f"outage={o.id}", "tag": f"out{o.id}", "urgent": danger}))
    return report_view(db, r), told


@guest.post("/reports", status_code=201)
@limiter.limit("20/minute")
def report(request: Request, facility_id: int, payload: ReportIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db, "requests")
    out, told = tell_us(db, facility, config, payload)
    db.commit()
    core.touch(facility_id)
    for keys, alert in told:
        background.add_task(core.send_alerts, facility_id, keys, **alert)
    return out


@guest.post("/reports/{code}/again", status_code=201)
@limiter.limit("20/minute")
def still_broken(request: Request, facility_id: int, code: str, background: BackgroundTasks, db: Session = Depends(get_db)):
    """We said it is back. It isn't, for them."""
    facility, config = opened(facility_id, db, "requests")
    r = core.by_code(db, d.Report, facility_id, code)
    o = db.get(d.Outage, r.outage_id)
    if not over(o):
        raise HTTPException(409, "We are still working on it")
    out, told = tell_us(db, facility, config, ReportIn(what=o.what, level=r.level, place=r.place or "", text="It still isn't working here. " + (r.text or "")[:900], name=r.name or "", contact=r.contact or ""))
    db.commit()
    core.touch(facility_id)
    for keys, alert in told:
        background.add_task(core.send_alerts, facility_id, keys, **alert)
    return out


# ---------- The team ----------

def team_view(db: Session, o: d.Outage, full: bool = False) -> dict:
    n = db.query(func.count(d.Report.id)).filter(d.Report.outage_id == o.id).scalar()
    job = db.get(m.Job, o.job_id) if o.job_id else None
    out = {**public_view(o), "people": n, "known": bool(o.known_at), "fixed_at": core.iso(o.fixed_at), "over": over(o), "job": {"id": job.id, "number": job.number, "status": job.status} if job else None, "by": o.by_name or ""}
    if full:
        rows = db.query(d.Report).filter(d.Report.outage_id == o.id).order_by(d.Report.id.desc()).limit(300).all()
        out["reports"] = [{"id": r.id, "place": r.place or "", "text": r.text or "", "name": r.name or "", "contact": r.contact or "", "level": r.level, "photo": core.photo_ref(r.photo_id), "at": core.iso(r.at)} for r in rows]
    return out


def get_teller(actor: Actor = Depends(get_crew)) -> Actor:
    if not (may_see_entry(actor) or actor.role == "lead" or actor.team in ("Maintenance", "IT")):
        raise HTTPException(403, "The front desk, maintenance or a manager does this")
    return actor


@work.get("/outages")
def outages(past: bool = False, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    if past:
        rows = db.query(d.Outage).filter(d.Outage.facility_id == actor.fid, or_(d.Outage.fixed_at.isnot(None), d.Outage.planned.is_(True))).order_by(d.Outage.id.desc()).limit(200).all()
        return [team_view(db, o) for o in rows if over(o)]
    return [team_view(db, o) for o in live(db, actor.fid)]


@work.get("/outages/{outage_id}")
def outage(outage_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    return team_view(db, core.get_row(db, d.Outage, actor.fid, outage_id), True)


class TellIn(BaseModel):
    note: str = Field("", max_length=500)
    until_at: Optional[dt.datetime] = None


class PlanIn(TellIn):
    what: Literal[tuple(SHARED)]
    level: Literal["low", "out", "bad"] = "out"
    place: str = Field("", max_length=160)
    from_at: Optional[dt.datetime] = None  # empty: now


def _utc(v):
    return v.astimezone(dt.timezone.utc).replace(tzinfo=None) if v and v.tzinfo else v


def everyone(db: Session, o: d.Outage) -> list:
    """Who wants to hear: those who told us, and everybody who stays or lives here now."""
    t = core.now()
    codes = [c for (c,) in db.query(d.Report.code).filter(d.Report.outage_id == o.id).all()]
    codes += [c for (c,) in db.query(d.Stay.code).filter(d.Stay.facility_id == o.facility_id, d.Stay.status.in_(LIVE), d.Stay.from_at <= t, or_(d.Stay.until_at.is_(None), d.Stay.until_at > t)).all()]
    return [f"c{c}" for c in codes]


def _say(db: Session, background, facility_id: int, o: d.Outage, title: str, body: str):
    keys = everyone(db, o)
    db.commit()
    core.touch(facility_id, guest=True)
    for i in range(0, len(keys), 200):
        background.add_task(core.send_alerts, facility_id, keys[i:i + 200], title, body, "q=outages", f"out{o.id}")


@work.post("/outages", status_code=201)
def announce(payload: PlanIn, background: BackgroundTasks, actor: Actor = Depends(get_teller), db: Session = Depends(get_db)):
    """Water off on Tuesday from ten to twelve. Said before, nobody has to ask."""
    a, b = _utc(payload.from_at) or core.now(), _utc(payload.until_at)
    if payload.level not in SHARED[payload.what][2]:
        raise HTTPException(422, "Choose what is wrong")
    planned = a > core.now() + dt.timedelta(minutes=2)
    if b and b <= max(a, core.now()) or (planned and not b):
        raise HTTPException(422, "When will it be back?")
    o = core.add(db, d.Outage(facility_id=actor.fid, what=payload.what, level=payload.level, place=payload.place.strip(), planned=planned, from_at=a, until_at=b, note=payload.note.strip(), known_at=core.now(), by_name=actor.name))
    out, tz = team_view(db, o), core.zone(core.load_config(actor.facility, db)[1])
    when = f"{core.to_local(a, tz):%d %b, %H:%M}" + (f" to {core.to_local(b, tz):%H:%M}" if b else "") if planned else f"Back at about {core.to_local(b, tz):%H:%M}" if b else ""
    _say(db, background, actor.fid, o, f"Planned: {SHARED[o.what][0]} off" if planned else words(o), " · ".join(x for x in (when, o.note) if x))
    return out


@work.post("/outages/{outage_id}/tell")
def tell_everyone(outage_id: int, payload: TellIn, background: BackgroundTasks, actor: Actor = Depends(get_teller), db: Session = Depends(get_db)):
    o = core.get_row(db, d.Outage, actor.fid, outage_id, lock=True)
    if over(o):
        raise HTTPException(409, "This is fixed already")
    o.note, o.until_at, o.known_at, o.by_name = payload.note.strip(), _utc(payload.until_at), o.known_at or core.now(), actor.name
    if o.until_at and o.until_at <= core.now():
        raise HTTPException(422, "Choose a later time")
    tz = core.zone(core.load_config(actor.facility, db)[1])
    out = team_view(db, o)
    _say(db, background, actor.fid, o, f"We know: {words(o)}", " · ".join(x for x in (f"Back at about {core.to_local(o.until_at, tz):%H:%M}" if o.until_at else "", o.note) if x) or "We are working on it")
    return out


def fixed(db: Session, o: d.Outage, who: str):
    o.fixed_at, o.by_name = core.now(), who


def job_finished(db: Session, facility_id: int, job_id: int, who: str) -> list:
    """Called when a job is done: whoever told us about it hears too. -> [(keys, alert)]"""
    out = []
    for o in db.query(d.Outage).filter(d.Outage.facility_id == facility_id, d.Outage.job_id == job_id, d.Outage.fixed_at.is_(None)).all():
        fixed(db, o, who)
        out.append((everyone(db, o) if o.known_at else [f"c{c}" for (c,) in db.query(d.Report.code).filter(d.Report.outage_id == o.id).all()], {"title": f"{SHARED[o.what][0]}: it works again", "body": "Thank you for telling us", "link": "q=outages", "tag": f"out{o.id}"}))
    return out


@work.post("/outages/{outage_id}/fixed")
def mark_fixed(outage_id: int, background: BackgroundTasks, actor: Actor = Depends(get_teller), db: Session = Depends(get_db)):
    o = core.get_row(db, d.Outage, actor.fid, outage_id, lock=True)
    if over(o):
        raise HTTPException(409, "This is fixed already")
    job = db.get(m.Job, o.job_id) if o.job_id else None
    fixed(db, o, actor.name)
    if job and job.status in core.OPEN:
        job.status, job.done_at, job.accepted_at = "done", core.now(), job.accepted_at or core.now()
        core.job_event(db, job, actor.name, "Done", "status", public=True)
    out = team_view(db, o)
    if o.planned and o.from_at > core.now():
        _say(db, background, actor.fid, o, f"Called off: {SHARED[o.what][0]} stays on", "The planned work is not happening")
    else:
        _say(db, background, actor.fid, o, f"{SHARED[o.what][0]}: it works again", "Thank you for your patience")
    return out


def export(db: Session, fid: int, since, t) -> tuple:
    people = dict(db.query(d.Report.outage_id, func.count(d.Report.id)).filter(d.Report.facility_id == fid).group_by(d.Report.outage_id).all())
    rows = db.query(d.Outage).filter(d.Outage.facility_id == fid, d.Outage.from_at >= since).order_by(d.Outage.from_at).all()
    end = lambda o: o.fixed_at or (o.until_at if over(o) else None)
    return ["What", "Where", "Planned", "Started", "Back", "Hours", "People who told us", "What was said"], [[words(o), o.place or "Whole building", "yes" if o.planned else "no", t(o.from_at), t(end(o)) if end(o) else "", round((end(o) - o.from_at).total_seconds() / 3600, 1) if end(o) else "", people.get(o.id, 0), o.note] for o in rows]
