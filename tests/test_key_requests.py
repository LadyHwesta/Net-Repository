"""Tests for the API key request/approval/claim workflow."""

from models import ApiKeyRequest, ApiKey
from tests.conftest import ADMIN_HEADERS


SAMPLE_REQUEST = {
    "name": "Test Tracker Instance",
    "contact_callsign": "W1TEST",
    "instance_url": "https://tracker.example.com",
    "request_notes": "Would like to publish nets from our club.",
}


def test_request_key_returns_claim_token_once(client, db):
    r = client.post("/keys/request", json=SAMPLE_REQUEST)
    assert r.status_code == 201
    data = r.json()
    assert data["claim_token"].startswith("nrc_")

    req = db.query(ApiKeyRequest).filter_by(id=data["request_id"]).first()
    assert req.status == "pending"
    assert req.claim_token_hash != data["claim_token"]


def test_status_unknown_ticket_404(client):
    r = client.get("/keys/request/status", headers={"Authorization": "Bearer nrc_doesnotexist"})
    assert r.status_code == 404


def test_status_pending_before_review(client):
    created = client.post("/keys/request", json=SAMPLE_REQUEST).json()
    r = client.get(
        "/keys/request/status",
        headers={"Authorization": f"Bearer {created['claim_token']}"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "pending"
    assert r.json()["api_key"] is None


def test_approve_then_claim_issues_key_once(client, db):
    created = client.post("/keys/request", json=SAMPLE_REQUEST).json()
    claim_headers = {"Authorization": f"Bearer {created['claim_token']}"}

    r = client.post(
        f"/admin/key-requests/{created['request_id']}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200

    # No ApiKey created yet — issued lazily at claim time.
    assert db.query(ApiKey).count() == 0

    r = client.get("/keys/request/status", headers=claim_headers)
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "claimed"
    assert data["api_key"].startswith("nr_")
    assert db.query(ApiKey).count() == 1

    # Second poll: already claimed, key not shown again.
    r2 = client.get("/keys/request/status", headers=claim_headers)
    assert r2.status_code == 200
    assert r2.json()["status"] == "claimed"
    assert r2.json()["api_key"] is None
    assert db.query(ApiKey).count() == 1


def test_reject_never_issues_a_key(client, db):
    created = client.post("/keys/request", json=SAMPLE_REQUEST).json()
    claim_headers = {"Authorization": f"Bearer {created['claim_token']}"}

    r = client.post(
        f"/admin/key-requests/{created['request_id']}/reject",
        json={"reviewer": "KD9XYZ", "notes": "Duplicate request"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200

    r = client.get("/keys/request/status", headers=claim_headers)
    assert r.json()["status"] == "rejected"
    assert r.json()["api_key"] is None
    assert db.query(ApiKey).count() == 0


def test_approve_requires_admin_token(client):
    created = client.post("/keys/request", json=SAMPLE_REQUEST).json()
    r = client.post(f"/admin/key-requests/{created['request_id']}/approve", json={"reviewer": "x"})
    assert r.status_code == 401


def test_cannot_approve_twice(client, db):
    created = client.post("/keys/request", json=SAMPLE_REQUEST).json()
    client.post(
        f"/admin/key-requests/{created['request_id']}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    r = client.post(
        f"/admin/key-requests/{created['request_id']}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 409
