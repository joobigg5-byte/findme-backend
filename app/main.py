"""
find-me backend — entry point.

Run locally with:
    uvicorn app.main:app --reload --port 8000

Then visit http://localhost:8000/docs for live, interactive API docs
(Swagger UI) — every endpoint below is real and callable from there.
"""
import logging
import os

from fastapi import FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from slowapi.errors import RateLimitExceeded
from slowapi import _rate_limit_exceeded_handler
from sqlalchemy import text

from .database import IS_SQLITE, engine, prepare_database
from .auth import limiter
from .email_utils import email_enabled
from . import record
from . import door_models, meet_models, ops_models  # noqa: F401  (their tables must exist before prepare_database)
from .routers import auth, facilities, directory, staff, cautions, content, products, maps, ops_guest, ops_work, ops_desk, ops_office, ops_company, ops_doors, ops_inventory, ops_outages, ops_track, meet

# Structured logging to stdout — every real host (Render included) captures
# stdout automatically and shows it in a log dashboard, no extra service
# needed to get basic visibility into what the app is doing.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("findme")

_added = prepare_database()
if _added:
    logger.info("Upgraded the database, added: %s", ", ".join(_added))

app = FastAPI(
    title="find-me API",
    description="Backend for find-me — multi-tenant facility wayfinding and directory.",
    version="2.4.1",
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS_ORIGINS is a comma-separated list, e.g.
#   CORS_ORIGINS=https://app.find-me.example,https://admin.find-me.example
# Defaults to "*" (allow everything) for frictionless local development —
# set this explicitly before real traffic hits the API.
_cors_env = os.environ.get("CORS_ORIGINS", "*")
cors_origins = ["*"] if _cors_env == "*" else [origin.strip() for origin in _cors_env.split(",")]
if cors_origins == ["*"]:
    logger.warning("CORS_ORIGINS not set — allowing all origins. Set this before going live.")

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(record.Recorder)

app.include_router(auth.router)
app.include_router(facilities.router)
app.include_router(directory.router)
app.include_router(staff.router)
app.include_router(cautions.router)
app.include_router(content.happenings)
app.include_router(content.guides)
app.include_router(products.router)
app.include_router(maps.router)
app.include_router(ops_guest.router)
app.include_router(ops_work.router)
app.include_router(ops_desk.router)
app.include_router(ops_office.router)
app.include_router(ops_company.router)
app.include_router(ops_doors.guest)
app.include_router(ops_doors.work)
app.include_router(ops_inventory.guest)
app.include_router(ops_inventory.work)
app.include_router(ops_outages.guest)
app.include_router(ops_outages.work)
app.include_router(ops_track.router)
app.include_router(meet.router)


@app.get("/health")
def health_check(response: Response):
    """Checks the database too, and says whether data will survive a restart."""
    storage = "temporary (sqlite)" if IS_SQLITE else "permanent (postgres)"
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Health check could not reach the database")
        response.status_code = 503
        return {"status": "error", "database": "unreachable", "storage": storage}
    return {
        "status": "ok",
        "version": app.version,
        "database": "connected",
        "storage": storage,
        "email": "on" if email_enabled() else "off (set RESEND_API_KEY)",
    }


@app.on_event("startup")
def on_startup():
    logger.info("find-me API starting up. CORS origins: %s", cors_origins)
