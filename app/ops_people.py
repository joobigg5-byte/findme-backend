"""
Who should be at work, who came, and what the day still needs from people.

Expected hours come from someone's shifts, or from the building's working
week. Nobody is counted absent for a day before they were added, before the
building's first sign-in, or while the day is still running.
"""
import datetime as dt
import math
import time

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import models, ops_core as core, ops_models as m

AWAY = {"leave": "leave", "sick": "sick", "trip": "trip"}  # kinds of request that explain a day away
CAME = ("present", "late")
FORGOT_AFTER = dt.timedelta(hours=16)


def crew(db: Session, facility_id: int, everyone: bool = False):
    q = db.query(m.Member).filter(m.Member.facility_id == facility_id, m.Member.role != "tenant")
    return (q if everyone else q.filter(m.Member.active.is_(True))).order_by(m.Member.name).all()


def heads(db: Session, facility, p: m.Member) -> list:
    """Who hears about this person: the leaders of their team, or the managers and the owner if there is none."""
    return heads_of(db, facility)(p)


def heads_of(db: Session, facility):
    """The same for many people, with two questions to the database."""
    leads, bosses = {}, core.team_keys(db, facility, roles=("manager",))
    for i, team in db.query(m.Member.id, m.Member.team).filter(m.Member.facility_id == facility.id, m.Member.active.is_(True), m.Member.role == "lead"):
        leads.setdefault(team or "", []).append(f"m{i}")

    def of(p):
        mine = f"m{p.id}"
        return [k for k in leads.get(p.team, []) if k != mine] if p.team and any(k != mine for k in leads.get(p.team, [])) else [k for k in bosses if k != mine]
    return of


class Book:
    """Everything needed to say what each day was for each person, read once."""

    def __init__(self, db: Session, facility, config: dict, first: dt.date, last: dt.date, people=None):
        self.config, self.o, self.tz = config, config["office"], core.zone(config)
        self.now, self.today, self.first, self.last = core.now(), core.today(self.tz), first, last
        self.people = people if people is not None else crew(db, facility.id)
        ids = [p.id for p in self.people]
        A = m.Attendance  # plain columns: a year of a big company is a million lines
        self.rows = {(a.member_id, a.day): a for a in db.query(A.member_id, A.day, A.in_at, A.out_at, A.since, A.worked, A.mark, A.note, A.by_name, A.how, A.metres, A.forgot).filter(m.Attendance.facility_id == facility.id, m.Attendance.member_id.in_(ids), m.Attendance.day >= first, m.Attendance.day <= last).all()}
        a, _ = core.day_bounds(first, self.tz)
        _, b = core.day_bounds(last, self.tz)
        self.shifts = {}
        for s in db.query(m.Shift).filter(m.Shift.facility_id == facility.id, m.Shift.member_id.in_(ids), m.Shift.start_at >= a, m.Shift.start_at < b).all():
            key = (s.member_id, core.to_local(s.start_at, self.tz).date())
            was = self.shifts.get(key)
            self.shifts[key] = (min(was[0], s.start_at), max(was[1], s.end_at)) if was else (s.start_at, s.end_at)
        self.away = {}
        for x in db.query(m.Ask).filter(m.Ask.facility_id == facility.id, m.Ask.member_id.in_(ids), m.Ask.kind.in_(tuple(AWAY)), m.Ask.from_day <= last, m.Ask.to_day >= first, m.Ask.status.in_(("approved", "pending"))).all():
            if x.status == "approved" or x.kind == "sick":  # sick is told, not asked
                self.away.setdefault(x.member_id, []).append(x)
        self.opened = db.query(m.Attendance.day).filter(m.Attendance.facility_id == facility.id).order_by(m.Attendance.day).limit(1).scalar()
        self.holidays = set(self.o["holidays"])
        self.grace = dt.timedelta(minutes=self.o["late_after"])
        self.week, self.added = {}, {}  # worked out once, used for everyone

    def _week(self, day: dt.date):
        if day not in self.week:
            self.week[day] = None
            if day.weekday() in self.o["days"] and day.isoformat() not in self.holidays:
                a, b = (dt.datetime.combine(day, dt.time.fromisoformat(self.o[k])) for k in ("start", "end"))
                self.week[day] = core.to_utc(a, self.tz), core.to_utc(b if b > a else b + dt.timedelta(days=1), self.tz)
        return self.week[day]

    def hours(self, p: m.Member, day: dt.date):
        """(start, end) in UTC if this person should work that day."""
        if (p.id, day) in self.shifts:
            return self.shifts[(p.id, day)]
        return self._week(day) if (p.pattern or "week") == "week" else None

    def begins(self, p: m.Member) -> dt.date:
        if p.id not in self.added:
            added = core.to_local(p.created_at, self.tz).date()
            self.added[p.id] = max(added, p.started_on or added, self.opened or self.today)
        return self.added[p.id]

    def state(self, p: m.Member, day: dt.date, row, hours) -> tuple:
        """(what the day was, minutes late, the request that explains it)"""
        start, end = hours or (None, None)
        limit = start + self.grace if start else None
        if row and row.in_at:
            if limit and row.in_at > limit:
                return "late", max(0, int((row.in_at - start).total_seconds() // 60)), None
            return "present", 0, None
        if row and row.mark:
            return row.mark, 0, None
        for x in self.away.get(p.id, ()):
            if x.from_day <= day <= x.to_day:
                return AWAY[x.kind] if hours else "off", 0, x
        if not hours or day < self.begins(p):
            return "off", 0, None
        if self.now <= limit or self.opened is None:  # nobody is absent before the register is in use
            return "due", 0, None
        return "missing" if self.now < end else "absent", 0, None

    def day(self, p: m.Member, day: dt.date, brief: bool = False) -> dict:
        """brief is only what adding up needs."""
        row, hours = self.rows.get((p.id, day)), self.hours(p, day)
        state, late, away = self.state(p, day, row, hours)
        worked = row.worked + (int((self.now - row.since).total_seconds()) if row.since else 0) if row else 0
        if brief:
            return {"day": day, "state": state, "late": late, "worked": worked, "forgot": bool(row and row.forgot)}
        start, end = hours or (None, None)
        out = {"day": day.isoformat(), "start": core.iso(start), "end": core.iso(end), "in_at": None, "out_at": None, "worked": worked, "late": late, "state": state, "note": "", "by": "", "how": "", "metres": None, "forgot": False, "here": False}
        if row:
            out.update(in_at=core.iso(row.in_at), out_at=core.iso(row.out_at), note=row.note or "", by=row.by_name or "", how=row.how or "", metres=row.metres, forgot=bool(row.forgot), here=bool(row.since))
        if away and away.kind == "trip":
            out["note"] = away.title
        return out


def tally(days: list) -> dict:
    """Adds up one person's days. "Times away" counts days in a row once: many short absences are the pattern to look at."""
    n = {k: 0 for k in ("present", "late", "absent", "excused", "leave", "sick", "trip")}
    times, running, weekdays = 0, False, [0] * 7
    for d in days:
        if d["state"] in n:
            n[d["state"]] += 1
        gone = d["state"] in ("absent", "sick")
        if gone:
            weekdays[(d["day"] if isinstance(d["day"], dt.date) else dt.date.fromisoformat(d["day"])).weekday()] += 1
        if gone and not running:
            times += 1
        if d["state"] != "off":
            running = gone
    came = n["present"] + n["late"]
    should = came + n["absent"] + n["sick"] + n["excused"]
    lost = n["absent"] + n["sick"]
    out = {**n, "came": came, "expected": should, "rate": round(100 * came / should) if should else None, "times": times, "lost": lost, "hours": round(sum(d["worked"] for d in days) / 3600, 1), "late_minutes": sum(d["late"] for d in days),
           "forgot": sum(d["forgot"] for d in days), "weekday": weekdays.index(max(weekdays)) if lost >= 3 and max(weekdays) >= 3 and max(weekdays) * 2 > lost else None}
    out["look"] = times >= 3 or n["late"] >= 5 or out["weekday"] is not None
    return out


# ---------- Signing in for work ----------

def metres(lat1, lng1, lat2, lng2) -> int:
    a, b, c, d = map(math.radians, (lat1, lng1, lat2, lng2))
    h = math.sin((c - a) / 2) ** 2 + math.cos(a) * math.cos(c) * math.sin((d - b) / 2) ** 2
    return round(12742000 * math.asin(math.sqrt(min(1, h))))


def row_for(db: Session, facility_id: int, member_id: int, day: dt.date) -> m.Attendance:
    q = db.query(m.Attendance).filter(m.Attendance.member_id == member_id, m.Attendance.day == day)
    row = q.first()
    if not row:
        try:
            with db.begin_nested():
                db.add(m.Attendance(facility_id=facility_id, member_id=member_id, day=day))
        except IntegrityError:  # their other phone was a moment faster
            pass
        row = q.first()
    return row


def open_row(db: Session, member_id: int):
    return db.query(m.Attendance).filter(m.Attendance.member_id == member_id, m.Attendance.since.isnot(None)).order_by(m.Attendance.id.desc()).first()


def clock(db: Session, facility, config: dict, p: m.Member, on: bool, how: str = "phone", away_by=None, at=None):
    """Signs someone in or out. The caller commits."""
    at, tz = at or core.now(), core.zone(config)
    row = open_row(db, p.id)
    if on and not row:
        day = core.to_local(at, tz).date()
        yesterday = day - dt.timedelta(days=1)
        hours = Book(db, facility, config, yesterday, day, [p]).hours(p, yesterday)
        if hours and hours[0] < at < hours[1]:  # back from a break on a night shift that began yesterday
            day = yesterday
        row = row_for(db, facility.id, p.id, day)
        if not row.in_at:
            row.in_at, row.how, row.metres = at, how, away_by
        row.since, row.out_at, row.mark = at, None, ""
    elif not on and row:
        row.worked += max(0, int((at - row.since).total_seconds()))
        row.since, row.out_at = None, at
    p.on_duty, p.duty_since = on, at if on else None
    forget(facility.id)
    return row


# ---------- What the day still needs: told once, on time ----------

_next = {}


def forget(facility_id: int):
    _next.pop(facility_id, None)


def _seconds(t: dt.datetime) -> float:
    return (t - dt.datetime(1970, 1, 1)).total_seconds()


def report_plan(p: m.Member, config: dict) -> str:
    return p.reports or config["office"]["report"]


def report_due(p: m.Member, config: dict, day: dt.date) -> bool:
    plan, days = report_plan(p, config), config["office"]["days"]
    return plan == "daily" or (plan == "weekly" and bool(days) and day.weekday() == max(days))


def check_people(facility_id: int):
    """Tells managers who has not signed in, and reminds people about their report. Sleeps until the next moment that matters."""
    if _next.get(facility_id, 0) > time.time():
        return
    db = core.SessionLocal()
    try:
        facility = db.query(models.Facility).filter(models.Facility.id == facility_id).first()
        row, config = core.load_config(facility, db) if facility else (None, None)
        if not row:
            _next[facility_id] = time.time() + 3600
            return
        tz, now = core.zone(config), core.now()
        day = core.today(tz)
        midnight = core.day_bounds(day, tz)[1]
        book, when, missing, reports = Book(db, facility, config, day, day), [midnight + dt.timedelta(minutes=1)], [], []
        limit = core.to_utc(dt.datetime.combine(day, dt.time.fromisoformat(config["office"]["report_by"])), tz)
        sent = {i for (i,) in db.query(m.StaffReport.member_id).filter(m.StaffReport.facility_id == facility_id, m.StaffReport.day == day, m.StaffReport.kind != "special").all()}
        for p in book.people:
            d = book.day(p, day)
            if d["state"] == "due":
                when.append(book.hours(p, day)[0] + dt.timedelta(minutes=config["office"]["late_after"], seconds=5))
            if d["state"] == "missing" and book.opened:
                a = row_for(db, facility_id, p.id, day)
                if not a.told_at:
                    a.told_at = now
                    missing.append(p)
            if d["state"] in CAME and p.id not in sent and report_due(p, config, day):
                if now < limit:
                    when.append(limit)
                else:
                    a = row_for(db, facility_id, p.id, day)
                    if not a.report_told_at:
                        a.report_told_at = now
                        reports.append(p)
        names, ids, late = [p.name for p in missing], [p.id for p in missing], [p.id for p in reports]
        tell, of = {}, heads_of(db, facility) if missing else None
        for p in missing:  # each leader hears about their own people
            for key in of(p):
                tell.setdefault(key, []).append(p.name)
        db.commit()
        _next[facility_id] = _seconds(min(when))
        if names:
            for who in {tuple(v): None for v in tell.values()}:
                core.send_alerts(facility_id, [k for k, v in tell.items() if tuple(v) == who], f"{len(who)} not signed in yet", ", ".join(who[:12]) + (f" and {len(who) - 12} more" if len(who) > 12 else ""), "attendance=1", f"miss{day}")
            core.send_alerts(facility_id, [f"m{i}" for i in ids], "Are you coming today?", "You have not signed in. Sign in, or tell your manager why.", "today=1", f"come{day}")
        if late:
            core.send_alerts(facility_id, [f"m{i}" for i in late], "Your report", "It is time to send your report.", "reports=1", f"rep{day}")
        if names or late:
            core.touch(facility_id)
    finally:
        db.close()


def daily(db: Session, facility, config: dict, tz) -> list:
    """Once a day: closes forgotten sign-ins, makes service jobs, and finds papers about to run out. -> alerts to send."""
    now, day, told = core.now(), core.today(tz), []
    for row in db.query(m.Attendance).filter(m.Attendance.facility_id == facility.id, m.Attendance.since.isnot(None), m.Attendance.since < now - FORGOT_AFTER).all():
        p = db.get(m.Member, row.member_id)
        hours = Book(db, facility, config, row.day, row.day, [p]).hours(p, row.day)
        end = hours[1] if hours and hours[1] > row.since else row.since  # no hours known: only time we can be sure of
        row.worked += int((end - row.since).total_seconds())
        row.out_at, row.since, row.forgot = end, None, True
        if p.on_duty and p.duty_since and p.duty_since < now - FORGOT_AFTER:
            p.on_duty, p.duty_since = False, None
    managers = None
    db.query(m.Audit).filter(m.Audit.facility_id == facility.id, m.Audit.at < now - dt.timedelta(days=730)).delete(synchronize_session=False)
    for a in db.query(m.Asset).filter(m.Asset.facility_id == facility.id, m.Asset.status != "gone", m.Asset.next_on.isnot(None), m.Asset.next_on <= day).all():
        if a.told_for == a.next_on:
            continue
        a.told_for = a.next_on
        team = a.team or ("Maintenance" if "Maintenance" in config["teams"] else config["teams"][0])
        place = db.get(models.DirectoryItem, a.place_id) if a.place_id else None
        j = core.make_job(db, facility, config, kind="task", title=f"Service: {a.name}"[:200], detail=f"Planned service. Tag {a.tag}" if a.tag else "Planned service.", team=team, priority="normal", source="checklist", by_name="Get-Me", place_id=a.place_id, place_text=place.name if place else a.place_text or "")
        db.add(m.AssetEvent(facility_id=facility.id, asset_id=a.id, who="Get-Me", kind="note", text=f"Service is due. Job {j.number} was made."))
        told.append((core.team_keys(db, facility, team, managers=False), core.job_alert(j, f"New: job {j.number}")))
    soon = day + dt.timedelta(days=30)
    for x, p in db.query(m.StaffPaper, m.Member).join(m.Member, m.Member.id == m.StaffPaper.member_id).filter(m.StaffPaper.facility_id == facility.id, m.Member.active.is_(True), m.StaffPaper.until.isnot(None), m.StaffPaper.until <= soon).all():
        if x.told_for == x.until:
            continue
        x.told_for = x.until
        managers = managers or core.team_keys(db, facility, roles=("manager",))
        told.append((managers + [f"m{p.id}"], dict(title=f"{x.name}: {p.name}", body=f"Runs out on {x.until.isoformat()}", link="papers=1", tag=f"paper{x.id}")))
    return told
