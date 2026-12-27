"""
Database connection and session management.

Uses SQLite for local development and Postgres in production, chosen by
DATABASE_URL (e.g. postgresql://user:pass@host/dbname). The Postgres driver
is psycopg2-binary, in requirements.txt.

On a free Render web service the SQLite file is wiped on every restart, so
never run a real customer without DATABASE_URL set. GET /health reports
which one is in use.
"""
import os
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker, declarative_base

DATABASE_URL = (os.environ.get("DATABASE_URL") or "sqlite:///./findme.db").strip()
# Some hosts hand out postgres://, which SQLAlchemy 2 no longer accepts.
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]

IS_SQLITE = DATABASE_URL.startswith("sqlite")

connect_args = {"check_same_thread": False} if IS_SQLITE else {}
# pool_pre_ping: drop connections the database closed while we were idle.
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db():
    """FastAPI dependency — yields a DB session and always closes it."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def prepare_database() -> list:
    """
    Creates missing tables, then adds columns that newer versions introduced.
    create_all() never alters an existing table, so without this an upgrade
    would fail on a database that already holds customers. Only ever adds;
    returns what it added.
    """
    Base.metadata.create_all(bind=engine)
    added = []
    existing = inspect(engine)
    quote = engine.dialect.identifier_preparer.quote
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            have = {c["name"] for c in existing.get_columns(table.name)}
            for column in table.columns:
                if column.name in have:
                    continue
                ddl = f"ALTER TABLE {quote(table.name)} ADD COLUMN {quote(column.name)} {column.type.compile(engine.dialect)}"
                if column.default is not None and column.default.arg == "":
                    ddl += " DEFAULT ''"
                conn.execute(text(ddl))
                added.append(f"{table.name}.{column.name}")
    return added
