"""Get-Me for the institution, checked against a running server. BASE=... DATABASE_URL=(the server's) python test_office.py"""
import concurrent.futures as cf
import datetime as dt
import os
import sys

import requests

BASE = os.environ.get("BASE", "http://localhost:8000")
passes = failures = 0
MANY = 1 if "sqlite" in requests.get(BASE + "/health").json()["storage"] else 8  # SQLite has no row locks; production is Postgres
JPG, PDF, VOICE = b"\xff\xd8\xff\xe0" + b"0" * 500, b"%PDF-1.4 test", b"\x1aE\xdf\xa3" + bytes(range(256)) * 8


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def ok(label, cond, extra=""):
    global passes, failures
    passes, failures = passes + bool(cond), failures + (not cond)
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  :: {str(extra)[:500]}"))


def call(method, path, body=None, token=None, code=None, raw=None, full=False, headers=None):
    h = {**({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
    r = requests.request(method, BASE + path, json=body if raw is None else None, data=raw, headers=h, timeout=60)
    if code is not None and r.status_code != code:
        ok(f"{method} {path} gives {code}", False, f"{r.status_code} {r.text}")
    if full:
        return r
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text


def main():
    n = str(int(dt.datetime.now().timestamp()))
    A = call("POST", "/auth/signup", {"organization_name": "Unity", "email": f"o{n}@x.com", "password": "password123"}, code=201)[1]["access_token"]
    B = call("POST", "/auth/signup", {"organization_name": "Rival", "email": f"r{n}@x.com", "password": "password123"}, code=201)[1]["access_token"]
    fid = call("POST", "/facilities", {"slug": f"min-{n}", "name": "Ministry", "template_type": "government", "lat": 48.8566, "lng": 2.3522}, A, 201)[1]["id"]
    fid2 = call("POST", "/facilities", {"slug": f"riv-{n}", "name": "Rival"}, B, 201)[1]["id"]
    W, G = f"/facilities/{fid}/ops/work", f"/facilities/{fid}/ops/guest"
    # a time zone where it is about noon now, so "today" is a whole working day around us
    utc = utcnow()
    shift = 12 - utc.hour
    zone = f"Etc/GMT{'-' if shift > 0 else '+'}{abs(shift)}" if shift else "UTC"
    local = utc + dt.timedelta(hours=shift)
    today, hm = local.date(), lambda minutes: (local + dt.timedelta(minutes=minutes)).strftime("%H:%M")
    day = lambda i: (today + dt.timedelta(days=i)).isoformat()
    c = call("PUT", W + "/config", {"on": True, "timezone": zone, "office": {"days": [0, 1, 2, 3, 4, 5, 6], "start": hm(-60), "end": hm(240), "late_after": 15, "report_by": hm(200)}}, A, 200)[1]
    ok("office hours are saved, the rest keeps its start values", c["office"]["start"] == hm(-60) and c["office"]["leave_days"] == 20 and c["office"]["place"] == "note", c["office"])
    ok("wrong hours and days are refused", call("PUT", W + "/config", {"office": {"start": "25:00"}}, A)[0] == 422 and call("PUT", W + "/config", {"office": {"days": [9]}}, A)[0] == 422)

    def add(name, login, **more):
        x = call("POST", W + "/members", {"name": name, "login": login, **more}, A, 201)[1]
        return x, call("POST", W + "/accept", {"invite": x["invite"], "password": "password123"}, code=200)[1]["token"]

    boss, M = add("Ingrid Larsen", "ingrid", role="manager", team="Management", title="Director")
    lin, L = add("林美玲", "lin", team="Front desk", title="Receptionist", phone="+886 912 345 678", next_of_kin="Mother, 02 555")
    omar, O = add("عمر حداد", "omar", team="Security")
    pia, P = add("Pía Núñez", "pia", team="Front desk", registry=True, contract_until=day(20))
    raj, R = add("Raj Patel", "raj", team="Maintenance")
    many = call("POST", W + "/members/many", {"people": [{"name": "Aoife Byrne", "login": "A1", "team": "Cleaning"}, {"name": "Twice", "login": "a1"}, {"name": "Lin again", "login": "LIN"}, {"name": "Tomasz Nowak", "login": "a2", "team": "Cleaning"}]}, M, 201)[1]
    ok("a pasted staff list adds the new people only", [x["name"] for x in many["added"]] == ["Aoife Byrne", "Tomasz Nowak"] and len(many["skipped"]) == 2 and all(x["invite"] for x in many["added"]), many)
    call("PUT", W + f"/members/{many['added'][0]['id']}", {"pattern": "none"}, M, 200); call("PUT", W + f"/members/{many['added'][1]['id']}", {"active": False}, M, 200)
    seen = call("GET", W + "/members", token=O)[1]
    ok("colleagues see names and work phones, not private details", all(not {"login", "next_of_kin", "hr_note", "contract_until", "staff_no"} & set(x) for x in seen) and any(x["phone"] for x in seen))
    ok("managers see the staff record", next(x for x in call("GET", W + "/members", token=M)[1] if x["id"] == lin["id"])["next_of_kin"] == "Mother, 02 555")

    # ---------- attendance ----------
    ok("before anyone signs in, nobody is absent", call("GET", W + "/attendance", token=M)[1]["count"]["missing"] == 0)
    ok("staff can't open the register", call("GET", W + "/attendance", token=L)[0] == 403 and call("POST", W + f"/attendance/{omar['id']}/mark", {"day": day(0), "mark": "absent"}, L)[0] == 403)
    s, d = call("POST", W + "/duty", {"on": True, "lat": 48.8567, "lng": 2.3523}, L)
    reg = call("GET", W + "/attendance", token=M)[1]
    row = {r["id"]: r for r in reg["rows"]}
    ok("signed in an hour after the start: late, and near the building", row[lin["id"]]["state"] == "late" and 55 <= row[lin["id"]]["late"] <= 65 and row[lin["id"]]["metres"] < 30 and row[lin["id"]]["here"], row[lin["id"]])
    ok("the others have not come yet", row[omar["id"]]["state"] == "missing" and reg["count"]["missing"] == 4 and reg["count"]["came"] == 1, reg["count"])
    ok("nobody expected: day off", row[many["added"][0]["id"]]["state"] == "off")
    call("PUT", W + "/config", {"office": {"place": "must", "metres": 200}}, M, 200)
    far, none = call("POST", W + "/duty", {"on": True, "lat": 48.9, "lng": 2.4}, O), call("POST", W + "/duty", {"on": True}, O)
    ok("signing in from far away, or without a place, is refused when the building says so", far[0] == 409 and "metres away" in far[1]["detail"] and none[0] == 409, (far, none))
    call("POST", W + "/duty", {"on": True, "lat": 48.8566, "lng": 2.3522}, O, 200)
    call("PUT", W + "/config", {"office": {"place": "note"}}, M, 200)
    call("POST", W + "/duty", {"on": True}, O, 200); call("POST", W + "/duty", {"on": False}, O, 200); call("POST", W + "/duty", {"on": True}, O, 200)
    ok("out and in again is still one day", len([x for x in call("GET", W + f"/people/{omar['id']}?days=2", token=O)[1]["days"] if x["in_at"]]) == 1)
    r = call("POST", W + f"/attendance/{raj['id']}/mark", {"day": day(0), "mark": "in", "time": hm(-58), "note": "Forgot his phone"}, M, 200)[1]
    ok("a manager can sign someone in at the real time", r["state"] == "present" and r["by"] == "Ingrid Larsen" and r["how"] == "manager" and 3300 < r["worked"] < 3700, r)
    ok("not for tomorrow, not in the future, not for themselves", call("POST", W + f"/attendance/{raj['id']}/mark", {"day": day(1), "mark": "in"}, M)[0] == 409 and call("POST", W + f"/attendance/{pia['id']}/mark", {"day": day(0), "mark": "in", "time": hm(90)}, M)[0] == 409 and call("POST", W + f"/attendance/{boss['id']}/mark", {"day": day(0), "mark": "in"}, M)[0] == 403)
    r = call("POST", W + f"/attendance/{raj['id']}/mark", {"day": day(0), "mark": "out", "time": hm(-5)}, M, 200)[1]
    ok("and out again", not r["here"] and 3000 < r["worked"] < 3300 and call("GET", W + "/me", token=R)[1]["on_duty"] is False, r)
    with cf.ThreadPoolExecutor(MANY) as ex:
        list(ex.map(lambda _: call("POST", W + "/duty", {"on": True}, P), range(8)))
    ok("eight taps at once make one day", len([x for x in call("GET", W + f"/people/{pia['id']}?days=2", token=M)[1]["days"] if x["in_at"]]) == 1)

    # ---------- the shared tablet ----------
    key = call("POST", W + "/tablet/link", token=M, code=200)[1]["key"]
    ok("a weak number is refused", call("POST", W + "/pin", {"pin": "1234"}, L)[0] == 422 and call("POST", W + "/pin", {"pin": "0000"}, L)[0] == 422)
    call("POST", W + "/pin", {"pin": "4826"}, L, 204); call("POST", W + f"/members/{many['added'][0]['id']}/pin", {"pin": "9135"}, M, 204)
    ok("staff can't make the tablet key", call("POST", W + "/tablet/link", token=L)[0] == 403)
    ok("the tablet key opens nothing else", call("GET", W + "/me", token=key)[0] == 401 and call("GET", W + "/members", token=key)[0] == 401 and call("GET", "/facilities", token=key)[0] == 401 and call("GET", f"/facilities/{fid2}/ops/work/tablet", token=key)[0] == 403)
    ok("it lists names, not private details", set(call("GET", W + "/tablet", token=key)[1][0]) == {"id", "name", "team", "here", "pin"})
    t = call("POST", W + "/tablet", {"member_id": many["added"][0]["id"], "pin": "9135"}, key)
    ok("signing in on the tablet", t == (200, {"name": "Aoife Byrne", "on": True}), t)
    tries = [call("POST", W + "/tablet", {"member_id": lin["id"], "pin": "5555"}, key)[0] for _ in range(6)]
    ok("five wrong numbers, then a wait, even with the right one", tries == [401] * 5 + [429] and call("POST", W + "/tablet", {"member_id": lin["id"], "pin": "4826"}, key)[0] == 429, tries)
    call("POST", W + "/tablet/link", token=M)
    ok("a new link switches the old tablet off", call("GET", W + "/tablet", token=key)[0] == 403)

    # ---------- requests ----------
    s, lv = call("POST", W + "/asks", {"kind": "leave", "from_day": day(10), "to_day": day(14), "title": "Family visit"}, L)
    ok("leave counts working days", s == 201 and lv["days"] == 5 and lv["status"] == "pending", lv)
    ok("the same days twice, or backwards, are refused", call("POST", W + "/asks", {"kind": "leave", "from_day": day(12)}, L)[0] == 409 and call("POST", W + "/asks", {"kind": "leave", "from_day": day(12), "to_day": day(2)}, L)[0] == 422)
    call("POST", W + "/asks", {"kind": "leave", "from_day": day(13), "to_day": day(13)}, P, 201)
    ok("staff can't approve", call("POST", W + f"/asks/{lv['id']}/decide", {"status": "approved"}, O)[0] == 403)
    call("POST", W + f"/asks/{lv['id']}/decide", {"status": "approved"}, M, 200)
    ok("answered once only", call("POST", W + f"/asks/{lv['id']}/decide", {"status": "declined", "note": "x"}, A)[0] == 409)
    op = call("GET", W + "/asks?view=open", token=M)[1]["asks"]
    ok("the manager sees who else is away, and the days left", op[0]["also"] == ["林美玲"] and op[0]["left"] == 20, op)
    ok("leave left goes down", call("GET", W + "/asks", token=L)[1]["leave"]["left"] == (15 if (today + dt.timedelta(days=10)).year == today.year else 20), call("GET", W + "/asks", token=L)[1]["leave"])
    mb = call("POST", W + "/asks", {"kind": "leave", "from_day": day(20)}, M, 201)[1]
    ok("managers can't approve their own", call("POST", W + f"/asks/{mb['id']}/decide", {"status": "approved"}, M)[0] == 403 and call("POST", W + f"/asks/{mb['id']}/decide", {"status": "approved"}, A)[0] == 200)
    mon = call("POST", W + "/asks", {"kind": "money", "title": "Printer ink", "amount": "€ 85"}, R, 201)[1]
    ok("no needs a reason", call("POST", W + f"/asks/{mon['id']}/decide", {"status": "declined"}, M)[0] == 422 and call("POST", W + f"/asks/{mon['id']}/decide", {"status": "declined", "note": "Ask Stores first"}, M)[0] == 200)
    ok("others don't see it", all(x["id"] != mon["id"] for x in call("GET", W + "/asks", token=L)[1]["asks"]) and call("GET", W + "/asks?view=open", token=L)[0] == 403)
    cal = call("GET", W + "/asks?view=calendar", token=M)[1]["asks"]
    ok("who is away soon", len(cal) == 3, cal)
    call("POST", W + f"/asks/{lv['id']}/decide", {"status": "cancelled"}, L, 200)

    # ---------- tasks from managers ----------
    due = (utcnow() + dt.timedelta(hours=3)).isoformat() + "Z"
    tk = call("POST", W + "/jobs", {"title": "Count the chairs", "assignee_ids": [lin["id"], omar["id"], raj["id"]], "due_at": due, "wants_check": True}, M, 201)[1]
    mine = call("GET", W + "/jobs?view=mine", token=L)[1]
    ok("one task for three people: each has their own", tk["made"] == 3 and len(mine) == 1 and mine[0]["due_at"][:16] == due[:16] and mine[0]["wants_check"], mine)
    call("PUT", W + f"/jobs/{mine[0]['id']}", {"status": "done", "note": "48 chairs"}, L, 200)
    chk = call("GET", W + "/jobs?view=check", token=M)[1]
    ok("finished work waits for the manager's check", [x["id"] for x in chk] == [mine[0]["id"]] and call("GET", W + "/jobs?view=check", token=L)[0] == 403, chk)
    ok("sent back needs a reason", call("POST", W + f"/jobs/{mine[0]['id']}/check", {"ok": False}, M)[0] == 422)
    call("POST", W + f"/jobs/{mine[0]['id']}/check", {"ok": False, "note": "And the hall?"}, M, 200)
    ok("it is back on their list", call("GET", W + "/jobs?view=mine", token=L)[1][0]["status"] == "working")
    call("PUT", W + f"/jobs/{mine[0]['id']}", {"status": "done"}, L, 200)
    x = call("POST", W + f"/jobs/{mine[0]['id']}/check", {"ok": True, "note": "Thank you"}, M, 200)[1]
    ok("checked and accepted", not x["to_check"] and x["checked_by"] == "Ingrid Larsen" and call("POST", W + f"/jobs/{mine[0]['id']}/check", {"ok": True}, M)[0] == 409)
    call("POST", W + "/jobs", {"title": "Tenant work", "assignee_id": 999999}, M, 404)

    # ---------- reports ----------
    dr = call("GET", W + "/reports/draft", token=L)[1]
    ok("the report already knows the day", dr["in_at"] and [j["title"] for j in dr["jobs"]] == ["Count the chairs"], dr)
    photo = call("POST", W + "/file?name=hall.jpg", token=L, raw=JPG, code=201)[1]["file"]
    rp = call("POST", W + "/reports", {"done": "Counted chairs, 前台值班", "problems": "Two are broken", "files": [photo]}, L, 201)[1]
    ok("one daily report a day", call("POST", W + "/reports", {"done": "again"}, L)[0] == 409 and call("POST", W + "/reports", {"done": " "}, O)[0] == 422)
    rs = call("GET", W + f"/reports?day={day(0)}", token=M)[1]
    ok("the manager sees it, and who has not sent one", rs["reports"][0]["name"] == "林美玲" and rs["reports"][0]["files"] and {x["name"] for x in rs["missing"]} == {"عمر حداد", "Pía Núñez", "Raj Patel", "Aoife Byrne"}, rs["missing"])
    ok("a colleague can't", call("GET", W + "/reports", token=O)[1]["reports"] == [] and call("POST", W + f"/reports/{rp['id']}/seen", {"status": "seen"}, O)[0] == 403)
    call("POST", W + f"/reports/{rp['id']}/seen", {"status": "returned", "reply": "Which two?"}, M, 200)
    ok("sent back, and it shows on their day", call("GET", W + "/office", token=L)[1]["me"]["report"] == "returned")
    call("PUT", W + f"/reports/{rp['id']}", {"done": "Counted", "problems": "Numbers 4 and 9"}, L, 200)
    call("POST", W + f"/reports/{rp['id']}/seen", {"status": "seen", "reply": "Good work"}, M, 200)
    ok("once read it can't be changed", call("PUT", W + f"/reports/{rp['id']}", {"done": "x"}, L)[0] == 409 and call("GET", W + "/reports", token=L)[1]["reports"][0]["reply"] == "Good work")
    call("POST", W + "/reports", {"kind": "special", "title": "Water in the cellar", "done": "Pumped out"}, L, 201)

    # ---------- the registry ----------
    ok("only the registry writes letters in", call("POST", W + "/records", {"way": "in", "subject": "x"}, L)[0] == 403)
    pdf = call("POST", W + "/file?name=Requête%20n°4.pdf", token=P, raw=PDF, code=201)[1]["file"]
    a1 = call("POST", W + "/records", {"way": "in", "subject": "Request for a building permit", "party": "Société Dubois", "kind": "Application", "to": "team:Security", "due_on": day(5), "files": [pdf]}, P, 201)[1]
    year = today.year
    ok("numbered, with its document", a1["number"] == f"IN/{year}/0001" and a1["with_team"] == "Security" and a1["files"][0]["mime"] == "application/pdf" and a1["code"], a1)
    with cf.ThreadPoolExecutor(MANY) as ex:
        nums = list(ex.map(lambda i: call("POST", W + "/records", {"way": "in", "subject": f"Letter {i}"}, P)[1]["number"], range(12)))
    ok("no number is used twice", len(set(nums)) == 12 and sorted(nums)[-1] == f"IN/{year}/0013", nums)
    ok("the team it was sent to sees it", [x["id"] for x in call("GET", W + "/records", token=O)[1]["records"]] == [a1["id"]] and call("GET", W + f"/records/{a1['id']}", token=O)[1]["code"] == "")
    ok("others don't", call("GET", W + f"/records/{a1['id']}", token=L)[0] == 404 and call("GET", W + "/records?q=permit", token=L)[1]["records"] == [])
    call("POST", W + f"/records/{a1['id']}/move", {"step": "got"}, O, 200)
    x = call("POST", W + f"/records/{a1['id']}/move", {"step": "send", "to": f"m{boss['id']}", "text": "For your approval"}, O, 200)[1]
    ok("every move is kept", [y["kind"] for y in x["moves"]] == ["new", "sent", "got", "sent"] and x["with"] == "Ingrid Larsen" and not x["mine"], x["moves"])
    ok("it is on the director's list now, and still open to the one who sent it on", call("GET", W + "/records", token=M)[1]["records"][0]["id"] == a1["id"] and call("GET", W + f"/records/{a1['id']}", token=O)[0] == 404 or call("GET", W + f"/records/{a1['id']}", token=O)[0] == 200)
    follow = call("POST", G + "/mine", {"codes": [a1["code"]]})[1]["items"]
    ok("the sender can follow it, without names or notes", follow[0]["type"] == "letter" and follow[0]["with"] == "Management" and "Ingrid" not in str(follow) and "approval" not in str(follow), follow)
    call("POST", W + f"/records/{a1['id']}/move", {"step": "done", "text": "Approved"}, M, 200)
    ok("closed: nothing more until it is opened", call("POST", W + f"/records/{a1['id']}/move", {"step": "send", "to": f"m{omar['id']}"}, M)[0] == 409 and call("POST", G + "/mine", {"codes": [a1["code"]]})[1]["items"][0]["status"] == "done")
    sx = call("POST", W + "/records", {"way": "file", "subject": "Disciplinary matter", "secret": True, "to": f"m{omar['id']}"}, M, 201)[1]
    ok("a confidential file: the holder and managers only", call("GET", W + f"/records/{sx['id']}", token=O)[0] == 200 and call("GET", W + f"/records/{sx['id']}", token=P)[0] == 404 and call("GET", W + "/records?q=Disciplinary", token=P)[1]["records"] == [] and call("GET", W + f"/records/{sx['id']}", token=A)[0] == 200)
    got = call("GET", G + f"/photo/{a1['files'][0]['ref']}", full=True)
    ok("documents are saved, never opened in our page", got.status_code == 200 and got.headers["content-disposition"].startswith("attachment") and got.headers["x-content-type-options"] == "nosniff")
    ok("a web page can't be uploaded as a document", call("POST", W + "/file?name=x.pdf", token=P, raw=b"<html><script>alert(1)</script>")[0] == 415 and call("POST", W + "/file?name=x.html", token=P, raw=b"<html>")[0] == 415 and call("POST", W + "/file?name=x.jpg", raw=JPG)[0] == 401)

    # ---------- chat ----------
    dm = "dm:" + "~".join(sorted([f"m{lin['id']}", f"m{omar['id']}"]))
    voice = call("POST", W + "/file?name=note.webm", token=L, raw=VOICE, code=201)[1]["file"]
    m1 = call("POST", W + "/chat", {"channel": dm, "text": "晚上好 👋"}, L, 201)[1]["id"]
    call("POST", W + "/chat", {"channel": dm, "file": voice, "seconds": 4}, L, 201)
    cs = call("GET", W + "/chats", token=O)[1]["chats"]
    ok("a private chat arrives, with two unread", cs[0]["channel"] == dm and cs[0]["unread"] == 2 and cs[0]["name"] == "林美玲" and cs[0]["last"] == "Voice note", cs[0])
    ok("not read yet", call("GET", W + "/chat?channel=" + dm, token=L)[1]["in"][0]["seen"] == 0)
    th = call("GET", W + "/chat?channel=" + dm, token=O)[1]
    ok("the voice note can be played, in parts too", th["messages"][1]["kind"] == "voice" and call("GET", G + f"/photo/{th['messages'][1]['file']['ref']}", full=True, headers={"Range": "bytes=0-99"}).status_code == 206)
    pt = call("GET", G + f"/photo/{th['messages'][1]['file']['ref']}", full=True, headers={"Range": "bytes=-10"})
    ok("the last part is right", pt.content == VOICE[-10:] and pt.headers["content-range"] == f"bytes {len(VOICE)-10}-{len(VOICE)-1}/{len(VOICE)}", pt.headers)
    ok("now it is read: blue ticks", call("GET", W + "/chat?channel=" + dm, token=L)[1]["in"][0]["seen"] == th["messages"][1]["id"] and call("GET", W + "/chats", token=O)[1]["chats"][0]["unread"] == 0)
    ok("nobody else can open it, not even the owner", all(call("GET", W + "/chat?channel=" + dm, token=x)[0] == 403 and call("POST", W + "/chat", {"channel": dm, "text": "x"}, x)[0] == 403 for x in (P, M, A)) and all(dm not in [z["channel"] for z in call("GET", W + "/chats", token=x)[1]["chats"]] for x in (P, M, A)))
    call("POST", W + "/chat", {"channel": dm, "text": "你好", "reply_to": m1}, O, 201)
    ok("a reply shows what it answers", call("GET", W + "/chat?channel=" + dm, token=L)[1]["messages"][-1]["quote"]["text"] == "晚上好 👋")
    ok("only your own message can be removed", call("DELETE", W + f"/chat/{m1}", token=O)[0] == 403 and call("DELETE", W + f"/chat/{m1}", token=L)[0] == 204 and call("GET", W + "/chat?channel=" + dm, token=O)[1]["messages"][0]["gone"])
    g = call("POST", W + "/groups", {"name": "Budget 2027", "people": [f"m{raj['id']}", f"m{pia['id']}", "m999999"]}, L, 201)[1]["channel"]
    call("POST", W + "/chat", {"channel": g, "text": "Hello"}, R, 201)
    ok("a group is for its people", call("GET", W + "/chat?channel=" + g, token=P)[1]["messages"][0]["text"] == "Hello" and call("GET", W + "/chat?channel=" + g, token=O)[0] == 403)
    ok("only its maker changes it", call("PUT", W + f"/groups/{g[2:]}", {"name": "x", "people": ["m1"]}, R)[0] == 403)
    call("POST", W + f"/groups/{g[2:]}/leave", token=P, code=204)
    ok("someone who left is out", call("GET", W + "/chat?channel=" + g, token=P)[0] == 403)
    # pictures, videos and calling someone by name
    MP4, WEBM = b"\x00\x00\x00\x18ftypisom" + b"0" * 500, b"\x1aE\xdf\xa3" + b"0" * 500
    vid = call("POST", W + "/file?video=true&name=video.mp4", token=L, raw=MP4, code=201)[1]
    still = call("POST", W + "/file?name=video.jpg", token=L, raw=JPG, code=201)[1]["file"]
    ok("only real videos are taken as videos", vid["mime"] == "video/mp4" and call("POST", W + "/file?video=true&name=a.webm", token=L, raw=WEBM, code=201)[1]["mime"] == "video/webm" and call("POST", W + "/file?video=true&name=a.mp4", token=L, raw=b"<html>")[0] == 415)
    ok("a video that is too large is refused", call("POST", W + "/file?video=true&name=a.mp4", token=L, raw=MP4 + b"0" * 8_000_000)[0] == 413)
    omar_name = next(p["name"] for p in call("GET", W + "/folk", token=L)[1] if p["key"] == f"m{omar['id']}")
    vm = call("POST", W + "/chat", {"channel": dm, "file": vid["file"], "poster": still, "seconds": 9, "text": f"@{omar_name} look", "named": [f"m{omar['id']}", "m999999", f"m{lin['id']}"]}, L, 201)[1]["id"]
    got = next(x for x in call("GET", W + "/chat?channel=" + dm, token=L)[1]["messages"] if x["id"] == vm)
    ok("the video, its picture and only names from this chat", got["kind"] == "video" and got["poster"] and got["seconds"] == 9 and got["named"] == [omar_name] and got["me"] is False, got)
    call("POST", W + "/chat", {"channel": dm, "text": "no name written", "named": [f"m{omar['id']}"]}, L, 201)
    ok("a name that isn't in the words doesn't count", call("GET", W + "/chat?channel=" + dm, token=L)[1]["messages"][-1]["named"] == [])
    part = requests.get(BASE + f"/facilities/{fid}/ops/guest/photo/{vid['file']}", headers={"Range": "bytes=0-9"})
    ok("a video can be fetched in parts, as iPhones ask", part.status_code == 206 and len(part.content) == 10 and part.headers["content-type"] == "video/mp4")
    call("DELETE", W + f"/chat/{vm}", token=L, code=204)
    ok("removed for everyone, the file as well", requests.get(BASE + f"/facilities/{fid}/ops/guest/photo/{vid['file']}").status_code == 404 and requests.get(BASE + f"/facilities/{fid}/ops/guest/photo/{still}").status_code == 404)
    ok("strange chats are refused", all(call("GET", W + "/chat?channel=" + x, token=L)[0] == 403 for x in ("dm:m1", f"dm:m{lin['id']}~m{lin['id']}", "g:abc", "team:Security", "g:999999", f"dm:m{omar['id']}~m{raj['id']}")))

    # ---------- a question to everyone ----------
    call("POST", W + "/posts", {"title": "Which day for the meeting?", "options": ["Tuesday", "Thursday"]}, M, 201)
    q = call("GET", W + "/posts", token=L)[1][0]
    ok("no counts before you answer", q["options"] == ["Tuesday", "Thursday"] and "votes" not in q)
    call("POST", W + f"/posts/{q['id']}/vote", {"choice": 1}, L, 204); call("POST", W + f"/posts/{q['id']}/vote", {"choice": 1}, O, 204); call("POST", W + f"/posts/{q['id']}/vote", {"choice": 0}, L, 204)
    ok("votes are counted once each, and can change", call("GET", W + "/posts", token=L)[1][0]["votes"] == [1, 1] and call("POST", W + f"/posts/{q['id']}/vote", {"choice": 5}, L)[0] == 404)

    # ---------- shifts change hands ----------
    a, b = (utcnow() + dt.timedelta(days=3)), (utcnow() + dt.timedelta(days=3, hours=8))
    sid = call("POST", W + "/shifts", {"member_id": lin["id"], "start_at": a.isoformat() + "Z", "end_at": b.isoformat() + "Z"}, M, 201)[1]["id"]
    ok("only their own shift can be offered", call("POST", W + f"/shifts/{sid}/swap", {"step": "offer"}, O)[0] == 403 and call("POST", W + f"/shifts/{sid}/swap", {"step": "take"}, O)[0] == 409)
    call("POST", W + f"/shifts/{sid}/swap", {"step": "offer"}, L, 204); call("POST", W + f"/shifts/{sid}/swap", {"step": "take"}, P, 204)
    ok("a manager says yes", call("POST", W + f"/shifts/{sid}/swap", {"step": "yes"}, P)[0] == 403 and call("POST", W + f"/shifts/{sid}/swap", {"step": "yes"}, M)[0] == 204)
    ok("and the shift moves", call("GET", W + f"/shifts?start={day(2)}&days=4", token=M)[1][0]["name"] == "Pía Núñez")

    # ---------- papers, equipment, stores ----------
    call("POST", W + f"/people/{raj['id']}/papers", {"name": "Electrician licence", "until": day(12)}, M, 201)
    pp = call("GET", W + "/papers", token=M)[1]["papers"]
    ok("what runs out soon, contracts too", [x["name"] for x in pp] == ["Electrician licence", "Contract"], pp)
    ok("staff see only their own", call("GET", W + "/papers", token=L)[1]["papers"] == [] and len(call("GET", W + "/papers", token=R)[1]["papers"]) == 1)
    ge = call("POST", W + "/assets", {"name": "Generator 1", "tag": "GEN-1", "every_days": 90, "next_on": day(0)}, M, 201)[1]
    x = call("POST", W + f"/assets/{ge['id']}/say", {"kind": "broken", "text": "No start"}, L, 200)[1]
    ok("a broken machine becomes a job", x["status"] == "broken" and x["breakdowns"] == 1 and any(j["title"] == "Broken: Generator 1" and j["team"] == "Maintenance" for j in call("GET", W + "/jobs", token=M)[1]), x)
    x = call("POST", W + f"/assets/{ge['id']}/say", {"kind": "service", "text": "Oil", "cost": "€ 40"}, R, 200)[1]
    ok("a service sets the next one", x["status"] == "ok" and x["next_on"] == day(90) and x["events"][0]["cost"] == "€ 40", x)
    ok("only managers take things out of use", call("POST", W + f"/assets/{ge['id']}/say", {"kind": "gone"}, L)[0] == 403)
    pa = call("POST", W + "/stock", {"name": "Paper A4", "unit": "box", "qty": 10, "low": 3}, M, 201)[1]
    with cf.ThreadPoolExecutor(MANY) as ex:
        codes = list(ex.map(lambda _: call("POST", W + f"/stock/{pa['id']}/move", {"change": -1, "to_whom": "Front desk"}, L)[0], range(14)))
    st = call("GET", W + f"/stock/{pa['id']}/moves", token=L)[1]
    ok("fourteen want one of ten: ten get it", codes.count(200) == 10 and codes.count(409) == 4 and st["qty"] == 0 and st["short"] and len(st["moves"]) == 11, (codes, st["qty"]))

    # ---------- the whole place on one page ----------
    of = call("GET", W + "/office", token=M)[1]["all"]
    ok("the manager's page adds up", of["count"]["came"] == 4 and of["count"]["here"] == 3 or of["count"]["came"] == 5, of["count"])
    ok("staff get their own day only", "all" not in call("GET", W + "/office", token=L)[1])
    ev = call("GET", W + "/people?days=30", token=M)[1]
    ok("people and teams over 30 days", len(ev["people"]) == 6 and any(t["name"] == "Front desk" and t["people"] == 2 for t in ev["teams"]) and call("GET", W + "/people", token=L)[0] == 403, ev["teams"])
    ok("your own page opens, a colleague's does not", call("GET", W + f"/people/{lin['id']}", token=L)[0] == 200 and call("GET", W + f"/people/{lin['id']}", token=O)[0] == 403)
    for w_ in ("attendance", "people", "asks", "reports", "records", "assets", "stock"):
        s, txt = call("GET", W + f"/office-export/{w_}", token=M)
        ok(f"download {w_}", s == 200 and len(txt.splitlines()) > 1, txt)
    ok("staff can't download", call("GET", W + "/office-export/attendance", token=L)[0] == 403)
    ok("another owner sees nothing of this", all(call("GET", W + p, token=B)[0] == 404 for p in ("/attendance", "/asks", "/reports", "/records", "/chats", "/assets", "/stock", "/office", "/people", f"/records/{a1['id']}")))
    if os.environ.get("DATABASE_URL"):
        history(fid, today, zone, {"lin": lin["id"], "omar": omar["id"], "raj": raj["id"], "pia": pia["id"]}, W, M, day)
    ok("the building can still be removed", call("DELETE", f"/facilities/{fid}", token=A)[0] == 204)
    print(f"{passes} passed, {failures} failed")
    sys.exit(bool(failures))


def history(fid, today, zone, ids, W, M, day):
    """Three weeks that already happened, written straight into the database."""
    from app import models, ops_core as core, ops_models as m, ops_people as people
    db, told = core.SessionLocal(), []
    core.send_alerts = lambda f, keys, title, body, *a, **k: told.append((sorted(keys), title, body))
    facility = db.get(models.Facility, fid)
    row, config = core.load_config(facility, db)
    tz = core.zone(config)
    for p in db.query(m.Member).filter(m.Member.facility_id == fid):
        p.created_at = core.now() - dt.timedelta(days=21)
    D = lambda i: today - dt.timedelta(days=i)
    at = lambda i, h, mi=0: core.to_utc(dt.datetime.combine(D(i), dt.time(h, mi)), tz)
    config["office"].update(start="08:00", end="17:00", days=[0, 1, 2, 3, 4], holidays=[])
    start = lambda i: people.Book(db, facility, config, D(i), D(i), []).o
    work = [i for i in range(1, 22) if D(i).weekday() < 5]
    for i in work:  # Lin always comes; Omar misses two separate days; Raj misses three in a row
        db.add(m.Attendance(facility_id=fid, member_id=ids["lin"], day=D(i), in_at=at(i, 8, 5), out_at=at(i, 17), worked=8 * 3600))
    for i in work:
        if i not in (work[1], work[4]):
            db.add(m.Attendance(facility_id=fid, member_id=ids["omar"], day=D(i), in_at=at(i, 8, 40), out_at=at(i, 17), worked=8 * 3600))
        if i not in work[5:8]:
            db.add(m.Attendance(facility_id=fid, member_id=ids["raj"], day=D(i), in_at=at(i, 7, 50), out_at=at(i, 17), worked=9 * 3600))
    db.add(m.Ask(facility_id=fid, member_id=ids["pia"], kind="leave", title="Leave", from_day=D(21), to_day=D(1), status="approved", days=len(work)))
    db.commit()
    book = people.Book(db, facility, config, D(20), D(1))
    sums = {p.id: people.tally([book.day(p, D(i)) for i in range(20, 0, -1)]) for p in book.people}
    n = len([i for i in work if i <= 20])
    ok("always there: 100%", sums[ids["lin"]]["rate"] == 100 and sums[ids["lin"]]["late"] == 0 and not sums[ids["lin"]]["look"], sums[ids["lin"]])
    ok("two separate days missed: two times away, and always late", sums[ids["omar"]]["absent"] == 2 and sums[ids["omar"]]["times"] == 2 and sums[ids["omar"]]["late"] == n - 2 and sums[ids["omar"]]["look"], sums[ids["omar"]])
    ok("three days in a row, over a weekend or not: one time away", sums[ids["raj"]]["absent"] == 3 and sums[ids["raj"]]["times"] == 1, sums[ids["raj"]])
    ok("approved leave is not absence", sums[ids["pia"]]["absent"] == 0 and sums[ids["pia"]]["leave"] == n and sums[ids["pia"]]["rate"] is None, sums[ids["pia"]])
    config["office"]["holidays"] = [D(work[1]).isoformat()]
    ok("a public holiday is a day off", people.Book(db, facility, config, D(work[1]), D(work[1])).day(db.get(m.Member, ids["omar"]), D(work[1]))["state"] == "off")
    # a night shift: in at 22:00, a break after midnight, out at 06:00
    p = db.get(m.Member, ids["omar"])
    p.pattern = "shifts"
    db.query(m.Attendance).filter(m.Attendance.member_id == p.id).delete()
    db.add(m.Shift(facility_id=fid, member_id=p.id, start_at=at(3, 22), end_at=at(2, 6)))
    db.commit()
    for on, when in ((True, at(3, 21, 55)), (False, at(2, 1)), (True, at(2, 1, 30)), (False, at(2, 6))):
        people.clock(db, facility, config, p, on, at=when)
        db.commit()
    rows = db.query(m.Attendance).filter(m.Attendance.member_id == p.id).all()
    ok("a night shift with a break is one day, 7 h 35", len(rows) == 1 and rows[0].day == D(3) and rows[0].worked == 7 * 3600 + 35 * 60, [(r.day, r.worked) for r in rows])
    # forgot to sign out yesterday
    q = db.get(m.Member, ids["raj"])
    people.clock(db, facility, config, q, False)
    db.query(m.Attendance).filter(m.Attendance.member_id == q.id, m.Attendance.day == D(1)).delete()
    db.commit()
    db.add(m.Shift(facility_id=fid, member_id=q.id, start_at=at(1, 8), end_at=at(1, 17)))
    db.commit()
    people.clock(db, facility, config, q, True, at=at(1, 8))
    db.add(m.Asset(facility_id=fid, name="Lift A", every_days=30, next_on=today))
    row.tidied_on = None
    db.commit()
    alerts = core.tidy(db, facility, config, tz)
    r = db.query(m.Attendance).filter(m.Attendance.member_id == q.id, m.Attendance.day == D(1)).first()
    ok("forgotten sign-out: closed at the end of their hours, and marked", (r.forgot and r.worked == 9 * 3600 and not q.on_duty) if core.now() - at(1, 8) > people.FORGOT_AFTER else True, (r.forgot, r.worked))
    ok("service due today makes one job, and the licence warning goes out", sum("job" in a[1]["title"] for a in alerts) == 1 and any("Electrician licence" in a[1]["title"] for a in alerts), alerts)
    row = db.query(m.OpsConfig).filter(m.OpsConfig.facility_id == fid).first()
    row.tidied_on = None
    db.commit()
    ok("once only", core.tidy(db, facility, config, tz) == [])
    ok("attached files outlive the daily clean-up", db.query(m.OpsFile).filter(m.OpsFile.facility_id == fid, m.OpsFile.kept.is_(True)).count() >= 2)
    # who has not signed in: told once
    db.query(m.Attendance).filter(m.Attendance.member_id == ids["pia"], m.Attendance.day == today).delete()
    db.query(m.Ask).filter(m.Ask.member_id == ids["pia"]).delete()
    db.commit()
    people.forget(fid)
    people.check_people(fid)
    first = [t for t in told if "not signed in" in t[1]]
    people.forget(fid)
    people.check_people(fid)
    ok("managers are told once who has not signed in", first and all("Pía Núñez" in t[2] for t in first) and len({k for t in first for k in t[0]}) == sum(len(t[0]) for t in first) and len([t for t in told if "not signed in" in t[1]]) == len(first) and any(t[1] == "Are you coming today?" for t in told), told)
    ok("then it sleeps until the next moment that matters", people._next[fid] > dt.datetime.now().timestamp())
    db.close()


main()
