"""Opt-in real local model rehearsal with synthetic multilingual station footage."""

from contextlib import ExitStack
import csv
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
from time import monotonic, sleep
from uuid import uuid4

import pytest
import requests
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
import caption_adapter
from caption_adapter import CaptionError, translate_cues, translation_runtime
from cueporch import import_collection
from export_institution import export
from institution import create_app
from test_drive_import import QuietHandler, service_worker


MODEL = os.getenv("CUEPORCH_TEST_LOCAL_MODEL")
CHAPTER_MODEL = os.getenv("CUEPORCH_TEST_LOCAL_CHAPTER_MODEL") or MODEL
requires_local_model = pytest.mark.skipif(
    not MODEL, reason="Set CUEPORCH_TEST_LOCAL_MODEL to an installed local Ollama model"
)
BRIDGE = [
    "The riverside bicycle bridge reopens on Friday at seven in the morning.",
    "The temporary shuttle will run every twenty minutes until noon.",
    "People should enter on the north side, next to the public library.",
    "Volunteers will guide cyclists across the rebuilt approach.",
]
COUNCIL = [
    "The council postponed the vote until September because the safety report was incomplete.",
    "The next vote will take place in the main council chamber.",
    "Residents will be able to submit written comments.",
    "The fire department requested additional evacuation maps.",
]


def checked(response):
    response.raise_for_status()
    return response.json()


def await_result(read, ready, timeout=380):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        value = read()
        if ready(value):
            return value
        sleep(.5)
    raise AssertionError(f"The requested result did not finish. Last status: {value}")


def put_track(base, auth, work, language, lines):
    path = f"{base}/api/library/work/{work}/languages"
    version = checked(requests.get(path, headers=auth, timeout=10))["version"]
    cues = "".join(f"{number // 60:02d}:{number % 60:02d}.100 --> "
                   f"{number // 60:02d}:{number % 60:02d}.900 line:90%\n{text}\n\n"
                   for number, text in enumerate(lines))
    checked(requests.post(path, headers=auth, timeout=15,
                          data={"version": version, "language": language, "kind": "subtitles"},
                          files={"track": ("track.vtt", "WEBVTT\n\n" + cues, "text/vtt")}))
    return path


def serve(cleanup, root, db, operator):
    app = create_app(root, db, operator, "station")
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)
    http = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
    cleanup.enter_context(service_worker(http))
    return f"http://127.0.0.1:{http.server_port}"


def timed(cues):
    return [(cue["start"], cue["end"], cue["settings"]) for cue in cues]


def test_translation_timeout_explains_retry(monkeypatch):
    monkeypatch.setattr(caption_adapter, "translation_runtime", lambda: (
        ["python"], {"TEXTFLOWKIT_TRANSLATE_MODEL": "fixture", "CUEPORCH_CAPTION_TIMEOUT": "1"},
    ))
    monkeypatch.setattr(caption_adapter, "require_local_model", lambda *args, **kwargs: None)

    def expired(*args, **kwargs):
        raise subprocess.TimeoutExpired("TextFlowKit", 1)

    monkeypatch.setattr(caption_adapter, "wait_for_transcription", expired)
    with pytest.raises(CaptionError, match="exceeded the local processing time limit.*retry"):
        translate_cues([{"text": "Synthetic bridge safety announcement."}], "es")


@requires_local_model
def test_real_local_workflows_and_portable_output(tmp_path, monkeypatch):
    monkeypatch.setenv("TEXTFLOWKIT_TRANSLATE_MODEL", MODEL)
    monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", MODEL)
    monkeypatch.setenv("TEXTFLOWKIT_OLLAMA_HOST", "http://127.0.0.1:11434")
    monkeypatch.setenv("CUEPORCH_OLLAMA_HOST", "http://127.0.0.1:11434")
    monkeypatch.setenv("CUEPORCH_CAPTION_TIMEOUT", "360")
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    assert translation_runtime() is not None, "Install TextFlowKit or point CUEPORCH_TEXTFLOWKIT_PYTHON at it."
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=256x144:r=12:d=24",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=30,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    request, collection, database = tmp_path / "intake.json", tmp_path / "collection", tmp_path / "station.sqlite"
    titles = ["River crossing and council safety vote", "Shuttle public service announcement"]
    titles += [f"Uncaptioned recording {number:03d}" for number in range(498)]
    request.write_text(json.dumps({"institution": "station", "works": [
        {"title": title, "provider": "cueporch-upload", "source_id": title, "source_url": "",
         "files": [{"role": "playback", "format": "mp4", "path": clip.name}]}
        for title in titles]}), encoding="utf-8")
    import_collection(request, collection)
    retained = json.loads((collection / "manifest.json").read_text(encoding="utf-8"))["works"]
    works = {value["title"]: value["id"] for value in retained}
    feature, late = [works[title] for title in titles[:2]]
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}

    with ExitStack() as cleanup:
        origin = serve(cleanup, collection, database, operator)
        languages = put_track(origin, auth, feature, "en", BRIDGE + COUNCIL)
        original = checked(requests.get(languages + "/en", headers=auth, timeout=8))
        batch = origin + "/api/library/subtitle-translations"
        proposal = {"id": str(uuid4()), "works": list(works.values()), "source_language": "en", "target_language": "es"}
        assert requests.post(batch, json=proposal, timeout=10).status_code == 403
        policy = origin + "/api/policy/translation"
        requests.put(policy, headers=auth, json={"required": True}, timeout=10).raise_for_status()
        accepted = requests.post(batch, headers=auth, json=proposal, timeout=30)
        assert accepted.status_code == 201
        statuses = {item["work"]: item for item in accepted.json()["items"]}
        assert len(statuses) == 500
        assert statuses[feature]["state"] == "waiting"
        assert sum(item["state"] == "skipped" for item in statuses.values()) == 499
        assert requests.get(languages + "/es", headers=auth, timeout=8).status_code == 404
        receipt = f"{batch}/{proposal['id']}"

        def rows():
            result = checked(requests.get(receipt, headers=auth, timeout=15))
            return {item["work"]: item for item in result["items"]}

        requests.put(policy, headers=auth, json={"required": False}, timeout=10).raise_for_status()
        finished = await_result(rows, lambda found: found[feature]["state"] not in ("waiting", "queued", "running"))
        assert finished[feature]["state"] == "complete", finished[feature]
        translated = checked(requests.get(languages + "/es", headers=auth, timeout=10))
        es_text = [cue["text"].lower() for cue in translated["cues"]]
        assert timed(translated["cues"]) == timed(original["cues"])
        assert "puente" in es_text[0] and "viernes" in es_text[0] and ("siete" in es_text[0] or "7" in es_text[0])
        assert "biblioteca" in es_text[2] and "norte" in es_text[2]
        assert "septiembre" in es_text[len(BRIDGE)] and "seguridad" in es_text[len(BRIDGE)]
        print(f"Spanish {len(es_text)} cues:", json.dumps([es_text[0], es_text[2], es_text[len(BRIDGE)]]), flush=True)

        late_path = put_track(origin, auth, late, "en", BRIDGE[:2])
        reissued = checked(requests.put(receipt, headers=auth, timeout=20))
        assert sum(item["state"] != "skipped" for item in reissued["items"]) == 2
        final = await_result(rows, lambda found: found[late]["state"] not in ("waiting", "queued", "running"))
        assert final[late]["state"] == "complete", final[late]
        assert final[feature]["job"] == finished[feature]["job"]
        duplicate = requests.post(batch, headers=auth, json=proposal, timeout=15)
        assert duplicate.status_code == 200 and duplicate.json()["id"] == proposal["id"]
        assert "viernes" in checked(requests.get(late_path + "/es", headers=auth, timeout=10))["cues"][0]["text"].lower()
        assert checked(requests.get(languages + "/en", headers=auth, timeout=10)) == original

        jobs = f"{origin}/api/library/work/{late}/caption-jobs"
        version = checked(requests.get(late_path, headers=auth, timeout=10))["version"]
        checked(requests.post(jobs, headers=auth, timeout=10,
                              json={"version": version, "source_language": "es", "target_language": "ja"}))
        status = await_result(lambda: checked(requests.get(jobs, headers=auth, timeout=10))["jobs"][0],
                              lambda found: found["state"] not in ("waiting", "queued", "running"))
        assert status["state"] == "complete", status
        japanese = checked(requests.get(late_path + "/ja", headers=auth, timeout=10))
        jp_text = [cue["text"] for cue in japanese["cues"]]
        assert "金曜" in jp_text[0] and "橋" in jp_text[0]
        assert "分" in jp_text[1] and ("20" in jp_text[1] or "二十" in jp_text[1] or "２０" in jp_text[1])
        assert timed(japanese["cues"]) == timed(original["cues"][:2])
        print("Japanese via Spanish:", json.dumps(jp_text), flush=True)

        monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", CHAPTER_MODEL)
        verify_chapters_and_export(cleanup, origin, collection, database, tmp_path / "portable", operator,
                                   auth, feature, late, japanese, MODEL, CHAPTER_MODEL)


def verify_chapters_and_export(cleanup, origin, collection, database, target, operator,
                               auth, feature, late, japanese, translation_model, chapter_model):
    drafts = f"{origin}/api/library/work/{feature}/ai-drafts"
    revision = checked(requests.get(drafts, headers=auth, timeout=10))["version"]
    proposed = checked(requests.post(drafts, headers=auth, timeout=10,
                                     json={"version": revision, "step": "ai_chapters",
                                           "source_language": "en", "apply": False}))
    assert proposed["jobs"]["ai_chapters"]["state"] == "queued"
    draft = await_result(lambda: checked(requests.get(drafts, headers=auth, timeout=10))["jobs"]["ai_chapters"],
                         lambda found: found["state"] not in ("waiting", "queued", "running"))
    assert draft["state"] == "draft", draft
    chapters = draft["result"]["chapters"]
    assert any("bridge" in chapter["title"].lower() and chapter["timecode"] < len(BRIDGE) for chapter in chapters)
    assert any(any(topic in chapter["title"].lower() for topic in ("vote", "council", "report"))
               and chapter["timecode"] >= len(BRIDGE) for chapter in chapters)
    checked(requests.put(drafts, headers=auth, timeout=10,
                         json={"version": revision, "step": "ai_chapters", "id": draft["id"],
                               "result": draft["result"]}))
    print("Generated chapters:", json.dumps(chapters), flush=True)

    admin = origin + "/api/team/ai"
    assert requests.get(admin + "/usage", timeout=10).status_code == 403
    usage = requests.get(admin + "/usage", headers=auth, timeout=10)
    usage.raise_for_status()
    ledger = list(csv.DictReader(io.StringIO(usage.text.lstrip("\ufeff"))))
    assert any(row["language"] == "es" and row["model"] == translation_model and row["published_cues"] == str(len(BRIDGE + COUNCIL))
               for row in ledger)
    assert any(row["language"] == "ja" and row["model"] == translation_model and row["published_cues"] == "2"
               for row in ledger)
    assert any(row["workflow"] == "ai_chapters" and row["status"] == "saved" and row["model"] == chapter_model
               for row in ledger)
    export(collection, database, target)

    restored = serve(cleanup, target / "collection", target / "restore.sqlite", operator)
    translated_path = f"{restored}/api/library/work/{late}/languages/ja"
    assert requests.get(translated_path, timeout=10).status_code == 403
    assert checked(requests.get(translated_path, headers=auth, timeout=10))["cues"] == japanese["cues"]
    assert checked(requests.get(f"{restored}/api/library/work/{feature}/chapters",
                                headers=auth, timeout=10))["chapters"] == chapters
    assert requests.get(f"{restored}/watch/work/{late}", timeout=10).status_code == 404
    verify_restored_japanese(restored, late, operator, japanese["cues"][0]["text"])


def verify_restored_japanese(base, work, operator, first_cue):
    with sync_playwright() as pw, chromium(pw) as browser:
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
        page.goto(f"{base}/operator/videos/{work}/languages")
        preview = page.get_by_label("Video preview")
        page.get_by_role("button", name="Edit ja", exact=True).click()
        expect(preview).to_be_visible()
        page.get_by_label("Search transcript").fill("金曜")
        expect(page.get_by_label("Cue text")).to_have_value(first_cue)
        expect(page.locator("#cueRows > li")).to_have_count(1)
        assert preview.evaluate("async v => { v.muted = true; await v.play(); v.pause(); return v.videoWidth; }") == 256
        page.get_by_role("button", name="Jump to cue").click()
        page.wait_for_function("Math.abs(document.querySelector('#languagePreview').currentTime - .1) < .05")
