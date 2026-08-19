"""Tests for the session-based admin login UI (separate from ADMIN_TOKEN)."""

from models import ApiKeyRequest
from tests.conftest import login_as_admin, ADMIN_USERNAME, ADMIN_PASSWORD


def test_dashboard_redirects_when_logged_out(client):
    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/login"


def test_login_wrong_password_shows_generic_error(client, admin_user):
    r = client.post("/admin/login", data={"username": ADMIN_USERNAME, "password": "wrong"})
    assert r.status_code == 401
    assert "Invalid username or password" in r.text


def test_login_unknown_user_shows_generic_error(client, admin_user):
    r = client.post("/admin/login", data={"username": "nobody", "password": "whatever"})
    assert r.status_code == 401
    assert "Invalid username or password" in r.text


def test_login_success_reaches_dashboard(client, admin_user):
    r = login_as_admin(client)
    assert r.status_code == 303
    assert r.headers["location"] == "/admin"

    r = client.get("/admin")
    assert r.status_code == 200
    assert ADMIN_USERNAME in r.text


def test_logout_clears_session(client, admin_user):
    login_as_admin(client)
    assert client.get("/admin").status_code == 200

    client.post("/admin/logout")
    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/login"


def test_ui_approve_sets_reviewed_by_from_session(client, db, admin_user):
    req = ApiKeyRequest(
        name="Session Test Tracker",
        claim_token_hash="x" * 64,
        status="pending",
    )
    db.add(req)
    db.commit()
    db.refresh(req)

    login_as_admin(client)
    r = client.post(
        f"/admin/ui/key-requests/{req.id}/approve",
        data={"notes": "looks good"},
        follow_redirects=False,
    )
    assert r.status_code == 303

    db.refresh(req)
    assert req.status == "approved"
    assert req.reviewed_by == ADMIN_USERNAME
    assert req.moderator_notes == "looks good"


def test_ui_approve_requires_login(client, db):
    req = ApiKeyRequest(name="No Session Tracker", claim_token_hash="y" * 64, status="pending")
    db.add(req)
    db.commit()
    db.refresh(req)

    r = client.post(f"/admin/ui/key-requests/{req.id}/approve", data={}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/login"

    db.refresh(req)
    assert req.status == "pending"
