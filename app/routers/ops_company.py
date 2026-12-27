"""
What large organisations ask for: safe sign-in, the company's own account
(OpenID Connect), the record of changes, and all buildings on one page.
"""
import csv
import datetime as dt
import io
import ipaddress
import json
import logging
import os
import secrets
import socket
import time
from urllib.parse import quote, urlencode, urlparse

import requests
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from jose import JWTError, jwt
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .. import auth, models, ops_core as core, ops_models as m, ops_people as people, record, safe_login
from ..auth import limiter
from ..database import get_db
from ..ops_core import Actor, get_actor, get_boss
from .ops_desk import _safe, _tz
from .ops_office import _count, _like

logger = logging.getLogger("findme.company")
router = APIRouter(tags=["get-me, company"])
WORK = "/facilities/{facility_id}/ops/work"
FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://find-me.wittyhub.co").rstrip("/")


# ---------- Two-step sign-in ----------

class CodeIn(BaseModel):
    secret: str = Field(..., min_length=16, max_length=64)
    code: str = Field(..., min_length=6, max_length=12)


class PasswordIn(BaseModel):
    password: str = Field(..., min_length=1, max_length=200)


def _person(actor: Actor, db: Session):
    return actor.member or db.get(models.User, int(actor.key[1:]))


@router.post(WORK + "/two-step")
def two_step_begin(actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    person = _person(actor, db)
    return safe_login.begin(getattr(person, "email", None) or person.login)


@router.post(WORK + "/two-step/on")
@limiter.limit("120/minute")
def two_step_on(request: Request, payload: CodeIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    return {"spare": safe_login.confirm(db, _person(actor, db), payload.secret, payload.code)}


@router.post(WORK + "/two-step/off", status_code=204)
@limiter.limit("10/minute")
def two_step_off(request: Request, payload: PasswordIn, actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    person = _person(actor, db)
    if not person.hashed_password or not auth.verify_password(payload.password, person.hashed_password):
        raise HTTPException(422, "That password isn't right")
    person.two_step = None
    db.commit()


@router.post(WORK + "/members/{member_id}/two-step/reset", status_code=204)
def reset_two_step(member_id: int, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    """For someone who lost their phone and their spare codes."""
    p = core.get_row(db, m.Member, actor.fid, member_id)
    if p.role == "manager" and actor.role != "owner":
        raise HTTPException(403, "Only the owner can do that for a manager")
    p.two_step, p.token_no = None, p.token_no + 1
    db.commit()
    core.forget_tokens(actor.fid)


@router.post(WORK + "/sign-out-all")
def sign_out_all(actor: Actor = Depends(get_actor), db: Session = Depends(get_db)):
    """Every phone and computer is signed out; this one gets a new key."""
    person = _person(actor, db)
    person.token_no = (person.token_no or 0) + 1
    db.query(m.PushSub).filter(m.PushSub.who_key == actor.key).delete()
    db.commit()
    core.forget_tokens(actor.fid)
    return {"token": core.member_token(person) if actor.member else auth.create_access_token(person.id, person.organization_id, person.token_no)}


# ---------- The company's own sign-in ----------

class SsoIn(BaseModel):
    issuer: str = Field("", max_length=300)
    client_id: str = Field("", max_length=300)
    client_secret: str = Field("", max_length=500)
    name: str = Field("", max_length=60)


_found = {}  # issuer -> (until, addresses, keys)
LOCAL_OK = os.environ.get("SSO_ALLOW_LOCAL") == "1"  # tests only


def _reach(url: str):
    """Only real, public, encrypted addresses: a set-up form must not become a way into our own network."""
    u = urlparse(url)
    if LOCAL_OK and u.hostname == "127.0.0.1":
        return
    if u.scheme != "https" or not u.hostname or u.username or u.port not in (None, 443):
        raise HTTPException(422, "The address must start with https://")
    try:
        found = {ipaddress.ip_address(x[4][0]) for x in socket.getaddrinfo(u.hostname, 443, proto=socket.IPPROTO_TCP)}
    except OSError:
        raise HTTPException(422, "That address can't be found")
    if not found or any(not ip.is_global for ip in found):
        raise HTTPException(422, "That address can't be used")


def _fetch(method: str, url: str, **more) -> dict:
    _reach(url)
    try:
        r = requests.request(method, url, timeout=8, allow_redirects=False, **more)
        return r.json() if r.ok else {}
    except (requests.RequestException, ValueError):
        return {}


def _provider(issuer: str) -> dict:
    until, info, keys = _found.get(issuer, (0, None, None))
    if until < time.time():
        info = _fetch("GET", issuer.rstrip("/") + "/.well-known/openid-configuration")
        if info.get("issuer", "").rstrip("/") != issuer.rstrip("/") or not all(info.get(k) for k in ("authorization_endpoint", "token_endpoint", "jwks_uri")):
            raise HTTPException(422, "That isn't the address of a company sign-in. Ask your IT team for the “issuer” address.")
        keys = _fetch("GET", info["jwks_uri"])
        _found[issuer] = (time.time() + 3600, info, keys)
    return {**info, "keys": keys}


def _callback(request: Request) -> str:
    base = str(request.base_url).rstrip("/")
    return (base if LOCAL_OK else base.replace("http://", "https://", 1)) + "/sso/callback"


@router.get(WORK + "/sso")
def see_sso(request: Request, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    return {**core.load_config(actor.facility, db)[1]["sso"], "callback": _callback(request)}


@router.put(WORK + "/sso")
def save_sso(payload: SsoIn, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    if actor.role != "owner":
        raise HTTPException(403, "Only the owner can do this")
    row = core.ensure_config(actor.facility, db, lock=True)
    _, config = core.load_config(actor.facility, db)
    issuer = payload.issuer.strip()
    if issuer:
        _found.pop(issuer, None)
        _provider(issuer)
        if not payload.client_id.strip():
            raise HTTPException(422, "Add the client ID your IT team gave you")
    config["sso"] = {"issuer": issuer, "client_id": payload.client_id.strip(), "name": payload.name.strip()}
    if not issuer:
        config["safe"]["sso_only"] = False
    row.data = json.dumps(config)
    name = f"sso{actor.fid}"
    old = db.query(m.OpsSecret).filter(m.OpsSecret.name == name).first()
    if payload.client_secret:
        if old:
            old.value = payload.client_secret
        else:
            db.add(m.OpsSecret(name=name, value=payload.client_secret))
    elif not issuer and old:
        db.delete(old)
    db.commit()
    core.touch(actor.fid)
    return config["sso"]


@router.get("/facilities/{facility_id}/ops/sso")
def sso_offered(facility_id: int, db: Session = Depends(get_db)):
    _, config = core.load_config(core.find_facility(facility_id, db), db)
    return {"on": bool(config["sso"]["issuer"]), "name": config["sso"]["name"], "only": config["safe"]["sso_only"]}


@router.get("/facilities/{facility_id}/ops/sso/start")
@limiter.limit("600/minute")
def sso_start(request: Request, facility_id: int, db: Session = Depends(get_db)):
    _, config = core.load_config(core.find_facility(facility_id, db), db)
    if not config["sso"]["issuer"]:
        raise HTTPException(404, "This building has no company sign-in")
    info, nonce = _provider(config["sso"]["issuer"]), secrets.token_urlsafe(16)
    state = jwt.encode({"kind": "sso", "fid": facility_id, "nonce": nonce, "exp": core.now() + dt.timedelta(minutes=10)}, auth.SECRET_KEY, algorithm=auth.ALGORITHM)
    go = RedirectResponse(info["authorization_endpoint"] + ("&" if "?" in info["authorization_endpoint"] else "?") + urlencode({"response_type": "code", "client_id": config["sso"]["client_id"], "redirect_uri": _callback(request), "scope": "openid email profile", "state": state, "nonce": nonce}), 302)
    go.set_cookie("sso", nonce, max_age=600, httponly=True, secure=not LOCAL_OK, samesite="lax", path="/sso")  # the answer must come back to the browser that asked
    return go


@router.get("/sso/callback")
@limiter.limit("600/minute")
def sso_callback(request: Request, code: str = "", state: str = "", db: Session = Depends(get_db)):
    data = auth.decode_access_token(state) or {}
    if data.get("kind") != "sso" or not secrets.compare_digest(request.cookies.get("sso", ""), data.get("nonce", "-")):
        return RedirectResponse(FRONTEND_URL + "/#sso-error=" + quote("That took too long. Please try again."), 302)
    facility = core.find_facility(data["fid"], db)
    home = f"{FRONTEND_URL}/?facility={facility.slug}"

    def sorry(text):
        return RedirectResponse(home + "#sso-error=" + quote(text), 302)

    _, config = core.load_config(facility, db)
    sso = config["sso"]
    if not sso["issuer"] or not code:
        return sorry("Your company did not let you sign in.")
    info = _provider(sso["issuer"])
    secret = db.query(m.OpsSecret.value).filter(m.OpsSecret.name == f"sso{facility.id}").scalar()
    reply = _fetch("POST", info["token_endpoint"], data={"grant_type": "authorization_code", "code": code, "redirect_uri": _callback(request), "client_id": sso["client_id"], **({"client_secret": secret} if secret else {})})
    claims = None
    for fresh in (False, True):
        try:
            claims = jwt.decode(reply.get("id_token", ""), info["keys"], algorithms=["RS256", "ES256", "PS256"], audience=sso["client_id"], issuer=info["issuer"], options={"verify_at_hash": False})
            break
        except JWTError:
            if fresh:
                logger.warning("Company sign-in for %s was refused", facility.slug)
                return sorry("Your company's answer could not be checked. Please tell your IT team.")
            _found.pop(sso["issuer"], None)  # the company may have changed its keys
            info = _provider(sso["issuer"])
    if claims.get("nonce") != data["nonce"]:
        return sorry("That took too long. Please try again.")
    names = [str(claims[k]).strip().lower() for k in ("email", "preferred_username", "upn") if claims.get(k) and not (k == "email" and claims.get("email_verified") is False)]
    member = db.query(m.Member).filter(m.Member.facility_id == facility.id, m.Member.active.is_(True), m.Member.login.in_(names)).first() if names else None
    if not member:
        return sorry(f"You are not on the staff list yet. Ask a manager to add {names[0] if names else 'you'}.")
    if not member.hashed_password:
        member.hashed_password = auth.hash_password(secrets.token_hex(24))  # joined; the company account is the only way in
        member.invite_hash = None
        db.commit()
    record.write(db, "Signed in with the company account", fid=facility.id, key=f"m{member.id}", who=member.name, role=member.role, ip=auth.client_ip(request))
    back = RedirectResponse(home + "#sso=" + core.member_token(member, hours=16), 302)  # the company is asked again next day; after the #: it reaches no server log
    back.delete_cookie("sso", path="/sso")
    return back


# ---------- The record of changes ----------

def _lines(actor: Actor, db: Session, q: str):
    rows = db.query(m.Audit).filter(or_(m.Audit.facility_id == actor.fid, (m.Audit.facility_id.is_(None)) & (m.Audit.organization_id == actor.facility.organization_id)) if actor.role == "owner" else m.Audit.facility_id == actor.fid)
    if q.strip():
        rows = rows.filter(or_(*[c.ilike(_like(q), escape="\\") for c in (m.Audit.who, m.Audit.act, m.Audit.detail)]))
    return rows.order_by(m.Audit.id.desc())


@router.get(WORK + "/audit")
def audit(q: str = "", before: int = 0, actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    rows = _lines(actor, db, q)
    return [{"id": x.id, "at": core.iso(x.at), "who": x.who or "", "role": x.role or "", "act": x.act, "detail": x.detail or "", "ip": x.ip or ""} for x in (rows.filter(m.Audit.id < before) if before else rows).limit(100).all()]


@router.get(WORK + "/audit-export")
def audit_export(actor: Actor = Depends(get_boss), db: Session = Depends(get_db)):
    tz, out = _tz(actor, db), io.StringIO()
    w = csv.writer(out)
    w.writerow(["When", "Who", "Role", "What", "Details", "Internet address"])
    for x in _lines(actor, db, "").limit(200000).yield_per(1000):
        w.writerow([core.to_local(x.at, tz).strftime("%Y-%m-%d %H:%M:%S"), _safe(x.who), x.role, x.act, _safe(x.detail), x.ip])
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{actor.facility.slug}-changes.csv"'})


# ---------- Every building on one page ----------

@router.get("/company/today")
def company_today(user: models.User = Depends(auth.get_current_user), db: Session = Depends(get_db)):
    """For the owner: each building in one line, the worst first."""
    out = []
    for f in db.query(models.Facility).filter(models.Facility.organization_id == user.organization_id).order_by(models.Facility.name).all():
        row, config = core.load_config(f, db)
        line = {"id": f.id, "slug": f.slug, "name": f.name, "on": bool(row and config["on"])}
        if line["on"]:
            today = core.today(core.zone(config))
            book = people.Book(db, f, config, today, today)
            count = lambda model, *x: db.query(func.count(model.id)).filter(model.facility_id == f.id, *x).scalar()
            line.update(people=_count([book.day(p, today) for p in book.people]), staff=len(book.people), used=bool(book.opened), emergency=bool(core.live_emergency(f.id)), jobs=count(m.Job, m.Job.status.in_(core.OPEN), m.Job.kind != "feedback"),
                        late=count(m.Job, m.Job.status.in_(core.OPEN), m.Job.kind != "feedback", m.Job.due_at < core.now()), urgent=count(m.Job, m.Job.status.in_(core.OPEN), m.Job.priority == "urgent"), asks=count(m.Ask, m.Ask.status == "pending"), reports=count(m.StaffReport, m.StaffReport.status == "sent"))
        out.append(line)
    return sorted(out, key=lambda x: (not x.get("emergency"), not x["on"], -x.get("urgent", 0), -x.get("late", 0), x["name"].lower()))
