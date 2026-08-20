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


def test_submit_updates_pending_submission_in_place(client, db):
    """Re-submitting the same source_net_id while still pending updates that
    submission's payload rather than creating a second one to review."""
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}

    r1 = client.post("/nets/submit", json=SAMPLE_NET, headers=headers)
    assert r1.status_code == 202
    first_id = r1.json()["submission_id"]
    assert first_id > 0

    updated = {**SAMPLE_NET, "frequency": "146.940 MHz"}
    r2 = client.post("/nets/submit", json=updated, headers=headers)
    assert r2.status_code == 202
    assert r2.json()["submission_id"] == first_id

    assert db.query(Submission).count() == 1
    sub = db.query(Submission).filter_by(id=first_id).first()
    assert json.loads(sub.submitted_payload)["frequency"] == "146.940 MHz"
    assert sub.status == "pending"


def test_submit_updates_published_net_without_review(client, db):
    """Once a net from this source is published, re-submitting the same
    source_net_id updates it directly — no new moderation needed."""
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}

    sub_id = client.post("/nets/submit", json=SAMPLE_NET, headers=headers).json()["submission_id"]
    client.post(f"/admin/submissions/{sub_id}/approve", json={"reviewer": "KD9XYZ"}, headers=ADMIN_HEADERS)

    net = db.query(Net).filter_by(status="published").first()
    assert net.frequency == "146.520 MHz"

    updated = {**SAMPLE_NET, "frequency": "146.940 MHz", "description": "New description"}
    r = client.post("/nets/submit", json=updated, headers=headers)
    assert r.status_code == 202
    assert "updated" in r.json()["message"].lower()

    db.refresh(net)
    assert net.frequency == "146.940 MHz"
    assert net.description == "New description"
    assert db.query(Net).count() == 1  # updated in place, not duplicated

    audit = db.query(Submission).filter_by(status="approved", net_id=net.id).order_by(Submission.id.desc()).first()
    assert audit is not None
    assert audit.reviewed_by == "auto (source update)"


def test_submit_update_replaces_schedules(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}

    sub_id = client.post("/nets/submit", json=SAMPLE_NET, headers=headers).json()["submission_id"]
    client.post(f"/admin/submissions/{sub_id}/approve", json={"reviewer": "KD9XYZ"}, headers=ADMIN_HEADERS)
    net = db.query(Net).filter_by(status="published").first()
    assert len(net.schedules) == 1

    updated = {**SAMPLE_NET, "schedules": [
        {"day_of_week": 2, "start_time": "20:00", "timezone": "UTC"},
        {"day_of_week": 4, "start_time": "21:00", "timezone": "UTC"},
    ]}
    client.post("/nets/submit", json=updated, headers=headers)

    db.refresh(net)
    assert len(net.schedules) == 2
    assert {s.day_of_week for s in net.schedules} == {2, 4}


def test_submit_invalid_key(client):
    r = client.post(
        "/nets/submit",
        json=SAMPLE_NET,
        headers={"Authorization": "Bearer nr_bogus"},
    )
    assert r.status_code == 401
