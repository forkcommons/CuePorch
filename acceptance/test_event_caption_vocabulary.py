"""Exercise operator vocabulary reuse and the two caption publication paths."""

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import secrets
import threading
import time

from flask import request
import pytest
from playwright.sync_api import expect, sync_playwright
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
    baseline = {thread for thread in threading.enumerate() if thread.name.startswith("CuePorch")}
    app = create_app(root, tmp_path / "workspace.sqlite", token, "station")
    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        yield app, token, jobs
    deadline = time.monotonic() + 2
    while True:
        survivors = [thread.name for thread in threading.enumerate()
                     if thread.name.startswith("CuePorch") and thread not in baseline and thread.is_alive()]
        if not survivors or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    assert not survivors, f"Workers survived station teardown: {survivors}"


def test_caption_vocabulary_reuse_in_browser(station):
    app, token, _ = station
    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
    with service_worker(server), sync_playwright() as playwright, chromium(playwright) as browser:
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")
        evidence = check_event_setup(page, f"http://127.0.0.1:{server.server_port}",
                                     {"Authorization": "Bearer " + token})
        assert evidence["caption_vocabulary_reused_and_isolated"]


def test_caption_vocabulary_preview_is_single_pass_and_scoped(station):
    app, token, _ = station
    client = app.test_client()
    auth = {"Authorization": "Bearer " + token}
    now = datetime.now(timezone.utc)
    event = dict(title="Vocabulary preview", visibility="public", type="live", latency="standard", save_replay=True,
                 schedule=dict(timezone="UTC", repeat="none",
                               start=(now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                               end=(now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")))
    saved = client.post("/api/live-events", headers=auth, json=event | {"slug": "vocabulary-preview"})
    assert saved.status_code == 201, saved.get_data(as_text=True)
    uid, opens = saved.json["id"], saved.json["occurrences"][0]["id"]
    path = f"/api/live-events/{uid}/{opens}/captions"
    vocabulary = [{"source": "Alpha", "preferred": "Beta"},
                  {"source": "Beta", "preferred": "Gamma"},
                  {"source": "CuePorch", "preferred": "CuePorch"}]
    assert client.put(path, headers=auth, json={"enabled": True, "language": "en",
                                                "vocabulary": vocabulary}).status_code == 200

    preview = client.post(path + "/vocabulary-preview", headers=auth,
                          json={"text": "Alpha Beta CuePorch", "language": "en"})
    assert preview.status_code == 200, preview.get_data(as_text=True)
    result = preview.json
    assert result["original"] == "Alpha Beta CuePorch"
    assert result["text"] == "Beta Gamma CuePorch"
    assert result["changed"] is True
    assert result["application"] == "after_transcription"
    assert result["recognition_hints"] is False
    assert [(entry["source"], entry["changes"]) for entry in result["entries"]] == [
        ("Alpha", True), ("Beta", True), ("CuePorch", False)]

    unsaved = client.post(path + "/vocabulary-preview", headers=auth, json={
        "text": "The Gold order was approved.", "language": "en",
        "vocabulary": [{"source": "Gold order", "preferred": "Call to Order"}]})
    assert unsaved.status_code == 200
    assert unsaved.json["text"] == "The Call to Order was approved."
    assert [entry["changes"] for entry in unsaved.json["entries"]] == [True]
    assert client.get(path, headers=auth).json["vocabulary"] == vocabulary

    assert client.post(path + "/vocabulary-preview", json={"text": "Alpha"}).status_code == 403
    assert client.post(path + "/vocabulary-preview", headers=auth,
                       json={"text": "x" * 2001}).status_code == 422
    assert client.post(path + "/vocabulary-preview", headers=auth,
                       json={"text": "Alpha", "vocabulary": [{"source": "x", "preferred": "y", "extra": 1}]}
                       ).status_code == 422


def test_caption_vocabulary_bare_name_does_not_mask_workspace_dictionary(station):
    app, token, _ = station
    client = app.test_client()
    auth = {"Authorization": "Bearer " + token}
    now = datetime.now(timezone.utc)
    event = dict(title="Vocabulary precedence", visibility="public", type="live", latency="standard",
                 save_replay=True,
                 schedule=dict(timezone="UTC", repeat="none",
                               start=(now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                               end=(now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")))
    saved = client.post("/api/live-events", headers=auth, json=event | {"slug": "vocabulary-precedence"})
    assert saved.status_code == 201, saved.get_data(as_text=True)
    uid, opens = saved.json["id"], saved.json["occurrences"][0]["id"]
    path = f"/api/live-events/{uid}/{opens}/captions"
    policy_headers = auth | {"X-CuePorch-Team": "1"}
    policy = client.get("/api/team/ai", headers=policy_headers).json
    policy["settings"]["dictionary"] = [
        {"language": "en", "source": "Gold order", "preferred": "Workspace Rule"}]
    assert client.put("/api/team/ai", headers=policy_headers, json=policy).status_code == 200
    assert client.put(path, headers=auth, json={
        "enabled": True, "language": "en",
        "vocabulary": [{"source": "Gold order", "preferred": "Gold order"}]}).status_code == 200

    preview = client.post(path + "/vocabulary-preview", headers=auth,
                          json={"text": "Gold order", "language": "en"})
    assert preview.status_code == 200
    assert preview.json["text"] == "Workspace Rule"
    assert [entry["changes"] for entry in preview.json["entries"]] == [False]


def test_caption_vocabulary_preview_in_browser(station):
    app, token, _ = station
    client = app.test_client()
    auth = {"Authorization": "Bearer " + token}
    now = datetime.now(timezone.utc)
    event = dict(title="Vocabulary preview rehearsal", visibility="public", type="live", latency="standard",
                 save_replay=True,
                 schedule=dict(timezone="UTC", repeat="none",
                               start=(now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                               end=(now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")))
    saved = client.post("/api/live-events", headers=auth, json=event | {"slug": "vocabulary-preview-rehearsal"})
    assert saved.status_code == 201, saved.get_data(as_text=True)
    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
    with service_worker(server), sync_playwright() as playwright, chromium(playwright) as browser:
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")
        page.goto(f"http://127.0.0.1:{server.server_port}/operator/live-events")
        page.get_by_role("button", name="Open production for Vocabulary preview rehearsal").first.click()
        page.get_by_text("Live captions", exact=True).click()
        vocabulary = page.get_by_label("Caption vocabulary for this date")
        sample = page.get_by_label("Test a recognized phrase")
        preview = page.locator("#captionVocabularyPreview")
        vocabulary.fill("Gold order => Call to Order")
        sample.fill("The Gold order was approved.")
        with page.expect_response(lambda response: response.request.method == "POST"
                                  and response.url.endswith("/captions/vocabulary-preview")) as response:
            page.get_by_role("button", name="Test vocabulary").click()
        assert response.value.ok
        expect(preview).to_contain_text("Corrected cue: “The Call to Order was approved.”")
        expect(preview).to_contain_text("1 of 1 entries change this phrase")
        expect(preview).to_contain_text("does not accept recognition hints")

        vocabulary.fill("Gold order")
        with page.expect_response(lambda response: response.request.method == "POST"
                                  and response.url.endswith("/captions/vocabulary-preview")) as response:
            page.get_by_role("button", name="Test vocabulary").click()
        assert response.value.ok
        expect(preview).to_contain_text("No change.")
        expect(preview).to_contain_text("does not accept recognition hints")


def test_caption_vocabulary_edit_survives_slow_settings_load(station):
    app, token, _ = station
    client = app.test_client()
    auth = {"Authorization": "Bearer " + token}
    now = datetime.now(timezone.utc)
    event = dict(title="Vocabulary slow-load rehearsal", visibility="public", type="live", latency="standard",
                 save_replay=True,
                 schedule=dict(timezone="UTC", repeat="none",
                               start=(now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
                               end=(now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")))
    started = threading.Event()
    delayed = threading.Event()
    release = threading.Event()

    @app.before_request
    def slow_caption_settings():
        if delayed.is_set() and request.method == "GET" and request.path.endswith("/captions"):
            started.set()
            release.wait(5)

    saved = client.post("/api/live-events", headers=auth,
                        json=event | {"slug": "vocabulary-slow-load-rehearsal"})
    assert saved.status_code == 201, saved.get_data(as_text=True)

    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
    with service_worker(server), sync_playwright() as playwright, chromium(playwright) as browser:
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")
        page.goto(f"http://127.0.0.1:{server.server_port}/operator/live-events")
        page.get_by_role("button", name="Open production for Vocabulary slow-load rehearsal").first.click()
        delayed.set()
        page.get_by_text("Live captions", exact=True).click()
        assert started.wait(5), "The caption settings load did not start."
        vocabulary = page.get_by_label("Caption vocabulary for this date")
        sample = page.get_by_label("Test a recognized phrase")
        preview = page.locator("#captionVocabularyPreview")
        vocabulary.evaluate("""element => {
            element.value = "Gold order => Call to Order";
            element.dispatchEvent(new Event("input", {bubbles: true}));
        }""")
        release.set()
        page.wait_for_function(
            "document.querySelector('#productionCaptionStatus').textContent.trim() !== ''", timeout=5000)
        expect(vocabulary).to_have_value("Gold order => Call to Order")
        sample.fill("The Gold order was approved.")
        with page.expect_response(lambda response: response.request.method == "POST"
                                  and response.url.endswith("/captions/vocabulary-preview")) as response:
            page.get_by_role("button", name="Test vocabulary").click()
        assert response.value.ok
        expect(preview).to_contain_text("Corrected cue: “The Call to Order was approved.”")
        expect(preview).to_contain_text("1 of 1 entries change this phrase")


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
