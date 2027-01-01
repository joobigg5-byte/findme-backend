"""
What belongs in each home or room, who looked, what is missing, what to refill.

The guest or tenant says on arrival what they found; the team counts after they
leave. Only what changed in between is theirs.
"""
import datetime as dt
import json
from typing import List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import door_models as d, models, ops_core as core, ops_models as m
from ..auth import limiter
from ..database import get_db
from ..ops_core import Actor, get_boss, get_crew
from .ops_doors import door_by_code, guide_of, opened, phase, stay_by_code, total_of

guest = APIRouter(prefix="/facilities/{facility_id}/ops/guest", tags=["get-me, inventory"])
work = APIRouter(prefix="/facilities/{facility_id}/ops/work", tags=["get-me, inventory"])
MOST = 400  # things in one home


def items_of(db: Session, door_id: int) -> list:
    return db.query(d.DoorItem).filter(d.DoorItem.door_id == door_id).order_by(d.DoorItem.pos, d.DoorItem.id).all()


def last_check(db: Session, door_id: int):
    return db.query(d.DoorCheck).filter(d.DoorCheck.door_id == door_id).order_by(d.DoorCheck.id.desc()).first()


def item_view(i: d.DoorItem, team: bool = True) -> dict:
    out = {"id": i.id, "room": i.room or "", "name": i.name, "qty": i.qty, "kind": i.kind, "note": i.note or "", "photo": core.photo_ref(i.photo_id)}
    return {**out, "value": i.value or ""} if team else out


def check_view(c: d.DoorCheck, full: bool = False) -> dict:
    out = {"id": c.id, "why": c.why, "who": c.who or "", "at": core.iso(c.at), "bad": c.bad, "bill": c.bill or "", "job": c.job_no, "note": c.note or "", "stay_id": c.stay_id}
    lines = json.loads(c.lines)
    return {**out, "lines": lines if full else [x for x in lines if x["state"] not in ("ok", "skip")], "count": len(lines), "looked": len([x for x in lines if x["state"] != "skip"])}


def waiting_doors(db: Session, facility_id: int) -> tuple:
    """-> ({door: number of things}, {door: last check}, doors whose guest left after the last check)"""
    counts = dict(db.query(d.DoorItem.door_id, func.count(d.DoorItem.id)).filter(d.DoorItem.facility_id == facility_id).group_by(d.DoorItem.door_id).all())
    if not counts:
        return {}, {}, set()
    newest = db.query(func.max(d.DoorCheck.id)).filter(d.DoorCheck.facility_id == facility_id).group_by(d.DoorCheck.door_id).subquery()
    last = {c.door_id: c for c in db.query(d.DoorCheck).filter(d.DoorCheck.id.in_(newest.select())).all()}
    left = dict(db.query(d.Stay.door_id, func.max(d.Stay.out_at)).filter(d.Stay.facility_id == facility_id, d.Stay.out_at.isnot(None), d.Stay.role != "contractor").group_by(d.Stay.door_id).all())
    return counts, last, {k for k in counts if k in left and (k not in last or last[k].at < left[k])}


# ---------- The list ----------

class ItemIn(BaseModel):
    room: str = Field("", max_length=60)
    name: str = Field(..., min_length=1, max_length=120)
    qty: int = Field(1, ge=1, le=9999)
    kind: Literal["keep", "use"] = "keep"
    value: str = Field("", max_length=30)
    note: str = Field("", max_length=300)
    photo: Optional[str] = Field(None, max_length=60)


class ItemsIn(BaseModel):
    items: List[ItemIn] = Field(..., min_length=1, max_length=MOST)


class CopyIn(BaseModel):
    to: List[int] = Field(..., min_length=1, max_length=500)


def _put(db: Session, door: d.Door, new: list) -> int:
    """Adds lines, or brings those with the same room and name up to date."""
    have = {(i.room.lower(), i.name.lower()): i for i in items_of(db, door.id)}
    n = len(have)
    for x in new:
        key = (x["room"].strip().lower(), x["name"].strip().lower())
        i = have.get(key)
        if not i:
            if n >= MOST:
                raise HTTPException(409, f"{door.name} has {MOST} things already. That is the most.")
            n += 1
            i = have[key] = d.DoorItem(facility_id=door.facility_id, door_id=door.id, room=x["room"].strip(), name=x["name"].strip(), pos=n)
            db.add(i)
        i.qty, i.kind, i.value, i.note = x["qty"], x["kind"], x["value"].strip(), x["note"].strip()
        i.photo_id = x.get("photo_id") or i.photo_id
    return n


def _photo(db: Session, facility_id: int, ref) -> Optional[int]:
    photo = core.photo_from_ref(db, facility_id, ref)
    if photo:
        db.query(m.OpsFile).filter(m.OpsFile.id == photo).update({"kept": True}, synchronize_session=False)
    return photo


@work.get("/inventory")
def inventory(actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    counts, last, due = waiting_doors(db, actor.fid)
    doors = db.query(d.Door).filter(d.Door.facility_id == actor.fid, d.Door.active.is_(True), d.Door.kind != "gate").all()
    return [{"id": x.id, "name": x.name, "kind": x.kind, "count": counts.get(x.id, 0), "due": x.id in due, "last": check_view(last[x.id]) if x.id in last else None} for x in doors if actor.boss or x.id in counts]


@work.get("/door-code/{code}")
def door_id(code: str, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    """A cleaner scans the plaque and wants the list behind it."""
    return {"id": door_by_code(db, actor.fid, code).id}


@work.get("/doors/{door_id}/items")
def door_items(door_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    door = core.get_row(db, d.Door, actor.fid, door_id)
    checks = db.query(d.DoorCheck).filter(d.DoorCheck.door_id == door.id).order_by(d.DoorCheck.id.desc()).limit(40).all()
    return {"id": door.id, "name": door.name, "kind": door.kind, "items": [item_view(i) for i in items_of(db, door.id)], "checks": [check_view(c) for c in checks], "due": door.id in waiting_doors(db, actor.fid)[2]}


@work.post("/doors/{door_id}/items", status_code=201)
def add_items(door_id: int, payload: ItemsIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    door = core.get_row(db, d.Door, actor.fid, door_id, lock=True)
    n = _put(db, door, [{**x.model_dump(), "photo_id": _photo(db, actor.fid, x.photo)} for x in payload.items])
    db.commit()
    core.touch(actor.fid, guest=True)
    return {"count": n}


@work.post("/doors/{door_id}/items/copy")
def copy_items(door_id: int, payload: CopyIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    """The same list for the other rooms. What they have of their own stays."""
    door = core.get_row(db, d.Door, actor.fid, door_id)
    new = [{"room": i.room or "", "name": i.name, "qty": i.qty, "kind": i.kind, "value": i.value or "", "note": i.note or "", "photo_id": i.photo_id} for i in items_of(db, door.id)]
    to = [core.get_row(db, d.Door, actor.fid, x, lock=True) for x in sorted(set(payload.to)) if x != door.id]
    for other in to:
        _put(db, other, new)
    db.commit()
    core.touch(actor.fid, guest=True)
    return {"doors": len(to)}


@work.put("/items/{item_id}")
def edit_item(item_id: int, payload: ItemIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    i = core.get_row(db, d.DoorItem, actor.fid, item_id)
    i.room, i.name, i.qty, i.kind, i.value, i.note = payload.room.strip(), payload.name.strip(), payload.qty, payload.kind, payload.value.strip(), payload.note.strip()
    i.photo_id = _photo(db, actor.fid, payload.photo) or i.photo_id
    db.commit()
    core.touch(actor.fid, guest=True)
    return item_view(i)


@work.delete("/items/{item_id}", status_code=204)
def drop_item(item_id: int, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    db.delete(core.get_row(db, d.DoorItem, actor.fid, item_id))
    db.commit()
    core.touch(actor.fid, guest=True)


# ---------- Looking at everything ----------

class LineIn(BaseModel):
    id: int
    have: int = Field(..., ge=0, le=9999)
    broken: int = Field(0, ge=0, le=9999)
    note: str = Field("", max_length=300)
    photo: Optional[str] = Field(None, max_length=60)


class CheckIn(BaseModel):
    lines: List[LineIn] = Field(..., min_length=1, max_length=MOST)
    why: Literal["after", "count"] = "after"
    note: str = Field("", max_length=1000)
    filled: bool = False  # what was used up has been refilled


class GuestCheck(BaseModel):
    lines: List[LineIn] = Field(..., min_length=1, max_length=MOST)
    signed: str = Field(..., min_length=2, max_length=120)
    note: str = Field("", max_length=1000)


def record_check(db: Session, facility, config: dict, door: d.Door, payload, why: str, who: str, stay=None, filled: bool = False) -> tuple:
    """-> (the check, alerts). Items nobody looked at are written down as just that."""
    said, before = {x.id: x for x in payload.lines}, last_check(db, door.id)
    old = {x["id"]: x for x in json.loads(before.lines)} if before else {}
    lines, bill, told = [], [], []
    for i in items_of(db, door.id):
        x = said.get(i.id)
        if not x:
            lines.append({"id": i.id, "room": i.room or "", "name": i.name, "should": i.qty, "have": None, "broken": 0, "state": "skip", "note": "", "photo": ""})
            continue
        broken = min(x.broken, x.have)
        state = "broken" if broken else "ok" if x.have >= i.qty else "low" if i.kind == "use" else "missing"
        was = old.get(i.id) or {}
        had, cracked = min(was["have"], i.qty) if was.get("have") is not None and was.get("state") != "filled" else i.qty, was.get("broken") or 0
        new = max(0, had - x.have) + max(0, broken - cracked)  # only what changed since the last time somebody looked
        if new and i.value and why == "after":
            bill.append(({"p": i.value}, new))
        photo = _photo(db, facility.id, x.photo)
        lines.append({"id": i.id, "room": i.room or "", "name": i.name, "should": i.qty, "have": x.have, "broken": broken, "new": new, "state": "filled" if state == "low" and filled else state, "note": x.note.strip(), "photo": core.photo_ref(photo) if photo else "", "value": i.value or ""})
        if state == "low" and filled:  # it came from the stores
            s = db.query(m.StockItem).filter(m.StockItem.facility_id == facility.id, m.StockItem.active.is_(True), func.lower(m.StockItem.name) == i.name.lower()).with_for_update().first()
            took = min(i.qty - x.have, int(s.qty)) if s else 0
            if took > 0:
                left = round(s.qty - took, 3)
                if s.low > 0 and s.qty > s.low >= left:
                    told.append((core.team_keys(db, facility, roles=("manager",)), {"title": f"Running low: {s.name}", "body": f"{left:g} {s.unit or ''} left".replace("  ", " "), "link": "stock=1", "tag": f"st{s.id}"}))
                s.qty = left
                db.add(m.StockMove(facility_id=facility.id, stock_id=s.id, who=who, change=-took, left=left, to_whom=door.name))
    bad = [x for x in lines if x["state"] in ("missing", "broken", "low")]
    c = d.DoorCheck(facility_id=facility.id, door_id=door.id, stay_id=stay.id if stay else None, why=why, who=who, lines=json.dumps(lines), bad=len(bad), bill=total_of(bill) if bill else "", note=payload.note.strip())
    if bad:
        say = lambda x: f"{x['name']}" + (f" ({x['room']})" if x["room"] else "") + ": " + (f"{x['broken']} broken" if x["state"] == "broken" else f"{x['have']} of {x['should']}") + (f". {x['note']}" if x["note"] else "")
        only_low = all(x["state"] == "low" for x in bad)
        want = ("Housekeeping", "Cleaning") if only_low else ("Host", "Front desk", "Management") if why == "start" else ("Management", "Host", "Front desk")
        team = next((t for t in want if t in config["teams"]), config["teams"][0])
        what = "Refill" if only_low else "Missing or broken on arrival" if why == "start" else "Missing or broken"
        job = core.make_job(db, facility, config, kind="task", title=f"{door.name}: {what}"[:200], detail="\n".join(say(x) for x in bad) + (f"\nFor the bill: {c.bill}" if c.bill else ""), source="visitor" if why == "start" else "staff", by_name=who, team=team, place_id=door.place_id, place_text=door.name, priority="normal" if only_low else "high")
        c.job_no = job.number
        told.append((core.team_keys(db, facility, team, managers=not only_low), core.job_alert(job, f"New: job {job.number}")))
    return core.add(db, c), told


@work.post("/doors/{door_id}/check", status_code=201)
def check_door(door_id: int, payload: CheckIn, background: BackgroundTasks, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    door = core.get_row(db, d.Door, actor.fid, door_id, lock=True)
    _, config = core.load_config(actor.facility, db)
    stay = db.query(d.Stay).filter(d.Stay.door_id == door.id, d.Stay.status == "out", d.Stay.role != "contractor").order_by(d.Stay.out_at.desc()).first() if payload.why == "after" else None
    c, told = record_check(db, actor.facility, config, door, payload, payload.why, actor.name, stay, payload.filled)
    if stay and c.bad:
        db.add(d.StayEvent(facility_id=actor.fid, stay_id=stay.id, who=actor.name, text=(f"Inventory checked: {c.bad} missing, broken or used" + (f". For the bill: {c.bill}" if c.bill else ""))[:400]))
    out = check_view(c, True)
    db.commit()
    core.touch(actor.fid, guest=True)
    for keys, alert in told:
        background.add_task(core.send_alerts, actor.fid, [k for k in keys if k != actor.key], **alert)
    return out


@work.get("/checks/{check_id}")
def see_check(check_id: int, actor: Actor = Depends(get_crew), db: Session = Depends(get_db)):
    c = core.get_row(db, d.DoorCheck, actor.fid, check_id)
    return {**check_view(c, True), "door": db.get(d.Door, c.door_id).name}


# ---------- The guest or tenant, on arrival ----------

def guest_window(s: d.Stay) -> bool:
    """Long enough to unpack, too short to break something first."""
    return phase(s) == "now" and s.role != "contractor" and core.now() < max(s.from_at, s.in_at or s.from_at, s.created_at) + dt.timedelta(days=14 if s.role == "resident" else 2)


def guest_state(db: Session, s: d.Stay, door: d.Door, guide: dict) -> Optional[dict]:
    if not guide.get("inventory"):
        return None
    n = db.query(func.count(d.DoorItem.id)).filter(d.DoorItem.door_id == door.id).scalar()
    done = db.query(d.DoorCheck).filter(d.DoorCheck.stay_id == s.id, d.DoorCheck.why == "start").first()
    return {"count": n, "done_at": core.iso(done.at) if done else None, "bad": done.bad if done else 0, "open": bool(not done and guest_window(s))} if n and (done or guest_window(s)) else None


@guest.get("/stays/{code}/items")
@limiter.limit("120/minute")
def guest_items(request: Request, facility_id: int, code: str, db: Session = Depends(get_db)):
    opened(facility_id, db)
    s, door = stay_by_code(db, facility_id, code)
    state = guest_state(db, s, door, guide_of(db, facility_id, door.kind)) if phase(s) == "now" else None
    if not state:
        raise HTTPException(404, "There is no list to check")
    done = db.query(d.DoorCheck).filter(d.DoorCheck.stay_id == s.id, d.DoorCheck.why == "start").first()
    return {**state, "door": door.name, "items": [item_view(i, False) for i in items_of(db, door.id)], "lines": [{k: x[k] for k in ("room", "name", "should", "have", "broken", "state", "note", "photo")} for x in json.loads(done.lines)] if done else []}


@guest.post("/stays/{code}/items", status_code=201)
@limiter.limit("20/minute")
def guest_check(request: Request, facility_id: int, code: str, payload: GuestCheck, background: BackgroundTasks, db: Session = Depends(get_db)):
    facility, config = opened(facility_id, db)
    s, door = stay_by_code(db, facility_id, code, lock=True)
    state = guest_state(db, s, door, guide_of(db, facility_id, door.kind))
    if not state or not state["open"]:
        raise HTTPException(409, "This was already sent" if state and state["done_at"] else "The time to check has passed. Tell your host in a message.")
    c, told = record_check(db, facility, config, door, payload, "start", payload.signed.strip(), s)
    db.add(d.StayEvent(facility_id=facility_id, stay_id=s.id, who=s.name, text=f"Checked the inventory on arrival: " + (f"{c.bad} not right" if c.bad else "all there")))
    db.commit()
    core.touch(facility_id)
    for keys, alert in told:
        background.add_task(core.send_alerts, facility_id, keys, **alert)
    return {"bad": c.bad}


def export(db: Session, fid: int, t) -> tuple:
    last = waiting_doors(db, fid)[1]
    seen = {k: {x["id"]: x for x in json.loads(c.lines)} for k, c in last.items()}
    rows = db.query(d.DoorItem, d.Door).join(d.Door, d.Door.id == d.DoorItem.door_id).filter(d.DoorItem.facility_id == fid).order_by(d.Door.name, d.DoorItem.pos).all()
    out = []
    for i, door in rows:
        x = seen.get(door.id, {}).get(i.id, {})
        out.append([door.name, i.room, i.name, i.qty, "used up" if i.kind == "use" else "stays", i.value, x.get("have"), x.get("state", ""), t(last[door.id].at) if door.id in last else "", last[door.id].who if door.id in last else "", i.note])
    return ["Door", "Room", "Thing", "Should be", "Kind", "Value", "Last count", "State", "Last checked", "By", "Note"], out
