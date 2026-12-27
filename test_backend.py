"""
Real, executable proof that the backend works — not a description of what
it should do, an actual client hitting the actual running server.
"""
import http.server
import json
import os
import sys
import threading
import time

import requests

BASE = os.environ.get("BASE", "http://localhost:8000")
passes = 0
failures = 0


def ok(label, cond, extra=""):
    global passes, failures
    if cond:
        passes += 1
        print(f"PASS {label}")
    else:
        failures += 1
        print(f"FAIL {label} {extra}")


def main():
    # ---------- HEALTH ----------
    r = requests.get(f"{BASE}/health")
    ok("health check returns 200", r.status_code == 200)
    expected = "postgres" if os.environ.get("DATABASE_URL", "").startswith("postgres") else "sqlite"
    ok(f"health check reports {expected} storage", expected in r.json()["storage"], r.text)

    # ---------- SIGNUP: two separate organizations ----------
    r_a = requests.post(f"{BASE}/auth/signup", json={
        "organization_name": "Grand Plaza Hotel",
        "email": "owner@grandplaza.example",
        "password": "supersecret123",
    })
    ok("org A signup returns 201", r_a.status_code == 201, r_a.text)
    data_a = r_a.json()
    token_a = data_a["access_token"]
    org_a_id = data_a["organization_id"]
    ok("org A token is a real non-empty JWT string", isinstance(token_a, str) and len(token_a) > 20)

    r_b = requests.post(f"{BASE}/auth/signup", json={
        "organization_name": "Ocean View Resort",
        "email": "owner@oceanview.example",
        "password": "anothersecret456",
    })
    ok("org B signup returns 201", r_b.status_code == 201, r_b.text)
    data_b = r_b.json()
    token_b = data_b["access_token"]
    org_b_id = data_b["organization_id"]
    ok("org A and org B got different organization IDs", org_a_id != org_b_id)

    # ---------- SIGNUP: duplicate email rejected ----------
    r_dup = requests.post(f"{BASE}/auth/signup", json={
        "organization_name": "Fake Duplicate",
        "email": "owner@grandplaza.example",
        "password": "whatever12345",
    })
    ok("duplicate email signup rejected with 400", r_dup.status_code == 400)

    # ---------- LOGIN ----------
    r_login = requests.post(f"{BASE}/auth/login", data={
        "username": "owner@grandplaza.example", "password": "supersecret123",
    })
    ok("login with correct password succeeds", r_login.status_code == 200)
    ok("login returns a usable token", "access_token" in r_login.json())

    r_bad_login = requests.post(f"{BASE}/auth/login", data={
        "username": "owner@grandplaza.example", "password": "wrongpassword",
    })
    ok("login with wrong password rejected with 401", r_bad_login.status_code == 401)

    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # ---------- UNAUTHENTICATED ACCESS REJECTED ----------
    r_noauth = requests.post(f"{BASE}/facilities", json={
        "slug": "should-fail", "name": "No Auth Facility",
    })
    ok("creating a facility with no token is rejected", r_noauth.status_code == 401)

    # ---------- CREATE FACILITY FOR ORG A ----------
    r_fac_a = requests.post(f"{BASE}/facilities", headers=headers_a, json={
        "slug": "grand-plaza-downtown",
        "name": "Grand Plaza Hotel — Downtown",
        "subtitle": "Full-Service Hotel",
        "receptionist": "Ava",
        "address": "1 Plaza Way",
        "hours": "Open 24 hours",
        "city": "Chicago", "country": "USA", "category": "Corporate",
    })
    ok("org A can create its own facility", r_fac_a.status_code == 201, r_fac_a.text)
    facility_a_id = r_fac_a.json()["id"]

    # ---------- CREATE FACILITY FOR ORG B ----------
    r_fac_b = requests.post(f"{BASE}/facilities", headers=headers_b, json={
        "slug": "ocean-view-main",
        "name": "Ocean View Resort — Main",
        "subtitle": "Beachfront Resort",
        "receptionist": "Nora",
        "address": "22 Shoreline Dr",
        "hours": "Open 24 hours",
        "city": "Miami", "country": "USA", "category": "Corporate",
    })
    ok("org B can create its own facility", r_fac_b.status_code == 201, r_fac_b.text)
    facility_b_id = r_fac_b.json()["id"]
    ok("org A and org B facilities got different IDs", facility_a_id != facility_b_id)

    # ---------- DUPLICATE SLUG REJECTED ----------
    r_dup_slug = requests.post(f"{BASE}/facilities", headers=headers_b, json={
        "slug": "grand-plaza-downtown", "name": "Trying to steal a slug",
    })
    ok("duplicate slug rejected even across different orgs", r_dup_slug.status_code == 400)

    # ---------- THE CRITICAL TEST: MULTI-TENANT ISOLATION ----------
    r_cross_read = requests.put(
        f"{BASE}/facilities/{facility_a_id}", headers=headers_b,
        json={"name": "HACKED BY ORG B"},
    )
    ok(
        "org B CANNOT edit org A's facility (blocked, not just hidden)",
        r_cross_read.status_code == 404,
        f"got {r_cross_read.status_code}: {r_cross_read.text}",
    )

    r_verify_unchanged = requests.get(f"{BASE}/facilities/{facility_a_id}")
    ok(
        "org A's facility name genuinely unchanged after org B's attempted edit",
        r_verify_unchanged.json()["name"] == "Grand Plaza Hotel — Downtown",
    )

    r_cross_delete = requests.delete(f"{BASE}/facilities/{facility_a_id}", headers=headers_b)
    ok("org B CANNOT delete org A's facility", r_cross_delete.status_code == 404)

    r_still_exists = requests.get(f"{BASE}/facilities/{facility_a_id}")
    ok("org A's facility still exists after org B's attempted delete", r_still_exists.status_code == 200)

    r_list_a = requests.get(f"{BASE}/facilities", headers=headers_a)
    r_list_b = requests.get(f"{BASE}/facilities", headers=headers_b)
    ok("org A's facility list contains only its own facility", [f["id"] for f in r_list_a.json()] == [facility_a_id])
    ok("org B's facility list contains only its own facility", [f["id"] for f in r_list_b.json()] == [facility_b_id])

    # ---------- PUBLIC GUEST READ (no auth needed — this is what a QR scan hits) ----------
    r_public = requests.get(f"{BASE}/facilities/by-slug/grand-plaza-downtown")
    ok("guest can look up a facility by slug with NO auth token", r_public.status_code == 200)
    ok("public lookup returns the right facility", r_public.json()["name"] == "Grand Plaza Hotel — Downtown")

    # ---------- DIRECTORY ITEMS ----------
    r_item = requests.post(f"{BASE}/facilities/{facility_a_id}/directory", headers=headers_a, json={
        "name": "Front Desk", "category": "people", "floor": "1", "icon": "user", "status": "open",
    })
    ok("org A can add a directory item to its own facility", r_item.status_code == 201, r_item.text)
    item_id = r_item.json()["id"]

    r_item_cross = requests.post(f"{BASE}/facilities/{facility_a_id}/directory", headers=headers_b, json={
        "name": "Sneaky Item", "category": "places",
    })
    ok("org B cannot add a directory item to org A's facility", r_item_cross.status_code == 404)

    r_item_public = requests.get(f"{BASE}/facilities/{facility_a_id}/directory")
    ok("guest can read the directory with no auth", r_item_public.status_code == 200)
    ok("directory contains the item that was added", any(i["name"] == "Front Desk" for i in r_item_public.json()))

    r_item_update = requests.put(
        f"{BASE}/facilities/{facility_a_id}/directory/{item_id}", headers=headers_a,
        json={"status": "busy"},
    )
    ok("org A can update its own directory item", r_item_update.status_code == 200 and r_item_update.json()["status"] == "busy")

    # ---------- STAFF (with handles list round-tripping through JSON) ----------
    r_staff = requests.post(f"{BASE}/facilities/{facility_a_id}/staff", headers=headers_a, json={
        "name": "Priya Shah", "role": "Concierge", "department": "Guest Services",
        "handles": ["reservations", "local recommendations", "lost items"],
        "today_status": "in",
    })
    ok("org A can add a staff member", r_staff.status_code == 201, r_staff.text)
    ok("staff handles list round-trips correctly through the JSON column", r_staff.json()["handles"] == ["reservations", "local recommendations", "lost items"])
    staff_id = r_staff.json()["id"]

    r_staff_cross_delete = requests.delete(f"{BASE}/facilities/{facility_a_id}/staff/{staff_id}", headers=headers_b)
    ok("org B cannot delete org A's staff member", r_staff_cross_delete.status_code == 404)

    r_staff_still = requests.get(f"{BASE}/facilities/{facility_a_id}/staff")
    ok("staff member still exists after org B's blocked delete attempt", any(s["id"] == staff_id for s in r_staff_still.json()))

    # ---------- DESK LINKS (Postgres enforces these; SQLite did not) ----------
    r_desk = requests.post(f"{BASE}/facilities/{facility_a_id}/directory", headers=headers_a, json={"name": "Desk"})
    desk_id = r_desk.json()["id"]
    r_link = requests.put(f"{BASE}/facilities/{facility_a_id}/staff/{staff_id}", headers=headers_a,
                          json={"dest_directory_item_id": desk_id})
    ok("staff can be linked to a desk", r_link.status_code == 200, r_link.text)
    r_bad = requests.put(f"{BASE}/facilities/{facility_a_id}/staff/{staff_id}", headers=headers_a,
                         json={"dest_directory_item_id": 999999})
    ok("linking to a desk that doesn't exist is a clean 400", r_bad.status_code == 400, str(r_bad.status_code))
    r_del = requests.delete(f"{BASE}/facilities/{facility_a_id}/directory/{desk_id}", headers=headers_a)
    ok("a desk with staff linked to it can be deleted", r_del.status_code == 204, str(r_del.status_code))
    r_after = requests.get(f"{BASE}/facilities/{facility_a_id}/staff").json()
    ok("the staff member stays, with the link cleared",
       [s["dest_directory_item_id"] for s in r_after if s["id"] == staff_id] == [None])

    # ---------- CAUTIONS: staff posts, guest sees it live ----------
    r_caution = requests.post(f"{BASE}/facilities/{facility_a_id}/cautions", headers=headers_a, json={
        "title": "Pool closed for maintenance", "area": "Pool Deck",
        "description": "Reopening tomorrow at 9 AM.",
    })
    ok("org A can post a live notice", r_caution.status_code == 201)

    r_caution_public = requests.get(f"{BASE}/facilities/{facility_a_id}/cautions")
    ok(
        "guest sees the notice immediately, no auth needed, no separate publish step",
        any(c["title"] == "Pool closed for maintenance" for c in r_caution_public.json()),
    )

    for kind, body in (("happenings", {"title": "x"}), ("guides", {"title": "x"}), ("directory", {"name": "x"}), ("cautions", {"title": "x"})):
        requests.post(f"{BASE}/facilities/{facility_b_id}/{kind}", headers=headers_b, json=body)
    did = requests.get(f"{BASE}/facilities/{facility_b_id}/directory").json()[0]["id"]
    requests.post(f"{BASE}/facilities/{facility_b_id}/staff", headers=headers_b, json={"name": "x", "dest_directory_item_id": did})

    # ---------- CLEANUP OWNER CAN DELETE THEIR OWN FACILITY ----------
    r_own_delete = requests.delete(f"{BASE}/facilities/{facility_b_id}", headers=headers_b)
    ok("org B CAN delete its own facility", r_own_delete.status_code == 204)
    r_confirm_gone = requests.get(f"{BASE}/facilities/{facility_b_id}")
    ok("org B's facility is genuinely gone after deletion", r_confirm_gone.status_code == 404)

    # ---------- MALL: fields, bulk import ----------
    F = f"{BASE}/facilities/{facility_a_id}"
    r = requests.put(F, headers=headers_a, json={"template_type": "mall", "phone": "+1 555 0100"})
    ok("facility type and phone save", r.status_code == 200 and r.json()["template_type"] == "mall" and r.json()["phone"] == "+1 555 0100", r.text)
    r = requests.put(F, headers=headers_a, json={"template_type": "spaceship"})
    ok("an unknown facility type is refused", r.status_code == 422)
    shops = [{"name": f"Shop {i}", "floor": str(i % 3 + 1), "room": f"U{i}", "shop_type": "Fashion"} for i in range(300)]
    shops[0].update(hours="10-9", phone="555", directions="Walk in\nTurn left at the fountain")
    r = requests.post(F + "/directory/bulk", headers=headers_a, json={"items": shops})
    ok("300 shops import in one go", r.status_code == 201 and r.json() == {"added": 300, "skipped": 0}, r.text)
    r = requests.post(F + "/directory/bulk", headers=headers_a, json={"items": shops + [{"name": "New one"}]})
    ok("importing the same list again adds only what's new", r.json() == {"added": 1, "skipped": 300}, r.text)
    got = [d for d in requests.get(F + "/directory").json() if d["name"] == "Shop 0"][0]
    ok("shop fields come back", (got["shop_type"], got["room"], got["hours"], got["phone"]) == ("Fashion", "U0", "10-9", "555") and "fountain" in got["directions"], str(got))
    r = requests.post(F + "/directory/bulk", headers=headers_b, json={"items": shops})
    ok("another organization can't import into it", r.status_code == 404)
    r = requests.post(F + "/directory/bulk", headers=headers_a, json={"items": [{"name": "Good"}, {"name": "x" * 500}]})
    ok("one bad row refuses the whole import", r.status_code == 422 and not any(d["name"] == "Good" for d in requests.get(F + "/directory").json()))
    r = requests.post(F + "/staff", headers=headers_a, json={"name": "A", "phone": "9" * 200})
    ok("over-long text is a clean error, not a crash", r.status_code == 422, str(r.status_code))

    # ---------- UPDATES AND GUIDES ----------
    for kind, body in (("happenings", {"type": "event", "title": "Sale", "date": "Friday"}), ("guides", {"title": "Returns", "description": "Ask the shop"})):
        r = requests.post(f"{F}/{kind}", headers=headers_a, json=body)
        ok(f"{kind}: owner can post", r.status_code == 201, r.text)
        eid = r.json()["id"]
        ok(f"{kind}: guests can read", [e["title"] for e in requests.get(f"{F}/{kind}").json()] == [body["title"]])
        ok(f"{kind}: others can't post or delete", requests.post(f"{F}/{kind}", headers=headers_b, json=body).status_code == 404
           and requests.delete(f"{F}/{kind}/{eid}", headers=headers_b).status_code == 404)
        ok(f"{kind}: owner can delete", requests.delete(f"{F}/{kind}/{eid}", headers=headers_a).status_code == 204
           and requests.get(f"{F}/{kind}").json() == [])
        requests.post(f"{F}/{kind}", headers=headers_a, json=body)

    # ---------- PASSWORD RESET FLOW ----------
    # ---------- MAP ----------
    r = requests.post(f"{BASE}/auth/signup", json={"organization_name": "Maps", "email": "maps@example.com", "password": "password123"})
    mh = {"Authorization": "Bearer " + r.json()["access_token"]}
    fid = requests.post(f"{BASE}/facilities", headers=mh, json={"slug": "map-arena", "name": "Map Arena", "template_type": "venue"}).json()["id"]
    fid2 = requests.post(f"{BASE}/facilities", headers=mh, json={"slug": "map-two", "name": "Two"}).json()["id"]
    box = requests.post(f"{BASE}/facilities/{fid}/directory", headers=mh, json={"name": "Box 1", "floor": "wrong"}).json()["id"]
    url = f"{BASE}/facilities/{fid}/map"
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8
    ok("no map yet", requests.get(url).json() == {"version": 0, "data": None})
    r = requests.post(url + "/images", headers=mh, data=png)
    img = r.json().get("id")
    g = requests.get(f"{url}/images/{img}")
    ok("a plan is stored byte for byte", r.status_code == 201 and g.content == png and g.headers["content-type"] == "image/png" and "immutable" in g.headers["cache-control"], r.text)
    ok("a plan needs a sign-in", requests.post(url + "/images", data=png).status_code == 401)
    ok("an SVG or web page is not a plan", all(requests.post(url + "/images", headers=mh, data=d).status_code == 400 for d in (b"<svg onload=alert(1)>", b"<html>", b"")))
    ok("a huge plan is refused", requests.post(url + "/images", headers=mh, data=png + b"0" * (5 << 20)).status_code == 413)
    ok("a plan can't be read through another facility", requests.get(f"{BASE}/facilities/{fid2}/map/images/{img}").status_code == 404)
    level = {"id": "l1", "name": "Club Level", "image": img, "w": 1000, "h": 700}
    data = {"levels": [level], "points": [{"id": "a", "l": "l1", "x": 0, "y": 0, "kind": "entrance", "name": "Gate A"}, {"id": "b", "l": "l1", "x": 9, "y": 9}, {"id": "c", "l": "gone", "x": 1, "y": 1}],
            "links": [["a", "b"], ["a", "c"], ["a", "a"]], "pins": {str(box): {"l": "l1", "x": 5, "y": 5}, "999999": {"l": "l1", "x": 1, "y": 1}}}
    save = lambda version, d, headers=mh, u=url: requests.put(u, headers=headers, json={"version": version, "data": d})
    r = save(0, data); m = r.json()
    ok("the map is saved and loose ends dropped", r.status_code == 200 and m["version"] == 1 and m["data"]["links"] == [["a", "b"]] and len(m["data"]["points"]) == 2 and list(m["data"]["pins"]) == [str(box)], r.text)
    ok("anyone can read it", requests.get(url).json() == m)
    ok("a pin sets the entry's floor", requests.get(f"{BASE}/facilities/{fid}/directory").json()[0]["floor"] == "Club Level")
    ok("an out-of-date save is refused", save(0, data).status_code == 409 and save(1, data).status_code == 200)
    ok("saving needs the owner", save(2, data, headers={}).status_code == 401)
    ok("another facility's plan can't be used", save(0, {"levels": [level]}, u=f"{BASE}/facilities/{fid2}/map").json()["data"]["levels"][0]["image"] is None)
    ok("bad positions are refused", requests.put(url, headers={**mh, "content-type": "application/json"}, data='{"version":2,"data":{"levels":[{"id":"l1","name":"A","w":1000,"h":700}],"points":[{"id":"a","l":"l1","x":1e9,"y":0}]}}').status_code == 422)
    ok("an unused plan is cleaned up", save(2, {**data, "levels": [{**level, "image": None}]}).status_code == 200 and requests.get(f"{url}/images/{img}").status_code == 404)
    requests.post(url + "/images", headers=mh, data=png)
    ok("a mapped facility can be deleted", requests.delete(f"{BASE}/facilities/{fid}", headers=mh).status_code == 204 and requests.get(url).json()["version"] == 0)

    # ---------- GOODS ----------
    r = requests.post(f"{BASE}/auth/signup", json={"organization_name": "Goods", "email": "goods@example.com", "password": "password123"})
    gh = {"Authorization": "Bearer " + r.json()["access_token"]}
    fid = requests.post(f"{BASE}/facilities", headers=gh, json={"slug": "goods-mall", "name": "Goods Mall", "template_type": "mall", "language": "fr"}).json()["id"]
    shop = requests.post(f"{BASE}/facilities/{fid}/directory", headers=gh, json={"name": "Shoe Shop", "floor": "1"}).json()["id"]
    url = f"{BASE}/facilities/{fid}/products"
    goods = lambda *items, headers=gh: requests.post(url + "/bulk", headers=headers, json={"items": list(items)})
    boots = {"directory_item_id": shop, "name": "Boots", "price": "N45,000", "shelf": "Aisle 2"}
    r = goods(boots, {"directory_item_id": shop, "name": "Laces"})
    ok("goods are added", r.status_code == 200 and r.json() == {"added": 2, "updated": 0}, r.text)
    r = goods({**boots, "name": "BOOTS", "price": "N40,000", "in_stock": False})
    listed = requests.get(url).json()
    ok("sending goods again updates them", r.json() == {"added": 0, "updated": 1} and [(p["price"], p["in_stock"]) for p in listed] == [("N40,000", False), ("", True)], str(listed))
    ok("adding goods needs a sign-in", goods(boots, headers={}).status_code == 401)
    r2 = requests.post(f"{BASE}/facilities", headers=gh, json={"slug": "goods-two", "name": "Two"}).json()["id"]
    r = requests.post(f"{BASE}/facilities/{r2}/products/bulk", headers=gh, json={"items": [boots]})
    ok("goods can't point at another facility's shop", r.status_code == 400, r.text)
    r = requests.put(f"{url}/{listed[0]['id']}", headers=gh, json={"in_stock": True})
    ok("one item can be changed alone", r.json()["in_stock"] is True and r.json()["price"] == "N40,000", r.text)
    ok("too many goods are refused whole", all(goods(*[{"directory_item_id": shop, "name": f"G{n}-{i}"} for i in range(2000)]).status_code == code for n, code in [(n, 200) for n in range(9)] + [(9, 400)]) and len(requests.get(url).json()) == 18002)
    ok("an item can be removed", requests.delete(f"{url}/{listed[1]['id']}", headers=gh).status_code == 204)
    ok("removing a shop removes its goods", requests.delete(f"{BASE}/facilities/{fid}/directory/{shop}", headers=gh).status_code == 204 and requests.get(url).json() == [])
    shop = requests.post(f"{BASE}/facilities/{fid}/directory", headers=gh, json={"name": "Shoe Shop", "floor": "1"}).json()["id"]
    goods({**boots, "directory_item_id": shop})
    ok("a facility with goods can be deleted", requests.delete(f"{BASE}/facilities/{fid}", headers=gh).status_code == 204)

    if not os.environ.get("RESEND_API_KEY"):
        r = requests.post(f"{BASE}/auth/forgot-password", json={"email": "owner@grandplaza.example"})
        ok("with email off, forgot-password says so instead of pretending", r.status_code == 503, r.text)
    else:
        inbox = []

        class FakeResend(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                inbox.append((dict(self.headers), body))
                self.send_response(200); self.end_headers(); self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        server = http.server.HTTPServer(("127.0.0.1", int(os.environ["RESEND_API_URL"].split(":")[2].split("/")[0])), FakeResend)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        known = requests.post(f"{BASE}/auth/forgot-password", json={"email": "OWNER@grandplaza.example"})
        unknown = requests.post(f"{BASE}/auth/forgot-password", json={"email": "nobody@nowhere.example"})
        ok("same answer for a real and an unknown email", known.status_code == unknown.status_code == 200 and known.json() == unknown.json(), known.text)
        time.sleep(1)
        ok("exactly one email goes out, to the real account", [m["to"] for _, m in inbox] == [["owner@grandplaza.example"]], str(inbox))
        head, mail = inbox[0]
        ok("it carries a key and a user agent", head["Authorization"].startswith("Bearer ") and head["User-Agent"].startswith("find-me"))
        reset_token = mail["text"].split("#reset=")[1].split()[0]
        from sqlalchemy import text
        from app.database import engine
        with engine.connect() as conn:
            stored = conn.execute(text("SELECT reset_token FROM users WHERE email = 'owner@grandplaza.example'")).scalar()
        ok("the database never holds a usable link", stored and stored != reset_token)
        reset = lambda t, p: requests.post(f"{BASE}/auth/reset-password", json={"token": t, "new_password": p}).status_code
        login = lambda p: requests.post(f"{BASE}/auth/login", data={"username": "owner@grandplaza.example", "password": p}).status_code
        ok("a made-up token is refused", reset("nope", "irrelevant123") == 400)
        ok("the emailed token works", reset(reset_token, "brandNewPassword789") == 200)
        ok("old password stops working, new one works", login("supersecret123") == 401 and login("brandNewPassword789") == 200)
        ok("the token works only once", reset(reset_token, "tryingAgain999") == 400)

    # ---------- RATE LIMITING ----------
    # Login is limited to 10/minute per IP. Fire 12 rapid requests and
    # confirm the rate limiter actually kicks in before all 12 succeed.
    login_statuses = []
    for _ in range(12):
        r = requests.post(f"{BASE}/auth/login", data={"username": "nobody@nowhere.example", "password": "wrong"})
        login_statuses.append(r.status_code)
    ok(
        "rate limiter actually blocks excess login attempts (429 appears before request 12)",
        429 in login_statuses,
        f"statuses seen: {login_statuses}",
    )

    print(f"\n=== {passes} passed, {failures} failed ===")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
