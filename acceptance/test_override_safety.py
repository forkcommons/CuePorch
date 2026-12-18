"""Approval and workspace-policy overrides preserve designated public records."""

from contextlib import ExitStack, closing
import json
import secrets
import sqlite3

from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media


ORIGIN = "https://station.example.test"
PUBLIC = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}


def _upload(client, auth, clip, label):
    with clip.open("rb") as stream:
        response = client.post(
            "/api/library/uploads", headers=auth, base_url=ORIGIN,
            data={
                "file": (stream, clip.name), "upload_id": secrets.token_hex(16),
                "privacy": json.dumps(PUBLIC),
            },
        )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.get_json()["id"]


def _route_rows(database, uid):
    with closing(sqlite3.connect(database)) as con:
        return con.execute(
            "SELECT destination,public_record FROM route WHERE kind='work' AND slug=?",
            (uid,),
        ).fetchall()


def test_approval_and_policy_overrides_keep_designated_public_record(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", ORIGIN)
    monkeypatch.delenv("CUEPORCH_PEERTUBE_ORIGIN", raising=False)
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(schema=1, institution="Station", works=[])), encoding="utf-8"
    )
    clip = tmp_path / "Station.mp4"
    converted = run_media([
        *LOCAL_FFMPEG, "-v", "error", "-f", "lavfi",
        "-i", "color=s=160x90:r=4:d=1", "-c:v", "libx264", "-threads", "1", str(clip),
    ], timeout=20)
    assert converted.returncode == 0, converted.stderr
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    database = tmp_path / "station.sqlite"
    app = create_app(root, database, operator, "Station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()

        def request(method, path, expected=200, **kwargs):
            response = client.open(
                path, method=method, base_url=ORIGIN, headers=kwargs.pop("headers", auth),
                **kwargs,
            )
            assert response.status_code == expected, response.get_data(as_text=True)
            return response

        record = _upload(client, auth, clip, "public record")
        other = _upload(client, auth, clip, "approval target")

        # Designate the first public video as an institutional public record.
        created = request("PUT", f"/api/routes/work/{record}", json={
            "revision": "protected-record",
            "destination": "https://media.example.test/videos/embed/protected-record",
            "public_authorized": True, "public_record": True,
        }).get_json()
        assert created["status"] == "eligible", created
        assert _route_rows(database, record) == [
            ("https://media.example.test/videos/embed/protected-record", 1)
        ]
        assert request("GET", f"/watch/work/{record}").status_code == 200
        info = request("GET", f"/api/library/work/{record}").get_json()
        assert info["editable_privacy"] is False and info["watch"]

        denied_privacy = request(
            "PUT", f"/api/library/work/{record}/privacy", expected=409,
            json={"visibility": "private", "embed": "disabled", "domains": [], "download": False},
        )
        assert "designated the video as a public record" in denied_privacy.get_data(as_text=True)
        denied_trash = request(
            "POST", "/api/library/recently-deleted", expected=409,
            json={"kind": "work", "items": [record]},
        )
        assert "designated public record must remain available" in denied_trash.get_data(as_text=True)

        # Workspace sharing policy override: removing Public resets ordinary public
        # videos to private but must leave the designated public record untouched.
        policy = request("GET", "/api/team/sharing-policy").get_json()
        restricted = {
            role: value | {
                "modes": [mode for mode in value["modes"] if mode != "public"]
            }
            for role, value in policy["rules"].items()
        }
        saved = request(
            "PUT", "/api/team/sharing-policy",
            json={"revision": policy["revision"], "rules": restricted},
        ).get_json()
        assert saved["withdrawn"] == 1, saved
        assert request("GET", f"/api/library/work/{other}/privacy").get_json()["visibility"] == "private"
        assert request("GET", f"/watch/work/{other}", expected=404).status_code == 404
        assert request("GET", f"/watch/work/{record}").status_code == 200
        assert _route_rows(database, record) == [
            ("https://media.example.test/videos/embed/protected-record", 1)
        ]

        # Operator can restore the target's public visibility before testing
        # the optional publication approval override.
        request("PUT", f"/api/library/work/{other}/privacy", json=PUBLIC)
        request("PUT", "/api/policy/publication", json={"required": True})
        held = request("PUT", f"/api/routes/work/{other}", json={
            "revision": "approval-target",
            "destination": "https://media.example.test/videos/embed/approval-target",
            "public_authorized": True,
        }).get_json()
        assert held["status"] == "waiting", held
        assert _route_rows(database, other) == []
        assert request("GET", f"/watch/work/{record}").status_code == 200

        # Returning to the automatic default releases the waiting route without
        # disturbing the designated public record.
        request("PUT", "/api/policy/publication", json={"required": False})
        assert _route_rows(database, other) == [
            ("https://media.example.test/videos/embed/approval-target", 0)
        ]
        assert _route_rows(database, record) == [
            ("https://media.example.test/videos/embed/protected-record", 1)
        ]
        assert request("GET", f"/watch/work/{record}").status_code == 200
        request("PUT", "/api/policy/publication", json={"required": True})
        assert _route_rows(database, record) == [
            ("https://media.example.test/videos/embed/protected-record", 1)
        ]
        assert request("GET", f"/watch/work/{record}").status_code == 200
        assert request(
            "PUT", f"/api/library/work/{record}/privacy", expected=409,
            json={"visibility": "private", "embed": "disabled", "domains": [], "download": False},
        ).status_code == 409
        assert request(
            "POST", "/api/library/recently-deleted", expected=409,
            json={"kind": "work", "items": [record]},
        ).status_code == 409
        assert request("GET", f"/api/library/work/{record}").get_json()["editable_privacy"] is False
