"""
Test fixtures for Net Repository.
Uses an in-memory SQLite database — no PostgreSQL needed for tests.
"""

import os
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Point to SQLite before importing app modules
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["ADMIN_TOKEN"] = "test-admin-token"
os.environ["SESSION_SECRET_KEY"] = "test-session-secret"
os.environ["SESSION_COOKIE_SECURE"] = "false"

from models import Base, AdminUser
from database import get_db
from main import app, hash_password, limiter

TEST_ENGINE = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,   # ensures all sessions share the same in-memory connection
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=TEST_ENGINE)


@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=TEST_ENGINE)
    limiter.reset()  # slowapi's limiter is a module-level global — don't leak rate-limit state between tests
    yield
    Base.metadata.drop_all(bind=TEST_ENGINE)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(db):
    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


ADMIN_HEADERS = {"Authorization": "Bearer test-admin-token"}

ADMIN_USERNAME = "test-admin"
ADMIN_PASSWORD = "test-password-123"


@pytest.fixture
def admin_user(db):
    user = AdminUser(username=ADMIN_USERNAME, password_hash=hash_password(ADMIN_PASSWORD), is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def login_as_admin(client, username=ADMIN_USERNAME, password=ADMIN_PASSWORD):
    """Logs the given TestClient into the session-based admin UI (cookies persist on the client)."""
    return client.post(
        "/admin/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )
