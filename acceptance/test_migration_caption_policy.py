import csv
import io
import json
import sqlite3
import threading
import time
import urllib.request
import secrets
from copy import deepcopy
from contextlib import ExitStack
from pathlib import Path

import institution
import caption_adapter
import team_ai_policy
from institution import create_app
from demo_source import build_server


def test_caption_migration_and_submission_behavior(tmp_path, monkeypatch):
    monkeypatch.delenv("CUEPORCH_PEERTUBE_ORIGIN", raising=False)
    fixture = tmp_path / "fixture"
    srv = build_server(fixture)
    with ExitStack() as stack:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        stack.callback(srv.server_close)
        stack.callback(srv.shutdown)
        loopback = f"http://127.0.0.1:{srv.server_address[1]}"

        root = tmp_path / "collection"
        (root / "objects").mkdir(parents=True)
        (root / "manifest.json").write_text(
            json.dumps({"schema": 1, "institution": "station", "works": []}),
            encoding="utf8",
        )
        db = tmp_path / "workspace.sqlite"
        token = secrets.token_urlsafe(32)
        monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: (lambda: None))

        calls = []
        synthetic_vtt = b"WEBVTT\n\n00:00.000 --> 00:01.000\nGenerated\n"
        def fake_transcribe(collection, media):
            calls.append((collection, media))
            return synthetic_vtt, b'{"language":"en","engine":"fixture-asr"}'
        monkeypatch.setattr(caption_adapter, "transcribe_caption", fake_transcribe)

        app = create_app(root, db, token, "station", loopback)
        for key, fn in list(app.extensions.items()):
            if key.startswith("stop_") and callable(fn):
                stack.callback(fn)

        def set_policy(enabled):
            policy = deepcopy(team_ai_policy.DEFAULTS)
            policy["features"]["caption"]["enabled"] = enabled
            con = sqlite3.connect(db)
            con.execute(
                "INSERT OR REPLACE INTO team_ai_policy VALUES (1,'fixture',?)",
                (json.dumps(policy),),
            )
            con.commit()
            con.close()

        set_policy(False)
        client = app.test_client()
        auth = {"Authorization": f"Bearer {token}"}

        def wait(expected):
            deadline = time.time() + 20
            while time.time() < deadline:
                st = client.get("/api/migration", headers=auth).get_json()
                if st["state"] == "failed":
                    raise AssertionError(st)
                if st["state"] == expected:
                    return st
                time.sleep(0.05)
            raise AssertionError(f"timeout waiting for {expected}: {st}")

        r = client.post("/api/migration", json={"dry_run": True}, headers=auth)
        assert r.status_code == 202, r.data
        wait("inventoried")
        gate = "/api/policy/migration"
        assert client.put(gate, json={"required": True}, headers=auth).status_code == 200
        r = client.post("/api/migration", json={"dry_run": False}, headers=auth)
        assert r.status_code == 202, r.data
        uid = r.json["action"]
        wait("waiting")
        assert client.get("/api/actions/" + uid, headers=auth).json["status"] == "waiting"
        assert not json.loads((root / "manifest.json").read_text())["works"]
        assert client.put(gate, json={"required": False}, headers=auth).status_code == 200
        wait("transferred")

        manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
        by_id = {w["source_id"].rsplit("/", 1)[-1]: w for w in manifest["works"] if "source_id" in w}
        source_caption = urllib.request.urlopen(
            loopback + "/media/captions.vtt"
        ).read()
        w71, w72 = by_id["71"], by_id["72"]
        c71 = next(f for f in w71["files"] if f["role"] == "caption")
        assert (root / "objects" / c71["sha256"]).read_bytes() == source_caption
        assert not any(f["role"] == "caption" for f in w72["files"])
        assert calls == []

        r = client.get("/api/migration/reconciliation.csv", headers=auth)
        assert r.status_code == 200, r.data
        before_csv = r.data
        (tmp_path / "reconciliation-before-policy-change.csv").write_bytes(before_csv)
        rows = list(csv.DictReader(io.StringIO(before_csv.decode("utf8"))))
        rows_by_source = {row["source_id"].rsplit("/", 1)[-1]: row for row in rows}
        assert rows_by_source["71"]["caption_tracks"] == "1"
        assert rows_by_source["71"]["generated_caption_tracks"] == "0"
        assert rows_by_source["71"]["caption_status"] == "captions retained"
        assert rows_by_source["72"]["caption_tracks"] == "0"
        assert rows_by_source["72"]["generated_caption_tracks"] == "0"
        assert rows_by_source["72"]["caption_status"] == w72.get("caption_status")
        set_policy(True)
        r = client.get("/api/migration/reconciliation.csv", headers=auth)
        assert r.status_code == 200, r.data
        assert r.data == before_csv
        set_policy(False)

        creator_key = "creator-secret"
        monkeypatch.setenv("CUEPORCH_CREATOR_KEY", creator_key)
        meeting_bytes = (fixture / "meeting.mp4").read_bytes()
        creator_headers = {
            "Authorization": f"Bearer {creator_key}",
        }

        def submit(title, caption_bytes=None):
            data = {
                "title": title,
                "terms": "public",
                "master": (io.BytesIO(meeting_bytes), "meeting.mp4"),
            }
            if caption_bytes is not None:
                data["caption"] = (io.BytesIO(caption_bytes), "captions.vtt")
            r = client.post("/api/submissions", data=data, headers=creator_headers)
            assert r.status_code in (200, 201, 202), r.data
            m = json.loads((root / "manifest.json").read_text(encoding="utf8"))
            return next(w for w in m["works"] if w.get("title") == title)

        def caption_file(work):
            return next((f for f in work["files"] if f.get("role") == "caption"), None)

        calls.clear()
        assert caption_file(submit("Disabled missing")) is None
        assert calls == []

        local_vtt = b"WEBVTT\n\n00:00.000 --> 00:01.000\nLocal\n"
        work = submit("Local preserved", local_vtt)
        f = caption_file(work)
        assert f is not None
        assert (root / "objects" / f["sha256"]).read_bytes() == local_vtt
        assert calls == []

        set_policy(True)
        calls.clear()
        work = submit("Generated enabled")
        f = caption_file(work)
        assert f is not None
        assert (root / "objects" / f["sha256"]).read_bytes() == synthetic_vtt
        assert len(calls) == 1
        usage = app.test_client().get("/api/team/ai", headers={"Authorization": "Bearer " + token})
        assert usage.status_code == 200
        assert usage.json["usage"]["backends"] == [dict(backend="TextFlowKit", model="fixture-asr", completed=1)]
