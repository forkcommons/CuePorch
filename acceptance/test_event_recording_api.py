"""Acceptance test for the service-token library-recording route."""

import json
import secrets
import sqlite3
import sys
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from institution import create_app


def _call(client, origin, method, path, **kwargs):
    kwargs.setdefault("base_url", origin)
    return client.open(path, method=method, **kwargs)


def _create_credential(client, origin, operator, scopes):
    response = _call(
        client, origin, "POST", "/api/operator/live-api/credentials",
        json={"name": "focused-test", "scopes": scopes, "expires_in_days": 1},
        headers={"Authorization": "Bearer " + operator},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _create_event(client, origin, token, slug, *, recurring=False, save_replay=True):
    start = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=30)
    end = start + timedelta(minutes=10)
    response = _call(
        client, origin, "POST", "/api/v1/live-events",
        json=dict(
            title=slug,
            slug=slug,
            type="webinar",
            visibility="public",
            latency="standard",
            save_replay=save_replay,
            schedule=dict(
                timezone="UTC",
                start=start.strftime("%Y-%m-%dT%H:%M"),
                end=end.strftime("%Y-%m-%dT%H:%M"),
                repeat="days" if recurring else "none",
                count=2 if recurring else None,
            ),
        ),
        headers={"Authorization": "Bearer " + token},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def test_service_token_library_recording_route(monkeypatch, tmp_path):
    origin = "https://events.test"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    operator = secrets.token_urlsafe(32)
    root = tmp_path / "site"
    root.mkdir()
    (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        monkeypatch.setattr(f"institution.{worker}.start", lambda *a, **k: None)
    database = root / "institution.sqlite"
    app = create_app(root, database, operator, "station")
    with ExitStack() as stack:
        for handler in ("stop_editor", "stop_file_links", "stop_ai_drafts", "stop_event_capture"):
            stop = app.extensions.get(handler)
            if stop:
                stack.callback(stop)
        _run(app, origin, operator, database)


def _run(app, origin, operator, database):
    client = app.test_client()

    scheduler = _create_credential(client, origin, operator, ["read", "schedule"])
    reader = _create_credential(client, origin, operator, ["read"])
    producer = _create_credential(client, origin, operator, ["read", "produce"])
    read_headers = {"Authorization": "Bearer " + reader["token"]}
    produce_headers = {"Authorization": "Bearer " + producer["token"]}

    event_a = _create_event(client, origin, scheduler["token"],
                            "recording-a-" + secrets.token_hex(3), recurring=True)
    uid_a = event_a["id"]
    occ_a1 = event_a["occurrences"][0]["id"]
    occ_a2 = event_a["occurrences"][1]["id"]
    assert occ_a1 != occ_a2

    event_b = _create_event(client, origin, scheduler["token"],
                            "recording-b-" + secrets.token_hex(3))
    uid_b = event_b["id"]
    occ_b1 = event_b["occurrences"][0]["id"]

    route_a1 = f"/api/v1/live-events/{uid_a}/{occ_a1}/library-recording"
    route_a2 = f"/api/v1/live-events/{uid_a}/{occ_a2}/library-recording"
    route_b1 = f"/api/v1/live-events/{uid_b}/{occ_b1}/library-recording"

    # GET and HEAD report unavailable before the occurrence has recorded material.
    response = _call(client, origin, "GET", route_a1, headers=read_headers)
    assert response.status_code == 200
    body = response.get_json()
    assert body["state"] == "unavailable"
    assert body["work"] is None
    assert body["error"] is None

    response = _call(client, origin, "HEAD", route_a1, headers=read_headers)
    assert response.status_code == 200

    # POST with a read-only token is denied by the scope guard before the view runs.
    response = _call(client, origin, "POST", route_a1, headers=read_headers)
    assert response.status_code == 403
    assert "produce" in response.get_json()["error"]["message"]
    with closing(sqlite3.connect(str(database))) as con:
        row = con.execute(
            "SELECT 1 FROM live_library_recording WHERE event=? AND opens=?",
            (uid_a, occ_a1)).fetchone()
    assert row is None

    # POST under the produce scope before material is recorded returns 409.
    response = _call(client, origin, "POST", route_a1, headers=produce_headers)
    assert response.status_code == 409

    # Seed ready state per occurrence and per event with realistic fixtures.
    with closing(sqlite3.connect(str(database))) as con:
        con.execute(
            "INSERT INTO live_library_recording(event, opens, state, work, error, next_attempt)"
            " VALUES(?, ?, 'ready', ?, NULL, 0)",
            (uid_a, occ_a1, "work-a1"))
        con.execute(
            "INSERT INTO live_library_recording(event, opens, state, work, error, next_attempt)"
            " VALUES(?, ?, 'ready', ?, NULL, 0)",
            (uid_b, occ_b1, "work-b1"))
        con.commit()

    # Ready state is returned per occurrence of the same event.
    response = _call(client, origin, "GET", route_a1, headers=read_headers)
    assert response.status_code == 200
    body = response.get_json()
    assert body["state"] == "ready"
    assert body["work"] == "work-a1"
    assert body["error"] is None

    response = _call(client, origin, "GET", route_a2, headers=read_headers)
    assert response.status_code == 200
    assert response.get_json()["state"] != "ready"

    # Cross-event separation: the second event keeps its own recorded work.
    response = _call(client, origin, "GET", route_b1, headers=read_headers)
    assert response.status_code == 200
    body = response.get_json()
    assert body["state"] == "ready"
    assert body["work"] == "work-b1"

    # Revoking a credential shuts off future reads.
    response = _call(client, origin, "DELETE",
                     f"/api/operator/live-api/credentials/{reader['id']}",
                     headers={"Authorization": "Bearer " + operator})
    assert response.status_code == 204

    response = _call(client, origin, "GET", route_a1, headers=read_headers)
    assert response.status_code == 401

    # Produce scope can queue retention for an eligible occurrence, and repeated POSTs coalesce.
    with closing(sqlite3.connect(str(database))) as con:
        con.execute(
            "INSERT INTO live_occurrence VALUES(?, ?, ?, ?, ?)",
            (uid_a, occ_a2, "https://media.example.invalid", "synthetic-hosted-recording", "ready"))
        con.commit()

    response = _call(client, origin, "POST", route_a2, headers=produce_headers)
    assert response.status_code == 200
    body = response.get_json()
    assert body["state"] == "waiting"
    assert body["work"] is None
    assert body["error"] is None

    response = _call(client, origin, "POST", route_a2, headers=produce_headers)
    assert response.status_code == 200
    body = response.get_json()
    assert body["state"] == "waiting"
    assert body["work"] is None
    assert body["error"] is None

    with closing(sqlite3.connect(str(database))) as con:
        row = con.execute(
            "SELECT COUNT(*) FROM live_library_recording WHERE event=? AND opens=? AND state='waiting'",
            (uid_a, occ_a2)).fetchone()
    assert row[0] == 1
