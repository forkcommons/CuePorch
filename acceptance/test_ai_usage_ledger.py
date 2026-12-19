"""Exercise AI usage ledger recording, reporting filters, CSV export and soft caps."""

import csv
from io import StringIO
import json
import math
import os
import sqlite3
import sys
from time import monotonic, sleep, time

import ai_usage
import caption_adapter
from catalog import video_version_key
from institution import create_app
import local_model
import studio_voice


OPERATOR = "m2c-ledger-operator-credential"
AUTH = {"Authorization": "Bearer " + OPERATOR}
WRITE_AUTH = AUTH | {"X-CuePorch-Team": "1"}
SCRIPT_BRIEF = dict(brief="Announce the festival.", template="", tone="Direct", length="Short", mode="fresh")
VTT = b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nWelcome to the fixture.\n"
TRANSCRIPT = b'{"language":"en","engine":"fixture-asr"}'


def clean_environment(monkeypatch):
    for name in (
        "CUEPORCH_AI_BACKEND_KIND", "CUEPORCH_AI_CLOUD_FEATURES", "CUEPORCH_AI_CLOUD_PROVIDER",
        "CUEPORCH_AI_CLOUD_MODEL", "CUEPORCH_AI_SOFT_JOBS", "CUEPORCH_AI_SOFT_AUDIO_SECONDS",
        "CUEPORCH_AI_SOFT_TOKENS", "CUEPORCH_OLLAMA_HOST", "TEXTFLOWKIT_TRANSLATE_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_OLLAMA_HOST", "http://127.0.0.1:11434")
    monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", "fixture-local:latest")


def make_workspace(tmp_path, monkeypatch, works=None):
    clean_environment(monkeypatch)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(schema=1, institution="station", works=works or [])), encoding="utf8"
    )
    database = tmp_path / "workspace.sqlite"
    app = create_app(root, database, OPERATOR, "station")
    return app, root, database


def stop_app(app):
    for name, closer in list(app.extensions.items()):
        if name.startswith("stop_") and callable(closer):
            closer()


def fixture_work(root):
    media = b"fixture media"
    digest = "3f1b2c4d5e60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef012"
    (root / "objects" / digest).write_bytes(media)
    return dict(
        id="ledger-work", title="Ledger fixture", source_language="en",
        files=[dict(role="playback", format="mp4", sha256=digest, bytes=len(media))],
    )


def wait_script(client, job_id, state, timeout=20):
    deadline = monotonic() + timeout
    current = None
    while monotonic() < deadline:
        response = client.get("/api/studio/scripts", headers=AUTH)
        assert response.status_code == 200, response.get_data(as_text=True)
        current = response.json["job"]
        if current and current["id"] == job_id and current["state"] == state:
            return response.json
        sleep(0.1)
    raise AssertionError(f"Expected script job {job_id} to reach {state}; observed {current}")


def queue_script(client):
    response = client.post("/api/studio/scripts", headers=AUTH, json=SCRIPT_BRIEF)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json["job"]["id"]


def queue_caption(client, work, version, body=None):
    url = f"/api/library/work/{work['id']}/caption-jobs"
    before = {job["id"] for job in client.get(url, headers=AUTH).json["jobs"]}
    response = client.post(url, headers=AUTH, json=body or {"version": version})
    assert response.status_code == 200, response.get_data(as_text=True)
    created = [job["id"] for job in response.json["jobs"] if job["id"] not in before]
    assert len(created) == 1, response.json
    return created[0]


def wait_caption(client, work, job_id, state, timeout=20):
    url = f"/api/library/work/{work['id']}/caption-jobs"
    deadline = monotonic() + timeout
    current = None
    while monotonic() < deadline:
        response = client.get(url, headers=AUTH)
        assert response.status_code == 200, response.get_data(as_text=True)
        current = next((job for job in response.json["jobs"] if job["id"] == job_id), None)
        if current and current["state"] == state:
            return current
        sleep(0.1)
    raise AssertionError(f"Expected caption job {job_id} to reach {state}; observed {current}")


def ledger_features(report):
    return {item["feature"]: item for item in report["features"]}


def test_ai_usage_ledger_records_jobs_backends_and_filters(tmp_path, monkeypatch):
    app, root, database = make_workspace(tmp_path, monkeypatch)
    try:
        work = fixture_work(root)
        (root / "manifest.json").write_text(
            json.dumps(dict(schema=1, institution="station", works=[work])), encoding="utf8"
        )
        version = video_version_key(work)
        client = app.test_client()

        assert client.get("/api/ai/usage").status_code == 403
        assert client.get("/api/ai/usage.csv").status_code == 403
        assert client.get("/api/team/ai").status_code == 403

        monkeypatch.setattr(caption_adapter, "command", lambda: ("fixture-textflowkit", {}))
        monkeypatch.setattr(caption_adapter, "translation_runtime", lambda: (
            ["fixture-python", "-c", "fixture"], {"TEXTFLOWKIT_TRANSLATE_MODEL": "fixture-translate"}
        ))
        monkeypatch.setattr(caption_adapter, "transcribe_caption", lambda collection, media, language=None, stopping=None: (
            VTT, TRANSCRIPT
        ))
        monkeypatch.setattr(caption_adapter, "translate_cues", lambda cues, language, stopping=None: [
            dict(cue, text="Bienvenidos a la prueba.") for cue in cues
        ])

        caption_job = queue_caption(client, work, version)
        wait_caption(client, work, caption_job, "complete")

        def fail_caption(collection, media, language=None, stopping=None):
            raise caption_adapter.CaptionError("Fixture transcription failure.")

        monkeypatch.setattr(caption_adapter, "transcribe_caption", fail_caption)
        failed_caption = queue_caption(client, work, version)
        failed = wait_caption(client, work, failed_caption, "failed")
        assert "Fixture transcription failure." in failed["error"]

        translation_job = queue_caption(client, work, version, dict(
            version=version, source_language="en", target_language="es"
        ))
        wait_caption(client, work, translation_job, "complete")

        def script_ok(prompt, schema, images=None, stopping=None):
            return {"script": "Join us at the festival on Saturday."}

        monkeypatch.setattr(local_model, "generate", script_ok)
        local_script = queue_script(client)
        wait_script(client, local_script, "ready")

        monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "ai_script")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
        cloud_script = queue_script(client)
        wait_script(client, cloud_script, "ready")

        def script_fail(prompt, schema, images=None, stopping=None):
            raise local_model.ModelError("Fixture cloud failure.")

        monkeypatch.setattr(local_model, "generate", script_fail)
        failed_cloud_script = queue_script(client)
        wait_script(client, failed_cloud_script, "failed")

        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            rows = {row["job_id"]: dict(row) for row in con.execute("SELECT * FROM ai_usage_ledger")}
        assert set(rows) == {caption_job, failed_caption, translation_job, local_script, cloud_script,
                             failed_cloud_script}
        assert rows[caption_job]["feature"] == "caption" and rows[caption_job]["status"] == "complete"
        assert rows[caption_job]["backend_kind"] == "local"
        assert rows[caption_job]["backend_provider"] == "TextFlowKit"
        assert rows[caption_job]["backend_model"] == "fixture-asr"
        assert rows[caption_job]["audio_seconds"] == 2.0
        assert rows[caption_job]["tokens"] > 0
        assert rows[caption_job]["workspace"] == "station"
        assert rows[failed_caption]["status"] == "failed" and rows[failed_caption]["error"]
        assert rows[translation_job]["feature"] == "translation"
        assert rows[translation_job]["status"] == "complete"
        assert rows[translation_job]["backend_model"] == "fixture-translate"
        assert rows[local_script]["feature"] == "ai_script" and rows[local_script]["backend_kind"] == "local"
        assert rows[cloud_script]["backend_kind"] == "cloud"
        assert rows[cloud_script]["backend_provider"] == "Fixture Cloud"
        assert rows[cloud_script]["backend_model"] == "fixture-cloud-model"
        assert rows[failed_cloud_script]["status"] == "failed"
        assert rows[failed_cloud_script]["backend_kind"] == "cloud"
        assert "Fixture cloud failure." in rows[failed_cloud_script]["error"]

        response = client.get("/api/ai/usage?range=30d", headers=AUTH)
        assert response.status_code == 200, response.get_data(as_text=True)
        assert "no-store" in response.headers["Cache-Control"]
        assert "private" in response.headers["Cache-Control"]
        assert response.headers["X-Robots-Tag"] == "noindex, nofollow"
        report = response.json
        assert report["range"]["key"] == "30d"
        assert report["filters"] == dict(feature=None, backend=None, workspace=None)
        assert report["totals"]["jobs"] == 6
        assert report["totals"]["succeeded"] == 4
        assert report["totals"]["failed"] == 2
        assert report["totals"]["in_progress"] == 0
        assert report["totals"]["audio_seconds"] == 4.0
        assert report["totals"]["tokens"] > 0
        assert report["totals"]["statuses"] == dict(complete=2, failed=2, ready=2)
        features = ledger_features(report)
        assert features["caption"]["jobs"] == 2 and features["caption"]["failed"] == 1
        assert features["translation"]["jobs"] == 1 and features["translation"]["succeeded"] == 1
        assert features["ai_script"]["jobs"] == 3 and features["ai_script"]["succeeded"] == 2
        assert {item["backend"] for item in report["backends"]} == {"local", "cloud"}
        cloud = next(item for item in report["backends"] if item["backend"] == "cloud")
        assert cloud["provider"] == "Fixture Cloud" and cloud["model"] == "fixture-cloud-model"
        assert cloud["jobs"] == 2 and cloud["succeeded"] == 1 and cloud["failed"] == 1
        assert any(item["feature"] == "ai_script" and item["backend"] == "cloud"
                   for item in report["breakdown"])

        cloud_report = client.get("/api/ai/usage?backend=cloud", headers=AUTH).json
        assert cloud_report["totals"]["jobs"] == 2
        assert cloud_report["totals"]["failed"] == 1
        assert {item["backend"] for item in cloud_report["breakdown"]} == {"cloud"}
        local_report = client.get("/api/ai/usage?backend=local", headers=AUTH).json
        assert local_report["totals"]["jobs"] == 4
        assert {item["backend"] for item in local_report["breakdown"]} == {"local"}
        provider_report = client.get("/api/ai/usage?backend=Fixture%20Cloud", headers=AUTH).json
        assert provider_report["totals"]["jobs"] == 2

        feature_report = client.get("/api/ai/usage?feature=translation", headers=AUTH).json
        assert feature_report["totals"]["jobs"] == 1
        assert [item["feature"] for item in feature_report["features"]] == ["translation"]
        assert feature_report["totals"]["succeeded"] == 1

        with sqlite3.connect(database) as con:
            old = time() - 10 * 86400
            con.execute("UPDATE ai_usage_ledger SET started_at=?,ended_at=? WHERE job_id=?",
                        (old, old + 0.5, translation_job))
        assert client.get("/api/ai/usage?range=7d", headers=AUTH).json["totals"]["jobs"] == 5
        assert client.get("/api/ai/usage?range=30d", headers=AUTH).json["totals"]["jobs"] == 6
        assert client.get("/api/ai/usage?range=90d", headers=AUTH).json["totals"]["jobs"] == 6
        custom = client.get(f"/api/ai/usage?since={old - 1}&until={old + 1}", headers=AUTH)
        assert custom.status_code == 200, custom.get_data(as_text=True)
        assert custom.json["totals"]["jobs"] == 1
        assert custom.json["features"][0]["feature"] == "translation"
        assert custom.json["range"]["key"] == "custom"
        all_time = client.get("/api/ai/usage?range=all", headers=AUTH).json
        assert all_time["totals"]["jobs"] == 6 and all_time["range"]["since"] is None
        assert client.get("/api/ai/usage?range=year", headers=AUTH).status_code == 400
        assert client.get("/api/ai/usage?since=not-a-date", headers=AUTH).status_code == 400
        assert client.get("/api/ai/usage?since=200&until=100", headers=AUTH).status_code == 400

        legacy = client.get("/api/team/ai", headers=AUTH)
        assert legacy.status_code == 200, legacy.get_data(as_text=True)
        policy = legacy.json
        assert set(policy["usage"]) == {"limit", "completed", "backends"}
        assert policy["usage"]["completed"] == 4
        assert policy["usage"]["limit"] is None
        assert policy["settings"]["soft_limits"] == dict(jobs=None, audio_seconds=None, tokens=None)
        assert policy["warnings"] == []
        assert "usage" in client.get("/api/team/ai", headers=AUTH).json
        legacy_csv = client.get("/api/team/ai/usage", headers=AUTH)
        assert legacy_csv.status_code == 200
        assert legacy_csv.mimetype == "text/csv"
        assert "cueporch-ai-usage.csv" in legacy_csv.headers["Content-Disposition"]
        legacy_rows = list(csv.DictReader(StringIO(legacy_csv.get_data(as_text=True))))
        assert {caption_job, translation_job, local_script, cloud_script} <= {row["job_id"] for row in legacy_rows}
    finally:
        stop_app(app)


def test_ai_usage_csv_filters_and_formula_protection(tmp_path, monkeypatch):
    app, root, database = make_workspace(tmp_path, monkeypatch)
    try:
        client = app.test_client()
        now = time()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            ai_usage.record(con, "=SUM(1,1)", "ai_details", ("TextFlowKit", "fixture-vtt"), status="failed",
                            error="@cmd|' /C calc'!A0", started_at=now - 40 * 86400,
                            ended_at=now - 40 * 86400 + 1, duration_seconds=1, audio_seconds=3.5,
                            tokens=12, work="ledger-work", language="en")
            ai_usage.record(con, "translate-job", "translation",
                            ("Fixture Cloud", "fixture-cloud-model"), status="complete", started_at=now,
                            ended_at=now + 1, duration_seconds=1, audio_seconds=4.0, tokens=30,
                            work="ledger-work", language="es")

        response = client.get("/api/ai/usage.csv", headers=AUTH)
        assert response.status_code == 200
        assert response.mimetype == "text/csv"
        assert "attachment" in response.headers["Content-Disposition"]
        assert "cueporch-ai-usage-ledger.csv" in response.headers["Content-Disposition"]
        rows = list(csv.DictReader(StringIO(response.get_data(as_text=True))))
        assert len(rows) == 1
        assert rows[0]["job_id"] == "translate-job" and rows[0]["backend"] == "cloud"
        assert rows[0]["audio_seconds"] == "4.0" and rows[0]["tokens"] == "30"

        filtered = client.get("/api/ai/usage?format=csv&feature=ai_details&range=all", headers=AUTH)
        assert filtered.status_code == 200
        assert filtered.mimetype == "text/csv"
        rows = list(csv.DictReader(StringIO(filtered.get_data(as_text=True))))
        assert len(rows) == 1
        assert rows[0]["job_id"] == "'=SUM(1,1)"
        assert rows[0]["error"] == "'@cmd|' /C calc'!A0"
        assert rows[0]["feature"] == "ai_details" and rows[0]["backend"] == "local"

        cloud = client.get("/api/ai/usage.csv?backend=cloud", headers=AUTH)
        assert [row["job_id"] for row in csv.DictReader(StringIO(cloud.get_data(as_text=True)))] == ["translate-job"]
        old = client.get(f"/api/ai/usage.csv?since={now - 41 * 86400}&until={now - 39 * 86400}", headers=AUTH)
        assert [row["job_id"] for row in csv.DictReader(StringIO(old.get_data(as_text=True)))] == ["'=SUM(1,1)"]
        assert client.get("/api/ai/usage?format=xml", headers=AUTH).status_code == 400
        assert client.get("/api/ai/usage.csv?format=json", headers=AUTH).status_code == 400
        json_report = client.get("/api/ai/usage?range=all&feature=ai_details", headers=AUTH).json
        assert json_report["totals"]["failed"] == 1
        assert json_report["totals"]["audio_seconds"] == 3.5
        assert json_report["totals"]["tokens"] == 12
    finally:
        stop_app(app)


def test_soft_usage_limits_warn_without_blocking_and_override_env(tmp_path, monkeypatch):
    app, root, database = make_workspace(tmp_path, monkeypatch)
    try:
        client = app.test_client()
        monkeypatch.setattr(local_model, "generate", lambda prompt, schema, images=None, stopping=None: dict(
            script="Join us at the festival on Saturday."
        ))
        first = queue_script(client)
        wait_script(client, first, "ready")
        initial = client.get("/api/ai/usage", headers=AUTH).json
        assert initial["soft_limits"]["status"] == "ok"
        assert initial["warnings"] == []
        assert initial["soft_limits"]["items"]["jobs"] == dict(
            limit=None, used=1, remaining=None, percent=None, status="unlimited"
        )

        policy = client.get("/api/team/ai", headers=AUTH).json
        policy["settings"]["soft_limits"] = dict(jobs=1, audio_seconds=None, tokens=None)
        saved = client.put("/api/team/ai", headers=WRITE_AUTH, json=policy)
        assert saved.status_code == 200, saved.get_data(as_text=True)
        body = saved.json
        assert body["soft_limits"]["status"] == "reached"
        assert body["soft_limits"]["items"]["jobs"]["remaining"] == 0
        assert body["soft_limits"]["items"]["jobs"]["percent"] == 100.0
        warning = "Soft usage cap reached for 30-day jobs: 1 of 1 used."
        assert any(warning in item for item in body["warnings"])
        assert any("Work is not blocked by this soft cap" in item for item in body["warnings"])

        usage = client.get("/api/ai/usage", headers=AUTH).json
        assert usage["warnings"] == body["warnings"]
        assert usage["soft_limits"]["status"] == "reached"

        second = queue_script(client)
        job_response = wait_script(client, second, "ready")
        assert job_response["job"]["state"] == "ready"
        assert any("Soft usage cap reached" in item for item in job_response["warnings"])
        assert client.get("/api/ai/usage", headers=AUTH).json["totals"]["jobs"] == 2

        used_tokens = client.get("/api/ai/usage", headers=AUTH).json["soft_limits"]["used"]["tokens"]
        approaching = max(used_tokens + 1, math.ceil(used_tokens / 0.85))
        policy = client.get("/api/team/ai", headers=AUTH).json
        policy["settings"]["soft_limits"] = dict(jobs=None, audio_seconds=None, tokens=approaching)
        warned = client.put("/api/team/ai", headers=WRITE_AUTH, json=policy)
        assert warned.status_code == 200, warned.get_data(as_text=True)
        assert warned.json["soft_limits"]["status"] == "warning"
        assert any("Approaching soft usage cap for 30-day tokens" in item for item in warned.json["warnings"])

        monkeypatch.setenv("CUEPORCH_AI_SOFT_JOBS", "1")
        policy = client.get("/api/team/ai", headers=AUTH).json
        policy["settings"]["soft_limits"] = dict(jobs=None, audio_seconds=None, tokens=None)
        env_used = client.put("/api/team/ai", headers=WRITE_AUTH, json=policy)
        assert env_used.status_code == 200, env_used.get_data(as_text=True)
        assert env_used.json["settings"]["soft_limits"] == dict(jobs=None, audio_seconds=None, tokens=None)
        assert env_used.json["soft_limits"]["limits"] == dict(jobs=1, audio_seconds=None, tokens=None)
        assert env_used.json["soft_limits"]["status"] == "reached"
        assert any("Soft usage cap reached for 30-day jobs: 2 of 1 used" in item
                   for item in env_used.json["warnings"])

        policy = client.get("/api/team/ai", headers=AUTH).json
        policy["settings"]["soft_limits"] = dict(jobs=100, audio_seconds=None, tokens=None)
        overridden = client.put("/api/team/ai", headers=WRITE_AUTH, json=policy)
        assert overridden.status_code == 200, overridden.get_data(as_text=True)
        assert overridden.json["soft_limits"]["limits"]["jobs"] == 100
        assert overridden.json["soft_limits"]["status"] == "ok"
        assert overridden.json["warnings"] == []

        legacy_payload = client.get("/api/team/ai", headers=AUTH).json
        legacy_payload["settings"].pop("soft_limits")
        preserved = client.put("/api/team/ai", headers=WRITE_AUTH, json=legacy_payload)
        assert preserved.status_code == 200, preserved.get_data(as_text=True)
        assert preserved.json["settings"]["soft_limits"]["jobs"] == 100

        invalid = client.get("/api/team/ai", headers=AUTH).json
        for bad_limits in (
            dict(jobs=-1, audio_seconds=None, tokens=None),
            dict(jobs=1.5, audio_seconds=None, tokens=None),
            dict(jobs="1", audio_seconds=None, tokens=None),
            dict(jobs=1, audio_seconds=None),
        ):
            invalid["settings"]["soft_limits"] = bad_limits
            rejected = client.put("/api/team/ai", headers=WRITE_AUTH, json=invalid)
            assert rejected.status_code == 400, rejected.get_data(as_text=True)
    finally:
        stop_app(app)


def test_studio_voice_sessions_are_ledgered(tmp_path, monkeypatch):
    app, root, database = make_workspace(tmp_path, monkeypatch)
    try:
        worker = (
            "import json, sys\n"
            "out = sys.stdout\n"
            "out.write(json.dumps({'type': 'ready'}) + '\\n'); out.flush()\n"
            "while True:\n"
            "    block = sys.stdin.buffer.read(16000)\n"
            "    if not block: break\n"
            "    out.write(json.dumps({'type': 'cue', 'event': {'seq': 1, 'committed_delta': 'hello'}}) + '\\n')\n"
            "    out.flush()\n"
        )
        monkeypatch.setattr(studio_voice, "live_runtime", lambda language: (
            [sys.executable, "-c", worker], os.environ.copy()
        ))
        client = app.test_client()
        started = client.post("/api/studio/teleprompter/voice", headers=AUTH)
        assert started.status_code == 201, started.get_data(as_text=True)
        session = started.json["session"]
        headers = AUTH | {"Content-Type": "application/octet-stream"}
        deadline = monotonic() + 10
        sent_count = 0
        body = {}
        while monotonic() < deadline:
            sent = client.post(f"/api/studio/teleprompter/voice/{session}", headers=headers,
                               data=b"\x00" * studio_voice.PCM_BYTES)
            assert sent.status_code == 200, sent.get_data(as_text=True)
            sent_count += 1
            body = sent.json
            if body.get("state") == "listening" and body.get("lines"):
                break
            sleep(0.1)
        else:
            raise AssertionError("The fixture voice session never returned a cue.")
        assert body["lines"][0]["text"] == "hello"
        stopped = client.delete(f"/api/studio/teleprompter/voice/{session}", headers=AUTH)
        assert stopped.status_code == 204
        deadline = monotonic() + 10
        row = None
        while monotonic() < deadline:
            with sqlite3.connect(database) as con:
                con.row_factory = sqlite3.Row
                found = con.execute("SELECT * FROM ai_usage_ledger WHERE job_id=?", (session,)).fetchone()
            if found and found["status"] != "listening":
                row = dict(found)
                break
            sleep(0.1)
        assert row is not None, "The studio voice session was not recorded."
        assert row["feature"] == "studio_voice", row
        assert row["status"] == "completed", row
        assert row["backend_kind"] == "local" and row["backend_provider"] == "TextFlowKit", row
        assert row["audio_seconds"] == round(sent_count * 0.5, 3), row
        assert row["tokens"] > 0 and row["cues"] >= 1 and row["duration_seconds"] >= 0, row
        assert row["actor"] == "operator", row
    finally:
        stop_app(app)
