"""Tests for the public (no API key) manual net submission form."""

from models import Submission, Net
from tests.conftest import ADMIN_HEADERS


VALID_FORM = {
    "name": "Community Coffee Net",
    "net_type": "gmrs",
    "frequency": "462.675 MHz",
    "band": "GMRS",
    "region": "Coos Bay",
    "state": "OR",
    "country": "US",
    "submitted_by_callsign": "KJ7ABC",
    "day1": "0",
    "time1": "08:00",
    "tz1": "America/Los_Angeles",
}


def test_form_renders(client):
    r = client.get("/nets/new")
    assert r.status_code == 200
    assert "Submit a Net" in r.text


def test_valid_submission_creates_pending_submission(client, db):
    r = client.post("/nets/new", data=VALID_FORM, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/nets/new?submitted=1"

    subs = db.query(Submission).all()
    assert len(subs) == 1
    sub = subs[0]
    assert sub.status == "pending"
    assert sub.api_key_id is None
    assert sub.source_instance_url is None
    assert sub.submitted_by_callsign == "KJ7ABC"


def test_success_banner_shown_after_redirect(client):
    r = client.get("/nets/new?submitted=1")
    assert r.status_code == 200
    assert "queue for admin review" in r.text


def test_missing_name_shows_error_and_creates_nothing(client, db):
    form = {**VALID_FORM}
    form.pop("name")
    r = client.post("/nets/new", data=form)
    assert r.status_code == 422
    assert db.query(Submission).count() == 0


def test_honeypot_blocks_submission_but_looks_successful(client, db):
    form = {**VALID_FORM, "website_confirm": "http://spam.example.com"}
    r = client.post("/nets/new", data=form, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/nets/new?submitted=1"
    assert db.query(Submission).count() == 0


def test_cannot_claim_netcontrol_online_via_manual_form(client, db):
    # The form has no such field at all — confirm a spoofed extra field is ignored.
    form = {**VALID_FORM, "claims_netcontrol_online": "true"}
    client.post("/nets/new", data=form)
    sub = db.query(Submission).first()
    assert '"claims_netcontrol_online":false' in sub.submitted_payload.replace(" ", "")


def test_approving_manual_submission_publishes_as_manual_source(client, db):
    client.post("/nets/new", data=VALID_FORM)
    sub = db.query(Submission).first()

    r = client.post(
        f"/admin/submissions/{sub.id}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200

    net = db.query(Net).filter_by(status="published").first()
    assert net is not None
    assert net.source == "manual"
    assert net.netcontrol_online_claimed is False
    assert net.is_netcontrol_online is False


def test_multiple_schedule_slots(client, db):
    form = {
        **VALID_FORM,
        "day2": "3", "time2": "19:00", "tz2": "UTC",
    }
    client.post("/nets/new", data=form)
    sub = db.query(Submission).first()

    r = client.post(
        f"/admin/submissions/{sub.id}/approve",
        json={"reviewer": "KD9XYZ"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200
    net = db.query(Net).filter_by(status="published").first()
    assert len(net.schedules) == 2
