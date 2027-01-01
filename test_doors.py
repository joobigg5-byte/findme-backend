"""Plaques, stays, take-and-return, rounds and parcels, checked against a running server."""
import datetime as dt
import os
import sys
import threading

import requests

BASE = os.environ.get("BASE", "http://127.0.0.1:8000")
passes = failures = 0
JPG = b"\xff\xd8\xff\xe0" + b"0" * 500


def ok(label, cond, extra=""):
    global passes, failures
    passes, failures = passes + bool(cond), failures + (not cond)
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  :: {str(extra)[:500]}"))


def call(method, path, body=None, token=None, code=None, raw=None):
    r = requests.request(method, BASE + path, json=body if raw is None else None, data=raw, headers={"Authorization": f"Bearer {token}"} if token else {}, timeout=30)
    if code is not None and r.status_code != code:
        ok(f"{method} {path} gives {code}", False, f"{r.status_code} {r.text}")
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text


def at(hours):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)).isoformat()


def main():
    n = str(int(dt.datetime.now().timestamp() * 10))
    A = call("POST", "/auth/signup", {"organization_name": "Harbour", "email": f"a{n}@x.com", "password": "password123"}, code=201)[1]["access_token"]
    B = call("POST", "/auth/signup", {"organization_name": "Rival", "email": f"b{n}@x.com", "password": "password123"}, code=201)[1]["access_token"]
    fid = call("POST", "/facilities", {"slug": f"hotel-{n}", "name": "Harbour Hotel", "template_type": "hotel"}, A, 201)[1]["id"]
    G, W = f"/facilities/{fid}/ops/guest", f"/facilities/{fid}/ops/work"
    ok("nothing works before Get-Me is on", call("GET", G + "/doors/abcabcabcabc")[0] == 404)
    call("PUT", W + "/config", {"on": True, "timezone": "UTC"}, A, 200)

    def person(name, team, role="staff"):
        x = call("POST", W + "/members", {"name": name, "login": name.lower() + n, "team": team, "role": role}, A, 201)[1]
        return call("POST", W + "/accept", {"invite": x["invite"], "password": "password123"}, code=None)[1]["token"]

    desk, clean, guard = person("Dina", "Front desk"), person("Carla", "Housekeeping"), person("Gus", "Security")
    me = lambda t: call("GET", W + "/me", token=t)[1]["key"]

    # ---------- plaques ----------
    s, ds = call("POST", W + "/doors", {"kind": "hotel", "names": ["Room 314", "Room 315", "Room 9", "room 314 ", "Room 314"]}, A)
    ok("many plaques at once, no doubles", s == 201 and [d["name"] for d in ds] == ["Room 314", "Room 315", "Room 9", "room 314"][:len(ds)] and len({d["code"] for d in ds}) == len(ds), ds)
    door = ds[0]
    ok("staff can't make plaques, rivals see nothing", call("POST", W + "/doors", {"kind": "hotel", "names": ["X"]}, desk)[0] == 403 and call("GET", W + "/doors", token=B)[0] == 404)
    ok("in the order people count", [d["name"] for d in call("GET", W + "/doors", token=A)[1]][0] == "Room 9")
    ok("the team sees doors without their codes", all(not d["code"] for d in call("GET", W + "/doors", token=desk)[1]))
    photo = call("POST", W + "/photo", token=A, raw=JPG)[1]["photo"]
    cards = [{"k": "wifi", "t": "Wi-Fi", "ssid": "Harbour", "key": "sea-2027", "lock": False}, {"k": "entry", "t": "Getting in", "x": "Hold the card to the lock", "lock": False}, {"k": "howto", "t": "Air conditioning", "x": "Blue button", "lock": True, "photo": photo},
             {"k": "emergency", "t": "Fire", "x": "Use the stairs", "lock": False}]
    s, g = call("PUT", W + "/guides/hotel", {"cards": cards, "menu": [{"n": "Club sandwich", "p": "$12.50"}, {"n": "Soup", "p": "$7"}], "menu_team": "Housekeeping", "rules": "No smoking.", "sign": True, "phone": "+44 20 7946 0000", "pay_url": "https://pay.example.com/h"}, A)
    ok("the guide is saved, the rest keeps its start", s == 200 and len(g["cards"]) == 4 and g["asks"][0]["n"] == "Clean my room", g)
    ok("Wi-Fi and the way in can never be public", all(c["lock"] for c in g["cards"] if c["k"] in ("wifi", "entry")))
    ok("a payment page must be https", call("PUT", W + "/guides/hotel", {"pay_url": "http://x.com"}, A)[0] == 422 and call("PUT", W + "/guides/hotel", {"pay_url": "javascript:alert(1)"}, A)[0] == 422)
    ok("only managers write guides", call("PUT", W + "/guides/hotel", {"rules": "x"}, desk)[0] == 403)
    D = G + "/doors/" + door["code"]
    s, v = call("GET", D)
    ok("a scan shows only what everyone may know", s == 200 and [c["t"] for c in v["cards"]] == ["Fire"] and "sea-2027" not in str(v) and v["locked"] and v["asks"] == [] and not v["phone"], v)
    ok("a stranger can't order for the room", call("POST", D + "/ask", {"what": "Clean my room"})[0] == 403)

    # ---------- a stay ----------
    stay = {"door_id": door["id"], "name": "Mei Tanaka", "contact": "mei@example.com", "people": 2, "from_at": at(-1), "until_at": at(48), "entry": "Door code 4821#"}
    s, st = call("POST", W + "/stays", stay, desk)
    ok("the desk adds a stay", s == 201 and st["word"] and st["phase"] == "now" and st["entry"] == "Door code 4821#", st)
    ok("no two guests in one room", call("POST", W + "/stays", {**stay, "name": "Other"}, desk)[0] == 409 and call("POST", W + "/stays", {**stay, "name": "Sister", "anyway": True}, desk)[0] == 201)
    row = next(x for x in call("GET", W + "/stays", token=clean)[1] if x["name"] == "Mei Tanaka")
    ok("cleaners see who, never the door code", row["until_at"] and not row["entry"] and not row["word"] and not row["code"], row)
    ok("and can't add stays", call("POST", W + "/stays", stay, clean)[0] == 403)
    ok("a wrong number", call("POST", D + "/open", {"word": "AAAABBBB"})[0] == 403)
    s, o = call("POST", D + "/open", {"word": st["word"].lower()})
    ok("the right number opens the page", s == 200 and o["code"] == st["code"], o)
    other = ds[1]
    ok("but not another door", call("POST", G + f"/doors/{other['code']}/open", {"word": st["word"]})[0] == 403)
    S = G + "/stays/" + st["code"]
    v = call("GET", S)[1]
    ok("before the rules are signed: no way in, no Wi-Fi", v["must_sign"] and not v["entry"] and v["has_entry"] and "sea-2027" not in str(v) and "4821" not in str(v) and "Wi-Fi" in v["waiting"], v)
    ok("the rules need a name", call("POST", S + "/checkin", {"agreed": True})[0] == 422)
    s, v = call("POST", S + "/checkin", {"agreed": True, "signed": "Mei Tanaka", "people": 2, "arrival": "about 16:00", "plate": "ab 123"})
    ok("checked in online: now they open", s == 200 and v["entry"] == "Door code 4821#" and "sea-2027" in str(v) and v["status"] == "ready" and v["plate"] == "AB 123", v)
    s, j = call("POST", S + "/ask", {"what": "Towels or toiletries", "text": "Two please"})
    ok("towels go to housekeeping with the room", s == 201 and j["title"] == "Room 314: Towels or toiletries" and j["place"] == "Room 314", j)
    jobs = call("GET", W + "/jobs", token=clean)[1]
    jobs = jobs if isinstance(jobs, list) else jobs.get("jobs", [])
    ok("housekeeping sees it", any(x["title"].startswith("Room 314: Towels") for x in jobs), jobs)
    s, j = call("POST", S + "/ask", {"items": [{"i": 0, "n": 2}, {"i": 1, "n": 1}], "when": "19:30"})
    ok("an order adds up", s == 201 and "Total: $32" in j["detail"] and "2 x Club sandwich" in j["detail"] and "19:30" in j["detail"], j)
    ok("not on the menu", call("POST", S + "/ask", {"items": [{"i": 9, "n": 1}]})[0] == 409 and call("POST", S + "/ask", {"what": "A pony"})[0] == 422)
    v = call("GET", S)[1]
    ok("their requests are on their page", len(v["requests"]) == 2 and v["requests"][0]["status"] == "new")
    full = call("GET", W + f"/stays/{st['id']}", token=desk)[1]
    ok("the record shows what happened", [e["text"] for e in full["events"]][-1] == "Added" and any("Accepted the rules" in e["text"] for e in full["events"]) and any("way in" in e["text"] for e in full["events"]) and len(full["jobs"]) == 2, full["events"])

    # ---------- the bell ----------
    s, k = call("POST", D + "/knock", {"what": "delivery", "name": "Courier", "text": "Flowers"})
    ok("the bell rings, and says nothing about who is in", s == 201 and k["status"] == "rung" and "Mei" not in str(k), k)
    v = call("GET", S)[1]
    ok("the guest sees it", v["knocks"][0]["text"] == "Flowers")
    ok("and answers", call("POST", S + f"/knocks/{v['knocks'][0]['id']}", {"reply": "Leave it at the door"})[0] == 204 and call("POST", G + "/mine", {"codes": [k["code"]]})[1]["items"][0]["reply"] == "Leave it at the door")
    k2 = call("POST", G + f"/doors/{other['code']}/knock", {"what": "visitor"})[1]
    kid = next(x for x in call("GET", W + "/knocks", token=desk)[1] if x["door"] == "Room 315")["id"]
    ok("an empty room's bell reaches the desk", call("POST", W + f"/knocks/{kid}", {"reply": "Please come to the desk"}, desk)[0] == 204)
    ok("one guest can't answer another door", call("POST", S + f"/knocks/{kid}", {"reply": "x"})[0] == 404)

    # ---------- parcels ----------
    who = call("GET", W + "/parcels/people", token=desk)[1]
    ok("who it can be for", any(x["key"] == f"s{st['id']}" for x in who) and any(x["name"].startswith("Gus") for x in who), who)
    s, p = call("POST", W + "/parcels", {"what": "Parcel", "stay_id": st["id"], "carrier": "DHL", "kept_at": "Shelf 2"}, desk)
    ok("a parcel is written down", s == 201 and p["for"] == "Mei Tanaka" and p["door"] == "Room 314" and p["number"] == 1 and "pin" not in p, p)
    pin = call("GET", S)[1]["parcels"][0]["pin"]
    ok("a wrong number, and no check", call("POST", W + f"/parcels/{p['id']}/give", {"pin": "99999"}, desk)[0] == 403 and call("POST", W + f"/parcels/{p['id']}/give", {"to": "Someone"}, desk)[0] == 422)
    s, p = call("POST", W + f"/parcels/{p['id']}/give", {"pin": pin}, desk)
    ok("given with the right number", s == 200 and p["status"] == "given" and p["given_to"] == "Mei Tanaka", p)
    ok("not twice", call("POST", W + f"/parcels/{p['id']}/give", {"pin": pin}, desk)[0] == 409)
    gid = int(me(guard)[1:])
    p = call("POST", W + "/parcels", {"what": "Letter", "member_id": gid}, desk)[1]
    ok("a colleague finds the number", len(call("GET", W + "/parcels/mine", token=guard)[1][0]["pin"]) == 4 and call("GET", W + "/parcels/mine", token=clean)[1] == [])
    ok("or the desk checks who they are", call("POST", W + f"/parcels/{p['id']}/give", {"to": "Gus", "checked": True}, desk)[1]["status"] == "given")

    # ---------- leaving ----------
    s, v = call("POST", S + "/leave", {"stars": 5, "note": "Lovely"})
    ok("they leave: the page closes", s == 200 and v["phase"] == "over" and not v["cards"] and "4821" not in str(v) and "sea-2027" not in str(call("GET", S)[1]), v)
    jobs = call("GET", W + "/jobs", token=clean)[1]
    jobs = jobs if isinstance(jobs, list) else jobs.get("jobs", [])
    ok("the cleaners get the room", any(x["title"] == "Clean and check: Room 314" for x in jobs))
    ok("nothing more from that page", call("POST", S + "/ask", {"what": "Towels or toiletries"})[0] == 409 and call("POST", D + "/open", {"word": st["word"]})[0] == 403)
    early = call("POST", W + "/stays", {**stay, "door_id": ds[1]["id"], "from_at": at(30), "until_at": at(60), "name": "Omar"}, A)[1]
    E = G + "/stays/" + early["code"]
    v = call("POST", E + "/checkin", {"agreed": True, "signed": "Omar"})[1]
    ok("days before: the page opens, the way in doesn't", v["phase"] == "before" and not v["entry"] and v["has_entry"] and any(c["t"] == "Air conditioning" for c in v["cards"]) and "sea-2027" not in str(v), v)
    ok("no arriving or ordering yet", call("POST", E + "/here")[0] == 409 and call("POST", E + "/ask", {"items": [{"i": 0, "n": 1}]})[0] == 409)
    new = call("POST", W + f"/stays/{early['id']}/step?step=renew", token=desk)[1]
    ok("a new link ends the old one", new["code"] != early["code"] and call("GET", E)[0] == 404 and call("GET", G + "/stays/" + new["code"])[0] == 200)
    call("POST", W + f"/stays/{early['id']}/step?step=cancel", token=desk)
    ok("cancelled means closed", call("GET", G + "/stays/" + new["code"])[1]["phase"] == "over")
    for _ in range(13):
        s = call("POST", G + f"/doors/{other['code']}/open", {"word": "WRNGWRNG"})[0]
    ok("guessing is stopped", s == 429, s)
    c = call("POST", W + f"/doors/{door['id']}/new-code", token=A)[1]
    ok("a copied plaque is switched off", call("GET", D)[0] == 404 and call("GET", G + "/doors/" + c["code"])[0] == 200)

    # ---------- apartments: residents, guest passes ----------
    call("PUT", W + "/config", {"modules": {"visitors": True}}, A, 200)
    flat = call("POST", W + "/doors", {"kind": "flat", "names": ["Apartment 402"]}, A)[1][0]
    r = call("POST", W + "/stays", {"door_id": flat["id"], "role": "resident", "name": "Ana Silva", "from_at": at(-5)}, A)[1]
    R = G + "/stays/" + r["code"]
    s, g1 = call("POST", R + "/guests", {"name": "Uncle Ben", "plate": "xy 99", "expected_at": at(3)})
    v = call("GET", W + "/visits", token=guard)[1]["expected"][0]
    ok("a resident announces a guest, the gate sees the plate", s == 201 and v["plate"] == "XY 99" and v["host"] == "Ana Silva, Apartment 402", v)
    ok("and can take it back", call("DELETE", R + "/guests/" + g1["code"])[0] == 204 and call("GET", W + "/visits", token=guard)[1]["expected"] == [])
    ok("a resident has no check-out", call("POST", R + "/leave", {})[0] == 409 and call("GET", R)[1]["until_at"] is None)
    ok("a guest needs an end", call("POST", W + "/stays", {"door_id": flat["id"], "name": "X", "from_at": at(0)}, A)[0] == 422)

    # ---------- somebody's home ----------
    h = call("POST", "/facilities", {"slug": f"home-{n}", "name": "Our house", "template_type": "house", "address": "1 Secret Lane", "phone": "555", "lat": 5.6, "lng": -0.2}, A, 201)[1]
    ok("a home's address isn't for everyone", call("GET", f"/facilities/by-slug/home-{n}")[1]["address"] == "" and call("GET", f"/facilities/{h['id']}")[1]["lat"] is None and h["address"] == "1 Secret Lane" and [f for f in call("GET", "/facilities", token=A)[1] if f["id"] == h["id"]][0]["lat"] == 5.6)

    # ---------- inventory ----------
    home = call("POST", W + "/doors", {"kind": "stay", "names": ["Loft A", "Loft B"]}, A, 201)[1]
    I = W + f"/doors/{home[0]['id']}"
    things = [{"room": "Kitchen", "name": "Dinner plates", "qty": 6, "value": "$5"}, {"room": "Kitchen", "name": "Coffee capsules", "qty": 10, "kind": "use"}, {"room": "Living room", "name": "TV remote", "qty": 1, "value": "$20"}, {"room": "Bedroom", "name": "Lamp", "qty": 2, "value": "$30"}]
    ok("a list for a home", call("POST", I + "/items", {"items": things}, A)[1]["count"] == 4 and call("POST", I + "/items", {"items": things}, clean)[0] == 403)
    ok("again changes nothing twice", call("POST", I + "/items", {"items": [{**things[0], "qty": 8}]}, A)[1]["count"] == 4)
    call("PUT", W + f"/items/{call('GET', I + '/items', token=A)[1]['items'][0]['id']}", things[0], A, 200)
    ok("copied to the other home", call("POST", I + "/items/copy", {"to": [home[1]["id"]]}, A)[1]["doors"] == 1 and len(call("GET", W + f"/doors/{home[1]['id']}/items", token=clean)[1]["items"]) == 4)
    it = {x["name"]: x["id"] for x in call("GET", I + "/items", token=clean)[1]["items"]}
    line = lambda n, have, **k: {"id": it[n], "have": have, **k}
    gs = call("POST", W + "/stays", {"door_id": home[0]["id"], "name": "Leo Brandt", "from_at": at(-1), "until_at": at(20)}, desk, 201)[1]
    L = G + "/stays/" + gs["code"]
    inv = call("GET", L)[1]["inventory"]
    gi = call("GET", L + "/items")[1]
    ok("the guest is asked once, and sees no prices", inv == {"count": 4, "done_at": None, "bad": 0, "open": True} and len(gi["items"]) == 4 and "value" not in gi["items"][0], (inv, gi))
    s, r = call("POST", L + "/items", {"signed": "Leo Brandt", "lines": [line("Dinner plates", 5), line("Coffee capsules", 10), line("TV remote", 1), line("Lamp", 2, broken=1, note="Cracked")]})
    ok("what was wrong on arrival is written down", s == 201 and r["bad"] == 2 and call("POST", L + "/items", {"signed": "Leo", "lines": [line("Lamp", 2)]})[0] == 409, r)
    jobs = call("GET", W + "/jobs", token=A)[1]
    jobs = jobs if isinstance(jobs, list) else jobs.get("jobs", [])
    ok("and the host gets a job", any(x["title"] == "Loft A: Missing or broken on arrival" for x in jobs), [x["title"] for x in jobs])
    call("POST", L + "/leave", {})
    row = next(x for x in call("GET", W + "/inventory", token=clean)[1] if x["name"] == "Loft A")
    ok("after they leave it waits for a check", row["due"] and call("GET", W + "/office", token=clean)[1]["track"]["inventory"] == [2, 1], row)
    call("POST", W + "/stock", {"name": "Coffee Capsules", "unit": "pieces", "qty": 50, "low": 45, "kept_at": "Store"}, A, 201)
    s, c = call("POST", I + "/check", {"filled": True, "lines": [line("Dinner plates", 3), line("Coffee capsules", 2), line("TV remote", 0), line("Lamp", 2, broken=1)]}, clean)
    by = {x["name"]: x for x in c["lines"]}
    ok("only what changed since arrival goes on the bill", s == 201 and c["bill"] == "$30" and by["Dinner plates"]["new"] == 2 and by["Lamp"]["new"] == 0 and by["Coffee capsules"]["state"] == "filled", c)
    ok("the refill came from the stores", next(x for x in call("GET", W + "/stock", token=A)[1] if x["name"] == "Coffee Capsules")["qty"] == 42)
    ok("it is on the stay's record too", any("For the bill: $30" in e["text"] for e in call("GET", W + f"/stays/{gs['id']}", token=desk)[1]["events"]))
    ok("checked, no longer waiting", not next(x for x in call("GET", W + "/inventory", token=clean)[1] if x["name"] == "Loft A")["due"])
    s, c = call("POST", I + "/check", {"why": "count", "lines": [line("TV remote", 1)]}, clean)
    ok("what nobody looked at is not called fine", [x["state"] for x in c["lines"]].count("skip") == 3 and c["looked"] == 1 and c["bad"] == 0, c)
    ok("the closed page shows no list", call("GET", L + "/items")[0] == 404)
    ok("a cleaner scans the plaque for the list", call("GET", W + "/door-code/" + home[0]["code"], token=clean)[1]["id"] == home[0]["id"])
    ok("rivals see nothing", call("GET", I + "/items", token=B)[0] == 404)

    # ---------- something ran out ----------
    tell = lambda **k: call("POST", G + "/reports", {"what": "water", **k})
    s, r1 = tell(level="low", place="Floor 3", name="Ivy")
    ok("water is running low: two taps", s == 201 and r1["type"] == "report" and r1["title"] == "Water is running low" and r1["status"] == "sent", r1)
    ok("nobody else sees it until the team says so", call("GET", G)[1]["outages"] == [])
    many = []
    th = [threading.Thread(target=lambda i=i: many.append(tell(level="out", place=f"Room {i}")[1])) for i in range(8)]
    [x.start() for x in th]; [x.join() for x in th]
    os_ = call("GET", W + "/outages", token=guard)[1]
    ok("nine people, one problem, and it got worse", len(os_) == 1 and os_[0]["people"] == 9 and os_[0]["title"] == "Water is out", os_)
    O = W + f"/outages/{os_[0]['id']}"
    jobs = call("GET", W + "/jobs", token=A)[1]
    jobs = jobs if isinstance(jobs, list) else jobs.get("jobs", [])
    wj = [x for x in jobs if x["title"] == "Water is out"]
    ok("one job for it, high priority", len(wj) == 1 and wj[0]["priority"] == "high", wj)
    ok("a cleaner can't speak for the building", call("POST", O + "/tell", {"note": "x"}, clean)[0] == 403)
    s, o = call("POST", O + "/tell", {"note": "The pump is being repaired", "until_at": at(3)}, desk)
    pub = call("GET", G)[1]["outages"]
    ok("everybody reads what the team says", s == 200 and pub[0]["note"] == "The pump is being repaired" and "people" not in pub[0] and "name" not in str(pub[0]), pub)
    ok("those who told us too", call("POST", G + "/mine", {"codes": [r1["code"]]})[1]["items"][0]["status"] == "known")
    call("PUT", W + f"/jobs/{wj[0]['id']}", {"status": "done", "note": "New pump"}, A, 200)
    m1 = call("POST", G + "/mine", {"codes": [r1["code"]]})[1]["items"][0]
    ok("the job is done: it is fixed for everybody", m1["status"] == "fixed" and call("GET", G)[1]["outages"] == [] and call("GET", W + "/outages", token=desk)[1] == [], m1)
    s, r2 = call("POST", G + f"/reports/{r1['code']}/again")
    ok("still not working for them", s == 201 and call("GET", W + "/outages", token=desk)[1][0]["people"] == 1 and call("POST", G + f"/reports/{r2['code']}/again")[0] == 409)
    call("POST", W + f"/outages/{call('GET', W + '/outages', token=desk)[1][0]['id']}/fixed", token=desk, code=200)
    tell(what="lift", level="low")
    s, g1 = tell(what="lift", level="bad", text="Two people")
    os_ = call("GET", W + "/outages", token=desk)[1]
    ok("someone stuck in the lift is its own, urgent, problem", len(os_) == 2 and g1["danger"] and any(j["priority"] == "urgent" and "stuck" in j["title"] for j in (lambda x: x if isinstance(x, list) else x.get("jobs", []))(call("GET", W + "/jobs", token=A)[1])), os_)
    s, lj = tell(what="paper", place="Toilets, level 1")
    ok("soap is missing in one spot: an ordinary job for the cleaners", s == 201 and lj["type"] == "job" and lj["title"] == "No toilet paper or soap: Toilets, level 1", lj)
    ok("nonsense is refused", tell(what="beer")[0] == 422 and tell(what="internet", level="bad")[0] == 422)
    s, pl = call("POST", W + "/outages", {"what": "water", "from_at": at(20), "until_at": at(22), "note": "New pipes"}, A)
    ok("a planned cut is known before", s == 201 and pl["planned"] and any(x["planned"] for x in call("GET", G)[1]["outages"]) and call("POST", W + "/outages", {"what": "water", "from_at": at(20)}, A)[0] == 422, pl)
    s, r3 = tell(level="out")
    ok("and a real one today is not mixed up with it", s == 201 and len([x for x in call("GET", W + "/outages", token=desk)[1] if x["what"] == "water"]) == 2)
    ok("the numbers on the front page", call("GET", W + "/office", token=A)[1]["track"]["outages"][0] == 4)

    # ---------- take and return ----------
    ok("keys in one go", call("POST", W + "/assets/many", {"names": ["Key: store room", "Key: roof", "Radio 1"], "kind": "Key", "kept_at": "Key cabinet"}, A)[1]["added"] == 3)
    key = next(a for a in call("GET", W + "/assets", token=guard)[1] if a["name"] == "Key: roof")
    K = W + f"/assets/{key['id']}"
    s, l = call("POST", K + "/out", {"due_at": at(2)}, guard)
    ok("I take it myself", s == 201 and l["to"] == "Gus" and not l["late"], l)
    ok("only one person has it", call("POST", K + "/out", {"to_name": "Bob"}, desk)[0] == 409 and call("GET", K, token=desk)[1]["loan"]["to"] == "Gus")
    ok("who has what", [x["asset"] for x in call("GET", W + "/loans", token=desk)[1]] == ["Key: roof"])
    ok("a past time is refused", call("POST", W + f"/assets/{key['id'] - 1}/out", {"due_at": at(-1)}, desk)[0] == 422)
    s, l = call("POST", K + "/back", {"place_text": "Key cabinet", "note": "Bent", "broken": True}, desk)
    a = call("GET", K, token=desk)[1]
    ok("it comes back, broken, and a job is made", s == 200 and a["loan"] is None and a["status"] == "broken" and "job" in a["events"][0]["text"], a)
    ok("not back twice", call("POST", K + "/back", {}, desk)[0] == 409)
    ok("scan to say where it is", call("POST", K + "/here", {"place_text": "Lobby"}, clean)[0] == 204 and call("GET", K, token=desk)[1]["place"] == "Lobby" and call("POST", K + "/here", {}, clean)[0] == 422)
    lift = call("POST", W + "/assets", {"name": "Lift"}, A, 201)[1]
    ok("a lift isn't lent out", call("POST", W + f"/assets/{lift['id']}/out", {}, guard)[0] == 409)
    got = []
    t = [threading.Thread(target=lambda: got.append(call("POST", W + f"/assets/{key['id'] + 1}/out", {"to_name": "X"}, desk)[0])) for _ in range(6)]
    [x.start() for x in t]; [x.join() for x in t]
    ok("six hands, one radio", got.count(201) == 1, got)

    # ---------- rounds ----------
    now = dt.datetime.now(dt.timezone.utc)
    times = [(now - dt.timedelta(minutes=5)).strftime("%H:%M")] + ([(now - dt.timedelta(hours=3)).strftime("%H:%M")] if now.hour >= 3 else [])
    ok("only managers make rounds", call("POST", W + "/rounds", {"name": "Night", "points": ["A"]}, guard)[0] == 403)
    rid = call("POST", W + "/rounds", {"name": "Night round", "team": "Security", "points": ["Back gate", "Roof door", "Car park"], "times": times, "minutes": 60}, A, 201)[1]["id"]
    r = call("GET", W + "/rounds", token=A)[1][0]
    mine = call("GET", W + "/rounds", token=guard)[1][0]
    ok("the guard sees the points, not their codes", len(mine["points"]) == 3 and all("code" not in p for p in mine["points"]) and all(p["code"] for p in r["points"]))
    ok("the cleaners don't see it", call("GET", W + "/rounds", token=clean)[1] == [])
    P = [W + "/points/" + p["code"] for p in r["points"]]
    s, m1 = call("POST", P[0], {}, guard)
    ok("first point", s == 200 and m1["done"] == 1 and m1["of"] == 3 and m1["left"] == ["Roof door", "Car park"], m1)
    ok("twice counts once", call("POST", P[0], {}, guard)[1]["again"] and call("GET", W + "/rounds", token=guard)[1][0]["today"][-1]["state"] == "walking")
    m2 = call("POST", P[1], {"problem": True, "note": "Lock is broken"}, guard)[1]
    m3 = call("POST", P[2], {}, guard)[1]
    ok("a fault becomes a job, and the round is done", m2["job"] and m3["finished"], (m2, m3))
    st2 = call("GET", W + "/rounds", token=A)[1][0]["today"]
    ok("on time is done, and one before it existed is not missed", len(st2) == 1 and st2[0]["state"] == "done", st2)
    w = call("GET", W + f"/rounds/{rid}/walks", token=A)[1]
    ok("proof, point by point", len(w["walks"]) == 1 and [x["point"] for x in w["walks"][0]["marks"]] == ["Back gate", "Roof door", "Car park"] and w["walks"][0]["who"] == "Gus", w)
    call("PUT", W + f"/rounds/{rid}", {"name": "Night round", "team": "Security", "points": ["Roof door", "Back gate", "Boiler room"], "times": times}, A, 204)
    r2 = {p["name"]: p["code"] for p in call("GET", W + "/rounds", token=A)[1][0]["points"]}
    ok("printed codes stay good after a change", r2["Back gate"] == r["points"][0]["code"] and "Car park" not in r2 and call("POST", P[2], {}, guard)[0] == 404)

    # ---------- at a glance, downloads ----------
    g = call("GET", W + "/office", token=A)[1]["track"]
    ok("at a glance", g["out"] == 1 and g["doors"] >= 4 and g["here"] >= 2 and g["rounds"] == [1, 1, 0], g)
    for what in ("loans", "rounds", "parcels", "stays", "inventory", "outages"):
        s, x = call("GET", W + f"/office-export/{what}", token=A)
        ok(f"download: {what}", s == 200 and len(str(x).splitlines()) >= 2, x)
    ok("no door codes in the download", "4821" not in str(call("GET", W + "/office-export/stays", token=A)[1]))
    log = str(call("GET", W + "/audit", token=A)[1])
    ok("the record of changes has no secrets", "Added a stay" in log and "4821" not in log and "sea-2027" not in log and st["code"] not in log, log[:300])
    ok("a rival reaches none of it", call("GET", W + "/stays", token=B)[0] == 404 and call("POST", P[0], {}, B)[0] == 404)
    ok("a plaque can go, with its history", call("DELETE", W + f"/doors/{door['id']}", token=A)[0] == 204 and call("GET", W + f"/stays/{st['id']}", token=A)[0] == 404)
    ok("the whole building can be deleted", call("DELETE", f"/facilities/{fid}", token=A)[0] == 204)
    print(f"{passes} passed, {failures} failed")
    sys.exit(bool(failures))


main()
