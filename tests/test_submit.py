"""Tests for the submission endpoint."""

import json
from models import ApiKey, Submission, Net
from main import sha256, utcnow
from tests.conftest import ADMIN_HEADERS


def make_api_key(db, instance_url="https://tracker.example.com"):
    raw = "nr_testkey0000000000000000000000000000000000000000000000000000000000"
    key = ApiKey(
        name="Test Tracker",
        key_hash=sha256(raw),
        contact_callsign="W1TEST",
        instance_url=instance_url,
        is_active=True,
    )
    db.add(key)
    db.commit()
    return raw


SAMPLE_NET = {
    "name": "Test Monday Net",
    "net_type": "ham",
    "frequency": "146.520 MHz",
    "band": "2m",
    "state": "WA",
    "submitted_by_callsign": "W1TEST",
    "source_net_id": 42,
    "schedules": [
        {"day_of_week": 0, "start_time": "19:30", "timezone": "America/Los_Angeles"}
    ],
}


def test_submit_requires_api_key(client):
    r = client.post("/nets/submit", json=SAMPLE_NET)
    assert r.status_code == 401


def test_submit_creates_pending_submission(client, db):
    raw = make_api_key(db)
    r = client.post(
        "/nets/submit",
        json=SAMPLE_NET,
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert r.status_code == 202
    data = r.json()
    assert data["submission_id"] > 0
    sub = db.query(Submission).filter_by(id=data["submission_id"]).first()
    assert sub is not None
    assert sub.status == "pending"


def test_submit_deduplicates(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}

    r1 = client.post("/nets/submit", json=SAMPLE_NET, headers=headers)
    assert r1.status_code == 202
    assert r1.json()["submission_id"] > 0

    # Second submit with same source_net_id should not create a duplicate
    r2 = client.post("/nets/submit", json=SAMPLE_NET, headers=headers)
    assert r2.status_code == 202
    assert r2.json()["submission_id"] == 0   # signals "already exists"


def test_submit_invalid_key(client):
    r = client.post(
        "/nets/submit",
        json=SAMPLE_NET,
        headers={"Authorization": "Bearer nr_bogus"},
    )
    assert r.status_code == 401
