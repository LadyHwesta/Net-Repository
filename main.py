"""
Net Repository — FastAPI application
A central, community-maintained directory of amateur radio and GMRS nets.

Endpoints:
  Public (no auth):
    GET  /                         Landing / health check
    GET  /nets                     Search / list published nets
    GET  /nets/{id}                Get a single published net
    GET  /directory                Public directory (same as GET /nets, HTML-friendly alias)
    GET  /robots.txt               Crawler rules (disallows /admin, /docs, /redoc)
    GET  /sitemap.xml              Sitemap of / , /nets, and every published net
    GET  /nets/new                 Manual net submission form (no API key needed)
    POST /nets/new                 Submit the manual form (enters moderation queue)
    POST /keys/request             Request an API key (enters admin review queue)
    GET  /keys/request/status      Poll a key request; returns the key once approved

  Submitter (API key required, prefix 'nr_'):
    POST /nets/submit              Submit a net for moderation, or update
                                    one this source already published here
    POST /nets/stats               Log a session (e.g. on net close) for a
                                    published net this source owns

  Admin — JSON API (ADMIN_TOKEN env var):
    GET  /admin/submissions        List submissions (filterable by status)
    GET  /admin/submissions/{id}   Get a single submission
    POST /admin/submissions/{id}/approve  Approve → publish the net
    POST /admin/submissions/{id}/reject   Reject the submission
    GET  /admin/keys               List API keys
    POST /admin/keys               Create a new API key
    DELETE /admin/keys/{id}        Revoke an API key
    GET  /admin/key-requests       List key requests (filterable by status)
    GET  /admin/key-requests/{id}  Get a single key request
    POST /admin/key-requests/{id}/approve  Approve a key request
    POST /admin/key-requests/{id}/reject   Reject a key request
    PATCH /admin/nets/{id}         Edit a published net directly
    DELETE /admin/nets/{id}        Retire (soft-delete) a net
    GET  /admin/nets/{id}/sessions List a net's raw logged sessions
    GET  /admin/nets/netcontrol-online-claims  Nets claiming Netcontrol-Online, unverified
    POST /admin/nets/{id}/verify-netcontrol-online   Verify the claim (shows the badge)
    POST /admin/nets/{id}/dismiss-netcontrol-online-claim  Reject the claim

  Admin — browser UI (session login, separate from ADMIN_TOKEN):
    GET  /admin/login              Login form
    POST /admin/login              Authenticate, sets session cookie
    POST /admin/logout             Clear session
    GET  /admin                    Dashboard: pending submissions, key requests,
                                    API keys, unverified Netcontrol-Online claims
    POST /admin/ui/submissions/{id}/approve   Approve a submission (from dashboard)
    POST /admin/ui/submissions/{id}/reject    Reject a submission (from dashboard)
    POST /admin/ui/key-requests/{id}/approve  Approve a key request (from dashboard)
    POST /admin/ui/key-requests/{id}/reject   Reject a key request (from dashboard)
    POST /admin/ui/keys/{id}/revoke           Revoke an API key (from dashboard)
    POST /admin/ui/nets/{id}/verify-netcontrol-online   Verify a claim (from dashboard)
    POST /admin/ui/nets/{id}/dismiss-netcontrol-online-claim  Reject a claim (from dashboard)
"""

import hashlib
import json
import os
import secrets
from datetime import datetime, timezone
from typing import Optional, List

import bcrypt
from fastapi import Depends, FastAPI, Form, HTTPException, Header, Query, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from starlette.middleware.sessions import SessionMiddleware

from database import get_db, init_db
from models import Net, NetSchedule, NetSession, ApiKey, Submission, SystemSetting, AdminUser, ApiKeyRequest

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

limiter = Limiter(key_func=get_remote_address)
app = FastAPI(
    title="Net Repository",
    description="A central directory of amateur radio and GMRS nets.",
    version="1.0.0",
)
app.state.limiter = limiter

if os.path.isdir("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")

templates = Jinja2Templates(directory="templates")

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")  # set in .env — required to use admin JSON endpoints

# Used for canonical URLs, sitemap.xml, and Open Graph tags. Falls back to the
# request's own URL if unset, but that can report the wrong scheme (http)
# behind a reverse proxy unless uvicorn is run with --proxy-headers — set
# this explicitly in production.
APP_BASE_URL = os.getenv("APP_BASE_URL", "").rstrip("/")

SESSION_SECRET_KEY = os.getenv("SESSION_SECRET_KEY", "")
SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "true").lower() != "false"

if not SESSION_SECRET_KEY:
    # Falls back to an ephemeral key so the app still boots and the admin
    # login UI still works — every session is just invalidated on restart.
    # Set SESSION_SECRET_KEY in .env to avoid that.
    SESSION_SECRET_KEY = secrets.token_hex(32)

app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET_KEY,
    same_site="lax",
    https_only=SESSION_COOKIE_SECURE,
    max_age=60 * 60 * 12,  # 12 hours
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def utcnow():
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    """
    Treats a naive datetime as UTC. SQLite doesn't preserve tzinfo through a
    DateTime(timezone=True) round-trip (values reload as naive once the ORM
    session expires them after a commit), so comparisons need this even
    though the app only ever deals in UTC.
    """
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def wants_html(request: Request) -> bool:
    """True when the client's Accept header prefers HTML over JSON (i.e. a browser)."""
    accept = request.headers.get("accept", "")
    return "text/html" in accept and "application/json" not in accept.split(",")[0]


def site_base_url(request: Request) -> str:
    """Absolute origin for this deployment — prefers APP_BASE_URL (see its definition above)."""
    return APP_BASE_URL or str(request.base_url).rstrip("/")


def seo_context(request: Request) -> dict:
    """Common template context for canonical URLs and Open Graph tags."""
    base = site_base_url(request)
    return {"site_base_url": base, "canonical_url": f"{base}{request.url.path}"}


@app.exception_handler(HTTPException)
async def html_aware_http_exception_handler(request: Request, exc: HTTPException):
    """Browsers get a friendly error page; API clients get the usual JSON body."""
    if wants_html(request):
        return templates.TemplateResponse(
            request, "error.html",
            {"status_code": exc.status_code, "detail": exc.detail, **seo_context(request)},
            status_code=exc.status_code,
            headers=exc.headers,
        )
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def html_aware_validation_exception_handler(request: Request, exc: RequestValidationError):
    if wants_html(request):
        return templates.TemplateResponse(
            request, "error.html",
            {"status_code": 422, "detail": "That request wasn't valid — check the values and try again.",
             **seo_context(request)},
            status_code=422,
        )
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(RateLimitExceeded)
async def html_aware_rate_limit_handler(request: Request, exc: RateLimitExceeded):
    if wants_html(request):
        return templates.TemplateResponse(
            request, "error.html",
            {"status_code": 429, "detail": "Too many requests — please slow down and try again shortly.",
             **seo_context(request)},
            status_code=429,
        )
    return _rate_limit_exceeded_handler(request, exc)


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def require_admin(authorization: str = Header(default="")):
    """Dependency: validates the admin Bearer token."""
    if not ADMIN_TOKEN:
        raise HTTPException(status_code=500, detail="ADMIN_TOKEN not configured on this server.")
    token = authorization.removeprefix("Bearer ").strip()
    if not secrets.compare_digest(token, ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail="Invalid admin token.")


def resolve_api_key(authorization: str, db: Session) -> ApiKey:
    """Validates an 'nr_' prefixed API key. Raises 401 on failure."""
    token = authorization.removeprefix("Bearer ").strip()
    if not token.startswith("nr_"):
        raise HTTPException(status_code=401, detail="Invalid API key format.")
    key_hash = sha256(token)
    api_key = db.query(ApiKey).filter_by(key_hash=key_hash, is_active=True).first()
    if not api_key:
        raise HTTPException(status_code=401, detail="Unknown or revoked API key.")
    api_key.last_used_at = utcnow()
    db.commit()
    return api_key


def hash_password(raw: str) -> str:
    return bcrypt.hashpw(raw.encode(), bcrypt.gensalt()).decode()


def verify_password(raw: str, hashed: str) -> bool:
    return bcrypt.checkpw(raw.encode(), hashed.encode())


def get_current_admin_username(request: Request) -> Optional[str]:
    """Returns the logged-in admin's username from the session cookie, or None."""
    return request.session.get("admin_username")


def issue_api_key(db: Session, name: str, contact_callsign: Optional[str], instance_url: Optional[str]) -> tuple[ApiKey, str]:
    """
    Creates a new API key. Returns (ApiKey row, raw token) — the raw token is
    never stored, only its SHA-256 hash, and must be shown to the caller
    exactly once.
    """
    raw = "nr_" + secrets.token_hex(32)
    key = ApiKey(
        name=name,
        key_hash=sha256(raw),
        contact_callsign=contact_callsign,
        instance_url=instance_url,
        is_active=True,
    )
    db.add(key)
    db.commit()
    db.refresh(key)
    return key, raw


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

class ScheduleIn(BaseModel):
    day_of_week: int = Field(..., ge=0, le=6, description="0=Monday, 6=Sunday")
    start_time: str = Field(..., pattern=r"^\d{2}:\d{2}$")
    timezone: str = Field(default="UTC", max_length=60)
    notes: Optional[str] = None


class ScheduleOut(BaseModel):
    id: int
    day_of_week: int
    start_time: str
    timezone: str
    notes: Optional[str]

    model_config = {"from_attributes": True}


class NetIn(BaseModel):
    name: str = Field(..., max_length=200)
    net_type: str = Field(default="ham", pattern=r"^(ham|gmrs)$")
    frequency: Optional[str] = Field(default=None, max_length=30)
    band: Optional[str] = Field(default=None, max_length=20)
    mode: Optional[str] = Field(default=None, max_length=20)
    ctcss_tone: Optional[str] = Field(default=None, max_length=10)
    dmr_talkgroup: Optional[str] = Field(default=None, max_length=20)
    description: Optional[str] = None
    region: Optional[str] = Field(default=None, max_length=200)
    state: Optional[str] = Field(default=None, max_length=50)
    country: str = Field(default="US", max_length=10)
    website: Optional[str] = Field(default=None, max_length=500)
    contact_callsign: Optional[str] = Field(default=None, max_length=12)
    is_ares: bool = False
    submitted_by_callsign: Optional[str] = Field(default=None, max_length=12)
    source_net_id: Optional[int] = None   # ID in the submitting system
    schedules: List[ScheduleIn] = []
    claims_netcontrol_online: bool = False  # self-reported; requires admin verification to display


class NetOut(BaseModel):
    id: int
    name: str
    net_type: str
    frequency: Optional[str]
    band: Optional[str]
    mode: Optional[str]
    ctcss_tone: Optional[str]
    dmr_talkgroup: Optional[str]
    description: Optional[str]
    region: Optional[str]
    state: Optional[str]
    country: str
    website: Optional[str]
    contact_callsign: Optional[str]
    is_ares: bool
    is_netcontrol_online: bool
    submitted_by_callsign: Optional[str]
    source: str
    source_instance_url: Optional[str]
    published_at: Optional[datetime]
    schedules: List[ScheduleOut] = []
    session_count: int
    avg_checkins: Optional[float]
    last_session_at: Optional[datetime]

    model_config = {"from_attributes": True}


class NetPatch(BaseModel):
    """Fields that an admin can update on a published net."""
    name: Optional[str] = Field(default=None, max_length=200)
    net_type: Optional[str] = Field(default=None, pattern=r"^(ham|gmrs)$")
    frequency: Optional[str] = Field(default=None, max_length=30)
    band: Optional[str] = Field(default=None, max_length=20)
    mode: Optional[str] = Field(default=None, max_length=20)
    ctcss_tone: Optional[str] = Field(default=None, max_length=10)
    dmr_talkgroup: Optional[str] = Field(default=None, max_length=20)
    description: Optional[str] = None
    region: Optional[str] = Field(default=None, max_length=200)
    state: Optional[str] = Field(default=None, max_length=50)
    country: Optional[str] = Field(default=None, max_length=10)
    website: Optional[str] = Field(default=None, max_length=500)
    contact_callsign: Optional[str] = Field(default=None, max_length=12)
    is_ares: Optional[bool] = None
    status: Optional[str] = Field(default=None, pattern=r"^(published|retired)$")


class SubmitResponse(BaseModel):
    submission_id: int
    message: str


class SubmissionOut(BaseModel):
    id: int
    net_id: Optional[int]
    status: str
    submitted_by_callsign: Optional[str]
    source_instance_url: Optional[str]
    source_net_id: Optional[int]
    moderator_notes: Optional[str]
    reviewed_by: Optional[str]
    reviewed_at: Optional[datetime]
    created_at: datetime
    submitted_payload: str

    model_config = {"from_attributes": True}


class ReviewAction(BaseModel):
    notes: Optional[str] = None  # optional moderator note
    reviewer: str = Field(..., max_length=50)  # admin callsign or identifier


class KeyOut(BaseModel):
    id: int
    name: str
    contact_callsign: Optional[str]
    instance_url: Optional[str]
    is_active: bool
    created_at: datetime
    last_used_at: Optional[datetime]

    model_config = {"from_attributes": True}


class KeyIn(BaseModel):
    name: str = Field(..., max_length=100)
    contact_callsign: Optional[str] = Field(default=None, max_length=12)
    instance_url: Optional[str] = Field(default=None, max_length=500)


class KeyCreated(BaseModel):
    id: int
    name: str
    api_key: str   # raw token — shown once only
    message: str


class KeyRequestIn(BaseModel):
    name: str = Field(..., max_length=100)
    contact_callsign: Optional[str] = Field(default=None, max_length=12)
    instance_url: Optional[str] = Field(default=None, max_length=500)
    request_notes: Optional[str] = Field(default=None, max_length=1000)


class KeyRequestCreated(BaseModel):
    request_id: int
    claim_token: str   # raw ticket — shown once only
    message: str


class KeyRequestOut(BaseModel):
    id: int
    name: str
    contact_callsign: Optional[str]
    instance_url: Optional[str]
    request_notes: Optional[str]
    requester_ip: Optional[str]
    status: str
    moderator_notes: Optional[str]
    reviewed_by: Optional[str]
    reviewed_at: Optional[datetime]
    claimed_at: Optional[datetime]
    api_key_id: Optional[int]
    created_at: datetime

    model_config = {"from_attributes": True}


class ClaimStatusOut(BaseModel):
    status: str
    message: str
    api_key: Optional[str] = None
    notes: Optional[str] = None


class NetSessionIn(BaseModel):
    source_net_id: int = Field(..., description="This net's ID in the submitting system")
    checkin_count: int = Field(..., ge=0)
    session_date: datetime = Field(..., description="When the net ran/closed")


class NetSessionCreated(BaseModel):
    id: int
    net_id: int
    message: str


class NetSessionOut(BaseModel):
    id: int
    session_date: datetime
    checkin_count: int
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

@app.on_event("startup")
def startup_event():
    init_db()


# ---------------------------------------------------------------------------
# Public endpoints
# ---------------------------------------------------------------------------

@app.get("/", tags=["public"])
def root(request: Request):
    if wants_html(request):
        return templates.TemplateResponse(request, "index.html", seo_context(request))
    return {
        "service": "Net Repository",
        "description": "A central directory of amateur radio and GMRS nets.",
        "docs": "/docs",
        "version": "1.0.0",
    }


@app.get("/nets", response_model=List[NetOut], tags=["public"])
@limiter.limit("60/minute")
def list_nets(
    request: Request,
    q: Optional[str] = Query(default=None, description="Search by name or description"),
    net_type: Optional[str] = Query(default=None, max_length=10),
    state: Optional[str] = Query(default=None, max_length=50),
    band: Optional[str] = Query(default=None, max_length=20),
    mode: Optional[str] = Query(default=None, max_length=20),
    is_ares: Optional[bool] = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """List published nets. Supports text search and filtering."""
    # Treat an empty string (e.g. a browser <select> "Any type" option, which
    # submits net_type=) the same as "no filter" rather than a validation error.
    net_type = net_type or None
    if net_type and net_type not in ("ham", "gmrs"):
        raise HTTPException(status_code=422, detail="net_type must be 'ham' or 'gmrs'.")

    query = db.query(Net).filter(Net.status == "published")

    if q:
        like = f"%{q}%"
        query = query.filter(
            Net.name.ilike(like) | Net.description.ilike(like) | Net.region.ilike(like)
        )
    if net_type:
        query = query.filter(Net.net_type == net_type)
    if state:
        query = query.filter(Net.state.ilike(state))
    if band:
        query = query.filter(Net.band.ilike(band))
    if mode:
        query = query.filter(Net.mode.ilike(mode))
    if is_ares is not None:
        query = query.filter(Net.is_ares == is_ares)

    nets = query.order_by(Net.name).offset(skip).limit(limit).all()
    if wants_html(request):
        return templates.TemplateResponse(request, "nets.html", {
            "nets": nets,
            "q": q,
            "net_type": net_type,
            "state": state,
            "band": band,
            **seo_context(request),
        })
    return [NetOut.model_validate(n) for n in nets]


# ---------------------------------------------------------------------------
# Public net submission form (no API key — for operators not running
# Netcontrol-Online). Registered before /nets/{net_id}: Starlette matches
# routes in registration order and {net_id}'s `int` type hint only validates
# after a route already matched (it isn't a path-level converter), so "new"
# would otherwise be captured by get_net() and 422 on the int conversion.
# ---------------------------------------------------------------------------

@app.get("/nets/new", tags=["public"], include_in_schema=False)
def new_net_form(request: Request):
    return templates.TemplateResponse(request, "net_submit_form.html", {
        "submitted": request.query_params.get("submitted") == "1",
        "error": None,
        "values": {},
        **seo_context(request),
    })


@app.post("/nets/new", tags=["public"], include_in_schema=False)
@limiter.limit("5/hour")
def create_net_submission(
    request: Request,
    name: str = Form(...),
    net_type: str = Form(default="ham"),
    frequency: str = Form(default=""),
    band: str = Form(default=""),
    mode: str = Form(default=""),
    ctcss_tone: str = Form(default=""),
    dmr_talkgroup: str = Form(default=""),
    description: str = Form(default=""),
    region: str = Form(default=""),
    state: str = Form(default=""),
    country: str = Form(default="US"),
    website: str = Form(default=""),
    contact_callsign: str = Form(default=""),
    submitted_by_callsign: str = Form(default=""),
    is_ares: bool = Form(default=False),
    day1: str = Form(default=""), time1: str = Form(default=""), tz1: str = Form(default="UTC"),
    day2: str = Form(default=""), time2: str = Form(default=""), tz2: str = Form(default="UTC"),
    day3: str = Form(default=""), time3: str = Form(default=""), tz3: str = Form(default="UTC"),
    website_confirm: str = Form(default=""),  # honeypot — hidden from real users via CSS/ARIA
    db: Session = Depends(get_db),
):
    """
    Public manual net submission — no API key needed. Enters the same
    moderation queue as an API submission (source ends up 'manual' on
    approval, since there's no source_instance_url). Never accepts a
    Netcontrol-Online claim — that's API-only, see NetIn.
    """
    form_values = {
        "name": name, "net_type": net_type, "frequency": frequency, "band": band,
        "mode": mode, "ctcss_tone": ctcss_tone, "dmr_talkgroup": dmr_talkgroup,
        "description": description, "region": region, "state": state, "country": country,
        "website": website, "contact_callsign": contact_callsign,
        "submitted_by_callsign": submitted_by_callsign, "is_ares": is_ares,
        "day1": day1, "time1": time1, "tz1": tz1,
        "day2": day2, "time2": time2, "tz2": tz2,
        "day3": day3, "time3": time3, "tz3": tz3,
    }

    if website_confirm.strip():
        # Honeypot tripped — behave exactly like success, but persist nothing,
        # so the bot doesn't learn what gave it away.
        return RedirectResponse("/nets/new?submitted=1", status_code=303)

    try:
        schedules = []
        for day, time_, tz in ((day1, time1, tz1), (day2, time2, tz2), (day3, time3, tz3)):
            if day and time_:
                schedules.append({"day_of_week": int(day), "start_time": time_, "timezone": tz or "UTC"})

        payload = NetIn(
            name=name,
            net_type=net_type,
            frequency=frequency or None,
            band=band or None,
            mode=mode or None,
            ctcss_tone=ctcss_tone or None,
            dmr_talkgroup=dmr_talkgroup or None,
            description=description or None,
            region=region or None,
            state=state or None,
            country=country or "US",
            website=website or None,
            contact_callsign=contact_callsign or None,
            submitted_by_callsign=submitted_by_callsign or None,
            is_ares=is_ares,
            schedules=schedules,
        )
    except (ValueError, ValidationError):
        return templates.TemplateResponse(
            request, "net_submit_form.html",
            {
                "submitted": False,
                "error": "Please check the highlighted fields and try again.",
                "values": form_values,
                **seo_context(request),
            },
            status_code=422,
        )

    submission = Submission(
        submitted_payload=payload.model_dump_json(),
        submitted_by_callsign=payload.submitted_by_callsign,
        status="pending",
    )
    db.add(submission)
    db.commit()

    return RedirectResponse("/nets/new?submitted=1", status_code=303)


@app.get("/nets/{net_id}", response_model=NetOut, tags=["public"])
@limiter.limit("60/minute")
def get_net(request: Request, net_id: int, db: Session = Depends(get_db)):
    """Get a single published net by ID."""
    net = db.query(Net).filter_by(id=net_id, status="published").first()
    if not net:
        raise HTTPException(status_code=404, detail="Net not found.")
    if wants_html(request):
        return templates.TemplateResponse(request, "net_detail.html", {
            "net": net,
            **seo_context(request),
        })
    return NetOut.model_validate(net)


# Alias for convenience
@app.get("/directory", response_model=List[NetOut], tags=["public"])
@limiter.limit("60/minute")
def directory(request: Request, db: Session = Depends(get_db)):
    """Public net directory — returns all published nets ordered by name."""
    nets = db.query(Net).filter_by(status="published").order_by(Net.name).all()
    return [NetOut.model_validate(n) for n in nets]


@app.get("/robots.txt", include_in_schema=False)
def robots_txt(request: Request):
    base = site_base_url(request)
    content = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /docs\n"
        "Disallow: /redoc\n"
        "\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(content=content, media_type="text/plain")


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml(request: Request, db: Session = Depends(get_db)):
    base = site_base_url(request)
    nets = db.query(Net).filter_by(status="published").order_by(Net.id).all()

    # (loc, lastmod, changefreq, priority) — loc/lastmod are built only from
    # the base URL, integer IDs, and ISO dates, so no escaping is needed.
    entries = [
        (f"{base}/", None, "weekly", "1.0"),
        (f"{base}/nets", None, "daily", "0.9"),
        (f"{base}/nets/new", None, "monthly", "0.5"),
    ]
    for net in nets:
        lastmod = net.updated_at or net.published_at or net.created_at
        entries.append((f"{base}/nets/{net.id}", lastmod.date().isoformat(), "weekly", "0.6"))

    url_blocks = []
    for loc, lastmod, changefreq, priority in entries:
        lastmod_tag = f"    <lastmod>{lastmod}</lastmod>\n" if lastmod else ""
        url_blocks.append(
            f"  <url>\n    <loc>{loc}</loc>\n{lastmod_tag}"
            f"    <changefreq>{changefreq}</changefreq>\n"
            f"    <priority>{priority}</priority>\n  </url>"
        )

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(url_blocks) +
        "\n</urlset>"
    )
    return Response(content=xml, media_type="application/xml")


# ---------------------------------------------------------------------------
# Submission endpoint (API key required)
# ---------------------------------------------------------------------------

@app.post("/nets/submit", response_model=SubmitResponse, status_code=202, tags=["submit"])
@limiter.limit("10/minute")
def submit_net(
    request: Request,
    payload: NetIn,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
):
    """
    Submit a net for moderation, or — if this instance already has a
    published net here with the same source_net_id — update it directly.
    Requires an 'nr_' prefixed API key in the Authorization: Bearer header.

    A first-time submission enters a pending queue and is reviewed before
    being published. Updates to an already-published net from the same
    source are trusted (the API key already proves the source's identity
    and this exact net was approved once already) and applied immediately,
    with no re-review needed.
    """
    api_key = resolve_api_key(authorization, db)

    if api_key.instance_url and payload.source_net_id:
        existing_net = db.query(Net).filter_by(
            source_instance_url=api_key.instance_url,
            source_net_id=payload.source_net_id,
            status="published",
        ).first()
        if existing_net:
            snapshot = payload.model_dump_json()
            apply_net_update(db, existing_net, json.loads(snapshot))
            audit_entry = Submission(
                submitted_payload=snapshot,
                submitted_by_callsign=payload.submitted_by_callsign,
                source_instance_url=api_key.instance_url,
                source_net_id=payload.source_net_id,
                api_key_id=api_key.id,
                status="approved",
                net_id=existing_net.id,
                reviewed_by="auto (source update)",
                reviewed_at=utcnow(),
            )
            db.add(audit_entry)
            db.commit()
            db.refresh(audit_entry)
            return SubmitResponse(
                submission_id=audit_entry.id,
                message=f"Existing net updated (net id={existing_net.id}). No new moderation needed.",
            )

        existing_sub = db.query(Submission).filter_by(
            source_instance_url=api_key.instance_url,
            source_net_id=payload.source_net_id,
            status="pending",
        ).first()
        if existing_sub:
            existing_sub.submitted_payload = payload.model_dump_json()
            existing_sub.submitted_by_callsign = payload.submitted_by_callsign
            db.commit()
            return SubmitResponse(
                submission_id=existing_sub.id,
                message=f"Updated the pending submission (id={existing_sub.id}) still awaiting moderation.",
            )

    snapshot = payload.model_dump_json()

    submission = Submission(
        submitted_payload=snapshot,
        submitted_by_callsign=payload.submitted_by_callsign,
        source_instance_url=api_key.instance_url,
        source_net_id=payload.source_net_id,
        api_key_id=api_key.id,
        status="pending",
    )
    db.add(submission)
    db.commit()
    db.refresh(submission)

    return SubmitResponse(
        submission_id=submission.id,
        message="Submission received and queued for moderation.",
    )


@app.post("/nets/stats", response_model=NetSessionCreated, status_code=201, tags=["submit"])
@limiter.limit("30/minute")
def submit_net_session(
    request: Request,
    payload: NetSessionIn,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
):
    """
    Log a net session (e.g. when a net closes) against an already-published
    net from this source. Requires an 'nr_' prefixed API key — the same trust
    as /nets/submit, so no moderation is needed for stats.

    Matches the net the same way /nets/submit does: by this API key's
    instance_url + source_net_id.
    """
    api_key = resolve_api_key(authorization, db)

    net = db.query(Net).filter_by(
        source_instance_url=api_key.instance_url,
        source_net_id=payload.source_net_id,
        status="published",
    ).first()
    if not net:
        raise HTTPException(
            status_code=404,
            detail="No published net found from this source with that source_net_id.",
        )

    session = NetSession(
        net_id=net.id,
        session_date=payload.session_date,
        checkin_count=payload.checkin_count,
        api_key_id=api_key.id,
    )
    db.add(session)

    net.session_count += 1
    net.total_checkins += payload.checkin_count
    if net.last_session_at is None or ensure_utc(payload.session_date) > ensure_utc(net.last_session_at):
        net.last_session_at = payload.session_date

    db.commit()
    db.refresh(session)

    return NetSessionCreated(
        id=session.id,
        net_id=net.id,
        message="Session logged.",
    )


# ---------------------------------------------------------------------------
# API key requests (public request + claim-ticket polling)
# ---------------------------------------------------------------------------

@app.post("/keys/request", response_model=KeyRequestCreated, status_code=201, tags=["key-requests"])
@limiter.limit("5/hour")
def request_key(request: Request, body: KeyRequestIn, db: Session = Depends(get_db)):
    """
    Request an API key. Enters a pending queue for admin review.

    Returns a claim token ONCE — store it securely. Poll GET /keys/request/status
    with it (as a Bearer token) to check status and, once approved, retrieve the
    issued API key.
    """
    raw_ticket = "nrc_" + secrets.token_hex(32)
    req = ApiKeyRequest(
        name=body.name,
        contact_callsign=body.contact_callsign,
        instance_url=body.instance_url,
        request_notes=body.request_notes,
        requester_ip=get_remote_address(request),
        claim_token_hash=sha256(raw_ticket),
        status="pending",
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    return KeyRequestCreated(
        request_id=req.id,
        claim_token=raw_ticket,
        message="Store this claim token securely — it will not be shown again. "
                "Poll GET /keys/request/status with it to check on your request.",
    )


@app.get("/keys/request/status", response_model=ClaimStatusOut, tags=["key-requests"])
@limiter.limit("20/minute")
def key_request_status(
    request: Request,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
):
    """
    Poll the status of a key request using its claim token (Authorization: Bearer).

    Once approved, this endpoint issues the actual API key and returns it
    exactly once — the next poll will report 'claimed' with no key.
    """
    token = authorization.removeprefix("Bearer ").strip()
    req = db.query(ApiKeyRequest).filter_by(claim_token_hash=sha256(token)).first()
    if not req:
        raise HTTPException(status_code=404, detail="Unknown or expired claim ticket.")

    if req.status == "pending":
        return ClaimStatusOut(status="pending", message="Your request is awaiting admin review.")

    if req.status == "rejected":
        return ClaimStatusOut(status="rejected", message="Your request was rejected.", notes=req.moderator_notes)

    if req.status == "claimed":
        return ClaimStatusOut(
            status="claimed",
            message="This key was already issued and shown once. If it was lost, submit a new request.",
        )

    # status == "approved": atomically claim it, racing safely against concurrent pollers
    claimed = (
        db.query(ApiKeyRequest)
        .filter(
            ApiKeyRequest.id == req.id,
            ApiKeyRequest.status == "approved",
            ApiKeyRequest.claimed_at.is_(None),
        )
        .update({"status": "claimed", "claimed_at": utcnow()}, synchronize_session=False)
    )
    db.commit()
    if claimed == 0:
        # Lost the race to another poller — re-fetch and report current state, no key.
        db.refresh(req)
        return ClaimStatusOut(
            status="claimed",
            message="This key was already issued and shown once. If it was lost, submit a new request.",
        )

    key, raw = issue_api_key(db, req.name, req.contact_callsign, req.instance_url)
    req.api_key_id = key.id
    db.commit()
    return ClaimStatusOut(
        status="claimed",
        api_key=raw,
        message="Store this key securely — it will not be shown again.",
    )


# ---------------------------------------------------------------------------
# Admin endpoints
# ---------------------------------------------------------------------------

@app.get("/admin/submissions", response_model=List[SubmissionOut], tags=["admin"])
def admin_list_submissions(
    status: Optional[str] = Query(default="pending",
                                   pattern=r"^(pending|approved|rejected|duplicate)$"),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """List submissions, defaulting to pending ones."""
    query = db.query(Submission)
    if status:
        query = query.filter(Submission.status == status)
    subs = query.order_by(Submission.created_at.desc()).offset(skip).limit(limit).all()
    return [SubmissionOut.model_validate(s) for s in subs]


@app.get("/admin/submissions/{submission_id}", response_model=SubmissionOut, tags=["admin"])
def admin_get_submission(
    submission_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    sub = db.query(Submission).filter_by(id=submission_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found.")
    return SubmissionOut.model_validate(sub)


# Payload fields that come from the Submission/ApiKey record rather than the
# submitted NetIn body itself — excluded when mapping a payload onto a Net.
_SUBMISSION_OVERRIDE_FIELDS = {"schedules", "source", "source_instance_url", "source_net_id"}


def apply_net_update(db: Session, net: Net, data: dict) -> None:
    """
    Applies a resubmitted payload's fields onto an already-published Net,
    in place — used when a source updates a net it already published here.
    Replaces the net's schedules wholesale with the new set.
    """
    schedules_data = data.pop("schedules", [])
    for k, v in data.items():
        if hasattr(Net, k) and k not in _SUBMISSION_OVERRIDE_FIELDS:
            setattr(net, k, v)

    # Self-reported claim only — never touches the admin-verified is_netcontrol_online.
    net.netcontrol_online_claimed = data.get("claims_netcontrol_online", False)

    # Explicit delete-then-flush-then-insert: reassigning net.schedules and
    # relying on the ORM's cascade ordering can insert a new row before the
    # old one is deleted, tripping the (net_id, day_of_week, start_time,
    # timezone) unique constraint when a schedule is unchanged.
    db.query(NetSchedule).filter_by(net_id=net.id).delete()
    db.flush()
    for s in schedules_data:
        db.add(NetSchedule(
            net_id=net.id,
            day_of_week=s["day_of_week"],
            start_time=s["start_time"],
            timezone=s.get("timezone", "UTC"),
            notes=s.get("notes"),
        ))


def approve_submission(db: Session, sub: Submission, reviewer: str, notes: Optional[str]) -> Net:
    """
    Publishes a net from a pending submission's payload. Shared by the JSON
    admin API and the dashboard approve button. Raises 409 if not pending.
    """
    if sub.status != "pending":
        raise HTTPException(status_code=409, detail=f"Submission is already '{sub.status}'.")

    data = json.loads(sub.submitted_payload)
    schedules_data = data.pop("schedules", [])

    now = utcnow()

    net = Net(
        **{k: v for k, v in data.items() if hasattr(Net, k) and k not in _SUBMISSION_OVERRIDE_FIELDS},
        source="netcontrol_online" if sub.source_instance_url else "manual",
        source_instance_url=sub.source_instance_url,
        source_net_id=sub.source_net_id,
        status="published",
        reviewed_by=reviewer,
        reviewed_at=now,
        published_at=now,
    )
    # Self-reported claim only — never touches the admin-verified is_netcontrol_online.
    net.netcontrol_online_claimed = data.get("claims_netcontrol_online", False)

    db.add(net)
    db.flush()

    for s in schedules_data:
        schedule = NetSchedule(
            net_id=net.id,
            day_of_week=s["day_of_week"],
            start_time=s["start_time"],
            timezone=s.get("timezone", "UTC"),
            notes=s.get("notes"),
        )
        db.add(schedule)

    sub.status = "approved"
    sub.net_id = net.id
    sub.moderator_notes = notes
    sub.reviewed_by = reviewer
    sub.reviewed_at = now

    db.commit()
    return net


def reject_submission(db: Session, sub: Submission, reviewer: str, notes: Optional[str]) -> None:
    """Rejects a pending submission. Shared by the JSON admin API and the dashboard reject button."""
    if sub.status != "pending":
        raise HTTPException(status_code=409, detail=f"Submission is already '{sub.status}'.")

    sub.status = "rejected"
    sub.moderator_notes = notes
    sub.reviewed_by = reviewer
    sub.reviewed_at = utcnow()
    db.commit()


@app.post("/admin/submissions/{submission_id}/approve", tags=["admin"])
def admin_approve_submission(
    submission_id: int,
    action: ReviewAction,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """
    Approve a pending submission.  Creates (or updates) a Net record from the
    submitted payload and marks it published.
    """
    sub = db.query(Submission).filter_by(id=submission_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found.")
    net = approve_submission(db, sub, action.reviewer, action.notes)
    return {"message": f"Net '{net.name}' published (id={net.id})."}


@app.post("/admin/submissions/{submission_id}/reject", tags=["admin"])
def admin_reject_submission(
    submission_id: int,
    action: ReviewAction,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """Reject a pending submission."""
    sub = db.query(Submission).filter_by(id=submission_id).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Submission not found.")
    reject_submission(db, sub, action.reviewer, action.notes)
    return {"message": "Submission rejected."}


@app.patch("/admin/nets/{net_id}", response_model=NetOut, tags=["admin"])
def admin_patch_net(
    net_id: int,
    patch: NetPatch,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """Edit a published net's metadata directly."""
    net = db.query(Net).filter_by(id=net_id).first()
    if not net:
        raise HTTPException(status_code=404, detail="Net not found.")

    for field, value in patch.model_dump(exclude_none=True).items():
        setattr(net, field, value)

    db.commit()
    db.refresh(net)
    return NetOut.model_validate(net)


@app.delete("/admin/nets/{net_id}", tags=["admin"])
def admin_retire_net(
    net_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """Soft-delete (retire) a net — sets status to 'retired', keeps the record."""
    net = db.query(Net).filter_by(id=net_id).first()
    if not net:
        raise HTTPException(status_code=404, detail="Net not found.")
    net.status = "retired"
    db.commit()
    return {"message": f"Net '{net.name}' (id={net_id}) retired."}


@app.get("/admin/nets/{net_id}/sessions", response_model=List[NetSessionOut], tags=["admin"])
def admin_list_net_sessions(
    net_id: int,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """List the raw logged sessions behind a net's aggregate stats."""
    net = db.query(Net).filter_by(id=net_id).first()
    if not net:
        raise HTTPException(status_code=404, detail="Net not found.")
    sessions = (
        db.query(NetSession)
        .filter_by(net_id=net_id)
        .order_by(NetSession.session_date.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [NetSessionOut.model_validate(s) for s in sessions]


@app.get("/admin/nets/netcontrol-online-claims", response_model=List[NetOut], tags=["admin"])
def admin_list_netcontrol_online_claims(
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """Published nets that claim Netcontrol-Online but haven't been verified yet."""
    nets = (
        db.query(Net)
        .filter_by(status="published", netcontrol_online_claimed=True, is_netcontrol_online=False)
        .order_by(Net.name)
        .all()
    )
    return [NetOut.model_validate(n) for n in nets]


@app.post("/admin/nets/{net_id}/verify-netcontrol-online", tags=["admin"])
def admin_verify_netcontrol_online(
    net_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """Verify a net's Netcontrol-Online claim — this is what makes the badge show publicly."""
    net = db.query(Net).filter_by(id=net_id).first()
    if not net:
        raise HTTPException(status_code=404, detail="Net not found.")
    net.is_netcontrol_online = True
    db.commit()
    return {"message": f"Net '{net.name}' (id={net_id}) verified as Netcontrol-Online."}


@app.post("/admin/nets/{net_id}/dismiss-netcontrol-online-claim", tags=["admin"])
def admin_dismiss_netcontrol_online_claim(
    net_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """Reject a Netcontrol-Online claim (e.g. mistaken or stale) — clears both flags."""
    net = db.query(Net).filter_by(id=net_id).first()
    if not net:
        raise HTTPException(status_code=404, detail="Net not found.")
    net.netcontrol_online_claimed = False
    net.is_netcontrol_online = False
    db.commit()
    return {"message": f"Netcontrol-Online claim dismissed for net '{net.name}' (id={net_id})."}


# ---------------------------------------------------------------------------
# Admin — API key management
# ---------------------------------------------------------------------------

@app.get("/admin/keys", response_model=List[KeyOut], tags=["admin"])
def admin_list_keys(
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    keys = db.query(ApiKey).order_by(ApiKey.created_at.desc()).all()
    return [KeyOut.model_validate(k) for k in keys]


@app.post("/admin/keys", response_model=KeyCreated, status_code=201, tags=["admin"])
def admin_create_key(
    body: KeyIn,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """
    Create a new API key.  The raw token is returned ONCE — store it securely.
    Token format: nr_<32 random hex bytes>
    """
    key, raw = issue_api_key(db, body.name, body.contact_callsign, body.instance_url)
    return KeyCreated(
        id=key.id,
        name=key.name,
        api_key=raw,
        message="Store this key securely — it will not be shown again.",
    )


@app.delete("/admin/keys/{key_id}", tags=["admin"])
def admin_revoke_key(
    key_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """Revoke an API key (soft — sets is_active=False)."""
    key = db.query(ApiKey).filter_by(id=key_id).first()
    if not key:
        raise HTTPException(status_code=404, detail="API key not found.")
    key.is_active = False
    db.commit()
    return {"message": f"Key '{key.name}' (id={key_id}) revoked."}


# ---------------------------------------------------------------------------
# Admin — API key requests (JSON API, ADMIN_TOKEN)
# ---------------------------------------------------------------------------

@app.get("/admin/key-requests", response_model=List[KeyRequestOut], tags=["admin"])
def admin_list_key_requests(
    status: Optional[str] = Query(default="pending",
                                   pattern=r"^(pending|approved|rejected|claimed)$"),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """List API key requests, defaulting to pending ones."""
    query = db.query(ApiKeyRequest)
    if status:
        query = query.filter(ApiKeyRequest.status == status)
    reqs = query.order_by(ApiKeyRequest.created_at.desc()).offset(skip).limit(limit).all()
    return [KeyRequestOut.model_validate(r) for r in reqs]


@app.get("/admin/key-requests/{request_id}", response_model=KeyRequestOut, tags=["admin"])
def admin_get_key_request(
    request_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    req = db.query(ApiKeyRequest).filter_by(id=request_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="Key request not found.")
    return KeyRequestOut.model_validate(req)


@app.post("/admin/key-requests/{request_id}/approve", tags=["admin"])
def admin_approve_key_request(
    request_id: int,
    action: ReviewAction,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """
    Approve a pending key request. Does NOT issue the API key — the key is
    generated lazily when the requester polls GET /keys/request/status.
    """
    req = db.query(ApiKeyRequest).filter_by(id=request_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="Key request not found.")
    if req.status != "pending":
        raise HTTPException(status_code=409, detail=f"Key request is already '{req.status}'.")

    req.status = "approved"
    req.moderator_notes = action.notes
    req.reviewed_by = action.reviewer
    req.reviewed_at = utcnow()
    db.commit()
    return {"message": f"Key request '{req.name}' (id={req.id}) approved."}


@app.post("/admin/key-requests/{request_id}/reject", tags=["admin"])
def admin_reject_key_request(
    request_id: int,
    action: ReviewAction,
    db: Session = Depends(get_db),
    _: None = Depends(require_admin),
):
    """Reject a pending key request."""
    req = db.query(ApiKeyRequest).filter_by(id=request_id).first()
    if not req:
        raise HTTPException(status_code=404, detail="Key request not found.")
    if req.status != "pending":
        raise HTTPException(status_code=409, detail=f"Key request is already '{req.status}'.")

    req.status = "rejected"
    req.moderator_notes = action.notes
    req.reviewed_by = action.reviewer
    req.reviewed_at = utcnow()
    db.commit()
    return {"message": f"Key request '{req.name}' (id={req.id}) rejected."}


# ---------------------------------------------------------------------------
# Admin — browser UI (session login, separate from ADMIN_TOKEN)
# ---------------------------------------------------------------------------

@app.get("/admin/login", tags=["admin-ui"])
def admin_login_form(request: Request):
    if get_current_admin_username(request):
        return RedirectResponse("/admin", status_code=303)
    return templates.TemplateResponse(request, "admin_login.html", {"error": None, **seo_context(request)})


@app.post("/admin/login", tags=["admin-ui"])
@limiter.limit("10/minute")
def admin_login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    user = db.query(AdminUser).filter_by(username=username, is_active=True).first()
    if not user or not verify_password(password, user.password_hash):
        return templates.TemplateResponse(
            request, "admin_login.html",
            {"error": "Invalid username or password.", **seo_context(request)},
            status_code=401,
        )
    user.last_login_at = utcnow()
    db.commit()
    request.session["admin_username"] = user.username
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/logout", tags=["admin-ui"])
def admin_logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin/login", status_code=303)


@app.get("/admin", tags=["admin-ui"])
def admin_dashboard(request: Request, db: Session = Depends(get_db)):
    username = get_current_admin_username(request)
    if not username:
        return RedirectResponse("/admin/login", status_code=303)
    reqs = (
        db.query(ApiKeyRequest)
        .filter_by(status="pending")
        .order_by(ApiKeyRequest.created_at.asc())
        .all()
    )
    keys = db.query(ApiKey).order_by(ApiKey.created_at.desc()).all()
    pending_subs = (
        db.query(Submission)
        .filter_by(status="pending")
        .order_by(Submission.created_at.asc())
        .all()
    )
    submissions = [{"sub": sub, "payload": json.loads(sub.submitted_payload)} for sub in pending_subs]
    nco_claims = (
        db.query(Net)
        .filter_by(status="published", netcontrol_online_claimed=True, is_netcontrol_online=False)
        .order_by(Net.name)
        .all()
    )
    return templates.TemplateResponse(request, "admin_dashboard.html", {
        "username": username,
        "requests": reqs,
        "keys": keys,
        "submissions": submissions,
        "nco_claims": nco_claims,
        **seo_context(request),
    })


@app.post("/admin/ui/key-requests/{request_id}/approve", tags=["admin-ui"])
def admin_ui_approve_key_request(
    request: Request,
    request_id: int,
    notes: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
):
    username = get_current_admin_username(request)
    if not username:
        return RedirectResponse("/admin/login", status_code=303)
    req = db.query(ApiKeyRequest).filter_by(id=request_id).first()
    if req and req.status == "pending":
        req.status = "approved"
        req.moderator_notes = notes
        req.reviewed_by = username
        req.reviewed_at = utcnow()
        db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/ui/key-requests/{request_id}/reject", tags=["admin-ui"])
def admin_ui_reject_key_request(
    request: Request,
    request_id: int,
    notes: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
):
    username = get_current_admin_username(request)
    if not username:
        return RedirectResponse("/admin/login", status_code=303)
    req = db.query(ApiKeyRequest).filter_by(id=request_id).first()
    if req and req.status == "pending":
        req.status = "rejected"
        req.moderator_notes = notes
        req.reviewed_by = username
        req.reviewed_at = utcnow()
        db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/ui/keys/{key_id}/revoke", tags=["admin-ui"])
def admin_ui_revoke_key(request: Request, key_id: int, db: Session = Depends(get_db)):
    username = get_current_admin_username(request)
    if not username:
        return RedirectResponse("/admin/login", status_code=303)
    key = db.query(ApiKey).filter_by(id=key_id).first()
    if key:
        key.is_active = False
        db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/ui/nets/{net_id}/verify-netcontrol-online", tags=["admin-ui"])
def admin_ui_verify_netcontrol_online(request: Request, net_id: int, db: Session = Depends(get_db)):
    username = get_current_admin_username(request)
    if not username:
        return RedirectResponse("/admin/login", status_code=303)
    net = db.query(Net).filter_by(id=net_id).first()
    if net:
        net.is_netcontrol_online = True
        db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/ui/nets/{net_id}/dismiss-netcontrol-online-claim", tags=["admin-ui"])
def admin_ui_dismiss_netcontrol_online_claim(request: Request, net_id: int, db: Session = Depends(get_db)):
    username = get_current_admin_username(request)
    if not username:
        return RedirectResponse("/admin/login", status_code=303)
    net = db.query(Net).filter_by(id=net_id).first()
    if net:
        net.netcontrol_online_claimed = False
        net.is_netcontrol_online = False
        db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/ui/submissions/{submission_id}/approve", tags=["admin-ui"])
def admin_ui_approve_submission(
    request: Request,
    submission_id: int,
    notes: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
):
    username = get_current_admin_username(request)
    if not username:
        return RedirectResponse("/admin/login", status_code=303)
    sub = db.query(Submission).filter_by(id=submission_id).first()
    if sub and sub.status == "pending":
        approve_submission(db, sub, username, notes)
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/ui/submissions/{submission_id}/reject", tags=["admin-ui"])
def admin_ui_reject_submission(
    request: Request,
    submission_id: int,
    notes: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
):
    username = get_current_admin_username(request)
    if not username:
        return RedirectResponse("/admin/login", status_code=303)
    sub = db.query(Submission).filter_by(id=submission_id).first()
    if sub and sub.status == "pending":
        reject_submission(db, sub, username, notes)
    return RedirectResponse("/admin", status_code=303)
