"""Tests for public (unauthenticated) endpoints."""

import json
from models import Net, NetSchedule, ApiKey
from main import sha256, utcnow
from tests.conftest import ADMIN_HEADERS


def make_published_net(db, name="Monday Night Net", net_type="ham"):
    net = Net(
        name=name,
        net_type=net_type,
        frequency="146.520 MHz",
        band="2m",
        state="WA",
        status="published",
        published_at=utcnow(),
    )
    db.add(net)
    db.commit()
    db.refresh(net)
    return net


def test_root(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.json()["service"] == "Net Repository"


def test_list_nets_empty(client):
    r = client.get("/nets")
    assert r.status_code == 200
    assert r.json() == []


def test_list_nets_returns_published(client, db):
    make_published_net(db)
    r = client.get("/nets")
    assert r.status_code == 200
    data = r.json()
    assert len(data) == 1
    assert data[0]["name"] == "Monday Night Net"


def test_list_nets_excludes_pending(client, db):
    db.add(Net(name="Pending Net", net_type="ham", status="pending"))
    db.commit()
    r = client.get("/nets")
    assert r.status_code == 200
    assert r.json() == []


def test_get_net(client, db):
    net = make_published_net(db)
    r = client.get(f"/nets/{net.id}")
    assert r.status_code == 200
    assert r.json()["id"] == net.id


def test_get_net_not_found(client):
    r = client.get("/nets/999")
    assert r.status_code == 404


def test_search_by_name(client, db):
    make_published_net(db, name="Monday Night Net")
    make_published_net(db, name="Sunday Morning Net")
    r = client.get("/nets?q=Monday")
    assert r.status_code == 200
    data = r.json()
    assert len(data) == 1
    assert data[0]["name"] == "Monday Night Net"


def test_filter_by_net_type(client, db):
    make_published_net(db, name="Ham Net", net_type="ham")
    make_published_net(db, name="GMRS Net", net_type="gmrs")
    r = client.get("/nets?net_type=gmrs")
    assert r.status_code == 200
    data = r.json()
    assert len(data) == 1
    assert data[0]["net_type"] == "gmrs"


def test_directory_alias(client, db):
    make_published_net(db)
    r = client.get("/directory")
    assert r.status_code == 200
    assert len(r.json()) == 1


def test_empty_net_type_is_not_a_filter(client, db):
    """A browser <select> submits net_type= (empty) for its 'Any type' option — must not 422."""
    make_published_net(db, name="Ham Net", net_type="ham")
    r = client.get("/nets?net_type=")
    assert r.status_code == 200
    assert len(r.json()) == 1


def test_invalid_net_type_still_rejected(client):
    r = client.get("/nets?net_type=bogus")
    assert r.status_code == 422


def test_validation_error_renders_html_page_for_browsers(client):
    r = client.get("/nets?net_type=bogus", headers={"Accept": "text/html"})
    assert r.status_code == 422
    assert "text/html" in r.headers["content-type"]
    assert "422" in r.text


def test_not_found_renders_html_page_for_browsers(client):
    r = client.get("/nets/999", headers={"Accept": "text/html"})
    assert r.status_code == 404
    assert "text/html" in r.headers["content-type"]


def test_net_detail_html_renders_for_browsers(client, db):
    net = make_published_net(db, name="Monday Night Net")
    r = client.get(f"/nets/{net.id}", headers={"Accept": "text/html"})
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "Monday Night Net" in r.text
    assert "146.520 MHz" in r.text


def test_net_detail_json_unaffected(client, db):
    net = make_published_net(db)
    r = client.get(f"/nets/{net.id}")
    assert r.status_code == 200
    assert r.json()["id"] == net.id


def test_robots_txt(client):
    r = client.get("/robots.txt")
    assert r.status_code == 200
    assert "text/plain" in r.headers["content-type"]
    assert "Disallow: /admin" in r.text
    assert "Sitemap:" in r.text
    assert "/sitemap.xml" in r.text


def test_sitemap_includes_static_and_net_pages(client, db):
    net = make_published_net(db, name="Monday Night Net")
    r = client.get("/sitemap.xml")
    assert r.status_code == 200
    assert "application/xml" in r.headers["content-type"]
    assert "<loc>" in r.text
    assert "/nets</loc>" in r.text
    assert f"/nets/{net.id}</loc>" in r.text


def test_sitemap_excludes_unpublished_nets(client, db):
    db.add(Net(name="Pending Net", net_type="ham", status="pending"))
    db.commit()
    r = client.get("/sitemap.xml")
    assert "Pending" not in r.text


def test_index_and_directory_pages_carry_seo_tags(client, db):
    make_published_net(db)
    for path in ("/", "/nets"):
        r = client.get(path, headers={"Accept": "text/html"})
        assert 'name="description"' in r.text
        assert 'rel="canonical"' in r.text
        assert 'property="og:title"' in r.text
        assert 'property="og:image"' in r.text
        assert 'name="twitter:card"' in r.text


def test_admin_pages_are_noindex(client):
    r = client.get("/admin/login")
    assert 'name="robots" content="noindex' in r.text
