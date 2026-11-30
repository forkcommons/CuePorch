"""Exercise native stock speech, timing, approvals and alternate audio playback."""

from array import array
from contextlib import ExitStack
import io
import json
import sys
from secrets import token_hex, token_urlsafe
import sqlite3
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import urlsplit
import wave

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from installed_audio_tracks import make_media
from institution import create_app
import library_ai_drafts
import library_ai_dubbing
from media_tools import LOCAL_FFMPEG, run_media, video_properties
from test_drive_import import QuietHandler, service_worker


NATIVE = {"win32": ("sapi", "Windows Speech"), "linux": ("flite", "Flite"), "darwin": ("say", "macOS Speech")}
pytestmark = pytest.mark.skipif(sys.platform not in NATIVE, reason="No supported local dubbing engine for this OS.")


def assert_timed_audio(pcm, sample_rate, tolerance=0):
    samples = array("h", pcm)

    def level(start, end):
        window = samples[round(start * sample_rate):round(end * sample_rate)]
        return max(map(abs, window))

    assert level(0.1, 0.4) <= tolerance
    assert level(0.6, 1.8) > 1000
    assert level(2.3, 2.7) <= tolerance
    assert level(2.9, 4.2) > 1000
    if len(samples) / sample_rate > 5.5:
        assert level(5.1, 5.5) <= tolerance


def test_local_dub_generation(tmp_path, monkeypatch):
    engine, backend = NATIVE[sys.platform]
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", engine)
    monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", "")
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    voice = next((voice for voice in library_ai_dubbing.voices() if voice["language"] == "en-us"), None)
    if voice is None:
        pytest.skip(f"No installed US English stock voice for {backend}.")
    media = make_media(tmp_path / "source.mp4", 440, video=True)
    replacement = make_media(tmp_path / "replacement.mp4", 660, video=True)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    database = tmp_path / "station.sqlite"
    app = create_app(root, database, operator, "station")
    policy_url = "/api/policy/ai_dubbing"
    team_url = "/api/team/ai"
    with ExitStack() as stack:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(service))
        base = f"http://127.0.0.1:{service.server_port}"
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
        with media.open("rb") as source:
            upload = client.post("/api/library/uploads", headers=auth, data={
                "file": (source, media.name), "upload_id": token_hex(16), "privacy": json.dumps(privacy),
            })
        assert upload.status_code == 201
        uid = upload.json["id"]
        work = f"/api/library/work/{uid}"
        video_digest = client.get(work, headers=auth).json["preview"]
        duration_ms = round(video_properties(root / "objects" / video_digest)["duration"] * 1000)
        languages = work + "/languages"
        audio = work + "/audio-tracks"
        drafts = work + "/ai-drafts"
        version = client.get(languages, headers=auth).json["version"]
        assert client.put(languages, headers=auth, json={"version": version, "language": "fr", "generate": False}).status_code == 200
        original_caption = b"WEBVTT\n\n00:00:00.500 --> 00:00:02.200\nBonjour, chers eleves.\n\n00:00:02.800 --> 00:00:04.900\nBienvenue a la station.\n"
        translated = b"WEBVTT\n\n00:00:00.500 --> 00:00:02.200\nGood morning students.\n\n00:00:02.800 --> 00:00:04.900\nWelcome to the station.\n"
        for language, content in (("fr", original_caption), ("en", translated)):
            saved = client.post(languages, headers=auth, data={
                "track": (io.BytesIO(content), language + ".vtt"), "version": version, "language": language, "kind": "subtitles",
            })
            assert saved.status_code == 200
        data = dict(step="ai_dubbing", source_language="en", version=version, voice=voice["id"])

        def put_settings(**changes):
            policy = client.get(team_url, headers=auth).json
            policy["settings"].update(changes)
            assert client.put(team_url, headers=auth, json=policy).status_code == 200

        def current():
            return client.get(drafts, headers=auth).json["jobs"].get("ai_dubbing")

        def wait(job, state):
            deadline = monotonic() + 30
            while monotonic() < deadline:
                observed = current()
                if observed and observed["id"] == job:
                    if observed["state"] == state:
                        return observed
                    assert observed["state"] in ("queued", "running", "waiting"), observed
                sleep(0.1)
            raise AssertionError((state, current()))

        assert client.post(drafts, json=data).status_code == 403
        assert client.post(drafts, headers=auth, json=data | {"source_language": "fr"}).status_code == 409
        settings = client.get(team_url, headers=auth).json["settings"]
        restricted = settings["features"] | {"ai_dubbing": {"enabled": False, "administrators": False}}
        put_settings(features=restricted)
        assert client.post(drafts, headers=auth, json=data).status_code == 403
        put_settings(features=settings["features"], result_limit=1)
        assert client.put(policy_url, headers=auth, json={"required": True}).status_code == 200
        cancelled = client.post(drafts, headers=auth, json=data).json["jobs"]["ai_dubbing"]
        assert cancelled["state"] == "waiting"
        assert client.delete(drafts, headers=auth, json=data | {"id": cancelled["id"]}).status_code == 200
        assert current()["state"] == "cancelled"
        assert client.get(audio, headers=auth).json["tracks"] == []
        assert client.post(f'/api/actions/{cancelled["id"]}/decision', headers=auth,
                           json={"decision": "approve"}).status_code == 409

        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright, args=["--autoplay-policy=no-user-gesture-required"]))
        page = browser.new_page()
        page.goto(f"{base}/operator/videos/{uid}/languages")
        page.locator("#languageKey").fill(operator)
        page.get_by_role("button", name="Open video languages").click()
        page.get_by_label("Subtitle track for dubbing").select_option("en")
        page.get_by_label("Local synthetic voice").select_option(voice["id"])
        page.get_by_label("Save the dub automatically").uncheck()
        # A new job must replace the cancelled job in status even after a wall-clock correction.
        with monkeypatch.context() as clock:
            clock.setattr(library_ai_drafts, "time", SimpleNamespace(time=lambda: 0))
            with page.expect_response(
                lambda response: response.url == base + drafts and response.request.method == "POST"
            ) as result:
                page.get_by_role("button", name="Generate dubbed audio").click()
        assert result.value.ok, result.value.text()
        submitted = result.value.json()["jobs"]["ai_dubbing"]
        assert submitted["id"] != cancelled["id"] and submitted["state"] == "waiting", submitted
        expect(page.locator("#dubStatus")).to_have_text("Waiting for workspace approval.")
        job = current()
        assert job["state"] == "waiting"
        assert client.post(f'/api/actions/{job["id"]}/decision', headers=auth, json={"decision": "approve"}).status_code == 204
        ready = wait(job["id"], "draft")
        assert ready["result"]["cues"] == 2 and ready["result"]["voice"] == voice["label"]
        assert client.get(audio, headers=auth).json["tracks"] == []
        draft_link = f'{drafts}/{job["id"]}/dub'
        assert client.get(draft_link).status_code == 403
        preview = client.get(draft_link, headers=auth)
        assert preview.status_code == 200
        with wave.open(io.BytesIO(preview.data), "rb") as spoken:
            assert spoken.getnframes() == duration_ms * spoken.getframerate() // 1000
            assert_timed_audio(spoken.readframes(spoken.getnframes()), spoken.getframerate())
        page.get_by_role("button", name="Load dub preview").click(timeout=12000)
        expect(page.locator("#dubPreview")).to_be_visible()
        page.get_by_role("button", name="Save dubbed audio").click()
        expect(page.locator("#dubStatus")).to_have_text("Dubbed audio saved.")
        assert current()["state"] == "saved"
        tracks = client.get(audio, headers=auth).json
        assert tracks["version"] == version and [(track["kind"], track["language"]) for track in tracks["tracks"]] == [("dubbed", "en")]
        revision = tracks["tracks"][0]["revision"]
        usage = client.get(team_url, headers=auth).json["usage"]
        assert usage["completed"] == 1 and usage["backends"][0]["backend"] == backend
        assert client.post(drafts, headers=auth, json=data | {"revision": revision}).status_code == 403

        viewer = browser.new_page()
        viewer.goto(f"{base}/watch/work/{uid}")
        video = viewer.locator("video")
        viewer.get_by_role("combobox", name="Audio track").select_option("dubbed:en")
        expect(video).to_have_attribute("data-audio-track", "dubbed:en")
        video.evaluate("""async element => {
            await element.play();
            await new Promise(resolve => element.requestVideoFrameCallback(resolve));
            element.pause();
        }""")
        dub_path = urlsplit(video.evaluate("element => element.currentSrc")).path
        served = client.get(dub_path)
        assert served.status_code == 200 and video.evaluate("element => element.videoWidth") == 256
        playable = tmp_path / "spoken.mp4"
        playable.write_bytes(served.data)
        decoded = run_media([*LOCAL_FFMPEG, "-v", "error", "-i", str(playable), "-vn", "-ac", "1", "-ar", "24000",
                             "-f", "s16le", "pipe:1"], timeout=20)
        assert decoded.returncode == 0
        assert_timed_audio(decoded.stdout, 24000, tolerance=30)

        put_settings(result_limit=None)
        assert client.put(policy_url, headers=auth, json={"required": False}).status_code == 200
        automatic = client.post(drafts, headers=auth, json=data | {"revision": revision}).json["jobs"]["ai_dubbing"]
        assert automatic["state"] == "queued"
        wait(automatic["id"], "saved")
        revision = client.get(audio, headers=auth).json["tracks"][0]["revision"]
        assert client.get(team_url, headers=auth).json["usage"]["completed"] == 2

        started, stopped = Event(), Event()

        def hold_synthesis(engine, voice, texts, scratch, stopping):
            started.set()
            deadline = monotonic() + 30
            while monotonic() < deadline:
                if stopping.is_set():
                    stopped.set()
                    raise InterruptedError
                sleep(0.05)
            raise ValueError("The test did not cancel the running job.")

        with monkeypatch.context() as guard:
            guard.setattr(library_ai_dubbing, "synthesize", hold_synthesis)
            pending = client.post(drafts, headers=auth, json=data | {"revision": revision}).json["jobs"]["ai_dubbing"]
            assert pending["state"] == "queued", pending
            assert started.wait(30), current()
            assert current()["state"] == "running", current()
            assert client.delete(drafts, headers=auth, json=data | {"id": pending["id"]}).status_code == 200
            assert stopped.wait(20) and current()["state"] == "cancelled", current()
            assert client.get(team_url, headers=auth).json["usage"]["completed"] == 2
            assert client.get(audio, headers=auth).json["tracks"][0]["revision"] == revision

        assert client.put(policy_url, headers=auth, json={"required": True}).status_code == 200
        stale = client.post(drafts, headers=auth, json=data | {"revision": revision}).json["jobs"]["ai_dubbing"]
        assert stale["state"] == "waiting"
        with replacement.open("rb") as source:
            changed = client.post(work + "/versions", headers=auth, data={"current": version, "video": (source, replacement.name)})
        assert changed.status_code == 200 and changed.json["current"] != version
        assert client.post(f'/api/actions/{stale["id"]}/decision', headers=auth, json={"decision": "approve"}).status_code == 204
        assert client.post(drafts, headers=auth, json=data).status_code == 409
        assert client.get(audio, headers=auth).json["tracks"] == []
        assert client.get(dub_path).status_code == 404
        deadline = monotonic() + 10
        while monotonic() < deadline:
            with sqlite3.connect(database) as con:
                state = con.execute("SELECT state FROM library_ai_draft WHERE id=?", (stale["id"],)).fetchone()[0]
            if state == "superseded":
                break
            sleep(0.1)
        assert state == "superseded"
        assert client.get(team_url, headers=auth).json["usage"]["completed"] == 2
        assert client.post(work + "/versions/restore", headers=auth,
                           json={"current": changed.json["current"], "restore": version}).status_code == 200
        assert client.get(audio, headers=auth).json["tracks"][0]["language"] == "en"

        revoked = client.post(drafts, headers=auth, json=data | {"revision": revision}).json["jobs"]["ai_dubbing"]
        assert revoked["state"] == "waiting"
        put_settings(features=restricted)
        assert client.post(f'/api/actions/{revoked["id"]}/decision', headers=auth,
                           json={"decision": "approve"}).status_code == 204
        wait(revoked["id"], "blocked")
        assert client.get(team_url, headers=auth).json["usage"]["completed"] == 2
