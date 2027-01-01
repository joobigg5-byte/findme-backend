"""
Plaques on doors, the people who stay or live behind them, and things that are
tracked: what is lent out, the points of a round, and parcels.
"""
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text as sql

from .database import Base
from .ops_models import _facility, _place, utcnow

DOOR_KINDS = ("hotel", "stay", "flat", "house", "office", "gym", "gate", "inside")


class Door(Base):
    """One plaque. Its code is on the wall for everybody to scan, so it never opens anything private by itself."""
    __tablename__ = "ops_doors"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    kind = Column(String(8), nullable=False)
    name = Column(String(80), nullable=False)
    title = Column(String(80), default="")  # what the plaque says; empty for the usual words
    line = Column(String(160), default="")
    place_id = _place()
    code = Column(String(40), nullable=False, unique=True)
    cards_json = Column(Text, default="[]")  # only for this door; the rest comes from the guide of its kind
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=utcnow)


class DoorGuide(Base):
    """What all doors of one kind share: the guide, the quick requests, the menu, the rules for leaving."""
    __tablename__ = "ops_guides"
    __table_args__ = (UniqueConstraint("facility_id", "kind", name="uq_ops_guide"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    kind = Column(String(8), nullable=False)
    data = Column(Text, nullable=False, default="{}")


class Stay(Base):
    """Someone who may use what is behind a door, from one time to another: a guest, a resident, a member, a contractor."""
    __tablename__ = "ops_stays"
    __table_args__ = (Index("ix_ops_stays_door", "door_id", "status"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    door_id = Column(Integer, ForeignKey("ops_doors.id", ondelete="CASCADE"), nullable=False)
    role = Column(String(12), nullable=False, default="guest")  # guest | resident | contractor
    name = Column(String(120), nullable=False)
    contact = Column(String(160), default="")
    people = Column(Integer, nullable=False, default=1)
    from_at = Column(DateTime, nullable=False)
    until_at = Column(DateTime, nullable=True)  # a resident may have no end
    status = Column(String(12), nullable=False, default="booked")  # booked | ready | in | out | cancelled
    code = Column(String(40), nullable=False, unique=True)  # in the private link
    word = Column(String(12), nullable=False)  # what they type after scanning the plaque
    entry = Column(String(400), default="")  # the way in, shown only while the stay lasts
    note = Column(String(1000), default="")  # for the team
    arrival = Column(String(60), default="")
    plate = Column(String(20), default="")
    signed = Column(String(120), default="")
    signed_at = Column(DateTime, nullable=True)
    in_at = Column(DateTime, nullable=True)
    out_at = Column(DateTime, nullable=True)
    visits = Column(Integer, nullable=False, default=0)  # a member's check-ins
    by_name = Column(String(120), default="")
    created_at = Column(DateTime, default=utcnow)


class StayEvent(Base):
    __tablename__ = "ops_stay_events"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    stay_id = Column(Integer, ForeignKey("ops_stays.id", ondelete="CASCADE"), nullable=False, index=True)
    at = Column(DateTime, default=utcnow)
    who = Column(String(120), default="")
    text = Column(String(400), default="")


class Knock(Base):
    """Somebody is at the door."""
    __tablename__ = "ops_knocks"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    door_id = Column(Integer, ForeignKey("ops_doors.id", ondelete="CASCADE"), nullable=False, index=True)
    what = Column(String(12), nullable=False, default="visitor")  # visitor | delivery | other
    name = Column(String(120), default="")
    text = Column(String(500), default="")
    photo_id = Column(Integer, nullable=True)
    code = Column(String(40), nullable=False, unique=True)
    reply = Column(String(300), default="")
    replied_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)


class Loan(Base):
    """A thing from the equipment list in someone's hands."""
    __tablename__ = "ops_loans"
    __table_args__ = (Index("ix_ops_loans_open", "facility_id", "back_at"),
                      Index("uq_ops_loan_out", "asset_id", unique=True, postgresql_where=sql("back_at IS NULL"), sqlite_where=sql("back_at IS NULL")))  # one pair of hands at a time
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    asset_id = Column(Integer, ForeignKey("ops_assets.id", ondelete="CASCADE"), nullable=False, index=True)
    to_name = Column(String(160), nullable=False)
    to_key = Column(String(20), default="")
    contact = Column(String(160), default="")
    out_at = Column(DateTime, default=utcnow)
    due_at = Column(DateTime, nullable=True)
    back_at = Column(DateTime, nullable=True)
    out_by = Column(String(120), default="")
    out_key = Column(String(20), default="")
    back_by = Column(String(120), default="")
    note = Column(String(500), default="")
    back_note = Column(String(500), default="")
    told_at = Column(DateTime, nullable=True)


class Round(Base):
    __tablename__ = "ops_rounds"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    name = Column(String(160), nullable=False)
    team = Column(String(60), default="")
    days_json = Column(Text, default="[0,1,2,3,4,5,6]")
    times_json = Column(Text, default="[]")  # when each round starts, in the building's own time
    minutes = Column(Integer, nullable=False, default=60)  # how long they have
    told_for = Column(String(40), default="")
    created_at = Column(DateTime, default=utcnow)
    active = Column(Boolean, nullable=False, default=True)


class RoundPoint(Base):
    """A code on a wall that is only worth something to who stands in front of it."""
    __tablename__ = "ops_round_points"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    round_id = Column(Integer, ForeignKey("ops_rounds.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(160), nullable=False)
    pos = Column(Integer, nullable=False, default=0)
    code = Column(String(40), nullable=False, unique=True)
    active = Column(Boolean, nullable=False, default=True)


class Walk(Base):
    """One time that somebody walked a round."""
    __tablename__ = "ops_walks"
    __table_args__ = (Index("ix_ops_walks_start", "round_id", "start_at"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    round_id = Column(Integer, ForeignKey("ops_rounds.id", ondelete="CASCADE"), nullable=False)
    who_key = Column(String(20), default="")
    who = Column(String(120), default="")
    start_at = Column(DateTime, default=utcnow)
    done_at = Column(DateTime, nullable=True)


class WalkMark(Base):
    __tablename__ = "ops_walk_marks"
    __table_args__ = (UniqueConstraint("walk_id", "point_id", name="uq_ops_walk_mark"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    walk_id = Column(Integer, ForeignKey("ops_walks.id", ondelete="CASCADE"), nullable=False)
    point_id = Column(Integer, ForeignKey("ops_round_points.id", ondelete="CASCADE"), nullable=False)
    at = Column(DateTime, default=utcnow)
    note = Column(String(500), default="")
    job_no = Column(Integer, nullable=True)


class Parcel(Base):
    __tablename__ = "ops_parcels"
    __table_args__ = (Index("ix_ops_parcels_status", "facility_id", "status"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    number = Column(Integer, nullable=False)
    what = Column(String(60), default="Parcel")
    for_name = Column(String(160), nullable=False)
    member_id = Column(Integer, ForeignKey("ops_members.id", ondelete="SET NULL"), nullable=True)
    door_id = Column(Integer, ForeignKey("ops_doors.id", ondelete="SET NULL"), nullable=True)
    stay_id = Column(Integer, ForeignKey("ops_stays.id", ondelete="SET NULL"), nullable=True)
    carrier = Column(String(80), default="")
    kept_at = Column(String(160), default="")
    note = Column(String(500), default="")
    photo_id = Column(Integer, nullable=True)
    code = Column(String(40), nullable=False, unique=True)
    pin = Column(String(6), nullable=False)
    status = Column(String(10), nullable=False, default="waiting")  # waiting | given | returned
    given_to = Column(String(160), default="")
    given_by = Column(String(120), default="")
    given_at = Column(DateTime, nullable=True)
    by_name = Column(String(120), default="")
    created_at = Column(DateTime, default=utcnow)


class DoorItem(Base):
    """One line of a home's inventory: what should be there."""
    __tablename__ = "ops_door_items"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    door_id = Column(Integer, ForeignKey("ops_doors.id", ondelete="CASCADE"), nullable=False, index=True)
    room = Column(String(60), default="")
    name = Column(String(120), nullable=False)
    qty = Column(Integer, nullable=False, default=1)
    kind = Column(String(4), nullable=False, default="keep")  # keep: it stays | use: it is used up and refilled
    value = Column(String(30), default="")  # what one costs, for the bill
    note = Column(String(300), default="")
    photo_id = Column(Integer, nullable=True)
    pos = Column(Integer, nullable=False, default=0)


class DoorCheck(Base):
    """Somebody looked at everything. Lines are kept as they were that day, whatever the list says later."""
    __tablename__ = "ops_door_checks"
    __table_args__ = (Index("ix_ops_door_checks", "door_id", "at"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    door_id = Column(Integer, ForeignKey("ops_doors.id", ondelete="CASCADE"), nullable=False)
    stay_id = Column(Integer, nullable=True, index=True)
    why = Column(String(8), nullable=False, default="after")  # start: the guest or tenant on arrival | after: after they left | count: any other time
    who = Column(String(120), default="")
    at = Column(DateTime, default=utcnow)
    lines = Column(Text, nullable=False, default="[]")
    bad = Column(Integer, nullable=False, default=0)
    bill = Column(String(40), default="")
    note = Column(String(1000), default="")
    job_no = Column(Integer, nullable=True)


class Outage(Base):
    """Something everybody shares stopped: water, power, internet, the lift. Many people tell us; it is one problem."""
    __tablename__ = "ops_outages"
    __table_args__ = (Index("ix_ops_outages_open", "facility_id", "fixed_at"),)
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    what = Column(String(12), nullable=False)
    level = Column(String(8), nullable=False, default="out")  # low | out | bad
    place = Column(String(160), default="")  # empty: the whole building
    planned = Column(Boolean, nullable=False, default=False)
    from_at = Column(DateTime, default=utcnow)
    until_at = Column(DateTime, nullable=True)  # when it should be back
    note = Column(String(500), default="")  # what everybody reads
    known_at = Column(DateTime, nullable=True)  # from then on everybody sees it
    fixed_at = Column(DateTime, nullable=True)
    job_id = Column(Integer, nullable=True)
    by_name = Column(String(120), default="")


class Report(Base):
    """One person who told us."""
    __tablename__ = "ops_reports_out"
    id = Column(Integer, primary_key=True)
    facility_id = _facility()
    outage_id = Column(Integer, ForeignKey("ops_outages.id", ondelete="CASCADE"), nullable=False, index=True)
    level = Column(String(8), nullable=False, default="out")
    place = Column(String(160), default="")
    text = Column(String(1000), default="")
    name = Column(String(120), default="")
    contact = Column(String(160), default="")
    photo_id = Column(Integer, nullable=True)
    stay_id = Column(Integer, nullable=True, index=True)
    code = Column(String(40), nullable=False, unique=True)
    at = Column(DateTime, default=utcnow)
