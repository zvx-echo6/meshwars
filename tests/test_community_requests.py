"""Community requests (/add-community): validation, limits, the admin
review/test/approve/decline routes, secret handling and both kinds of mail.
The only network used is a fake feed on 127.0.0.1; mail is captured at the
SMTP step so the real message is rendered."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import socket
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import app.db as db
from app import account_api, admin_ops, community_requests, email_login, regions
from app.admin_api import router as admin_api_router
from app.admin_ops import router as admin_ops_router
from app.auth import http_exception_as_error_body
from app.community_requests import router as community_router
from app.config import settings
from app.db import MIGRATIONS, SCHEMA
from app.mc_api import router as mc_router
from app.region_requests import router as region_requests_router
from app.sessions import SESSION_COOKIE_NAME, create_session

NOW = int(time.time())
FIX = Path(__file__).parent / "fixtures" / "regions"
# Made up fresh for every run, so no credential-shaped text sits in the repo.
PASSWORD = secrets.token_urlsafe(18)
KEY = base64.b64encode(secrets.token_bytes(20)).decode()


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = str(tmp_path / "game.db")
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for stmt in MIGRATIONS:
        try:
            conn.execute(stmt)
        except sqlite3.OperationalError as e:
            if "duplicate column name" not in str(e).lower() and "already exists" not in str(e).lower():
                raise
    conn.commit()
    conn.close()
    monkeypatch.setattr(db.settings, "db_path", path)
    return path


@pytest.fixture
def mails(monkeypatch):
    sent = []
    monkeypatch.setattr(email_login, "_deliver", lambda msg, frm, to: sent.append((to, msg)))
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.invalid")
    monkeypatch.setattr(settings, "regions_request_email", "admin@meshwars.com")
    monkeypatch.setattr(settings, "oauth_public_base_url", "https://mw.example")
    return sent


def _text(msg) -> str:
    return msg.get_body(("plain",)).get_content()


def _html(msg) -> str:
    return msg.get_body(("html",)).get_content()


def _app() -> FastAPI:
    app = FastAPI()
    for router in (admin_api_router, admin_ops_router, community_router, region_requests_router, mc_router):
        app.include_router(router)
    app.add_exception_handler(HTTPException, http_exception_as_error_body)
    return app


def _sql(path: str, sql: str, *args) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(sql, args).fetchall()
    conn.commit()
    conn.close()
    return rows


def _signed_in(path: str, *, name="ann", email="ann@example.com", verified=True,
               with_player=True, role=None) -> TestClient:
    client = TestClient(_app())
    conn = sqlite3.connect(path)
    aid = conn.execute(
        "INSERT INTO account(created_at, contact_email, contact_email_verified_at, role) VALUES (?,?,?,?)",
        (NOW, email, NOW if verified else None, role)).lastrowid
    if with_player:
        conn.execute("INSERT INTO player(display_name, team, created_at, account_id) VALUES (?, 'RED', ?, ?)",
                     (name, NOW, aid))
    if role:
        conn.execute("INSERT INTO account_totp(account_id, secret_encrypted, created_at, activated_at) "
                     "VALUES (?, 'unused', ?, ?)", (aid, NOW, NOW))
    conn.commit()
    conn.close()
    client.cookies.set(SESSION_COOKIE_NAME, asyncio.run(create_session(aid, device_label=None)))
    return client


@pytest.fixture
def player(db_path, mails):
    return _signed_in(db_path)


@pytest.fixture
def admin(db_path, mails):
    return _signed_in(db_path, email=None, with_player=False, role="admin")


NEW = {"community_id": None, "name": "Snake River Mesh", "region": "Southern Idaho",
       "url": "https://snake.example", "contact_url": "mailto:hi@snake.example", "note": "hello"}
NET = {"wants_net": True, "wants_confirm": False, "weekday": 0, "start_hour": 18, "end_hour": 23,
       "timezone": "America/Chicago"}
CONFIRM = {"wants_net": False, "wants_confirm": True}
FEEDS = {
    "corescope": {"kind": "corescope", "connector_url": "https://cs.example/", "channel": "#net"},
    "beacon": {"kind": "beacon", "connector_url": "https://beacon.example", "channel": "#net"},
    "meshview": {"kind": "meshview", "connector_url": "https://mv.example", "hashtag": "#snake"},
    "mqtt": {"kind": "mqtt", "connector_url": "mqtt://broker.example:1883", "hashtag": "#snake",
             "topic_root": "msh/US/ID", "broker_username": "u", "broker_password": PASSWORD,
             "channel_key": KEY},
    "mqtt_meshtastic": {"kind": "mqtt_meshtastic", "connector_url": "", "hashtag": "#snake",
                        "topic_root": "msh/US/ID", "channel": "LongFast", "channel_key": KEY},
}


def body(feed="corescope", what=NET, **over) -> dict:
    return {**NEW, **what, **FEEDS[feed], **over}


def submit(client, *args, **kw) -> int:
    r = client.post("/api/communities/request", json=body(*args, **kw))
    assert r.status_code == 201, r.text
    return r.json()["id"]


def items(admin) -> list[dict]:
    return admin.get("/api/admin/community-requests").json()["requests"]


def approve(admin, rid, **over):
    return admin.post("/api/admin/community-requests/approve",
                      json={"id": rid, "blurb": "Come say hi.", **over})


def count(path, table) -> int:
    return _sql(path, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]


# ---- submitting ------------------------------------------------------------


def test_signed_out_no_player_and_disabled_player_are_refused(db_path, mails):
    assert TestClient(_app()).post("/api/communities/request", json=body()).status_code == 401
    r = _signed_in(db_path, with_player=False).post("/api/communities/request", json=body())
    assert r.status_code == 403
    client = _signed_in(db_path, name="bob", email="bob@example.com")
    _sql(db_path, "UPDATE player SET disabled_at = 1")
    assert client.post("/api/communities/request", json=body()).status_code == 403
    assert count(db_path, "community_request") == 0 and mails == []


@pytest.mark.parametrize("feed", sorted(FEEDS))
@pytest.mark.parametrize("what", [NET, CONFIRM], ids=["net", "confirm"])
def test_every_feed_kind_is_accepted(player, db_path, feed, what):
    submit(player, feed, what)
    row = _sql(db_path, "SELECT * FROM community_request")[0]
    assert row["kind"] == feed and row["status"] == "pending"
    if what is NET:
        assert row["label"] == "Snake River Mesh net" and row["weekday"] == 0
    else:
        assert row["weekday"] is None and row["hashtag"] == "" and row["label"] == ""
    if feed == "mqtt_meshtastic":
        assert row["connector_url"] == "mqtt://mqtt.meshtastic.org:1883" or "meshtastic" in row["connector_url"]
        assert row["broker_password"] == "" and row["broker_username"] == ""
        assert row["channel_key"] == KEY
    if feed == "mqtt":
        assert row["broker_password"] == PASSWORD and row["channel_key"] == KEY


@pytest.mark.parametrize("over,fragment", [
    ({"wants_net": False, "wants_confirm": False}, "at least one"),
    ({"name": "  "}, "Name your community"),
    ({"name": "x" * 81}, "at most 80"),
    ({"name": "a\nb"}, "Check the community name"),
    ({"name": 5}, "Check the community name"),
    ({"note": "n" * 1001}, "at most 1000"),
    ({"url": "javascript:alert(1)"}, "website must start with"),
    ({"url": "snake.example"}, "website must start with"),
    ({"url": "mailto:a@b.c"}, "website must start with"),
    ({"contact_url": "data:text/html,x"}, "contact link must start with"),
    ({"community_id": "1"}, "Pick a community"),
    ({"community_id": 999}, "no longer listed"),
    ({"kind": "ftp"}, "type of feed"),
    ({"connector_url": "ftp://x"}, "http:// or https://"),
    ({"connector_url": "https://me:pw@cs.example"}, "out of the address"),
    ({"channel": ""}, "channel name"),
    ({"weekday": 9}, "day of your net"),
    ({"weekday": "1"}, "day of your net"),
    ({"start_hour": None}, "start time"),
    ({"start_hour": 20, "end_hour": 3}, "past midnight"),
    ({"timezone": "Mars/Base"}, "time zone"),
])
def test_validation_is_plain_and_stores_nothing(player, mails, db_path, over, fragment):
    r = player.post("/api/communities/request", json=body(**over))
    assert r.status_code == 400 and fragment in r.json()["error"], r.text
    assert count(db_path, "community_request") == 0 and mails == []


@pytest.mark.parametrize("feed,over,fragment", [
    ("meshview", {"hashtag": ""}, "hashtag"),
    ("mqtt", {"connector_url": "https://broker.example"}, "mqtt:// or mqtts://"),
    ("mqtt", {"channel_key": "not base64!"}, "channel key"),
    ("mqtt_meshtastic", {"topic_root": ""}, "topic root"),
    ("mqtt_meshtastic", {"channel": ""}, "channel name"),
])
def test_validation_per_kind(player, feed, over, fragment):
    r = player.post("/api/communities/request", json=body(feed, **over))
    assert r.status_code == 400 and fragment in r.json()["error"], r.text


def test_a_body_that_is_not_an_object(player):
    assert player.post("/api/communities/request", json=[1]).status_code == 400
    assert player.post("/api/communities/request", content=b"nope").status_code == 400


def test_three_a_day_then_429_and_it_rolls(player, db_path):
    for _ in range(3):
        submit(player)
    r = player.post("/api/communities/request", json=body())
    assert r.status_code == 429 and r.json() == {"error": "You can send 3 requests a day."}
    submit(_signed_in(db_path, name="bob", email="bob@example.com"))
    _sql(db_path, "UPDATE community_request SET created_at = created_at - 90000 WHERE player_id = 1")
    submit(player)


def test_submit_contacts_nothing_but_mail(player, monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("submit must not contact the submitted address")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    for feed in sorted(FEEDS)[:3]:
        submit(player, feed)


def test_options_lists_only_shown_communities(db_path):
    _sql(db_path, "INSERT INTO community(name, shown_on_about, created_at, url, blurb) VALUES ('Shown',1,1,'u','b')")
    _sql(db_path, "INSERT INTO community(name, shown_on_about, created_at) VALUES ('Hidden',0,1)")
    assert TestClient(_app()).get("/api/communities/options").json() == [{"id": 1, "name": "Shown"}]


# ---- operator mail and secrets ---------------------------------------------


def test_operator_mail_has_the_details_and_never_a_secret(player, mails, caplog):
    caplog.set_level(logging.DEBUG)
    submit(player, "mqtt")
    to, msg = mails[0]
    assert to == "admin@meshwars.com" and msg["Subject"] == "Community request: Snake River Mesh"
    text, html = _text(msg), _html(msg)
    for needle in ("Snake River Mesh", "mqtt://broker.example:1883", "Password: provided",
                   "Channel key: provided", "Mondays, 6:00pm to midnight Central time",
                   "ann (RED)", "ann@example.com", "https://mw.example/admin#connections"):
        assert needle in text, needle
    for secret in (PASSWORD, KEY):
        assert secret not in text and secret not in html and secret not in caplog.text


def test_operator_mail_escapes_html_and_placeholders(player, mails):
    submit(player, name="<b>x</b> {cta_url}", note="a<script>")
    html = _html(mails[0][1])
    assert "<b>x</b>" not in html and "<script>" not in html and "&lt;b&gt;" in html
    assert "{cta_url}" in html


def test_mail_failure_or_no_smtp_never_fails_the_request(player, monkeypatch, db_path, caplog):
    def boom(*a):
        raise OSError("down")

    monkeypatch.setattr(email_login, "_deliver", boom)
    submit(player, "mqtt")
    monkeypatch.setattr(settings, "smtp_host", "")
    submit(player, "mqtt")
    assert count(db_path, "community_request") == 2
    assert PASSWORD not in caplog.text and KEY not in caplog.text


# ---- admin list ------------------------------------------------------------


def test_list_hides_secrets_and_shows_the_rest(player, admin, caplog):
    submit(player, "mqtt")
    r = admin.get("/api/admin/community-requests")
    assert PASSWORD not in r.text and KEY not in r.text
    data = r.json()
    item = data["requests"][0]
    assert data["pending"] == 1 and item["has_broker_password"] and item["has_channel_key"]
    assert "broker_password" not in item and "channel_key" not in item
    assert item["player"] == "ann" and item["team"] == "RED" and item["email"] == "ann@example.com"
    assert item["warnings"] == []


def test_warnings_for_a_used_address_and_a_taken_name(player, admin, db_path):
    admin.post("/api/admin/communities/create", json={"name": "snake river mesh"})
    admin.post("/api/admin/observation/sources/create",
               json={"label": "Old", "kind": "corescope", "connector_url": "https://cs.example"})
    submit(player)
    warnings = items(admin)[0]["warnings"]
    assert any("already exists" in w for w in warnings)
    assert any('source "Old"' in w for w in warnings)


@pytest.mark.parametrize("feed,what,over,expected", [
    ("corescope", NET, {}, "MeshCore: net check-in runs Mondays, 6:00pm to midnight Central time, "
                           "in the #net channel."),
    ("meshview", NET, {"hashtag": "snake"}, "Meshtastic: net check-in runs Mondays, 6:00pm to midnight "
                                            "Central time, with the hashtag #snake."),
    ("corescope", NET, {"start_hour": 0}, "MeshCore: net check-in runs all day Monday, Central time, "
                                          "in the #net channel."),
    ("corescope", CONFIRM, {}, "MeshCore: node confirmations are live."),
    ("mqtt", CONFIRM, {}, "Meshtastic: node confirmations are live."),
])
def test_suggested_description_for_a_new_community(player, admin, feed, what, over, expected):
    submit(player, feed, what, **over)
    assert items(admin)[0]["blurb"] == expected


def test_suggested_description_for_an_existing_community_is_its_own(player, admin):
    cid = admin.post("/api/admin/communities/create", json={"name": "Here", "blurb": "As written."}).json()["id"]
    submit(player, community_id=cid)
    item = items(admin)[0]
    assert item["blurb"] == "As written." and item["community_name"] == "Here" and item["name"] == ""


def test_admin_routes_need_a_role(player, db_path):
    for client in (TestClient(_app()), player):
        assert client.get("/api/admin/community-requests").status_code in (401, 403, 404)
        for action in ("test", "describe", "approve", "decline"):
            r = client.post(f"/api/admin/community-requests/{action}", json={"id": 1, "blurb": ""})
            assert r.status_code in (401, 403, 404)


def test_an_operator_may_review(player, db_path, mails):
    submit(player)
    operator = _signed_in(db_path, email=None, with_player=False, role="operator")
    assert approve(operator, 1).status_code == 200


# ---- approve ---------------------------------------------------------------


def test_approve_new_community_with_a_net(player, admin, db_path):
    _sql(db_path, "INSERT INTO community(name, display_order, created_at) VALUES ('First', 7, 1)")
    rid = submit(player)
    r = approve(admin, rid)
    assert r.status_code == 200, r.text
    community = _sql(db_path, "SELECT * FROM community WHERE id = ?", r.json()["community_id"])[0]
    assert (community["name"], community["display_order"], community["shown_on_about"], community["blurb"]) \
        == ("Snake River Mesh", 8, 1, "Come say hi.")
    net = _sql(db_path, "SELECT * FROM checkin_net")[0]
    assert net["community_id"] == community["id"] and net["label"] == "Snake River Mesh net"
    assert net["start_date"] and net["enabled"] == 1 and net["protocol"] == "mc"
    assert count(db_path, "observation_source") == 0
    done = items(admin)[0]
    assert done["status"] == "approved" and done["net_id"] == net["id"] and done["source_id"] is None
    assert done["decided_at"] and done["decided_by"]
    log = _sql(db_path, "SELECT * FROM admin_action_log WHERE action = 'community_request_approve'")
    assert len(log) == 1
    about = TestClient(_app()).get("/api/about/communities").json()
    assert {"name": "Snake River Mesh", "url": "https://snake.example", "blurb": "Come say hi.",
            "display_order": 8} in about


def test_approve_confirmations_only_makes_a_source(player, admin, db_path):
    rid = submit(player, "mqtt_meshtastic", CONFIRM)
    r = approve(admin, rid)
    assert r.status_code == 200, r.text
    assert count(db_path, "checkin_net") == 0
    source = _sql(db_path, "SELECT * FROM observation_source")[0]
    assert source["community_id"] == r.json()["community_id"] and source["channel"] == "LongFast"
    assert source["channel_key"] == KEY and source["broker_username"]
    assert source["label"] == "Snake River Mesh node confirmations"


def test_approve_both_makes_only_the_net(player, admin, db_path):
    rid = submit(player, wants_confirm=True)
    assert approve(admin, rid).status_code == 200
    assert count(db_path, "checkin_net") == 1 and count(db_path, "observation_source") == 0


def test_approve_for_an_existing_community_keeps_its_order(player, admin, db_path):
    cid = admin.post("/api/admin/communities/create",
                     json={"name": "Here", "display_order": 3, "url": "https://here.example"}).json()["id"]
    rid = submit(player, community_id=cid)
    _sql(db_path, "UPDATE community SET shown_on_about = 0")
    assert approve(admin, rid, blurb="New words.").status_code == 200
    rows = _sql(db_path, "SELECT * FROM community")
    assert len(rows) == 1
    assert (rows[0]["display_order"], rows[0]["shown_on_about"], rows[0]["blurb"], rows[0]["url"]) \
        == (3, 1, "New words.", "https://here.example")
    assert _sql(db_path, "SELECT label, community_id FROM checkin_net")[0]["community_id"] == cid


def test_edits_are_used_and_a_blank_secret_keeps_the_players(player, admin, db_path):
    rid = submit(player, "mqtt")
    r = approve(admin, rid, name="Renamed", label="Tuesday net", weekday=1, broker_password="",
                channel_key="", start_date="2027-03-01")
    assert r.status_code == 200, r.text
    net = _sql(db_path, "SELECT * FROM checkin_net")[0]
    assert (net["label"], net["weekday"], net["start_date"]) == ("Tuesday net", 1, "2027-03-01")
    assert net["broker_password"] == PASSWORD and net["channel_key"] == KEY
    assert _sql(db_path, "SELECT name FROM community")[0]["name"] == "Renamed"


def test_an_admin_can_replace_a_secret(player, admin, db_path):
    rid = submit(player, "mqtt")
    assert approve(admin, rid, broker_password="other").status_code == 200
    assert _sql(db_path, "SELECT broker_password FROM checkin_net")[0]["broker_password"] == "other"


@pytest.mark.parametrize("zone,expected", [("America/Boise", "2026-12-31"), ("Pacific/Auckland", "2027-01-01")])
def test_start_date_defaults_to_today_in_the_nets_time_zone(player, admin, db_path, monkeypatch, zone, expected):
    rid = submit(player, timezone=zone)
    instant = datetime(2027, 1, 1, 3, 0, tzinfo=timezone.utc).timestamp()

    class Frozen:
        @staticmethod
        def time():
            return instant

    monkeypatch.setattr(community_requests, "time", Frozen)
    assert items(admin)[0]["start_date"] == expected
    assert approve(admin, rid, start_date="").status_code == 200
    assert _sql(db_path, "SELECT start_date FROM checkin_net")[0]["start_date"] == expected


@pytest.mark.parametrize("over", [
    {"timezone": "Mars/Base"}, {"channel": ""}, {"start_date": "soon"}, {"url": "javascript:x"},
    {"community_id": 999}, {"name": ""}, {"blurb": None}, {"wants_net": False},
])
def test_a_bad_approval_writes_nothing(player, admin, db_path, mails, over):
    rid = submit(player)
    del mails[:]
    r = approve(admin, rid, **over)
    assert r.status_code == 400, r.text
    for table in ("community", "checkin_net", "observation_source"):
        assert count(db_path, table) == 0, table
    assert _sql(db_path, "SELECT status FROM community_request")[0]["status"] == "pending"
    assert count(db_path, "admin_action_log") == 0 and mails == []


def test_a_crash_half_way_rolls_back(player, admin, db_path, monkeypatch):
    rid = submit(player, "mqtt")

    def boom(*a):
        raise RuntimeError("boom")

    monkeypatch.setattr(admin_ops, "_insert_net", boom)
    with pytest.raises(RuntimeError):
        approve(admin, rid)
    assert count(db_path, "community") == 0
    row = _sql(db_path, "SELECT * FROM community_request")[0]
    assert row["status"] == "pending" and row["broker_password"] == PASSWORD


@pytest.mark.parametrize("decide", ["approve", "decline"])
def test_secrets_are_blanked_and_a_second_decision_is_409(player, admin, db_path, decide):
    rid = submit(player, "mqtt")
    r = admin.post(f"/api/admin/community-requests/{decide}", json={"id": rid, "blurb": "x"})
    assert r.status_code == 200, r.text
    row = _sql(db_path, "SELECT * FROM community_request")[0]
    assert row["broker_password"] == "" and row["channel_key"] == ""
    assert approve(admin, rid).status_code == 409
    assert admin.post("/api/admin/community-requests/decline", json={"id": rid}).status_code == 409


def test_decline_creates_nothing_and_unknown_ids(player, admin, db_path):
    rid = submit(player)
    long = admin.post("/api/admin/community-requests/decline", json={"id": rid, "reason": "r" * 1001})
    assert long.status_code == 400
    assert admin.post("/api/admin/community-requests/decline",
                      json={"id": rid, "reason": "Feed is private."}).status_code == 200
    assert count(db_path, "community") == 0 and count(db_path, "checkin_net") == 0
    assert items(admin)[0]["decision_note"] == "Feed is private."
    assert approve(admin, 999).status_code == 404
    assert admin.post("/api/admin/community-requests/decline", json={}).status_code == 400


# ---- feed test -------------------------------------------------------------


@pytest.fixture
def fake_feed():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            replies = {"/api/channels": {"channels": [{"name": "#net"}, {"name": "Public"}]},
                       "/api/v1/channels": {"items": [{"name": "#net", "keyKnown": True},
                                                      {"name": "#hidden", "keyKnown": False}]},
                       "/api/packets": {"packets": []}}
            payload = json.dumps(replies[path]).encode() if path in replies else b"<html>"
            self.send_response(200 if path in replies else 404)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _test(admin, **fields):
    return admin.post("/api/admin/community-requests/test", json=fields).json()


def test_feed_test_reports_channels(player, admin, fake_feed, db_path):
    rid = submit(player)
    for kind in ("corescope", "beacon"):
        r = _test(admin, id=rid, kind=kind, connector_url=fake_feed, channel="#net")
        assert r["ok"] is True and r["channel_found"] is True and "#net" in r["channels"], r
    r = _test(admin, id=rid, connector_url=fake_feed, channel="#nope")
    assert r["ok"] is True and r["channel_found"] is False
    r = _test(admin, id=rid, kind="meshview", connector_url=fake_feed)
    assert r["ok"] is True and r["channels"] == []
    assert count(db_path, "community") == 0 and count(db_path, "admin_action_log") == 0


def test_feed_test_failures_and_mqtt(player, admin, fake_feed):
    rid = submit(player)
    for kind in ("corescope", "meshview"):
        r = _test(admin, id=rid, kind=kind, connector_url=fake_feed + "/missing")
        assert r["ok"] is False and r["message"].startswith("Failed"), r
    for kind in ("mqtt", "mqtt_meshtastic"):
        r = _test(admin, id=rid, kind=kind)
        assert r["ok"] is None and "can't be tested from here" in r["message"]
    r = admin.post("/api/admin/community-requests/test", json={"id": rid, "connector_url": "file:///etc/passwd"})
    assert r.status_code == 400


# ---- mail to the requester -------------------------------------------------


def _decision(player, admin, mails, decide, **extra):
    rid = submit(player)
    del mails[:]
    r = admin.post(f"/api/admin/community-requests/{decide}", json={"id": rid, "blurb": "x", **extra})
    assert r.status_code == 200, r.text
    return mails


def test_approval_mail(player, admin, mails):
    ((to, msg),) = _decision(player, admin, mails, "approve")
    assert to == "ann@example.com" and "approved: Snake River Mesh" in msg["Subject"]
    assert "https://mw.example/about#where" in _text(msg) and "https://mw.example/about#where" in _html(msg)


def test_decline_mail_has_the_escaped_reason(player, admin, mails):
    ((to, msg),) = _decision(player, admin, mails, "decline", reason="No <feed> {cta_url}\nSorry")
    assert "not approved" in msg["Subject"] and "Reason: No <feed>" in _text(msg)
    assert "<feed>" not in _html(msg) and "&lt;feed&gt; {cta_url}<br>Sorry" in _html(msg)


def test_no_mail_to_an_unverified_address(db_path, admin, mails, caplog):
    caplog.set_level(logging.INFO)
    client = _signed_in(db_path, verified=False)
    assert _decision(client, admin, mails, "approve") == []
    assert "no verified address" in caplog.text and "ann@example.com" not in caplog.text


def test_a_verified_sign_in_address_is_used(db_path, admin, mails):
    client = _signed_in(db_path, email=None, verified=False)
    aid = _sql(db_path, "SELECT account_id FROM player")[0]["account_id"]
    _sql(db_path, "INSERT INTO account_identity(provider, subject, account_id, email, email_verified, linked_at)"
                  " VALUES ('github','1',?,'unproven@example.com',0,1)", aid)
    _sql(db_path, "INSERT INTO account_identity(provider, subject, account_id, email, email_verified, linked_at)"
                  " VALUES ('google','2',?,'proven@example.com',1,2)", aid)
    assert [to for to, _ in _decision(client, admin, mails, "approve")] == ["proven@example.com"]


def test_a_failing_mail_never_fails_the_decision(player, admin, monkeypatch, db_path):
    rid = submit(player)

    def boom(*a):
        raise OSError("down")

    monkeypatch.setattr(email_login, "_deliver", boom)
    assert approve(admin, rid).status_code == 200
    assert _sql(db_path, "SELECT status FROM community_request")[0]["status"] == "approved"


@pytest.mark.parametrize("decide,link,words", [
    ("approve", "https://mw.example/map/two-rivers-bcc-x", "was approved"),
    ("decline", "https://mw.example/", "was not approved"),
])
def test_region_request_decision_mail(player, admin, mails, db_path, decide, link, words):
    conn = sqlite3.connect(db_path, isolation_level=None)
    for code in ("boi", "pih"):
        d = json.loads((FIX / f"{code.upper()}.json").read_text(encoding="utf-8"))
        d["rings"] = [[tuple(p) for p in ring] for ring in d["rings"]]
        regions.store_region(conn, code, d["name"], d, now=1000)
    conn.close()
    r = player.post("/api/regions/join-request",
                    json={"group_name": "Two Rivers\r\nBcc: x", "regions": ["BOI", "PIH"]})
    assert r.status_code == 201
    del mails[:]
    assert admin.post(f"/api/admin/regions/requests/{decide}", json={"id": r.json()["id"]}).status_code == 200
    ((to, msg),) = mails
    assert to == "ann@example.com" and words in msg["Subject"]
    assert "\n" not in msg["Subject"] and msg["Bcc"] is None
    assert link in _text(msg)


# ---- description from the fields -------------------------------------------


def describe(admin, rid, **over):
    return admin.post("/api/admin/community-requests/describe", json={"id": rid, **over})


def _snapshot(path):
    return [[tuple(r) for r in _sql(path, f"SELECT * FROM {t} ORDER BY rowid")]
            for t in ("community_request", "community", "checkin_net", "observation_source",
                      "admin_action_log")]


def test_describe_follows_the_edited_fields_and_writes_nothing(player, admin, db_path):
    rid = submit(player)
    before = _snapshot(db_path)
    r = describe(admin, rid, weekday=2, end_hour=20, channel="#mesh")
    assert r.status_code == 200, r.text
    assert r.json()["blurb"] == ("MeshCore: net check-in runs Wednesdays, 6:00pm to 9:00pm "
                                 "Central time, in the #mesh channel.")
    assert _snapshot(db_path) == before


def test_describe_ignores_an_existing_communitys_text(player, admin, db_path):
    cid = admin.post("/api/admin/communities/create", json={"name": "Here", "blurb": "As written."}).json()["id"]
    rid = submit(player, community_id=cid)
    before = _snapshot(db_path)
    assert describe(admin, rid).json()["blurb"].startswith("MeshCore: net check-in runs Mondays, 6:00pm to midnight")
    assert _snapshot(db_path) == before


@pytest.mark.parametrize("over", [
    {"start_hour": 20, "end_hour": 18}, {"name": ""}, {"url": "ftp://x"}, {"channel": ""},
    {"community_id": 999}, {"wants_net": False, "wants_confirm": False},
])
def test_describe_refuses_what_approve_refuses(player, admin, db_path, over):
    rid = submit(player)
    before = _snapshot(db_path)
    described, approved = describe(admin, rid, **over), approve(admin, rid, **over)
    assert described.status_code == approved.status_code == 400
    assert described.json() == approved.json()
    assert _snapshot(db_path) == before


def test_describe_needs_a_pending_request(player, admin):
    rid = submit(player)
    assert describe(admin, 999).status_code == 404
    assert approve(admin, rid).status_code == 200
    assert describe(admin, rid).status_code == 409


# ---- stored hours ----------------------------------------------------------


@pytest.mark.parametrize("end_hour,shown", [(20, "9:00pm"), (23, "midnight")])
def test_end_hour_is_the_last_hour_counted(player, admin, db_path, end_hour, shown):
    rid = submit(player, end_hour=end_hour)
    assert _sql(db_path, "SELECT end_hour FROM community_request")[0]["end_hour"] == end_hour
    assert f"6:00pm to {shown}" in items(admin)[0]["blurb"]
    assert approve(admin, rid, end_hour=end_hour).status_code == 200
    assert _sql(db_path, "SELECT end_hour FROM checkin_net")[0]["end_hour"] == end_hour


# ---- account and player deletion -------------------------------------------


class _Ingestor:
    def invalidate_player(self, player_id):
        pass


def _delete_self(player, admin, ids):
    player.app.include_router(account_api.router)
    player.app.state.mc_ingestor = _Ingestor()
    return player.request("DELETE", "/api/account", json={"display_name": "ann"})


def _delete_account(player, admin, ids):
    admin.app.state.mc_ingestor = _Ingestor()
    return admin.post("/api/admin/account/delete",
                      json={"account_id": ids["account_id"], "display_name": "ann"})


def _delete_player(player, admin, ids):
    admin.app.state.mc_ingestor = _Ingestor()
    return admin.post("/api/admin/player/delete",
                      json={"player_id": ids["player_id"], "display_name": "ann"})


@pytest.mark.parametrize("delete", [_delete_self, _delete_account, _delete_player])
def test_deleting_removes_only_that_accounts_pending_requests(player, admin, db_path, delete):
    other = _signed_in(db_path, name="bob", email="bob@example.com")
    decided = submit(player, "mqtt")
    assert approve(admin, decided).status_code == 200
    pending = submit(player, "mqtt")
    others = submit(other, "mqtt")
    ids = _sql(db_path, "SELECT player_id, account_id FROM community_request WHERE id = ?", pending)[0]

    r = delete(player, admin, ids)
    assert r.status_code == 200, r.text

    rows = {row["id"]: row for row in _sql(db_path, "SELECT * FROM community_request")}
    assert set(rows) == {decided, others}
    assert rows[decided]["status"] == "approved"
    assert rows[decided]["broker_password"] == rows[decided]["channel_key"] == ""
    assert rows[others]["status"] == "pending" and rows[others]["broker_password"] == PASSWORD


def test_an_unlinked_accounts_pending_request_still_goes_with_it(player, admin, db_path):
    submit(player, "mqtt")
    ids = _sql(db_path, "SELECT account_id FROM community_request")[0]
    _sql(db_path, "UPDATE player SET account_id = NULL")
    admin.app.state.mc_ingestor = _Ingestor()
    r = admin.post("/api/admin/account/delete", json={
        "account_id": ids["account_id"], "display_name": f"DELETE ACCOUNT {ids['account_id']}"})
    assert r.status_code == 200, r.text
    assert count(db_path, "community_request") == 0
