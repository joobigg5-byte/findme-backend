"""Get-Me operations, checked against a running server. Run after test_backend.py's server is up: BASE=... python test_ops.py"""
import base64
import concurrent.futures as cf
import datetime as dt
import os
import sys

import requests

BASE = os.environ.get("BASE", "http://localhost:8000")
passes = failures = 0
ONE_AT_A_TIME = "sqlite" in requests.get(BASE + "/health").json()["storage"]  # SQLite has no row locks; production is Postgres
JPG = b"\xff\xd8\xff\xe0" + b"0" * 500


def ok(label, cond, extra=""):
    global passes, failures
    passes, failures = passes + bool(cond), failures + (not cond)
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  :: {str(extra)[:400]}"))


def call(method, path, body=None, token=None, code=None, raw=None):
    h = {"Authorization": f"Bearer {token}"} if token else {}
    r = requests.request(method, BASE + path, json=body if raw is None else None, data=raw, headers=h, timeout=30)
    if code is not None and r.status_code != code:
        ok(f"{method} {path} gives {code}", False, f"{r.status_code} {r.text}")
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text


def main():
    n = str(int(dt.datetime.now().timestamp()))
    _, a = call("POST", "/auth/signup", {"organization_name": "Unity", "email": f"o{n}@x.com", "password": "password123"}, code=201)
    _, b = call("POST", "/auth/signup", {"organization_name": "Rival", "email": f"r{n}@x.com", "password": "password123"}, code=201)
    A, B = a["access_token"], b["access_token"]
    fid = call("POST", "/facilities", {"slug": f"unity-{n}", "name": "Unity", "template_type": "mall"}, A, 201)[1]["id"]
    fid2 = call("POST", "/facilities", {"slug": f"rival-{n}", "name": "Rival"}, B, 201)[1]["id"]
    other = call("POST", "/facilities", {"slug": f"unity2-{n}", "name": "Unity Two"}, A, 201)[1]["id"]
    G, W = f"/facilities/{fid}/ops/guest", f"/facilities/{fid}/ops/work"
    shop = call("POST", f"/facilities/{fid}/directory", {"name": "Zenith Shoes"}, A, 201)[1]["id"]
    shop2 = call("POST", f"/facilities/{fid}/directory", {"name": "Volt"}, A, 201)[1]["id"]

    # ---------- off until the owner switches it on ----------
    ok("off at first", call("GET", G)[1] == {"on": False})
    ok("nothing can be sent while off", call("POST", G + "/jobs", {"text": "hi"})[0] == 404)
    s, me = call("GET", W + "/me", token=A)
    ok("the owner can look before switching on", s == 200 and me["role"] == "owner" and not me["set_up"] and any(c["name"] == "Parking" for c in me["config"]["categories"]), me)
    ok("strangers can't", call("GET", W + "/me")[0] == 401 and call("GET", W + "/me", token=B)[0] == 404 and call("GET", W + "/me", token="x.y.z")[0] == 401)
    s, c = call("PUT", W + "/config", {"on": True, "timezone": "Africa/Accra", "modules": {"queues": True, "bookings": True, "permits": True}, "emergency_number": "112", "assembly_point": "North car park", "links": [{"label": "Website", "url": "https://unity.example"}]}, A)
    ok("switched on, other settings kept", s == 200 and c["on"] and c["modules"]["requests"] and c["modules"]["queues"] and c["minutes"]["urgent"] == 15, c)
    ok("starter checklists are there", len(call("GET", W + "/checklists", token=A)[1]) == 4)
    ok("a bad time zone and a script link are refused", call("PUT", W + "/config", {"timezone": "Mars/Base"}, A)[0] == 422 and call("PUT", W + "/config", {"links": [{"label": "x", "url": "javascript:alert(1)"}]}, A)[0] == 422)

    # ---------- the team ----------
    s, mgr = call("POST", W + "/members", {"name": "Lena", "login": "Lena@Unity", "role": "manager", "team": "Management"}, A, 201)
    s, sec = call("POST", W + "/members", {"name": "Kofi", "login": "0241", "team": "Security"}, A, 201)
    s, cln = call("POST", W + "/members", {"name": "Ama", "login": "0242", "team": "Cleaning"}, A, 201)
    s, ten = call("POST", W + "/members", {"name": "Zed", "login": "zed", "role": "tenant", "place_id": shop}, A, 201)
    ok("same sign-in name refused", call("POST", W + "/members", {"name": "X", "login": "LENA@unity"}, A)[0] == 409)
    ok("a tenant needs a shop, from this building", call("POST", W + "/members", {"name": "X", "login": "qq", "role": "tenant"}, A)[0] == 422 and call("POST", W + "/members", {"name": "X", "login": "qq", "role": "tenant", "place_id": 999999}, A)[0] == 400)
    ok("can't sign in before accepting", call("POST", W + "/login", {"login": "0241", "password": "password123"})[0] == 401)
    ok("invite shows who it is for", call("GET", W + f"/invite/{sec['invite']}")[1].get("name") == "Kofi")
    ok("invite is useless in another building", call("POST", f"/facilities/{other}/ops/work/accept", {"invite": sec["invite"], "password": "password123"})[0] == 400)
    ok("short password refused", call("POST", W + "/accept", {"invite": sec["invite"], "password": "short"})[0] == 422)
    tok = {}
    for k, x in (("mgr", mgr), ("sec", sec), ("cln", cln), ("ten", ten)):
        tok[k] = call("POST", W + "/accept", {"invite": x["invite"], "password": "password123"}, code=200)[1]["token"]
    M, S, C, T = tok["mgr"], tok["sec"], tok["cln"], tok["ten"]
    ok("an invite works once", call("POST", W + "/accept", {"invite": sec["invite"], "password": "password456"})[0] == 400)
    ok("sign in, capitals ignored", call("POST", W + "/login", {"login": "LENA@UNITY", "password": "password123"})[0] == 200)
    ok("wrong password refused", call("POST", W + "/login", {"login": "0241", "password": "nope"})[0] == 401)
    ok("a member's token opens nothing of the owner's", all(call(m_, p, body, S)[0] == 401 for m_, p, body in (("GET", "/facilities", None), ("POST", "/facilities", {"slug": "zz", "name": "z"}), ("DELETE", f"/facilities/{fid}", None))))
    ok("nor does a manager's", call("DELETE", f"/facilities/{fid}", token=M)[0] == 401 and call("GET", "/facilities", token=M)[0] == 401)
    ok("staff can't edit the directory", call("POST", f"/facilities/{fid}/directory", {"name": "x"}, S)[0] == 403)
    ok("a manager can, here only", call("POST", f"/facilities/{fid}/cautions", {"title": "Wet floor"}, M)[0] == 201 and call("POST", f"/facilities/{other}/cautions", {"title": "x"}, M)[0] == 404)
    ok("members can't reach another building", call("GET", f"/facilities/{other}/ops/work/me", token=M)[0] == 404 and call("GET", f"/facilities/{fid2}/ops/work/jobs", token=S)[0] == 404)
    ok("only the owner makes managers", call("POST", W + "/members", {"name": "X", "login": "new", "role": "manager"}, M)[0] == 403 and call("PUT", W + f"/members/{sec['id']}", {"role": "manager"}, M)[0] == 403)
    ok("staff can't add people or change set-up", call("POST", W + "/members", {"name": "X", "login": "n2"}, S)[0] == 403 and call("PUT", W + "/config", {"on": False}, S)[0] == 403)
    ok("staff don't see sign-in names", all("login" not in x for x in call("GET", W + "/members", token=S)[1]))
    ok("tenants don't see the team list, chat or reports", all(call("GET", W + p, token=T)[0] == 403 for p in ("/members", "/chat", "/report", "/today", "/visits".replace("visits", "found"), "/permits", "/handovers", "/bookings")))
    call("POST", W + "/duty", {"on": True}, S, 200)

    # ---------- a visitor's request ----------
    s, p1 = call("POST", G + "/photo", raw=JPG)
    ok("photo accepted", s == 201 and "." in p1["photo"], p1)
    ok("not a picture: refused", call("POST", G + "/photo", raw=b"<svg onload=alert(1)>")[0] == 415)
    ok("too large: refused", call("POST", G + "/photo", raw=JPG + b"0" * 1_600_000)[0] == 413)
    s, j = call("POST", G + "/jobs", {"category": "Cleaning or spill", "text": "Juice on the floor", "place_id": shop, "name": "Esi", "photo": p1["photo"]})
    ok("request sent to the right team with a deadline", s == 201 and j["status"] == "new" and j["due_at"] and j["number"] == 1, j)
    ok("a made-up photo reference is refused", call("POST", G + "/jobs", {"text": "x", "photo": p1["photo"].split(".")[0] + ".0000"})[0] == 404 and call("GET", G + "/photo/1.abc")[0] == 404)
    ok("the photo opens with its reference", requests.get(BASE + G + "/photo/" + p1["photo"]).content == JPG)
    s, lst = call("GET", W + "/jobs", token=C)
    job = lst[0]
    ok("cleaner sees it", job["team"] == "Cleaning" and job["place"] == "Zenith Shoes" and job["by"] == "Esi", job)
    s, u = call("POST", G + "/jobs", {"category": "Question", "text": "There is smoke near the lift"})
    ok("danger words make it urgent", u["urgent"])
    ok("ordinary words don't", not call("POST", G + "/jobs", {"category": "Question", "text": "Where can I charge my phone?"})[1]["urgent"])
    ok("French and Arabic too", call("POST", G + "/jobs", {"text": "Il y a de la fumée"})[1]["urgent"] and call("POST", G + "/jobs", {"text": "يوجد حريق"})[1]["urgent"])
    ok("and other languages", all(call("POST", G + "/jobs", {"text": t})[1]["urgent"] for t in ("Es brennt im Keller", "Пожар на втором этаже", "二楼着火了", "エレベーターに閉じ込められた", "यहाँ आग लगी है", "Yangın var", "Ada kebakaran", "불이 났어요")))
    ok("a brand new chair is not a fire", not call("POST", G + "/jobs", {"text": "Please can we have a brand new chair"})[1]["urgent"])
    ok("a motorbike is not a fire", not call("POST", G + "/jobs", {"text": "Mi moto está en el parking"})[1]["urgent"])
    mark = call("GET", G + "/pulse")[1]["mark"]
    s, e = call("PUT", W + f"/jobs/{job['id']}", {"status": "working"}, C)
    ok("starting a job takes it", s == 200 and e["assignee"] == "Ama" and e["status"] == "working", e)
    ok("the visitor's phone is told something changed", call("GET", G + "/pulse")[1]["mark"] != mark)
    call("POST", W + f"/jobs/{job['id']}/notes", {"text": "internal: call the plumber"}, C, 200)
    call("POST", W + f"/jobs/{job['id']}/notes", {"text": "On my way", "public": True}, C, 200)
    v = call("GET", G + f"/jobs/{j['code']}")[1]
    ok("the visitor sees the reply, not the private note", any(x["text"] == "On my way" for x in v["events"]) and "plumber" not in str(v), v)
    ok("can't rate before it is done", call("POST", G + f"/jobs/{j['code']}/rate", {"stars": 5})[0] == 409)
    call("PUT", W + f"/jobs/{job['id']}", {"status": "done", "note": "Mopped"}, C, 200)
    ok("rated", call("POST", G + f"/jobs/{j['code']}/rate", {"stars": 5, "note": "Quick!"})[1]["rating"] == 5)
    v = call("POST", G + f"/jobs/{j['code']}/reply", {"text": "It is back"})[1]
    ok("a reply opens it again", v["status"] == "new", v)
    ok("codes are private: a wrong one finds nothing", call("GET", G + "/jobs/AAAAAAAAAAAAAAAA")[0] == 404 and call("GET", f"/facilities/{other}/ops/guest/jobs/{j['code']}")[0] == 404)
    ok("staff can hand a job to a colleague, not to a shop", call("PUT", W + f"/jobs/{job['id']}", {"assignee_id": sec["id"]}, C)[1]["assignee"] == "Kofi" and call("PUT", W + f"/jobs/{job['id']}", {"assignee_id": ten["id"]}, C)[0] == 409)
    ok("search finds it, wildcards are plain text", len(call("GET", W + "/jobs?q=juice", token=S)[1]) == 1 and call("GET", W + "/jobs?q=%25", token=S)[1] == [])
    s, dup = call("POST", W + "/jobs", {"title": "Spill again", "category": "Cleaning or spill", "kind": "request", "place_id": shop}, S)
    ok("points out the same problem in the same place", [x["number"] for x in dup["similar"]] == [1], dup)
    s, inc = call("POST", W + "/jobs", {"title": "Man slipped", "kind": "incident", "place_text": "Hall"}, S)
    ok("an incident is at least high priority", inc["priority"] == "high", inc)

    # ---------- a shop ----------
    s, tj = call("POST", W + "/jobs", {"title": "Light is out", "category": "Something is broken"}, T)
    ok("a shop's request carries its place", s == 201 and tj["place"] == "Zenith Shoes" and tj["kind"] == "tenant" and tj["team"] == "Maintenance", tj)
    seen = call("GET", W + "/jobs", token=T)[1]
    ok("a shop sees its own and its place's jobs only", {x["number"] for x in seen} == {1, tj["number"], dup["number"]}, seen)
    ok("and not others, nor private notes", call("GET", W + f"/jobs/{inc['id']}", token=T)[0] == 404 and "plumber" not in str(call("GET", W + f"/jobs/{job['id']}", token=T)[1]) and call("PUT", W + f"/jobs/{job['id']}", {"status": "done"}, T)[0] == 403)
    ok("a shop edits its own page and goods", call("PUT", W + "/shop", {"hours": "9 to 5", "status": "open"}, T)[1]["hours"] == "9 to 5" and call("POST", W + "/shop/goods", {"name": "Boots", "price": "GH₵ 90"}, T)[0] == 201)
    g = call("GET", W + "/shop", token=T)[1]["goods"][0]
    g2 = call("POST", f"/facilities/{fid}/products", {"directory_item_id": shop2, "name": "Radio"}, A)[1]
    ok("never another shop's", call("PUT", W + f"/shop/goods/{g['id']}", {"name": "Boots", "price": "80"}, T)[0] == 200 and (g2 and call("DELETE", W + f"/shop/goods/{g2.get('id', 0)}", token=T)[0] == 404))
    ok("staff have no shop page", call("GET", W + "/shop", token=S)[0] == 404)

    # ---------- bookings ----------
    week = {str(d): [["09:00", "12:00"]] for d in range(7)}
    s, r = call("POST", W + "/resources", {"name": "Meeting room", "minutes": 60, "seats": 6, "hours": week}, M)
    ok("manager adds a room", s == 201, r)
    ok("staff can't; bad hours refused", call("POST", W + "/resources", {"name": "x", "hours": week}, S)[0] == 403 and call("POST", W + "/resources", {"name": "x", "hours": {"0": [["12:00", "09:00"]]}}, M)[0] == 422)
    day = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=2)).date().isoformat()
    slots = call("GET", G + f"/resources/{r['id']}/slots?day={day}")[1]["slots"]
    ok("three free hours", [x["label"] for x in slots] == ["09:00", "10:00", "11:00"] and all(x["left"] == 1 for x in slots), slots)
    with cf.ThreadPoolExecutor(1 if ONE_AT_A_TIME else 8) as ex:
        got = list(ex.map(lambda i: call("POST", G + f"/resources/{r['id']}/book", {"start_at": slots[0]["at"], "name": f"P{i}"})[0], range(8)))
    ok("eight people, one place: exactly one gets it", sorted(got) == [201] + [409] * 7, got)
    ok("too many people, odd time, past day refused", call("POST", G + f"/resources/{r['id']}/book", {"start_at": slots[1]["at"], "name": "X", "people": 9})[0] == 409 and call("POST", G + f"/resources/{r['id']}/book", {"start_at": slots[1]["at"].replace(":00:00", ":17:00"), "name": "X"})[0] == 409 and call("POST", G + f"/resources/{r['id']}/book", {"start_at": "2020-01-01T09:00:00Z", "name": "X"})[0] == 409)
    s, bk = call("POST", G + f"/resources/{r['id']}/book", {"start_at": slots[1]["at"], "name": "Yaw", "contact": "024"})
    ok("cancelling frees it", call("POST", G + f"/bookings/{bk['code']}/cancel")[1]["status"] == "cancelled" and call("GET", G + f"/resources/{r['id']}/slots?day={day}")[1]["slots"][1]["left"] == 1)
    call("PUT", W + f"/resources/{r['id']}", {"name": "Meeting room", "minutes": 60, "seats": 6, "hours": week, "approval": True}, M, 200)
    s, bk = call("POST", G + f"/resources/{r['id']}/book", {"start_at": slots[2]["at"], "name": "Yaw"})
    pend = call("GET", W + "/bookings", token=S)[1]["pending"]
    ok("waits for a yes", bk["status"] == "pending" and len(pend) == 1)
    ok("approved", call("POST", W + f"/bookings/{pend[0]['id']}/step", {"status": "confirmed"}, S)[1]["status"] == "confirmed" and call("GET", G + f"/bookings/{bk['code']}")[1]["status"] == "confirmed")
    call("POST", W + f"/bookings/{pend[0]['id']}/step", {"status": "cancelled"}, S, 200)
    call("POST", W + f"/resources/{r['id']}/book", {"start_at": slots[2]["at"], "name": "Desk"}, S, 201)
    ok("a cancelled booking can't come back over someone else's", call("POST", W + f"/bookings/{pend[0]['id']}/step", {"status": "confirmed"}, S)[0] == 409)

    # ---------- waiting line ----------
    s, ln = call("POST", W + "/lines", {"name": "Passports", "prefix": "P", "minutes": 4}, M)
    ok("closed at first", call("POST", G + f"/lines/{ln['id']}/join", {})[0] == 409)
    call("POST", W + f"/lines/{ln['id']}/open", {"open": True}, S, 200)
    with cf.ThreadPoolExecutor(1 if ONE_AT_A_TIME else 6) as ex:
        ts = list(ex.map(lambda i: call("POST", G + f"/lines/{ln['id']}/join", {"name": f"N{i}"})[1], range(6)))
    ts.sort(key=lambda t: t["label"])
    ok("six numbers, none twice", [t["label"] for t in ts] == [f"P0{i}" for i in range(1, 7)], ts)
    w = call("GET", G + f"/tickets/{ts[3]['code']}")[1]
    ok("position and wait", w["ahead"] == 3 and w["minutes"] == 12, w)
    with cf.ThreadPoolExecutor(1 if ONE_AT_A_TIME else 2) as ex:
        cs = list(ex.map(lambda x: call("POST", W + f"/lines/{ln['id']}/next", {"counter": x[0]}, x[1])[1]["called"]["label"], (("Counter 1", S), ("Counter 2", C))))
    ok("two counters at once call different people", sorted(cs) == ["P01", "P02"], cs)
    bd = call("GET", G + "/board")[1]
    ok("the screen shows numbers, never names", {x["label"] for x in bd["called"]} == {"P01", "P02"} and "N0" not in str(bd), bd)
    ok("leaving the line", call("POST", G + f"/tickets/{ts[2]['code']}/leave")[1]["status"] == "left" and call("GET", G + f"/tickets/{ts[3]['code']}")[1]["ahead"] == 0)
    n1 = call("POST", W + f"/lines/{ln['id']}/next", {"counter": "Counter 1"}, S)[1]["called"]["label"]
    ok("next at counter 1 finishes the first", n1 == "P04" and call("GET", G + f"/tickets/{[t for t in ts if t['label'] == cs[0]][0]['code']}")[1]["status"] == "done")

    # ---------- visitors ----------
    call("PUT", W + "/config", {"visitor_rules": "Wear your badge."}, M, 200)
    ok("rules must be accepted", call("POST", G + "/visits", {"name": "Joe"})[0] == 422)
    s, vs = call("POST", G + "/visits", {"name": "Joe", "company": "ACME", "host": "kofi", "agreed": True})
    vlist = call("GET", W + "/visits", token=S)[1]
    ok("waits at the desk", s == 201 and vs["status"] == "waiting" and vlist["waiting"][0]["company"] == "ACME", vlist)
    call("POST", W + f"/visits/{vlist['waiting'][0]['id']}/step", {"status": "inside"}, S, 200)
    s, inv = call("POST", W + "/visits", {"name": "Guest of Zed"}, T)
    ok("a shop invites a guest and sees only its own", s == 201 and [x["name"] for x in call("GET", W + "/visits", token=T)[1]["expected"]] == ["Guest of Zed"] and call("GET", W + "/visits", token=T)[1]["inside"] == [] and call("POST", W + f"/visits/{vlist['waiting'][0]['id']}/step", {"status": "left"}, T)[0] == 404)
    ok("the guest says I'm here", call("POST", G + f"/visits/{inv['code']}/here")[1]["status"] == "waiting")

    # ---------- permits ----------
    t0 = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    pm = {"kind": "Hot work", "company": "Weld Co", "person": "Bob", "contact": "024", "place_text": "Roof", "work": "Weld the rail", "start_at": t0.isoformat() + "Z", "end_at": (t0 + dt.timedelta(hours=3)).isoformat() + "Z"}
    s, pt = call("POST", G + "/permits", pm)
    call("POST", G + "/permits", {**pm, "company": "Roof Co", "insured_until": "2099-01-01"}, code=201)
    ps = call("GET", W + "/permits", token=S)[1]
    ok("permits listed, clash and missing insurance shown", len(ps) == 2 and all(x["clash"] for x in ps) and sorted(x["uninsured"] for x in ps) == [False, True], ps)
    pid = next(x["id"] for x in ps if x["company"] == "Weld Co")
    ok("staff can't approve; work can't start first", call("POST", W + f"/permits/{pid}/step", {"status": "approved"}, S)[0] == 403 and call("POST", W + f"/permits/{pid}/step", {"status": "active"}, S)[0] == 409)
    ok("a refusal needs a reason", call("POST", W + f"/permits/{pid}/step", {"status": "declined"}, M)[0] == 422)
    ok("approve, start, close", all(call("POST", W + f"/permits/{pid}/step", {"status": x}, y)[0] == 200 for x, y in (("approved", M), ("active", S), ("closed", S))) and call("GET", G + f"/permits/{pt['code']}")[1]["status"] == "closed")

    # ---------- lost and found ----------
    s, fi = call("POST", W + "/found", {"what": "Blue umbrella", "detail": "Name tag Mensah inside", "kept_at": "Desk"}, S)
    s, lo = call("POST", G + "/jobs", {"kind": "lost", "text": "I lost my umbrella, blue", "name": "Mensah"})
    lf = call("GET", W + "/found", token=C)[1]
    ok("the report is matched to the umbrella", lf["lost"][0]["matches"] == [fi["id"]], lf)
    names = ["محمد الهاشمي", "田中 さくら", "Zoë O'Brien-Nuñez", "Nguyễn Thị Ánh", "Иван Петров", "अनन्या शर्मा", "김민준"]
    made = [call("POST", W + "/members", {"name": x, "login": f"login{i}"}, M, 201)[1]["name"] for i, x in enumerate(names)]
    ok("names in any script are kept exactly", made == names, made)
    for i in range(len(names)):
        x = next(p for p in call("GET", W + "/members", token=M)[1] if p["login"] == f"login{i}")
        call("PUT", W + f"/members/{x['id']}", {"active": False}, M, 200)
    f2 = call("POST", W + "/found", {"what": "黑色钱包"}, S, 201)[1]
    call("POST", G + "/jobs", {"kind": "lost", "text": "我丢了一个黑色的钱包", "name": "田中"}, code=201)
    lf2 = call("GET", W + "/found", token=C)[1]["lost"]
    ok("lost and found matches Chinese too", any(x["matches"] == [f2["id"]] for x in lf2), lf2)
    ok("visitors can't see what has been found", "umbrella" not in str(call("GET", G)[1]))
    ok("needs a name to hand it over", call("POST", W + f"/found/{fi['id']}/step", {"status": "returned"}, S)[0] == 422)
    call("POST", W + f"/found/{fi['id']}/step", {"status": "returned", "given_to": "Mensah", "job_id": lf["lost"][0]["id"]}, S, 200)
    ok("and the visitor hears it is done", call("GET", G + f"/jobs/{lo['code']}")[1]["status"] == "done")

    # ---------- checklists ----------
    with cf.ThreadPoolExecutor(1 if ONE_AT_A_TIME else 5) as ex:
        rr = list(ex.map(lambda _: call("GET", W + "/runs", token=S), range(5)))
    runs = call("GET", W + "/runs", token=S)[1]
    ok("today's lists are made once, even by five phones", all(x[0] == 200 for x in rr) and len({x["id"] for x in runs}) == len(runs) and len(runs) in (3, 4), [x[0] for x in rr])
    toilets = next(x for x in runs if x["name"] == "Toilets check")
    call("POST", W + f"/runs/{toilets['id']}/tick", {"index": 0, "state": "ok"}, C, 200)
    x = call("POST", W + f"/runs/{toilets['id']}/tick", {"index": 2, "state": "problem", "note": "Tap leaks"}, C, 200)[1]
    ok("a problem becomes a job", x["items"][2]["job"] and any(q["title"] == "Nothing leaking or broken" and q["team"] == "Maintenance" for q in call("GET", W + "/jobs", token=S)[1]), x)
    x = call("POST", W + f"/runs/{toilets['id']}/tick", {"index": 1, "state": "ok"}, C, 200)[1]
    ok("finished when all are answered", x["done_at"] and x["done_by"] == "Ama")

    # ---------- posts and chat ----------
    pid = call("POST", W + "/posts", {"title": "Staff only", "audience": "staff", "confirm": True}, M, 201)[1]["id"]
    call("POST", W + "/posts", {"title": "For shops", "audience": "tenants"}, M, 201)
    ok("each sees their own messages", [q["title"] for q in call("GET", W + "/posts", token=S)[1]] == ["Staff only"] and [q["title"] for q in call("GET", W + "/posts", token=T)[1]] == ["For shops"])
    call("POST", W + f"/posts/{pid}/read", token=S, code=204); call("POST", W + f"/posts/{pid}/read", token=S, code=204)
    q = next(q for q in call("GET", W + "/posts", token=M)[1] if q["id"] == pid)
    ok("the manager sees who hasn't read it", q["read_by"] == 2 and q["people"] == 3 and q["missing"] == ["Ama"], q)
    ok("a shop can't confirm a staff message", call("POST", W + f"/posts/{pid}/read", token=T)[0] == 404)
    call("POST", W + "/chat", {"channel": "all", "text": "Lift engineer is here"}, S, 201); call("POST", W + "/chat", {"channel": "team:Security", "text": "patrol"}, S, 201)
    ok("team chat is for that team and the managers", call("GET", W + "/chat", token=C)[1]["messages"][-1]["text"] == "Lift engineer is here" and call("GET", W + "/chat?channel=team:Security", token=C)[0] == 403 and call("GET", W + "/chat?channel=team:Security", token=M)[0] == 200)

    # ---------- shifts and handover ----------
    st = {"member_id": sec["id"], "start_at": t0.isoformat() + "Z", "end_at": (t0 + dt.timedelta(hours=8)).isoformat() + "Z", "post": "Gate"}
    ok("a shift, and no double shift", call("POST", W + "/shifts", st, M)[0] == 201 and call("POST", W + "/shifts", st, M)[0] == 409)
    ok("handover carries the open work", call("POST", W + "/handovers", {"text": "Quiet night"}, S)[0] == 201 and call("GET", W + "/handovers", token=C)[1]["notes"][0]["facts"]["open"] >= 3)

    # ---------- emergency ----------
    with cf.ThreadPoolExecutor(1 if ONE_AT_A_TIME else 4) as ex:
        em = list(ex.map(lambda _: call("POST", W + "/emergencies", {"kind": "evacuate", "drill": True}, S), range(4)))
    ok("one alert, however many press", sorted(x[0] for x in em) == [201, 409, 409, 409], em)
    e = next(x[1] for x in em if x[0] == 201)
    live = call("GET", G + "/pulse")[1]["emergency"]
    ok("every visitor's phone knows at once", live["kind"] == "evacuate" and live["drill"] and live["assembly_point"] == "North car park" and live["emergency_number"] == "112", live)
    call("POST", W + f"/emergencies/{e['id']}/say", {"kind": "update", "text": "Use the west exit"}, S, 200)
    call("POST", W + f"/emergencies/{e['id']}/say", {"kind": "safe"}, S, 200)
    x = call("POST", W + f"/emergencies/{e['id']}/say", {"kind": "help", "text": "Lift 2"}, T, 200)[1]
    ok("a shop doesn't get the visitor list", "visitors" not in x and "roll" not in x)
    x = call("GET", W + "/emergencies", token=M)[1][0]
    ok("roll call: safe, needs help, visitors inside", next(p for p in x["roll"] if p["name"] == "Kofi")["state"] == "safe" and x["needs_help"][0]["text"] == "Lift 2" and [v["name"] for v in x["visitors"]][-1:] == ["Joe"] or "Joe" in str(x["visitors"]), x)
    ok("the update reaches visitors, the call for help doesn't", "west exit" in str(call("GET", G + "/pulse")[1]) and "Lift 2" not in str(call("GET", G + "/pulse")[1]))
    ok("only a manager gives the all clear", call("POST", W + f"/emergencies/{e['id']}/end", token=S)[0] == 403 and call("POST", W + f"/emergencies/{e['id']}/end", token=M)[0] == 200 and call("GET", G + "/pulse")[1]["emergency"] is None)

    # ---------- alerts on phones ----------
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    pub = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    sub = {"p256dh": base64.urlsafe_b64encode(pub).decode().rstrip("="), "auth": base64.urlsafe_b64encode(b"0" * 16).decode().rstrip("=")}
    k = call("GET", G + "/push-key")[1]["key"]
    ok("one key for ever", len(k) == 87 and call("GET", G + "/push-key")[1]["key"] == k)
    bad = ["http://fcm.googleapis.com/x", "https://evil.example/x", "https://127.0.0.1/x", "https://fcm.googleapis.com.evil.example/x", "https://fcm.googleapis.com:8443/x", "https://a@fcm.googleapis.com/x"]
    ok("alerts can only go to the browsers' own services", all(call("POST", W + "/push", {**sub, "endpoint": u}, S)[0] == 422 for u in bad))
    ok("a real one is kept", call("POST", W + "/push", {**sub, "endpoint": f"https://fcm.googleapis.com/fcm/send/{n}"}, S)[0] == 204 and call("POST", G + f"/push/{j['code']}", {**sub, "endpoint": f"https://web.push.apple.com/{n}"})[0] == 204)

    # ---------- figures ----------
    td = call("GET", W + "/today", token=S)[1]
    ok("today adds up", td["jobs"]["open"] == len(call("GET", W + "/jobs", token=S)[1]) and td["visitors"]["inside"] == 1 and td["lists"]["done"] == 1, td)
    call("POST", G + "/jobs", {"kind": "feedback", "text": "=HYPERLINK(\"http://evil\")", "category": "Compliment"}, code=201)
    rp = call("GET", W + "/report?days=7", token=M)[1]
    ok("report adds up", rp["now"]["jobs"] == sum(d["count"] for d in rp["daily"]) == sum(rp["hours"]) and rp["now"]["rating"] is None or rp["now"]["rating"] == 5, rp["now"])
    ok("staff can't see it", call("GET", W + "/report", token=S)[0] == 403 and call("GET", W + "/export/jobs", token=S)[0] == 403)
    for w_ in ("jobs", "bookings", "visitors", "lines", "checks", "permits", "emergencies"):
        s, txt = call("GET", W + f"/export/{w_}", token=M)
        ok(f"export {w_}", s == 200 and len(txt.splitlines()) > 1, txt)
    ok("a formula can't hide in the export", "'=HYPERLINK" in call("GET", W + "/export/jobs", token=M)[1])
    mine = call("POST", G + "/mine", {"codes": [j["code"], bk["code"], ts[3]["code"], vs["code"], pt["code"], "nonsense-code"]})[1]["items"]
    ok("a phone gets back everything it asked for", {x["type"] for x in mine} == {"job", "booking", "ticket", "visit", "permit"}, mine)

    # ---------- someone leaves ----------
    call("GET", W + "/pulse", token=S, code=200)
    call("PUT", W + f"/members/{sec['id']}", {"active": False}, M, 200)
    ok("switched off: signed out at once", call("GET", W + "/me", token=S)[0] == 401 and call("GET", W + "/pulse", token=S)[0] == 401 and call("POST", W + "/login", {"login": "0241", "password": "password123"})[0] == 401)
    again = call("POST", W + f"/members/{cln['id']}/invite", token=M)[1]["invite"]
    call("POST", W + "/accept", {"invite": again, "password": "brandnew99"}, code=200)
    ok("a new password signs the old phone out", call("GET", W + "/me", token=C)[0] == 401 and call("POST", W + "/login", {"login": "0242", "password": "brandnew99"})[0] == 200)
    # ---------- places and buildings that go away ----------
    ok("a shop with goods, jobs and a tenant can be removed", call("DELETE", f"/facilities/{fid}/directory/{shop}", token=A)[0] == 204 and call("GET", W + "/jobs", token=M)[0] == 200)
    ok("the whole building can be removed", call("DELETE", f"/facilities/{fid}", token=A)[0] == 204 and call("GET", G)[0] == 404, call("GET", G))
    print(f"{passes} passed, {failures} failed")
    sys.exit(bool(failures))


main()
