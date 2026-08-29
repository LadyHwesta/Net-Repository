"""
SQLAlchemy models for Net Repository
A central, community-maintained directory of amateur radio and GMRS nets.
"""

from datetime import datetime, timezone
from sqlalchemy import (
    Column, Integer, String, DateTime, Text, Boolean, UniqueConstraint, ForeignKey
)
from sqlalchemy.orm import relationship, declarative_base

Base = declarative_base()


def utcnow():
    return datetime.now(timezone.utc)


class Net(Base):
    """
    A community-submitted amateur radio or GMRS net entry.
    Moderated before publication; status tracks the review lifecycle.
    """
    __tablename__ = "nets"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(200), nullable=False, index=True)
    net_type = Column(String(10), nullable=False, default="ham")   # 'ham' | 'gmrs'
    frequency = Column(String(30), nullable=True)                  # e.g. "146.520 MHz"
    band = Column(String(20), nullable=True)                       # e.g. "2m", "70cm", "HF", "GMRS"
    mode = Column(String(20), nullable=True)                       # e.g. "FM", "SSB", "DMR", "P25", "C4FM"
    ctcss_tone = Column(String(10), nullable=True)                 # PL/CTCSS tone, e.g. "100.0"
    dmr_talkgroup = Column(String(20), nullable=True)
    description = Column(Text, nullable=True)
    region = Column(String(200), nullable=True)                    # free-form geographic area, e.g. "Pacific Northwest"
    state = Column(String(50), nullable=True)                      # US state or territory
    country = Column(String(10), nullable=False, default="US")     # ISO 3166-1 alpha-2
    website = Column(String(500), nullable=True)                   # net or club website
    contact_callsign = Column(String(12), nullable=True)           # net manager / point of contact
    is_ares = Column(Boolean, default=False, nullable=False)       # ARES/ACES affiliated

    # Netcontrol-Online integration flag: self-reported via an API submission
    # (netcontrol_online_claimed), but only shown publicly once an admin
    # verifies it (is_netcontrol_online). Never settable from a submitted
    # payload directly — see approve_submission/apply_net_update in main.py.
    netcontrol_online_claimed = Column(Boolean, default=False, nullable=False)
    is_netcontrol_online = Column(Boolean, default=False, nullable=False)

    # Provenance — where this entry came from
    submitted_by_callsign = Column(String(12), nullable=True)      # callsign of the submitter
    source = Column(String(30), nullable=False, default="manual")  # 'manual' | 'netcontrol_online' | 'import'
    source_instance_url = Column(String(500), nullable=True)       # URL of submitting Netcontrol-Online instance
    source_net_id = Column(Integer, nullable=True)                 # net ID in the source system (for dedup)

    # Moderation
    status = Column(String(20), nullable=False, default="pending", index=True)
    # 'pending' | 'published' | 'rejected' | 'retired'
    moderator_notes = Column(Text, nullable=True)
    reviewed_by = Column(String(50), nullable=True)                # admin identifier
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    published_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    # Session stats — denormalized rollup of NetSession rows, updated as each
    # session is pushed, so listing nets never needs a live aggregate query.
    session_count = Column(Integer, nullable=False, default=0)
    total_checkins = Column(Integer, nullable=False, default=0)
    last_session_at = Column(DateTime(timezone=True), nullable=True)

    schedules = relationship("NetSchedule", back_populates="net", cascade="all, delete-orphan")
    sessions = relationship("NetSession", back_populates="net", cascade="all, delete-orphan")

    @property
    def avg_checkins(self):
        if not self.session_count:
            return None
        return round(self.total_checkins / self.session_count, 1)

    def __repr__(self):
        return f"<Net name={self.name} status={self.status}>"


class NetSchedule(Base):
    """Weekly recurring schedule for a net entry in the repository."""
    __tablename__ = "net_schedules"

    id = Column(Integer, primary_key=True, index=True)
    net_id = Column(Integer, ForeignKey("nets.id", ondelete="CASCADE"), nullable=False)
    day_of_week = Column(Integer, nullable=False)   # 0=Monday … 6=Sunday
    start_time = Column(String(5), nullable=False)  # "HH:MM" local time
    timezone = Column(String(60), nullable=False, default="UTC")
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    net = relationship("Net", back_populates="schedules")

    __table_args__ = (
        UniqueConstraint("net_id", "day_of_week", "start_time", "timezone",
                         name="uq_schedule_net_day_time_tz"),
    )

    def __repr__(self):
        days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        return f"<NetSchedule {days[self.day_of_week]} {self.start_time} {self.timezone}>"


class NetSession(Base):
    """
    A single logged net session, pushed by the submitting source when a net
    closes. Raw log backing Net's denormalized session_count/total_checkins/
    last_session_at rollup fields.
    """
    __tablename__ = "net_sessions"

    id = Column(Integer, primary_key=True, index=True)
    net_id = Column(Integer, ForeignKey("nets.id", ondelete="CASCADE"), nullable=False)
    session_date = Column(DateTime(timezone=True), nullable=False)  # when the net ran/closed
    checkin_count = Column(Integer, nullable=False)
    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)  # when we received it

    net = relationship("Net", back_populates="sessions")

    def __repr__(self):
        return f"<NetSession net_id={self.net_id} date={self.session_date} checkins={self.checkin_count}>"


class ApiKey(Base):
    """
    Long-lived API keys issued to trusted submitters (e.g. Netcontrol-Online instances).
    Stored as SHA-256 hashes; raw value shown only at creation.
    Keys use the prefix 'nr_'.
    """
    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)              # human label, e.g. "W7XYZ's Net Tracker"
    key_hash = Column(String(64), nullable=False, unique=True)  # SHA-256 hex of the raw token
    contact_callsign = Column(String(12), nullable=True)    # callsign of key owner
    instance_url = Column(String(500), nullable=True)       # URL of the Netcontrol-Online instance
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_used_at = Column(DateTime(timezone=True), nullable=True)

    def __repr__(self):
        return f"<ApiKey name={self.name} active={self.is_active}>"


class Submission(Base):
    """
    Audit log of every net submission received via the API.
    Approved submissions create or update a Net record; rejected ones are kept for audit.
    """
    __tablename__ = "submissions"

    id = Column(Integer, primary_key=True, index=True)
    net_id = Column(Integer, ForeignKey("nets.id", ondelete="SET NULL"), nullable=True)
    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)

    # Snapshot of the submitted payload (JSON text) — preserved even if the net is later updated
    submitted_payload = Column(Text, nullable=False)

    submitted_by_callsign = Column(String(12), nullable=True)
    source_instance_url = Column(String(500), nullable=True)
    source_net_id = Column(Integer, nullable=True)

    # 'pending' | 'approved' | 'rejected' | 'duplicate'
    status = Column(String(20), nullable=False, default="pending", index=True)
    moderator_notes = Column(Text, nullable=True)
    reviewed_by = Column(String(50), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    api_key = relationship("ApiKey")

    def __repr__(self):
        return f"<Submission id={self.id} status={self.status}>"


class AdminUser(Base):
    """A human admin account for the browser-facing admin UI (session login)."""
    __tablename__ = "admin_users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), nullable=False, unique=True, index=True)
    password_hash = Column(String(100), nullable=False)   # bcrypt hash
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_login_at = Column(DateTime(timezone=True), nullable=True)

    def __repr__(self):
        return f"<AdminUser username={self.username} active={self.is_active}>"


class ApiKeyRequest(Base):
    """
    A prospective submitter's request for an API key. Reviewed by an admin;
    once approved, the raw key is generated and handed back exactly once via
    the claim-poll endpoint — it does not exist until that moment.
    """
    __tablename__ = "api_key_requests"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)                     # requested key label
    contact_callsign = Column(String(12), nullable=True)
    instance_url = Column(String(500), nullable=True)
    request_notes = Column(Text, nullable=True)                    # requester's justification
    requester_ip = Column(String(45), nullable=True)                # audit only

    claim_token_hash = Column(String(64), nullable=False, unique=True)  # SHA-256 of the raw ticket

    # 'pending' | 'approved' | 'rejected' | 'claimed'
    status = Column(String(20), nullable=False, default="pending", index=True)
    moderator_notes = Column(Text, nullable=True)
    reviewed_by = Column(String(50), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)

    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    api_key = relationship("ApiKey")

    def __repr__(self):
        return f"<ApiKeyRequest id={self.id} status={self.status}>"


class SystemSetting(Base):
    """Key-value store for site-wide configuration (branding, feature flags, etc.)."""
    __tablename__ = "system_settings"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    def __repr__(self):
        return f"<SystemSetting key={self.key}>"
