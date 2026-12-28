"""What large organisations ask for, checked against a running server started with SSO_ALLOW_LOCAL=1."""
import base64
import datetime as dt
import hashlib
import hmac
import http.server
import json
import os
import struct
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jose import jwk, jwt

BASE = os.environ.get("BASE", "http://127.0.0.1:8000")
passes = failures = 0


def ok(label, cond, extra=""):
    global passes, failures
    passes, failures = passes + bool(cond), failures + (not cond)
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  :: {str(extra)[:500]}"))


def call(method, path, body=None, token=None, code=None, form=None):
    r = requests.request(method, BASE + path, json=body, data=form, headers={"Authorization": f"Bearer {token}"} if token else {}, timeout=60)
    if code is not None and r.status_code != code:
        ok(f"{method} {path} gives {code}", False, f"{r.status_code} {r.text}")
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text


def app_code(secret, shift=0):  # an authenticator app
    d = hmac.new(base64.b32decode(secret), struct.pack(">Q", int(time.time()) // 30 + shift), hashlib.sha1).digest()
    at = d[-1] & 15
    return f"{(struct.unpack('>I', d[at:at + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def new_key(kid):
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    pub = jwk.construct(k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode(), "RS256").to_dict()
    return pem, {**{a: (b.decode() if isinstance(b, bytes) else b) for a, b in pub.items()}, "kid": kid, "use": "sig"}


class Company(http.server.BaseHTTPRequestHandler):
    """A pretend company sign-in (as Microsoft Entra ID, Okta or Google Workspace would answer)."""
    issuer, keys, now, claims, nonces, secret = "http://127.0.0.1:9444/acme", {}, "a", {}, {}, "s3cret"

    def log_message(self, *a):
        pass

    def reply(self, data):
        b = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.endswith("openid-configuration"):
            return self.reply({"issuer": self.issuer, "authorization_endpoint": self.issuer + "/authorize", "token_endpoint": self.issuer + "/token", "jwks_uri": self.issuer + "/keys"})
        self.reply({"keys": [Company.keys[Company.now][1]]})

    def do_POST(self):
        q = parse_qs(self.rfile.read(int(self.headers["content-length"])).decode())
        if q.get("client_secret") != [self.secret] or q["code"][0] not in Company.nonces:
            return self.reply({"error": "invalid_client"})
        t = int(time.time())
        c = {"iss": self.issuer, "aud": "find-me-app", "sub": "77", "iat": t, "exp": t + 300, "nonce": Company.nonces.pop(q["code"][0]), **Company.claims}
        self.reply({"id_token": jwt.encode(c, Company.keys[Company.claims.get("_key", Company.now)][0], algorithm="RS256", headers={"kid": Company.now})})


def main():
    n = str(int(time.time()))
    mail = f"own{n}@x.com"
    A = call("POST", "/auth/signup", {"organization_name": "Global Holdings", "email": mail, "password": "password123"}, code=201)[1]["access_token"]
    B = call("POST", "/auth/signup", {"organization_name": "Rival", "email": f"r{n}@x.com", "password": "password123"}, code=201)[1]["access_token"]
    fid = call("POST", "/facilities", {"slug": f"hq-{n}", "name": "Head Office"}, A, 201)[1]["id"]
    two = call("POST", "/facilities", {"slug": f"plant-{n}", "name": "Plant 2"}, A, 201)[1]["id"]
    W = f"/facilities/{fid}/ops/work"
    utc = dt.datetime.now(dt.timezone.utc)
    shift = 12 - utc.hour
    zone = f"Etc/GMT{'-' if shift > 0 else '+'}{abs(shift)}" if shift else "UTC"
    office = {"days": [0, 1, 2, 3, 4, 5, 6], "start": "11:00", "end": "17:00"}
    call("PUT", W + "/config", {"on": True, "timezone": zone, "office": office}, A, 200)
    call("PUT", f"/facilities/{two}/ops/work/config", {"on": True, "timezone": zone, "office": office}, A, 200)

    def add(name, login, **more):
        x = call("POST", W + "/members", {"name": name, "login": login, **more}, A, 201)[1]
        return x["id"], call("POST", W + "/accept", {"invite": x["invite"], "password": "password123"}, code=200)[1]["token"]

    mgr, M = add("Hannah Weber", "hannah", role="manager", team="Management")
    sl, S = add("Diego Ramos", "diego", role="lead", team="Sales")
    a1, S1 = add("Yuki Tanaka", "yuki", team="Sales")
    a2, S2 = add("Amir Karimi", "amir", team="Finance")

    # ---------- a team leader: their own team, nothing else ----------
    reg = call("GET", W + "/attendance", token=S)[1]
    ok("a team leader sees only their team", [r["name"] for r in reg["rows"]] == ["Yuki Tanaka"], reg["rows"])
    call("POST", W + "/duty", {"on": True}, S1, 200); call("POST", W + "/duty", {"on": True}, S2, 200)
    ok("can correct their own team's day", call("POST", W + f"/attendance/{a1}/mark", {"day": reg["today"], "mark": "in", "time": "11:05"}, S)[0] == 200)
    ok("not another team's, not a manager's, not their own", [call("POST", W + f"/attendance/{i}/mark", {"day": reg["today"], "mark": "clear"}, S)[0] for i in (a2, mgr, sl)] == [403] * 3)
    ok("nor open their record", call("GET", W + f"/people/{a1}", token=S)[0] == 200 and call("GET", W + f"/people/{a2}", token=S)[0] == 403)
    first = (dt.date.fromisoformat(reg["today"]) + dt.timedelta(days=5)).isoformat()
    x1 = call("POST", W + "/asks", {"kind": "leave", "from_day": first}, S1, 201)[1]["id"]
    x2 = call("POST", W + "/asks", {"kind": "leave", "from_day": first}, S2, 201)[1]["id"]
    ok("answers their own team's requests only", [x["id"] for x in call("GET", W + "/asks?view=open", token=S)[1]["asks"]] == [x1] and call("POST", W + f"/asks/{x2}/decide", {"status": "approved"}, S)[0] == 403 and call("POST", W + f"/asks/{x1}/decide", {"status": "approved"}, S)[0] == 200)
    r1 = call("POST", W + "/reports", {"done": "Sold 4"}, S1, 201)[1]["id"]; r2 = call("POST", W + "/reports", {"done": "Closed the books"}, S2, 201)[1]["id"]
    ok("reads their own team's reports only", [x["id"] for x in call("GET", W + "/reports", token=S)[1]["reports"]] == [r1] and call("POST", W + f"/reports/{r2}/seen", {"status": "seen"}, S)[0] == 403)
    of = call("GET", W + "/office", token=S)[1]["all"]
    ok("their day page counts only their team", of["count"]["expected"] == 1 and of["reports"] == 1 and of["asks"] == 0, of)
    ok("no set-up, no downloads, no record of changes, no new staff", all(call(*c, token=S)[0] == 403 for c in (("PUT", W + "/config", {"on": True}), ("GET", W + "/office-export/people"), ("GET", W + "/audit"), ("POST", W + "/members", {"name": "x", "login": "xx"}))))
    ok("a manager still sees everyone", len(call("GET", W + "/attendance", token=M)[1]["rows"]) == 4)

    # ---------- signals reach only those they concern ----------
    mark = lambda t: call("GET", W + "/pulse", token=t)[1]["mark"]
    mark(M); time.sleep(1.5)  # the regular check has run
    before = [mark(t) for t in (S1, S2, S, M)]
    call("POST", W + "/chat", {"channel": "dm:" + "~".join(sorted([f"m{a1}", f"m{sl}"])), "text": "hi"}, S1, 201)
    ok("a private message wakes two phones, not the whole company", [a != b for a, b in zip(before, [mark(t) for t in (S1, S2, S, M)])] == [True, False, True, False])

    # ---------- two-step sign-in ----------
    st = call("POST", W + "/two-step", token=M, code=200)[1]
    ok("a wrong code does not turn it on", call("POST", W + "/two-step/on", {"secret": st["secret"], "code": "000000"}, M)[0] == 422 and st["link"].startswith("otpauth://totp/find-me%3Ahannah"))
    spare = call("POST", W + "/two-step/on", {"secret": st["secret"], "code": app_code(st["secret"], -1)}, M, 200)[1]["spare"]
    login = lambda code="", who="hannah": call("POST", W + "/login", {"login": who, "password": "password123", "code": code})
    ok("now the password alone is not enough", login()[0] == 428 and len(spare) == 8)
    ok("a wrong code is refused", login("123456")[0] == 401)
    good = app_code(st["secret"])
    ok("the right one signs in, once", login(good)[0] == 200 and login(good)[0] == 401)
    ok("a spare code works, once", login(spare[0].upper())[0] == 200 and login(spare[0])[0] == 401)
    [login("111111") for _ in range(5)]
    ok("guessing is stopped", login(app_code(st["secret"], 1))[0] == 429)
    ok("a member without it isn't asked", login(who="yuki")[0] == 200)
    ok("a manager can make it a rule, only after turning it on themselves", call("PUT", W + "/config", {"safe": {"two_step": True}}, M)[0] == 200)
    m2, M2 = add("Late Manager", "late", role="manager", team="Management")
    r = call("GET", W + "/attendance", token=M2), call("GET", W + "/audit", token=M2)
    ok("managers without it can't manage until they turn it on", r[1][0] == 403 and "two-step" in r[1][1]["detail"] and call("GET", W + "/me", token=M2)[0] == 200, r)
    ost = call("POST", W + "/two-step", token=A, code=200)[1]
    call("POST", W + "/two-step/on", {"secret": ost["secret"], "code": app_code(ost["secret"], -1)}, A, 200)
    own = lambda **k: call("POST", "/auth/login", form={"username": mail, "password": "password123", **k})
    ok("the owner too", own()[0] == 428 and own(code=app_code(ost["secret"]))[0] == 200)
    ok("turning it off needs the password", call("POST", W + "/two-step/off", {"password": "nope"}, A)[0] == 422 and call("POST", W + "/two-step/off", {"password": "password123"}, A)[0] == 204 and own()[0] == 200)
    ok("managers see who uses two-step, colleagues do not", next(x for x in call("GET", W + "/members", token=A)[1] if x["id"] == mgr)["two_step"] is True and "two_step" not in next(x for x in call("GET", W + "/members", token=S)[1] if x["id"] == mgr))
    ok("the owner can reset a lost phone", call("POST", W + f"/members/{mgr}/two-step/reset", token=A)[0] == 204 and call("GET", W + "/me", token=M)[0] == 401)
    call("PUT", W + "/config", {"safe": {"two_step": False}}, A, 200)
    M = call("POST", W + "/login", {"login": "hannah", "password": "password123"}, code=200)[1]["token"]

    # ---------- signed out everywhere ----------
    t2 = login(who="yuki")[1]["token"]
    fresh = call("POST", W + "/sign-out-all", token=S1, code=200)[1]["token"]
    ok("signed out on every other phone at once", call("GET", W + "/me", token=t2)[0] == 401 and call("GET", W + "/me", token=S1)[0] == 401 and call("GET", W + "/me", token=fresh)[0] == 200)
    A2 = call("POST", W + "/sign-out-all", token=A, code=200)[1]["token"]
    ok("for the owner as well", call("GET", "/facilities", token=A)[0] == 401 and call("GET", W + "/me", token=A)[0] == 401 and call("GET", "/facilities", token=A2)[0] == 200)
    A = A2

    # ---------- the company's own sign-in ----------
    Company.keys = {"a": new_key("a"), "b": new_key("b")}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 9444), Company)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sso = {"issuer": Company.issuer, "client_id": "find-me-app", "client_secret": "s3cret", "name": "Global Holdings"}
    ok("only the owner connects it", call("PUT", W + "/sso", sso, M)[0] == 403)
    ok("inside and odd addresses are refused", all(call("PUT", W + "/sso", {**sso, "issuer": i}, A)[0] == 422 for i in ("http://example.com", "https://localhost", "https://169.254.169.254", "https://10.0.0.1", "ftp://x", "https://user@example.com")))
    call("PUT", W + "/sso", sso, A, 200)
    ok("the secret is never shown again", "s3cret" not in json.dumps([call("GET", W + "/sso", token=A)[1], call("GET", W + "/me", token=M)[1], call("PUT", W + "/config", {"on": True}, A)[1]]))
    ok("offered on the sign-in page", call("GET", f"/facilities/{fid}/ops/sso")[1] == {"on": True, "name": "Global Holdings", "only": False})
    call("POST", W + "/members", {"name": "Freja Olsen", "login": "freja@global.example", "team": "Sales"}, A, 201)

    def round_trip(claims, other_browser=False, tamper=None):
        s = requests.Session()
        r = s.get(BASE + f"/facilities/{fid}/ops/sso/start", allow_redirects=False)
        q = parse_qs(urlparse(r.headers["location"]).query)
        code = f"c{time.time()}"
        Company.nonces[code], Company.claims = q["nonce"][0], claims
        if other_browser:
            s = requests.Session()
        cookie = {"sso": q["nonce"][0]} if not other_browser else {}
        r = s.get(BASE + "/sso/callback", params={"code": tamper or code, "state": q["state"][0]}, allow_redirects=False, cookies=cookie)
        return r.headers["location"].split("#")[1]

    back = round_trip({"email": "Freja@Global.example", "email_verified": True})
    ok("signs in the right person, without a password", back.startswith("sso=") and call("GET", W + "/me", token=back[4:])[1]["name"] == "Freja Olsen", back)
    ok("someone who isn't on the list is told so", "not%20on%20the%20staff%20list" in round_trip({"email": "stranger@global.example"}))
    ok("an unconfirmed email is not believed", "not%20on" in round_trip({"email": "freja@global.example", "email_verified": False}))
    ok("a link started in another browser is refused", round_trip({"email": "freja@global.example"}, other_browser=True).startswith("sso-error"))
    ok("a forged signature is refused", round_trip({"email": "freja@global.example", "_key": "b"}).startswith("sso-error"))
    ok("an answer for another app, or an old one, is refused", round_trip({"email": "freja@global.example", "aud": "other"}).startswith("sso-error") and round_trip({"email": "freja@global.example", "exp": 5}).startswith("sso-error") and round_trip({"email": "freja@global.example", "nonce": "x"}).startswith("sso-error"))
    Company.now = "b"
    ok("when the company changes its keys, it goes on working", round_trip({"email": "freja@global.example"}).startswith("sso="))
    call("PUT", W + "/config", {"safe": {"sso_only": True}}, A, 200)
    ok("company accounts only: passwords stop working", login(who="yuki")[0] == 403 and round_trip({"email": "freja@global.example"}).startswith("sso="))
    call("PUT", W + "/config", {"safe": {"sso_only": False}}, A, 200)

    # ---------- the payroll link ----------
    ok("only the owner makes the key", call("POST", W + "/payroll-key", token=M)[0] == 403)
    key = call("POST", W + "/payroll-key", token=A, code=200)[1]["key"]
    rows = call("GET", W + "/office-export/attendance?days=2&form=json", token=key)[1]
    ok("a payroll system can fetch the hours", any(x["Name"] == "Yuki Tanaka" and x["Signed in"] for x in rows), rows)
    ok("and nothing else", all(call(*c, token=key)[0] in (401, 403) for c in (("GET", W + "/me"), ("GET", W + "/members"), ("GET", W + "/audit"), ("POST", W + "/duty", {"on": True}), ("GET", "/facilities"), ("GET", f"/facilities/{two}/ops/work/office-export/people"))))
    call("POST", W + "/payroll-key", token=A)
    ok("a new key switches the old one off", call("GET", W + "/office-export/people", token=key)[0] == 401)

    # ---------- the record of changes ----------
    call("PUT", W + f"/members/{a2}", {"hr_note": "Private health matter", "title": "Accountant"}, M, 200)
    time.sleep(.5)
    log = call("GET", W + "/audit", token=A)[1]
    text = json.dumps(log, ensure_ascii=False)
    ok("who, what and when", any(x["who"] == "Hannah Weber" and x["act"] == "Changed a staff record" and "title: Accountant" in x["detail"] and "hr note (not shown)" in x["detail"] for x in log), log[:3])
    ok("private words are not in it", "Private health matter" not in text and "Sold 4" not in text and "password123" not in text and "s3cret" not in text)
    full = "".join(json.dumps(call("GET", W + f"/audit?q={w}", token=A)[1], ensure_ascii=False) for w in ("Wrong", "Signed", "Downloaded", "Corrected", "request"))
    ok("sign-ins, wrong tries, downloads, corrections, answers", all(w in full for w in ("Signed in with the company account", "Downloaded a list", "Corrected attendance", "Answered a request", "Payroll link")), full[:300])
    ok("it can't be changed or deleted", all(call(v, W + "/audit", {}, A)[0] == 405 for v in ("POST", "PUT", "DELETE")))
    ok("managers see their building's, not the owner's own sign-ins", mail not in json.dumps(call("GET", W + "/audit?q=Signed", token=M)[1]) and mail in json.dumps(call("GET", W + "/audit?q=Signed", token=A)[1]))
    s, csvt = call("GET", W + "/audit-export", token=A)
    ok("download for an auditor", s == 200 and len(csvt.splitlines()) > 20)

    # ---------- every building ----------
    co = call("GET", "/company/today", token=A)[1]
    ok("all buildings on one page", {x["name"] for x in co} == {"Head Office", "Plant 2"} and next(x for x in co if x["name"] == "Head Office")["people"]["came"] == 2, co)
    ok("only their own", call("GET", "/company/today", token=B)[1] == [] and call("GET", "/company/today", token=M)[0] == 401)
    call("DELETE", f"/facilities/{two}", token=A, code=204)
    time.sleep(.3)
    ok("deleting a building stays on record", any("Delete" in x["act"] and x["who"] == mail for x in call("GET", W + "/audit?q=elete", token=A)[1]), call("GET", W + "/audit?q=elete", token=A)[1])
    print(f"{passes} passed, {failures} failed")
    sys.exit(bool(failures))


main()
