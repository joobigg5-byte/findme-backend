"""
Shared parts of Get-Me operations: who is asking, what the building has
switched on, "something changed" signals, and phone alerts.
"""
import datetime as dt
import json
import logging
import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException, Request
from fastapi.security import OAuth2PasswordBearer
from jose import jwt
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import auth, models, ops_models as m
from .database import SessionLocal, get_db

logger = logging.getLogger("findme.ops")
bearer = OAuth2PasswordBearer(tokenUrl="auth/login", auto_error=False)
MEMBER_DAYS = 30


def now() -> dt.datetime:
    return dt.datetime.utcnow()


def iso(value):
    if value is None:
        return None
    return value.isoformat(timespec="seconds") + "Z" if isinstance(value, dt.datetime) else value.isoformat()


def new_code() -> str:
    """96 random bits: the only key a visitor needs, and not one that can be guessed."""
    return secrets.token_urlsafe(12)


# ---------- What a building starts with ----------

PRIORITIES = ("low", "normal", "high", "urgent")
MODULES = ("requests", "bookings", "queues", "visitors", "lost", "permits", "feedback")


def _cat(name, team, priority="normal", icon="help"):
    return {"name": name, "team": team, "priority": priority, "icon": icon}


COMMON = [
    _cat("Cleaning or spill", "Cleaning", "normal", "sun"), _cat("Something is broken", "Maintenance", "normal", "door"),
    _cat("Safety or security", "Security", "urgent", "alert"), _cat("Help with access", "Front desk", "high", "heart"),
    _cat("Question", "Front desk", "normal", "user"),
]
BY_TYPE = {
    "mall": ([_cat("Parking", "Security", "normal", "parking"), _cat("Lost child or adult", "Security", "urgent", "alert")], ["Tenant relations"]),
    "church": ([_cat("Prayer request", "Pastoral care", "normal", "heart"), _cat("Talk to a leader", "Pastoral care", "normal", "user")], ["Pastoral care", "Ushers"]),
    "government": ([_cat("Help with a form", "Front desk", "normal", "doc"), _cat("Complaint", "Management", "high", "alert")], ["Service counters"]),
    "hotel": ([_cat("Room service", "Housekeeping", "normal", "coffee"), _cat("Towels or toiletries", "Housekeeping", "normal", "bag"), _cat("Noise", "Security", "high", "alert")], ["Housekeeping"]),
    "hospital": ([_cat("Wheelchair or porter", "Porters", "high", "heart"), _cat("Interpreter", "Front desk", "high", "user")], ["Porters", "Nursing"]),
    "school": ([_cat("Report a concern", "Management", "high", "alert")], ["Administration"]),
    "transit": ([_cat("Lost luggage", "Front desk", "normal", "bag"), _cat("Special assistance", "Assistance", "high", "heart")], ["Assistance"]),
    "museum": ([_cat("Group visit", "Front desk", "normal", "user")], ["Galleries"]),
    "venue": ([_cat("Seat problem", "Stewards", "normal", "user"), _cat("Behaviour nearby", "Stewards", "urgent", "alert"), _cat("Lost child or adult", "Stewards", "urgent", "alert")], ["Stewards"]),
    "rental": ([_cat("Help getting in", "Host", "high", "door"), _cat("Something is missing", "Host", "normal", "bag")], ["Host"]),
    "apartments": ([_cat("Repair in my home", "Maintenance", "normal", "door"), _cat("Noise", "Security", "high", "alert"), _cat("Parking", "Front desk", "normal", "parking")], []),
    "house": ([_cat("Message for the family", "Family", "normal", "heart")], ["Family"]),
    "gym": ([_cat("Machine is broken", "Maintenance", "high", "alert"), _cat("Classes and trainers", "Trainers", "normal", "user")], ["Trainers"]),
    "office": ([_cat("Room set-up", "Facilities", "normal", "meeting"), _cat("IT help", "IT", "normal", "monitor")], ["IT", "Facilities"]),
}
STARTER_CHECKLISTS = [
    {"name": "Opening walk-round", "team": "Security", "repeat": "daily", "on_day": 0, "due_time": "09:00",
     "items": ["Entrances and emergency exits are clear and unlock from inside", "Lights work in public areas", "Lifts and escalators are running", "Floors are dry and clean", "Signs and QR codes are in place"]},
    {"name": "Toilets check", "team": "Cleaning", "repeat": "daily", "on_day": 0, "due_time": "12:00",
     "items": ["Clean and dry", "Soap, paper and water available", "Nothing leaking or broken"]},
    {"name": "Closing walk-round", "team": "Security", "repeat": "daily", "on_day": 0, "due_time": "21:00",
     "items": ["Everyone has left public areas", "Doors and shutters are locked", "Equipment is switched off", "Anything unusual is reported"]},
    {"name": "Weekly safety check", "team": "Maintenance", "repeat": "weekly", "on_day": 0, "due_time": "11:00",
     "items": ["Fire extinguishers are in place and in date", "Alarm panel shows no faults", "Emergency lights work", "First-aid boxes are full"]},
]


def defaults(kind: str) -> dict:
    extra, teams = BY_TYPE.get(kind or "", ([], []))
    base = ["Front desk", "Cleaning", "Maintenance", "Security", "Management"]
    return {
        "on": False,
        "modules": {k: k in ("requests", "visitors", "lost", "feedback") for k in MODULES},
        "teams": base + [t for t in teams if t not in base],
        "categories": COMMON + extra,
        "minutes": {"urgent": 15, "high": 60, "normal": 240, "low": 1440},  # time to finish a job
        "timezone": "UTC",
        "emergency_number": "",
        "assembly_point": "",
        "keep_days": 90,
        "visitor_rules": "",
        "links": [],
        "ask_contact": False,
        "safe": {"two_step": False, "sso_only": False},
        "sso": {"issuer": "", "client_id": "", "name": ""},
        "office": {"days": [0, 1, 2, 3, 4], "start": "08:00", "end": "17:00", "late_after": 15, "place": "note", "metres": 300,
                   "report": "daily", "report_by": "17:00", "leave_days": 20, "holidays": []},
    }


def load_config(facility: models.Facility, db: Session):
    """-> (row or None, settings). Settings saved by an older version gain the new keys."""
    row = db.query(m.OpsConfig).filter(m.OpsConfig.facility_id == facility.id).first()
    data = defaults(facility.template_type)
    if row:
        saved = json.loads(row.data)
        data.update({k: v for k, v in saved.items() if k in data and k not in ("modules", "office", "safe", "sso")})
        data["modules"].update({k: bool(v) for k, v in saved.get("modules", {}).items() if k in MODULES})
        for part in ("office", "safe", "sso"):
            data[part].update({k: v for k, v in saved.get(part, {}).items() if k in data[part]})
    return row, data


def zone(config: dict) -> ZoneInfo:
    try:
        return ZoneInfo(config.get("timezone") or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def to_utc(local: dt.datetime, tz: ZoneInfo) -> dt.datetime:
    return local.replace(tzinfo=tz).astimezone(dt.timezone.utc).replace(tzinfo=None)


def to_local(value: dt.datetime, tz: ZoneInfo) -> dt.datetime:
    return value.replace(tzinfo=dt.timezone.utc).astimezone(tz).replace(tzinfo=None)


def today(tz: ZoneInfo) -> dt.date:
    return to_local(now(), tz).date()


def day_bounds(day: dt.date, tz: ZoneInfo):
    start = dt.datetime.combine(day, dt.time())
    return to_utc(start, tz), to_utc(start + dt.timedelta(days=1), tz)


def find_facility(facility_id: int, db: Session) -> models.Facility:
    facility = db.query(models.Facility).filter(models.Facility.id == facility_id).first()
    if not facility:
        raise HTTPException(404, "Facility not found")
    return facility


# ---------- Who is asking ----------

class Actor:
    """A signed-in person working in one facility: the owner, or a member of the team."""

    def __init__(self, facility, key, name, role, team="", place_id=None, member=None):
        self.facility, self.key, self.name, self.role = facility, key, name, role
        self.team, self.place_id, self.member = team or "", place_id, member

    @property
    def fid(self):
        return self.facility.id

    @property
    def boss(self):
        return self.role in ("owner", "manager")

    @property
    def head(self):
        """May lead people: the owner and managers everyone, a team leader their own team."""
        return self.boss or self.role == "lead"

    def leads(self, member) -> bool:
        return self.boss or (self.role == "lead" and bool(self.team) and member.team == self.team and member.role != "manager" and member.id != self.member.id)

    @property
    def crew(self):
        return self.role != "tenant"

    def need_boss(self):
        if not self.boss:
            raise HTTPException(403, "Ask a manager to do this")

    def need_crew(self):
        if not self.crew:
            raise HTTPException(403, "This part is for the building's own team")


def member_token(member: m.Member, hours: int = 0) -> str:
    payload = {"kind": "member", "mid": member.id, "fid": member.facility_id, "n": member.token_no,
               "exp": now() + (dt.timedelta(hours=hours) if hours else dt.timedelta(days=MEMBER_DAYS))}
    return jwt.encode(payload, auth.SECRET_KEY, algorithm=auth.ALGORITHM)


def _signed_out():
    return HTTPException(401, "Please sign in again", headers={"WWW-Authenticate": "Bearer"})


def actor_from_token(token: str, facility_id: int, db: Session) -> Actor:
    payload = auth.decode_access_token(token or "")
    if not payload:
        raise _signed_out()
    if payload.get("kind") == "member":
        if payload.get("fid") != facility_id:
            raise HTTPException(404, "Facility not found")
        member = db.query(m.Member).filter(m.Member.id == payload.get("mid"), m.Member.facility_id == facility_id).first()
        if not member or not member.active or member.token_no != payload.get("n"):
            raise _signed_out()
        return Actor(find_facility(facility_id, db), f"m{member.id}", member.name, member.role, member.team, member.place_id, member)
    if payload.get("kind") or not payload.get("sub"):
        raise _signed_out()
    user = db.query(models.User).filter(models.User.id == int(payload["sub"])).first()
    if not user or (user.token_no or 0) != payload.get("n", 0):
        raise _signed_out()
    facility = db.query(models.Facility).filter(
        models.Facility.id == facility_id, models.Facility.organization_id == user.organization_id).first()
    if not facility:
        raise HTTPException(404, "Facility not found")
    return Actor(facility, f"o{user.id}", user.organization.name, "owner", "Management")


def get_actor(facility_id: int, request: Request, token: str = Depends(bearer), db: Session = Depends(get_db)) -> Actor:
    actor = actor_from_token(token, facility_id, db)
    request.state.who = (facility_id, None, actor.key, actor.name, actor.role)  # for the record of changes
    return actor


def get_head(actor: "Actor" = Depends(get_actor)) -> "Actor":
    if not actor.head:
        raise HTTPException(403, "Ask a manager to do this")
    return actor


def get_crew(actor: Actor = Depends(get_actor)) -> Actor:
    actor.need_crew()
    return actor


def get_boss(actor: Actor = Depends(get_actor), db: Session = Depends(get_db)) -> Actor:
    actor.need_boss()
    if actor.member and not actor.member.two_step and load_config(actor.facility, db)[1]["safe"]["two_step"]:
        raise HTTPException(403, "Turn on two-step sign-in first: Office, then Safe sign-in")
    return actor


# ---------- "Something changed" ----------
# Open screens ask every few seconds. The answer comes from memory, so a
# quiet building never wakes the database.

_lock = threading.Lock()
_boot = secrets.token_hex(3)
_marks = {}  # facility id -> {"work": n, "guest": n}
_personal = {}  # facility id -> {who: n}
_live = {}  # facility id -> the running emergency, or None
_checked = {}  # facility id -> when overdue jobs were last looked for
_allowed = {}  # (token tail, facility id) -> until


def touch(facility_id: int, guest: bool = False, only=None):
    """only: the people it matters to. In a company of thousands, one private message must not wake every phone."""
    with _lock:
        mark = _marks.setdefault(facility_id, {"work": 0, "guest": 0})
        if only is not None:
            mine = _personal.setdefault(facility_id, {})
            for key in only:
                mine[key] = mine.get(key, 0) + 1
            return
        mark["work"] += 1
        if guest:
            mark["guest"] += 1


def marks(facility_id: int) -> dict:
    with _lock:
        mark = _marks.setdefault(facility_id, {"work": 0, "guest": 0})
        return {k: f"{_boot}{v}" for k, v in mark.items()}


def work_mark(facility_id: int, key: str) -> str:
    with _lock:
        return f"{_boot}{_marks.setdefault(facility_id, {'work': 0, 'guest': 0})['work']}.{_personal.get(facility_id, {}).get(key, 0)}"


def key_of(token: str) -> str:
    """Whose token this is, without the database. Only for signals: rights are checked elsewhere."""
    p = auth.decode_access_token(token or "") or {}
    return f"m{p.get('mid')}" if p.get("kind") == "member" else f"o{p.get('sub')}"


def live_emergency(facility_id: int, db_open=SessionLocal):
    with _lock:
        if facility_id in _live:
            return _live[facility_id]
    db = db_open()
    try:
        return set_live(facility_id, db)
    finally:
        db.close()


def set_live(facility_id: int, db: Session):
    """What visitors may know about a running emergency."""
    e = db.query(m.Emergency).filter(m.Emergency.facility_id == facility_id, m.Emergency.ended_at.is_(None)).order_by(m.Emergency.id.desc()).first()
    value = None
    if e:
        updates = db.query(m.EmergencyEvent).filter(m.EmergencyEvent.emergency_id == e.id, m.EmergencyEvent.kind == "update").order_by(m.EmergencyEvent.id.desc()).limit(5).all()
        _, config = load_config(find_facility(facility_id, db), db)
        value = {"id": e.id, "kind": e.kind, "drill": e.drill, "message": e.message or "", "started_at": iso(e.started_at),
                 "updates": [{"text": u.text, "at": iso(u.at)} for u in updates],
                 "assembly_point": config["assembly_point"], "emergency_number": config["emergency_number"]}
    with _lock:
        if len(_live) > 5000:
            _live.clear()
        _live[facility_id] = value
    return value


def pulse_allowed(token: str, facility_id: int, db_open=SessionLocal) -> bool:
    """Checks a staff token against the database at most every five minutes."""
    key, t = (token[-60:], facility_id), time.time()
    with _lock:
        if _allowed.get(key, 0) > t:
            return True
    db = db_open()
    try:
        actor_from_token(token, facility_id, db)
    finally:
        db.close()
    with _lock:
        if len(_allowed) > 20000:
            _allowed.clear()
        _allowed[key] = t + 300
    return True


def forget_tokens(facility_id: int):
    with _lock:
        for key in [k for k in _allowed if k[1] == facility_id]:
            _allowed.pop(key, None)


def due_for_check(facility_id: int, every: int = 60) -> bool:
    t = time.time()
    with _lock:
        if _checked.get(facility_id, 0) + every > t:
            return False
        _checked[facility_id] = t
        return True


_tries = {}  # what -> times of recent wrong tries


def few_tries(key: str, most: int, seconds: int) -> bool:
    with _lock:
        _tries[key] = [t for t in _tries.get(key, []) if t > time.time() - seconds]
        return len(_tries[key]) < most


def count_try(key: str):
    with _lock:
        if len(_tries) > 20000:
            _tries.clear()
        _tries.setdefault(key, []).append(time.time())


def clear_tries(key: str):
    with _lock:
        _tries.pop(key, None)


# ---------- Phone alerts (Web Push) ----------

PUSH_HOSTS = re.compile(r"(^|\.)(fcm\.googleapis\.com|push\.services\.mozilla\.com|push\.apple\.com|notify\.windows\.com)$")
_vapid = None


def push_host_ok(endpoint: str) -> bool:
    """Only the browsers' own alert services, so this can't be aimed at anything else."""
    try:
        url = urlparse(endpoint)
        return url.scheme == "https" and url.port in (None, 443) and not url.username and bool(PUSH_HOSTS.search(url.hostname or ""))
    except ValueError:
        return False


def vapid_keys(db: Session):
    """-> (private key object, public key for the browser). Same key for ever, or phones would stop getting alerts."""
    global _vapid
    if _vapid:
        return _vapid
    import base64
    from cryptography.hazmat.primitives import serialization
    from py_vapid import Vapid02
    row = db.query(m.OpsSecret).filter(m.OpsSecret.name == "vapid").first()
    if not row:
        v = Vapid02()
        v.generate_keys()
        db.add(m.OpsSecret(name="vapid", value=v.private_pem().decode()))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
        row = db.query(m.OpsSecret).filter(m.OpsSecret.name == "vapid").first()
    v = Vapid02.from_pem(row.value.encode())
    raw = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    _vapid = (v, base64.urlsafe_b64encode(raw).rstrip(b"=").decode())
    return _vapid


def send_alerts(facility_id: int, keys, title: str, body: str, link: str = "", tag: str = "", urgent: bool = False):
    """Runs after the reply has gone out. keys: who to tell, e.g. ["m4", "o1"]."""
    keys = [k for k in set(keys) if k]
    if not keys:
        return
    from pywebpush import WebPushException, webpush
    db = SessionLocal()
    try:
        subs = db.query(m.PushSub.id, m.PushSub.endpoint, m.PushSub.p256dh, m.PushSub.auth).filter(m.PushSub.facility_id == facility_id, m.PushSub.who_key.in_(keys)).all()
        if not subs:
            return
        signer, _ = vapid_keys(db)
        slug = db.query(models.Facility.slug).filter(models.Facility.id == facility_id).scalar()
        url = f"/?facility={slug}&" + (link if link.startswith(("r=", "stay=", "q=")) else "work=" + quote(link.replace("=", ":", 1), safe=":~"))
        data = json.dumps({"title": title[:120], "body": body[:240], "url": url, "tag": tag, "urgent": urgent})
        db.rollback()  # nothing is held open while the phones are being called

        def send(s):
            try:
                webpush({"endpoint": s.endpoint, "keys": {"p256dh": s.p256dh, "auth": s.auth}}, data=data, vapid_private_key=signer,
                        vapid_claims={"sub": "https://wittyhub.co"}, ttl=3600, timeout=8, headers={"Urgency": "high" if urgent else "normal"})
            except WebPushException as e:
                if e.response is not None and e.response.status_code in (404, 410):  # that phone turned alerts off
                    return s.id
                else:
                    logger.warning("Alert not delivered: %s", str(e)[:200])
            except Exception as e:
                logger.warning("Alert not delivered: %s", str(e)[:200])

        if len(subs) == 1:
            off = [send(subs[0])]
        else:
            with ThreadPoolExecutor(min(16, len(subs))) as many:
                off = list(many.map(send, subs))
        off = [i for i in off if i]
        if off:
            db.query(m.PushSub).filter(m.PushSub.id.in_(off)).delete(synchronize_session=False)
            db.commit()
    finally:
        db.close()


def team_keys(db: Session, facility: models.Facility, team: str = "", roles=("manager", "lead", "staff"), managers=True):
    """Who hears about it: a team, plus the managers and the owner."""
    if team == "\0":  # no team, just whoever is in charge
        roles, team = ("manager",) if managers else (), ""
    q = db.query(m.Member.id).filter(m.Member.facility_id == facility.id, m.Member.active.is_(True), m.Member.role.in_(roles))
    if team:
        q = q.filter(or_(m.Member.team == team, m.Member.role == "manager") if managers else m.Member.team == team)
    keys = [f"m{i}" for (i,) in q]
    if managers:
        keys += [f"o{u.id}" for u in facility.organization.users]
    return keys


# ---------- Small shared helpers ----------

def add(db: Session, row, tries: int = 1):
    db.add(row)
    db.flush()
    return row


def check_place(db: Session, facility_id: int, place_id):
    if place_id is None:
        return None
    place = db.query(models.DirectoryItem).filter(models.DirectoryItem.id == place_id, models.DirectoryItem.facility_id == facility_id).first()
    if not place:
        raise HTTPException(400, "That place is not in this building's directory")
    return place


def get_row(db: Session, model, facility_id: int, row_id: int, lock: bool = False):
    q = db.query(model).filter(model.id == row_id, model.facility_id == facility_id)
    row = (q.with_for_update() if lock else q).first()
    if not row:
        raise HTTPException(404, "Not found")
    return row


def by_code(db: Session, model, facility_id: int, code: str, lock: bool = False):
    q = db.query(model).filter(model.code == code, model.facility_id == facility_id)
    row = (q.with_for_update() if lock else q).first()
    if not row:
        raise HTTPException(404, "Not found")
    return row


MAX_PHOTO = 1_500_000
MAX_FILE = 4_000_000
MAX_VIDEO = 8_000_000
VIDEO_SPACE = int(os.environ.get("VIDEO_MB", "200")) * 1_000_000  # for each building; the oldest videos make room


def image_type(content: bytes) -> str:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    raise HTTPException(415, "Use a JPG, PNG or WebP picture")


async def read_photo(request: Request) -> bytes:
    if int(request.headers.get("content-length") or 0) > MAX_PHOTO:
        raise HTTPException(413, "That picture is too large")
    content = b""
    async for chunk in request.stream():
        content += chunk
        if len(content) > MAX_PHOTO:
            raise HTTPException(413, "That picture is too large")
    image_type(content)
    return content


def file_type(content: bytes, name: str) -> str:
    """Looks at the file itself, not at what it says it is. Nothing here can run in a browser."""
    try:
        return image_type(content)
    except HTTPException:
        pass
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\x1aE\xdf\xa3"):
        return "audio/webm"
    if content.startswith(b"OggS"):
        return "audio/ogg"
    if content[4:8] == b"ftyp":
        return "audio/mp4"
    if content.startswith(b"ID3") or content[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf1", b"\xff\xf9"):
        return "audio/mpeg"
    office = {"docx": "wordprocessingml.document", "xlsx": "spreadsheetml.sheet", "pptx": "presentationml.presentation"}
    if content.startswith(b"PK\x03\x04") and ext in office:
        return "application/vnd.openxmlformats-officedocument." + office[ext]
    if content.startswith(b"\xd0\xcf\x11\xe0") and ext in ("doc", "xls", "ppt"):
        return "application/octet-stream"
    if ext in ("txt", "csv") and b"\x00" not in content[:4000]:
        return "application/octet-stream"
    raise HTTPException(415, "Send a picture, a PDF, a Word, Excel or PowerPoint file, or a voice note")


def video_type(content: bytes) -> str:
    if content.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    if content[4:8] == b"ftyp":
        return "video/mp4"
    raise HTTPException(415, "That video can't be used. Send an MP4 or WebM video.")


def make_room(db: Session, facility_id: int):
    """Videos fill a database fast. Beyond the space set aside for them, the oldest go; their picture and the message stay."""
    left = VIDEO_SPACE
    for i, size in db.query(m.OpsFile.id, func.length(m.OpsFile.content)).filter(m.OpsFile.facility_id == facility_id, m.OpsFile.mime.like("video/%")).order_by(m.OpsFile.id.desc()).all():
        left -= size
        if left < 0:
            db.query(m.ChatMessage).filter(m.ChatMessage.facility_id == facility_id, m.ChatMessage.photo_id == i).update({"photo_id": None}, synchronize_session=False)
            db.query(m.OpsFile).filter(m.OpsFile.id == i).delete(synchronize_session=False)


async def read_file(request: Request, name: str, video: bool = False):
    most, sorry = (MAX_VIDEO, "That video is too large. Send a shorter one.") if video else (MAX_FILE, "That file is too large. The most is 4 MB.")
    if int(request.headers.get("content-length") or 0) > most:
        raise HTTPException(413, sorry)
    content = b""
    async for chunk in request.stream():
        content += chunk
        if len(content) > most:
            raise HTTPException(413, sorry)
    return content, video_type(content) if video else file_type(content, name)


def file_view(db: Session, files_json) -> list:
    """-> what a screen needs to show each attached file."""
    ids = json.loads(files_json or "[]")
    if not ids:
        return []
    rows = {f.id: f for f in db.query(m.OpsFile.id, m.OpsFile.name, m.OpsFile.mime).filter(m.OpsFile.id.in_(ids)).all()}
    return [{"ref": photo_ref(i), "name": rows[i].name or "File", "mime": rows[i].mime} for i in ids if i in rows]


def keep_files(db: Session, facility_id: int, refs) -> str:
    """Attaches uploaded files to a record, so the daily clean-up leaves them alone."""
    ids = [photo_from_ref(db, facility_id, r) for r in refs or []]
    if ids:
        db.query(m.OpsFile).filter(m.OpsFile.id.in_(ids)).update({"kept": True}, synchronize_session=False)
    return json.dumps(ids)


def check_photo(db: Session, facility_id: int, photo_id):
    if photo_id is not None:
        get_row(db, m.OpsFile, facility_id, photo_id)
    return photo_id


def photo_ref(photo_id):
    """Pictures are handed out by signed reference, so nobody can ask for one by counting."""
    if photo_id is None:
        return None
    import hashlib
    import hmac
    sig = hmac.new(auth.SECRET_KEY.encode(), f"photo:{photo_id}".encode(), hashlib.sha256).hexdigest()[:24]
    return f"{photo_id}.{sig}"


def photo_from_ref(db: Session, facility_id: int, ref):
    if not ref:
        return None
    try:
        photo_id = int(ref.split(".")[0])
    except ValueError:
        raise HTTPException(404, "Picture not found")
    if not secrets.compare_digest(photo_ref(photo_id), ref):
        raise HTTPException(404, "Picture not found")
    return get_row(db, m.OpsFile, facility_id, photo_id).id


# ---------- Jobs: used by both the visitor and the team side ----------

OPEN = ("new", "accepted", "working", "waiting")
# Words that mean "now". They only ever raise a job's priority, never lower it. Whole words where a
# language puts spaces between them; any appearance where it doesn't.
URGENT = re.compile(r"\b(" + "|".join((
    r"fire|smoke|gas leak|unconscious|not breathing|bleeding|blood|collapsed|heart attack|weapon|gun|knife|fight|attack|trapped|stuck in (?:the )?(?:lift|elevator)|electric shock|bomb",  # English
    r"feu|incendie|fum[ée]e|inconsciente?|sang|arme|coinc[ée]e?s?|bombe",  # French
    r"fuego|incendio|humo|sangre|arma|atrapad[oa]s?|bomba",  # Spanish, Italian
    r"fogo|inc[êe]ndio|fuma[çc]a|sangue|pres[oa]s? no elevador|desmaiad[oa]|fumo|svenut[oa]",  # Portuguese, Italian
    r"feuer|rauch|brennt|bewusstlos|blutet|waffe|eingeschlossen|er is brand|brand in de|bloed|bewusteloos",  # German, Dutch
    r"yang[ıi]n|duman|bayg[ıi]n|kebakaran|pingsan|senjata|po[żz]ar|nieprzytomn[yae]|cháy|c[ứu]u v[ớo]i",  # Turkish, Indonesian, Polish, Vietnamese
    r"moshi|damu|silaha|wuta|ogya|gobara|ina m[óo]",  # Swahili, Hausa, Twi, Yoruba
    r"пожар|дым|кровь|оружие|без сознания|пожежа|дим",  # Russian, Ukrainian
)) + r")\b", re.I)
URGENT_ANY = re.compile("حريق|دخان|نزيف|فاقد الوعي|سلاح|محاصر|آتش|خون|आग|धुआ|धुएं|खून|बेहोश|हथियार|আগুন|ধোঁয়া|রক্ত|火灾|火災|着火|失火|起火|冒烟|昏迷|流血|武器|火事|煙が|意識不明|出血|閉じ込め|화재|불이 났|연기가 나|의식이 없|피가|ไฟไหม้|ควัน|เลือด|หมดสติ")


def sounds_urgent(*texts) -> bool:
    text = " ".join(t for t in texts if t)
    return bool(URGENT.search(text) or URGENT_ANY.search(text))


_next_due = {}


def ensure_config(facility: models.Facility, db: Session, lock: bool = False) -> m.OpsConfig:
    q = db.query(m.OpsConfig).filter(m.OpsConfig.facility_id == facility.id)
    row = (q.with_for_update() if lock else q).first()
    if not row:
        db.add(m.OpsConfig(facility_id=facility.id, data=json.dumps(defaults(facility.template_type))))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
        row = (q.with_for_update() if lock else q).first()
    return row


def make_job(db: Session, facility: models.Facility, config: dict, **data) -> m.Job:
    """Numbers it, finds the right team and deadline, and stores it. The caller commits."""
    row = ensure_config(facility, db, lock=True)
    row.job_no += 1
    category = next((c for c in config["categories"] if c["name"] == data.get("category")), None)
    if category:
        data.setdefault("team", category["team"])
        data.setdefault("priority", category["priority"])
    data.setdefault("priority", "normal")
    if data.get("kind") not in ("feedback", "lost") and sounds_urgent(data.get("title"), data.get("detail")):
        data["priority"] = "urgent"
    if data.get("kind") != "feedback":
        data["due_at"] = now() + dt.timedelta(minutes=config["minutes"][data["priority"]])
    job = m.Job(facility_id=facility.id, number=row.job_no, code=new_code(), **data)
    add(db, job)
    _next_due.pop(facility.id, None)
    return job


def job_event(db: Session, job: m.Job, who: str, text: str, kind: str = "note", public: bool = False, photo_id=None):
    return add(db, m.JobEvent(facility_id=job.facility_id, job_id=job.id, who=who, text=text, kind=kind, public=public, photo_id=photo_id))


def job_alert(job: m.Job, title: str):
    where = job.place_text or ""
    return dict(title=title, body=" · ".join(x for x in (job.title, where) if x), link=f"job={job.id}", tag=f"job{job.id}", urgent=job.priority == "urgent")


def check_overdue(facility_id: int):
    """Tells the managers about jobs past their deadline, once each. Cheap: it knows when the next one is due."""
    if _next_due.get(facility_id, 0) > time.time():
        return
    db = SessionLocal()
    try:
        facility = db.query(models.Facility).filter(models.Facility.id == facility_id).first()
        if not facility:
            return
        waiting = db.query(m.Job).filter(m.Job.facility_id == facility_id, m.Job.status.in_(OPEN), m.Job.due_at.isnot(None), m.Job.escalated_at.is_(None))
        late = waiting.filter(m.Job.due_at <= now()).with_for_update(skip_locked=True).limit(20).all()
        for job in late:
            job.escalated_at = now()
            job_event(db, job, "Get-Me", "Past its deadline. Managers have been told.", "status")
        db.commit()
        for job in late:
            keys = [f"m{job.assignee_id}"] if job.assignee_id else []
            send_alerts(facility_id, keys + team_keys(db, facility, roles=("manager",)), **job_alert(job, f"Overdue: job {job.number}"))
        nearest = waiting.order_by(m.Job.due_at).first()
        _next_due[facility_id] = (nearest.due_at - dt.datetime(1970, 1, 1)).total_seconds() if nearest else time.time() + 900
        if late:
            touch(facility_id)
    finally:
        db.close()


# ---------- Bookings ----------

BUSY = ("pending", "confirmed", "arrived")


def slots_for(db: Session, resource: m.Resource, day: dt.date, tz: ZoneInfo):
    """-> [(local start, utc start, utc end, places left)] for one day."""
    hours = json.loads(resource.hours_json).get(str(day.weekday()), [])
    step, out = dt.timedelta(minutes=resource.minutes), []
    for a, b in hours:
        at = dt.datetime.combine(day, dt.time.fromisoformat(a))
        end = dt.datetime.combine(day, dt.time.fromisoformat(b)) if b != "24:00" else dt.datetime.combine(day + dt.timedelta(days=1), dt.time())
        while at + step <= end:
            out.append((at, to_utc(at, tz), to_utc(at + step, tz)))
            at += step
    if not out:
        return []
    taken = db.query(m.Booking).filter(
        m.Booking.resource_id == resource.id, m.Booking.status.in_(BUSY),
        m.Booking.start_at < out[-1][2], m.Booking.end_at > out[0][1]).all()
    return [(local, a, b, max(0, resource.capacity - sum(1 for t in taken if t.start_at < b and t.end_at > a))) for local, a, b in out]


# ---------- Waiting lines ----------

def line_state(db: Session, line: m.Line) -> dict:
    waiting = db.query(m.Ticket).filter(m.Ticket.line_id == line.id, m.Ticket.status == "waiting").count()
    counters = db.query(m.Ticket).filter(m.Ticket.line_id == line.id, m.Ticket.status == "called").count()
    return {"waiting": waiting, "minutes": wait_minutes(line, waiting, counters), "counters": counters}


def wait_minutes(line: m.Line, ahead: int, counters: int) -> int:
    return round(ahead * line.avg_seconds / max(1, counters) / 60)


# ---------- Privacy ----------

def tidy(db: Session, facility: models.Facility, config: dict, tz: ZoneInfo):
    """Once a day: signs out forgotten visitors and removes personal details past the time the building chose."""
    row = db.query(m.OpsConfig).filter(m.OpsConfig.facility_id == facility.id).with_for_update().first()
    day = today(tz)
    if not row or row.tidied_on == day:
        db.rollback()
        return
    row.tidied_on = day
    midnight, _ = day_bounds(day, tz)
    db.query(m.Visit).filter(m.Visit.facility_id == facility.id, m.Visit.status.in_(("inside", "waiting")), m.Visit.in_at < midnight).update({"status": "left", "out_at": midnight}, synchronize_session=False)
    db.query(m.Ticket).filter(m.Ticket.facility_id == facility.id, m.Ticket.status.in_(("waiting", "called")), m.Ticket.created_at < midnight).update({"status": "left", "done_at": midnight}, synchronize_session=False)
    old = now() - dt.timedelta(days=config["keep_days"])
    db.query(m.Visit).filter(m.Visit.facility_id == facility.id, m.Visit.created_at < old).delete(synchronize_session=False)
    db.query(m.Ticket).filter(m.Ticket.facility_id == facility.id, m.Ticket.created_at < old).update({"name": ""}, synchronize_session=False)
    db.query(m.Booking).filter(m.Booking.facility_id == facility.id, m.Booking.end_at < old).update({"name": "Removed", "contact": "", "note": ""}, synchronize_session=False)
    closed = db.query(m.Job).filter(m.Job.facility_id == facility.id, m.Job.source == "visitor", m.Job.done_at < old)
    photos = [p for (p,) in closed.with_entities(m.Job.photo_id).filter(m.Job.photo_id.isnot(None)).all()]
    closed.update({"by_name": "", "contact": ""}, synchronize_session=False)
    if photos:
        db.query(m.Job).filter(m.Job.photo_id.in_(photos)).update({"photo_id": None}, synchronize_session=False)
        db.query(m.OpsFile).filter(m.OpsFile.id.in_(photos)).delete(synchronize_session=False)
    from . import door_models as d
    # pictures that were uploaded but never sent
    used = [db.query(c).filter(c.isnot(None)) for c in (m.Job.photo_id, m.JobEvent.photo_id, m.FoundItem.photo_id, m.ChatMessage.photo_id, d.Knock.photo_id, d.Parcel.photo_id, d.Report.photo_id)]
    q = db.query(m.OpsFile).filter(m.OpsFile.facility_id == facility.id, m.OpsFile.created_at < now() - dt.timedelta(days=1), m.OpsFile.kept.isnot(True))
    for u in used:
        q = q.filter(m.OpsFile.id.notin_(u))
    q.delete(synchronize_session=False)
    gone = db.query(d.Stay).filter(d.Stay.facility_id == facility.id, d.Stay.until_at < old)
    for (i,) in gone.with_entities(d.Stay.id).all():
        db.query(d.StayEvent).filter(d.StayEvent.stay_id == i).delete(synchronize_session=False)
    gone.update({"name": "Removed", "contact": "", "note": "", "entry": "", "plate": "", "signed": "", "arrival": ""}, synchronize_session=False)
    db.query(d.Report).filter(d.Report.facility_id == facility.id, d.Report.at < old).update({"name": "", "contact": "", "text": "", "photo_id": None}, synchronize_session=False)
    db.query(d.Knock).filter(d.Knock.facility_id == facility.id, d.Knock.created_at < old).delete(synchronize_session=False)
    db.query(d.Parcel).filter(d.Parcel.facility_id == facility.id, d.Parcel.given_at < old).update({"for_name": "Removed", "given_to": "", "note": "", "photo_id": None}, synchronize_session=False)
    db.query(d.Loan).filter(d.Loan.facility_id == facility.id, d.Loan.back_at < old).update({"contact": ""}, synchronize_session=False)
    db.query(d.DoorCheck).filter(d.DoorCheck.facility_id == facility.id, d.DoorCheck.why == "start", d.DoorCheck.at < old, d.DoorCheck.stay_id.in_(db.query(d.Stay.id).filter(d.Stay.facility_id == facility.id, d.Stay.name == "Removed"))).update({"who": "The guest"}, synchronize_session=False)
    from . import ops_people  # it builds on this file
    told = ops_people.daily(db, facility, config, tz)
    db.commit()
    return told
