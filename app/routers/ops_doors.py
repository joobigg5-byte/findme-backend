"""
Plaques next to doors: hotels, short stays, apartments, houses, offices, gyms, gates.

The code on the wall is public. Scanning it shows what everybody may know, and
lets a visitor ring, a courier leave word, or anyone report a fault. The way in,
the Wi-Fi and the house guide open only with the stay's own number or private
link, and the way in only while the stay lasts.
"""
import datetime as dt
import json
import re
import secrets
from typing import List, Literal, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .. import door_models as d, models, ops_core as core, ops_models as m
from ..auth import limiter
from ..database import get_db
from ..ops_core import Actor, get_boss, get_crew
from .ops_guest import Contact, job_view, knock_view, opened, parcel_view, visit_view

guest = APIRouter(prefix="/facilities/{facility_id}/ops/guest", tags=["get-me, doors"])
work = APIRouter(prefix="/facilities/{facility_id}/ops/work", tags=["get-me, doors"])

Kind = Literal[d.DOOR_KINDS]
LIVE = ("booked", "ready", "in")
LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # nothing that looks like something else
HOSTED = ("stay", "house")  # no front desk: the owner answers
ONLY_NOW = ("wifi", "entry")  # cards that open only while the stay lasts


def new_word() -> str:
    return "".join(secrets.choice(LETTERS) for _ in range(8))


def _ask(name, team):
    return {"n": name, "team": team}


START = {
    "hotel": {"asks": [_ask("Clean my room", "Housekeeping"), _ask("Towels or toiletries", "Housekeeping"), _ask("Extra pillows or blankets", "Housekeeping"), _ask("Air conditioning or heating", "Maintenance"), _ask("Lights or plumbing", "Maintenance"), _ask("Talk to the front desk", "Front desk")],
              "extras": [{"n": "Late check-out", "p": "", "x": ""}], "leave": ["I have my things, also from the safe", "The key or card is at the front desk"], "in_time": "15:00", "out_time": "11:00"},
    "stay": {"asks": [_ask("Help getting in", "Host"), _ask("Something doesn't work", "Host"), _ask("Something is missing", "Host"), _ask("A question for the host", "Host")], "extras": [{"n": "Late check-out", "p": "", "x": ""}],
             "leave": ["Windows and doors are closed", "Lights, water and air conditioning are off", "Rubbish is taken out", "The key is back where I found it"], "in_time": "15:00", "out_time": "11:00", "inventory": True},
    "flat": {"asks": [_ask("Repair in my home", "Maintenance"), _ask("Noise", "Security"), _ask("Parking", "Front desk"), _ask("Question for the management", "Management")], "passes": True, "inventory": True},
    "house": {"asks": [_ask("Message for the family", "Family"), _ask("Something doesn't work", "Family")], "leave": ["Doors and windows are closed", "Plants and animals are looked after"], "passes": True},
    "office": {"asks": [_ask("IT help", "IT"), _ask("Room set-up", "Facilities")], "passes": True},
    "gym": {"asks": [_ask("Machine is broken", "Maintenance"), _ask("Classes and trainers", "Trainers"), _ask("My membership", "Front desk")]},
    "gate": {"asks": [], "passes": True},
    "inside": {"asks": [_ask("Something doesn't work", ""), _ask("Something is missing", "")]},
}
EMPTY = {"cards": [], "asks": [], "menu": [], "menu_team": "", "extras": [], "leave": [], "in_time": "", "out_time": "", "rules": "", "sign": False, "phone": "", "pay_url": "", "passes": False, "knock": True, "inventory": False}


def guide_of(db: Session, facility_id: int, kind: str) -> dict:
    row = db.query(d.DoorGuide).filter(d.DoorGuide.facility_id == facility_id, d.DoorGuide.kind == kind).first()
    return {**EMPTY, **START.get(kind, {}), **(json.loads(row.data) if row else {})}


# ---------- What a guide is made of ----------

class Card(BaseModel):
    k: Literal["wifi", "entry", "parking", "rules", "howto", "waste", "delivery", "local", "emergency", "notice", "info"] = "info"
    t: str = Field(..., min_length=1, max_length=80)
    x: str = Field("", max_length=3000)
    lock: bool = True  # only for people with a stay
    ssid: str = Field("", max_length=64)
    key: str = Field("", max_length=64)
    photo: Optional[str] = Field(None, max_length=60)


class Item(BaseModel):
    n: str = Field(..., min_length=1, max_length=120)
    p: str = Field("", max_length=30)
    x: str = Field("", max_length=300)


class Ask(BaseModel):
    n: str = Field(..., min_length=1, max_length=60)
    team: str = Field("", max_length=60)


Time = Field(None, pattern=r"^(([01]\d|2[0-3]):[0-5]\d)?$")


class GuideIn(BaseModel):
    cards: Optional[List[Card]] = Field(None, max_length=40)
    asks: Optional[List[Ask]] = Field(None, max_length=24)
    menu: Optional[List[Item]] = Field(None, max_length=200)
    menu_team: Optional[str] = Field(None, max_length=60)
    extras: Optional[List[Item]] = Field(None, max_length=40)
    leave: Optional[List[str]] = Field(None, max_length=20)
    in_time: Optional[str] = Time
    out_time: Optional[str] = Time
    rules: Optional[str] = Field(None, max_length=6000)
    sign: Optional[bool] = None
    phone: Optional[str] = Field(None, max_length=40)
    pay_url: Optional[str] = Field(None, max_length=300)
    passes: Optional[bool] = None
    knock: Optional[bool] = None
    inventory: Optional[bool] = None  # the guest or tenant checks the list on arrival


def _keep_photos(db: Session, facility_id: int, cards: list) -> list:
    ids = [core.photo_from_ref(db, facility_id, c["photo"]) for c in cards if c.get("photo")]
    if ids:  # or the daily clean-up would take them for forgotten uploads
        db.query(m.OpsFile).filter(m.OpsFile.id.in_(ids)).update({"kept": True}, synchronize_session=False)
    for c in cards:
        if c["k"] in ONLY_NOW:
            c["lock"] = True  # never on the wall, whatever was ticked
    return cards


def _cards(db: Session, door: d.Door, guide: dict) -> list:
    return json.loads(door.cards_json or "[]") + guide["cards"]


# ---------- Anyone who scans ----------

def door_by_code(db: Session, facility_id: int, code: str) -> d.Door:
    door = core.by_code(db, d.Door, facility_id, code)
    if not door.active:
        raise HTTPException(404, "This plaque is no longer in use")
    return door


def current(db: Session, door: d.Door):
    """Who is behind this door at this moment."""
    t = core.now()
    return db.query(d.Stay).filter(d.Stay.door_id == door.id, d.Stay.status.in_(LIVE), d.Stay.from_at <= t, or_(d.Stay.until_at.is_(None), d.Stay.until_at > t)).all()


@guest.get("/doors/{code}")
def see_door(facility_id: int, code: str, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db)
    door = door_by_code(db, facility_id, code)
    guide, on = guide_of(db, facility_id, door.kind), config["modules"]
    cards = _cards(db, door, guide)
    return {"code": door.code, "name": door.name, "kind": door.kind, "place_id": door.place_id, "title": door.title or "", "cards": [c for c in cards if not c.get("lock")],
            "locked": bool([c for c in cards if c.get("lock")]) or door.kind in ("hotel", "stay", "flat", "house", "gym"), "knock": bool(guide["knock"]) and door.kind not in ("gym", "inside"), "asks": [a["n"] for a in guide["asks"]] if door.kind in ("office", "gym", "inside") else [],
            "report": on["requests"], "visitors": on["visitors"] and door.kind in ("office", "gate", "flat"), "bookings": on["bookings"] and door.kind in ("office", "gym"), "phone": guide["phone"] if door.kind in ("office", "gym", "gate") else "",
            "menu": guide["menu"] if door.kind == "gym" else [], "timezone": config["timezone"]}


class WordIn(BaseModel):
    word: str = Field(..., min_length=4, max_length=20)


@guest.post("/doors/{code}/open")
@limiter.limit("30/minute")
def open_door_page(request: Request, facility_id: int, code: str, payload: WordIn, db: Session = Depends(get_db)):
    """The number from the host, typed after scanning the plaque."""
    opened(facility_id, db)
    door = door_by_code(db, facility_id, code)
    key = f"door{door.id}"
    if not core.few_tries(key, 12, 900):
        raise HTTPException(429, "Too many tries at this door. Wait 15 minutes, or open the link you were sent.")
    word = re.sub(r"[^A-Z0-9]", "", payload.word.upper())
    here = d.Stay.facility_id == facility_id if door.kind == "inside" else d.Stay.door_id == door.id  # a code on the kitchen wall belongs to whoever stays in the home
    for s in db.query(d.Stay).filter(here, d.Stay.status.in_(LIVE), or_(d.Stay.until_at.is_(None), d.Stay.until_at > core.now())).all():
        if secrets.compare_digest(s.word, word):
            core.clear_tries(key)
            return {"code": s.code}
    core.count_try(key)
    raise HTTPException(403, "That number doesn't open this door's page. Check it, or ask your host.")


class AtDoorAsk(BaseModel):
    what: str = Field(..., min_length=1, max_length=60)
    text: str = Field("", max_length=1000)
    name: str = Field("", max_length=120)
    contact: str = Contact
    photo: Optional[str] = Field(None, max_length=60)


def _make_job(db: Session, facility, config: dict, door: d.Door, team: str, title: str, detail: str, name: str = "", contact: str = "", photo=None, stay_id=None) -> tuple:
    team = team if team in config["teams"] else ("Front desk" if "Front desk" in config["teams"] else config["teams"][0])
    job = core.make_job(db, facility, config, kind="request", title=f"{door.name}: {title}"[:200], detail=detail or title, source="visitor", by_name=name, contact=contact, team=team, place_id=door.place_id, place_text=door.name,
                        photo_id=core.photo_from_ref(db, facility.id, photo), stay_id=stay_id)
    return job, core.team_keys(db, facility, team, managers=job.priority == "urgent" or door.kind in HOSTED), core.job_alert(job, f"{'URGENT' if job.priority == 'urgent' else 'New'}: job {job.number}")


@guest.post("/doors/{code}/ask", status_code=201)
@limiter.limit("30/minute")
def ask_at_door(request: Request, facility_id: int, code: str, payload: AtDoorAsk, background: BackgroundTasks, db: Session = Depends(get_db)):
    """From the plaque itself, without a stay: only where that can't be a stranger ordering for someone else's room."""
    facility, config = opened(facility_id, db)
    door = door_by_code(db, facility_id, code)
    ask = next((a for a in guide_of(db, facility_id, door.kind)["asks"] if a["n"] == payload.what), None) if door.kind in ("office", "gym", "inside") else None
    if not ask:
        raise HTTPException(403, "Open your own page first")
    job, keys, alert = _make_job(db, facility, config, door, ask["team"], ask["n"], payload.text.strip(), payload.name.strip(), payload.contact.strip(), payload.photo)
    out = job_view(db, job)
    db.commit()
    core.touch(facility_id)
    background.add_task(core.send_alerts, facility_id, keys, **alert)
    return out


class KnockIn(BaseModel):
    what: Literal["visitor", "delivery", "other"] = "visitor"
    name: str = Field("", max_length=120)
    text: str = Field("", max_length=500)
    photo: Optional[str] = Field(None, max_length=60)


@guest.post("/doors/{code}/knock", status_code=201)
@limiter.limit("20/minute")
def knock(request: Request, facility_id: int, code: str, payload: KnockIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    """A doorbell that reaches a phone. It says nothing about whether anybody is at home."""
    facility, _ = opened(facility_id, db)
    door = door_by_code(db, facility_id, code)
    if not guide_of(db, facility_id, door.kind)["knock"] or door.kind in ("gym", "inside"):
        raise HTTPException(404, "There is no bell here")
    if db.query(func.count(d.Knock.id)).filter(d.Knock.door_id == door.id, d.Knock.created_at > core.now() - dt.timedelta(hours=1)).scalar() >= 20:
        raise HTTPException(429, "This bell was rung many times. Please wait a while.")
    k = core.add(db, d.Knock(facility_id=facility_id, door_id=door.id, what=payload.what, name=payload.name.strip(), text=payload.text.strip(), photo_id=core.photo_from_ref(db, facility_id, payload.photo), code=core.new_code()))
    people = current(db, door)
    team = core.team_keys(db, facility, "\0") if door.kind in HOSTED else core.team_keys(db, facility, "Security" if door.kind == "gate" else "Front desk", managers=False) if not people or door.kind in ("gate", "office") else []
    title = {"visitor": "Someone is at the door", "delivery": "A delivery is at the door", "other": "A message at the door"}[k.what]
    body = f"{door.name}: " + " · ".join(x for x in (k.name, k.text) if x) if k.name or k.text else door.name
    out = knock_view(k, door)
    db.commit()
    core.touch(facility_id, guest=True)
    for s in people:
        background.add_task(core.send_alerts, facility_id, [f"c{s.code}"], title, body, f"stay={s.code}", f"k{k.id}", True)
    background.add_task(core.send_alerts, facility_id, team, title, body, "knocks=1", f"k{k.id}", True)
    return out


# ---------- A stay's own page ----------

def stay_by_code(db: Session, facility_id: int, code: str, lock: bool = False) -> tuple:
    s = core.by_code(db, d.Stay, facility_id, code, lock)
    return s, db.get(d.Door, s.door_id)


def phase(s: d.Stay) -> str:
    t = core.now()
    return "over" if s.status in ("out", "cancelled") or (s.until_at and s.until_at <= t) else "before" if s.from_at > t else "now"


def log(db: Session, s: d.Stay, who: str, text: str):
    db.add(d.StayEvent(facility_id=s.facility_id, stay_id=s.id, who=who, text=text[:400]))


def stay_page(db: Session, facility, config: dict, s: d.Stay, door: d.Door) -> dict:
    from .ops_inventory import guest_state  # they build on this file
    from .ops_outages import report_view
    at, guide = phase(s), guide_of(db, s.facility_id, door.kind)
    out = {"type": "stay", "code": s.code, "role": s.role, "name": s.name, "people": s.people, "door": door.name, "door_code": door.code, "kind": door.kind, "place_id": door.place_id, "from_at": core.iso(s.from_at), "until_at": core.iso(s.until_at),
           "status": s.status, "phase": at, "in_time": guide["in_time"], "out_time": guide["out_time"], "timezone": config["timezone"], "emergency_number": config["emergency_number"]}
    if at == "over":
        return {**out, "cards": [], "requests": []}
    must_sign = bool(guide["sign"] and guide["rules"]) and not s.signed_at
    cards = _cards(db, door, guide)
    open_now = at == "now" and not must_sign
    jobs = db.query(m.Job).filter(m.Job.facility_id == s.facility_id, m.Job.stay_id == s.id).order_by(m.Job.id.desc()).limit(30).all()
    parcels = db.query(d.Parcel).filter(d.Parcel.facility_id == s.facility_id, d.Parcel.stay_id == s.id, d.Parcel.status == "waiting").all()
    knocks = db.query(d.Knock).filter(d.Knock.door_id == door.id, d.Knock.created_at > max(s.from_at, core.now() - dt.timedelta(hours=24))).order_by(d.Knock.id.desc()).limit(10).all() if open_now else []
    passes = db.query(m.Visit).filter(m.Visit.facility_id == s.facility_id, m.Visit.by_name == f"stay:{s.id}", m.Visit.status.in_(("expected", "waiting", "inside"))).order_by(m.Visit.id.desc()).limit(20).all()
    return {**out, "entry": s.entry if open_now else "", "has_entry": bool(s.entry), "must_sign": must_sign, "rules": guide["rules"], "signed": s.signed or "", "arrival": s.arrival or "", "plate": s.plate or "", "visits": s.visits,
            "cards": [c for c in cards if c["k"] not in ONLY_NOW or open_now], "waiting": sorted({c["t"] for c in cards if c["k"] in ONLY_NOW}) if not open_now else [],
            "asks": [a["n"] for a in guide["asks"]], "menu": guide["menu"], "extras": guide["extras"], "leave": guide["leave"] if s.role == "guest" else [], "phone": guide["phone"], "pay_url": guide["pay_url"], "passes": bool(guide["passes"]) and config["modules"]["visitors"], "inventory": guest_state(db, s, door, guide) if open_now else None,
            "requests": sorted([job_view(db, j) for j in jobs] + [report_view(db, r) for r in db.query(d.Report).filter(d.Report.stay_id == s.id).order_by(d.Report.id.desc()).limit(10).all()], key=lambda x: x["at"], reverse=True), "parcels": [parcel_view(p) for p in parcels], "guests": [visit_view(v) for v in passes],
            "knocks": [{"id": k.id, "what": k.what, "name": k.name or "", "text": k.text or "", "photo": core.photo_ref(k.photo_id), "reply": k.reply or "", "at": core.iso(k.created_at)} for k in knocks]}


@guest.get("/stays/{code}")
@limiter.limit("600/minute")
def see_stay(request: Request, facility_id: int, code: str, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db)
    s, door = stay_by_code(db, facility_id, code)
    out = stay_page(db, facility, config, s, door)
    if out.get("entry") and not db.query(d.StayEvent.id).filter(d.StayEvent.stay_id == s.id, d.StayEvent.text == "Opened the way in for the first time").first():
        log(db, s, s.name, "Opened the way in for the first time")
        db.commit()
    return out


class CheckIn(BaseModel):
    people: int = Field(1, ge=1, le=60)
    arrival: str = Field("", max_length=60)
    plate: str = Field("", max_length=20)
    agreed: bool = False
    signed: str = Field("", max_length=120)


@guest.post("/stays/{code}/checkin")
@limiter.limit("60/minute")
def check_in(request: Request, facility_id: int, code: str, payload: CheckIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Before they come, or at the door. Passports are not asked for here: whoever must see them can look at them in person."""
    facility, config = opened(facility_id, db)
    s, door = stay_by_code(db, facility_id, code, lock=True)
    if phase(s) == "over":
        raise HTTPException(409, "This stay has ended")
    guide = guide_of(db, facility_id, door.kind)
    if guide["rules"] and not s.signed_at:
        if not payload.agreed or (guide["sign"] and len(payload.signed.strip()) < 2):
            raise HTTPException(422, "Please read and accept the rules" + (", and write your name" if guide["sign"] else ""))
        s.signed, s.signed_at = payload.signed.strip() or s.name, core.now()
        log(db, s, s.name, f"Accepted the rules as {s.signed}")
    s.people, s.arrival, s.plate = payload.people, payload.arrival.strip(), payload.plate.strip().upper()
    if s.status == "booked":
        s.status = "ready"
        log(db, s, s.name, "Checked in online" + (f", arrives {s.arrival}" if s.arrival else ""))
    out = stay_page(db, facility, config, s, door)
    keys = core.team_keys(db, facility, "Front desk") if door.kind not in HOSTED else core.team_keys(db, facility, "\0")
    db.commit()
    core.touch(facility_id)
    background.add_task(core.send_alerts, facility_id, keys, f"Checked in online: {s.name}", f"{door.name}" + (f", arrives {s.arrival}" if s.arrival else ""), f"stay={s.id}".replace("stay=", "stays="), f"s{s.id}")
    return out


@guest.post("/stays/{code}/here")
@limiter.limit("60/minute")
def arrived(request: Request, facility_id: int, code: str, background: BackgroundTasks, db: Session = Depends(get_db)):
    """ "I'm here": a guest who arrives, or a member who comes again. """
    facility, config = opened(facility_id, db)
    s, door = stay_by_code(db, facility_id, code, lock=True)
    if phase(s) != "now":
        raise HTTPException(409, "That is possible once the stay has started")
    first = s.status != "in"
    s.status, s.in_at, s.visits = "in", core.now() if first or door.kind == "gym" else s.in_at, s.visits + 1
    log(db, s, s.name, "Arrived" if first else "Came again")
    keys = core.team_keys(db, facility, "Front desk", managers=False) if door.kind not in HOSTED else core.team_keys(db, facility, "\0")
    out = stay_page(db, facility, config, s, door)
    db.commit()
    core.touch(facility_id)
    if first:
        background.add_task(core.send_alerts, facility_id, keys, f"Arrived: {s.name}", door.name, f"stays={s.id}", f"s{s.id}")
    return out


class Line(BaseModel):
    i: int = Field(..., ge=0, le=199)
    n: int = Field(..., ge=1, le=99)


class StayAsk(BaseModel):
    what: str = Field("", max_length=120)
    text: str = Field("", max_length=1000)
    when: str = Field("", max_length=60)
    items: List[Line] = Field([], max_length=40)
    photo: Optional[str] = Field(None, max_length=60)


def total_of(lines: list) -> str:
    """Adds up plain prices in one currency. Anything else is left to the people."""
    total, unit = 0.0, None
    for item, n in lines:
        found = re.fullmatch(r"\s*([^\d\s.,]{0,5})\s*(\d{1,3}(?:[ ,]\d{3})*|\d+)(?:[.](\d{1,2}))?\s*([^\d\s.,]{0,5})\s*", item["p"] or "")
        if not found or (unit is not None and unit != (found[1], found[4])):
            return ""
        unit = (found[1], found[4])
        total += n * float(re.sub(r"[ ,]", "", found[2]) + "." + (found[3] or "0"))
    return f"{unit[0]}{' ' if len(unit[0]) > 1 else ''}{total:,.2f}{' ' + unit[1] if unit[1] else ''}".replace(".00", "") if unit else ""


@guest.post("/stays/{code}/ask", status_code=201)
@limiter.limit("60/minute")
def stay_ask(request: Request, facility_id: int, code: str, payload: StayAsk, background: BackgroundTasks, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db)
    s, door = stay_by_code(db, facility_id, code)
    if phase(s) == "over":
        raise HTTPException(409, "This stay has ended")
    guide, when = guide_of(db, facility_id, door.kind), f"\nWhen: {payload.when.strip()}" if payload.when.strip() else ""
    if payload.items:
        if phase(s) != "now":
            raise HTTPException(409, "You can order once your stay has started")
        try:
            lines = [(guide["menu"][x.i], x.n) for x in payload.items]
        except IndexError:
            raise HTTPException(409, "The menu has changed. Please look again.")
        total = total_of(lines)
        detail = "\n".join(f"{n} x {i['n']}" + (f"  ({i['p']} each)" if i["p"] else "") for i, n in lines) + (f"\nTotal: {total}" if total else "") + when + (f"\n{payload.text.strip()}" if payload.text.strip() else "")
        team, title = guide["menu_team"], "Order"
    else:
        ask = next((a for a in guide["asks"] if a["n"] == payload.what), None)
        extra = next((e for e in guide["extras"] if e["n"] == payload.what), None)
        if not ask and not extra:
            raise HTTPException(422, "Choose what you need")
        team, title = (ask["team"], ask["n"]) if ask else ("Front desk", extra["n"] + (f" ({extra['p']})" if extra["p"] else ""))
        detail = (payload.text.strip() or title) + when
    job, keys, alert = _make_job(db, facility, config, door, team, title, detail, s.name, s.contact or "", payload.photo, s.id)
    out = job_view(db, job)
    db.commit()
    core.touch(facility_id)
    background.add_task(core.send_alerts, facility_id, keys, **alert)
    return out


class PassIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    expected_at: Optional[dt.datetime] = None
    plate: str = Field("", max_length=20)
    purpose: str = Field("", max_length=300)


@guest.post("/stays/{code}/guests", status_code=201)
@limiter.limit("60/minute")
def invite(request: Request, facility_id: int, code: str, payload: PassIn, db: Session = Depends(get_db)):
    """A resident tells the gate or the desk who is coming. The pass is the visitor's own link."""
    facility, config = opened(facility_id, db, "visitors")
    s, door = stay_by_code(db, facility_id, code)
    if phase(s) != "now" or not guide_of(db, facility_id, door.kind)["passes"]:
        raise HTTPException(409, "Passes can't be made from this page now")
    if db.query(func.count(m.Visit.id)).filter(m.Visit.facility_id == facility_id, m.Visit.by_name == f"stay:{s.id}", m.Visit.created_at > core.now() - dt.timedelta(days=1)).scalar() >= 30:
        raise HTTPException(429, "That is a lot of passes for one day. Please ask the front desk.")
    when = payload.expected_at
    when = when.astimezone(dt.timezone.utc).replace(tzinfo=None) if when and when.tzinfo else when
    v = core.add(db, m.Visit(facility_id=facility_id, name=payload.name.strip(), host=f"{s.name}, {door.name}"[:120], place_id=door.place_id, purpose=payload.purpose.strip(), plate=payload.plate.strip().upper(), expected_at=when, code=core.new_code(), by_name=f"stay:{s.id}"))
    out = visit_view(v)
    db.commit()
    core.touch(facility_id)
    return out


@guest.delete("/stays/{code}/guests/{visit_code}", status_code=204)
def uninvite(facility_id: int, code: str, visit_code: str, db: Session = Depends(get_db)):
    s, _ = stay_by_code(db, facility_id, code)
    v = core.by_code(db, m.Visit, facility_id, visit_code)
    if v.by_name != f"stay:{s.id}" or v.status != "expected":
        raise HTTPException(404, "Not found")
    db.delete(v)
    db.commit()
    core.touch(facility_id)


class SayIn(BaseModel):
    reply: str = Field(..., min_length=1, max_length=300)


def _answer(db: Session, facility_id: int, k: d.Knock, text: str, background: BackgroundTasks):
    k.reply, k.replied_at = text.strip(), core.now()
    code = k.code
    db.commit()
    core.touch(facility_id, guest=True)
    background.add_task(core.send_alerts, facility_id, [f"c{code}"], "Answer from the door", text.strip(), f"r={code}", f"k{k.id}", True)


@guest.post("/stays/{code}/knocks/{knock_id}", status_code=204)
@limiter.limit("60/minute")
def answer_door(request: Request, facility_id: int, code: str, knock_id: int, payload: SayIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    s, door = stay_by_code(db, facility_id, code)
    k = core.get_row(db, d.Knock, facility_id, knock_id)
    if k.door_id != door.id or phase(s) != "now" or k.created_at < s.from_at:
        raise HTTPException(404, "Not found")
    _answer(db, facility_id, k, payload.reply, background)


class LeaveIn(BaseModel):
    stars: Optional[int] = Field(None, ge=1, le=5)
    note: str = Field("", max_length=1000)


def finish(db: Session, facility, config: dict, s: d.Stay, door: d.Door, who: str) -> list:
    """Ends a stay, and sends the cleaners in where a new guest follows. -> alerts"""
    s.status, s.out_at, s.entry = "out", core.now(), ""
    log(db, s, who, "Left")
    if s.role != "guest" or door.kind not in ("hotel", "stay"):
        return []
    team = next((t for t in ("Housekeeping", "Cleaning") if t in config["teams"]), config["teams"][0])
    n = db.query(func.count(d.DoorItem.id)).filter(d.DoorItem.door_id == door.id).scalar()
    job = core.make_job(db, facility, config, kind="task", title=f"Clean and check: {door.name}"[:200], detail=f"{s.name} has left." + (f"\nThen check the inventory: {n} things. Scan the plaque, or open Inventory." if n else ""), source="staff", by_name="Get-Me", team=team, place_id=door.place_id, place_text=door.name, priority="high")
    return [(core.team_keys(db, facility, team, managers=door.kind in HOSTED), core.job_alert(job, f"New: job {job.number}"))]


@guest.post("/stays/{code}/leave")
@limiter.limit("30/minute")
def leave(request: Request, facility_id: int, code: str, payload: LeaveIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db)
    s, door = stay_by_code(db, facility_id, code, lock=True)
    if s.role != "guest" or phase(s) != "now":
        raise HTTPException(409, "This stay can't be ended from here")
    told = finish(db, facility, config, s, door, s.name)
    if payload.stars or payload.note.strip():
        team = "Management" if "Management" in config["teams"] else config["teams"][0]
        core.make_job(db, facility, config, kind="feedback", title=f"{door.name}: {payload.stars or '-'} of 5"[:200], detail=payload.note.strip() or "No words", source="visitor", by_name=s.name, contact=s.contact or "", team=team, place_text=door.name, rating=payload.stars, rating_note=payload.note.strip()[:500], stay_id=s.id)
    out = stay_page(db, facility, config, s, door)
    keys = core.team_keys(db, facility, "\0") if door.kind in HOSTED else core.team_keys(db, facility, "Front desk", managers=False)
    db.commit()
    core.touch(facility_id)
    background.add_task(core.send_alerts, facility_id, keys, f"Left: {s.name}", door.name, f"stays={s.id}", f"s{s.id}")
    for k, alert in told:
        background.add_task(core.send_alerts, facility_id, k, **alert)
    return out


# ---------- The team's side: doors and guides ----------

def door_row(door: d.Door, stays=()) -> dict:
    return {"id": door.id, "name": door.name, "kind": door.kind, "title": door.title or "", "line": door.line or "", "place_id": door.place_id, "code": door.code, "active": door.active, "cards": json.loads(door.cards_json or "[]"),
            "now": [s.name for s in stays]}


@work.get("/doors")
def doors(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    t, inside = core.now(), {}
    for s in db.query(d.Stay).filter(d.Stay.facility_id == actor.fid, d.Stay.status.in_(LIVE), d.Stay.from_at <= t, or_(d.Stay.until_at.is_(None), d.Stay.until_at > t)).all():
        inside.setdefault(s.door_id, []).append(s)
    rows = db.query(d.Door).filter(d.Door.facility_id == actor.fid).all()
    natural = lambda x: [(0, int(p), "") if p.isdigit() else (1, 0, p.lower()) for p in re.findall(r"\d+|\D+", x.name)]
    out = [door_row(x, inside.get(x.id, ())) for x in sorted(rows, key=lambda x: (not x.active, d.DOOR_KINDS.index(x.kind), natural(x)))]
    return out if actor.boss else [{**x, "cards": [], "code": ""} for x in out]


class DoorsIn(BaseModel):
    kind: Kind
    names: List[str] = Field(..., min_length=1, max_length=500)
    place_id: Optional[int] = None


class DoorEdit(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    title: str = Field("", max_length=80)
    line: str = Field("", max_length=160)
    place_id: Optional[int] = None
    active: bool = True
    cards: List[Card] = Field([], max_length=20)


@work.post("/doors", status_code=201)
def add_doors(payload: DoorsIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    core.check_place(db, actor.fid, payload.place_id)
    have = {n.lower() for (n,) in db.query(d.Door.name).filter(d.Door.facility_id == actor.fid, d.Door.kind == payload.kind).all()}
    made = []
    for name in dict.fromkeys(n.strip()[:80] for n in payload.names):
        if name and name.lower() not in have:
            made.append(core.add(db, d.Door(facility_id=actor.fid, kind=payload.kind, name=name, place_id=payload.place_id if len(payload.names) == 1 else None, code=core.new_code())))
    if not made:
        raise HTTPException(409, "You already have a plaque with that name")
    out = [door_row(x) for x in made]
    db.commit()
    core.touch(actor.fid)
    return out


@work.put("/doors/{door_id}")
def edit_door(door_id: int, payload: DoorEdit, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    door = core.get_row(db, d.Door, actor.fid, door_id)
    core.check_place(db, actor.fid, payload.place_id)
    door.name, door.title, door.line, door.place_id, door.active = payload.name.strip(), payload.title.strip(), payload.line.strip(), payload.place_id, payload.active
    door.cards_json = json.dumps(_keep_photos(db, actor.fid, [c.model_dump() for c in payload.cards]))
    db.commit()
    core.touch(actor.fid, guest=True)
    return door_row(door)


@work.post("/doors/{door_id}/new-code")
def new_door_code(door_id: int, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    """If a plaque was copied or tampered with: the old one stops working, and a new one is printed."""
    door = core.get_row(db, d.Door, actor.fid, door_id)
    door.code = core.new_code()
    db.commit()
    return door_row(door)


@work.delete("/doors/{door_id}", status_code=204)
def drop_door(door_id: int, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    door = core.get_row(db, d.Door, actor.fid, door_id)
    ids = [i for (i,) in db.query(d.Stay.id).filter(d.Stay.door_id == door.id).all()]
    if ids:
        db.query(d.Parcel).filter(d.Parcel.stay_id.in_(ids)).update({"stay_id": None}, synchronize_session=False)
        db.query(d.StayEvent).filter(d.StayEvent.stay_id.in_(ids)).delete(synchronize_session=False)
        db.query(d.Stay).filter(d.Stay.id.in_(ids)).delete(synchronize_session=False)
    db.query(d.Parcel).filter(d.Parcel.door_id == door.id).update({"door_id": None}, synchronize_session=False)
    for model in (d.Knock, d.DoorItem, d.DoorCheck):
        db.query(model).filter(model.door_id == door.id).delete(synchronize_session=False)
    db.delete(door)
    db.commit()
    core.touch(actor.fid)


@work.get("/guides/{kind}")
def see_guide(kind: Kind, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    return guide_of(db, actor.fid, kind)


@work.put("/guides/{kind}")
def save_guide(kind: Kind, payload: GuideIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    new = payload.model_dump(exclude_none=True)
    if "cards" in new:
        new["cards"] = _keep_photos(db, actor.fid, new["cards"])
    if new.get("pay_url"):
        url = urlparse(new["pay_url"])
        if url.scheme != "https" or not url.hostname:
            raise HTTPException(422, "The payment page must start with https://")
    core.ensure_config(actor.facility, db, lock=True)  # two managers saving together take turns
    row = db.query(d.DoorGuide).filter(d.DoorGuide.facility_id == actor.fid, d.DoorGuide.kind == kind).first()
    if not row:
        row = core.add(db, d.DoorGuide(facility_id=actor.fid, kind=kind, data="{}"))
    data = {**json.loads(row.data), **new}
    if len(json.dumps(data)) > 120_000:
        raise HTTPException(413, "This guide is too long")
    row.data = json.dumps(data)
    db.commit()
    core.touch(actor.fid, guest=True)
    return guide_of(db, actor.fid, kind)


# ---------- The team's side: who stays ----------

def may_see_entry(actor: Actor) -> bool:
    return actor.boss or actor.team in ("Front desk", "Reception", "Host", "Family")


class StayIn(BaseModel):
    door_id: int
    role: Literal["guest", "resident", "contractor"] = "guest"
    name: str = Field(..., min_length=1, max_length=120)
    contact: str = Field("", max_length=160)
    people: int = Field(1, ge=1, le=60)
    from_at: dt.datetime
    until_at: Optional[dt.datetime] = None
    entry: str = Field("", max_length=400)
    note: str = Field("", max_length=1000)
    anyway: bool = False  # two stays may overlap


def stay_row(s: d.Stay, door: d.Door, actor: Actor) -> dict:
    see = may_see_entry(actor)
    return {"id": s.id, "door_id": door.id, "door": door.name, "kind": door.kind, "role": s.role, "name": s.name, "contact": s.contact or "", "people": s.people, "from_at": core.iso(s.from_at), "until_at": core.iso(s.until_at), "status": s.status, "phase": phase(s),
            "entry": s.entry or "" if see else "", "code": s.code if see else "", "word": f"{s.word[:4]} {s.word[4:]}" if see else "", "note": s.note or "", "arrival": s.arrival or "", "plate": s.plate or "", "signed": s.signed or "", "in_at": core.iso(s.in_at), "out_at": core.iso(s.out_at), "visits": s.visits}


def get_desk(actor: Actor = Depends(get_crew)) -> Actor:
    if not may_see_entry(actor):
        raise HTTPException(403, "The front desk or a manager does this")
    return actor


def _fill_stay(db: Session, actor: Actor, s: d.Stay, payload: StayIn) -> d.Door:
    door = core.get_row(db, d.Door, actor.fid, payload.door_id, lock=True)
    a, b = (v.astimezone(dt.timezone.utc).replace(tzinfo=None) if v and v.tzinfo else v for v in (payload.from_at, payload.until_at))
    if payload.role != "resident" and not b:
        raise HTTPException(422, "When does it end?")
    if b and (b <= a or b < core.now()):
        raise HTTPException(422, "Check the two dates")
    if payload.role == "guest" and door.kind in ("hotel", "stay") and not payload.anyway:
        q = db.query(d.Stay).filter(d.Stay.door_id == door.id, d.Stay.role == "guest", d.Stay.status.in_(LIVE), d.Stay.from_at < b, d.Stay.until_at > a)
        other = (q.filter(d.Stay.id != s.id) if s.id else q).first()
        if other:
            raise HTTPException(409, f"{other.name} is already booked there at that time")
    for k in ("door_id", "role", "people"):
        setattr(s, k, getattr(payload, k))
    for k in ("name", "contact", "entry", "note"):
        setattr(s, k, getattr(payload, k).strip())
    s.from_at, s.until_at = a, b
    return door


@work.get("/stays")
def stays(when: Literal["now", "soon", "past"] = "now", actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    t = core.now()
    q = db.query(d.Stay, d.Door).join(d.Door, d.Door.id == d.Stay.door_id).filter(d.Stay.facility_id == actor.fid)
    if when == "past":
        q = q.filter(or_(d.Stay.status.in_(("out", "cancelled")), d.Stay.until_at <= t)).order_by(d.Stay.until_at.desc()).limit(200)
    else:
        q = q.filter(d.Stay.status.in_(LIVE), or_(d.Stay.until_at.is_(None), d.Stay.until_at > t), d.Stay.from_at <= t if when == "now" else d.Stay.from_at > t).order_by(d.Stay.until_at if when == "now" else d.Stay.from_at).limit(1000)
    return [stay_row(s, door, actor) for s, door in q.all()]


@work.get("/stays/{stay_id}")
def see_stay_row(stay_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    s = core.get_row(db, d.Stay, actor.fid, stay_id)
    events = db.query(d.StayEvent).filter(d.StayEvent.stay_id == s.id).order_by(d.StayEvent.id.desc()).limit(100).all()
    jobs = db.query(m.Job).filter(m.Job.facility_id == actor.fid, m.Job.stay_id == s.id).order_by(m.Job.id.desc()).limit(50).all()
    return {**stay_row(s, db.get(d.Door, s.door_id), actor), "events": [{"at": core.iso(e.at), "who": e.who or "", "text": e.text or ""} for e in events], "jobs": [{"id": j.id, "number": j.number, "title": j.title, "status": j.status} for j in jobs]}


@work.post("/stays", status_code=201)
def add_stay(payload: StayIn, actor: Actor = Depends(get_desk), db: Session = Depends(get_db)):
    s = d.Stay(facility_id=actor.fid, code=core.new_code(), word=new_word(), by_name=actor.name)
    door = _fill_stay(db, actor, s, payload)
    core.add(db, s)
    log(db, s, actor.name, "Added")
    db.commit()
    core.touch(actor.fid)
    return stay_row(s, door, actor)


@work.put("/stays/{stay_id}")
def edit_stay(stay_id: int, payload: StayIn, actor: Actor = Depends(get_desk), db: Session = Depends(get_db)):
    s = core.get_row(db, d.Stay, actor.fid, stay_id, lock=True)
    door = _fill_stay(db, actor, s, payload)
    log(db, s, actor.name, "Changed")
    db.commit()
    core.touch(actor.fid, guest=True)
    return stay_row(s, door, actor)


@work.post("/stays/{stay_id}/step")
def step_stay(stay_id: int, step: Literal["in", "out", "cancel", "renew"], background: BackgroundTasks, actor: Actor = Depends(get_desk), db: Session = Depends(get_db)):
    """renew: a new number and link, when the old one reached the wrong person."""
    s = core.get_row(db, d.Stay, actor.fid, stay_id, lock=True)
    door, told = db.get(d.Door, s.door_id), []
    if step == "renew":
        db.query(m.PushSub).filter(m.PushSub.facility_id == actor.fid, m.PushSub.who_key == f"c{s.code}").delete(synchronize_session=False)
        s.code, s.word = core.new_code(), new_word()
        log(db, s, actor.name, "Made a new link and number")
    elif s.status not in LIVE:
        raise HTTPException(409, "This has ended already")
    elif step == "in":
        s.status, s.in_at = "in", s.in_at or core.now()
        log(db, s, actor.name, "Arrived")
    elif step == "cancel":
        s.status, s.entry = "cancelled", ""
        log(db, s, actor.name, "Cancelled")
    else:
        told = finish(db, actor.facility, core.load_config(actor.facility, db)[1], s, door, actor.name)
    db.commit()
    core.touch(actor.fid, guest=True)
    for keys, alert in told:
        background.add_task(core.send_alerts, actor.fid, keys, **alert)
    return stay_row(s, door, actor)


@work.get("/knocks")
def knocks(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    rows = db.query(d.Knock, d.Door).join(d.Door, d.Door.id == d.Knock.door_id).filter(d.Knock.facility_id == actor.fid, d.Knock.created_at > core.now() - dt.timedelta(days=7)).order_by(d.Knock.id.desc()).limit(100).all()
    return [{"id": k.id, "door": door.name, "what": k.what, "name": k.name or "", "text": k.text or "", "photo": core.photo_ref(k.photo_id), "reply": k.reply or "", "at": core.iso(k.created_at)} for k, door in rows]


@work.post("/knocks/{knock_id}", status_code=204)
def answer_knock(knock_id: int, payload: SayIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    _answer(db, actor.fid, core.get_row(db, d.Knock, actor.fid, knock_id), payload.reply, background)
