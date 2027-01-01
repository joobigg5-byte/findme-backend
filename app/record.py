"""
The record of changes: who did what, when and from where.

Recorder watches every request that changes something, or downloads a list,
and writes one line after it succeeded. Private words (messages, notes,
passwords, health reasons) are never copied into it: it says that they
changed, not what they said.
"""
import json
import logging
import re

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from . import auth, ops_models as m
from .database import SessionLocal

logger = logging.getLogger("findme.record")

# Everyday traffic that is already kept elsewhere, or is private.
SKIP = {"pulse", "mark_point", "answer_knock", "say", "read_post", "vote", "add_photo", "add_file", "alerts_on", "alerts_off", "set_pin", "login", "tablet_clock", "signup", "forgot_password", "reset_password", "duty", "see_invite"}
WORDS = {
    "save_config": "Changed the set-up", "add_member": "Added someone", "add_many": "Added a staff list", "edit_member": "Changed a staff record", "invite_again": "Made a new invitation link", "accept": "Joined",
    "mark": "Corrected attendance", "decide": "Answered a request", "add_ask": "Asked for something", "send_report": "Sent a report", "change_report": "Changed a report", "saw_report": "Read or answered a report",
    "add_record": "Wrote into the registry", "move_record": "Moved or closed a letter", "add_job": "Made a job", "edit_job": "Changed a job", "add_note": "Wrote on a job", "check_job": "Checked finished work",
    "office_export": "Downloaded a list", "export": "Downloaded a list", "audit_export": "Downloaded this record", "tablet_link": "Made a shared tablet link", "payroll_key": "Made a payroll key", "give_pin": "Gave a tablet number",
    "add_paper": "Added a licence or certificate", "drop_paper": "Removed a licence or certificate", "add_asset": "Added equipment", "edit_asset": "Changed equipment", "asset_say": "Wrote on equipment", "add_stock": "Added a store item",
    "edit_stock": "Changed a store item", "move_stock": "Moved stock", "add_shift": "Added a shift", "drop_shift": "Removed a shift", "swap_shift": "Changed who works a shift", "add_post": "Wrote a notice", "drop_post": "Deleted a notice",
    "start_emergency": "Started an emergency alert", "end_emergency": "Ended an emergency alert", "emergency_say": "Wrote in an emergency", "visit_step": "Let a visitor in or out", "permit_step": "Decided about a work permit",
    "two_step_on": "Turned on two-step sign-in", "two_step_off": "Turned off two-step sign-in", "reset_two_step": "Reset someone's two-step sign-in", "sign_out_all": "Signed out on all devices", "save_sso": "Changed the company sign-in",
    "add_doors": "Added plaques", "edit_door": "Changed a plaque", "drop_door": "Removed a plaque", "new_door_code": "Made a new plaque code", "save_guide": "Changed a door guide", "add_stay": "Added a stay", "edit_stay": "Changed a stay", "step_stay": "Moved a stay on",
    "add_items": "Added to an inventory", "copy_items": "Copied an inventory", "edit_item": "Changed an inventory", "drop_item": "Removed from an inventory", "check_door": "Checked an inventory",
    "announce": "Announced an outage", "tell_everyone": "Told everyone about an outage", "mark_fixed": "Marked an outage as fixed",
    "hand_out": "Handed something out", "take_back": "Took something back", "it_is_here": "Said where a thing is", "add_many_assets": "Added a list of things", "add_round": "Made a round", "edit_round": "Changed a round", "add_parcel": "Took in a parcel", "give_parcel": "Gave out a parcel",
    "unsay": "Removed their own message", "add_group": "Made a chat group", "edit_group": "Changed a chat group",
}
SHOW = {"name", "login", "role", "team", "title", "active", "mark", "day", "time", "status", "kind", "way", "step", "to", "what", "days", "priority", "change", "qty", "low", "on", "modules", "office", "safe", "teams", "two_step", "sso_only", "audience", "from_day", "to_day",
        "amount", "subject", "drill", "issuer", "leave_days", "contract_until", "staff_no", "registry", "until", "every_days", "next_on", "assignee_id", "wants_check", "ok", "slug", "timezone", "emergency_number"}


def write(db, act: str, fid=None, org=None, key="", who="", role="", detail="", ip=""):
    db.add(m.Audit(facility_id=fid, organization_id=org, who_key=key, who=who[:200], role=role, act=act[:80], detail=detail[:600], ip=ip[:64]))
    db.commit()


def _plain(v) -> str:
    return {True: "yes", False: "no"}[v] if isinstance(v, bool) else ", ".join(map(str, v)) if isinstance(v, list) else str(v)


def _detail(db, params: dict, query: dict, body: bytes) -> str:
    name = lambda i: db.query(m.Member.name).filter(m.Member.id == i).scalar() if str(i).isdigit() else None
    out = [name(v) or f"member {v}" if k == "member_id" else f"{k.replace('_id', '')} {v}" for k, v in params.items() if k not in ("facility_id", "invite")]
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        data = {}
    for source in (query, data if isinstance(data, dict) else {}):
        for k, v in source.items():
            if v in (None, "", [], {}):
                continue
            if k in ("member_id", "assignee_id") and name(v):
                out.append(f"for {name(v)}")
            elif k in SHOW:
                out += [f"{a.replace('_', ' ')}: {_plain(b)}" for a, b in (v.items() if isinstance(v, dict) else [(k, v)])]
            elif k == "people":
                out.append(f"{len(v) if isinstance(v, list) else v} people")
            else:
                out.append(f"{k.replace('_', ' ')} (not shown)")
    return "; ".join(out)[:600]


def _save(scope, body: bytes):
    who = getattr(Request(scope).state, "who", None)
    name = getattr(scope.get("endpoint"), "__name__", "")
    if not who or not name or name in SKIP:
        return
    fid, org, key, person, role = who
    params = scope.get("path_params", {})
    if fid is None and re.match(r"^\d+$", str(params.get("facility_id", ""))):
        fid = int(params["facility_id"])
    if name == "delete_facility":
        fid = None  # its own lines go with it; the company keeps this one
    db = SessionLocal()
    try:
        request = Request(scope)
        write(db, WORDS.get(name) or name.replace("_", " ").capitalize(), fid, org, key, person, role, _detail(db, params, dict(request.query_params), body), auth.client_ip(request))
    except Exception:
        logger.exception("Could not write the record of changes for %s", name)
    finally:
        db.close()


class Recorder:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (scope["method"] in ("POST", "PUT", "PATCH", "DELETE") or "export" in path) or path.endswith(("/photo", "/file")):
            return await self.app(scope, receive, send)
        scope.setdefault("state", {})
        seen, status = [], [500]

        async def listen():
            message = await receive()
            if message["type"] == "http.request" and sum(map(len, seen)) < 60000:
                seen.append(message.get("body", b""))
            return message

        async def tell(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            await send(message)

        await self.app(scope, listen, tell)
        if status[0] < 400:
            await run_in_threadpool(_save, scope, b"".join(seen))
