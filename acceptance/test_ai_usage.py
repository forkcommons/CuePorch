"""Exercise AI accounting through the Owner surface and real Studio queue."""

import csv
import json
import sqlite3
from time import monotonic, sleep, time

import ai_usage
from institution import create_app
import local_model


def test_capacity_counts_completed_retries_and_persists_through_restart(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps(dict(schema=1, institution="station", works=[])), encoding="utf8")
    database = tmp_path / "workspace.sqlite"
    operator = "local-test-operator-credential"
    headers = {"Authorization": "Bearer " + operator}
    write_headers = headers | {"X-CuePorch-Team": "1"}
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", "fixture-first:latest")

    def start():
        return create_app(root, database, operator, "station")

    def stop(app):
        for name, closer in app.extensions.items():
            if name.startswith("stop_") and callable(closer):
                closer()

    settings_path = "/api/team/ai"
    scripts_path = "/api/studio/scripts"
    brief = dict(brief="Announce the festival.", template="", tone="Direct", length="Short", mode="fresh")

    def queue(client):
        result = client.post(scripts_path, headers=headers, json=brief)
        assert result.status_code == 200, result.get_data(as_text=True)
        return result.json["job"]["id"]

    def wait_for_state(client, job, state):
        deadline = monotonic() + 12
        while monotonic() < deadline:
            current = client.get(scripts_path, headers=headers).json["job"]
            if current["id"] == job and current["state"] == state:
                return
            sleep(0.1)
        raise AssertionError(f"Expected {job} to reach {state}; observed {current}")

    def failed_generation(prompt, schema, stopping=None):
        raise local_model.ModelError("Test runtime failure.")

    app = start()
    try:
        client = app.test_client()
        assert client.get(settings_path).status_code == 403
        policy = client.get(settings_path, headers=headers).json
        assert policy["usage"] == dict(limit=None, completed=0, backends=[])
        policy["settings"]["result_limit"] = 1
        assert client.put(settings_path, headers=write_headers, json=policy).status_code == 200
        monkeypatch.setattr(local_model, "generate", failed_generation)
        failed = queue(client)
        wait_for_state(client, failed, "failed")
        assert client.get(settings_path, headers=headers).json["usage"]["completed"] == 0

        monkeypatch.setattr(local_model, "generate",
                            lambda prompt, schema, stopping=None: {"script": "Join us on Saturday."})
        completed = queue(client)
        wait_for_state(client, completed, "ready")
        blocked = client.post(scripts_path, headers=headers, json=brief)
        assert blocked.status_code == 403
        assert "30-day AI result limit" in blocked.get_data(as_text=True)
    finally:
        stop(app)

    monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", "fixture-next:latest")
    app = start()
    try:
        client = app.test_client()
        usage = client.get(settings_path, headers=headers).json["usage"]
        assert usage == dict(limit=1, completed=1, backends=[dict(backend="Ollama", model="fixture-first:latest",
                                                                completed=1)])
        report = client.get(settings_path + "/usage", headers=headers)
        assert report.status_code == 200, report.get_data(as_text=True)
        rows = {row["job_id"]: row for row in csv.DictReader(report.get_data(as_text=True).splitlines())}
        assert rows[failed]["status"] == "failed" and not rows[failed]["completed_at_utc"]
        assert rows[completed]["status"] == "ready" and rows[completed]["model"] == "fixture-first:latest"
        assert rows[completed]["completed_at_utc"]

        with sqlite3.connect(database) as con:
            con.execute("UPDATE team_ai_result SET completed=? WHERE id=?", (time() - ai_usage.WINDOW - 1, completed))
        next_job = queue(client)
        wait_for_state(client, next_job, "ready")
        assert client.get(settings_path, headers=headers).json["usage"]["backends"] == [
            dict(backend="Ollama", model="fixture-next:latest", completed=1)
        ]
    finally:
        stop(app)
