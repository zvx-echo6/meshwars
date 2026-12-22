"""Operator routes: what is wrong right now, and the actions to fix it.

The admin panel could already list players and revoke keys. It could not
answer the question an operator is actually asked -- "why is nothing
happening for me" -- because the data that answers it, player_ingest_stat,
is reachable only through the PLAYER-facing /api/mc/status, which needs
that player's own key. Keys cannot be recovered, so the person doing the
supporting was the one person who could not look.

Everything here follows from that. `overview` computes what is wrong
rather than listing what exists, so an operator reads a short list of
problems instead of scrolling a long list of players hoping to spot one.
The actions are the three things that previously meant running Python
inside the container: extending a season, awarding a missed check-in,
and freezing a month. (A fourth action used to live here -- registering
a fallback net name for somebody whose radio the directory had never
seen -- but that whole mechanism was retired in favor of node
confirmation on the player's own account page, so it was removed rather
than kept as a route that silently did nothing. An operator can still
act directly on a player's radios via app/admin_api.py's add/remove
routes.)

Read routes here are diagnostic and safe. The write routes are not, and
each one says in its own docstring what it can break.
"""
from __future__ import annotations

import base64
import logging
import os
import sqlite3
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import discord_bot, discord_leaderboard, discord_notify, mc_api, mc_scoring, results
from .admin_api import _log_admin_action, _role_guard
from .checkin import (
    checkin_streak, load_checkin_config, net_id_for_protocol_weekday, net_window_text, streak_points,
    MC_PROTOCOL as CHK_MC,
    KIND_CORESCOPE, KIND_BEACON, KIND_MESHVIEW, KIND_MQTT, KIND_MQTT_MESHTASTIC, KIND_PROTOCOL,
    OFFICIAL_MESHTASTIC_MQTT_URL, OFFICIAL_MESHTASTIC_MQTT_USERNAME, OFFICIAL_MESHTASTIC_MQTT_PASSWORD,
)
from .config import settings
from .db import connect, get_cursor
from .freqmapper_ingest import (
    COMBINED_CURSOR_KEY as FREQMAPPER_CURSOR_KEY,
    load_freqmapper_config,
)
from .mc_ingest import PROTOCOL as MC_PROTOCOL, load_tile_release_config
from .node_ref import normalize_sender_name
from .place_rotation import preview_week, week_start_for_date, week_start_for_ts

log = logging.getLogger("admin_ops")

router = APIRouter()

MT_PROTOCOL = "mt"
_STALE_DAYS = 14
# Display label for a protocol code, used only as a fallback when an
# award row has no attributable net (net_id NULL -- a row written
# before that column existed, or an admin manual-credit for a protocol
# with more than one same-weekday net) -- see GET /api/admin/checkin/
# awards below. A net WITH an id always shows its own checkin_net.label
# instead; this dict exists so that fallback text has exactly one
# source rather than being retyped at every call site that needs it.
_PROTOCOL_LABELS = {MC_PROTOCOL: "MeshCore", MT_PROTOCOL: "Meshtastic"}
_DEFAULT_AWARD_DATES = 8
# The admin-chosen field a net's (or observation source's) connector
# actually is -- protocol ('mc'/'mt') is derived FROM this on every
# write (see _validate_net_fields/_validate_source_fields below and
# app/checkin.py's KIND_PROTOCOL), never accepted as an independent
# choice, so the two can never disagree. Shared by BOTH checkin_net
# and observation_source -- mqtt_meshtastic (the official public
# Meshtastic broker) is a valid kind for either table, not just
# observation sources: an operator can run a scoring net straight off
# the public broker the same way they can off a private one, it just
# has to be narrowed to one region and one channel first (see
# _validate_net_fields' channel/hashtag block and _validate_mqtt_fields
# below).
_NET_KINDS = (KIND_CORESCOPE, KIND_BEACON, KIND_MESHVIEW, KIND_MQTT, KIND_MQTT_MESHTASTIC)


# ---- needs attention ---------------------------------------------------


def _attention(conn, directory: list[dict]) -> list[dict]:
    """Everything currently wrong that an operator can act on.

    Ordered by how stuck the player is, not alphabetically: somebody who
    has never had a ping accepted needs help before somebody whose
    coverage merely lapsed. Each entry carries the fix in words, because
    an operator reading this at 2am should not have to remember what
    "no_contact" implies about a MeshMapper setting three menus deep.
    """
    now = int(time.time())
    out: list[dict] = []

    def add(player, kind, detail, fix, severity="warn"):
        out.append({"player_id": player["player_id"], "player": player["display_name"],
                    "team": player["team"], "kind": kind, "detail": detail,
                    "fix": fix, "severity": severity})

    players = {r["player_id"]: r for r in conn.execute(
        "SELECT player_id, display_name, team FROM player WHERE disabled_at IS NULL")}

    have_radio = {r[0] for r in conn.execute("SELECT DISTINCT player_id FROM player_node")}
    have_key = {r[0] for r in conn.execute(
        "SELECT DISTINCT player_id FROM api_key WHERE revoked_at IS NULL")}

    stats: dict[int, dict] = {}
    for r in conn.execute(
        "SELECT player_id, sum(pings_accepted) a, sum(pings_no_contact) nc, "
        "       sum(pings_wrong_owner) wo, sum(pings_out_of_area) oa, "
        "       sum(pings_no_repeaters) nr FROM player_ingest_stat GROUP BY player_id"
    ):
        stats[r["player_id"]] = dict(r)

    last_fix = dict(conn.execute("SELECT player_id, max(ts) FROM player_last_fix GROUP BY player_id"))

    for pid, p in players.items():
        st = stats.get(pid, {})
        acc = st.get("a") or 0

        if pid not in have_radio:
            add(p, "no_radio", "registered but has never bound a radio",
                "On MeshCore this happens by itself on the first wardrive if "
                "MeshMapper's Include Contact Key is on. On Meshtastic they have "
                "to add the node ID on the join page.", "bad")
            continue

        if pid not in have_key:
            add(p, "no_key", "has no working key",
                "Issue an extra key from the Players panel -- do not reissue, "
                "that breaks whatever they already have set up.", "bad")

        if acc == 0:
            if (st.get("nc") or 0) > 0:
                add(p, "no_contact_key",
                    "%d pings arrived without a contact key, none accepted" % st["nc"],
                    "MeshMapper: Settings, API Endpoints, turn on Include Contact "
                    "Key. This is the most common setup miss there is.", "bad")
            elif (st.get("oa") or 0) > 0:
                add(p, "out_of_area",
                    "%d pings from outside the play area, none accepted" % st["oa"],
                    "They are outside the box. Nothing to fix unless the play "
                    "area should be wider.", "bad")
            elif (st.get("nr") or 0) > 0:
                add(p, "no_repeaters",
                    "%d pings reached no repeaters, none accepted" % st["nr"],
                    "Their radio is transmitting but nothing is hearing it. "
                    "Antenna, power, or genuinely no coverage where they are.", "bad")
            elif st:
                add(p, "never_accepted", "has sent pings but none were ever accepted",
                    "Open their diagnostics to see which counter is moving.", "bad")
            else:
                add(p, "never_sent", "has a radio bound but has never sent a ping",
                    "They have set up far enough to bind a radio and then stopped. "
                    "Usually worth a nudge.", "warn")

        if (st.get("wo") or 0) > 0:
            add(p, "wrong_owner",
                "%d pings carried a radio registered to someone else" % st["wo"],
                "Either two people are sharing a key, or a radio changed hands "
                "and its old binding is still in place.", "bad")

        seen = last_fix.get(pid)
        if acc > 0 and seen and now - seen > _STALE_DAYS * 86400:
            add(p, "stale", "no position in %d days" % ((now - seen) // 86400),
                "Nothing is broken; they have stopped playing.", "info")

    # ---- check-in reachability, MeshCore only ------------------------
    # A player whose contact has never appeared in the mwmesh directory
    # cannot be resolved from a net message, so they can never earn a
    # check-in no matter how many they post -- and nothing anywhere told
    # anyone. The fix used to be a hand-registered fallback sender name
    # (mc_checkin_binding); that mechanism is retired, so the only path
    # left is node confirmation actually getting the radio INTO the
    # directory (or, failing that, an operator wiring the radio in by
    # hand -- see the remediation text below).
    if directory:
        keys = {str(n.get("public_key", "")).lower()[:8] for n in directory}
        bound = {}
        for r in conn.execute(
            "SELECT pn.player_id, pn.node_ref FROM player_node pn "
            "  JOIN player p ON p.player_id = pn.player_id "
            " WHERE pn.protocol = 'mc' AND p.disabled_at IS NULL"
        ):
            bound.setdefault(r["player_id"], []).append(r["node_ref"])
        for pid, refs in bound.items():
            if any(ref in keys for ref in refs):
                continue
            p = players.get(pid)
            if p:
                add(p, "checkin_unreachable",
                    "MeshCore radio has never appeared in the mwmesh directory",
                    "They can wardrive normally but can never earn a net check-in. "
                    "Have them use \"Confirm my node\" on their account page -- type "
                    "the name the radio shows on the mesh, trigger an advert on it, "
                    "and confirm the candidate. If that keeps failing, you can add "
                    "or remove their radios directly.", "warn")

    # ---- check-in name drift, MeshCore only ---------------------------
    # A player's check-in identity is a NAME match against the directory
    # (app/checkin.py's module docstring), so the moment one of their
    # nodes' display name changes, that contact's binding no longer
    # matches anything and check-ins from it go quiet with no error
    # anywhere -- the same invisible-failure shape as checkin_unreachable
    # above, just triggered by a rename instead of a radio the directory
    # never saw. checkin_node_name (app/db.py) is written by
    # app/checkin.py's _build_directory_bridge every cycle it resolves a
    # contact, one row per (connector, node_ref) -- a player with more
    # than one bound MeshCore radio has more than one row, which is why
    # this is keyed on the radio rather than the player (see that
    # table's own comment for the false-positive an earlier player-keyed
    # version produced). A recent changed_at means the rename JUST
    # happened, which is exactly when an operator can still catch it
    # before a whole net's worth of check-ins is missed. Independent of
    # `directory` (unlike checkin_unreachable above) -- this reads
    # history already on disk, not the poller's in-memory cache, so it
    # still surfaces a rename even if the poller or its directory cache
    # is briefly down when overview is loaded.
    name_change_cutoff = now - _STALE_DAYS * 86400
    for r in conn.execute(
        "SELECT player_id, node_ref, name, previous_name, changed_at FROM checkin_node_name "
        " WHERE changed_at IS NOT NULL AND changed_at > ? ORDER BY changed_at DESC",
        (name_change_cutoff,),
    ):
        p = players.get(r["player_id"])
        if not p:
            continue  # disabled or otherwise gone -- nothing to act on
        days_ago = (now - r["changed_at"]) // 86400
        when = "earlier today" if days_ago < 1 else (
            "1 day ago" if days_ago == 1 else "%d days ago" % days_ago)
        add(p, "checkin_name_changed",
            "MeshCore radio %s's display name changed from %r to %r %s" % (
                r["node_ref"], r["previous_name"], r["name"], when,
            ),
            "Check-ins are matched by name, so that radio's old binding stopped "
            "matching the moment its name changed -- any other bound radio this "
            "player has is unaffected. Nothing to do once its new name starts "
            "resolving again on its own -- confirm it has, or if it hasn't, have "
            "them re-run \"Confirm my node\" on their account page with the new "
            "name.", "warn")

    order = {"bad": 0, "warn": 1, "info": 2}
    out.sort(key=lambda e: (order.get(e["severity"], 3), e["player"].lower()))
    return out


# ---- worth a look -------------------------------------------------------
#
# DELIBERATELY SEPARATE from _attention() above, not a "kind" folded
# into that list. _attention() means "this player is broken, here is
# the fix" -- misconfigured, cannot score, stopped playing -- and every
# entry there carries a filled severity dot; admin.js's own nav badge
# turns red the moment ANY entry is severity "bad". An anti-cheat
# OBSERVATION is not a fixable fault, and putting one in that list
# inherits its accusation vocabulary by construction -- exactly the
# mistake already live in this same function above, where
# pings_wrong_owner renders as "using someone else's radio" at severity
# "bad", permanently, long after whatever incident triggered it ended.
# This block exists so a signal that is worth a human's attention, but
# is not evidence of anything on its own, has somewhere to go that does
# not borrow that vocabulary: no severity field at all, a hollow dot in
# the UI (never adm-dot-bad/warn/info), and its own count that the nav
# badge never sees (app/admin_ops.py's admin_overview() returns this as
# a separate `worth_a_look` key, never merged into `attention`).
#
# Currently has exactly one occupant -- the mc_evasion_record match this
# feature's own design brief asked for -- but is written to hold more
# than one signal later without changing shape.


def _worth_a_look(conn) -> list[dict]:
    """Live observations worth a human's attention that are NOT fixable
    faults -- see this section's own comment above for why this is not
    part of _attention(). Each entry: player_id, player, team, signal
    (a short, stable id -- e.g. "evasion_ip_hash" -- used as half of the
    dismissal key below, never shown to the operator), title (describes
    DATA, never a person -- "shares a network address with...", never
    "ban evader"), and detail, one paragraph in a fixed order:
    observation, then its innocent explanation (with the denominator
    where one is cheaply available -- the cheapest de-escalation this
    function has), then the consequence ("nothing to do unless...").

    Filters out anything already dismissed via POST
    /api/admin/worth-a-look/dismiss (admin_worth_a_look_dismissal,
    app/db.py) -- an operator who has already looked and moved on does
    not see the same item again on the next Overview load.
    """
    out: list[dict] = []

    players = {r["player_id"]: r for r in conn.execute(
        "SELECT player_id, display_name, team FROM player WHERE disabled_at IS NULL")}

    dismissed = {
        (r["player_id"], r["signal"])
        for r in conn.execute("SELECT player_id, signal FROM admin_worth_a_look_dismissal")
    }

    def add(player, signal, title, detail):
        if (player["player_id"], signal) in dismissed:
            return
        out.append({
            "player_id": player["player_id"], "player": player["display_name"],
            "team": player["team"], "signal": signal, "title": title, "detail": detail,
        })

    # ---- ban-evasion match, MeshCore only ------------------------------
    # app/db.py's mc_evasion_record holds a minimal ip_hash/node_ref
    # trail left behind ONLY by a player who matched one of
    # app/account_api.py's _capture_evasion_record() own three trigger
    # paths at deletion time -- see that table's own SCHEMA comment for
    # the full policy. This is the READ side that table exists for: a
    # CURRENTLY ACTIVE player whose own ip_hash or bound node_ref
    # matches one of those records. Computed live, from bulk queries,
    # same style _attention() above uses for have_radio/have_key/stats --
    # never a value cached from whenever the ingest path first observed
    # it (app/mc_ingest.py's own hot-path log-only checks exist so the
    # match is on record even if this panel is never opened, not to feed
    # this computation).
    evasion_ip_hashes = {
        r["value"] for r in conn.execute(
            "SELECT value FROM mc_evasion_record WHERE kind = 'ip_hash'"
        )
    }
    evasion_node_refs = {
        r["value"] for r in conn.execute(
            "SELECT value FROM mc_evasion_record WHERE kind = 'node_ref'"
        )
    }
    if evasion_ip_hashes or evasion_node_refs:
        # Reverse index (hash -> every active player currently showing
        # it) doubles as the denominator below: "N other active players
        # currently show this same address" is the cheapest, most
        # honest de-escalation available -- a widely-shared address
        # reads very differently from a one-to-one match.
        ip_hash_to_players: dict[str, set[int]] = {}
        for r in conn.execute("SELECT DISTINCT player_id, ip_hash FROM mc_ingest_request_log"):
            ip_hash_to_players.setdefault(r["ip_hash"], set()).add(r["player_id"])

        player_node_refs: dict[int, set[str]] = {}
        for r in conn.execute("SELECT player_id, protocol, node_ref FROM player_node"):
            player_node_refs.setdefault(r["player_id"], set()).add(
                f"{r['protocol']}:{r['node_ref']}"
            )

        for pid, p in players.items():
            matched_hashes = evasion_ip_hashes & ip_hash_to_players.keys()
            matched_hashes = {h for h in matched_hashes if pid in ip_hash_to_players.get(h, set())}
            if matched_hashes:
                # Other ACTIVE players (excluding this one) who also
                # show any of the matched address(es) -- a real,
                # already-computed, honest count, not an estimate.
                others = set()
                for h in matched_hashes:
                    others |= ip_hash_to_players[h]
                others.discard(pid)
                if others:
                    denominator = (
                        f" This address is also currently used by {len(others)} other "
                        f"active player{'s' if len(others) != 1 else ''}."
                    )
                else:
                    denominator = ""
                add(p, "evasion_ip_hash",
                    "shares a network address with a previously disabled player",
                    "This player's address was also used by a player disabled "
                    "earlier." + denominator + " Likely a shared household or "
                    "carrier-NAT connection, or simple coincidence. Nothing to "
                    "do unless other signals point the same way.")

            if evasion_node_refs & player_node_refs.get(pid, set()):
                add(p, "evasion_node_ref",
                    "this radio was previously bound to a player who was later disabled",
                    "This player's radio was bound to a player disabled earlier. "
                    "Likely bought or given away secondhand. Nothing to do "
                    "unless other signals point the same way.")

    return out


def _health(conn) -> dict:
    """Is the machine doing its job. Every figure here answers a question
    that was previously only answerable by reading logs."""
    now = int(time.time())

    def count(sql, *args):
        try:
            return conn.execute(sql, args).fetchone()[0]
        except sqlite3.OperationalError:
            return None

    db_bytes = None
    try:
        db_bytes = os.path.getsize(settings.db_path)
    except OSError:
        pass
    free_bytes = None
    try:
        st = os.statvfs(os.path.dirname(settings.db_path) or "/")
        free_bytes = st.f_bavail * st.f_frsize
    except OSError:
        pass

    from . import places
    return {
        "now": now,
        "pings_last_hour": count(
            "SELECT count(*) FROM player_cell_ping WHERE seen_at > ?", now - 3600),
        "pings_last_day": count(
            "SELECT count(*) FROM player_cell_ping WHERE seen_at > ?", now - 86400),
        "last_ping_at": count("SELECT max(seen_at) FROM player_cell_ping"),
        "players_active_today": count(
            "SELECT count(DISTINCT player_id) FROM player_cell_ping WHERE seen_at > ?",
            now - 86400),
        # NOT a poller heartbeat, and it was briefly used as one here:
        # a message is only recorded once it is SETTLED, and a message
        # nobody could be matched to is deliberately left unsettled so a
        # later poll can retry it. Between nets the channel is quiet and
        # this stands still while the poller runs perfectly. It is the
        # age of the newest decision, which is a different question.
        # Reads checkin_seen_message, not the now-superseded
        # mc_checkin_seen_message (see app/db.py) -- every protocol's
        # settle-decisions land there since nets moved into the
        # database, and mc_checkin_seen_message stops getting new rows
        # entirely from that point on, which would freeze this figure
        # at deploy time forever if it kept reading the old table.
        "last_settled_checkin_at": count("SELECT max(seen_at) FROM checkin_seen_message"),
        "database_bytes": db_bytes,
        "disk_free_bytes": free_bytes,
        # The exploration awards skip themselves silently when this file
        # is missing, which is exactly how it went unnoticed once.
        "places_loaded": places.loaded_count(),
    }


def _poller_health(request: Request) -> dict:
    """Liveness of the check-in poller, read off the running object.

    In memory, so it resets when the process does -- which is the honest
    answer, since what is being asked is whether the loop is turning
    right now. The database cannot answer that: a poller that runs
    perfectly writes nothing at all between nets.
    """
    poller = getattr(request.app.state, "checkin_poller", None)
    if poller is None:
        return {"running": False, "last_poll_at": None, "last_error": None}
    return {
        "running": True,
        "last_poll_at": getattr(poller, "last_poll_at", 0) or None,
        "last_error": getattr(poller, "last_poll_error", None),
    }


@router.get("/api/admin/overview")
async def admin_overview(request: Request):
    """What is wrong right now, plus the health figures behind it."""
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard

    poller = getattr(request.app.state, "checkin_poller", None)
    directory = poller.directory_snapshot() if poller else []

    conn = connect()
    try:
        boards = []
        for proto in (MC_PROTOCOL, MT_PROTOCOL):
            season = mc_api.active_season(conn, proto)
            boards.append({
                "board": proto,
                "season_id": season["id"] if season else None,
                "ends_at": season["ends_at"] if season else None,
                "squares": conn.execute(
                    "SELECT count(*) FROM mc_tile WHERE season_id = ? AND owner_team IS NOT NULL",
                    (season["id"],)).fetchone()[0] if season else 0,
            })
        return JSONResponse({
            "health": dict(_health(conn), checkin_poller=_poller_health(request)),
            "boards": boards,
            "directory_size": len(directory),
            "attention": _attention(conn, directory),
            "worth_a_look": _worth_a_look(conn),
        })
    finally:
        conn.close()


@router.post("/api/admin/worth-a-look/dismiss")
async def admin_worth_a_look_dismiss(request: Request):
    """Marks one "Worth a look" item (player_id, signal) as looked at,
    so _worth_a_look() stops surfacing it -- see that function's own
    docstring. Deliberately the ONE write route on this whole page with
    no confirmation and no typed-name gate: every other confirmation in
    this admin surface guards an action that takes something away from
    someone (disable, delete, revoke); this one is the safe direction --
    an operator saying "I looked, this is fine" -- and friction belongs
    on the accusatory path, not this one. Not logged to
    admin_action_log for the same reason: this is not a moderation
    action against the player, it is an operator clearing their own
    to-do list.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    player_id = body.get("player_id") if isinstance(body, dict) else None
    signal = body.get("signal") if isinstance(body, dict) else None
    if not isinstance(player_id, int) or isinstance(player_id, bool):
        return JSONResponse({"error": "player_id is required"}, status_code=400)
    if not isinstance(signal, str) or not signal:
        return JSONResponse({"error": "signal is required"}, status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO admin_worth_a_look_dismissal(player_id, signal, dismissed_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(player_id, signal) DO UPDATE SET dismissed_at = excluded.dismissed_at",
            (player_id, signal, now),
        )
    finally:
        conn.close()
    return {"player_id": player_id, "signal": signal, "dismissed": True}


@router.get("/api/admin/places/preview")
async def admin_places_preview(request: Request, week_start: str | None = None):
    """Preview the Places Worth Going rotation draw for a week WITHOUT
    persisting it (app/place_rotation.preview_week) -- operator only, so
    the density and spacing can be sanity-checked before (or long after)
    a week actually happens. Never writes place_week; the real draw for
    the CURRENT week is still resolved lazily, the first time a scoring
    ping or a places API call needs it (see place_rotation.resolve_week).

    `week_start` is any date string; it is snapped to that date's own
    Wednesday via week_start_for_ts (the same clock the whole feature
    uses), so an operator does not have to already know which Wednesday
    a given day belongs to. Omitted, it previews the current week.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard

    if week_start:
        try:
            snapped = week_start_for_date(datetime.fromisoformat(week_start).date())
        except ValueError:
            return JSONResponse({"error": "week_start must be an ISO date, e.g. 2026-08-19"}, status_code=400)
    else:
        snapped = week_start_for_ts(int(time.time()))

    conn = connect()
    try:
        chosen_ids, region_report = preview_week(conn, snapped)
        sample_rows = []
        if chosen_ids:
            marks = ",".join("?" * min(len(chosen_ids), 20))
            sample_rows = conn.execute(
                "SELECT ref_type, name, points, points_reason, lat, lon "
                f"FROM place WHERE id IN ({marks})",
                chosen_ids[:20],
            ).fetchall()
        by_type = {}
        if chosen_ids:
            for r in conn.execute(
                "SELECT ref_type, COUNT(*) c FROM place "
                f"WHERE id IN ({','.join('?' * len(chosen_ids))}) GROUP BY ref_type",
                chosen_ids,
            ):
                by_type[r["ref_type"]] = r["c"]
    finally:
        conn.close()

    cells_with_candidates = [v for v in region_report.values() if v["candidates"] > 0]
    candidate_counts = [v["candidates"] for v in cells_with_candidates] or [0]
    top_cells = sorted(
        ({"cell": k, **v} for k, v in region_report.items() if v["candidates"] > 0),
        key=lambda x: -x["candidates"],
    )[:10]

    return JSONResponse({
        "week_start": snapped,
        "live_rotating_count": len(chosen_ids),
        "region_cells_with_candidates": len(cells_with_candidates),
        "region_cells_with_a_live_pick": sum(1 for v in cells_with_candidates if v["chosen"] > 0),
        "candidates_per_cell": {
            "min": min(candidate_counts), "max": max(candidate_counts),
            "mean": round(sum(candidate_counts) / len(candidate_counts), 2),
        },
        "densest_cells": top_cells,
        "by_type": by_type,
        "sample": [dict(r) for r in sample_rows],
    })


@router.get("/api/admin/player/{player_id}/diagnostics")
async def admin_player_diagnostics(request: Request, player_id: int):
    """One player's ingest counters by day, newest first.

    This is /api/mc/status's data without needing that player's key --
    the whole reason this module exists.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard

    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM player_ingest_stat WHERE player_id = ? ORDER BY day DESC LIMIT 30",
            (player_id,)).fetchall()
        return JSONResponse({"player_id": player_id, "days": [dict(r) for r in rows]})
    finally:
        conn.close()


# ---- actions -----------------------------------------------------------


@router.post("/api/admin/season/extend")
async def admin_season_extend(request: Request):
    """Move a running season's end date.

    Changing settings.season_days only affects the NEXT season, because
    ends_at is written onto the row when it opens. This is what actually
    changes the season people are playing, and it is how the current
    six-month seasons were set.

    Shortening one past `now` will end it on the next poll and crown a
    winner, so this refuses to set an end date in the past.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    season_id = body.get("season_id")
    ends_at = body.get("ends_at")
    if not isinstance(season_id, int) or not isinstance(ends_at, int):
        return JSONResponse({"error": "season_id and ends_at are required"}, status_code=400)
    if ends_at <= int(time.time()):
        return JSONResponse(
            {"error": "that end date is in the past -- the season would close immediately"},
            status_code=400)

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE mc_season SET ends_at = ? WHERE id = ? AND status = 'active'",
            (ends_at, season_id))
        if cur.rowcount:
            _log_admin_action(
                conn, actor_account_id=session.account_id, action="season_extend",
                detail=f"season_id={season_id} ends_at={ends_at}",
            )
        conn.execute("COMMIT")
    finally:
        conn.close()
    if not cur.rowcount:
        return JSONResponse({"error": "no active season with that id"}, status_code=404)
    log.info("admin: season %d now ends at %d", season_id, ends_at)
    return JSONResponse({"season_id": season_id, "ends_at": ends_at})


@router.post("/api/admin/checkin/award")
async def admin_checkin_award(request: Request):
    """Credit a check-in somebody earned but did not receive.

    The streak and the points are computed the same way the poller
    computes them, so a hand-added award is worth exactly what it would
    have been worth on the night -- including its effect on the runs of
    everyone whose streak depends on that net having happened.

    Use it when the feed dropped somebody, not to hand out points: the
    monthly honors read these rows and cannot tell the difference.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    player_id = body.get("player_id")
    net_date = (body.get("net_date") or "").strip()
    protocol = (body.get("protocol") or CHK_MC).strip()
    if not isinstance(player_id, int) or len(net_date) != 10:
        return JSONResponse({"error": "player_id and net_date (YYYY-MM-DD) are required"},
                            status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        season = mc_api.active_season(conn, protocol)
        if not season:
            return JSONResponse({"error": "no active season for that board"}, status_code=400)
        config = load_checkin_config(conn)
        # net_id is set only when exactly one configured net shares this
        # (protocol, weekday) -- see net_id_for_protocol_weekday's own
        # docstring. There is no net_id field on this endpoint's request
        # body (it takes protocol/net_date, matching what an operator
        # actually knows about a missed night); this is not a new admin
        # UI field, just best-effort attribution of what was already
        # supplied. Left NULL when ambiguous, same as an unattributable
        # historical row -- checkin_streak() handles a None net_id by
        # finding no history rather than crashing (see its docstring).
        net_id = net_id_for_protocol_weekday(conn, protocol, net_date)
        streak = checkin_streak(conn, player_id, net_id, net_date)
        points = streak_points(config, streak)
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "INSERT OR IGNORE INTO mc_checkin_award"
            "(season_id, player_id, net_date, points, protocol, message_id, awarded_at, streak, net_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (season["id"], player_id, net_date, points, protocol, "admin", now, streak, net_id))
        if cur.rowcount:
            _log_admin_action(
                conn, actor_account_id=session.account_id, action="checkin_award",
                detail=f"player_id={player_id} protocol={protocol} net_date={net_date} points={points}",
                now=now,
            )
        conn.execute("COMMIT")
    finally:
        conn.close()
    if not cur.rowcount:
        return JSONResponse({"error": "already credited for that net"}, status_code=409)
    log.info("admin: awarded %s net %s to player %d (streak %d)", protocol, net_date, player_id, streak)
    return JSONResponse({"player_id": player_id, "net_date": net_date,
                         "points": points, "streak": streak})


@router.get("/api/admin/checkin/awards")
async def admin_checkin_awards(request: Request, dates: int = _DEFAULT_AWARD_DATES):
    """Every mc_checkin_award row for the most recent `dates` net dates
    (default 8) that have ANY award at all, across every net and both
    boards -- the read this admin panel has never had: an operator
    could always CREDIT a check-in (POST /api/admin/checkin/award
    above) but never SEE what actually got recorded, so a healthy net
    and a dead one looked identical here.

    `dates` counts distinct net_date values, not rows -- a Wednesday
    with two nets and thirty check-ins is still one date toward the
    limit, which is what an operator scrolling by week actually wants.
    Clamped to a sane range so a bad query value can't turn this into
    an unbounded table scan.

    net_label comes from the row's own checkin_net.label when net_id
    resolves one, and falls back to _PROTOCOL_LABELS[protocol]
    otherwise (net_id NULL: a row written before that column existed,
    or an admin manual-credit for a protocol with more than one
    same-weekday net -- see mc_checkin_award's own comment in
    app/db.py). Never dropped either way -- a legacy row missing its
    net is exactly the kind of history an operator still needs to see.

    source is 'admin' when message_id is the literal string the manual-
    credit endpoint above writes, 'poller' otherwise -- there is no
    separate column for this, so it is derived from that one already-
    existing marker rather than adding a new one.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    n_dates = max(1, min(dates, 52))
    conn = connect()
    try:
        date_rows = conn.execute(
            "SELECT DISTINCT net_date FROM mc_checkin_award "
            " ORDER BY net_date DESC LIMIT ?",
            (n_dates,),
        ).fetchall()
        net_dates = [r["net_date"] for r in date_rows]
        awards = []
        if net_dates:
            placeholders = ",".join("?" * len(net_dates))
            rows = conn.execute(
                "SELECT a.net_date, a.protocol, a.player_id, a.points, a.streak, "
                "       a.message_id, p.display_name AS player_name, n.label AS net_label "
                "  FROM mc_checkin_award a "
                "  JOIN player p ON p.player_id = a.player_id "
                "  LEFT JOIN checkin_net n ON n.id = a.net_id "
                f" WHERE a.net_date IN ({placeholders}) "
                " ORDER BY a.net_date DESC, COALESCE(n.label, a.protocol), p.display_name",
                net_dates,
            ).fetchall()
            for r in rows:
                net_label = r["net_label"] or _PROTOCOL_LABELS.get(r["protocol"], r["protocol"])
                awards.append({
                    "net_date": r["net_date"],
                    "net_label": net_label,
                    "protocol": r["protocol"],
                    "player_id": r["player_id"],
                    "player_name": r["player_name"],
                    "points": r["points"],
                    "streak": r["streak"],
                    "source": "admin" if r["message_id"] == "admin" else "poller",
                })
    finally:
        conn.close()
    return JSONResponse({"awards": awards, "dates": n_dates})


# The fallback check-in name feature (POST /api/admin/checkin/binding,
# which used to INSERT/DELETE mc_checkin_binding rows) was retired --
# players now prove a radio via node confirmation on their account page
# instead (app/checkin_api.py's /api/checkin/confirm/* routes). The
# table itself is still declared in app/db.py but nothing reads it any
# more, app/checkin.py included, so this route was deleted rather than
# left in place: it would have kept returning 200 while silently doing
# nothing, which is worse than a 404 an operator notices immediately.


# ---- check-in nets (app/checkin.py's CheckinPoller, app/db.py's checkin_net) --


def _validate_label(body) -> tuple[str, JSONResponse | None]:
    """label required -- the one field every connector row (net or
    observation source) needs and validates identically. Shared so
    that rule can only ever be stated once.
    """
    label = (body.get("label") or "").strip()
    if not label:
        return "", JSONResponse({"error": "label is required"}, status_code=400)
    return label, None


def _validate_community_id(body, conn) -> tuple[int | None, JSONResponse | None]:
    """community_id -- shared by nets and observation sources: either
    null (unlinked, the default for every row created before this
    field existed) or the id of an EXISTING community row. Validated
    against the database rather than just "is an int" so a stale or
    mistyped id can never silently create a dangling reference -- the
    same "prove it exists" discipline _validate_net_fields' timezone
    check applies to ZoneInfo names.
    """
    community_id = body.get("community_id")
    if community_id is None:
        return None, None
    if not isinstance(community_id, int) or isinstance(community_id, bool):
        return None, JSONResponse({"error": "community_id must be an integer or null"}, status_code=400)
    row = conn.execute("SELECT 1 FROM community WHERE id = ?", (community_id,)).fetchone()
    if row is None:
        return None, JSONResponse({"error": "community not found"}, status_code=400)
    return community_id, None


def _validate_kind_and_protocol(body) -> tuple[str, str, JSONResponse | None]:
    """`kind` is the admin's actual choice -- which connector
    implementation a row's connector_url speaks (see app/checkin.py's
    CoreScopeClient/BeaconClient/MeshviewClient, and MqttSubscriber for
    the two mqtt kinds). `protocol` is the scoring-board discriminator
    and is DERIVED from kind here, never accepted as an independent
    field: a caller MAY send `protocol` (existing behavior, and the
    admin panel's own GET responses echo it back), but if they do it
    must agree with what this kind derives to, or be rejected --
    otherwise a client could persist a row whose protocol (and
    therefore which scoring board/season/streak it feeds, for a net)
    disagrees with which connector it is actually polled through.

    Shared by _validate_net_fields and _validate_source_fields -- both
    draw from the same _NET_KINDS/KIND_PROTOCOL vocabulary, so there is
    exactly one place this agreement is enforced for either table.
    Returns (kind, protocol, None) on success, or ("", "", response).
    """
    kind = body.get("kind")
    if kind not in _NET_KINDS:
        return "", "", JSONResponse(
            {"error": "kind must be one of: " + ", ".join(_NET_KINDS)},
            status_code=400)
    protocol = KIND_PROTOCOL[kind]
    explicit_protocol = body.get("protocol")
    if explicit_protocol is not None and explicit_protocol != protocol:
        return "", "", JSONResponse(
            {"error": "protocol %r does not match kind %r (expected %r)" % (
                explicit_protocol, kind, protocol)},
            status_code=400)
    return kind, protocol, None


def _validate_connector_url(body, kind: str, noun: str) -> tuple[str, JSONResponse | None]:
    """connector_url shape check, shared by nets and observation
    sources: mqtt(s):// for the plain KIND_MQTT kind (a broker, not
    an HTTP API -- see app/db.py's checkin_net comment on
    connector_url), http(s):// for every other kind. `noun` is just
    "net" or "source", so the mqtt-specific message names the right
    thing.

    KIND_MQTT_MESHTASTIC is not "every other kind" here, and deliberately
    does not fall into either branch above: there is exactly one official
    public Meshtastic broker (app/checkin.py's OFFICIAL_MESHTASTIC_MQTT_URL),
    so its address is not something an operator supplies or gets wrong --
    whatever the caller submitted for connector_url is never even read,
    let alone validated, for this kind. Forcing it here (rather than
    letting a bad value reach the database and fail at poll time) is what
    makes typos and drift for this field structurally impossible.
    """
    if kind == KIND_MQTT_MESHTASTIC:
        return OFFICIAL_MESHTASTIC_MQTT_URL, None
    connector_url = (body.get("connector_url") or "").strip().rstrip("/")
    if kind == KIND_MQTT:
        if not (connector_url.startswith("mqtt://") or connector_url.startswith("mqtts://")):
            return "", JSONResponse(
                {"error": "connector_url must be an mqtt:// or mqtts:// URL for a %s %s" % (kind, noun)},
                status_code=400)
    elif not (connector_url.startswith("http://") or connector_url.startswith("https://")):
        return "", JSONResponse(
            {"error": "connector_url must be an http:// or https:// URL"}, status_code=400)
    return connector_url, None


def _validate_mqtt_fields(body, kind: str, current: dict | None, noun: str) -> tuple[dict, JSONResponse | None]:
    """broker_username/broker_password/channel_key/topic_root -- shared
    by nets and observation sources, blank/unused for every kind but
    the two mqtt-family ones (KIND_MQTT, KIND_MQTT_MESHTASTIC).

    For plain KIND_MQTT, broker_username/topic_root are plain config,
    taken straight from the request every time, and broker_password is a
    SECRET (see app/db.py's checkin_net/observation_source comments): an
    empty submitted value means KEEP THE EXISTING one, not "clear it" --
    a config screen that always echoes '' back into that input (since
    neither table's GET route ever returns the real value, see
    _scrub_secrets below) would otherwise silently wipe a password on
    every unrelated edit to that row. `current` (the existing row, None
    on create) is what lets a blank submission mean "unchanged" -- on
    create there is nothing to keep, so blank stays blank there
    regardless. clear_broker_password is the explicit way to actually
    blank it out, since a plain empty string can no longer mean that.

    For KIND_MQTT_MESHTASTIC, broker_username/broker_password are NOT
    config at all -- there is exactly one official public Meshtastic
    broker (app/checkin.py's OFFICIAL_MESHTASTIC_MQTT_USERNAME/
    OFFICIAL_MESHTASTIC_MQTT_PASSWORD), so both are forced to those
    constants and whatever the caller submitted for them (including a
    clear_broker_password flag) is ignored outright -- there is nothing
    for an operator to get right or wrong here, so no submitted value is
    ever persisted over the official one. topic_root remains real,
    operator-supplied config and REQUIRED for this kind (channel is
    validated by the caller, since the two validators disagree on
    whether channel is even a column) -- this, together with the
    caller's channel check, is the safety property that matters most
    here: the official broker carries global traffic, and requiring both
    a topic root and a channel is what guarantees an operator can never
    accidentally subscribe `#` to the entire firehose, on a net or an
    observation source. `noun` is "net" or "source", for that message.

    channel_key stays operator-supplied SECRET config for BOTH mqtt
    kinds -- blank still means the Meshtastic default PSK (what LongFast
    needs), a non-default channel still needs a real key typed in, and
    there is no "official" value to force it to, unlike broker_username/
    broker_password.
    """
    broker_username = ""
    topic_root = ""
    broker_password = (current.get("broker_password", "") if current else "")
    channel_key = (current.get("channel_key", "") if current else "")

    if kind == KIND_MQTT_MESHTASTIC:
        broker_username = OFFICIAL_MESHTASTIC_MQTT_USERNAME
        broker_password = OFFICIAL_MESHTASTIC_MQTT_PASSWORD
        topic_root = (body.get("topic_root") or "").strip().strip("/")
        if not topic_root:
            return {}, JSONResponse(
                {"error": "topic_root is required for a mqtt_meshtastic %s" % noun},
                status_code=400)
    elif kind == KIND_MQTT:
        broker_username = (body.get("broker_username") or "").strip()
        topic_root = (body.get("topic_root") or "").strip().strip("/")

        if body.get("clear_broker_password") is True:
            broker_password = ""
        else:
            submitted = body.get("broker_password")
            if isinstance(submitted, str) and submitted:
                broker_password = submitted

    if kind in (KIND_MQTT, KIND_MQTT_MESHTASTIC):
        if body.get("clear_channel_key") is True:
            channel_key = ""
        else:
            submitted = body.get("channel_key")
            if isinstance(submitted, str) and submitted:
                channel_key = submitted.strip()

        if channel_key:
            try:
                base64.b64decode(channel_key, validate=True)
            except Exception:
                return {}, JSONResponse(
                    {"error": "channel_key must be valid base64"}, status_code=400)

    return {
        "broker_username": broker_username, "broker_password": broker_password,
        "channel_key": channel_key, "topic_root": topic_root,
    }, None


def _validate_net_fields(body, conn, current: dict | None = None) -> tuple[dict, JSONResponse | None]:
    """Validate and normalize a net's editable fields, shared by
    create and update below -- the same shape both routes need, so the
    rules can only ever say one thing about what a valid net looks
    like.

    `current` is the existing checkin_net row being edited (a dict, as
    admin_checkin_net_update fetches before calling this), or None when
    creating -- it is consulted ONLY for the two mqtt secret fields
    (broker_password/channel_key): see _validate_mqtt_fields for why
    those need the existing row and every other field does not.

    `conn` is needed only to prove a submitted community_id actually
    exists -- see _validate_community_id.

    Returns (fields, None) on success, where `fields` is ready to bind
    straight into an INSERT/UPDATE; on the first thing wrong, returns
    ({}, response) with the 400 to hand back as-is.
    """
    if not isinstance(body, dict):
        return {}, JSONResponse({"error": "bad request"}, status_code=400)

    label, err = _validate_label(body)
    if err is not None:
        return {}, err

    kind, protocol, err = _validate_kind_and_protocol(body)
    if err is not None:
        return {}, err

    connector_url, err = _validate_connector_url(body, kind, "net")
    if err is not None:
        return {}, err

    community_id, err = _validate_community_id(body, conn)
    if err is not None:
        return {}, err

    weekday = body.get("weekday")
    if not isinstance(weekday, int) or isinstance(weekday, bool) or not (0 <= weekday <= 6):
        return {}, JSONResponse(
            {"error": "weekday must be 0 (Monday) through 6 (Sunday)"}, status_code=400)

    start_hour = body.get("start_hour")
    end_hour = body.get("end_hour")
    for name, v in (("start_hour", start_hour), ("end_hour", end_hour)):
        if not isinstance(v, int) or isinstance(v, bool) or not (0 <= v <= 23):
            return {}, JSONResponse({"error": "%s must be 0 through 23" % name}, status_code=400)
    if start_hour > end_hour:
        return {}, JSONResponse({"error": "start_hour must be <= end_hour"}, status_code=400)

    timezone = (body.get("timezone") or "").strip()
    try:
        ZoneInfo(timezone)
    except Exception:
        return {}, JSONResponse(
            {"error": "timezone must be a valid IANA zone name, e.g. America/Boise"},
            status_code=400)

    start_date = (body.get("start_date") or "").strip()
    if start_date:
        try:
            date.fromisoformat(start_date)
        except ValueError:
            return {}, JSONResponse(
                {"error": "start_date must be YYYY-MM-DD or empty"}, status_code=400)

    # channel/hashtag: required for the kind that uses it, forced blank
    # for the ones that don't -- see app/db.py's checkin_net schema
    # comment for why storage keeps the unused field '' rather than
    # whatever a caller happened to send for it. corescope and beacon
    # are both channel-scoped (see app/checkin.py's module docstring
    # for why that's the right model for both); for beacon this stores
    # the channel NAME, never the instance-local numeric id BeaconClient
    # resolves it to at poll time (see that class -- the id means
    # nothing outside one Beacon instance and would silently go stale).
    # meshview/mqtt/mqtt_meshtastic are all still scoring nets matched
    # by hashtag, so hashtag stays required for every one of them --
    # but channel is no longer forced blank for the mqtt-family two: it
    # is what narrows the broker subscription to one Meshtastic channel
    # (see app/mqtt_subscriber.py's topic_filters_for_row, which builds
    # `<topic_root>/2/e/<channel>/#` from it). For plain mqtt it stays
    # OPTIONAL -- blank means subscribe to the whole topic root. For
    # mqtt_meshtastic it is REQUIRED, together with topic_root
    # (enforced below, in _validate_mqtt_fields) -- the official public
    # broker carries global traffic, and requiring both a topic root
    # and a channel is what guarantees an operator can never
    # accidentally subscribe `#` to the entire firehose.
    channel = (body.get("channel") or "").strip()
    hashtag = (body.get("hashtag") or "").strip()
    if kind in (KIND_CORESCOPE, KIND_BEACON):
        if not channel:
            return {}, JSONResponse(
                {"error": "channel is required for a %s net" % kind}, status_code=400)
        hashtag = ""
    elif kind == KIND_MESHVIEW:
        if not hashtag:
            return {}, JSONResponse(
                {"error": "hashtag is required for a Meshtastic net"}, status_code=400)
        # channel is OPTIONAL and no longer forced blank here: matching
        # stays by hashtag alone (see app/checkin.py's _process_mt_packet
        # -- unchanged), but the admin panel now lets an operator record
        # the human channel NAME a meshview net's check-ins are actually
        # posted in (e.g. "Freq51"), purely for display -- GET
        # /api/about/communities reads it straight off this column for
        # the public "in the X channel" wording (see app/mc_api.py).
        # Stored as submitted if given; blank stays blank, same as
        # before, for a net with nothing worth naming.
        pass
    else:
        # kind in (KIND_MQTT, KIND_MQTT_MESHTASTIC)
        if not hashtag:
            return {}, JSONResponse(
                {"error": "hashtag is required for a Meshtastic net"}, status_code=400)
        if kind == KIND_MQTT_MESHTASTIC and not channel:
            return {}, JSONResponse(
                {"error": "channel is required for a mqtt_meshtastic net"}, status_code=400)

    mqtt_fields, err = _validate_mqtt_fields(body, kind, current, "net")
    if err is not None:
        return {}, err

    enabled = bool(body.get("enabled", True))

    return {
        "label": label, "kind": kind, "protocol": protocol, "connector_url": connector_url,
        "channel": channel, "hashtag": hashtag, "weekday": weekday,
        "start_hour": start_hour, "end_hour": end_hour, "timezone": timezone,
        "start_date": start_date, "enabled": int(enabled), "community_id": community_id,
        **mqtt_fields,
    }, None


def _scrub_secrets(net: dict) -> dict:
    """Never let a net's broker_password/channel_key leave this process
    in a JSON response, in either direction -- not GET /api/admin/checkin/nets'
    listing, and not a create/update route's own echo of what it just
    wrote (that echo used to be `**fields`, which would otherwise leak
    a password right back at the admin who just typed it, same problem,
    same fix). Replaces each with a has_* boolean; every other field
    passes through unchanged. See app/db.py's checkin_net comment and
    _validate_net_fields' docstring above for why these two columns get
    this treatment and no others do.
    """
    out = dict(net)
    out["has_broker_password"] = bool(out.pop("broker_password", ""))
    out["has_channel_key"] = bool(out.pop("channel_key", ""))
    return out


def _unresolved_by_net(conn) -> dict[int, dict]:
    """net_id -> {"net_date", "count", "senders"} for each net's MOST
    RECENT net_date carrying any checkin_unresolved_sender rows (app/
    checkin.py's _record_unresolved_sender is the only writer) -- feeds
    admin_checkin_nets' per-net unresolved-sender summary. A net absent
    from the returned dict has never had an in-window message go
    unresolved, or nothing recent enough to still be in the table (see
    UNRESOLVED_SENDER_RETENTION_DAYS).

    Only the LATEST net_date per net, not every date on record -- an
    operator looking at the nets panel wants to know "did last week's
    net have a problem," not a scrolling history of every past one; the
    per-net-date detail already lives in the table for anyone who needs
    to query it directly. One join query (latest net_date per net,
    joined back to that date's own rows) rather than one query per net,
    the same "bulk query, not N+1" preference this codebase applies
    elsewhere (see app/checkin.py's mt_roster_entries).
    """
    rows = conn.execute(
        "SELECT u.net_id, u.net_date, u.sender_name, u.message_count "
        "  FROM checkin_unresolved_sender u "
        "  JOIN (SELECT net_id, max(net_date) AS net_date "
        "          FROM checkin_unresolved_sender GROUP BY net_id) latest "
        "    ON latest.net_id = u.net_id AND latest.net_date = u.net_date "
        " ORDER BY u.net_id, u.message_count DESC, u.sender_name"
    ).fetchall()
    out: dict[int, dict] = {}
    for r in rows:
        entry = out.setdefault(r["net_id"], {"net_date": r["net_date"], "count": 0, "senders": []})
        entry["count"] += 1
        entry["senders"].append({"sender_name": r["sender_name"], "message_count": r["message_count"]})
    return out


def _checkin_counts_by_net(conn) -> dict[int, dict]:
    """net_id -> {"net_date", "count"} for each net's own MOST RECENT
    net_date carrying any mc_checkin_award row attributed to it --
    feeds admin_checkin_nets' per-net check-in count, the other half of
    _unresolved_by_net's "is this net actually working" visibility:
    that one shows messages that came in but couldn't be credited, this
    one shows how many actually got credited, so a dead net (0 either
    way) doesn't look identical to a healthy one.

    Scoped by net_id, not protocol+weekday -- a legacy or ambiguous
    manual-credit row with net_id NULL (see mc_checkin_award's own
    comment in app/db.py) is deliberately EXCLUDED here rather than
    guessed at, so a net's count never borrows history it cannot
    actually claim; GET /api/admin/checkin/awards is where those rows
    still surface, with their protocol-label fallback. Same "latest
    date only, one bulk join, not N+1" shape as _unresolved_by_net.
    """
    rows = conn.execute(
        "SELECT a.net_id, a.net_date, COUNT(*) AS cnt "
        "  FROM mc_checkin_award a "
        "  JOIN (SELECT net_id, max(net_date) AS net_date "
        "          FROM mc_checkin_award WHERE net_id IS NOT NULL GROUP BY net_id) latest "
        "    ON latest.net_id = a.net_id AND latest.net_date = a.net_date "
        " WHERE a.net_id IS NOT NULL "
        " GROUP BY a.net_id, a.net_date"
    ).fetchall()
    return {r["net_id"]: {"net_date": r["net_date"], "count": r["cnt"]} for r in rows}


@router.get("/api/admin/checkin/nets")
async def admin_checkin_nets(request: Request):
    """Every net (enabled or not) plus the global config singleton, for
    the admin panel's check-in section. last_poll_at/last_poll_error
    come straight off each checkin_net row -- see app/checkin.py's
    CheckinPoller, which writes them after every cycle -- so a net
    that's silently failing shows up here without anyone reading logs.

    unresolved_net_date/unresolved_count/unresolved_senders are the same
    kind of visibility, for a different failure: a net can be polling
    perfectly and still be quietly missing people, because MeshCore
    check-ins are matched by NAME and a message whose sender never
    resolved to a player leaves no award and no error anywhere else --
    see app/checkin.py's module docstring and _record_unresolved_sender.
    Present only for the net's own most recent net_date with any such
    rows (_unresolved_by_net above); a net with none gets count 0 and an
    empty list, same shape either way so the frontend never has to
    branch on the key being absent.

    last_checkin_net_date/last_checkin_count are the same shape again,
    for the count of awards actually credited (_checkin_counts_by_net
    above) -- a net with none gets count 0 and a null date, always
    present so a healthy net reporting zero for a bad week is exactly
    as visible as one that has never fired at all.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    conn = connect()
    try:
        nets = [dict(r) for r in conn.execute(
            "SELECT * FROM checkin_net ORDER BY id").fetchall()]
        for n in nets:
            n["enabled"] = bool(n["enabled"])
            n["window_text"] = net_window_text(n)
        unresolved = _unresolved_by_net(conn)
        checkin_counts = _checkin_counts_by_net(conn)
        for n in nets:
            entry = unresolved.get(n["id"])
            n["unresolved_net_date"] = entry["net_date"] if entry else None
            n["unresolved_count"] = entry["count"] if entry else 0
            n["unresolved_senders"] = entry["senders"] if entry else []
            count_entry = checkin_counts.get(n["id"])
            n["last_checkin_net_date"] = count_entry["net_date"] if count_entry else None
            n["last_checkin_count"] = count_entry["count"] if count_entry else 0
        row = conn.execute("SELECT * FROM checkin_config WHERE id = 1").fetchone()
        config = dict(row) if row is not None else {}
        if config:
            config["enabled"] = bool(config["enabled"])
    finally:
        conn.close()
    # Never the raw broker_password/channel_key -- see _scrub_secrets.
    nets = [_scrub_secrets(n) for n in nets]
    return JSONResponse({"nets": nets, "config": config})


def _insert_net(conn, fields: dict, now: int) -> int:
    """Insert a row _validate_net_fields has passed. The caller owns the
    transaction. Shared with app/community_requests.py, as are the two
    inserts below."""
    return conn.execute(
        "INSERT INTO checkin_net(label, kind, protocol, connector_url, channel, hashtag, "
        " weekday, start_hour, end_hour, timezone, start_date, enabled, created_at, "
        " broker_username, broker_password, channel_key, topic_root, community_id) "
        "VALUES (:label, :kind, :protocol, :connector_url, :channel, :hashtag, :weekday, "
        " :start_hour, :end_hour, :timezone, :start_date, :enabled, :created_at, "
        " :broker_username, :broker_password, :channel_key, :topic_root, :community_id)",
        {**fields, "created_at": now},
    ).lastrowid


def _insert_source(conn, fields: dict, now: int) -> int:
    return conn.execute(
        "INSERT INTO observation_source(label, kind, protocol, connector_url, channel, "
        " broker_username, broker_password, channel_key, topic_root, enabled, created_at, community_id) "
        "VALUES (:label, :kind, :protocol, :connector_url, :channel, "
        " :broker_username, :broker_password, :channel_key, :topic_root, :enabled, :created_at, :community_id)",
        {**fields, "created_at": now},
    ).lastrowid


def _insert_community(conn, fields: dict, now: int) -> int:
    return conn.execute(
        "INSERT INTO community(name, region, blurb, url, contact_url, display_order, "
        " shown_on_about, created_at) "
        "VALUES (:name, :region, :blurb, :url, :contact_url, :display_order, "
        " :shown_on_about, :created_at)",
        {**fields, "created_at": now},
    ).lastrowid


@router.post("/api/admin/checkin/nets/create")
async def admin_checkin_net_create(request: Request):
    """Add a net. See app/db.py's checkin_net table for the model: one
    row carries a connector KIND (which upstream API it speaks), a
    window, and a channel or hashtag depending on that kind -- see that
    table's own comment for the corescope/beacon/meshview asymmetry
    this deliberately preserves rather than unifies.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        fields, err = _validate_net_fields(body, conn)
        if err is not None:
            return err

        conn.execute("BEGIN IMMEDIATE")
        net_id = _insert_net(conn, fields, now)
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="checkin_net_create",
            detail=f"net_id={net_id} label={fields['label']!r} kind={fields['kind']}", now=now,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    log.info("admin: created checkin net %d (%s, %s, %s)",
              net_id, fields["label"], fields["kind"], fields["connector_url"])
    return JSONResponse(
        _scrub_secrets({"id": net_id, "created_at": now, "window_text": net_window_text(fields), **fields}),
        status_code=201,
    )


@router.post("/api/admin/checkin/nets/update")
async def admin_checkin_net_update(request: Request):
    """Update every editable field of an existing net -- same validation
    as create. Does not touch last_poll_at/last_poll_error (those are
    CheckinPoller's to write, on its own next cycle against whatever
    this update just changed).
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)
    net_id = body.get("id")
    if not isinstance(net_id, int) or isinstance(net_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)

    conn = connect()
    try:
        # Fetched BEFORE validation, not after: _validate_net_fields
        # needs the net's EXISTING broker_password/channel_key to
        # implement "blank submission means keep the existing secret"
        # (see that function's docstring) -- there is nothing to keep
        # if this net doesn't exist, but that's caught below the same
        # way it always was, just slightly later than net_id's own type
        # check.
        existing = conn.execute("SELECT * FROM checkin_net WHERE id = ?", (net_id,)).fetchone()
        if existing is None:
            return JSONResponse({"error": "net not found"}, status_code=404)

        fields, err = _validate_net_fields(body, conn, current=dict(existing))
        if err is not None:
            return err

        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE checkin_net SET label=:label, kind=:kind, protocol=:protocol, "
            " connector_url=:connector_url, channel=:channel, hashtag=:hashtag, community_id=:community_id, "
            " weekday=:weekday, start_hour=:start_hour, end_hour=:end_hour, "
            " timezone=:timezone, start_date=:start_date, enabled=:enabled, "
            " broker_username=:broker_username, broker_password=:broker_password, "
            " channel_key=:channel_key, topic_root=:topic_root "
            " WHERE id=:id",
            {**fields, "id": net_id},
        )
        if cur.rowcount:
            _log_admin_action(
                conn, actor_account_id=session.account_id, action="checkin_net_update",
                detail=f"net_id={net_id} label={fields['label']!r} kind={fields['kind']}",
            )
        conn.execute("COMMIT")
    finally:
        conn.close()
    if not cur.rowcount:
        return JSONResponse({"error": "net not found"}, status_code=404)
    log.info("admin: updated checkin net %d", net_id)
    return JSONResponse(_scrub_secrets({"id": net_id, "window_text": net_window_text(fields), **fields}))


@router.post("/api/admin/checkin/nets/delete")
async def admin_checkin_net_delete(request: Request):
    """Remove a net. The caller must supply the net's exact `label` as
    confirmation -- the same player_id + display_name guard
    /api/admin/node/remove and /api/admin/player/delete already use,
    for the same reason: a stale or mistyped id must not silently
    delete the wrong net.

    Deletes only the checkin_net row. mc_checkin_award has no net_id at
    all (see app/db.py) -- a net's historical awards are keyed on
    (season, player, net_date, protocol), not on which net row produced
    them, so removing a net can never touch anyone's earned history.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    net_id = body.get("id") if isinstance(body, dict) else None
    label = body.get("label") if isinstance(body, dict) else None
    if not isinstance(net_id, int) or isinstance(net_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)
    if not isinstance(label, str) or not label:
        return JSONResponse({"error": "label is required"}, status_code=400)

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT label FROM checkin_net WHERE id = ?", (net_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return JSONResponse({"error": "net not found"}, status_code=404)
        if row["label"] != label:
            conn.execute("ROLLBACK")
            return JSONResponse({"error": "label does not match"}, status_code=409)
        conn.execute("DELETE FROM checkin_net WHERE id = ?", (net_id,))
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="checkin_net_delete",
            detail=f"net_id={net_id} label={label!r}",
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: deleted checkin net %d (%s)", net_id, label)
    return JSONResponse({"id": net_id, "deleted": True})


@router.post("/api/admin/checkin/config")
async def admin_checkin_config_update(request: Request):
    """Update the global check-in config singleton -- whether the
    poller runs at all, points, streak bonus, and the poller's own
    timing knobs. Takes effect on the very next poll cycle, no restart:
    app/checkin.py's poller reads this table fresh every cycle, never
    settings.py, by design (see load_checkin_config).
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    def _num(key, kind, min_v):
        v = body.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        v = kind(v)
        if v < min_v:
            return None
        return v

    enabled = bool(body.get("enabled"))
    points = _num("points", float, 0)
    streak_bonus = _num("streak_bonus", float, 0)
    streak_bonus_max = _num("streak_bonus_max", float, 0)
    poll_interval_seconds = _num("poll_interval_seconds", int, 1)
    directory_limit = _num("directory_limit", int, 1)
    directory_refresh_seconds = _num("directory_refresh_seconds", int, 1)

    if None in (points, streak_bonus, streak_bonus_max, poll_interval_seconds,
                directory_limit, directory_refresh_seconds):
        return JSONResponse(
            {"error": "points, streak_bonus, streak_bonus_max, poll_interval_seconds, "
                      "directory_limit, and directory_refresh_seconds are all required "
                      "and must be non-negative numbers (poll_interval_seconds, "
                      "directory_limit, and directory_refresh_seconds must be at least 1)"},
            status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO checkin_config(id, enabled, points, streak_bonus, streak_bonus_max, "
            " poll_interval_seconds, directory_limit, directory_refresh_seconds, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  enabled = excluded.enabled, points = excluded.points, "
            "  streak_bonus = excluded.streak_bonus, "
            "  streak_bonus_max = excluded.streak_bonus_max, "
            "  poll_interval_seconds = excluded.poll_interval_seconds, "
            "  directory_limit = excluded.directory_limit, "
            "  directory_refresh_seconds = excluded.directory_refresh_seconds, "
            "  updated_at = excluded.updated_at",
            (int(enabled), points, streak_bonus, streak_bonus_max, poll_interval_seconds,
             directory_limit, directory_refresh_seconds, now),
        )
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="checkin_config_update",
            detail=f"enabled={enabled} points={points}", now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: checkin config updated (enabled=%s points=%s)", enabled, points)
    return JSONResponse({
        "enabled": enabled, "points": points, "streak_bonus": streak_bonus,
        "streak_bonus_max": streak_bonus_max, "poll_interval_seconds": poll_interval_seconds,
        "directory_limit": directory_limit, "directory_refresh_seconds": directory_refresh_seconds,
        "updated_at": now,
    })


def _channel_names(items: list) -> list[str]:
    """Normalize a raw channel listing (a list of bare name strings, or
    a list of objects each carrying a `name`) down to one simple list
    of names -- what the admin panel's dropdown actually wants,
    regardless of which kind's shape it came from. Anything that isn't
    one of those two shapes per-entry is silently skipped rather than
    guessed at.
    """
    names: list[str] = []
    for item in items:
        if isinstance(item, str) and item:
            names.append(item)
        elif isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str) and name:
                names.append(name)
    return names


async def fetch_channel_names(kind: str, connector: str) -> list[str]:
    """The channel names one corescope or beacon connector lists. Raises
    if it cannot be reached or does not answer with JSON."""
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(5.0, connect=5.0),
        headers={"Accept": "application/json", "User-Agent": "meshwars/1.0"},
    ) as client:
        if kind == KIND_BEACON:
            r = await client.get("%s/api/v1/channels" % connector, params={"limit": 1000})
        else:
            r = await client.get("%s/api/channels" % connector)
        r.raise_for_status()
        data = r.json()

    if kind == KIND_BEACON:
        # Only keyKnown channels carry a `name` at all -- the rest are
        # unnamed and can never be typed into a net's `channel`, so
        # they are excluded here rather than offered as a dead-end
        # dropdown entry -- see BeaconClient's own comment on this.
        items = data.get("items") if isinstance(data, dict) else None
        channels: list[str] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict) or item.get("keyKnown") is not True:
                    continue
                name = item.get("name")
                if isinstance(name, str) and name:
                    channels.append(name)
        return channels

    # corescope: tolerant of shape, same reasoning
    # app/meshview_client.py's _unwrap_list applies to meshview's own
    # envelopes -- CoreScope's exact /api/channels shape is not
    # otherwise documented here, so this accepts a bare list or any of
    # the common wrapper keys rather than assuming one and returning
    # empty for the others. Normalized down to plain names either way
    # (see _channel_names) so the admin panel gets one simple shape
    # regardless of which kind it asked for.
    raw: list = []
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict):
        for key in ("channels", "data", "results"):
            v = data.get(key)
            if isinstance(v, list):
                raw = v
                break
    return _channel_names(raw)


@router.get("/api/admin/checkin/channels")
async def admin_checkin_channels(request: Request):
    """Proxy one connector's channel list, so the admin panel can offer
    a dropdown instead of a free-text channel name -- a typo here is
    invisible until the net silently never matches a message. Kind-
    aware: corescope and beacon each expose channels through a
    completely different endpoint and shape (see app/checkin.py's
    CoreScopeClient/BeaconClient), and meshview/mqtt/mqtt_meshtastic
    have no LISTABLE channel concept at all -- there is no channel-list
    API on an MQTT broker, and meshview is hashtag-scoped (see the
    module docstring), so for all three this always returns a clean,
    explicit "not applicable" response rather than an error the admin
    panel would have to special-case. mqtt and mqtt_meshtastic DO have
    a channel field now (see _validate_net_fields/_validate_source_fields'
    channel/hashtag handling) -- the operator just has to type it,
    same as they already type topic_root.

    Read-only and short-timeout: this is a person filling out a form,
    not anything the poller depends on, so a slow or dead connector
    must fail fast with a clean JSON error rather than hang the request
    or bubble up a 500.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard

    kind = (request.query_params.get("kind") or "").strip()
    if kind not in _NET_KINDS:
        return JSONResponse(
            {"error": "kind must be one of: " + ", ".join(_NET_KINDS)}, status_code=400)

    if kind in (KIND_MESHVIEW, KIND_MQTT, KIND_MQTT_MESHTASTIC):
        # Not an error -- there is genuinely nothing to list here for
        # any of the three: meshview is hashtag-scoped on every
        # channel, and mqtt/mqtt_meshtastic have no channel-listing API
        # at all (a broker is not queried for its channel names -- the
        # operator types one). See the docstring above. Checked BEFORE
        # the connector_url validation below (unlike the http(s)-only
        # kinds) since an mqtt connector is an mqtt(s):// broker URL,
        # not an http(s):// one, and there is no fetch to make for any
        # of these three anyway -- no reason to require a connector
        # param at all just to learn that.
        return JSONResponse({"channels": [], "applicable": False})

    connector = (request.query_params.get("connector") or "").strip().rstrip("/")
    if not (connector.startswith("http://") or connector.startswith("https://")):
        return JSONResponse(
            {"error": "connector must be an http:// or https:// URL"}, status_code=400)

    try:
        channels = await fetch_channel_names(kind, connector)
    except Exception as e:
        return JSONResponse({"error": "could not reach connector: %s" % e}, status_code=502)
    return JSONResponse({"channels": channels, "applicable": True})


# ---- observation sources (app/db.py's observation_source) -------------
#
# Discovery/confirmation-only connectors -- node discovery and node
# confirmation (app/checkin_api.py's POST /api/checkin/confirm/accept,
# and whatever discovery path task 2+ of this feature adds), NEVER
# check-in scoring. See observation_source's own comment in app/db.py
# for why this is a separate table from checkin_net rather than a net
# with a blank start_date faking "no window": there is no window here
# at all, only enabled/disabled.


def _validate_source_fields(body, conn, current: dict | None = None) -> tuple[dict, JSONResponse | None]:
    """Validate and normalize an observation source's editable fields --
    modeled closely on _validate_net_fields above (same _NET_KINDS/
    KIND_PROTOCOL vocabulary, same connector_url and mqtt-secret
    rules), but there is no scoring window on this table at all: the
    weekday/start_hour/end_hour/timezone/start_date/hashtag columns
    checkin_net carries simply do not exist on observation_source (see
    that table's own comment in app/db.py), so this function never
    reads or validates any of them -- a caller who submits one anyway
    (the same request body shape a net create/update form might reuse)
    has it silently ignored, not rejected.

    `current` is the existing observation_source row being edited (a
    dict, as admin_observation_source_update fetches before calling
    this), or None when creating -- consulted ONLY for the two mqtt
    secret fields, same "blank means keep" reasoning as
    _validate_net_fields/_validate_mqtt_fields.

    Returns (fields, None) on success, where `fields` is ready to bind
    straight into an INSERT/UPDATE; on the first thing wrong, returns
    ({}, response) with the 400 to hand back as-is.
    """
    if not isinstance(body, dict):
        return {}, JSONResponse({"error": "bad request"}, status_code=400)

    label, err = _validate_label(body)
    if err is not None:
        return {}, err

    kind, protocol, err = _validate_kind_and_protocol(body)
    if err is not None:
        return {}, err

    connector_url, err = _validate_connector_url(body, kind, "source")
    if err is not None:
        return {}, err

    community_id, err = _validate_community_id(body, conn)
    if err is not None:
        return {}, err

    # channel: required for corescope/beacon (channel NAME, same
    # convention as _validate_net_fields -- for beacon this is never
    # the instance-local numeric id BeaconClient resolves it to at poll
    # time, see that class), forced blank for meshview (there is no
    # hashtag column on this table to fall back to scoping by -- a
    # meshview source has nothing to narrow by at all, it only feeds
    # discovery), optional for mqtt (blank means subscribe to the
    # whole topic root), and REQUIRED for mqtt_meshtastic together with
    # topic_root (enforced below, in _validate_mqtt_fields) -- same
    # "never accidentally subscribe `#` to the whole public broker"
    # safety property _validate_net_fields' channel/hashtag block
    # documents for nets.
    channel = (body.get("channel") or "").strip()
    if kind in (KIND_CORESCOPE, KIND_BEACON):
        # Deliberately NOT required here, unlike the same kinds on a NET.
        # A net's channel says which channel's messages carry check-ins,
        # so a net without one has nothing to score. An observation
        # source never reads it: both paths a source feeds are
        # instance-wide directory calls, not channel-scoped message
        # reads -- confirm_scan_connector goes to
        # fetch_directory_search(name, limit) and
        # _refresh_mc_directory_if_stale to fetch_directory(limit), and
        # neither takes a channel (see app/checkin.py). Requiring one
        # would make the operator invent a value nothing ever reads, and
        # a wrong guess would look like configuration while changing
        # nothing. Stored as submitted if given, purely as a label.
        pass
    elif kind == KIND_MESHVIEW:
        channel = ""
    elif kind == KIND_MQTT_MESHTASTIC:
        if not channel:
            return {}, JSONResponse(
                {"error": "channel is required for a mqtt_meshtastic source"}, status_code=400)
    # KIND_MQTT: channel stays whatever was submitted -- optional.

    mqtt_fields, err = _validate_mqtt_fields(body, kind, current, "source")
    if err is not None:
        return {}, err

    enabled = bool(body.get("enabled", True))

    return {
        "label": label, "kind": kind, "protocol": protocol, "connector_url": connector_url,
        "channel": channel, "enabled": int(enabled), "community_id": community_id,
        **mqtt_fields,
    }, None


@router.get("/api/admin/observation/sources")
async def admin_observation_sources(request: Request):
    """Every observation_source row (enabled or not), for the admin
    panel's observation-sources section. last_poll_at/last_poll_error
    come straight off each row -- see app/mqtt_subscriber.py's
    _STATUS_UPDATE_SQL for the mqtt kinds, and whatever discovery path
    task 2+ of this feature wires up for the rest -- same visibility
    GET /api/admin/checkin/nets above gives nets, so a source that's
    silently failing shows up here without anyone reading logs.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    conn = connect()
    try:
        sources = [dict(r) for r in conn.execute(
            "SELECT * FROM observation_source ORDER BY id").fetchall()]
        for s in sources:
            s["enabled"] = bool(s["enabled"])
    finally:
        conn.close()
    # Never the raw broker_password/channel_key -- see _scrub_secrets.
    sources = [_scrub_secrets(s) for s in sources]
    return JSONResponse({"sources": sources})


@router.post("/api/admin/observation/sources/create")
async def admin_observation_source_create(request: Request):
    """Add an observation source. See app/db.py's observation_source
    table for the model -- the same connector shape as checkin_net,
    minus the scoring window, used only for node discovery and node
    confirmation, never check-in scoring.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        fields, err = _validate_source_fields(body, conn)
        if err is not None:
            return err

        conn.execute("BEGIN IMMEDIATE")
        source_id = _insert_source(conn, fields, now)
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="observation_source_create",
            detail=f"source_id={source_id} label={fields['label']!r} kind={fields['kind']}", now=now,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    log.info("admin: created observation source %d (%s, %s, %s)",
              source_id, fields["label"], fields["kind"], fields["connector_url"])
    return JSONResponse(_scrub_secrets({"id": source_id, "created_at": now, **fields}), status_code=201)


@router.post("/api/admin/observation/sources/update")
async def admin_observation_source_update(request: Request):
    """Update every editable field of an existing source -- same
    validation as create. Does not touch last_poll_at/last_poll_error
    (those belong to whatever polls/subscribes it, on its own next
    cycle against whatever this update just changed -- same "the
    route never writes these two columns" rule
    admin_checkin_net_update's own docstring states for nets).
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)
    source_id = body.get("id")
    if not isinstance(source_id, int) or isinstance(source_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)

    conn = connect()
    try:
        # Fetched BEFORE validation, not after -- same reason as
        # admin_checkin_net_update above: _validate_source_fields needs
        # the source's EXISTING broker_password/channel_key to
        # implement "blank submission means keep the existing secret"
        # (see _validate_mqtt_fields' docstring). There is nothing to
        # keep if this source doesn't exist, but that's caught below
        # the same way it always was, just slightly later than
        # source_id's own type check.
        existing = conn.execute(
            "SELECT * FROM observation_source WHERE id = ?", (source_id,)).fetchone()
        if existing is None:
            return JSONResponse({"error": "source not found"}, status_code=404)

        fields, err = _validate_source_fields(body, conn, current=dict(existing))
        if err is not None:
            return err

        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE observation_source SET label=:label, kind=:kind, protocol=:protocol, "
            " connector_url=:connector_url, channel=:channel, community_id=:community_id, "
            " broker_username=:broker_username, broker_password=:broker_password, "
            " channel_key=:channel_key, topic_root=:topic_root, enabled=:enabled "
            " WHERE id=:id",
            {**fields, "id": source_id},
        )
        if cur.rowcount:
            _log_admin_action(
                conn, actor_account_id=session.account_id, action="observation_source_update",
                detail=f"source_id={source_id} label={fields['label']!r} kind={fields['kind']}",
            )
        conn.execute("COMMIT")
    finally:
        conn.close()
    if not cur.rowcount:
        return JSONResponse({"error": "source not found"}, status_code=404)
    log.info("admin: updated observation source %d", source_id)
    return JSONResponse(_scrub_secrets({"id": source_id, **fields}))


@router.post("/api/admin/observation/sources/delete")
async def admin_observation_source_delete(request: Request):
    """Remove an observation source. The caller must supply the
    source's exact `label` as confirmation -- the same
    player_id/net_id + label guard /api/admin/node/remove,
    /api/admin/player/delete, and /api/admin/checkin/nets/delete
    already use, for the same reason: a stale or mistyped id must not
    silently delete the wrong source.

    Deletes only the observation_source row.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    source_id = body.get("id") if isinstance(body, dict) else None
    label = body.get("label") if isinstance(body, dict) else None
    if not isinstance(source_id, int) or isinstance(source_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)
    if not isinstance(label, str) or not label:
        return JSONResponse({"error": "label is required"}, status_code=400)

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT label FROM observation_source WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return JSONResponse({"error": "source not found"}, status_code=404)
        if row["label"] != label:
            conn.execute("ROLLBACK")
            return JSONResponse({"error": "label does not match"}, status_code=409)
        conn.execute("DELETE FROM observation_source WHERE id = ?", (source_id,))
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="observation_source_delete",
            detail=f"source_id={source_id} label={label!r}",
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: deleted observation source %d (%s)", source_id, label)
    return JSONResponse({"id": source_id, "deleted": True})


# ---- conversion: net <-> observation source -----------------------------
#
# A connector's shape (kind/protocol/connector_url/channel/broker
# credentials/enabled/community_id) is identical on both tables -- see
# observation_source's own comment in app/db.py -- so switching whether
# a row scores a net or not never needs the operator to re-type any of
# that, only to add or drop the schedule fields. Both directions run as
# ONE transaction (delete the old row, insert the new one, log the
# action) so a caller never observes a state with neither row or both.
#
# History safety: app/admin_ops.py's admin_checkin_net_delete documents
# that deleting a checkin_net row cannot destroy or orphan a player's
# earned history, because mc_checkin_award's PRIMARY KEY is
# (season_id, player_id, net_date) and its net_id column (see that
# table's own comment in app/db.py) is a nullable, non-foreign-key
# informational tag -- a row whose net_id pointed at a since-deleted
# net simply keeps that now-dangling id forever, exactly as it already
# would after a plain delete. Converting a net to a source deletes the
# checkin_net row the same way admin_checkin_net_delete does (no new
# behavior), so it carries the identical, already-accepted risk
# profile and nothing more. observation_source has no history table
# that references it at all -- app/checkin.py's _distinct_connectors
# (the only reader of BOTH tables together) matches by (kind,
# connector_url), never by id -- so converting a source to a net cannot
# orphan anything on that side either.


@router.post("/api/admin/checkin/nets/convert-to-source")
async def admin_checkin_net_convert_to_source(request: Request):
    """Convert an existing net into an observation source: same label,
    kind, connector fields, credentials, enabled, and community_id;
    the net's schedule (weekday/start_hour/end_hour/timezone/
    start_date/hashtag) is dropped, since observation_source has no
    such columns at all (see that table's comment in app/db.py). The
    net row is deleted and a new source row is created in the same
    transaction -- see the module comment above for why this carries
    no more history risk than a plain net delete already does.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    net_id = body.get("id") if isinstance(body, dict) else None
    if not isinstance(net_id, int) or isinstance(net_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)

    conn = connect()
    try:
        existing = conn.execute("SELECT * FROM checkin_net WHERE id = ?", (net_id,)).fetchone()
        if existing is None:
            return JSONResponse({"error": "net not found"}, status_code=404)
        existing = dict(existing)

        source_body = {
            "label": existing["label"], "kind": existing["kind"], "protocol": existing["protocol"],
            "connector_url": existing["connector_url"], "channel": existing["channel"],
            "broker_username": existing["broker_username"], "broker_password": existing["broker_password"],
            "channel_key": existing["channel_key"], "topic_root": existing["topic_root"],
            "enabled": bool(existing["enabled"]), "community_id": existing["community_id"],
        }
        fields, err = _validate_source_fields(source_body, conn)
        if err is not None:
            return err

        now = int(time.time())
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM checkin_net WHERE id = ?", (net_id,))
        cur = conn.execute(
            "INSERT INTO observation_source(label, kind, protocol, connector_url, channel, "
            " broker_username, broker_password, channel_key, topic_root, enabled, created_at, community_id) "
            "VALUES (:label, :kind, :protocol, :connector_url, :channel, "
            " :broker_username, :broker_password, :channel_key, :topic_root, :enabled, :created_at, :community_id)",
            {**fields, "created_at": now},
        )
        source_id = cur.lastrowid
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="checkin_net_convert_to_source",
            detail=f"net_id={net_id} -> source_id={source_id} label={fields['label']!r}", now=now,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    log.info("admin: converted checkin net %d to observation source %d", net_id, source_id)
    return JSONResponse(_scrub_secrets({"id": source_id, "created_at": now, **fields}), status_code=201)


@router.post("/api/admin/observation/sources/convert-to-net")
async def admin_observation_source_convert_to_net(request: Request):
    """Convert an existing observation source into a net: same label,
    kind, connector fields, credentials, enabled, and community_id,
    plus the schedule fields REQUIRED to make it scoreable
    (weekday/start_hour/end_hour/timezone/start_date, and hashtag where
    the kind needs one -- see _validate_net_fields). The source row is
    deleted and a new net row is created in the same transaction -- see
    the module comment above for why this is safe.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)
    source_id = body.get("id")
    if not isinstance(source_id, int) or isinstance(source_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)

    conn = connect()
    try:
        existing = conn.execute(
            "SELECT * FROM observation_source WHERE id = ?", (source_id,)).fetchone()
        if existing is None:
            return JSONResponse({"error": "source not found"}, status_code=404)
        existing = dict(existing)

        net_body = {
            "label": existing["label"], "kind": existing["kind"], "protocol": existing["protocol"],
            "connector_url": existing["connector_url"], "channel": existing["channel"],
            "hashtag": body.get("hashtag"),
            "broker_username": existing["broker_username"], "broker_password": existing["broker_password"],
            "channel_key": existing["channel_key"], "topic_root": existing["topic_root"],
            "enabled": bool(existing["enabled"]), "community_id": existing["community_id"],
            "weekday": body.get("weekday"), "start_hour": body.get("start_hour"),
            "end_hour": body.get("end_hour"), "timezone": body.get("timezone"),
            "start_date": body.get("start_date"),
        }
        fields, err = _validate_net_fields(net_body, conn)
        if err is not None:
            return err

        now = int(time.time())
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM observation_source WHERE id = ?", (source_id,))
        cur = conn.execute(
            "INSERT INTO checkin_net(label, kind, protocol, connector_url, channel, hashtag, "
            " weekday, start_hour, end_hour, timezone, start_date, enabled, created_at, "
            " broker_username, broker_password, channel_key, topic_root, community_id) "
            "VALUES (:label, :kind, :protocol, :connector_url, :channel, :hashtag, :weekday, "
            " :start_hour, :end_hour, :timezone, :start_date, :enabled, :created_at, "
            " :broker_username, :broker_password, :channel_key, :topic_root, :community_id)",
            {**fields, "created_at": now},
        )
        net_id = cur.lastrowid
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="observation_source_convert_to_net",
            detail=f"source_id={source_id} -> net_id={net_id} label={fields['label']!r}", now=now,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    log.info("admin: converted observation source %d to checkin net %d", source_id, net_id)
    return JSONResponse(
        _scrub_secrets({"id": net_id, "created_at": now, "window_text": net_window_text(fields), **fields}),
        status_code=201,
    )


# ---- communities: presentational grouping for the public "Where it's
# played" page (app/db.py's community table, GET /api/about/communities
# in app/mc_api.py). CRUD here mirrors the nets/sources routes above --
# same _role_guard, same label-confirmation delete, same admin_action_log
# convention.


def _validate_community_fields(body) -> tuple[dict, JSONResponse | None]:
    """name is the only required field -- everything else is optional
    descriptive text/links or display controls, defaulted the same way
    the `community` table itself defaults them (see app/db.py).
    """
    if not isinstance(body, dict):
        return {}, JSONResponse({"error": "bad request"}, status_code=400)
    name = (body.get("name") or "").strip()
    if not name:
        return {}, JSONResponse({"error": "name is required"}, status_code=400)

    region = (body.get("region") or "").strip()
    blurb = (body.get("blurb") or "").strip()
    url = (body.get("url") or "").strip()
    contact_url = (body.get("contact_url") or "").strip()

    display_order = body.get("display_order", 0)
    if not isinstance(display_order, int) or isinstance(display_order, bool):
        return {}, JSONResponse({"error": "display_order must be an integer"}, status_code=400)

    shown_on_about = bool(body.get("shown_on_about", True))

    return {
        "name": name, "region": region, "blurb": blurb, "url": url, "contact_url": contact_url,
        "display_order": display_order, "shown_on_about": int(shown_on_about),
    }, None


@router.get("/api/admin/communities")
async def admin_communities(request: Request):
    """Every community row, for the admin panel's Communities sub-list
    inside the merged Connections section.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    conn = connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM community ORDER BY display_order, name").fetchall()]
        for r in rows:
            r["shown_on_about"] = bool(r["shown_on_about"])
    finally:
        conn.close()
    return JSONResponse({"communities": rows})


@router.post("/api/admin/communities/create")
async def admin_community_create(request: Request):
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    fields, err = _validate_community_fields(body)
    if err is not None:
        return err

    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        community_id = _insert_community(conn, fields, now)
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="community_create",
            detail=f"community_id={community_id} name={fields['name']!r}", now=now,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    log.info("admin: created community %d (%s)", community_id, fields["name"])
    return JSONResponse({"id": community_id, "created_at": now, **fields}, status_code=201)


@router.post("/api/admin/communities/update")
async def admin_community_update(request: Request):
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)
    community_id = body.get("id")
    if not isinstance(community_id, int) or isinstance(community_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)

    fields, err = _validate_community_fields(body)
    if err is not None:
        return err

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE community SET name=:name, region=:region, blurb=:blurb, url=:url, "
            " contact_url=:contact_url, display_order=:display_order, shown_on_about=:shown_on_about "
            " WHERE id=:id",
            {**fields, "id": community_id},
        )
        if cur.rowcount:
            _log_admin_action(
                conn, actor_account_id=session.account_id, action="community_update",
                detail=f"community_id={community_id} name={fields['name']!r}",
            )
        conn.execute("COMMIT")
    finally:
        conn.close()
    if not cur.rowcount:
        return JSONResponse({"error": "community not found"}, status_code=404)
    log.info("admin: updated community %d", community_id)
    return JSONResponse({"id": community_id, **fields})


@router.post("/api/admin/communities/delete")
async def admin_community_delete(request: Request):
    """Remove a community. The caller must supply its exact `name` as
    confirmation, same guard as every other delete route above.

    Deleting a community does NOT delete or disable any net/source
    linked to it -- their community_id is set to NULL (unlinked),
    exactly as if the operator had cleared the field on each one by
    hand. Returns how many of each were unlinked.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    community_id = body.get("id") if isinstance(body, dict) else None
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(community_id, int) or isinstance(community_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)
    if not isinstance(name, str) or not name:
        return JSONResponse({"error": "name is required"}, status_code=400)

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT name FROM community WHERE id = ?", (community_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return JSONResponse({"error": "community not found"}, status_code=404)
        if row["name"] != name:
            conn.execute("ROLLBACK")
            return JSONResponse({"error": "name does not match"}, status_code=409)
        nets_cur = conn.execute(
            "UPDATE checkin_net SET community_id = NULL WHERE community_id = ?", (community_id,))
        sources_cur = conn.execute(
            "UPDATE observation_source SET community_id = NULL WHERE community_id = ?", (community_id,))
        conn.execute("DELETE FROM community WHERE id = ?", (community_id,))
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="community_delete",
            detail=f"community_id={community_id} name={name!r} "
                   f"unlinked_nets={nets_cur.rowcount} unlinked_sources={sources_cur.rowcount}",
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: deleted community %d (%s), unlinked %d nets and %d sources",
              community_id, name, nets_cur.rowcount, sources_cur.rowcount)
    return JSONResponse({
        "id": community_id, "deleted": True,
        "unlinked_nets": nets_cur.rowcount, "unlinked_sources": sources_cur.rowcount,
    })


# ---- paint source: meshview vs FreqMapper (app/db.py's freqmapper_config,
# app/freqmapper_ingest.py's poller, app/ingest.py's meshview gate) -------


def _scrub_freqmapper_secrets(cfg: dict) -> dict:
    """Never let freqmapper_config.api_key leave this process in a JSON
    response -- same rule, same shape as _scrub_secrets above for
    checkin_net's broker_password/channel_key. Replaced with a
    has_api_key boolean; every other field passes through unchanged.
    """
    out = dict(cfg)
    out["has_api_key"] = bool(out.pop("api_key", ""))
    return out


@router.get("/api/admin/paint")
async def admin_paint(request: Request):
    """Current meshview/FreqMapper paint-source config (secrets
    scrubbed) plus live status, for the admin panel's Paint section.
    config comes from load_freqmapper_config (app/freqmapper_ingest.py)
    -- the same fresh-every-read singleton both FreqMapperIngestor and
    app/ingest.py's Ingestor poll from, never settings.py, so what this
    route returns is exactly what the next poll cycle will act on.
    last_poll_at/last_poll_error inside it are written by
    FreqMapperIngestor after every completed cycle (see that module's
    _record_ok/_record_error). cursor is the raw stored combined-feed
    cursor value (app/db.py's cursor table, keyed
    freqmapper_ingest.COMBINED_CURSOR_KEY) -- opaque to this app, shown
    as-is so an operator can tell whether it has ever advanced at all.
    This is the combined /coverage-events feed's own cursor, not the
    old TX-only feed's (freqmapper_ingest.CURSOR_KEY) -- the two are
    stored separately and are not interchangeable; see that module's
    docstring. verification_count is how many distinct FreqMapper
    events (both verified_tx and passive_rx) this deployment has ever
    recorded (app/db.py's freqmapper_verification), the plainest "is
    anything actually arriving" number available.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    conn = connect()
    try:
        cfg = load_freqmapper_config(conn)
        cursor = get_cursor(conn, FREQMAPPER_CURSOR_KEY, "")
        verification_count = conn.execute(
            "SELECT count(*) FROM freqmapper_verification"
        ).fetchone()[0]
    finally:
        conn.close()
    return JSONResponse({
        "config": _scrub_freqmapper_secrets(cfg),
        "cursor": cursor,
        "verification_count": verification_count,
    })


@router.post("/api/admin/paint")
async def admin_paint_update(request: Request):
    """Update the meshview/FreqMapper paint-source config singleton.
    Takes effect on the very next poll cycle for both
    FreqMapperIngestor and app/ingest.py's Ingestor -- both read
    freqmapper_config fresh every cycle (load_freqmapper_config), never
    settings.py, by design (see app/freqmapper_ingest.py's module
    docstring). Switching mt_paint_source changes where live Meshtastic
    territory comes from; the admin panel guards that specific field
    with its own confirmation prompt before ever calling this route --
    this route itself has no way to tell an intentional switch from a
    typo, so it enforces only shape, not intent.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    mt_paint_source = body.get("mt_paint_source")
    if mt_paint_source not in ("meshview", "freqmapper", "both"):
        return JSONResponse(
            {"error": "mt_paint_source must be 'meshview', 'freqmapper', or 'both'"},
            status_code=400)

    enabled = bool(body.get("enabled"))
    base_url = (body.get("base_url") or "").strip().rstrip("/")
    if enabled and not (base_url.startswith("http://") or base_url.startswith("https://")):
        return JSONResponse(
            {"error": "base_url must be an http:// or https:// URL when FreqMapper is enabled"},
            status_code=400)

    def _int(key, min_v, max_v):
        v = body.get(key)
        if isinstance(v, bool) or not isinstance(v, int):
            return None
        if not (min_v <= v <= max_v):
            return None
        return v

    def _num(key, min_v):
        v = body.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        v = float(v)
        if v < min_v:
            return None
        return v

    poll_interval_seconds = _int("poll_interval_seconds", 1, 86400)
    # 1-1000: 1000 is the upstream's own documented page-size ceiling --
    # see app/freqmapper_ingest.py's _MAX_LIMIT, which clamps to the
    # same range independently of this validation (defense in depth,
    # not the only place this is enforced).
    page_limit = _int("page_limit", 1, 1000)
    points_per_event = _num("points_per_event", 0)
    unique_painter_bonus = _num("unique_painter_bonus", 0)

    if None in (poll_interval_seconds, page_limit, points_per_event, unique_painter_bonus):
        return JSONResponse(
            {"error": "poll_interval_seconds (1-86400), page_limit (1-1000), "
                      "points_per_event, and unique_painter_bonus (both >= 0) are all "
                      "required and must be within range"},
            status_code=400)

    # paint_from: same shape as checkin_net's own start_date validation
    # above (empty, or a real YYYY-MM-DD) -- see freqmapper_config's
    # comment in app/db.py for why empty means block every event rather
    # than no lower bound.
    paint_from = (body.get("paint_from") or "").strip()
    if paint_from:
        try:
            date.fromisoformat(paint_from)
        except ValueError:
            return JSONResponse(
                {"error": "paint_from must be YYYY-MM-DD or empty"}, status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        # api_key is a SECRET (see app/db.py's checkin_net comment on
        # broker_password/channel_key for the general rule this
        # follows): a blank submitted value means KEEP THE EXISTING key,
        # not "clear it" -- GET /api/admin/paint never returns the real
        # value, so a form that always echoes '' into this field would
        # otherwise silently wipe the key on every unrelated edit.
        # clear_api_key is the explicit way to actually blank it out.
        current = conn.execute("SELECT api_key FROM freqmapper_config WHERE id = 1").fetchone()
        current_api_key = current["api_key"] if current else ""
        if body.get("clear_api_key") is True:
            api_key = ""
        else:
            submitted = body.get("api_key")
            api_key = submitted if isinstance(submitted, str) and submitted else current_api_key

        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO freqmapper_config(id, mt_paint_source, enabled, base_url, api_key, "
            " poll_interval_seconds, page_limit, points_per_event, unique_painter_bonus, "
            " paint_from, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  mt_paint_source = excluded.mt_paint_source, enabled = excluded.enabled, "
            "  base_url = excluded.base_url, api_key = excluded.api_key, "
            "  poll_interval_seconds = excluded.poll_interval_seconds, "
            "  page_limit = excluded.page_limit, points_per_event = excluded.points_per_event, "
            "  unique_painter_bonus = excluded.unique_painter_bonus, "
            "  paint_from = excluded.paint_from, "
            "  updated_at = excluded.updated_at",
            (mt_paint_source, int(enabled), base_url, api_key, poll_interval_seconds,
             page_limit, points_per_event, unique_painter_bonus, paint_from, now),
        )
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="paint_update",
            detail=f"mt_paint_source={mt_paint_source} enabled={enabled}", now=now,
        )
        conn.execute("COMMIT")
        cfg = load_freqmapper_config(conn)
    finally:
        conn.close()
    log.info(
        "admin: paint config updated (mt_paint_source=%s enabled=%s base_url=%s)",
        mt_paint_source, enabled, base_url,
    )
    return JSONResponse({"config": _scrub_freqmapper_secrets(cfg)})


@router.post("/api/admin/paint/clear-cursor")
async def admin_paint_clear_cursor(request: Request):
    """Clear the stored combined-feed cursor (app/db.py's cursor table,
    key freqmapper_ingest.COMBINED_CURSOR_KEY) so the next poll re-walks
    /coverage-events from the very beginning. A real operational need,
    not just a reset button: when the upstream moves from its
    development host to production, a cursor issued by the old backend
    may not resolve against the new one at all -- polling would then
    either error or silently never advance. Only the combined feed's own
    cursor is cleared -- the old TX-only feed's cursor
    (freqmapper_ingest.CURSOR_KEY) is left untouched, since this module
    no longer reads it (see that module's docstring for why it is kept
    at all: a rollback safety net).

    An event this loop has genuinely already looked at, painted or not,
    is safe to see again after a clear -- dedup (keyed on each event's
    own verification_id/reception_id field, see
    app/freqmapper_ingest.py's _process_one_event and
    freqmapper_verification's own comment in app/db.py) runs before
    anything else touches an event, so an already-seen one coming back
    around is a no-op, not a replay or a double-score. That is NOT the
    whole safety story, though -- see the 2026-09-08 incident this
    documents (app/freqmapper_ingest.py's module docstring, "THE ACTUAL
    FIX"): re-walking from the beginning also legitimately hands back
    events this deployment has genuinely never looked at before, which
    dedup cannot and must not treat as duplicates. The high-water-mark
    backfill guard (same module) is what actually keeps THOSE from
    re-painting the live board: an event whose occurred_at falls before
    freqmapper_ingest.HIGH_WATER_MARK_KEY's stored value is recorded
    (so it is never re-evaluated) but never painted, unless an operator
    has separately opted into freqmapper_config.allow_backfill. In other
    words, clearing this cursor is safe by default specifically because
    that guard exists, not because dedup alone was ever enough.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM cursor WHERE k = ?", (FREQMAPPER_CURSOR_KEY,))
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="paint_clear_cursor",
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: cleared freqmapper cursor")
    return JSONResponse({"cleared": True})


# ---- tile release (app/db.py's tile_release_config) ----------------------
#
# Automatic release of long-abandoned MeshCore territory -- see
# app/mc_scoring.py's "automatic release of long-abandoned territory"
# section and app/mc_ingest.py's load_tile_release_config/
# McIngestor._release_expired_tiles_sync for the feature itself. These
# three routes are its admin panel surface: GET the current knobs, POST
# a read-only projection of what a candidate zero_hours would release
# right now (so an operator sees the number before committing to it),
# and POST to actually save. See admin_tile_release_config_update's own
# docstring for the confirmation gate on the one destructive transition
# (dry_run True -> False).


@router.get("/api/admin/tile_release/config")
async def admin_tile_release_config(request: Request):
    """Current tile_release_config singleton, read fresh -- same
    "whole singleton, one GET" shape GET /api/admin/checkin/config uses
    for its own config. Includes the server-side floor/ceiling
    (app/mc_scoring.py's TILE_RELEASE_ZERO_HOURS_FLOOR/
    TILE_RELEASE_MAX_PER_SWEEP_*) so the panel can show/enforce them
    client-side too without hardcoding a second copy that could drift
    from the numbers actually enforced in admin_tile_release_config_update
    below -- the client-side copy is a courtesy, never the guard; the
    server validates every save regardless of what the UI sends.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    conn = connect()
    try:
        cfg = load_tile_release_config(conn)
    finally:
        conn.close()
    return JSONResponse({
        **cfg,
        "zero_hours_floor": mc_scoring.TILE_RELEASE_ZERO_HOURS_FLOOR,
        "max_per_sweep_floor": mc_scoring.TILE_RELEASE_MAX_PER_SWEEP_FLOOR,
        "max_per_sweep_ceiling": mc_scoring.TILE_RELEASE_MAX_PER_SWEEP_CEILING,
    })


@router.post("/api/admin/tile_release/projection")
async def admin_tile_release_projection(request: Request):
    """Read-only preview: how many cells a candidate zero_hours would
    release RIGHT NOW, plus a per-team breakdown against each team's
    current total -- reuses mc_scoring.find_expired_tiles()'s own decay
    math rather than re-deriving it, so this number can never drift
    from what a real sweep would actually do with the same zero_hours.
    This is what admin_tile_release_config_update's confirmation gate
    (below) re-checks a caller's confirm_release_count against, and
    what the admin panel calls live as an operator adjusts the zero_hours
    field, before ever saving anything.

    Never mutates anything -- no BEGIN IMMEDIATE, no write of any kind
    -- callable as often as the panel likes. Deliberately accepts a
    candidate BELOW the server-side floor (app/mc_scoring.py's
    TILE_RELEASE_ZERO_HOURS_FLOOR): the floor is enforced only where it
    matters, on the save route below, so an operator can see exactly
    why the floor exists (a low candidate's own inflated percentage)
    rather than being blocked from even looking.

    No active MeshCore season returns an all-zero projection rather
    than an error -- there is genuinely nothing to release, the same
    "nothing to log" case _release_expired_tiles_sync treats as a
    no-op.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    zero_hours = body.get("zero_hours")
    if isinstance(zero_hours, bool) or not isinstance(zero_hours, (int, float)) or zero_hours <= 0:
        return JSONResponse({"error": "zero_hours must be a positive number"}, status_code=400)
    zero_hours = int(zero_hours)

    now_ts = int(time.time())
    conn = connect()
    try:
        season = conn.execute(
            "SELECT id FROM mc_season WHERE protocol = ? AND status = 'active' "
            "ORDER BY id DESC LIMIT 1",
            (MC_PROTOCOL,),
        ).fetchone()
        if season is None:
            return JSONResponse({
                "season_id": None, "zero_hours": zero_hours, "count": 0,
                "board_total": 0, "board_pct": 0.0, "by_team": [],
            })
        season_id = season["id"]
        expired = mc_scoring.find_expired_tiles(conn, season_id, now_ts, zero_hours, limit=None)
        totals = mc_scoring.team_tile_counts(conn, season_id)
    finally:
        conn.close()

    by_team_counts: dict[str, int] = {}
    for e in expired:
        by_team_counts[e.team] = by_team_counts.get(e.team, 0) + 1
    board_total = sum(totals.values())
    by_team = [
        {
            "team": team,
            "count": n,
            "team_total": totals.get(team, 0),
            "pct": round(100.0 * n / totals[team], 1) if totals.get(team) else 0.0,
        }
        for team, n in sorted(by_team_counts.items())
    ]
    return JSONResponse({
        "season_id": season_id,
        "zero_hours": zero_hours,
        "count": len(expired),
        "board_total": board_total,
        "board_pct": round(100.0 * len(expired) / board_total, 1) if board_total else 0.0,
        "by_team": by_team,
    })


@router.post("/api/admin/tile_release/config")
async def admin_tile_release_config_update(request: Request):
    """Update the tile_release_config singleton -- whether the sweep
    runs at all, the abandonment window (zero_hours), dry_run, and the
    per-sweep ceiling (max_per_sweep). Takes effect on the very next
    housekeeping sweep, no restart: app/mc_ingest.py's
    _release_expired_tiles_sync reads this table fresh every cycle (see
    load_tile_release_config).

    zero_hours is rejected below mc_scoring.TILE_RELEASE_ZERO_HOURS_FLOOR
    with 400 -- that floor is NOT itself operator-editable, see that
    constant's own comment for the measured board-wipe numbers behind
    it. max_per_sweep is bounded to
    [TILE_RELEASE_MAX_PER_SWEEP_FLOOR, ..._CEILING], same treatment.

    Turning dry_run OFF -- and only that transition; off-to-off,
    on-to-on, or turning it back ON all pass straight through with no
    extra gate -- is the moment the sweep starts actually deleting
    rows, so it requires confirm_release_count: the caller's own copy
    of what POST .../projection just told them THIS zero_hours would
    release, right now. That number is re-checked here against a FRESH
    call to the same find_expired_tiles() math, inside this route's own
    write transaction, and rejected with 409 on any mismatch -- stale
    (the panel's number is out of date, e.g. the board moved since it
    was fetched) or simply never supplied. Same "matching value checked
    server-side against a fresh read, 409 on mismatch" shape
    app/admin_api.py's radio-remove/player-delete/reissue routes use
    for their own irreversible actions (see e.g. the display_name check
    in the radio-remove route around app/admin_api.py:914-924) --
    matched here against a computed release count instead of a typed
    display_name, because a stale projection is the actual danger for
    this action, not a stale identity.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    enabled = bool(body.get("enabled"))
    dry_run = bool(body.get("dry_run"))

    zero_hours_raw = body.get("zero_hours")
    if isinstance(zero_hours_raw, bool) or not isinstance(zero_hours_raw, (int, float)):
        return JSONResponse({"error": "zero_hours is required and must be a number"}, status_code=400)
    zero_hours = int(zero_hours_raw)
    if zero_hours < mc_scoring.TILE_RELEASE_ZERO_HOURS_FLOOR:
        return JSONResponse(
            {"error": f"zero_hours must be at least {mc_scoring.TILE_RELEASE_ZERO_HOURS_FLOOR} "
                      f"hours ({mc_scoring.TILE_RELEASE_ZERO_HOURS_FLOOR // 24} days)"},
            status_code=400,
        )

    max_per_sweep_raw = body.get("max_per_sweep")
    if isinstance(max_per_sweep_raw, bool) or not isinstance(max_per_sweep_raw, (int, float)):
        return JSONResponse({"error": "max_per_sweep is required and must be a number"}, status_code=400)
    max_per_sweep = int(max_per_sweep_raw)
    if not (mc_scoring.TILE_RELEASE_MAX_PER_SWEEP_FLOOR <= max_per_sweep
            <= mc_scoring.TILE_RELEASE_MAX_PER_SWEEP_CEILING):
        return JSONResponse(
            {"error": f"max_per_sweep must be between {mc_scoring.TILE_RELEASE_MAX_PER_SWEEP_FLOOR} "
                      f"and {mc_scoring.TILE_RELEASE_MAX_PER_SWEEP_CEILING}"},
            status_code=400,
        )

    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT enabled, zero_hours, dry_run, max_per_sweep FROM tile_release_config WHERE id = 1"
        ).fetchone()
        before = dict(existing) if existing is not None else {
            "enabled": 0, "zero_hours": zero_hours, "dry_run": 1, "max_per_sweep": max_per_sweep,
        }
        was_dry_run = bool(before["dry_run"])

        if was_dry_run and not dry_run:
            confirm = body.get("confirm_release_count")
            if isinstance(confirm, bool) or not isinstance(confirm, int):
                conn.execute("ROLLBACK")
                return JSONResponse(
                    {"error": "confirm_release_count is required to turn dry_run off -- "
                              "fetch the current projection and pass its count back"},
                    status_code=409,
                )
            season = conn.execute(
                "SELECT id FROM mc_season WHERE protocol = ? AND status = 'active' "
                "ORDER BY id DESC LIMIT 1",
                (MC_PROTOCOL,),
            ).fetchone()
            fresh_count = 0
            if season is not None:
                fresh_count = len(mc_scoring.find_expired_tiles(
                    conn, season["id"], now, zero_hours, limit=None))
            if confirm != fresh_count:
                conn.execute("ROLLBACK")
                return JSONResponse(
                    {"error": f"projected release count has changed (now {fresh_count}) -- "
                              "refresh the projection and confirm again"},
                    status_code=409,
                )

        conn.execute(
            "INSERT INTO tile_release_config(id, enabled, zero_hours, dry_run, max_per_sweep, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  enabled = excluded.enabled, zero_hours = excluded.zero_hours, "
            "  dry_run = excluded.dry_run, max_per_sweep = excluded.max_per_sweep, "
            "  updated_at = excluded.updated_at",
            (int(enabled), zero_hours, int(dry_run), max_per_sweep, now),
        )
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="tile_release_config_update",
            detail=(
                f"enabled {bool(before['enabled'])}->{enabled} "
                f"zero_hours {before['zero_hours']}->{zero_hours} "
                f"dry_run {was_dry_run}->{dry_run} "
                f"max_per_sweep {before['max_per_sweep']}->{max_per_sweep}"
            ),
            now=now,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    log.info(
        "admin: tile release config updated (enabled=%s zero_hours=%s dry_run=%s max_per_sweep=%s)",
        enabled, zero_hours, dry_run, max_per_sweep,
    )
    return JSONResponse({
        "enabled": enabled, "zero_hours": zero_hours, "dry_run": dry_run,
        "max_per_sweep": max_per_sweep, "updated_at": now,
    })


@router.get("/api/admin/notice")
async def admin_notice(request: Request):
    """The one-time update notice's current saved state, for the admin
    panel's Notice section to load into its form. Singleton row (see
    app/db.py's `notice` table) -- there is only ever one to fetch, and
    a DB that has never had one saved gets all-empty/inactive defaults
    rather than a 404, so the form just opens blank.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard

    conn = connect()
    try:
        row = conn.execute(
            "SELECT version_key, title, body, active, updated_at FROM notice WHERE id = 1"
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        return JSONResponse({
            "version_key": "", "title": "", "body": "", "active": False, "updated_at": None,
        })
    return JSONResponse({
        "version_key": row["version_key"],
        "title": row["title"],
        "body": row["body"],
        "active": bool(row["active"]),
        "updated_at": row["updated_at"],
    })


@router.post("/api/admin/notice")
async def admin_notice_save(request: Request):
    """Save the one-time update notice.

    Singleton row, upserted by the fixed id -- re-saving the same
    version_key updates what is already published (fixing a typo, say)
    without re-showing it to anyone who already dismissed it; only a
    NEW version_key does that, because the version_key IS the
    localStorage dismissal key the player-facing map checks (see
    app/notice_api.py's GET /api/notice and frontend/map2.js).

    All three text fields are required even to save a draft -- there is
    one form, not a partial/full distinction, and `active` is what
    actually controls whether it's live. Setting active=false is the
    "make it easy to clear" path the admin UI's quick button uses: it
    resends whatever is already saved with active flipped off, so
    retiring a notice never requires retyping it.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    version_key = (body.get("version_key") or "").strip()
    title = (body.get("title") or "").strip()
    notice_body = (body.get("body") or "").strip()
    active = bool(body.get("active"))

    if not version_key or len(version_key) > 40:
        return JSONResponse(
            {"error": "version_key is required, 40 characters max"}, status_code=400)
    if not title or len(title) > 200:
        return JSONResponse({"error": "title is required, 200 characters max"}, status_code=400)
    if not notice_body or len(notice_body) > 4000:
        return JSONResponse({"error": "body is required, 4000 characters max"}, status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO notice(id, version_key, title, body, active, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  version_key = excluded.version_key, "
            "  title = excluded.title, "
            "  body = excluded.body, "
            "  active = excluded.active, "
            "  updated_at = excluded.updated_at",
            (version_key, title, notice_body, int(active), now),
        )
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="notice_save",
            detail=f"version_key={version_key!r} active={active}", now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()

    log.info("admin: notice saved (version_key=%r, active=%s)", version_key, active)
    return JSONResponse({
        "version_key": version_key,
        "title": title,
        "body": notice_body,
        "active": active,
        "updated_at": now,
    })


# ---- Discord announcements (app/db.py's discord_config/discord_outbox,
# app/discord_notify.py, app/discord_bot.py, app/discord_leaderboard.py) --


def _scrub_discord_secrets(cfg: dict) -> dict:
    """Never let discord_config.webhook_url leave this process in a
    JSON response -- same rule, same shape as _scrub_freqmapper_secrets
    above for freqmapper_config.api_key. Replaced with a webhook_set
    boolean plus a last-4-characters hint (enough for an operator to
    recognize "yes, that's the one I pasted in" without ever showing
    the credential itself); every other field passes through unchanged.
    """
    out = dict(cfg)
    url = out.pop("webhook_url", "") or ""
    out["webhook_set"] = bool(url)
    out["webhook_hint"] = url[-4:] if url else ""
    return out


def _scrub_discord_channel(row: dict) -> dict:
    """Same never-return-the-real-URL rule as _scrub_discord_secrets()
    above, applied to one discord_channel row: kind, enabled,
    webhook_set, webhook_hint (last 4 characters), updated_at. Used by
    GET /api/admin/discord for every row in the routing table -- a
    per-kind webhook is exactly as much a bearer credential as
    discord_config's own default one (see app/discord_notify.py's module
    docstring), so it gets the identical treatment, never the real
    value, no matter which table it lives in.
    """
    url = row.get("webhook_url") or ""
    return {
        "kind": row["kind"],
        "enabled": bool(row["enabled"]),
        "webhook_set": bool(url),
        "webhook_hint": url[-4:] if url else "",
        "updated_at": row.get("updated_at", 0),
    }


@router.get("/api/admin/discord")
async def admin_discord(request: Request):
    """Current Discord announcement config (secret scrubbed) plus
    outbox health, for the admin panel's Discord section. config comes
    from load_discord_config (app/discord_notify.py) -- the same
    fresh-every-read singleton enqueue()/the drain loop/
    build_month_honors_embed() all read, never settings.py, so what
    this route returns is exactly what the next freeze or drain cycle
    will act on. `failed` is a SUBSET of `pending` (attempts > 0 AND
    posted_at IS NULL) -- a row that has failed at least once but has
    not yet hit discord_outbox_max_attempts is both pending (still
    eligible to be retried) and failed (the last attempt did not
    succeed); this is not a disjoint three-way split. `recent` is the
    most recent 10 outbox rows regardless of status, newest first --
    last_error is safe to show here, it is Discord's own response text
    describing what was wrong with the payload this app sent, never a
    credential (see app/discord_notify.py's module docstring).

    `channels` is every discord_channel row (app/discord_notify.py's
    load_discord_channels()), each scrubbed by _scrub_discord_channel()
    above -- same never-return-the-real-webhook rule as `config` itself,
    sorted by kind so the admin table renders in a stable order across
    reloads rather than shuffling with SQLite's own unspecified row
    order.

    `config.bot_token_set` is app/discord_bot.py's role-sync bot token
    (settings.discord_bot_token) -- NEVER the token itself, only whether
    one is configured, same never-return-the-real-secret rule as every
    webhook field on this same response, except this one lives in the
    environment, not discord_config, so it isn't already covered by
    _scrub_discord_secrets(). `team_roles` is every discord_team_role
    row (team, role_id, channel_id, updated_at) -- neither a role id nor
    a channel id is a credential (visible to anyone in the server who
    can see that role/channel at all), so both are returned as-is;
    channel_id is NULL/None until ensure_team_channels() has actually
    run for that team. `config` also carries team_channels_enabled/
    team_category_name/team_category_id straight through from
    load_discord_config() -- none of the three is a secret either, same
    reasoning as guild_id. `last_reconcile` is app/discord_bot.py's
    get_last_reconcile() -- the most recent reconcile pass, manual or
    scheduled, process-local (see that function's own docstring for why
    it doesn't survive a restart). `leaderboard` is
    app/discord_leaderboard.py's leaderboard_admin_status() -- whether
    the pinned leaderboard message has ever been posted, a jump link,
    pinned yes/no, and when its content last changed; the three plain
    leaderboard_* config fields themselves already come through
    unscrubbed in `config` above, same as guild_id.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    conn = connect()
    try:
        cfg = discord_notify.load_discord_config(conn)
        channels = discord_notify.load_discord_channels(conn)
        pending = conn.execute(
            "SELECT count(*) FROM discord_outbox WHERE posted_at IS NULL"
        ).fetchone()[0]
        posted = conn.execute(
            "SELECT count(*) FROM discord_outbox WHERE posted_at IS NOT NULL"
        ).fetchone()[0]
        failed = conn.execute(
            "SELECT count(*) FROM discord_outbox WHERE attempts > 0 AND posted_at IS NULL"
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT id, kind, key, posted_at, attempts, last_error FROM discord_outbox "
            " ORDER BY id DESC LIMIT 10"
        ).fetchall()
        team_roles = conn.execute(
            "SELECT team, role_id, channel_id, updated_at FROM discord_team_role ORDER BY team"
        ).fetchall()
        leaderboard_status = discord_leaderboard.leaderboard_admin_status(conn, cfg)
    finally:
        conn.close()
    config_out = _scrub_discord_secrets(cfg)
    config_out["bot_token_set"] = bool(settings.discord_bot_token)
    base_url = (settings.oauth_public_base_url or "").rstrip("/")
    return JSONResponse({
        "config": config_out,
        "channels": [_scrub_discord_channel(c) for _, c in sorted(channels.items())],
        "team_roles": [dict(r) for r in team_roles],
        "last_reconcile": discord_bot.get_last_reconcile(),
        # The pinned leaderboard (app/discord_leaderboard.py) -- whether
        # a message has ever been posted, a jump link, pinned yes/no, and
        # when its content last actually changed. `config` above already
        # carries leaderboard_enabled/leaderboard_interval_seconds/
        # leaderboard_top_n straight through from load_discord_config()
        # (none of the three is a secret), so this block is only the
        # separate discord_pinned_message state, not a duplicate of those.
        "leaderboard": leaderboard_status,
        "outbox": {
            "pending": pending,
            "posted": posted,
            "failed": failed,
            "recent": [dict(r) for r in rows],
        },
        # The URL an operator pastes into Discord's developer portal
        # (Interactions Endpoint URL) for app/discord_interactions.py's
        # slash commands -- neither app_id nor public_key is a secret
        # (both already pass through config_out above unscrubbed), so
        # the only thing worth computing here is the absolute URL
        # itself, same absolute-or-omitted rule as every embed `url`
        # app/discord_notify.py builds (a relative path is meaningless
        # to paste into a form outside this app). Empty when
        # OAUTH_PUBLIC_BASE_URL isn't configured -- there is no URL to
        # show yet in that case.
        "interactions_endpoint_url": f"{base_url}/api/discord/interactions" if base_url else "",
    })


@router.post("/api/admin/discord")
async def admin_discord_update(request: Request):
    """Update the Discord announcement config singleton. Takes effect
    on the very next freeze/roll/weekly-recap due-check
    (build_month_honors_embed()/build_season_close_embed()/
    build_weekly_recap_embed(), all via enqueue()) or drain cycle -- all
    read discord_config fresh every
    time (load_discord_config), never settings.py.

    announce_month_honors, announce_season_close, announce_weekly_recap,
    and announce_net_wrapup are four INDEPENDENT per-kind gates, same
    plain bool(body.get(...)) shape as `enabled` itself -- unlike
    webhook_url below, there is no "omit to keep the current value"
    special case for any of them, so the admin form always submits all
    four explicitly. (announce_place_activation is no longer one of
    them: the per-event place announcement it gated was retired
    2026-09-16 in favour of announce_weekly_recap's Sunday recap -- see
    that column's own comment in app/db.py. The column itself still
    exists, per this codebase's "never drop a column" rule, but this
    route no longer reads, writes, or returns it.)

    webhook_url is a SECRET (see discord_config's own comment in
    app/db.py): an ABSENT or empty-string webhook_url in the body
    leaves the stored value UNCHANGED, not cleared -- GET
    /api/admin/discord never returns the real value, so a form that
    always echoes '' into this field would otherwise silently wipe the
    webhook on every unrelated edit. Same exact contract POST
    /api/admin/paint already applies to freqmapper_config.api_key (see
    that route's own docstring); clear_webhook is the explicit way to
    actually blank this one out.

    roles_enabled and guild_id (app/discord_bot.py's role sync -- an
    entirely separate feature from every announce_* field above) are
    saved the same plain way as `enabled` and `username`: no "omit to
    keep current" special case, since neither is a secret (a guild id
    is visible to anyone in the server, same as a channel id -- see
    app/config.py's discord_guild_id comment). Whether the BOT TOKEN
    itself is set is never accepted or returned here at all -- that is
    settings.discord_bot_token, environment-only, exactly like
    account_totp_encryption_key (see GET /api/admin/discord's own
    `bot_token_set` field for the one thing this app ever reveals about
    it).

    team_channels_enabled and team_category_name (app/discord_bot.py's
    private team channels, layered on top of role sync -- see that
    module's ensure_team_channels()) are saved the same plain,
    always-explicit way as roles_enabled/guild_id above -- neither is a
    secret, a blank team_category_name is accepted as-is (
    ensure_team_channels() itself falls back to "Teams" when this is
    blank), and there is no "omit to keep current" case for either.
    team_category_id is NEVER accepted here -- it is this app's own
    discovered/created id, written only by ensure_team_channels() itself
    (see that column's own comment in app/db.py); an admin form has no
    business setting it directly.

    slash_enabled, app_id, and public_key (app/discord_interactions.py's
    slash commands -- a FOURTH, separate Discord integration) are saved
    the same plain, always-explicit way as roles_enabled/guild_id above:
    neither app_id nor public_key is a secret (see discord_config's own
    comment in app/db.py), so there is no "omit to keep current" case
    for either. Registering the commands themselves is a SEPARATE step
    (POST /api/admin/discord/slash/register), not done here.

    leaderboard_enabled, leaderboard_interval_seconds, and
    leaderboard_top_n (app/discord_leaderboard.py's pinned leaderboard --
    a FIFTH, separate feature) are saved the same plain, always-explicit
    way as roles_enabled/guild_id above -- neither is a secret, so there
    is no "omit to keep current" case for any of them. The interval and
    top-N are clamped to a floor (30 seconds, 1 player) here rather than
    trusting the admin form's own client-side `min` attribute. Running a
    pass immediately is a SEPARATE step (POST
    /api/admin/discord/leaderboard/run), not done here.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    enabled = bool(body.get("enabled"))
    username = (body.get("username") or "").strip()
    team_emoji = (body.get("team_emoji") or "").strip()
    announce_month_honors = bool(body.get("announce_month_honors"))
    announce_season_close = bool(body.get("announce_season_close"))
    announce_weekly_recap = bool(body.get("announce_weekly_recap"))
    announce_net_wrapup = bool(body.get("announce_net_wrapup"))
    roles_enabled = bool(body.get("roles_enabled"))
    guild_id = (body.get("guild_id") or "").strip()
    team_channels_enabled = bool(body.get("team_channels_enabled"))
    team_category_name = (body.get("team_category_name") or "").strip()
    # Slash commands (app/discord_interactions.py) -- neither app_id nor
    # public_key is a secret (see discord_config's own comment in
    # app/db.py), so both are saved the same plain, always-explicit way
    # as guild_id above: no "omit to keep current" special case.
    slash_enabled = bool(body.get("slash_enabled"))
    app_id = (body.get("app_id") or "").strip()
    public_key = (body.get("public_key") or "").strip()
    # Leaderboard (app/discord_leaderboard.py) -- a fifth, separate
    # feature, saved the same plain, always-explicit way as roles_enabled/
    # guild_id above: neither the interval nor top-N is a secret, so
    # there is no "omit to keep current" case for either. Both are
    # clamped to a sane floor here (never 0 or negative) rather than
    # trusting the admin form's own client-side `min` attribute, which a
    # direct API call could simply not send.
    leaderboard_enabled = bool(body.get("leaderboard_enabled"))
    try:
        # Deliberately `body.get(key, default)`, not `body.get(key) or
        # default` -- the latter would treat an explicit 0 the same as
        # "not given at all" and silently reset it to the default
        # instead of clamping it to the floor below, which is what an
        # operator who actually typed 0 should see happen.
        leaderboard_interval_seconds = max(int(body.get("leaderboard_interval_seconds", 600)), 30)
        leaderboard_top_n = max(int(body.get("leaderboard_top_n", 5)), 1)
    except (TypeError, ValueError):
        return JSONResponse(
            {"error": "leaderboard_interval_seconds and leaderboard_top_n must be integers"}, status_code=400
        )

    now = int(time.time())
    conn = connect()
    try:
        current = conn.execute(
            "SELECT webhook_url FROM discord_config WHERE id = 1"
        ).fetchone()
        current_webhook = current["webhook_url"] if current else ""
        if body.get("clear_webhook") is True:
            webhook_url = ""
        else:
            submitted = body.get("webhook_url")
            webhook_url = submitted if isinstance(submitted, str) and submitted else current_webhook

        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO discord_config(id, enabled, webhook_url, username, team_emoji, "
            " announce_month_honors, announce_season_close, announce_weekly_recap, "
            " announce_net_wrapup, guild_id, roles_enabled, "
            " team_channels_enabled, team_category_name, "
            " slash_enabled, app_id, public_key, "
            " leaderboard_enabled, leaderboard_interval_seconds, leaderboard_top_n, updated_at) "
            "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  enabled = excluded.enabled, webhook_url = excluded.webhook_url, "
            "  username = excluded.username, team_emoji = excluded.team_emoji, "
            "  announce_month_honors = excluded.announce_month_honors, "
            "  announce_season_close = excluded.announce_season_close, "
            "  announce_weekly_recap = excluded.announce_weekly_recap, "
            "  announce_net_wrapup = excluded.announce_net_wrapup, "
            "  guild_id = excluded.guild_id, roles_enabled = excluded.roles_enabled, "
            "  team_channels_enabled = excluded.team_channels_enabled, "
            "  team_category_name = excluded.team_category_name, "
            "  slash_enabled = excluded.slash_enabled, app_id = excluded.app_id, "
            "  public_key = excluded.public_key, "
            "  leaderboard_enabled = excluded.leaderboard_enabled, "
            "  leaderboard_interval_seconds = excluded.leaderboard_interval_seconds, "
            "  leaderboard_top_n = excluded.leaderboard_top_n, "
            "  updated_at = excluded.updated_at",
            (
                int(enabled), webhook_url, username, team_emoji,
                int(announce_month_honors), int(announce_season_close),
                int(announce_weekly_recap), int(announce_net_wrapup),
                guild_id, int(roles_enabled),
                int(team_channels_enabled), team_category_name,
                int(slash_enabled), app_id, public_key,
                int(leaderboard_enabled), leaderboard_interval_seconds, leaderboard_top_n, now,
            ),
        )
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_config_save",
            detail=(
                f"enabled={enabled} announce_month_honors={announce_month_honors} "
                f"announce_season_close={announce_season_close} "
                f"announce_weekly_recap={announce_weekly_recap} "
                f"announce_net_wrapup={announce_net_wrapup} "
                f"roles_enabled={roles_enabled} "
                f"team_channels_enabled={team_channels_enabled} "
                f"slash_enabled={slash_enabled} "
                f"leaderboard_enabled={leaderboard_enabled} "
                f"leaderboard_interval_seconds={leaderboard_interval_seconds} "
                f"leaderboard_top_n={leaderboard_top_n}"
            ), now=now,
        )
        conn.execute("COMMIT")
        cfg = discord_notify.load_discord_config(conn)
    finally:
        conn.close()
    log.info("admin: discord config updated (enabled=%s roles_enabled=%s)", enabled, roles_enabled)
    config_out = _scrub_discord_secrets(cfg)
    config_out["bot_token_set"] = bool(settings.discord_bot_token)
    return JSONResponse({"config": config_out})


@router.post("/api/admin/discord/channel")
async def admin_discord_channel_upsert(request: Request):
    """Upsert one discord_channel routing row: kind, webhook_url,
    enabled. `kind` names a discord_outbox kind (or a generic prefix of
    a colon-scoped one -- see app/discord_notify.py's
    _channel_kind_candidates()) and must be a non-empty string; there is
    no fixed list of legal kinds here, since a kind can be a future
    per-instance one this route has no way to enumerate in advance.

    webhook_url follows the EXACT same secret contract as POST
    /api/admin/discord's own webhook_url field (see that route's own
    docstring): an ABSENT or empty-string webhook_url in the body leaves
    a row's already-stored value UNCHANGED rather than wiping it -- GET
    /api/admin/discord never returns a real per-kind webhook either, so
    a form re-submitting a blank field on every unrelated edit (e.g.
    toggling `enabled` alone) must never silently clear it.
    clear_webhook is the explicit way to actually blank a row's webhook.
    A brand-new row (no prior stored value) with no webhook_url given
    and no clear_webhook is created with an empty webhook_url -- nothing
    to "keep" yet, so this is the only case where the result reads as
    "on with a blank webhook", which resolve_discord_webhook() already
    treats as not actually configured and falls back to the default
    (see that function's own docstring).

    enabled defaults to True for a brand-new row (an operator adding a
    route is choosing to route it, not to silence the kind -- silencing
    is exactly what setting enabled=False is for, spelled out
    explicitly) and otherwise takes the body's own value.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    kind = (body.get("kind") or "").strip()
    if not kind:
        return JSONResponse({"error": "kind is required"}, status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        current = conn.execute(
            "SELECT webhook_url, enabled FROM discord_channel WHERE kind = ?", (kind,)
        ).fetchone()
        current_webhook = current["webhook_url"] if current else ""
        if body.get("clear_webhook") is True:
            webhook_url = ""
        else:
            submitted = body.get("webhook_url")
            webhook_url = submitted if isinstance(submitted, str) and submitted else current_webhook

        if "enabled" in body:
            enabled = bool(body.get("enabled"))
        else:
            enabled = bool(current["enabled"]) if current else True

        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO discord_channel(kind, webhook_url, enabled, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(kind) DO UPDATE SET "
            "  webhook_url = excluded.webhook_url, enabled = excluded.enabled, "
            "  updated_at = excluded.updated_at",
            (kind, webhook_url, int(enabled), now),
        )
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_channel_save",
            detail=f"kind={kind} enabled={enabled}", now=now,
        )
        conn.execute("COMMIT")
        channels = discord_notify.load_discord_channels(conn)
    finally:
        conn.close()
    log.info("admin: discord channel route saved (kind=%s enabled=%s)", kind, enabled)
    return JSONResponse({"channel": _scrub_discord_channel(channels[kind])})


@router.post("/api/admin/discord/test")
async def admin_discord_test(request: Request):
    """Enqueue a small test announcement (kind="test") so an operator
    can confirm the webhook actually works without waiting for a real
    month to freeze. key is the current unix timestamp in NANOSECONDS
    (time.time_ns(), not int(time.time())) -- always unique, so it can
    never collide with a real kind="month_honors" key (a different
    `kind` entirely) and, just as importantly, never collides with
    ITSELF: two clicks landing in the same wall-clock second would
    otherwise share one second-resolution key and the second click
    would be silently dropped by discord_outbox's own UNIQUE(kind, key)
    exactly-once index instead of enqueuing a second row. Returns
    immediately; the existing drain loop (app/discord_notify.py's
    run_forever()) posts it on its own schedule, same as any other
    queued announcement.

    Refuses with 400 when announcements are not actually enabled
    (discord_notify.announcements_enabled() false) -- enqueue() itself
    would silently no-op in that case, and a "test" button that reports
    success while queuing nothing would be a lying success flag: it
    would tell an operator the webhook works when nothing was ever
    queued to prove it.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    now = int(time.time())
    conn = connect()
    try:
        cfg = discord_notify.load_discord_config(conn)
        if not discord_notify.announcements_enabled(cfg):
            return JSONResponse(
                {"error": "Discord announcements are not enabled, or no webhook is configured"},
                status_code=400,
            )
        key = str(time.time_ns())
        payload = {
            "username": cfg["username"] or "MeshWars",
            "embeds": [{
                "title": "MeshWars test announcement",
                "description": "If you can see this in Discord, the webhook is working.",
            }],
        }
        conn.execute("BEGIN IMMEDIATE")
        discord_notify.enqueue(conn, kind="test", key=key, payload=payload, now=now)
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_test_announcement",
            detail=f"key={key}", now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: enqueued discord test announcement (key=%s)", key)
    return JSONResponse({"enqueued": True, "key": key})


@router.post("/api/admin/discord/outbox/retry")
async def admin_discord_outbox_retry(request: Request):
    """Reset one failed discord_outbox row for retry: attempts back to
    0 and last_error cleared, so the next drain cycle
    (app/discord_notify.py's _drain_once()) picks it up again exactly
    as if it had never failed. Does not touch kind/key/payload/
    created_at -- created_at is left alone deliberately, so
    discord_outbox_max_age_hours still ages out a row that has been
    sitting broken for a very long time even after a manual retry
    resets its attempt count.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    row_id = body.get("id")
    if not isinstance(row_id, int) or isinstance(row_id, bool):
        return JSONResponse({"error": "id is required"}, status_code=400)

    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE discord_outbox SET attempts = 0, last_error = NULL WHERE id = ?", (row_id,)
        )
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            return JSONResponse({"error": "not found"}, status_code=404)
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_outbox_retry",
            detail=f"id={row_id}", now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: reset discord outbox row %d for retry", row_id)
    return JSONResponse({"retried": True, "id": row_id})


@router.post("/api/admin/discord/roles/ensure")
async def admin_discord_roles_ensure(request: Request):
    """"Create / repair team roles and channels" -- app/discord_bot.py's
    ensure_team_roles(), which makes sure every MeshWars team has
    exactly one Discord role (creating one, or adopting an existing
    same-named role, or recreating one deleted by hand) and records its
    id in discord_team_role, followed -- only when that succeeds -- by
    ensure_team_channels(), which does the same "find, adopt, or create,
    and repair the permissions every run" for each team's private
    channel (see that function's own docstring). Channels are gated on
    roles succeeding first: a channel's own permission overwrite names a
    team's role id, so running it against a guild where roles just
    failed would have nothing to gate on.

    Refuses with 400 when role sync itself isn't actually configured
    (roles_enabled off, or no bot token, or no guild id) -- same "don't
    report success for a button that did nothing" reasoning POST
    /api/admin/discord/test already applies to its own precondition
    check. ensure_team_channels() is NOT held to that same all-or-
    nothing rule: when team channels aren't enabled (or channel creation
    itself fails partway through, e.g. a missing permission), its own
    {"ok": False, "reason": ...} is still returned to the caller under
    `channels` rather than turning the whole request into a 400 -- the
    role work above already genuinely succeeded and must be reported as
    such.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    result = await discord_bot.ensure_team_roles()
    if not result.get("ok"):
        return JSONResponse(
            {"error": result.get("reason") or "role sync is not enabled or not fully configured"},
            status_code=400,
        )
    channels_result = await discord_bot.ensure_team_channels()
    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_roles_ensure",
            detail=(
                f"created={result['created']} recreated={result['recreated']} "
                f"reused={result['reused']} channels={channels_result}"
            ), now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: ensured discord team roles (created=%s recreated=%s reused=%s) channels=%s",
              result["created"], result["recreated"], result["reused"], channels_result)
    return JSONResponse({**result, "channels": channels_result})


@router.post("/api/admin/discord/roles/reconcile")
async def admin_discord_roles_reconcile(request: Request):
    """"Reconcile all now" -- runs app/discord_bot.py's reconcile_all()
    immediately, bypassing maybe_reconcile_roles()'s own 15-minute
    interval gate (an operator clicking this button means now, not
    "whenever the background loop next gets to it") but still updating
    that same gate, so the background loop's own next tick correctly
    waits out a fresh interval from this manual run rather than firing
    again moments later. Refuses with 400 on the same "not actually
    configured" precondition as the ensure-roles route above.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    result = await discord_bot.reconcile_all()
    if not result.get("ok"):
        return JSONResponse(
            {"error": result.get("reason") or "role sync is not enabled or not fully configured"},
            status_code=400,
        )
    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_roles_reconcile",
            detail=f"checked={result['checked']} changed={result['changed']}", now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: discord roles reconcile (checked=%d changed=%d)",
              result["checked"], result["changed"])
    return JSONResponse(result)


@router.post("/api/admin/discord/team-channel")
async def admin_discord_team_channel_set(request: Request):
    """Hand-pick one team's Discord channel -- the admin's own way out
    of app/discord_bot.py's ensure_team_channels() `ambiguous` bucket:
    when more than one channel in the configured category normalizes
    (see that module's _normalize_channel_name()) to the same team name
    -- e.g. an owner's server has both `red-old` and `red🟥` -- that
    function refuses to guess, touches neither channel, and reports the
    team here instead. This route is the deliberate, one-time human
    judgment call that unblocks it.

    `channel_id` (a Discord snowflake string) is validated against a
    FRESH GET of the live guild's own channel list (the same call
    ensure_team_channels() itself makes) -- it must both exist and be a
    text channel (type 0, discord_bot._CHANNEL_TYPE_TEXT); a category, a
    voice channel, or an id that doesn't exist at all is rejected with a
    clear message rather than silently stored as a value the next ensure
    run could never actually use. `channel_id: null` clears the mapping
    instead -- no live check needed, since clearing can never be wrong --
    letting an operator undo a bad pick or fall back to ensure's own
    adopt-or-create logic on the next run.

    Requires team channels to actually be configured (same
    discord_bot._channels_ready() precondition ensure_team_channels()
    itself is gated on -- roles_enabled, a bot token, a guild id, AND
    team_channels_enabled) before attempting the live lookup: there is no
    guild to check a channel id against otherwise. Clearing a mapping
    (channel_id: null) is exempt from this check -- forgetting a stored
    id is always safe, configured or not.

    Writes straight into discord_team_role.channel_id -- the exact same
    column _upsert_team_channel() (app/discord_bot.py) writes -- so nothing
    about the next ensure_team_channels() run needs to know whether a
    given team's channel id came from that function's own adoption logic
    or from an admin's deliberate pick here; a still-valid stored id is
    step one of that function's own adoption order either way (see that
    function's own docstring), and role_id is left completely untouched.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad request"}, status_code=400)

    team = (body.get("team") or "").strip()
    if team not in discord_bot._TEAM_COLORS:
        return JSONResponse({"error": "unknown team"}, status_code=400)
    if "channel_id" not in body:
        return JSONResponse({"error": "channel_id is required (or null to clear)"}, status_code=400)
    channel_id = body.get("channel_id")
    if channel_id is not None:
        if not isinstance(channel_id, str) or not channel_id.strip():
            return JSONResponse({"error": "channel_id must be a string, or null to clear"}, status_code=400)
        channel_id = channel_id.strip()

    now = int(time.time())
    conn = connect()
    try:
        if channel_id is not None:
            cfg = discord_notify.load_discord_config(conn)
            if not discord_bot._channels_ready(cfg):
                return JSONResponse(
                    {"error": "team channels are not enabled or not fully configured"}, status_code=400,
                )
            guild_id = cfg["guild_id"]
            try:
                channels = await discord_bot._list_guild_channels(guild_id)
            except discord_bot.DiscordAPIError as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            match = next((c for c in channels if c.get("id") == channel_id), None)
            if match is None:
                return JSONResponse({"error": "no channel with that id in this guild"}, status_code=400)
            if match.get("type") != discord_bot._CHANNEL_TYPE_TEXT:
                return JSONResponse({"error": "that channel is not a text channel"}, status_code=400)

        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO discord_team_role(team, role_id, channel_id, updated_at) VALUES (?, '', ?, ?) "
            "ON CONFLICT(team) DO UPDATE SET channel_id = excluded.channel_id, updated_at = excluded.updated_at",
            (team, channel_id, now),
        )
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_team_channel_set",
            detail=f"team={team} channel_id={channel_id}", now=now,
        )
        conn.execute("COMMIT")
        row = conn.execute(
            "SELECT team, role_id, channel_id, updated_at FROM discord_team_role WHERE team = ?", (team,)
        ).fetchone()
    finally:
        conn.close()
    log.info("admin: discord team-channel set (team=%s channel_id=%s)", team, channel_id)
    return JSONResponse({"team_role": dict(row)})


@router.post("/api/admin/discord/slash/register")
async def admin_discord_slash_register(request: Request):
    """"Register slash commands" -- app/discord_bot.py's
    register_commands(), a bulk PUT of app/discord_interactions.py's
    entire COMMANDS registry to this guild's command list. Admin-
    triggered only, same as the team-roles ensure button above --
    slash commands are never registered automatically on startup.

    Refuses with 400 when this isn't fully configured yet (no bot
    token, no app id, or no guild id) -- same "don't report success for
    a button that did nothing" precondition check every other Discord
    admin action in this file already applies.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    result = await discord_bot.register_commands()
    if not result.get("ok"):
        return JSONResponse(
            {"error": result.get("reason") or "slash commands are not fully configured"}, status_code=400,
        )
    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_slash_register",
            detail=f"commands={result['commands']}", now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: registered discord slash commands: %s", result["commands"])
    return JSONResponse(result)


@router.post("/api/admin/discord/leaderboard/run")
async def admin_discord_leaderboard_run(request: Request):
    """"Post / repair now" -- app/discord_leaderboard.py's
    run_leaderboard_pass(force=True): runs one leaderboard pass
    immediately, bypassing maybe_run_leaderboard()'s own interval gate
    (the periodic one run_forever() calls on its own schedule), and
    always re-asserts the pin even when the content itself hasn't
    changed since the last pass -- an operator may have unpinned the
    message by hand, and this button is the explicit way to fix that
    without waiting for the standings to actually move.

    Never refuses with 400 the way POST /api/admin/discord/slash/register
    does for its own precondition -- "leaderboard disabled" or "no
    webhook routed" are ordinary, expected outcomes of clicking this
    before turning the feature on at all, not malformed input, so they
    come back as an ordinary {"ok": false, "reason": ...} for the admin
    panel to show inline rather than an error banner.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    result = await discord_leaderboard.run_leaderboard_pass(force=True)
    now = int(time.time())
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="discord_leaderboard_run",
            detail=f"ok={result.get('ok')} reason={result.get('reason')}", now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: ran discord leaderboard pass (ok=%s reason=%s)", result.get("ok"), result.get("reason"))
    return JSONResponse(result)


@router.post("/api/admin/month/freeze")
async def admin_month_freeze(request: Request):
    """Freeze or re-freeze one month's result.

    Months close on their own from ordinary traffic. This is for the two
    cases that do not: a month that closed while history was wrong and
    needs recomputing, and a month nothing has closed yet because the
    service was down across the boundary.

    Refuses the month in progress. A result that can still change is not
    a result.
    """
    guard = await _role_guard(request)
    if isinstance(guard, JSONResponse):
        return guard
    session = guard
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad request"}, status_code=400)
    month = (body.get("month") or "").strip()
    protocol = (body.get("protocol") or MC_PROTOCOL).strip()
    if len(month) != 7 or month[4] != "-":
        return JSONResponse({"error": "month must look like 2026-08"}, status_code=400)

    now = int(time.time())
    if month >= results.month_key(now):
        return JSONResponse({"error": "that month has not finished yet"}, status_code=400)

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        results.freeze_month(conn, protocol, month, now)
        _log_admin_action(
            conn, actor_account_id=session.account_id, action="month_freeze",
            detail=f"month={month} protocol={protocol}", now=now,
        )
        conn.execute("COMMIT")
    finally:
        conn.close()
    log.info("admin: froze %s for %s by hand", month, protocol)
    return JSONResponse({"month": month, "protocol": protocol, "frozen_at": now})
