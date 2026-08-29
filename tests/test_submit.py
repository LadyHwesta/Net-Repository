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


def publish_sample_net(client, headers):
    sub_id = client.post("/nets/submit", json=SAMPLE_NET, headers=headers).json()["submission_id"]
    client.post(f"/admin/submissions/{sub_id}/approve", json={"reviewer": "KD9XYZ"}, headers=ADMIN_HEADERS)
    return sub_id


def test_stats_requires_api_key(client):
    r = client.post("/nets/stats", json={"source_net_id": 42, "checkin_count": 5, "session_date": "2026-08-18T19:30:00Z"})
    assert r.status_code == 401


def test_stats_unknown_net_404(client, db):
    raw = make_api_key(db)
    r = client.post(
        "/nets/stats",
        json={"source_net_id": 999, "checkin_count": 5, "session_date": "2026-08-18T19:30:00Z"},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert r.status_code == 404


def test_stats_logs_session_and_updates_rollup(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}
    publish_sample_net(client, headers)
    net = db.query(Net).filter_by(status="published").first()
    assert net.session_count == 0
    assert net.avg_checkins is None

    r = client.post(
        "/nets/stats",
        json={"source_net_id": 42, "checkin_count": 8, "session_date": "2026-08-11T19:30:00Z"},
        headers=headers,
    )
    assert r.status_code == 201
    assert r.json()["net_id"] == net.id

    r2 = client.post(
        "/nets/stats",
        json={"source_net_id": 42, "checkin_count": 12, "session_date": "2026-08-18T19:30:00Z"},
        headers=headers,
    )
    assert r2.status_code == 201

    db.refresh(net)
    assert net.session_count == 2
    assert net.total_checkins == 20
    assert net.avg_checkins == 10.0
    assert net.last_session_at.isoformat().startswith("2026-08-18")


def test_stats_public_net_out_includes_rollup(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}
    publish_sample_net(client, headers)
    client.post(
        "/nets/stats",
        json={"source_net_id": 42, "checkin_count": 6, "session_date": "2026-08-18T19:30:00Z"},
        headers=headers,
    )

    r = client.get("/nets")
    data = r.json()[0]
    assert data["session_count"] == 1
    assert data["avg_checkins"] == 6.0
    assert data["last_session_at"].startswith("2026-08-18")


def test_admin_can_list_net_sessions(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}
    publish_sample_net(client, headers)
    net = db.query(Net).filter_by(status="published").first()
    client.post(
        "/nets/stats",
        json={"source_net_id": 42, "checkin_count": 6, "session_date": "2026-08-18T19:30:00Z"},
        headers=headers,
    )

    r = client.get(f"/admin/nets/{net.id}/sessions", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    assert len(r.json()) == 1
    assert r.json()[0]["checkin_count"] == 6


def test_published_nets_use_netcontrol_online_source(client, db):
    """Confirms the Ham Net Tracker -> Netcontrol-Online source rename."""
    raw = make_api_key(db)
    publish_sample_net(client, {"Authorization": f"Bearer {raw}"})
    net = db.query(Net).filter_by(status="published").first()
    assert net.source == "netcontrol_online"


def test_claim_via_submit_is_unverified_until_admin_acts(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}
    payload = {**SAMPLE_NET, "claims_netcontrol_online": True}
    sub_id = client.post("/nets/submit", json=payload, headers=headers).json()["submission_id"]
    client.post(f"/admin/submissions/{sub_id}/approve", json={"reviewer": "KD9XYZ"}, headers=ADMIN_HEADERS)

    net = db.query(Net).filter_by(status="published").first()
    assert net.netcontrol_online_claimed is True
    assert net.is_netcontrol_online is False

    # It shows up in the public JSON as not-yet-verified.
    r = client.get("/nets")
    assert r.json()[0]["is_netcontrol_online"] is False


def test_update_in_place_updates_claim_without_verifying(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}
    publish_sample_net(client, headers)

    updated = {**SAMPLE_NET, "claims_netcontrol_online": True}
    client.post("/nets/submit", json=updated, headers=headers)

    net = db.query(Net).filter_by(status="published").first()
    assert net.netcontrol_online_claimed is True
    assert net.is_netcontrol_online is False


def test_netcontrol_online_claims_queue_lists_unverified_only(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}
    payload = {**SAMPLE_NET, "claims_netcontrol_online": True}
    sub_id = client.post("/nets/submit", json=payload, headers=headers).json()["submission_id"]
    client.post(f"/admin/submissions/{sub_id}/approve", json={"reviewer": "KD9XYZ"}, headers=ADMIN_HEADERS)
    net = db.query(Net).filter_by(status="published").first()

    r = client.get("/admin/nets/netcontrol-online-claims", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    assert len(r.json()) == 1
    assert r.json()[0]["id"] == net.id

    # Once verified, it drops out of the queue.
    client.post(f"/admin/nets/{net.id}/verify-netcontrol-online", headers=ADMIN_HEADERS)
    r2 = client.get("/admin/nets/netcontrol-online-claims", headers=ADMIN_HEADERS)
    assert r2.json() == []


def test_verify_netcontrol_online_shows_badge(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}
    payload = {**SAMPLE_NET, "claims_netcontrol_online": True}
    sub_id = client.post("/nets/submit", json=payload, headers=headers).json()["submission_id"]
    client.post(f"/admin/submissions/{sub_id}/approve", json={"reviewer": "KD9XYZ"}, headers=ADMIN_HEADERS)
    net = db.query(Net).filter_by(status="published").first()

    r = client.post(f"/admin/nets/{net.id}/verify-netcontrol-online", headers=ADMIN_HEADERS)
    assert r.status_code == 200

    db.refresh(net)
    assert net.is_netcontrol_online is True

    r2 = client.get("/nets")
    assert r2.json()[0]["is_netcontrol_online"] is True


def test_dismiss_netcontrol_online_claim_clears_both_flags(client, db):
    raw = make_api_key(db)
    headers = {"Authorization": f"Bearer {raw}"}
    payload = {**SAMPLE_NET, "claims_netcontrol_online": True}
    sub_id = client.post("/nets/submit", json=payload, headers=headers).json()["submission_id"]
    client.post(f"/admin/submissions/{sub_id}/approve", json={"reviewer": "KD9XYZ"}, headers=ADMIN_HEADERS)
    net = db.query(Net).filter_by(status="published").first()
    client.post(f"/admin/nets/{net.id}/verify-netcontrol-online", headers=ADMIN_HEADERS)

    r = client.post(f"/admin/nets/{net.id}/dismiss-netcontrol-online-claim", headers=ADMIN_HEADERS)
    assert r.status_code == 200

    db.refresh(net)
    assert net.netcontrol_online_claimed is False
    assert net.is_netcontrol_online is False


def test_netcontrol_online_admin_endpoints_require_admin_token(client, db):
    raw = make_api_key(db)
    publish_sample_net(client, {"Authorization": f"Bearer {raw}"})
    net = db.query(Net).filter_by(status="published").first()

    assert client.get("/admin/nets/netcontrol-online-claims").status_code == 401
    assert client.post(f"/admin/nets/{net.id}/verify-netcontrol-online").status_code == 401
    assert client.post(f"/admin/nets/{net.id}/dismiss-netcontrol-online-claim").status_code == 401
