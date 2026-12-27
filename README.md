# find-me backend

A real, tested, multi-tenant API for find-me. This is not a mockup — every
endpoint below was hit with live HTTP requests during development, including
a deliberate attempt by one organization to read, edit, and delete another
organization's data (all three were blocked and verified — see
`test_backend.py`).

## What this proves works right now

- Real signup/login — bcrypt-hashed passwords, JWT bearer tokens
- Real multi-tenant isolation — every write is scoped to the caller's
  organization and enforced server-side, not just hidden in the UI
- Real password reset — a genuine random token with a 30-minute expiry,
  single-use, and the forgot-password endpoint gives an identical response
  whether or not the email exists (so it can't be used to check who has
  an account)
- Real rate limiting — 5 signups/hour and 10 logins/minute per IP,
  actually enforced (see `test_backend.py`, which fires 12 rapid logins
  and confirms a 429 shows up before the 12th)
- Full CRUD for facilities, directory items, staff, and live notices, plus
  updates (`/happenings`) and visitor guides (`/guides`)
- Facility types: mall, church, government, hotel, hospital, school,
  airport or station, museum, stadium, office
- Bulk import: `POST /facilities/{id}/directory/bulk`, up to 2,000 entries, all
  or nothing, skipping entries already listed
- Map: `/facilities/{id}/map` holds levels, walkways and pins as one versioned
  document; the app works out routes from it. Plans are at `/map/images`
- Goods finder: `/facilities/{id}/products`, up to 20,000 items per facility.
  `/products/bulk` adds or updates, so re-uploading a sheet refreshes prices
- Older databases gain any missing tables and columns on startup; data is kept
- Public, unauthenticated reads for the guest-facing side (a QR scan should
  never require a login) alongside authenticated writes for admins
- Structured logging to stdout — every real host, Render included, picks
  this up automatically into a log dashboard with zero extra setup
- Auto-generated, interactive API docs at `/docs`

## What this does NOT do yet

- No billing (Stripe isn't wired up).
- No external integrations (PMS, POS, indoor positioning) — see the main
  conversation for what those would be per facility type.
- No email verification on signup — anyone can currently sign up with any
  email address, including one they don't own.
- The database is chosen by `DATABASE_URL`: Postgres when set, a local SQLite
  file when not. On a free Render web service that file is wiped on every
  restart. Open `/health` to see which one is in use.

## Running it locally

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Then open `http://localhost:8000/docs` — every endpoint is live and
clickable from there, including a real "Authorize" button that takes a
login and lets you try authenticated requests straight from the browser.

Run the test suite yourself:

```bash
python3 test_backend.py
```

## Deploying it for real

`render.yaml` describes the web service only. The database is created
separately so that a paid plan can be chosen for it.

1. In Render, create a **Postgres** database and copy its **Internal Database URL**.
2. In the web service, open **Environment** and set the values below.
3. Push to `main`. Render builds and restarts the service by itself.
4. Open `/health`.

| Variable | Value |
|---|---|
| `DATABASE_URL` | The Internal Database URL |
| `JWT_SECRET_KEY` | Any long random text. Changing it signs everyone out |
| `CORS_ORIGINS` | `https://find-me.wittyhub.co` |
| `FRONTEND_URL` | `https://find-me.wittyhub.co` |
| `RESEND_API_KEY` | From resend.com. Without it, password reset is off |
| `EMAIL_FROM` | Optional. Default `find-me <no-reply@wittyhub.co>`; the domain must be verified in Resend |

**Check storage before anyone signs up.** `/health` must say
`"storage": "permanent (postgres)"`. If it says `temporary (sqlite)`, the
service has no `DATABASE_URL`: create a Render Postgres database, copy its
Internal Database URL, and add it to the web service as `DATABASE_URL`.

**The free database expires after 30 days** and is deleted 14 days later.
Use a paid database plan for any real customer.

The free web service also spins down after 15 minutes of no traffic and
takes 30-60 seconds to wake back up on the next request — worth knowing if
you're about to demo this live to someone and don't want an awkward pause.
Hitting `/health` right before a demo wakes it up in advance.

## Before real hotel guests use this

- **Set `CORS_ORIGINS`** to your actual frontend's domain — it defaults to
  allowing everything, which is fine for local dev and logs a warning on
  startup to remind you it's not set.
- **Turn on email** by setting `RESEND_API_KEY`. Password reset depends on it.
- **The free database plan** is exactly that — free, and temporary. Upgrade
  it once this is more than a demo.

## Project layout

```
backend/
  app/
    main.py          FastAPI app, rate limiter registration, CORS,
                       router registration, structured logging
    database.py       SQLAlchemy engine/session setup
    models.py         ORM models: Organization, User (now with
                       password-reset token fields), Facility,
                       DirectoryItem, StaffMember, Caution,
                       Happening, Guide, Product
    schemas.py         Pydantic request/response validation
    auth.py             bcrypt hashing, JWT issue/verify, reset-token
                        generation, the shared rate limiter instance
    email_utils.py       send_email() through Resend, off until
                          RESEND_API_KEY is set
    routers/
      auth.py          signup, login, forgot-password, reset-password —
                        all rate-limited
      facilities.py    Facility CRUD + the get_owned_facility()
                        helper every other router depends on for
                        tenant isolation
      directory.py      Directory item CRUD, nested under a facility
      staff.py            Staff CRUD, nested under a facility
      cautions.py          Live notices, nested under a facility
      products.py          Goods sold by each shop
      maps.py              Floor plans, walkways and pins
      content.py           Updates and visitor guides, nested under a facility
  test_backend.py         Real test suite — run it against a live server
  requirements.txt
  render.yaml               One-click Blueprint deploy config
```

## Get-Me operations (2.0)

Everything a building does day to day: requests and jobs, bookings, waiting lines, visitors, work permits,
lost and found, checklists, shifts, messages, emergencies and reports.

- `app/ops_models.py`: the tables. All are removed with their facility.
- `app/ops_core.py`: roles, settings, deadlines, "something changed" signals, phone alerts, privacy clean-up.
- `app/routers/ops_guest.py`: visitors, no account. Each item opens only with its own code.
- `app/routers/ops_work.py`, `ops_desk.py`: the team. Roles: owner, manager, staff, tenant.

The change signals and rate limits live in memory, so run **one** instance. For more, move both to Redis.
Overdue jobs are looked for while someone has find-me open; a sleeping free server does not send them.
The alert signing key is made on first use and kept in `ops_secrets`. Don't delete it: every phone would have to turn alerts on again.

### The institution (2.1)

- `app/ops_people.py`, `app/routers/ops_office.py`: attendance and absence, leave and requests, staff reports, registry, chat, staff records, licences, equipment, stores.
- `app/routers/ops_company.py`: two-step sign-in, the company's own sign-in (OpenID Connect), the record of changes, all buildings on one page.
- Roles: owner, manager, lead (a team leader: sees and approves only their own team), staff, tenant.
- `app/record.py` writes one line for every change, sign-in and download. The app has no way to edit or delete one; lines go after two years. Someone with the database password could.
- Payroll link: `GET /facilities/{id}/ops/work/office-export/attendance?days=31&form=json` with the key from Office, Safe sign-in. It can read the lists and nothing else.
- Chat videos (up to 1 minute, made small on the phone) are kept in the database. Each building gets `VIDEO_MB` megabytes for them (200 if not set). When that is full, the oldest videos are removed; the message and its picture stay. Raise it with a paid database.
- Company sign-in needs `email` (or `preferred_username`) in the ID token, equal to the person's "signs in with". Never set `SSO_ALLOW_LOCAL` on a live server.

Tests: `test_backend.py`, `test_ops.py`, `test_office.py`, and `test_company.py` (start the server with `SSO_ALLOW_LOCAL=1`), against a running server.
