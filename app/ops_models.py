"""
Get-Me operations: everything a building does day to day.

Every table carries facility_id, and every query in routers/ops_*.py filters
on it. Deleting a facility removes its rows (ON DELETE CASCADE); deleting a
directory entry only blanks the link to it.
"""
from sqlalchemy import Boolean, Column, Date, DateTime, Float, ForeignKey, Index, Integer, LargeBinary, String, Text, UniqueConstraint

from .database import Base
from .models import utcnow


def _facility(unique=False):
    return Column(Integer, ForeignKey("facilities.id", ondelete="CASCADE"), nullable=False, index=True, unique=unique)


def _place():
    return Column(Integer, ForeignKey("directory_items.id", ondelete="SET NULL"), nullable=True)


class OpsConfig(Base):
    """One facility's Get-Me set-up, as JSON (see ops_core.DEFAULTS)."""
    __tablename__ = "ops_config"
    id = Column(Integer, primary_key=True)
    facility_id = _facility(unique=True)
    data = Column(Text, nullable=False)
    job_no = Column(Integer, nullable=False, default=0)
    tidied_on = Column(Date, nullable=True)
    counters = Column(Text, nullable=True)  # last registry number of each series, e.g. {"IN/2026": 12}
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class Member(Base):
    """Someone who works in the building and signs in to Get-Me."""
    __tablename__ = "ops_members"
    __table_args__ = (UniqueConstraint("facility_id", "login", name="uq_ops_member_login"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(120), nullable=False)
    login = Column(String(120), nullable=False)  # phone, email or staff number, lower case
    role = Column(String(20), nullable=False, default="staff")  # manager | staff | tenant
    team = Column(String(60), default="")
    place_id = _place()  # a tenant's own shop or office
    hashed_password = Column(String(255), nullable=True)  # null until they accept the invite
    invite_hash = Column(String(64), nullable=True, index=True)
    invite_until = Column(DateTime, nullable=True)
    token_no = Column(Integer, nullable=False, default=0)  # raising it signs every phone out
    active = Column(Boolean, nullable=False, default=True)
    on_duty = Column(Boolean, nullable=False, default=False)
    duty_since = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    # the staff record. All of these can be empty: older databases gain them as empty columns.
    title = Column(String(120), nullable=True)
    staff_no = Column(String(60), nullable=True)
    phone = Column(String(60), nullable=True)
    pattern = Column(String(8), nullable=True)  # week (the building's days and hours) | shifts | none
    reports = Column(String(8), nullable=True)  # daily | weekly | off; empty = as the building does
    leave_days = Column(Integer, nullable=True)  # a year; empty = as the building does
    started_on = Column(Date, nullable=True)
    contract_until = Column(Date, nullable=True)
    next_of_kin = Column(String(200), nullable=True)
    hr_note = Column(Text, nullable=True)
    registry = Column(Boolean, nullable=True)  # looks after letters and files
    pin_hash = Column(String(255), nullable=True)  # for the shared tablet
    two_step = Column(Text, nullable=True)  # see safe_login.py


class OpsFile(Base):
    __tablename__ = "ops_files"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    mime = Column(String(40), nullable=False)
    content = Column(LargeBinary, nullable=False)
    name = Column(String(160), nullable=True)
    kept = Column(Boolean, nullable=True)  # belongs to a record; the daily clean-up leaves it alone
    created_at = Column(DateTime, default=utcnow)


class Job(Base):
    """Anything someone has to deal with: a visitor's request, a fault, an incident, a task."""
    __tablename__ = "ops_jobs"
    __table_args__ = (Index("ix_ops_jobs_open", "facility_id", "status"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    number = Column(Integer, nullable=False)
    kind = Column(String(20), nullable=False, default="request")  # request | incident | task | tenant | lost | feedback
    category = Column(String(60), default="")
    title = Column(String(200), nullable=False)
    detail = Column(Text, default="")
    place_id = _place()
    place_text = Column(String(160), default="")
    priority = Column(String(10), nullable=False, default="normal")  # low | normal | high | urgent
    status = Column(String(12), nullable=False, default="new")  # new | accepted | working | waiting | done | cancelled
    team = Column(String(60), default="")
    assignee_id = Column(Integer, ForeignKey("ops_members.id", ondelete="SET NULL"), nullable=True)
    source = Column(String(12), nullable=False, default="staff")  # visitor | staff | tenant | checklist
    code = Column(String(40), nullable=False, unique=True)  # the visitor's private key to this job
    stay_id = Column(Integer, nullable=True)  # asked for from a guest's or resident's own page
    by_name = Column(String(120), default="")
    by_key = Column(String(20), default="")
    contact = Column(String(160), default="")
    photo_id = Column(Integer, ForeignKey("ops_files.id", ondelete="SET NULL"), nullable=True)
    due_at = Column(DateTime, nullable=True)
    escalated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow, index=True)
    accepted_at = Column(DateTime, nullable=True)
    done_at = Column(DateTime, nullable=True)
    rating = Column(Integer, nullable=True)
    rating_note = Column(String(500), default="")
    wants_check = Column(Boolean, nullable=True)  # the manager looks at the result before it counts as finished
    checked_at = Column(DateTime, nullable=True)
    checked_by = Column(String(120), nullable=True)


class JobEvent(Base):
    __tablename__ = "ops_job_events"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    job_id = Column(Integer, ForeignKey("ops_jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    at = Column(DateTime, default=utcnow)
    who = Column(String(120), default="")
    kind = Column(String(12), nullable=False, default="note")  # note | status
    text = Column(Text, default="")
    public = Column(Boolean, nullable=False, default=False)  # the visitor sees it too
    photo_id = Column(Integer, ForeignKey("ops_files.id", ondelete="SET NULL"), nullable=True)


class Resource(Base):
    """Something that can be booked: a room, a person's time, tables, a service."""
    __tablename__ = "ops_resources"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(160), nullable=False)
    kind = Column(String(12), nullable=False, default="room")  # room | person | table | service
    place_id = _place()
    info = Column(String(600), default="")
    minutes = Column(Integer, nullable=False, default=60)
    capacity = Column(Integer, nullable=False, default=1)  # bookings at the same time
    seats = Column(Integer, nullable=False, default=10)  # most people in one booking
    hours_json = Column(Text, nullable=False)  # {"0": [["09:00","17:00"]], ...} Monday is 0
    ahead_days = Column(Integer, nullable=False, default=30)
    approval = Column(Boolean, nullable=False, default=False)
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=utcnow)


class Booking(Base):
    __tablename__ = "ops_bookings"
    __table_args__ = (Index("ix_ops_bookings_slot", "resource_id", "start_at"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    resource_id = Column(Integer, ForeignKey("ops_resources.id", ondelete="CASCADE"), nullable=False)
    start_at = Column(DateTime, nullable=False, index=True)  # UTC
    end_at = Column(DateTime, nullable=False)
    name = Column(String(120), nullable=False)
    contact = Column(String(160), default="")
    people = Column(Integer, nullable=False, default=1)
    note = Column(String(1000), default="")
    status = Column(String(12), nullable=False, default="confirmed")  # pending | confirmed | declined | cancelled | arrived | noshow
    code = Column(String(40), nullable=False, unique=True)
    created_at = Column(DateTime, default=utcnow)


class Line(Base):
    """A waiting line people join from their phone."""
    __tablename__ = "ops_lines"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(120), nullable=False)
    prefix = Column(String(3), nullable=False, default="A")
    place_id = _place()
    info = Column(String(600), default="")
    open = Column(Boolean, nullable=False, default=False)
    avg_seconds = Column(Integer, nullable=False, default=300)
    last_no = Column(Integer, nullable=False, default=0)
    day = Column(Date, nullable=True)  # numbers start again each day
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=utcnow)


class Ticket(Base):
    __tablename__ = "ops_tickets"
    __table_args__ = (Index("ix_ops_tickets_line", "line_id", "status"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    line_id = Column(Integer, ForeignKey("ops_lines.id", ondelete="CASCADE"), nullable=False)
    label = Column(String(12), nullable=False)
    name = Column(String(120), default="")
    status = Column(String(12), nullable=False, default="waiting")  # waiting | called | done | noshow | left
    counter = Column(String(40), default="")
    served_by = Column(String(120), default="")
    code = Column(String(40), nullable=False, unique=True)
    created_at = Column(DateTime, default=utcnow, index=True)
    called_at = Column(DateTime, nullable=True)
    done_at = Column(DateTime, nullable=True)


class Visit(Base):
    __tablename__ = "ops_visits"
    __table_args__ = (Index("ix_ops_visits_status", "facility_id", "status"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(120), nullable=False)
    company = Column(String(120), default="")
    contact = Column(String(160), default="")
    host = Column(String(120), default="")
    host_member_id = Column(Integer, ForeignKey("ops_members.id", ondelete="SET NULL"), nullable=True)
    place_id = _place()
    purpose = Column(String(300), default="")
    status = Column(String(12), nullable=False, default="expected")  # expected | waiting | inside | left | refused
    expected_at = Column(DateTime, nullable=True)
    in_at = Column(DateTime, nullable=True)
    out_at = Column(DateTime, nullable=True)
    code = Column(String(40), nullable=False, unique=True)
    by_name = Column(String(120), default="")
    plate = Column(String(20), default="")
    created_at = Column(DateTime, default=utcnow)


class Permit(Base):
    """A contractor's permission to do work in the building."""
    __tablename__ = "ops_permits"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    number = Column(Integer, nullable=False)
    kind = Column(String(30), nullable=False)
    company = Column(String(160), nullable=False)
    person = Column(String(120), nullable=False)
    contact = Column(String(160), nullable=False)
    place_id = _place()
    place_text = Column(String(160), default="")
    work = Column(Text, nullable=False)
    start_at = Column(DateTime, nullable=False)
    end_at = Column(DateTime, nullable=False)
    insured_until = Column(Date, nullable=True)
    safety = Column(Text, default="")
    status = Column(String(12), nullable=False, default="requested")  # requested | approved | declined | active | closed
    note = Column(String(1000), default="")
    decided_by = Column(String(120), default="")
    decided_at = Column(DateTime, nullable=True)
    code = Column(String(40), nullable=False, unique=True)
    created_at = Column(DateTime, default=utcnow)


class Checklist(Base):
    __tablename__ = "ops_checklists"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(160), nullable=False)
    team = Column(String(60), default="")
    place_id = _place()
    items_json = Column(Text, nullable=False)
    repeat = Column(String(10), nullable=False, default="daily")  # daily | weekly | monthly
    on_day = Column(Integer, nullable=False, default=0)  # weekday 0-6, or day of the month
    due_time = Column(String(5), nullable=False, default="10:00")
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=utcnow)


class ChecklistRun(Base):
    __tablename__ = "ops_checklist_runs"
    __table_args__ = (UniqueConstraint("checklist_id", "day", name="uq_ops_run_day"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    checklist_id = Column(Integer, ForeignKey("ops_checklists.id", ondelete="CASCADE"), nullable=False)
    day = Column(Date, nullable=False)
    due_at = Column(DateTime, nullable=False)
    items_json = Column(Text, nullable=False)  # [{"t": text, "s": "", "by": name, "job": number}]
    done_at = Column(DateTime, nullable=True)
    done_by = Column(String(120), default="")


class FoundItem(Base):
    __tablename__ = "ops_found"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    what = Column(String(200), nullable=False)
    detail = Column(String(1000), default="")  # staff only: used to check who really owns it
    place_text = Column(String(160), default="")
    kept_at = Column(String(160), default="")
    photo_id = Column(Integer, ForeignKey("ops_files.id", ondelete="SET NULL"), nullable=True)
    status = Column(String(12), nullable=False, default="kept")  # kept | returned | passed
    given_to = Column(String(200), default="")
    by_name = Column(String(120), default="")
    created_at = Column(DateTime, default=utcnow)
    closed_at = Column(DateTime, nullable=True)
    closed_by = Column(String(120), default="")


class Post(Base):
    """A message from management to the people who work here."""
    __tablename__ = "ops_posts"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    title = Column(String(200), nullable=False)
    text = Column(Text, default="")
    audience = Column(String(70), nullable=False, default="all")  # all | staff | tenants | team:<name>
    confirm = Column(Boolean, nullable=False, default=False)
    options_json = Column(Text, nullable=True)  # a question to vote on
    by_name = Column(String(120), default="")
    created_at = Column(DateTime, default=utcnow)


class PostRead(Base):
    __tablename__ = "ops_post_reads"
    __table_args__ = (UniqueConstraint("post_id", "who_key", name="uq_ops_post_read"),)
    id = Column(Integer, primary_key=True)
    post_id = Column(Integer, ForeignKey("ops_posts.id", ondelete="CASCADE"), nullable=False, index=True)
    who_key = Column(String(20), nullable=False)
    name = Column(String(120), default="")
    choice = Column(Integer, nullable=True)
    at = Column(DateTime, default=utcnow)


class ChatMessage(Base):
    __tablename__ = "ops_messages"
    __table_args__ = (Index("ix_ops_messages_channel", "facility_id", "channel", "id"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    channel = Column(String(70), nullable=False, default="all")  # all | team:<name> | g:<group> | dm:<key>~<key>
    who_key = Column(String(20), nullable=False)
    who = Column(String(120), default="")
    text = Column(Text, default="")
    photo_id = Column(Integer, ForeignKey("ops_files.id", ondelete="SET NULL"), nullable=True)
    at = Column(DateTime, default=utcnow)
    kind = Column(String(8), nullable=True)  # voice | file | video; empty = words or a picture
    seconds = Column(Integer, nullable=True)
    reply_to = Column(Integer, nullable=True)
    poster_id = Column(Integer, nullable=True)  # the still picture of a video
    named = Column(Text, nullable=True)  # who was called by name: {"m4": "Ama Owusu"}
    gone = Column(Boolean, nullable=True)


class ChatGroup(Base):
    __tablename__ = "ops_chat_groups"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(120), nullable=False)
    people_json = Column(Text, nullable=False)  # ["m3", "o1"]
    by_key = Column(String(20), default="")
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=utcnow)


class ChatSeen(Base):
    """How far each person has read in each chat: unread counts and ticks come from here."""
    __tablename__ = "ops_chat_seen"
    __table_args__ = (UniqueConstraint("facility_id", "channel", "who_key", name="uq_ops_chat_seen"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    channel = Column(String(70), nullable=False)
    who_key = Column(String(20), nullable=False)
    last_id = Column(Integer, nullable=False, default=0)


class Shift(Base):
    __tablename__ = "ops_shifts"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    member_id = Column(Integer, ForeignKey("ops_members.id", ondelete="CASCADE"), nullable=False)
    start_at = Column(DateTime, nullable=False, index=True)
    end_at = Column(DateTime, nullable=False)
    post = Column(String(120), default="")
    offered = Column(Boolean, nullable=True)  # the person asks if someone else can take it
    taker_id = Column(Integer, nullable=True)  # a colleague who will; a manager says yes


class Handover(Base):
    __tablename__ = "ops_handovers"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    by_name = Column(String(120), default="")
    team = Column(String(60), default="")
    text = Column(Text, default="")
    facts_json = Column(Text, default="{}")
    at = Column(DateTime, default=utcnow)


class Emergency(Base):
    __tablename__ = "ops_emergencies"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    kind = Column(String(12), nullable=False)  # evacuate | inside | lockdown | medical | other
    drill = Column(Boolean, nullable=False, default=False)
    message = Column(String(600), default="")
    started_at = Column(DateTime, default=utcnow)
    started_by = Column(String(120), default="")
    ended_at = Column(DateTime, nullable=True)
    ended_by = Column(String(120), default="")


class EmergencyEvent(Base):
    __tablename__ = "ops_emergency_events"
    id = Column(Integer, primary_key=True)
    emergency_id = Column(Integer, ForeignKey("ops_emergencies.id", ondelete="CASCADE"), nullable=False, index=True)
    at = Column(DateTime, default=utcnow)
    who = Column(String(120), default="")
    who_key = Column(String(20), default="")
    kind = Column(String(10), nullable=False, default="log")  # log | update (public) | safe | help
    text = Column(String(600), default="")


# ---------- The institution: people, papers and property ----------

class Attendance(Base):
    """One person, one working day."""
    __tablename__ = "ops_attendance"
    __table_args__ = (UniqueConstraint("member_id", "day", name="uq_ops_attendance_day"), Index("ix_ops_attendance_day", "facility_id", "day"))
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    member_id = Column(Integer, ForeignKey("ops_members.id", ondelete="CASCADE"), nullable=False)
    day = Column(Date, nullable=False)
    in_at = Column(DateTime, nullable=True)
    out_at = Column(DateTime, nullable=True)
    since = Column(DateTime, nullable=True)  # signed in now, since when
    worked = Column(Integer, nullable=False, default=0)  # seconds, without the time they were signed out
    how = Column(String(10), default="")  # phone | tablet | manager
    metres = Column(Integer, nullable=True)  # from the building when signing in. The position itself is never kept.
    mark = Column(String(10), default="")  # a manager's word: absent | excused
    note = Column(String(500), default="")
    by_name = Column(String(120), default="")
    forgot = Column(Boolean, nullable=False, default=False)  # never signed out; the day was closed for them
    told_at = Column(DateTime, nullable=True)
    report_told_at = Column(DateTime, nullable=True)


class Ask(Base):
    """Something a member of staff needs a yes for: leave, money, supplies..."""
    __tablename__ = "ops_asks"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    member_id = Column(Integer, ForeignKey("ops_members.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(12), nullable=False)  # leave | sick | trip | supplies | money | transport | letter | other
    title = Column(String(200), nullable=False)
    detail = Column(Text, default="")
    amount = Column(String(60), default="")
    from_day = Column(Date, nullable=True)
    to_day = Column(Date, nullable=True)
    days = Column(Integer, nullable=True)  # working days
    files_json = Column(Text, default="[]")
    status = Column(String(10), nullable=False, default="pending")  # pending | approved | declined | cancelled
    note = Column(String(1000), default="")
    decided_by = Column(String(120), default="")
    decided_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class StaffReport(Base):
    """What someone tells their manager about their day or week."""
    __tablename__ = "ops_reports"
    __table_args__ = (Index("ix_ops_reports_day", "facility_id", "day"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    member_id = Column(Integer, ForeignKey("ops_members.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(10), nullable=False, default="daily")  # daily | weekly | special
    day = Column(Date, nullable=False)
    title = Column(String(200), default="")
    done = Column(Text, default="")
    problems = Column(Text, default="")
    plan = Column(Text, default="")
    files_json = Column(Text, default="[]")
    facts_json = Column(Text, default="{}")
    status = Column(String(10), nullable=False, default="sent")  # sent | seen | returned
    reply = Column(String(2000), default="")
    seen_by = Column(String(120), default="")
    seen_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class Record(Base):
    """A letter or file in the registry."""
    __tablename__ = "ops_records"
    __table_args__ = (UniqueConstraint("facility_id", "number", name="uq_ops_record_number"), Index("ix_ops_records_status", "facility_id", "status"))
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    number = Column(String(24), nullable=False)
    way = Column(String(8), nullable=False)  # in | out | file
    kind = Column(String(40), default="")
    subject = Column(String(300), nullable=False)
    detail = Column(Text, default="")
    party = Column(String(200), default="")  # who it is from, or to
    contact = Column(String(160), default="")
    their_ref = Column(String(80), default="")
    on_day = Column(Date, nullable=True)  # the date written on it
    kept_at = Column(String(160), default="")
    secret = Column(Boolean, nullable=False, default=False)
    due_on = Column(Date, nullable=True)
    status = Column(String(8), nullable=False, default="open")  # open | done | filed
    with_key = Column(String(20), default="", index=True)
    with_name = Column(String(120), default="")
    with_team = Column(String(60), default="")
    got_at = Column(DateTime, nullable=True)  # the holder said they have it
    code = Column(String(40), nullable=False, unique=True)  # the sender follows it with this
    files_json = Column(Text, default="[]")
    by_name = Column(String(120), default="")
    by_key = Column(String(20), default="")
    created_at = Column(DateTime, default=utcnow)
    closed_at = Column(DateTime, nullable=True)


class RecordMove(Base):
    __tablename__ = "ops_record_moves"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    record_id = Column(Integer, ForeignKey("ops_records.id", ondelete="CASCADE"), nullable=False, index=True)
    at = Column(DateTime, default=utcnow)
    who = Column(String(120), default="")
    kind = Column(String(8), nullable=False)  # new | sent | got | note | done | filed | open
    to_key = Column(String(20), default="")
    to_name = Column(String(120), default="")
    text = Column(Text, default="")
    files_json = Column(Text, default="[]")


class StaffPaper(Base):
    """A licence, certificate or contract, with the day it runs out."""
    __tablename__ = "ops_staff_papers"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    member_id = Column(Integer, ForeignKey("ops_members.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(160), nullable=False)
    until = Column(Date, nullable=True)
    files_json = Column(Text, default="[]")
    told_for = Column(Date, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class Asset(Base):
    __tablename__ = "ops_assets"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(160), nullable=False)
    tag = Column(String(60), default="")
    kind = Column(String(60), default="")
    place_id = _place()
    place_text = Column(String(160), default="")
    holder = Column(String(120), default="")
    serial = Column(String(120), default="")
    bought_on = Column(Date, nullable=True)
    cover_until = Column(Date, nullable=True)  # guarantee
    every_days = Column(Integer, nullable=True)
    next_on = Column(Date, nullable=True)
    team = Column(String(60), default="")
    told_for = Column(Date, nullable=True)
    lend = Column(Boolean, nullable=True)  # people take it and bring it back
    status = Column(String(8), nullable=False, default="ok")  # ok | broken | repair | gone
    note = Column(String(1000), default="")
    files_json = Column(Text, default="[]")
    created_at = Column(DateTime, default=utcnow)


class AssetEvent(Base):
    __tablename__ = "ops_asset_events"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    asset_id = Column(Integer, ForeignKey("ops_assets.id", ondelete="CASCADE"), nullable=False, index=True)
    at = Column(DateTime, default=utcnow)
    who = Column(String(120), default="")
    kind = Column(String(8), nullable=False, default="note")  # note | service | broken | fixed | moved
    text = Column(String(1000), default="")
    cost = Column(String(60), default="")


class StockItem(Base):
    __tablename__ = "ops_stock"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(160), nullable=False)
    unit = Column(String(40), default="")
    qty = Column(Float, nullable=False, default=0)
    low = Column(Float, nullable=False, default=0)
    kept_at = Column(String(160), default="")
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=utcnow)


class StockMove(Base):
    __tablename__ = "ops_stock_moves"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    stock_id = Column(Integer, ForeignKey("ops_stock.id", ondelete="CASCADE"), nullable=False, index=True)
    at = Column(DateTime, default=utcnow)
    who = Column(String(120), default="")
    change = Column(Float, nullable=False)
    left = Column(Float, nullable=False)
    to_whom = Column(String(160), default="")
    note = Column(String(300), default="")


class Audit(Base):
    """Who changed what. The app only ever adds to this; nothing in it can edit or delete a line."""
    __tablename__ = "ops_audit"
    __table_args__ = (Index("ix_ops_audit_place", "facility_id", "id"),)
    id = Column(Integer, primary_key=True)
    facility_id = Column(Integer, ForeignKey("facilities.id", ondelete="CASCADE"), nullable=True)
    organization_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True)
    at = Column(DateTime, default=utcnow)
    who_key = Column(String(20), default="")
    who = Column(String(200), default="")
    role = Column(String(20), default="")
    act = Column(String(80), nullable=False)
    detail = Column(String(600), default="")
    ip = Column(String(64), default="")


class PushSub(Base):
    """A phone that asked for alerts."""
    __tablename__ = "ops_push_subs"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    who_key = Column(String(50), nullable=False, index=True)  # o<user> | m<member> | c<visitor code>
    endpoint = Column(String(700), nullable=False, unique=True)
    p256dh = Column(String(200), nullable=False)
    auth = Column(String(60), nullable=False)
    created_at = Column(DateTime, default=utcnow)


class OpsSecret(Base):
    """The key that signs phone alerts. Made once, on first use."""
    __tablename__ = "ops_secrets"
    name = Column(String(40), primary_key=True)
    value = Column(Text, nullable=False)
