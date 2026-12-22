"""Players asking to add their mesh community (the /add-community page), and
the admin side that reviews, tests, approves or declines it.

The same shape as app/region_requests.py: a request is stored first and
mailed second, and a failed or unconfigured mail never fails the request.
Nothing here contacts the submitted address until an admin presses "Test
feed". Approving creates the community and then its check-in net or its
observation source, in one transaction, through app/admin_ops.py's own
validators, so a request gets exactly the rules a hand-made row gets.

broker_password and channel_key are secrets: they are never returned by a
route, never mailed or logged, and are blanked on the request row as soon
as it is decided.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from . import admin_ops, email_login, request_mail
from .admin_api import _log_admin_action, _role_guard
from .checkin import (
    KIND_BEACON, KIND_CORESCOPE, KIND_MESHVIEW, KIND_MQTT, KIND_MQTT_MESHTASTIC, KIND_PROTOCOL,
    MC_PROTOCOL, net_window_text,
)
from .config import settings
from .db import connect
from .sessions import SessionPrincipal, require_session

log = logging.getLogger("community_requests")

router = APIRouter()

DAILY_LIMIT = 3
WINDOW_SECONDS = 86400
_TEST_TIMEOUT_S = 5.0

_MESHCORE_KINDS = (KIND_CORESCOPE, KIND_BEACON)
_MQTT_KINDS = (KIND_MQTT, KIND_MQTT_MESHTASTIC)

# field -> (longest allowed, what to call it in an error)
_TEXT_LIMITS = {
    "name": (80, "community name"),
    "region": (80, "area"),
    "url": (200, "website"),
    "contact_url": (200, "contact link"),
    "kind": (32, "feed type"),
    "connector_url": (300, "feed address"),
    "channel": (64, "channel name"),
    "hashtag": (64, "hashtag"),
    "topic_root": (128, "topic root"),
    "broker_username": (128, "username"),
    "broker_password": (256, "password"),
    "channel_key": (128, "channel key"),
    "label": (100, "net name"),
    "timezone": (64, "time zone"),
    "note": (1000, "note"),
    "start_date": (10, "start date"),
    "blurb": (500, "description"),
    "reason": (1000, "reason"),
}
_MULTILINE = ("note", "reason")

# What the shared validators say -> what a person filling in a form needs.
_PLAIN_ERRORS = (
    ("mqtt:// or mqtts://", "The broker address must start with mqtt:// or mqtts://."),
    ("connector_url must be", "The feed address must start with http:// or https://."),
    ("kind must be one of", "Pick the type of feed."),
    ("weekday must be", "Pick the day of your net."),
    ("start_hour must be <=", "The end time must be after the start time. A net can't run past midnight."),
    ("_hour must be", "Pick a start time and an end time."),
    ("timezone must be", "Pick your time zone from the list."),
    ("start_date must be", "The start date must look like 2026-01-31."),
    ("channel is required", "Enter the channel name."),
    ("hashtag is required", "Enter the hashtag people check in with."),
    ("topic_root is required", "Enter the topic root, for example msh/US/ID."),
    ("channel_key must be", "The channel key doesn't look right. Copy it exactly as your radio app shows it."),
    ("community not found", "That community is no longer listed. Pick another one or add a new one."),
    ("name is required", "Name your community."),
    ("label is required", "Give the net a name."),
)

_COLUMNS = (
    "community_id", "name", "region", "url", "contact_url", "wants_net", "wants_confirm",
    "kind", "connector_url", "channel", "hashtag", "topic_root", "broker_username",
    "broker_password", "channel_key", "label", "weekday", "start_hour", "end_hour",
    "timezone", "note",
)


class RequestError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _fail(exc: RequestError) -> JSONResponse:
    return JSONResponse({"error": exc.message}, status_code=exc.status)


def _plain(response: JSONResponse) -> RequestError:
    """A shared validator's error response, reworded."""
    raw = json.loads(response.body).get("error", "")
    for needle, message in _PLAIN_ERRORS:
        if needle in raw:
            return RequestError(message)
    return RequestError("Check the feed details and try again.")


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if value is None:
        return ""
    limit, label = _TEXT_LIMITS[key]
    if not isinstance(value, str):
        raise RequestError(f"Check the {label}.")
    value = value.strip()
    if len(value) > limit:
        raise RequestError(f"The {label} can be at most {limit} characters.")
    allowed = "\n\r\t" if key in _MULTILINE else ""
    if any((ord(c) < 32 or ord(c) == 127) and c not in allowed for c in value):
        raise RequestError(f"Check the {label}.")
    return value


def _web_link(value: str, label: str, *, mailto: bool = False) -> str:
    if not value:
        return ""
    ok = False
    if not any(c.isspace() for c in value):
        try:
            parts = urlsplit(value)
            ok = bool(parts.netloc) if parts.scheme in ("http", "https") else (
                mailto and parts.scheme == "mailto" and "@" in parts.path)
        except ValueError:
            ok = False
    if not ok:
        also = " or mailto:" if mailto else ""
        raise RequestError(f"The {label} must start with http://, https://{also}.")
    return value


def _no_userinfo(connector_url: str) -> None:
    """A password typed into the address would be mailed and listed."""
    try:
        parts = urlsplit(connector_url)
        has_user = parts.username is not None or parts.password is not None
    except ValueError:
        raise RequestError("Check the feed address.") from None
    if has_user:
        raise RequestError("Leave the username and password out of the address. They have their own boxes.")


def _community_id(body: dict) -> int | None:
    value = body.get("community_id")
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value < 2 ** 31:
        raise RequestError("Pick a community from the list.")
    return value


def _clean(body) -> dict:
    """Types, lengths and links. The feed and schedule rules themselves are
    the shared validators' job, see _connector_fields()."""
    if not isinstance(body, dict):
        raise RequestError("Bad request")
    out = {key: _text(body, key) for key in _TEXT_LIMITS if key not in ("blurb", "reason")}
    out["community_id"] = _community_id(body)
    out["wants_net"] = body.get("wants_net") is True
    out["wants_confirm"] = body.get("wants_confirm") is True
    for key in ("weekday", "start_hour", "end_hour"):
        out[key] = body.get(key)
    if not (out["wants_net"] or out["wants_confirm"]):
        raise RequestError("Tick at least one thing to add.")
    if out["community_id"] is None:
        if not out["name"]:
            raise RequestError("Name your community.")
        _web_link(out["url"], "website")
        _web_link(out["contact_url"], "contact link", mailto=True)
    else:
        out["name"] = out["region"] = out["url"] = out["contact_url"] = ""
    if not out["wants_net"]:
        out["weekday"] = out["start_hour"] = out["end_hour"] = None
        out["hashtag"] = out["label"] = out["timezone"] = out["start_date"] = ""
    return out


def _connector_fields(conn, data: dict, community_id: int | None) -> dict:
    """The row a net (wants_net) or an observation source would be, checked
    by the same validator the admin's own create route uses."""
    body = dict(data, community_id=community_id, enabled=True)
    if data["kind"] != KIND_MQTT_MESHTASTIC:
        _no_userinfo(data["connector_url"])
    if data["wants_net"]:
        fields, err = admin_ops._validate_net_fields(body, conn)
    else:
        fields, err = admin_ops._validate_source_fields(body, conn)
    if err is not None:
        raise _plain(err)
    return fields


def _public_base() -> str:
    return (settings.oauth_public_base_url or "https://meshwars.com").rstrip("/")


def _community_name(conn, data) -> str:
    if data["community_id"] is not None:
        row = conn.execute("SELECT name FROM community WHERE id = ?", (data["community_id"],)).fetchone()
        return row["name"] if row else ""
    return data["name"]


def _default_label(name: str, wants_net: bool) -> str:
    return f"{name} net" if wants_net else f"{name} node confirmations"


def today_in(timezone: str, now: float | None = None) -> str:
    try:
        tz = ZoneInfo(timezone)
    except Exception:
        tz = ZoneInfo("America/Boise")
    return datetime.fromtimestamp(time.time() if now is None else now, tz=tz).date().isoformat()


def generated_blurb(row) -> str:
    """The sentence for a net's (or a source's) fields. about.js prints a
    description as is, so this is the finished public wording."""
    protocol = "MeshCore" if KIND_PROTOCOL.get(row["kind"]) == MC_PROTOCOL else "Meshtastic"
    if not row["wants_net"]:
        return f"{protocol}: node confirmations are live."
    when = net_window_text(row)
    if row["kind"] in _MESHCORE_KINDS:
        where = f"in the {row['channel']} channel"
    else:
        tag = row["hashtag"]
        where = f"with the hashtag {tag if tag.startswith('#') else '#' + tag}"
    return f"{protocol}: net check-in runs {when}, {where}."


def suggest_blurb(conn, row) -> str:
    """What the admin's description box starts with: an existing
    community's own text, else the generated sentence."""
    if row["community_id"] is not None:
        found = conn.execute("SELECT blurb FROM community WHERE id = ?", (row["community_id"],)).fetchone()
        return found["blurb"] if found else ""
    return generated_blurb(row)


def _player_and_email(conn, row) -> tuple[str | None, str | None, str | None]:
    player = conn.execute("SELECT display_name, team FROM player WHERE player_id = ?",
                          (row["player_id"],)).fetchone()
    return (player["display_name"] if player else None, player["team"] if player else None,
            request_mail.verified_address(conn, row["account_id"]))


# ---- mail -----------------------------------------------------------------


def _operator_mail(conn, row) -> tuple[str, str, str]:
    name = _community_name(conn, row)
    player, team, address = _player_and_email(conn, row)
    wants = [w for w, on in (("weekly net check-ins", row["wants_net"]),
                             ("node confirmations", row["wants_confirm"])) if on]
    rows = [("Community", name + ("" if row["community_id"] is None else " (already listed)"))]
    if row["community_id"] is None:
        rows += [("Area", row["region"] or "-"), ("Website", row["url"] or "-"),
                 ("Contact link", row["contact_url"] or "-")]
    rows += [("Wants", " and ".join(wants)), ("Feed type", row["kind"]), ("Feed address", row["connector_url"])]
    for label, key in (("Channel", "channel"), ("Hashtag", "hashtag"), ("Topic root", "topic_root"),
                       ("Username", "broker_username")):
        if row[key]:
            rows.append((label, row[key]))
    if row["broker_password"]:
        rows.append(("Password", "provided"))
    if row["channel_key"]:
        rows.append(("Channel key", "provided"))
    if row["wants_net"]:
        rows.append(("Net", net_window_text(row)))
    rows += [("Requested by", f"{player or '?'} ({team or 'no team'})"),
             ("Account email", address or "no verified address"),
             ("Note", row["note"] or "-")]
    text, details = request_mail.rows_to_text_and_html(rows)
    link = f"{_public_base()}/admin#connections"
    text += f"\n\nReview it: {link}\n"
    return request_mail.one_line(f"Community request: {name}"), text, details


async def _notify_operator(request_id: int, subject: str, text: str, details: str) -> None:
    to = (settings.regions_request_email or "").strip()
    if not to or not settings.smtp_host:
        log.info("community request %s stored; email not configured, not sent", request_id)
        return
    await request_mail.send(
        to, purpose=email_login.PURPOSE_COMMUNITY_REQUEST, subject=subject, text=text,
        details_html=details, cta_url=f"{_public_base()}/admin#connections",
        what=f"community request {request_id}")


async def _notify_requester(request_id: int, address: str | None, name: str,
                            approved: bool, reason: str = "") -> None:
    if approved:
        subject = f"Your community request was approved: {name}"
        lines = [f"Your request for {name} was approved.",
                 "It now appears under Where it's played."]
        label, link = "See it", f"{_public_base()}/about#where"
    else:
        subject = f"Your community request was not approved: {name}"
        lines = [f"Your request for {name} was not approved."]
        if reason:
            lines.append(f"Reason: {reason}")
        label, link = "Send another request", f"{_public_base()}/add-community"
    await request_mail.send_decision(
        address, subject=subject, heading="Community request", lines=lines,
        cta_label=label, cta_url=link, what=f"community request {request_id}")


# ---- player routes --------------------------------------------------------


@router.get("/api/communities/options")
async def community_options() -> list[dict]:
    conn = connect()
    try:
        return [{"id": r["id"], "name": r["name"]} for r in conn.execute(
            "SELECT id, name FROM community WHERE shown_on_about = 1 ORDER BY display_order, name")]
    finally:
        conn.close()


@router.post("/api/communities/request")
async def community_request(request: Request, session: SessionPrincipal = Depends(require_session)):
    """Any signed-in player; 3 per player per rolling 24 hours."""
    if session.player_id is None:
        return JSONResponse({"error": "Link a player to your account to send a request."}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = None
    try:
        data = _clean(body)
    except RequestError as exc:
        return _fail(exc)
    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            player = conn.execute("SELECT disabled_at FROM player WHERE player_id = ?",
                                  (session.player_id,)).fetchone()
            if player is None or player["disabled_at"] is not None:
                raise RequestError("Your player cannot send requests.", 403)
            if data["community_id"] is not None:
                if not conn.execute("SELECT 1 FROM community WHERE id = ? AND shown_on_about = 1",
                                    (data["community_id"],)).fetchone():
                    raise RequestError("That community is no longer listed. Pick another one or add a new one.")
            name = _community_name(conn, data)
            data["label"] = _default_label(name, data["wants_net"])
            data["start_date"] = ""
            fields = _connector_fields(conn, data, data["community_id"])
            used = conn.execute(
                "SELECT COUNT(*) FROM community_request WHERE player_id = ? AND created_at > ?",
                (session.player_id, now - WINDOW_SECONDS)).fetchone()[0]
            if used >= DAILY_LIMIT:
                raise RequestError(f"You can send {DAILY_LIMIT} requests a day.", 429)
            stored = dict(data, label=data["label"] if data["wants_net"] else "")
            for key in ("kind", "connector_url", "channel", "topic_root", "broker_username",
                        "broker_password", "channel_key"):
                stored[key] = fields[key]
            stored["hashtag"] = fields.get("hashtag", "")
            if stored["kind"] == KIND_MQTT_MESHTASTIC:
                # The official broker's login is public and fixed; approval
                # fills it in again, so nothing of it is kept here.
                stored["broker_username"] = stored["broker_password"] = ""
            columns = ", ".join(_COLUMNS)
            marks = ", ".join(f":{c}" for c in _COLUMNS)
            cur = conn.execute(
                f"INSERT INTO community_request(player_id, account_id, status, created_at, {columns}) "
                f"VALUES (:player_id, :account_id, 'pending', :created_at, {marks})",
                {**{c: stored[c] for c in _COLUMNS}, "player_id": session.player_id,
                 "account_id": session.account_id, "created_at": now})
            row = conn.execute("SELECT * FROM community_request WHERE id = ?", (cur.lastrowid,)).fetchone()
            mail = _operator_mail(conn, row)
            conn.execute("COMMIT")
        except RequestError as exc:
            conn.execute("ROLLBACK")
            return _fail(exc)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    await _notify_operator(row["id"], *mail)
    return JSONResponse({"ok": True, "id": row["id"]}, status_code=201)


# ---- admin ----------------------------------------------------------------


def _warnings(conn, row) -> list[str]:
    out = []
    if row["community_id"] is not None:
        if not conn.execute("SELECT 1 FROM community WHERE id = ?", (row["community_id"],)).fetchone():
            out.append("The community they picked no longer exists.")
    else:
        wanted = row["name"].casefold()
        for c in conn.execute("SELECT name FROM community").fetchall():
            if c["name"].strip().casefold() == wanted:
                out.append(f"A community called {c['name']} already exists.")
                break
    if row["kind"] != KIND_MQTT_MESHTASTIC:
        used = [f"{what} \"{r['label']}\""
                for table, what in (("checkin_net", "net"), ("observation_source", "source"))
                for r in conn.execute(f"SELECT label FROM {table} WHERE connector_url = ?",
                                      (row["connector_url"],)).fetchall()]
        if used:
            out.append("This feed address is already used by " + ", ".join(used) + ".")
    return out


def _admin_item(conn, row) -> dict:
    out = {key: row[key] for key in row.keys()
           if key not in ("broker_password", "channel_key", "player_id", "account_id")}
    out["has_broker_password"] = bool(row["broker_password"])
    out["has_channel_key"] = bool(row["channel_key"])
    out["wants_net"] = bool(row["wants_net"])
    out["wants_confirm"] = bool(row["wants_confirm"])
    out["player"], out["team"], out["email"] = _player_and_email(conn, row)
    out["community_name"] = _community_name(conn, row)
    pending = row["status"] == "pending"
    out["warnings"] = _warnings(conn, row) if pending else []
    out["blurb"] = suggest_blurb(conn, row) if pending else ""
    out["start_date"] = today_in(row["timezone"]) if pending and row["wants_net"] else ""
    return out


@router.get("/api/admin/community-requests")
async def admin_requests(request: Request):
    """Pending first (oldest first), then decided ones, newest first."""
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM community_request ORDER BY (status = 'pending') DESC, "
            "CASE WHEN status = 'pending' THEN created_at END ASC, created_at DESC, id DESC LIMIT 100").fetchall()
        out = [_admin_item(conn, r) for r in rows]
        pending = conn.execute("SELECT COUNT(*) FROM community_request WHERE status = 'pending'").fetchone()[0]
    finally:
        conn.close()
    return JSONResponse({"requests": out, "pending": pending})


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _request_id(body: dict) -> int:
    rid = body.get("id")
    if not isinstance(rid, int) or isinstance(rid, bool) or not 0 < rid < 2 ** 31:
        raise RequestError("id is required")
    return rid


def _pending_row(conn, rid: int):
    row = conn.execute("SELECT * FROM community_request WHERE id = ?", (rid,)).fetchone()
    if row is None:
        raise RequestError("request not found", 404)
    if row["status"] != "pending":
        raise RequestError("That request was already decided.", 409)
    return row


def _merged(row, body: dict) -> dict:
    """The stored request with the admin's edits on top. A blank secret
    keeps what the player sent."""
    out = {c: row[c] for c in _COLUMNS}
    out["wants_net"] = bool(out["wants_net"])
    out["wants_confirm"] = bool(out["wants_confirm"])
    out["start_date"] = ""
    for key in (*_COLUMNS, "start_date"):
        if key not in body:
            continue
        if key in ("broker_password", "channel_key") and not body[key]:
            continue
        out[key] = body[key]
    return out


async def _probe(kind: str, connector_url: str, channel: str) -> dict:
    """One short look at the feed. Never raises for a feed that is down."""
    result = {"ok": False, "channels": [], "channel_found": None}
    if kind in _MQTT_KINDS:
        return dict(result, ok=None, message="MQTT feeds can't be tested from here.")
    try:
        if kind == KIND_MESHVIEW:
            async with httpx.AsyncClient(
                timeout=_TEST_TIMEOUT_S,
                headers={"Accept": "application/json", "User-Agent": "meshwars/1.0"},
            ) as client:
                r = await asyncio.wait_for(
                    client.get(f"{connector_url}/api/packets", params={"portnum": 1, "limit": 1}),
                    _TEST_TIMEOUT_S)
                r.raise_for_status()
                data = r.json()
            if not isinstance(data, list) and not (
                    isinstance(data, dict)
                    and any(isinstance(data.get(k), list) for k in ("packets", "data", "results"))):
                raise ValueError("not a meshview reply")
            return dict(result, ok=True, message="OK. The feed answered.")
        channels = await asyncio.wait_for(
            admin_ops.fetch_channel_names(kind, connector_url), _TEST_TIMEOUT_S)
    except Exception as e:
        log.info("community request feed test failed for %s: %s", kind, type(e).__name__)
        return dict(result, message="Failed. The feed did not answer as expected.")
    found = channel in channels if channel else None
    message = "OK. The feed answered."
    if found is True:
        message += f" The channel {channel} is there."
    elif found is False:
        message += f" The channel {channel} is not in its list."
    return {"ok": True, "channels": channels, "channel_found": found, "message": message}


@router.post("/api/admin/community-requests/test")
async def admin_test(request: Request):
    """Body: {id, kind?, connector_url?, channel?}, the fields as edited."""
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    body = await _body(request)
    try:
        rid = _request_id(body)
        conn = connect()
        try:
            row = conn.execute("SELECT * FROM community_request WHERE id = ?", (rid,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise RequestError("request not found", 404)
        data = _merged(row, body)
        kind = _text(data, "kind")
        if kind not in KIND_PROTOCOL:
            raise RequestError("Pick the type of feed.")
        channel = _text(data, "channel")
        connector_url = ""
        if kind not in _MQTT_KINDS:
            url = _text(data, "connector_url")
            _no_userinfo(url)
            connector_url, err = admin_ops._validate_connector_url({"connector_url": url}, kind, "net")
            if err is not None:
                raise _plain(err)
    except RequestError as exc:
        return _fail(exc)
    return JSONResponse(await _probe(kind, connector_url, channel))


def _reviewed(conn, row, body: dict, blurb: str) -> tuple[dict, dict | None, str]:
    """The request with the admin's edits, checked: (fields, the new
    community to insert or None for an existing one, community name).
    Writes nothing; approve and describe both start here."""
    data = _clean(_merged(row, body))
    community = None
    if data["community_id"] is None:
        order = conn.execute("SELECT COALESCE(MAX(display_order), 0) + 1 FROM community").fetchone()[0]
        community, err = admin_ops._validate_community_fields({
            "name": data["name"], "region": data["region"], "url": data["url"],
            "contact_url": data["contact_url"], "blurb": blurb,
            "display_order": order, "shown_on_about": True})
        if err is not None:
            raise _plain(err)
        name = community["name"]
    else:
        found = conn.execute("SELECT name FROM community WHERE id = ?", (data["community_id"],)).fetchone()
        if found is None:
            raise RequestError("That community is no longer listed. Pick another one or add a new one.")
        name = found["name"]
    data["label"] = data["label"] or _default_label(name, data["wants_net"])
    return data, community, name


@router.post("/api/admin/community-requests/describe")
async def admin_describe(request: Request):
    """Body: the same as approve's, without blurb. The generated sentence
    for the fields as edited, for a new or an existing community. Refuses
    what approve would refuse, and writes nothing."""
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    body = await _body(request)
    conn = connect()
    try:
        row = _pending_row(conn, _request_id(body))
        data, _community, _name = _reviewed(conn, row, body, "")
        if data["wants_net"]:
            data["start_date"] = data["start_date"] or today_in(data["timezone"])
        fields = _connector_fields(conn, data, data["community_id"])
    except RequestError as exc:
        return _fail(exc)
    finally:
        conn.close()
    return JSONResponse({"blurb": generated_blurb({**data, **fields})})


@router.post("/api/admin/community-requests/approve")
async def admin_approve(request: Request):
    """Body: {id, blurb, ...any edited field}. Creates the community (or
    uses the chosen one) and then the net, or without a net the observation
    source: a net's connector already feeds node confirmation (see
    app/checkin.py's _distinct_connectors). Anything invalid leaves the
    request pending and writes nothing."""
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    body = await _body(request)
    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rid = _request_id(body)
            row = _pending_row(conn, rid)
            if not isinstance(body.get("blurb"), str):
                raise RequestError("The description is missing.")
            blurb = _text(body, "blurb")
            data, community, name = _reviewed(conn, row, body, blurb)

            if community is not None:
                community_id = admin_ops._insert_community(conn, community, now)
            else:
                community_id = data["community_id"]
                conn.execute("UPDATE community SET shown_on_about = 1, blurb = ? WHERE id = ?",
                             (blurb, community_id))

            if data["wants_net"]:
                data["start_date"] = data["start_date"] or today_in(data["timezone"], now)
            fields = _connector_fields(conn, data, community_id)
            net_id = source_id = None
            if data["wants_net"]:
                net_id = admin_ops._insert_net(conn, fields, now)
            else:
                source_id = admin_ops._insert_source(conn, fields, now)

            final = {c: data[c] for c in _COLUMNS}
            for key in ("kind", "connector_url", "channel", "topic_root", "label"):
                final[key] = fields[key]
            final["hashtag"] = fields.get("hashtag", "")
            final["community_id"] = community_id
            final["broker_password"] = final["channel_key"] = ""
            if final["kind"] == KIND_MQTT_MESHTASTIC:
                final["broker_username"] = ""
            sets = ", ".join(f"{c} = :{c}" for c in _COLUMNS)
            conn.execute(
                f"UPDATE community_request SET {sets}, status = 'approved', decided_at = :now, "
                "decided_by = :by, net_id = :net_id, source_id = :source_id WHERE id = :id",
                {**final, "now": now, "by": session.account_id, "net_id": net_id,
                 "source_id": source_id, "id": rid})
            _log_admin_action(
                conn, actor_account_id=session.account_id, action="community_request_approve",
                detail=f"request_id={rid} community_id={community_id} net_id={net_id} source_id={source_id}",
                now=now)
            address = request_mail.verified_address(conn, row["account_id"])
            conn.execute("COMMIT")
        except RequestError as exc:
            conn.execute("ROLLBACK")
            return _fail(exc)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    await _notify_requester(rid, address, name, True)
    return JSONResponse({"id": rid, "status": "approved", "community_id": community_id,
                         "net_id": net_id, "source_id": source_id})


@router.post("/api/admin/community-requests/decline")
async def admin_decline(request: Request):
    """Body: {id, reason?}."""
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    body = await _body(request)
    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            rid = _request_id(body)
            reason = _text(body, "reason")
            row = _pending_row(conn, rid)
            conn.execute(
                "UPDATE community_request SET status = 'declined', decided_at = ?, decided_by = ?, "
                "decision_note = ?, broker_password = '', channel_key = '' WHERE id = ?",
                (now, session.account_id, reason, rid))
            _log_admin_action(conn, actor_account_id=session.account_id, action="community_request_decline",
                              detail=f"request_id={rid}", now=now)
            name = _community_name(conn, row) or "your community"
            address = request_mail.verified_address(conn, row["account_id"])
            conn.execute("COMMIT")
        except RequestError as exc:
            conn.execute("ROLLBACK")
            return _fail(exc)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    await _notify_requester(rid, address, name, False, reason)
    return JSONResponse({"id": rid, "status": "declined"})
