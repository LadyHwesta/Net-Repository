"""
Net Repository — FastAPI application
A central, community-maintained directory of amateur radio and GMRS nets.

Endpoints:
  Public (no auth):
    GET  /                         Landing / health check
    GET  /nets                     Search / list published nets
    GET  /nets/{id}                Get a single published net
    GET  /directory                Public directory (same as GET /nets, HTML-friendly alias)

  Submitter (API key required, prefix 'nr_'):
    POST /nets/submit              Submit a net for moderation

  Admin (ADMIN_TOKEN env var):
    GET  /admin/submissions        List submissions (filterable by status)
    GET  /admin/submissions/{id}   Get a single submission
    POST /admin/submissions/{id}/approve  Approve → publish the net
    POST /admin/submissions/{id}/reject   Reject the submission
    GET  /admin/keys               List API keys
    POST /admin/keys               Create a new API key
    DELETE /admin/keys/{id}        Revoke an API key
    PATCH /admin/nets/{id}         Edit a published net directly
    DELETE /admin/nets/{id}        Retire (soft-delete) a net
"""

import hashlib
import json
import os
import secrets
from datetime import datetime, timezone
from typing import Optional, List

from fastapi import Depends, FastAPI, HTTPException, Header, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from database import get_db, init_db
from models import Net, NetSchedule, ApiKey, Submission, SystemSetting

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
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

if os.path.isdir("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")

templates = Jinja2Templates(directory="templates")

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")  # set in .env — required to use admin endpoints


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def utcnow():
    return datetime.now(timezone.utc)


def wants_html(request: Request) -> bool:
    """True when the client's Accept header prefers HTML over JSON (i.e. a browser)."""
    accept = request.headers.get("accept", "")
    return "text/html" in accept and "application/json" not in accept.split(",")[0]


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
    submitted_by_callsign: Optional[str]
    source: str
    source_instance_url: Optional[str]
    published_at: Optional[datetime]
    schedules: List[ScheduleOut] = []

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
        return templates.TemplateResponse(request, "index.html", {})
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
    net_type: Optional[str] = Query(default=None, pattern=r"^(ham|gmrs)$"),
    state: Optional[str] = Query(default=None, max_length=50),
    band: Optional[str] = Query(default=None, max_length=20),
    mode: Optional[str] = Query(default=None, max_length=20),
    is_ares: Optional[bool] = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """List published nets. Supports text search and filtering."""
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
        })
    return [NetOut.model_validate(n) for n in nets]


@app.get("/nets/{net_id}", response_model=NetOut, tags=["public"])
@limiter.limit("60/minute")
def get_net(request: Request, net_id: int, db: Session = Depends(get_db)):
    """Get a single published net by ID."""
    net = db.query(Net).filter_by(id=net_id, status="published").first()
    if not net:
        raise HTTPException(status_code=404, detail="Net not found.")
    return NetOut.model_validate(net)


# Alias for convenience
@app.get("/directory", response_model=List[NetOut], tags=["public"])
@limiter.limit("60/minute")
def directory(request: Request, db: Session = Depends(get_db)):
    """Public net directory — returns all published nets ordered by name."""
    nets = db.query(Net).filter_by(status="published").order_by(Net.name).all()
    return [NetOut.model_validate(n) for n in nets]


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
    Submit a net for moderation.  Requires an 'nr_' prefixed API key in the
    Authorization: Bearer header.

    Returns 202 Accepted.  The submission enters a pending queue and is
    reviewed before being published.
    """
    api_key = resolve_api_key(authorization, db)

    # Check for an existing net or pending submission from the same source to avoid duplicates
    if api_key.instance_url and payload.source_net_id:
        existing_net = db.query(Net).filter_by(
            source_instance_url=api_key.instance_url,
            source_net_id=payload.source_net_id,
        ).filter(Net.status.in_(["published", "pending"])).first()
        if existing_net:
            return SubmitResponse(
                submission_id=0,
                message=f"A net from this source with source_net_id={payload.source_net_id} "
                        f"already exists (net id={existing_net.id}, status={existing_net.status}). "
                        "No duplicate created.",
            )
        existing_sub = db.query(Submission).filter_by(
            source_instance_url=api_key.instance_url,
            source_net_id=payload.source_net_id,
            status="pending",
        ).first()
        if existing_sub:
            return SubmitResponse(
                submission_id=0,
                message=f"A pending submission from this source with source_net_id={payload.source_net_id} "
                        f"already exists (submission id={existing_sub.id}). "
                        "No duplicate created.",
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
    if sub.status != "pending":
        raise HTTPException(status_code=409, detail=f"Submission is already '{sub.status}'.")

    data = json.loads(sub.submitted_payload)
    schedules_data = data.pop("schedules", [])

    now = utcnow()

    # These fields are set from the Submission record rather than the payload,
    # so exclude them from the dict splat to avoid duplicate keyword arguments.
    _override_fields = {"schedules", "source", "source_instance_url", "source_net_id"}

    net = Net(
        **{k: v for k, v in data.items() if hasattr(Net, k) and k not in _override_fields},
        source="ham_net_tracker" if sub.source_instance_url else "manual",
        source_instance_url=sub.source_instance_url,
        source_net_id=sub.source_net_id,
        status="published",
        reviewed_by=action.reviewer,
        reviewed_at=now,
        published_at=now,
    )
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
    sub.moderator_notes = action.notes
    sub.reviewed_by = action.reviewer
    sub.reviewed_at = now

    db.commit()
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
    if sub.status != "pending":
        raise HTTPException(status_code=409, detail=f"Submission is already '{sub.status}'.")

    now = utcnow()
    sub.status = "rejected"
    sub.moderator_notes = action.notes
    sub.reviewed_by = action.reviewer
    sub.reviewed_at = now
    db.commit()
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
    raw = "nr_" + secrets.token_hex(32)
    key = ApiKey(
        name=body.name,
        key_hash=sha256(raw),
        contact_callsign=body.contact_callsign,
        instance_url=body.instance_url,
        is_active=True,
    )
    db.add(key)
    db.commit()
    db.refresh(key)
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
