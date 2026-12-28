"""
"Where I am": find a person, or a place without an address, by QR code.

me     the maker shows where they are; whoever scans is guided there
group  everybody who shares sees everybody who shares
ask    the maker asks; only the maker sees those who agree
spot   a place that stays put (a gate, a stall, a parked car). Looking needs no joining;
       someone on the way can join, so that the maker sees them coming

No account. The maker and each person hold a private key of their own, sent in
the X-Key header. Positions are encrypted on the phone (see meet_models).
"""
import hashlib
import hmac
import secrets
import time
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from ..auth import limiter
from ..database import get_db
from ..meet_models import MeetCode, MeetPerson

router = APIRouter(prefix="/meet", tags=["where I am"])

LIVE_MAX = 24 * 60  # minutes: nobody is followed for longer than a day on one code
SPOT_MAX = 366 * 24 * 60
MOST = 60  # people on one code
GONE = "This code has ended"
_swept = 0


class NewCode(BaseModel):
    kind: Literal["me", "group", "ask", "spot"]
    minutes: int = Field(..., ge=5)
    approve: bool = False
    head: str = Field(..., min_length=20, max_length=120000)  # a spot can carry a small picture


class Mine(BaseModel):
    blob: str = Field("", max_length=2000)
    showing: bool = False


class Voice(BaseModel):
    voice: str = Field(..., min_length=20, max_length=130000)  # ten seconds, encrypted


class Decide(BaseModel):
    state: Literal["in", "out"]


class More(BaseModel):
    minutes: int = Field(..., ge=5, le=24 * 60)


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _drop(db: Session, *where):
    ids = [i for (i,) in db.query(MeetCode.id).filter(*where).all()]
    if ids:  # spelled out, because SQLite does not follow ON DELETE CASCADE by itself
        db.query(MeetPerson).filter(MeetPerson.code_id.in_(ids)).delete(synchronize_session=False)
        db.query(MeetCode).filter(MeetCode.id.in_(ids)).delete(synchronize_session=False)
        db.commit()


def _sweep(db: Session):
    """Deletes what has ended, at most once a minute."""
    global _swept
    now = int(time.time())
    if now - _swept >= 60:
        _swept = now
        _drop(db, MeetCode.ends_at <= now)


def _code(code_id: str, db: Session) -> MeetCode:
    _sweep(db)
    code = db.get(MeetCode, code_id)
    if not code or code.ends_at <= time.time():
        raise HTTPException(404, GONE)
    return code


def _me(code: MeetCode, key: Optional[str], db: Session) -> MeetPerson:
    want = _hash(key or "")
    for p in db.query(MeetPerson).options(defer(MeetPerson.voice)).filter(MeetPerson.code_id == code.id, MeetPerson.key_hash == want).all():
        if hmac.compare_digest(p.key_hash, want):
            return p
    raise HTTPException(403, "You are not on this code")


def _maker(code: MeetCode, key: Optional[str], db: Session) -> MeetPerson:
    me = _me(code, key, db)
    if me.no != 1:
        raise HTTPException(403, "Only the person who made the code can do that")
    return me


def _add(db: Session, code: MeetCode, no: int, state: str, body: Mine):
    key = secrets.token_urlsafe(18)
    now = int(time.time())
    p = MeetPerson(code_id=code.id, no=no, key_hash=_hash(key), state=state, blob=body.blob, showing=body.showing and bool(body.blob), blob_at=now, seen_at=now)
    db.add(p)
    return p, key


def _sees(code: MeetCode, me: MeetPerson, p: MeetPerson) -> bool:
    """The one rule for who may see whom."""
    if me.state != "in" or p.no == me.no or p.state == "out":
        return False
    return me.no == 1 or (code.kind == "me" and p.no == 1) or (code.kind == "ask" and p.no == 1) or (code.kind == "group" and me.showing and p.state == "in")


def _view(db: Session, code: MeetCode, me: MeetPerson) -> dict:
    """What this person may see, and nothing more."""
    now = int(time.time())
    if me.seen_at < now - 5:
        me.seen_at = now
        db.commit()
    out = {"kind": code.kind, "approve": code.approve, "head": code.head, "left": code.ends_at - now, "no": me.no, "state": me.state, "people": []}
    if me.state != "in":
        return out
    rows = db.query(MeetPerson).options(defer(MeetPerson.voice)).filter(MeetPerson.code_id == code.id).order_by(MeetPerson.no).all()
    for p in rows:
        if not _sees(code, me, p):
            continue
        # The app sends only a name while someone waits to be let in.
        out["people"].append({"no": p.no, "state": p.state, "showing": p.showing and p.state == "in", "blob": p.blob, "age": max(0, now - p.blob_at), "seen": max(0, now - p.seen_at), "voice": p.voice_no})
    out["count"] = sum(1 for p in rows if p.state == "in")
    return out


@router.post("", status_code=201)
@limiter.limit("120/hour")
def make_code(request: Request, body: NewCode, db: Session = Depends(get_db)):
    _sweep(db)
    if body.kind != "spot" and len(body.head) > 4000:
        raise HTTPException(422, "That note is too long")
    now = int(time.time())
    minutes = min(body.minutes, SPOT_MAX if body.kind == "spot" else LIVE_MAX)
    code = MeetCode(id=secrets.token_urlsafe(12), kind=body.kind, approve=body.approve and body.kind != "spot", head=body.head, made_at=now, ends_at=now + minutes * 60)
    db.add(code)
    db.flush()
    _, key = _add(db, code, 1, "in", Mine())
    db.commit()
    return {"id": code.id, "key": key, "left": minutes * 60}


@router.get("/{code_id}/card")
@limiter.limit("1200/minute")
def card(request: Request, code_id: str, db: Session = Depends(get_db)):
    """What a scan shows first: who made it and what for. A position is in it only for a place that stays put."""
    code = _code(code_id, db)
    return {"kind": code.kind, "approve": code.approve, "head": code.head, "left": code.ends_at - int(time.time())}


@router.post("/{code_id}/join", status_code=201)
@limiter.limit("600/minute")
def join(request: Request, code_id: str, body: Mine, db: Session = Depends(get_db)):
    code = _code(code_id, db)
    if code.kind == "spot":  # it can last a year: those who came long ago make room
        db.query(MeetPerson).filter(MeetPerson.code_id == code_id, MeetPerson.no != 1, MeetPerson.seen_at < int(time.time()) - 3 * 3600).delete(synchronize_session=False)
    for _ in range(6):  # two people can scan in the same moment
        count, last = db.query(func.count(MeetPerson.id), func.max(MeetPerson.no)).filter(MeetPerson.code_id == code_id).one()
        if count >= MOST:
            raise HTTPException(409, f"This code is full: {MOST} people")
        p, key = _add(db, code, (last or 1) + 1, "waiting" if code.approve else "in", body)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            code = _code(code_id, db)
            continue
        return {"key": key, **_view(db, code, p)}
    raise HTTPException(503, "Many people are joining. Try again")


@router.get("/{code_id}")
@limiter.limit("6000/minute")
def look(request: Request, code_id: str, x_key: Optional[str] = Header(None), db: Session = Depends(get_db)):
    code = _code(code_id, db)
    return _view(db, code, _me(code, x_key, db))


@router.put("/{code_id}/me")
@limiter.limit("6000/minute")
def move(request: Request, code_id: str, body: Mine, x_key: Optional[str] = Header(None), db: Session = Depends(get_db)):
    """My newest position, or an empty one to stop showing it. Only the last is kept: there is no trail."""
    code = _code(code_id, db)
    me = _me(code, x_key, db)
    if me.state == "out":
        raise HTTPException(403, "You are not on this code")
    now = int(time.time())
    me.blob, me.showing, me.blob_at, me.seen_at = body.blob, body.showing and bool(body.blob), now, now
    db.commit()
    return _view(db, code, me)


@router.put("/{code_id}/me/voice", status_code=204)
@limiter.limit("240/minute")
def talk(request: Request, code_id: str, body: Voice, x_key: Optional[str] = Header(None), db: Session = Depends(get_db)):
    """A few spoken seconds for those who can see me. Only the last one is kept."""
    code = _code(code_id, db)
    me = _me(code, x_key, db)
    if me.state != "in":
        raise HTTPException(403, "You are not on this code")
    me.voice, me.voice_no = body.voice, me.voice_no + 1
    db.commit()


@router.get("/{code_id}/people/{no}/voice")
@limiter.limit("1200/minute")
def hear(request: Request, code_id: str, no: int, x_key: Optional[str] = Header(None), db: Session = Depends(get_db)):
    code = _code(code_id, db)
    me = _me(code, x_key, db)
    p = db.query(MeetPerson).filter(MeetPerson.code_id == code.id, MeetPerson.no == no).first()
    if not p or not _sees(code, me, p) or not p.voice:
        raise HTTPException(404, "That message is gone")
    return {"voice": p.voice, "no": p.voice_no}


@router.delete("/{code_id}/me", status_code=204)
def leave(code_id: str, x_key: Optional[str] = Header(None), db: Session = Depends(get_db)):
    code = _code(code_id, db)
    me = _me(code, x_key, db)
    if me.no == 1:
        _drop(db, MeetCode.id == code.id)
        return
    db.delete(me)
    db.commit()


@router.put("/{code_id}/people/{no}")
def decide(code_id: str, no: int, body: Decide, x_key: Optional[str] = Header(None), db: Session = Depends(get_db)):
    code = _code(code_id, db)
    me = _maker(code, x_key, db)
    p = db.query(MeetPerson).filter(MeetPerson.code_id == code.id, MeetPerson.no == no, MeetPerson.no != 1).first()
    if not p:
        raise HTTPException(404, "They have left")
    p.state = body.state
    if body.state == "out":
        p.blob, p.showing, p.voice = "", False, ""
    db.commit()
    return _view(db, code, me)


@router.post("/{code_id}/more")
def more(code_id: str, body: More, x_key: Optional[str] = Header(None), db: Session = Depends(get_db)):
    code = _code(code_id, db)
    me = _maker(code, x_key, db)
    if code.kind == "spot":
        code.ends_at = min(int(time.time()) + SPOT_MAX * 60, code.ends_at + body.minutes * 60)
    else:
        code.ends_at = min(code.made_at + LIVE_MAX * 60, code.ends_at + body.minutes * 60)
    db.commit()
    return _view(db, code, me)


@router.delete("/{code_id}", status_code=204)
def end(code_id: str, x_key: Optional[str] = Header(None), db: Session = Depends(get_db)):
    code = _code(code_id, db)
    _maker(code, x_key, db)
    _drop(db, MeetCode.id == code.id)
