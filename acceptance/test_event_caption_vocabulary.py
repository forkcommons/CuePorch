"""Exercise operator vocabulary reuse and the two caption publication paths."""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import secrets

import pytest
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

from browser import chromium
import event_captions
import event_replay_captions
from installed_events import check_event_setup
from institution import create_app
from test_drive_import import QuietHandler, service_worker


@pytest.fixture
def station(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}')
    token = secrets.token_urlsafe(32)
    jobs = {}

    def capture(name, cls):
        original = cls.__init__

        def init(self, *args):
            original(self, *args)
            jobs[name] = self

        monkeypatch.setattr(cls, "scan", lambda self: None)
        monkeypatch.setattr(cls, "__init__", init)

    capture("live", event_captions.LiveCaptionJobs)
    capture("replay", event_replay_captions.ReplayCaptionJobs)
    app = create_app(root, tmp_path / "workspace.sqlite", token, "station")
    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        yield app, token, jobs


def test_caption_vocabulary_reuse_in_browser(station):
    app, token, _ = station
    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
    with service_worker(server), sync_playwright() as playwright, chromium(playwright) as browser:
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")
        evidence = check_event_setup(page, f"http://127.0.0.1:{server.server_port}",
                                     {"Authorization": "Bearer " + token})
        assert evidence["caption_vocabulary_reused_and_isolated"]


def test_event_caption_vocabulary_live_and_replay(station, monkeypatch, tmp_path, record_property):
    app, token, jobs = station
    client = app.test_client()
    auth = {"Authorization": "Bearer " + token}
    now = datetime.now(timezone.utc)
    event = dict(title="Vocabulary rehearsal", visibility="public", type="live", latency="standard", save_replay=True,
                 schedule=dict(timezone="UTC", repeat="none",
                               start=(now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                               end=(now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")))
    settings = dict(enabled=True, language="en")
    vocabulary = [{"source": "Gold order", "preferred": "Call to Order"},
                  {"source": "Gold Torder", "preferred": "Call to Order"}]
    policy_headers = auth | {"X-CuePorch-Team": "1"}
    policy = client.get("/api/team/ai", headers=policy_headers).json
    policy["settings"]["dictionary"] = [
        {"language": "en", "source": "Gold order", "preferred": "Workspace Rule"},
        {"language": "en", "source": "Gold Torder", "preferred": "Workspace Rule"},
    ]
    assert client.put("/api/team/ai", headers=policy_headers, json=policy).status_code == 200

    def create(slug, options):
        saved = client.post("/api/live-events", headers=auth, json=event | {"slug": slug})
        assert saved.status_code == 201, saved.get_data(as_text=True)
        uid = saved.json["id"]
        opens = saved.json["occurrences"][0]["id"]
        operator_path = f"/api/live-events/{uid}/{opens}/captions"
        assert client.put(operator_path, headers=auth, json=settings | options).status_code == 200
        assert client.get(operator_path).status_code == 403
        return uid, opens, operator_path, f"/events/{slug}/{opens}"

    scoped = create("scoped", {"vocabulary": vocabulary})
    unrelated = create("unrelated", {})
    invalid = {"vocabulary": [vocabulary[0], {"source": "gold ORDER", "preferred": "Duplicate"}]}
    assert client.put(scoped[2], headers=auth, json=settings | invalid).status_code == 422
    assert client.get(scoped[2], headers=auth).json["vocabulary"] == vocabulary

    source = os.getenv("CUEPORCH_NATIVE_VOCABULARY_FIXTURE")
    if source:
        fixture = Path(source)
        stream = (fixture / "stream.jsonl").read_bytes()
        (track,) = (fixture / "tracks").glob("*.vtt")
        vtt = track.read_bytes()
    else:
        stream = json.dumps({"type": "cue", "event": {"committed_delta": "Gold order.",
                            "words": [{"start": 1.36}, {"end": 2.0}]}}).encode()
        vtt = b"WEBVTT\n\n00:00:01.360 --> 00:00:02.080\nGold Torder.\n"
    record_property("native_textflowkit_output", str(bool(source)).lower())
    assert b"Gold order." in stream and b"Gold Torder." in vtt
    replay_file = tmp_path / "program.wav"
    replay_file.touch()
    replay = jobs["replay"]
    replay.directory.mkdir(exist_ok=True)
    replay.native_source = lambda *_: replay_file
    monkeypatch.setattr("caption_adapter.transcribe_path", lambda *args: (vtt, b"{}"))
    for (uid, opens, _, audience), expected, excluded in (
        (scoped, "Call to Order.", "Workspace Rule."),
        (unrelated, "Workspace Rule.", "Call to Order."),
    ):
        with replay.tx() as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,'','fixture','ready')", (uid, opens))
        jobs["live"].ingest(io.BytesIO(stream), (uid, opens), 1, "en")
        live = client.get(audience + "/captions").json
        assert expected in [cue["text"] for cue in live["cues"]]
        assert excluded not in [cue["text"] for cue in live["cues"]]
        assert set(live) == {"enabled", "language", "cues"}
        with replay.tx() as con:
            event_replay_captions.queue(con, jobs["live"].action, uid, opens)
            con.execute("UPDATE live_occurrence SET delivery='replay' WHERE event=? AND opens=?", (uid, opens))
        replay.process()
        published = client.get(audience + "/replay-captions").json
        assert expected in [cue["text"] for cue in published["cues"]]
        assert excluded not in [cue["text"] for cue in published["cues"]]
        assert set(published) == {"enabled", "language", "revision", "cues"}
