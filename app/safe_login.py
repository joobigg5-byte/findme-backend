"""
Two-step sign-in with any authenticator app (RFC 6238), for owners and staff.

Stored as JSON in the person's two_step column: the shared secret, the last
code used (so a code works once), and hashes of eight spare codes.
"""
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from urllib.parse import quote

from fastapi import HTTPException

from . import ops_core as core

STEP = 30


def _code(secret: str, counter: int) -> str:
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    at = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[at:at + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def _match(secret: str, code: str, last: int):
    """One step early or late is fine: phone clocks drift."""
    now = int(time.time()) // STEP
    for counter in (now, now - 1, now + 1):
        if counter > last and hmac.compare_digest(_code(secret, counter), code):
            return counter
    return None


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def is_on(person) -> bool:
    return bool(person.two_step and json.loads(person.two_step).get("on"))


def begin(label: str) -> dict:
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    return {"secret": secret, "link": f"otpauth://totp/{quote('find-me:' + label)}?secret={secret}&issuer=find-me"}


def confirm(db, person, secret: str, code: str) -> list:
    try:
        used = _match(secret, code.replace(" ", ""), 0) if len(base64.b32decode(secret)) == 20 else None
    except Exception:
        used = None
    if used is None:
        raise HTTPException(422, "That code isn't right. Wait for the next one and try again.")
    spare = ["-".join((secrets.token_hex(2), secrets.token_hex(2))) for _ in range(8)]
    person.two_step = json.dumps({"on": True, "secret": secret, "last": used, "spare": [_hash(s) for s in spare]})
    db.commit()
    return spare


def check(db, person, key: str, code: str):
    """Called after the password was right. 428 tells the screen to ask for the code."""
    if not is_on(person):
        return
    code = code.replace(" ", "").lower()
    if not code:
        raise HTTPException(428, "Enter the code from your authenticator app")
    if not core.few_tries("two" + key, 5, 900):
        raise HTTPException(429, "Too many wrong codes. Wait 15 minutes.")
    data = json.loads(person.two_step)
    used = _match(data["secret"], code, data["last"])
    if used is not None:
        data["last"] = used
    elif _hash(code) in data["spare"]:
        data["spare"].remove(_hash(code))
    else:
        core.count_try("two" + key)
        raise HTTPException(401, "That code isn't right")
    kind = type(person)
    if not db.query(kind).filter(kind.id == person.id, kind.two_step == person.two_step).update({"two_step": json.dumps(data)}, synchronize_session=False):
        db.rollback()  # the same code arrived twice at the same moment
        raise HTTPException(401, "That code isn't right")
    db.commit()
    core.clear_tries("two" + key)
