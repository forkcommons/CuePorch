"""Exercise the dedicated aggregate attendance scope without attendee records."""

import json
import secrets
import sqlite3
import sys
import time
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from institution import create_app
import unified_presets

EVENT_REGISTRANT = "INSERT INTO live_event_registrant VALUES(?,?,?,?,?,?,?,?)"


def _call(client, origin, method, path, **kwargs):
    kwargs.setdefault("base_url", origin)
    return client.open(path, method=method, **kwargs)


def _credential(client, origin, operator, scopes):
    response = _call(
        client, origin, "POST", "/api/operator/live-api/credentials",
        json={"name": "attendance-" + secrets.token_hex(2), "scopes": scopes, "expires_in_days": 1},
        headers={"Authorization": "Bearer " + operator},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _event(client, origin, token, slug):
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
            save_replay=True,
            schedule=dict(
                timezone="UTC",
                start=start.strftime("%Y-%m-%dT%H:%M"),
                end=end.strftime("%Y-%m-%dT%H:%M"),
                repeat="days",
                count=2,
            ),
        ),
        headers={"Authorization": "Bearer " + token},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()


def _workspace(tmp_path, monkeypatch, origin, name):
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        monkeypatch.setattr(f"institution.{worker}.start", lambda *a, **k: None)
    root = tmp_path / name
    root.mkdir()
    (root / "manifest.json").write_text(json.dumps(dict(institution=name, schema=1, works=[])))
    operator = secrets.token_urlsafe(32)
    app = create_app(root, root / "institution.sqlite", operator, name)
    return app, app.test_client(), operator, root / "institution.sqlite"


def test_attendance_scope_returns_aggregate_counts_only(monkeypatch, tmp_path):
    origin = "https://events.test"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    app, client, operator, database = _workspace(tmp_path, monkeypatch, origin, "attendance")
    owner = {"Authorization": "Bearer " + operator}

    with ExitStack() as stack:
        for label, stop in app.extensions.items():
            if label.startswith("stop_") and callable(stop):
                stack.callback(stop)

        scheduler = _credential(client, origin, operator, ["read", "schedule"])
        attendance = _credential(client, origin, operator, ["attendance"])
        reader = _credential(client, origin, operator, ["read"])
        registrar = _credential(client, origin, operator, ["registrations"])
        share_only = _credential(client, origin, operator, ["analytics_share"])
        mixed = _call(
            client, origin, "POST", "/api/operator/live-api/credentials",
            json={"name": "mixed", "scopes": ["read", "attendance"], "expires_in_days": 1},
            headers=owner,
        )
        assert mixed.status_code == 422, mixed.get_data(as_text=True)
        assert "dedicated" in mixed.get_data(as_text=True)

        event = _event(client, origin, scheduler["token"], "attendance-" + secrets.token_hex(3))
        uid, opens, other = event["id"], event["occurrences"][0]["id"], event["occurrences"][1]["id"]
        path = f"/api/v1/live-events/{uid}/{opens}/attendance"
        auth = {"Authorization": "Bearer " + attendance["token"]}

        now = int(time.time())
        with closing(sqlite3.connect(database)) as con, con:
            con.executemany(
                EVENT_REGISTRANT,
                [
                    ("registrant-measured", uid, opens, "measured@example.test", "measured@example.test",
                     now, "api", "{}"),
                    ("registrant-unmeasured", uid, opens, "quiet@example.test", "quiet@example.test",
                     now, "api", '{"first_name":"Quiet"}'),
                ],
            )
            con.execute("INSERT INTO live_attendee_sharing(id,registrant,revoked) VALUES(?,?,0)",
                        ("sharing-measured", "registrant-measured"))
            con.execute("INSERT INTO live_attendee_session(session,sharing) VALUES(?,?)",
                        ("session-measured", "sharing-measured"))
            con.execute(
                "INSERT INTO live_playback VALUES(?,?,?,'live',1,1,0,600000,?)",
                ("session-measured", uid, opens, time.time()),
            )

        measured = _call(client, origin, "GET", path, headers=auth)
        assert measured.status_code == 200, measured.get_data(as_text=True)
        assert "no-store" in measured.headers["Cache-Control"]
        assert measured.get_json() == {
            "event": uid,
            "occurrence": opens,
            "attendance": {
                "registered": 2,
                "measured_live": 1,
                "unmeasured_live": 1,
                "confirmed_live": 1,
                "live_attendance_fraction": 0.5,
                "measured_live_attendance_fraction": 1.0,
            },
        }
        text = measured.get_data(as_text=True)
        for private in ("measured@example.test", "quiet@example.test", "registrant-measured", "Quiet"):
            assert private not in text

        unmeasured = _call(
            client, origin, "GET", f"/api/v1/live-events/{uid}/{other}/attendance", headers=auth)
        assert unmeasured.status_code == 200, unmeasured.get_data(as_text=True)
        assert unmeasured.get_json()["attendance"] == {
            "registered": 0,
            "measured_live": 0,
            "unmeasured_live": 0,
            "confirmed_live": 0,
            "live_attendance_fraction": None,
            "measured_live_attendance_fraction": None,
        }

        for token in (reader["token"], registrar["token"], share_only["token"]):
            denied = _call(client, origin, "GET", path,
                           headers={"Authorization": "Bearer " + token})
            assert denied.status_code == 403, (token, denied.get_data(as_text=True))
            assert "attendance" in denied.get_json()["error"]["message"]

        # PII stays behind the registrations scope that cannot read the aggregate view.
        roster = _call(client, origin, "GET", f"/api/v1/live-events/{uid}/{opens}/registrants",
                       headers={"Authorization": "Bearer " + registrar["token"]})
        assert roster.status_code == 200, roster.get_data(as_text=True)
        assert {entry["email"] for entry in roster.get_json()["attendees"]} == {
            "measured@example.test", "quiet@example.test"}
        listing = _call(client, origin, "GET", f"/api/v1/live-events/{uid}/{opens}/registrants",
                        headers=auth)
        assert listing.status_code == 403

        revoked = _credential(client, origin, operator, ["attendance"])
        assert _call(client, origin, "DELETE",
                     "/api/operator/live-api/credentials/" + revoked["id"],
                     headers=owner).status_code == 204
        assert _call(client, origin, "GET", path,
                     headers={"Authorization": "Bearer " + revoked["token"]}).status_code == 401

        expired = _credential(client, origin, operator, ["attendance"])
        with closing(sqlite3.connect(database)) as con, con:
            con.execute("UPDATE live_api_credential SET expires=? WHERE id=?",
                        (int(time.time()) - 60, expired["id"]))
        rejected = _call(client, origin, "GET", path,
                         headers={"Authorization": "Bearer " + expired["token"]})
        assert rejected.status_code == 401
        assert rejected.headers["WWW-Authenticate"].startswith("Bearer ")

        assert _call(client, origin, "GET", f"/api/v1/live-events/{uid}/{opens + 1}/attendance",
                     headers=auth).status_code == 404
        assert _call(client, origin, "GET", f"/api/v1/live-events/missing-event/{opens}/attendance",
                     headers=auth).status_code == 404

        foreign_app, foreign_client, foreign_operator, _ = _workspace(
            tmp_path, monkeypatch, origin, "foreign")
        for label, stop in foreign_app.extensions.items():
            if label.startswith("stop_") and callable(stop):
                stack.callback(stop)
        foreign_scheduler = _credential(foreign_client, origin, foreign_operator, ["read", "schedule"])
        elsewhere = _event(foreign_client, origin, foreign_scheduler["token"],
                           "elsewhere-" + secrets.token_hex(3))
        foreign_attendance = _credential(foreign_client, origin, foreign_operator, ["attendance"])
        foreign = _call(client, origin, "GET", path,
                        headers={"Authorization": "Bearer " + foreign_attendance["token"]})
        assert foreign.status_code == 401, foreign.get_data(as_text=True)
        assert _call(
            client, origin, "GET",
            f"/api/v1/live-events/{elsewhere['id']}/{elsewhere['occurrences'][0]['id']}/attendance",
            headers=auth,
        ).status_code == 404

        # The operator route keeps working without a scoped credential, as the CSV export does.
        owned = _call(client, origin, "GET", path.replace("/api/v1", "/api"), headers=owner)
        assert owned.status_code == 200, (owned.status_code, owned.get_data(as_text=True))
        assert owned.get_json()["attendance"]["registered"] == 2, owned.get_data(as_text=True)


def test_event_api_registration_scope_cannot_save_workspace_presets(monkeypatch, tmp_path):
    origin = "https://events.test"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    app, client, operator, database = _workspace(tmp_path, monkeypatch, origin, "event-preset-boundary")
    with ExitStack() as stack:
        for label, stop in app.extensions.items():
            if label.startswith("stop_") and callable(stop):
                stack.callback(stop)
        scheduler = _credential(client, origin, operator, ["read", "schedule"])
        registrar = _credential(client, origin, operator, ["registrations"])
        event = _event(client, origin, scheduler["token"], "preset-boundary-" + secrets.token_hex(3))
        path = f"/api/v1/live-events/{event['id']}/registration"
        headers = {"Authorization": "Bearer " + registrar["token"]}

        current = _call(client, origin, "GET", path, headers=headers)
        assert current.status_code == 200, current.get_data(as_text=True)
        payload = current.get_json()
        payload["settings"].update(enabled=True, heading="Scoped API form")
        allowed = _call(client, origin, "PUT", path, headers=headers, json=payload)
        assert allowed.status_code == 200, allowed.get_data(as_text=True)
        updated = _call(client, origin, "GET", path, headers=headers)
        assert updated.status_code == 200, updated.get_data(as_text=True)
        updated = updated.get_json()
        assert updated["settings"]["enabled"] is True
        assert updated["settings"]["heading"] == "Scoped API form"

        denied = _call(
            client, origin, "PUT", path, headers=headers,
            json={
                "revision": updated["revision"],
                "settings": updated["settings"] | {"heading": "Blocked preset save"},
                "preset_name": "Event API preset",
            },
        )
        assert denied.status_code == 403, denied.get_data(as_text=True)
        unchanged = _call(client, origin, "GET", path, headers=headers)
        assert unchanged.status_code == 200, unchanged.get_data(as_text=True)
        assert unchanged.get_json()["settings"]["heading"] == "Scoped API form"

        with closing(sqlite3.connect(database)) as con, con:
            assert con.execute(
                "SELECT count(*) FROM viewer_form_preset WHERE name=?", ("Event API preset",)
            ).fetchone()[0] == 0
            assert con.execute(
                "SELECT count(*) FROM workspace_preset WHERE kind='registration' AND name=?",
                ("Event API preset",),
            ).fetchone()[0] == 0
            assert unified_presets._workspace_owner(con, "event-api:test") is False
