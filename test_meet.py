"""The "where I am" codes, checked against a running server. The server only ever sees scrambled text, so any text will do."""
import os
import sys
import threading
import time

import requests

BASE = os.environ.get("BASE", "http://127.0.0.1:8000")
passes = failures = 0
HEAD, BLOB = "x" * 40, "scrambled-place"


def ok(label, cond, extra=""):
    global passes, failures
    passes, failures = passes + bool(cond), failures + (not cond)
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  :: {str(extra)[:400]}"))


def call(method, path, body=None, key=None):
    r = requests.request(method, BASE + path, json=body, headers={"X-Key": key} if key else {}, timeout=30)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text


def make(kind, minutes=60, **more):
    s, x = call("POST", "/meet", {"kind": kind, "minutes": minutes, "head": HEAD, **more})
    assert s == 201, x
    return "/meet/" + x["id"], x["key"]


def join(c, blob="", showing=False):
    s, x = call("POST", c + "/join", {"blob": blob, "showing": showing})
    assert s == 201, x
    return x["key"], x


def main():
    # find me
    c, host = make("me")
    call("PUT", c + "/me", {"blob": BLOB, "showing": True}, host)
    s, x = call("GET", c + "/card")
    ok("a scan shows who, not where", s == 200 and x["head"] == HEAD and BLOB not in str(x), x)
    ok("nothing without joining", call("GET", c)[0] == 403 and call("GET", c, key="guess")[0] == 403)
    a, xa = join(c, "a-name")
    ok("who joins sees the maker", [p["blob"] for p in xa["people"]] == [BLOB] and xa["people"][0]["showing"], xa)
    b, xb = join(c, "b-place", True)
    ok("those who come don't see each other", [p["no"] for p in xb["people"]] == [1] and [p["no"] for p in call("GET", c, key=a)[1]["people"]] == [1])
    x = call("GET", c, key=host)[1]
    ok("the maker sees who is coming", [p["blob"] for p in x["people"]] == ["a-name", "b-place"] and [p["showing"] for p in x["people"]] == [False, True], x)
    ok("only the maker removes people", call("PUT", c + "/people/3", {"state": "out"}, a)[0] == 403)
    call("PUT", c + "/people/3", {"state": "out"}, host)
    s, x = call("GET", c, key=b)
    ok("who is removed sees nothing", s == 200 and x["state"] == "out" and x["people"] == [], x)
    ok("and cannot send", call("PUT", c + "/me", {"blob": "again", "showing": True}, b)[0] == 403)
    call("PUT", c + "/me", {"blob": "", "showing": False}, host)
    x = call("GET", c, key=a)[1]["people"][0]
    ok("stopping wipes the place at once", x["blob"] == "" and not x["showing"], x)
    ok("only the maker ends it", call("DELETE", c, key=a)[0] == 403 and call("DELETE", c, key=host)[0] == 204)
    ok("ended means gone", call("GET", c + "/card")[0] == 404 and call("GET", c, key=a)[0] == 404)

    # let in one by one
    c, host = make("me", approve=True)
    call("PUT", c + "/me", {"blob": BLOB, "showing": True}, host)
    a, x = join(c, "a-name", True)
    ok("waiting sees nothing", x["state"] == "waiting" and x["people"] == [], x)
    x = call("GET", c, key=host)[1]["people"][0]
    ok("the maker sees who asks", x["state"] == "waiting" and x["blob"] == "a-name" and not x["showing"], x)
    call("PUT", c + "/people/2", {"state": "in"}, host)
    ok("let in, then sees", call("GET", c, key=a)[1]["people"][0]["blob"] == BLOB)

    # a group: you see the others while you share
    c, host = make("group")
    call("PUT", c + "/me", {"blob": "h", "showing": True}, host)
    a, x = join(c, "a", False)
    ok("a group shows nothing to who does not share", x["people"] == [] and x["count"] == 2, x)
    b, x = join(c, "b", True)
    ok("who shares sees who is there", [p["no"] for p in x["people"]] == [1, 2], x)
    call("DELETE", c + "/me", key=b)
    ok("who leaves is gone", [p["no"] for p in call("GET", c, key=host)[1]["people"]] == [2])

    # where are you?
    c, host = make("ask")
    a, x = join(c, "a", True)
    b, y = join(c, "b", True)
    ok("asking: guests see only the maker", [p["no"] for p in y["people"]] == [1] and not y["people"][0]["showing"], y)
    ok("asking: the maker sees all", [p["blob"] for p in call("GET", c, key=host)[1]["people"]] == ["a", "b"])

    ok("asking: guests hear the maker, not each other", [p["no"] for p in call("GET", c, key=b)[1]["people"]] == [1])
    call("PUT", c + "/me/voice", {"voice": "v" * 60000}, a)
    ok("a spoken message arrives", call("GET", c + "/people/2/voice", key=host)[1] == {"voice": "v" * 60000, "no": 1} and next(p for p in call("GET", c, key=host)[1]["people"] if p["no"] == 2)["voice"] == 1)
    ok("only for who may see them", call("GET", c + "/people/2/voice", key=b)[0] == 404 and call("GET", c + "/people/2/voice")[0] == 403)
    call("PUT", c + "/people/2", {"state": "out"}, host)
    ok("who is taken off can't talk, and their message is gone", call("PUT", c + "/me/voice", {"voice": "v" * 60}, a)[0] == 403 and call("GET", c + "/people/2/voice", key=host)[0] == 404)
    call("PUT", c + "/people/2", {"state": "in"}, host)

    # a place that stays put
    s, x = call("POST", "/meet", {"kind": "spot", "minutes": 9999999, "head": "p" * 90000})
    ok("a place can carry a picture, for a year at most", s == 201 and x["left"] == 366 * 86400, (s, str(x)[:200]))
    sp, sk = f"/meet/{x['id']}", x["key"]
    a, _ = join(sp, "on my way", True); b, y = join(sp, "me too", True)
    ok("a place: the maker sees who is on the way", [p["blob"] for p in call("GET", sp, key=sk)[1]["people"]] == ["on my way", "me too"])
    ok("and they don't see each other", y["people"] == [], y)
    call("DELETE", sp + "/me", key=a)
    ok("who stops is gone, the place stays", [p["no"] for p in call("GET", sp, key=sk)[1]["people"]] == [3] and call("GET", sp + "/card")[0] == 200)
    ok("anyone with the code sees it", len(call("GET", f"/meet/{x['id']}/card")[1]["head"]) == 90000)
    call("DELETE", f"/meet/{x['id']}", key=x["key"])

    # limits
    s, x = call("POST", "/meet", {"kind": "me", "minutes": 99999, "head": HEAD})
    ok("nobody is followed for more than a day", x["left"] == 86400, x)
    ok("and more time does not change that", call("POST", f"/meet/{x['id']}/more", {"minutes": 1440}, x["key"])[1]["left"] <= 86400)
    ok("big notes only for places", call("POST", "/meet", {"kind": "me", "minutes": 60, "head": "x" * 5000})[0] == 422)
    c, host = make("group")
    got = []
    t = [threading.Thread(target=lambda: got.append(call("POST", c + "/join", {"blob": "n", "showing": True}))) for _ in range(12)]
    [i.start() for i in t]; [i.join() for i in t]
    good = [x for s, x in got if s == 201]
    ok("twelve people scan in one moment", len(good) >= 10 and len({x["no"] for x in good}) == len(good), [s for s, _ in got])
    while call("POST", c + "/join", {"blob": "n"})[0] == 201:
        pass
    ok("a code has room for 60", call("GET", c, key=host)[1]["count"] == 60)
    t0 = time.time()
    for _ in range(40):
        call("GET", c, key=host)
    ok("quick with 60 people", (time.time() - t0) / 40 < .1, (time.time() - t0) / 40)
    ok("wrong things are refused", call("POST", "/meet", {"kind": "spy", "minutes": 60, "head": HEAD})[0] == 422 and call("GET", "/meet/nothing/card")[0] == 404)
    print(f"{passes} passed, {failures} failed")
    sys.exit(bool(failures))


main()
