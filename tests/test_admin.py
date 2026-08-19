"""Tests for admin moderation and key management endpoints."""

import json
from models import ApiKey, Submission, Net
from main import sha256, utcnow
from tests.conftest import ADMIN_HEADERS


SAMPLE_PAYLOAD = json.dumps({
    "name": "Admin Test Net",
    "net_type": "ham",
    "frequency": "146.520 MHz",
    "band": "2m",
    "state": "OR",
    "submitted_by_callsign": "W1ADM",
    "source_net_id": None,
    "schedules": [],
    "mode": None,
    "ctcss_tone": None,
    "dmr_talkgroup": None,
    "description": None,
    "region": None,
    "country": "US",
    "website": None,
    "contact_callsign": None,
    "is_ares": False,
})


def make_pending_submission(db):
    sub = Submission(
        submitted_payload=SAMPLE_PAYLOAD,
        submitted_by_callsign="W1ADM",
        status="pending",
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub


def test_admin_list_submissions_requires_auth(client):
    r = client.get("/admin/submissions")
    assert r.status_code == 401


def test_admin_list_submissions(client, db):
    make_pending_submission(db)
    r = client.get("/admin/submissions", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    assert len(r.json()) == 1


def test_admin_approve_submission(client, db):
    sub = make_pending_submission(db)
    r = client.post(
        f"/admin/submissions/{sub.id}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200

    # Net should now be published
    net = db.query(Net).filter_by(status="published").first()
    assert net is not None
    assert net.name == "Admin Test Net"

    # Submission should be marked approved
    db.refresh(sub)
    assert sub.status == "approved"
    assert sub.net_id == net.id


def test_admin_reject_submission(client, db):
    sub = make_pending_submission(db)
    r = client.post(
        f"/admin/submissions/{sub.id}/reject",
        json={"reviewer": "KD9XYZ", "notes": "Duplicate entry"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200
    db.refresh(sub)
    assert sub.status == "rejected"
    assert sub.moderator_notes == "Duplicate entry"


def test_admin_approve_already_approved(client, db):
    sub = make_pending_submission(db)
    client.post(
        f"/admin/submissions/{sub.id}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    r = client.post(
        f"/admin/submissions/{sub.id}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 409


def test_admin_create_and_revoke_key(client, db):
    # Create
    r = client.post(
        "/admin/keys",
        json={"name": "Test Instance", "contact_callsign": "W1TST"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 201
    data = r.json()
    assert data["api_key"].startswith("nr_")
    key_id = data["id"]

    # List
    r = client.get("/admin/keys", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    assert any(k["id"] == key_id for k in r.json())

    # Revoke
    r = client.delete(f"/admin/keys/{key_id}", headers=ADMIN_HEADERS)
    assert r.status_code == 200

    # Key should be inactive
    key = db.query(ApiKey).filter_by(id=key_id).first()
    assert key.is_active is False


def test_admin_patch_net(client, db):
    sub = make_pending_submission(db)
    client.post(
        f"/admin/submissions/{sub.id}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    net = db.query(Net).filter_by(status="published").first()

    r = client.patch(
        f"/admin/nets/{net.id}",
        json={"frequency": "147.000 MHz"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200
    assert r.json()["frequency"] == "147.000 MHz"


def test_admin_retire_net(client, db):
    sub = make_pending_submission(db)
    client.post(
        f"/admin/submissions/{sub.id}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    net = db.query(Net).filter_by(status="published").first()

    r = client.delete(f"/admin/nets/{net.id}", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    db.refresh(net)
    assert net.status == "retired"
