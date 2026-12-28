"""
"Where I am" codes: a person shows, by a QR code, where they are.

These two tables stand apart from every building and account. Names, notes and
positions arrive already encrypted by the phone, with a key that is only in the
QR code, so they cannot be read here. Rows are deleted when the code ends.
"""
from sqlalchemy import BigInteger, Boolean, Column, ForeignKey, Integer, String, Text, UniqueConstraint

from .database import Base


class MeetCode(Base):
    __tablename__ = "meet_codes"
    id = Column(String(32), primary_key=True)
    kind = Column(String(8), nullable=False)  # me | group | ask | spot
    approve = Column(Boolean, nullable=False, default=False)  # the maker lets each person in
    head = Column(Text, nullable=False)  # encrypted: who made it and what for
    made_at = Column(BigInteger, nullable=False)  # seconds, UTC
    ends_at = Column(BigInteger, nullable=False, index=True)


class MeetPerson(Base):
    __tablename__ = "meet_people"
    __table_args__ = (UniqueConstraint("code_id", "no", name="uq_meet_person"),)
    id = Column(Integer, primary_key=True)
    code_id = Column(String(32), ForeignKey("meet_codes.id", ondelete="CASCADE"), nullable=False, index=True)
    no = Column(Integer, nullable=False)  # 1 is the maker
    key_hash = Column(String(64), nullable=False)
    state = Column(String(8), nullable=False, default="in")  # in | waiting | out
    showing = Column(Boolean, nullable=False, default=False)  # is a position in the blob
    blob = Column(Text, nullable=False, default="")  # encrypted: name, position, last word
    blob_at = Column(BigInteger, nullable=False, default=0)
    seen_at = Column(BigInteger, nullable=False, default=0)
    voice = Column(Text, nullable=False, default="")  # encrypted: the last short voice message; a new one replaces it
    voice_no = Column(Integer, nullable=False, default=0)
