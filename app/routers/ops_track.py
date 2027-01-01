"""
Know who has it, where it is, and when it was last checked:
things that are lent and come back, rounds with a code at each point, parcels.
"""
import datetime as dt
import json
import secrets
import time
from typing import List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import door_models as d, models, ops_core as core, ops_models as m
from ..database import SessionLocal, get_db
from ..ops_core import Actor, get_boss, get_crew

router = APIRouter(prefix="/facilities/{facility_id}/ops/work", tags=["get-me, tracking"])
_next = {}  # facility id -> when something is next due, so a quiet building never wakes the database


def plain(value):
    return value.astimezone(dt.timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value


def changed(facility_id: int):
    _next.pop(facility_id, None)
    core.touch(facility_id)


# ---------- Take and return ----------

def loan_view(x: d.Loan, a: m.Asset) -> dict:
    return {"id": x.id, "asset_id": a.id, "asset": a.name, "tag": a.tag or "", "to": x.to_name, "contact": x.contact or "", "out_at": core.iso(x.out_at), "due_at": core.iso(x.due_at), "back_at": core.iso(x.back_at), "out_by": x.out_by or "", "back_by": x.back_by or "",
            "note": x.note or "", "back_note": x.back_note or "", "late": bool(not x.back_at and x.due_at and x.due_at < core.now())}


def open_loans(db: Session, facility_id: int) -> dict:
    return {x.asset_id: x for x in db.query(d.Loan).filter(d.Loan.facility_id == facility_id, d.Loan.back_at.is_(None)).all()}


@router.get("/loans")
def loans(past: bool = False, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    q = db.query(d.Loan, m.Asset).join(m.Asset, m.Asset.id == d.Loan.asset_id).filter(d.Loan.facility_id == actor.fid)
    q = q.filter(d.Loan.back_at.isnot(None)).order_by(d.Loan.back_at.desc()).limit(200) if past else q.filter(d.Loan.back_at.is_(None)).order_by(d.Loan.due_at.is_(None), d.Loan.due_at)
    return [loan_view(x, a) for x, a in q.all()]


class OutIn(BaseModel):
    to_name: str = Field("", max_length=160)  # empty: I take it myself
    to_key: str = Field("", max_length=20)
    contact: str = Field("", max_length=160)
    due_at: Optional[dt.datetime] = None
    note: str = Field("", max_length=500)


@router.post("/assets/{asset_id}/out", status_code=201)
def hand_out(asset_id: int, payload: OutIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    a = core.get_row(db, m.Asset, actor.fid, asset_id, lock=True)
    if a.status == "gone" or not a.lend:
        raise HTTPException(409, "This isn't lent out")
    busy = open_loans(db, actor.fid).get(a.id)
    if busy:
        raise HTTPException(409, f"{busy.to_name} has it. Take it back first.")
    name, key, due = payload.to_name.strip(), "", plain(payload.due_at)
    if payload.to_key.startswith("m") and payload.to_key[1:].isdigit():
        person = core.get_row(db, m.Member, actor.fid, int(payload.to_key[1:]))
        name, key = person.name, f"m{person.id}"
    if not name:
        name, key = actor.name, actor.key
    if due and due <= core.now():
        raise HTTPException(422, "Choose a later time for bringing it back")
    try:
        x = core.add(db, d.Loan(facility_id=actor.fid, asset_id=a.id, to_name=name, to_key=key, contact=payload.contact.strip(), due_at=due, note=payload.note.strip(), out_by=actor.name, out_key=actor.key))
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Someone else has just taken it")
    db.add(m.AssetEvent(facility_id=actor.fid, asset_id=a.id, who=actor.name, kind="moved", text=f"Taken by {name}" + (f". {payload.note.strip()}" if payload.note.strip() else "")))
    out = loan_view(x, a)
    db.commit()
    changed(actor.fid)
    if key and key != actor.key:
        background.add_task(core.send_alerts, actor.fid, [key], f"You have: {a.name}", "Handed out by " + actor.name, f"asset={a.id}", f"loan{x.id}")
    return out


class HereIn(BaseModel):
    place_id: Optional[int] = None
    place_text: str = Field("", max_length=160)
    note: str = Field("", max_length=500)
    broken: bool = False


def _put(db: Session, actor: Actor, a: m.Asset, payload: HereIn) -> str:
    place = core.check_place(db, actor.fid, payload.place_id)
    if place or payload.place_text.strip():
        a.place_id, a.place_text = payload.place_id, "" if place else payload.place_text.strip()
    return place.name if place else payload.place_text.strip()


@router.post("/assets/{asset_id}/back")
def take_back(asset_id: int, payload: HereIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    a = core.get_row(db, m.Asset, actor.fid, asset_id, lock=True)
    x = open_loans(db, actor.fid).get(a.id)
    if not x:
        raise HTTPException(409, "Nobody has it at the moment")
    where, told = _put(db, actor, a, payload), None
    x.back_at, x.back_by, x.back_note = core.now(), actor.name, payload.note.strip()
    text = f"Brought back by {x.to_name}" + (f", now at {where}" if where else "") + (f". {x.back_note}" if x.back_note else "")
    if payload.broken and a.status != "broken":
        a.status = "broken"
        _, config = core.load_config(actor.facility, db)
        team = a.team or ("Maintenance" if "Maintenance" in config["teams"] else config["teams"][0])
        j = core.make_job(db, actor.facility, config, kind="task", title=f"Broken: {a.name}"[:200], detail=x.back_note or f"Came back broken from {x.to_name}", team=team, priority="normal", source="staff", by_name=actor.name, place_id=a.place_id, place_text=where)
        text += f" (job {j.number})"
        told = (core.team_keys(db, actor.facility, team, managers=False), core.job_alert(j, f"New: job {j.number}"))
    db.add(m.AssetEvent(facility_id=actor.fid, asset_id=a.id, who=actor.name, kind="broken" if told else "moved", text=text[:1000]))
    out = loan_view(x, a)
    db.commit()
    changed(actor.fid)
    if told:
        background.add_task(core.send_alerts, actor.fid, told[0], **told[1])
    return out


@router.post("/assets/{asset_id}/here", status_code=204)
def it_is_here(asset_id: int, payload: HereIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """Whoever scans the sticker says where the thing stands now."""
    a = core.get_row(db, m.Asset, actor.fid, asset_id, lock=True)
    where = _put(db, actor, a, payload)
    if not where:
        raise HTTPException(422, "Where is it?")
    db.add(m.AssetEvent(facility_id=actor.fid, asset_id=a.id, who=actor.name, kind="moved", text=f"Seen at {where}"))
    db.commit()
    core.touch(actor.fid)


class ManyIn(BaseModel):
    names: List[str] = Field(..., min_length=1, max_length=300)
    kind: str = Field("", max_length=60)
    kept_at: str = Field("", max_length=160)


@router.post("/assets/many", status_code=201)
def add_many_assets(payload: ManyIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    have = {n.lower() for (n,) in db.query(m.Asset.name).filter(m.Asset.facility_id == actor.fid, m.Asset.status != "gone").all()}
    new = [n for n in dict.fromkeys(x.strip()[:160] for x in payload.names) if n and n.lower() not in have]
    for n in new:
        a = core.add(db, m.Asset(facility_id=actor.fid, name=n, kind=payload.kind.strip(), place_text=payload.kept_at.strip(), lend=True))
        db.add(m.AssetEvent(facility_id=actor.fid, asset_id=a.id, who=actor.name, kind="note", text="Added"))
    db.commit()
    core.touch(actor.fid)
    return {"added": len(new)}


# ---------- Rounds ----------

EARLY = dt.timedelta(minutes=30)


class RoundIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=160)
    team: str = Field("", max_length=60)
    points: List[str] = Field(..., min_length=1, max_length=100)
    days: List[int] = Field([0, 1, 2, 3, 4, 5, 6], max_length=7)
    times: List[str] = Field([], max_length=24)
    minutes: int = Field(60, ge=5, le=720)
    active: bool = True


def _points(db: Session, round_id: int) -> list:
    return db.query(d.RoundPoint).filter(d.RoundPoint.round_id == round_id, d.RoundPoint.active.is_(True)).order_by(d.RoundPoint.pos, d.RoundPoint.id).all()


def slots(r: d.Round, day: dt.date, tz) -> list:
    """-> [(start, end)] in UTC for one day."""
    if not r.active or day.weekday() not in json.loads(r.days_json):
        return []
    out = [core.to_utc(dt.datetime.combine(day, dt.time.fromisoformat(t)), tz) for t in json.loads(r.times_json)]
    began = (r.created_at or core.now()) - dt.timedelta(hours=1)  # nobody misses a round that did not exist yet
    return [(a, a + dt.timedelta(minutes=r.minutes)) for a in sorted(out) if a >= began]


def walk_for(walks: list, start, end):
    """The best walk that began in time for this slot."""
    mine = [w for w in walks if start - EARLY <= w.start_at <= end]
    return min(mine, key=lambda w: (w.done_at is None, w.start_at)) if mine else None


def slot_state(w, start, end, t) -> str:
    return "done" if w and w.done_at else "part" if w and t > end else "walking" if w else "missed" if t > end else "due" if t >= start else "later"


@router.get("/rounds")
def rounds(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    tz, t = core.zone(core.load_config(actor.facility, db)[1]), core.now()
    today, out = core.today(tz), []
    for r in db.query(d.Round).filter(d.Round.facility_id == actor.fid).order_by(d.Round.active.desc(), d.Round.name).all():
        if not actor.boss and (not r.active or (r.team and r.team != actor.team)):
            continue
        pts = _points(db, r.id)
        walks = db.query(d.Walk).filter(d.Walk.round_id == r.id, d.Walk.start_at > core.day_bounds(today, tz)[0] - dt.timedelta(hours=1)).order_by(d.Walk.start_at).all()
        plan = [{"at": core.iso(a), "until": core.iso(b), "state": slot_state(w, a, b, t), "who": w.who if w else ""} for a, b in slots(r, today, tz) for w in [walk_for(walks, a, b)]]
        out.append({"id": r.id, "name": r.name, "team": r.team or "", "days": json.loads(r.days_json), "times": json.loads(r.times_json), "minutes": r.minutes, "active": r.active, "today": plan,
                    "points": [{"id": p.id, "name": p.name, **({"code": p.code} if actor.boss else {})} for p in pts]})  # a guard who could open the codes at home would prove nothing
    return out


def _save_round(db: Session, actor: Actor, r: d.Round, payload: RoundIn):
    for t in payload.times:
        try:
            dt.time.fromisoformat(t)
        except ValueError:
            raise HTTPException(422, f"Write {t} as a time, like 22:00")
    if any(not 0 <= x <= 6 for x in payload.days):
        raise HTTPException(422, "Choose the days again")
    r.name, r.team, r.minutes, r.active = payload.name.strip(), payload.team, payload.minutes, payload.active
    r.days_json, r.times_json = json.dumps(sorted(set(payload.days))), json.dumps(sorted(set(payload.times)))
    core.add(db, r)
    old = {p.name.lower(): p for p in db.query(d.RoundPoint).filter(d.RoundPoint.round_id == r.id).all()}
    names = list(dict.fromkeys(x.strip()[:160] for x in payload.points if x.strip()))
    if not names:
        raise HTTPException(422, "Write down at least one point")
    for p in old.values():
        p.active = False
    for i, n in enumerate(names):  # a point that keeps its name keeps its printed code
        p = old.get(n.lower()) or d.RoundPoint(facility_id=actor.fid, round_id=r.id, code=core.new_code())
        p.name, p.pos, p.active = n, i, True
        db.add(p)
    db.commit()
    changed(actor.fid)


@router.post("/rounds", status_code=201)
def add_round(payload: RoundIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    r = d.Round(facility_id=actor.fid)
    _save_round(db, actor, r, payload)
    return {"id": r.id}


@router.put("/rounds/{round_id}", status_code=204)
def edit_round(round_id: int, payload: RoundIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    _save_round(db, actor, core.get_row(db, d.Round, actor.fid, round_id), payload)


@router.get("/rounds/{round_id}/walks")
def walks(round_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """The last walks with every point, and for managers the rounds nobody walked."""
    r = core.get_row(db, d.Round, actor.fid, round_id)
    tz, t = core.zone(core.load_config(actor.facility, db)[1]), core.now()
    names = dict(db.query(d.RoundPoint.id, d.RoundPoint.name).filter(d.RoundPoint.round_id == r.id).all())
    count = len(_points(db, r.id))
    rows = db.query(d.Walk).filter(d.Walk.round_id == r.id).order_by(d.Walk.id.desc()).limit(60).all()
    marks = {}
    for x in db.query(d.WalkMark).filter(d.WalkMark.walk_id.in_([w.id for w in rows])).order_by(d.WalkMark.at).all():
        marks.setdefault(x.walk_id, []).append({"point": names.get(x.point_id, ""), "at": core.iso(x.at), "note": x.note or "", "job": x.job_no})
    missed, today = [], core.today(tz)
    for back in range(7):
        for a, b in slots(r, today - dt.timedelta(days=back), tz):
            if b < t and slot_state(walk_for(rows, a, b), a, b, t) == "missed":
                missed.append(core.iso(a))
    return {"name": r.name, "count": count, "missed": sorted(missed, reverse=True), "walks": [{"id": w.id, "who": w.who, "start_at": core.iso(w.start_at), "done_at": core.iso(w.done_at), "marks": marks.get(w.id, [])} for w in rows]}


class MarkIn(BaseModel):
    note: str = Field("", max_length=500)
    problem: bool = False
    photo: Optional[str] = Field(None, max_length=60)


@router.post("/points/{code}")
def mark_point(code: str, payload: MarkIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """Scanning a point says: this person stood here, at this time. The time is ours, not the phone's."""
    p = core.by_code(db, d.RoundPoint, actor.fid, code)
    r = db.get(d.Round, p.round_id)
    if not p.active or not r.active:
        raise HTTPException(404, "This point is no longer used")
    core.get_row(db, d.Round, actor.fid, r.id, lock=True)  # two quick scans take turns
    t = core.now()
    w = db.query(d.Walk).filter(d.Walk.round_id == r.id, d.Walk.who_key == actor.key, d.Walk.done_at.is_(None), d.Walk.start_at > t - dt.timedelta(minutes=max(r.minutes, 60) + 30)).order_by(d.Walk.id.desc()).first()
    last = db.query(d.Walk).filter(d.Walk.round_id == r.id, d.Walk.who_key == actor.key).order_by(d.Walk.id.desc()).first()
    if not w and payload.problem and last and last.done_at and last.done_at > t - dt.timedelta(minutes=15):
        w = last  # the last point finished the round; its fault still belongs to it
    if not w:
        w = core.add(db, d.Walk(facility_id=actor.fid, round_id=r.id, who_key=actor.key, who=actor.name, start_at=t))
    x = db.query(d.WalkMark).filter(d.WalkMark.walk_id == w.id, d.WalkMark.point_id == p.id).first()
    again, told = bool(x), None
    if not x:
        x = core.add(db, d.WalkMark(facility_id=actor.fid, walk_id=w.id, point_id=p.id, at=t))
    if payload.note.strip():
        x.note = payload.note.strip()
    if payload.problem:
        _, config = core.load_config(actor.facility, db)
        team = "Maintenance" if "Maintenance" in config["teams"] else config["teams"][0]
        j = core.make_job(db, actor.facility, config, kind="task", title=f"{p.name}: {payload.note.strip() or 'problem found'}"[:200], detail=f"Found on the round {r.name}. {payload.note.strip()}", team=team, priority="high", source="staff", by_name=actor.name, place_text=p.name, photo_id=core.photo_from_ref(db, actor.fid, payload.photo))
        x.job_no, told = j.number, (core.team_keys(db, actor.facility, team, managers=True), core.job_alert(j, f"New: job {j.number}"))
    pts = _points(db, r.id)
    seen = {i for (i,) in db.query(d.WalkMark.point_id).filter(d.WalkMark.walk_id == w.id).all()}
    left = [q.name for q in pts if q.id not in seen]
    if not left and not w.done_at:
        w.done_at = t
    db.commit()
    changed(actor.fid)
    if told:
        background.add_task(core.send_alerts, actor.fid, [k for k in told[0] if k != actor.key], **told[1])
    return {"round": r.name, "round_id": r.id, "point": p.name, "at": core.iso(x.at), "again": again, "done": len(pts) - len(left), "of": len(pts), "left": left, "finished": not left, "job": x.job_no}


# ---------- Parcels ----------

class ParcelIn(BaseModel):
    what: str = Field("Parcel", min_length=1, max_length=60)
    for_name: str = Field("", max_length=160)
    member_id: Optional[int] = None
    stay_id: Optional[int] = None
    door_id: Optional[int] = None
    carrier: str = Field("", max_length=80)
    kept_at: str = Field("", max_length=160)
    note: str = Field("", max_length=500)
    photo: Optional[str] = Field(None, max_length=60)


def parcel_row(p: d.Parcel, doors: dict) -> dict:
    return {"id": p.id, "number": p.number, "what": p.what, "for": p.for_name, "door": doors.get(p.door_id, ""), "carrier": p.carrier or "", "kept_at": p.kept_at or "", "note": p.note or "", "photo": core.photo_ref(p.photo_id), "status": p.status, "told": bool(p.member_id or p.stay_id),
            "code": p.code, "given_to": p.given_to or "", "given_by": p.given_by or "", "given_at": core.iso(p.given_at), "by": p.by_name or "", "at": core.iso(p.created_at)}  # never the pick-up number: the receiver must say it


def _doors(db: Session, actor: Actor) -> dict:
    return dict(db.query(d.Door.id, d.Door.name).filter(d.Door.facility_id == actor.fid).all())


@router.get("/parcels")
def parcels(past: bool = False, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    q, names = db.query(d.Parcel).filter(d.Parcel.facility_id == actor.fid), _doors(db, actor)
    q = q.filter(d.Parcel.status != "waiting").order_by(d.Parcel.given_at.desc()).limit(200) if past else q.filter(d.Parcel.status == "waiting").order_by(d.Parcel.id)
    return [parcel_row(p, names) for p in q.all()]


@router.get("/parcels/people")
def parcel_people(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """Who a parcel can be for: the team, and everyone who stays or lives here now."""
    t = core.now()
    team = db.query(m.Member.id, m.Member.name, m.Member.team).filter(m.Member.facility_id == actor.fid, m.Member.active.is_(True)).order_by(m.Member.name).all()
    here = db.query(d.Stay, d.Door).join(d.Door, d.Door.id == d.Stay.door_id).filter(d.Stay.facility_id == actor.fid, d.Stay.status.in_(("booked", "ready", "in")), or_(d.Stay.until_at.is_(None), d.Stay.until_at > t)).order_by(d.Stay.name).all()
    return [{"key": f"s{s.id}", "name": f"{s.name}, {door.name}"} for s, door in here] + [{"key": f"m{i}", "name": f"{n}{', ' + tm if tm else ''}"} for i, n, tm in team]


@router.post("/parcels", status_code=201)
def add_parcel(payload: ParcelIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    name, door_id, told = payload.for_name.strip(), payload.door_id, None
    if payload.member_id:
        person = core.get_row(db, m.Member, actor.fid, payload.member_id)
        name = person.name
    if payload.stay_id:
        s = core.get_row(db, d.Stay, actor.fid, payload.stay_id)
        name, door_id = s.name, s.door_id
    if door_id:
        core.get_row(db, d.Door, actor.fid, door_id)
    if not name:
        raise HTTPException(422, "Who is it for?")
    row = core.ensure_config(actor.facility, db, lock=True)
    counters = json.loads(row.counters or "{}")
    counters["parcel"] = counters.get("parcel", 0) + 1
    row.counters = json.dumps(counters)
    p = core.add(db, d.Parcel(facility_id=actor.fid, number=counters["parcel"], what=payload.what.strip(), for_name=name, member_id=payload.member_id, stay_id=payload.stay_id, door_id=door_id, carrier=payload.carrier.strip(), kept_at=payload.kept_at.strip(), note=payload.note.strip(),
                              photo_id=core.photo_from_ref(db, actor.fid, payload.photo), code=core.new_code(), pin=f"{secrets.randbelow(10000):04d}", by_name=actor.name))
    if payload.member_id:
        told = ([f"m{payload.member_id}"], f"parcels={p.id}", f"Collect it with the number {p.pin}")
    elif payload.stay_id:
        told = ([f"c{s.code}"], f"stay={s.code}", "Open your page for the pick-up number")
    out = parcel_row(p, _doors(db, actor))
    db.commit()
    core.touch(actor.fid, guest=True)
    if told:
        background.add_task(core.send_alerts, actor.fid, told[0], f"{p.what} for you", told[2] + (f". {p.kept_at}" if p.kept_at else ""), told[1], f"p{p.id}")
    return out


@router.get("/parcels/mine")
def my_parcels(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    if not actor.member:
        return []
    return [{"number": p.number, "what": p.what, "pin": p.pin, "kept_at": p.kept_at or "", "at": core.iso(p.created_at)} for p in db.query(d.Parcel).filter(d.Parcel.facility_id == actor.fid, d.Parcel.member_id == actor.member.id, d.Parcel.status == "waiting").all()]


class GiveIn(BaseModel):
    to: str = Field("", max_length=160)
    pin: str = Field("", max_length=6)
    checked: bool = False  # no number: I looked at who they are
    back: bool = False  # returned to the sender


@router.post("/parcels/{parcel_id}/give")
def give_parcel(parcel_id: int, payload: GiveIn, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    p = core.get_row(db, d.Parcel, actor.fid, parcel_id, lock=True)
    if p.status != "waiting":
        raise HTTPException(409, f"It was given to {p.given_to or 'someone'} already")
    if not payload.back:
        key = f"parcel{p.id}"
        if payload.pin.strip():
            if not core.few_tries(key, 6, 900):
                raise HTTPException(429, "Too many wrong numbers. Check who they are instead.")
            if not secrets.compare_digest(payload.pin.strip(), p.pin):
                core.count_try(key)
                raise HTTPException(403, "That isn't the number for this one")
        elif not payload.checked or not payload.to.strip():
            raise HTTPException(422, "Ask for the pick-up number, or check who they are and write their name")
    p.status, p.given_by, p.given_at = "returned" if payload.back else "given", actor.name, core.now()
    p.given_to = payload.to.strip() or ("The sender" if payload.back else p.for_name)
    out = parcel_row(p, _doors(db, actor))
    db.commit()
    core.touch(actor.fid, guest=True)
    return out


# ---------- At a glance, in the background, and for Excel ----------

def glance(db: Session, actor: Actor, config: dict, tz) -> dict:
    t, today = core.now(), core.today(tz)
    a, b = core.day_bounds(today, tz)
    n = lambda model, *f: db.query(func.count(model.id)).filter(model.facility_id == actor.fid, *f).scalar()
    live = d.Stay.status.in_(("booked", "ready", "in"))
    out = {"out": n(d.Loan, d.Loan.back_at.is_(None)), "late": n(d.Loan, d.Loan.back_at.is_(None), d.Loan.due_at < t), "parcels": n(d.Parcel, d.Parcel.status == "waiting"), "doors": n(d.Door, d.Door.active.is_(True)),
           "here": n(d.Stay, live, d.Stay.from_at <= t, or_(d.Stay.until_at.is_(None), d.Stay.until_at > t)), "arriving": n(d.Stay, d.Stay.status.in_(("booked", "ready")), d.Stay.role == "guest", d.Stay.from_at >= a, d.Stay.from_at < b), "leaving": n(d.Stay, live, d.Stay.role == "guest", d.Stay.until_at >= t, d.Stay.until_at < b),
           "bells": n(d.Knock, d.Knock.replied_at.is_(None), d.Knock.created_at > t - dt.timedelta(hours=2)), "mine": n(d.Parcel, d.Parcel.status == "waiting", d.Parcel.member_id == actor.member.id) if actor.member else 0, "rounds": [0, 0, 0]}
    from .ops_inventory import waiting_doors
    counts, _, due = waiting_doors(db, actor.fid)
    out["inventory"] = [len(counts), len(due)]
    from .ops_outages import live as troubles
    open_now = troubles(db, actor.fid)
    out["outages"] = [len(open_now), len([o for o in open_now if not o.known_at])]
    for r in db.query(d.Round).filter(d.Round.facility_id == actor.fid, d.Round.active.is_(True)).all():
        if not actor.boss and r.team and r.team != actor.team:
            continue
        plan = slots(r, today, tz)
        rows = db.query(d.Walk).filter(d.Walk.round_id == r.id, d.Walk.start_at > a - dt.timedelta(hours=1)).all() if plan else []
        states = [slot_state(walk_for(rows, x, y), x, y, t) for x, y in plan]
        out["rounds"] = [out["rounds"][0] + states.count("done"), out["rounds"][1] + len(states), out["rounds"][2] + states.count("missed") + states.count("part")]
    return out


def check_track(facility_id: int):
    """Late things, rounds nobody walked, stays that ended. Sleeps until the next one is due."""
    if _next.get(facility_id, 0) > time.time():
        return
    db = SessionLocal()
    try:
        facility = db.query(models.Facility).filter(models.Facility.id == facility_id).first()
        row, config = core.load_config(facility, db) if facility else (None, None)
        if not row:
            _next[facility_id] = time.time() + 3600
            return
        from .ops_doors import finish
        tz, t, told, when = core.zone(config), core.now(), [], [core.now() + dt.timedelta(minutes=30)]
        bosses = lambda: core.team_keys(db, facility, roles=("manager",))
        q = db.query(d.Loan, m.Asset).join(m.Asset, m.Asset.id == d.Loan.asset_id).filter(d.Loan.facility_id == facility_id, d.Loan.back_at.is_(None), d.Loan.due_at.isnot(None), d.Loan.told_at.is_(None))
        for x, a in q.all():
            if x.due_at > t:
                when.append(x.due_at)
                continue
            x.told_at = t
            told.append(({x.to_key, x.out_key, *bosses()} if x.to_key else {x.out_key, *bosses()}, dict(title=f"Not back yet: {a.name}", body=f"{x.to_name} has it", link=f"asset={a.id}", tag=f"loan{x.id}")))
        today = core.today(tz)
        for r in db.query(d.Round).filter(d.Round.facility_id == facility_id, d.Round.active.is_(True)).all():
            for a, b in slots(r, today - dt.timedelta(days=1), tz) + slots(r, today, tz):
                if b > t:
                    when.append(b)
                elif b > t - dt.timedelta(hours=3) and core.iso(a) > (r.told_for or ""):
                    w = walk_for(db.query(d.Walk).filter(d.Walk.round_id == r.id, d.Walk.start_at >= a - EARLY, d.Walk.start_at <= b).all(), a, b)
                    r.told_for = core.iso(a)
                    if not w or not w.done_at:
                        told.append((set(bosses()), dict(title=f"Round {'not finished' if w else 'missed'}: {r.name}", body=f"{core.to_local(a, tz):%H:%M}" + (f", {w.who}" if w else ""), link="rounds=1", tag=f"round{r.id}")))
        for s, door in db.query(d.Stay, d.Door).join(d.Door, d.Door.id == d.Stay.door_id).filter(d.Stay.facility_id == facility_id, d.Stay.status.in_(("booked", "ready", "in")), d.Stay.until_at.isnot(None)).with_for_update(of=d.Stay, skip_locked=True).all():
            if s.until_at > t:
                when.append(s.until_at)
            elif s.status == "booked":  # never came
                s.status, s.entry = "out", ""
            else:
                told += [(set(k), a) for k, a in finish(db, facility, config, s, door, "Get-Me")]
        db.commit()
        _next[facility_id] = (min(when) - dt.datetime(1970, 1, 1)).total_seconds() + 1
        for keys, alert in told:
            core.send_alerts(facility_id, keys, **alert)
        if told:
            core.touch(facility_id)
    except IntegrityError:
        db.rollback()
    finally:
        db.close()


def export(db: Session, fid: int, what: str, since, t) -> tuple:
    """-> (headings, rows) for the office's downloads."""
    if what == "loans":
        rows = db.query(d.Loan, m.Asset).join(m.Asset, m.Asset.id == d.Loan.asset_id).filter(d.Loan.facility_id == fid, or_(d.Loan.back_at.is_(None), d.Loan.out_at >= since)).order_by(d.Loan.id).all()
        return ["Item", "Tag", "Taken by", "Contact", "Taken", "Due back", "Came back", "Given out by", "Taken back by", "Note", "Note on return"], [[a.name, a.tag, x.to_name, x.contact, t(x.out_at), t(x.due_at), t(x.back_at), x.out_by, x.back_by, x.note, x.back_note] for x, a in rows]
    if what == "rounds":
        rows = db.query(d.WalkMark, d.Walk, d.Round, d.RoundPoint).join(d.Walk, d.Walk.id == d.WalkMark.walk_id).join(d.Round, d.Round.id == d.Walk.round_id).join(d.RoundPoint, d.RoundPoint.id == d.WalkMark.point_id).filter(d.WalkMark.facility_id == fid, d.WalkMark.at >= since).order_by(d.WalkMark.id).all()
        return ["Round", "Walked by", "Started", "Finished", "Point", "Scanned", "Note", "Job"], [[r.name, w.who, t(w.start_at), t(w.done_at), p.name, t(x.at), x.note, x.job_no] for x, w, r, p in rows]
    if what == "parcels":
        rows = db.query(d.Parcel).filter(d.Parcel.facility_id == fid, d.Parcel.created_at >= since).order_by(d.Parcel.id).all()
        return ["Number", "What", "For", "Carrier", "Kept at", "Came in", "Taken in by", "Status", "Given to", "Given", "Given by"], [[p.number, p.what, p.for_name, p.carrier, p.kept_at, t(p.created_at), p.by_name, p.status, p.given_to, t(p.given_at), p.given_by] for p in rows]
    if what == "outages":
        from .ops_outages import export as out
        return out(db, fid, since, t)
    if what == "inventory":
        from .ops_inventory import export as things
        return things(db, fid, t)
    rows = db.query(d.Stay, d.Door).join(d.Door, d.Door.id == d.Stay.door_id).filter(d.Stay.facility_id == fid, or_(d.Stay.until_at.is_(None), d.Stay.until_at >= since)).order_by(d.Stay.from_at).all()
    return ["Door", "Name", "As", "People", "From", "Until", "Status", "Arrived", "Left", "Number plate", "Accepted the rules as"], [[door.name, s.name, s.role, s.people, t(s.from_at), t(s.until_at), s.status, t(s.in_at), t(s.out_at), s.plate, s.signed] for s, door in rows]
