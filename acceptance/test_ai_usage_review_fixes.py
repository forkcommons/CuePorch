"""Focused regressions for the M2c AI usage review findings."""

from contextlib import contextmanager, nullcontext
import csv
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from types import SimpleNamespace
import uuid

import pytest
from filelock import FileLock, Timeout as LockTimeout
from flask import Flask

import ai_usage
import caption_adapter
import event_captions
import event_landing_translation
import event_program
import event_replay_captions
import event_series_pages
import event_series_translation
import file_link_media
import institution
import library_ai_drafts
import library_ai_dubbing
import library_ai_highlights
import library_actions
import library_audio
import library_caption_jobs
import library_file_links
import library_registration
import library_timeline
import local_model
import media_tools
import studio_scripts
import studio_voice
import team_ai_policy
import timeline_jobs
from catalog import video_version_key
from demo_source import build_server
from institution import create_app
from test_ai_usage_ledger import (
    AUTH,
    OPERATOR,
    TRANSCRIPT,
    VTT,
    WRITE_AUTH,
    clean_environment,
    stop_app,
)
from vimeo_transfer import Source, migrate


@contextmanager
def db_tx(database, *, write=True):
    if write:
        local_model.check_worker_write()
    con = sqlite3.connect(database, timeout=30)
    con.row_factory = sqlite3.Row
    frame = local_model.begin_publications() if write else None
    try:
        con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield con
        if write:
            with local_model.worker_publication():
                local_model.check_worker_write()
                con.commit()
                local_model.commit_publications(frame)
        else:
            con.commit()
    except BaseException:
        con.rollback()
        if frame is not None:
            local_model.abort_publications(frame)
        raise
    finally:
        con.close()


def tx_factory(database):
    def tx(*, write=True):
        return db_tx(database, write=write)

    return tx


def workspace_without_workers(tmp_path, monkeypatch, works=None):
    clean_environment(monkeypatch)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(schema=1, institution="station", works=works or [])), encoding="utf8"
    )
    database = tmp_path / "workspace.sqlite"
    captured = {}

    def start_worker(app, lock_path, label, process, *, ready=None, stopping=None):
        captured[label] = process
        return lambda: None

    monkeypatch.setattr(local_model, "start_worker", start_worker)
    monkeypatch.setattr(institution.library_caption_jobs, "start", lambda *args, **kwargs: (lambda: None))
    monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: (lambda: None))
    monkeypatch.setattr(event_replay_captions.ReplayCaptionJobs, "scan", lambda self: None)
    monkeypatch.setattr(event_captions.LiveCaptionJobs, "scan", lambda self: None)
    app = create_app(root, database, OPERATOR, "station")
    return app, root, database, captured, tx_factory(database)


def media_work(root, uid="review-work", *, add_caption=True, media_language="en", source_language="en"):
    media = b"review fixture media"
    digest = hashlib.sha256(media).hexdigest()
    (root / "objects" / digest).write_bytes(media)
    files = [dict(role="playback", format="mp4", sha256=digest, bytes=len(media))]
    if media_language is not None:
        files[0]["language"] = media_language
    if add_caption:
        caption = b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nWelcome to the fixture.\n"
        caption_digest = hashlib.sha256(caption).hexdigest()
        (root / "objects" / caption_digest).write_bytes(caption)
        files.append(dict(role="caption", format="vtt", sha256=caption_digest, bytes=len(caption),
                          language="en"))
    return dict(id=uid, title="Review fixture", source_language=source_language, files=files)


def write_manifest(root, works):
    (root / "manifest.json").write_text(
        json.dumps(dict(schema=1, institution="station", works=works)), encoding="utf8"
    )


def assert_sanitized_ready(response, *, label, forbidden=()):
    assert response.status_code == 503
    workers = response.json["unhealthy_workers"]
    assert [item["label"] for item in workers] == [label]
    worker = workers[0]
    assert set(worker) == {"label", "state", "stopped", "lock_held"}
    assert worker["state"] == "abandoned"
    assert worker["stopped"] is False
    assert worker["lock_held"] is True
    body = response.get_data(as_text=True)
    for text in ("lock_path", "detail", ".lock", "did not stop", *forbidden):
        assert text not in body


def insert_action(con, uid, step, payload=None, *, status="eligible", decision="automatic"):
    con.execute(
        "INSERT INTO action VALUES(?,?,?,?,?,?,?)",
        (uid, step, json.dumps(payload or {}, sort_keys=True), status, decision, None, time()),
    )


def seed_highlight_rendering(database, root, uid):
    work = media_work(root, uid + "-work")
    write_manifest(root, [work])
    caption_digest = next(item["sha256"] for item in work["files"] if item["role"] == "caption")
    with db_tx(database) as con:
        insert_action(con, uid, "ai_highlights", {"work": work["id"]})
        con.execute(
            """INSERT INTO library_ai_draft(id,work,version,step,source_language,source_digest,
                baseline,apply_now,requested_by,requested_member,created,state,result,error,prompt,
                highlight_context) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, work["id"], video_version_key(work), "ai_highlights", "en", caption_digest, "", 1,
             "operator", None, 100.0, "rendering",
             json.dumps({"clips": [{"start": 0, "end": 2000}], "duration": 2000}),
             None, "Best moment", json.dumps({"sample_frames": False})),
        )
        ai_usage.record(con, uid, "ai_highlights", ("Ollama", "fixture-local:latest"),
                        status="rendering", work=work["id"], language="en", cues=2,
                        started_at=100.0, ended_at=105.0, duration_seconds=5.0,
                        audio_seconds=2.0, tokens=20, actor="operator",
                        metadata={"queued_at": 100.0, "captured": "generation"})
    return work


def ledger_rows(database, *, feature=None, work=None):
    query = "SELECT * FROM ai_usage_ledger"
    clauses, params = [], []
    if feature is not None:
        clauses.append("feature=?")
        params.append(feature)
    if work is not None:
        clauses.append("work_id=?")
        params.append(work)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY id"
    with sqlite3.connect(database) as con:
        con.row_factory = sqlite3.Row
        return [dict(row) for row in con.execute(query, params)]


def wait_ledger_row(database, job_id, status=None, timeout=10):
    deadline = monotonic() + timeout
    row = None
    while monotonic() < deadline:
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            found = con.execute("SELECT * FROM ai_usage_ledger WHERE job_id=?", (job_id,)).fetchone()
        row = dict(found) if found else None
        if row and (status is None or row["status"] == status):
            return row
        sleep(0.01)
    raise AssertionError(f"Ledger row {job_id} did not reach {status or 'any status'}: {row}")


def wait_voice_ledger(database, session, timeout=10):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            row = con.execute("SELECT * FROM ai_usage_ledger WHERE job_id=?", (session,)).fetchone()
        if row and row["status"] != "listening":
            return dict(row)
        sleep(0.05)
    raise AssertionError(f"Voice session {session} was not finalized.")


def create_live_event(client, slug):
    opens = datetime.now(timezone.utc) + timedelta(hours=1)
    response = client.post(
        "/api/live-events",
        headers=AUTH,
        json={
            "title": "Review event",
            "description": "A review fixture.",
            "schedule": {
                "start": opens.strftime("%Y-%m-%dT%H:%M"),
                "end": (opens + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"),
                "repeat": "none",
                "timezone": "UTC",
            },
            "visibility": "public",
            "type": "live",
            "latency": "standard",
            "save_replay": True,
            "slug": slug,
        },
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    event = response.json
    return event["id"], event["occurrences"][0]["id"]


def test_dubbing_discard_preserves_completed_ledger_and_cancels_active_attempt(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        work = media_work(root)
        write_manifest(root, [work])
        version = video_version_key(work)
        caption_digest = next(item["sha256"] for item in work["files"] if item["role"] == "caption")
        monkeypatch.setattr(library_ai_dubbing, "configured_engine", lambda: "sapi")
        monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [
            dict(id="fixture-voice", label="Fixture Voice", language="en")
        ])
        now = time()
        with db_tx(database) as con:
            for job_id, state, created in (
                ("dub-draft", "draft", now - 120),
                ("dub-running", "running", now - 90),
                ("dub-queued", "queued", now - 60),
            ):
                insert_action(con, job_id, "ai_dubbing", {"work": work["id"], "state": state})
                con.execute(
                    """INSERT INTO library_ai_draft(id,work,version,step,source_language,source_digest,
                        baseline,apply_now,requested_by,requested_member,created,state,result,error,prompt)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (job_id, work["id"], version, "ai_dubbing", "en", caption_digest, "", 0, "operator",
                     None, created, state, json.dumps({"voice": "Fixture Voice"}) if state == "draft" else None,
                     None, "fixture-voice"),
                )
            ai_usage.record(con, "dub-draft", "ai_dubbing", ("Windows Speech", "Fixture Voice"),
                            status="draft", work=work["id"], language="en", cues=2,
                            started_at=now - 110, ended_at=now - 100, duration_seconds=10.0,
                            audio_seconds=4.0, tokens=15, actor="operator",
                            metadata={"voice": "Fixture Voice", "backend": "Windows Speech"})
            ai_usage.record(con, "dub-running", "ai_dubbing", ("Windows Speech", "Fixture Voice"),
                            status="running", work=work["id"], language="en", cues=1,
                            started_at=now - 20, ended_at=now - 18, duration_seconds=7.5,
                            audio_seconds=3.25, tokens=9, actor="operator")
            draft_before = dict(con.execute("SELECT * FROM ai_usage_ledger WHERE job_id='dub-draft'").fetchone())
        client = app.test_client()

        discarded = client.delete(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(step="ai_dubbing", id="dub-draft", version=version),
        )
        assert discarded.status_code == 200, discarded.get_data(as_text=True)
        cancelled_running = client.delete(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(step="ai_dubbing", id="dub-running", version=version),
        )
        assert cancelled_running.status_code == 200, cancelled_running.get_data(as_text=True)
        cancelled_queued = client.delete(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(step="ai_dubbing", id="dub-queued", version=version),
        )
        assert cancelled_queued.status_code == 200, cancelled_queued.get_data(as_text=True)

        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute("SELECT * FROM library_ai_draft WHERE id='dub-draft'").fetchone())
            action = con.execute("SELECT * FROM action WHERE id='dub-draft'").fetchone()
            draft_after = dict(con.execute("SELECT * FROM ai_usage_ledger WHERE job_id='dub-draft'").fetchone())
            result = con.execute("SELECT * FROM team_ai_result WHERE id='dub-draft'").fetchone()
            running = dict(con.execute("SELECT * FROM ai_usage_ledger WHERE job_id='dub-running'").fetchone())
            queued = dict(con.execute("SELECT * FROM ai_usage_ledger WHERE job_id='dub-queued'").fetchone())
        assert draft["state"] == "discarded" and draft["result"] is None
        assert action["status"] == "rejected" and action["decision"] == "discarded"
        assert draft_after == draft_before
        assert result is not None
        assert running["status"] == "cancelled" and running["error"] == "Cancelled by the workspace."
        assert running["backend_provider"] == "Windows Speech" and running["backend_model"] == "Fixture Voice"
        assert running["started_at"] == pytest.approx(now - 20, abs=1e-6)
        assert running["ended_at"] >= now
        assert running["duration_seconds"] == pytest.approx(
            running["ended_at"] - running["started_at"], abs=1e-6
        )
        assert running["duration_seconds"] >= 19.9
        assert running["audio_seconds"] == pytest.approx(3.25) and running["tokens"] == 9
        assert queued["status"] == "cancelled" and queued["duration_seconds"] == 0
        assert queued["started_at"] > now - 60
        assert json.loads(queued["metadata"])["queued_at"] == pytest.approx(now - 60, abs=1e-6)

        source = Path(__file__).resolve().parents[1]
        for relative in ("ui/video_languages.ts", "static/ui/video_languages.js"):
            text = (source / relative).read_text(encoding="utf8")
            assert "Discard dub" in text and "Dubbed audio discarded." in text
    finally:
        stop_app(app)


def test_dubbing_active_cancellation_tracks_real_running_execution(tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    render_started = Event()
    stopping = Event()
    worker = None
    try:
        work = media_work(root, "dub-live-cancel")
        write_manifest(root, [work])
        version = video_version_key(work)
        monkeypatch.setattr(library_ai_dubbing, "configured_engine", lambda: "sapi")
        monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [
            dict(id="fixture-voice", label="Fixture Voice", language="en")
        ])
        client = app.test_client()
        queued = client.post(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(version=version, step="ai_dubbing", source_language="en",
                      voice="fixture-voice", revision="", apply=False),
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"]["ai_dubbing"]["id"]
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            queued_draft = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)
            ).fetchone())
        assert queued_draft["state"] == "queued"
        assert ledger_rows(database, feature="ai_dubbing") == []

        observed = {}

        def blocking_render(root_arg, work_arg, job_arg, scratch, cancellation):
            observed["started"] = time()
            render_started.set()
            while not cancellation.is_set():
                sleep(0.01)
            raise InterruptedError("Dubbing was interrupted.")

        monkeypatch.setattr(library_ai_dubbing, "render", blocking_render)
        worker = Thread(target=captured["CuePorch video draft worker"], args=(stopping,), daemon=True)
        worker.start()
        deadline = monotonic() + 10
        rows = []
        while monotonic() < deadline:
            rows = ledger_rows(database, feature="ai_dubbing")
            if rows and rows[0]["status"] == "running" and render_started.is_set():
                break
            sleep(0.01)
        assert worker.is_alive()
        assert render_started.is_set()
        assert len(rows) == 1
        running = rows[0]
        assert running["job_id"] == job_id and running["status"] == "running"
        assert running["started_at"] <= observed["started"] + 0.01
        assert observed["started"] - running["started_at"] < 5.0
        assert running["backend_provider"] == "Windows Speech"
        assert running["backend_model"] == "Fixture Voice"
        assert running["audio_seconds"] == pytest.approx(2.0)
        assert running["tokens"] > 0
        assert json.loads(running["metadata"])["queued_at"] == pytest.approx(queued_draft["created"], abs=1e-6)

        sleep(0.05)
        cancel_requested = time()
        response = client.delete(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(step="ai_dubbing", id=job_id, version=version),
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        worker.join(timeout=10)
        assert not worker.is_alive()

        rows = ledger_rows(database, feature="ai_dubbing")
        assert len(rows) == 1
        row = rows[0]
        assert row["job_id"] == job_id and row["status"] == "cancelled"
        assert row["error"] == "Cancelled by the workspace."
        assert row["started_at"] == pytest.approx(running["started_at"], abs=1e-9)
        assert row["ended_at"] >= cancel_requested
        assert row["duration_seconds"] == pytest.approx(row["ended_at"] - row["started_at"], abs=1e-6)
        assert row["duration_seconds"] >= 0.04
        assert row["backend_provider"] == "Windows Speech" and row["backend_model"] == "Fixture Voice"
        assert row["audio_seconds"] == pytest.approx(2.0)
        assert row["tokens"] == running["tokens"] and row["tokens"] > 0
        assert json.loads(row["metadata"])["queued_at"] == pytest.approx(queued_draft["created"], abs=1e-6)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            final_draft = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)
            ).fetchone())
            gate = dict(con.execute("SELECT * FROM action WHERE id=?", (job_id,)).fetchone())
            result = con.execute("SELECT * FROM team_ai_result WHERE id=?", (job_id,)).fetchone()
        assert final_draft["state"] == "cancelled" and final_draft["result"] is None
        assert gate["status"] == "rejected" and gate["decision"] == "reject"
        assert result is None
    finally:
        stopping.set()
        if worker is not None:
            worker.join(timeout=10)
        render_started.clear()
        stop_app(app)


def test_dubbing_graceful_shutdown_excludes_downtime_and_resumes_cleanly(tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    clock = [100.0]
    monkeypatch.setattr(library_ai_drafts, "time", SimpleNamespace(time=lambda: clock[0]))
    stopping = Event()
    restart_stopping = Event()
    first_started = Event()
    second_started = Event()
    second_release = Event()
    calls = 0
    workers = []
    try:
        work = media_work(root, "dub-graceful")
        write_manifest(root, [work])
        version = video_version_key(work)
        monkeypatch.setattr(library_ai_dubbing, "configured_engine", lambda: "sapi")
        monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [
            dict(id="fixture-voice", label="Fixture Voice", language="en")
        ])
        client = app.test_client()
        queued = client.post(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(version=version, step="ai_dubbing", source_language="en",
                      voice="fixture-voice", revision="", apply=False),
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"]["ai_dubbing"]["id"]

        def render(root_arg, work_arg, job_arg, scratch, cancellation):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_started.set()
                while not cancellation.is_set():
                    sleep(0.005)
                raise InterruptedError("Dubbing was interrupted by shutdown.")
            second_started.set()
            assert second_release.wait(10)
            source, rendition = scratch / "dub.wav", scratch / "dub.mp4"
            source.write_bytes(b"fixture-dub-wav")
            rendition.write_bytes(b"fixture-dub-mp4")
            return dict(
                source=dict(sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                            bytes=source.stat().st_size, format="wav"),
                rendition=dict(sha256=hashlib.sha256(rendition.read_bytes()).hexdigest(),
                               bytes=rendition.stat().st_size, format="mp4"),
                voice="Fixture Voice", backend="Windows Speech", cues=2,
            )

        monkeypatch.setattr(library_ai_dubbing, "render", render)
        worker_process = captured["CuePorch video draft worker"]
        first = Thread(target=worker_process, args=(stopping,), daemon=True)
        workers.append(first)
        first.start()
        assert first_started.wait(10)
        deadline = monotonic() + 10
        rows = []
        while monotonic() < deadline:
            rows = ledger_rows(database, feature="ai_dubbing")
            if rows and rows[0]["status"] == "running":
                break
            sleep(0.01)
        assert len(rows) == 1 and rows[0]["status"] == "running"

        clock[0] = 100.25
        stopping.set()
        first.join(timeout=10)
        assert not first.is_alive()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            paused = dict(con.execute("SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
        rows = ledger_rows(database, feature="ai_dubbing")
        assert len(rows) == 1
        interrupted = rows[0]
        assert paused["state"] == "queued"
        assert interrupted["status"] == "queued" and interrupted["error"] is None
        assert interrupted["started_at"] == pytest.approx(100.0)
        assert interrupted["ended_at"] == pytest.approx(100.25)
        assert interrupted["duration_seconds"] == pytest.approx(0.25)
        assert interrupted["audio_seconds"] == pytest.approx(2.0)
        assert interrupted["tokens"] > 0
        assert interrupted["backend_provider"] == "Windows Speech"
        assert interrupted["backend_model"] == "Fixture Voice"

        clock[0] = 102.55
        second = Thread(target=worker_process, args=(restart_stopping,), daemon=True)
        workers.append(second)
        second.start()
        assert second_started.wait(10)
        deadline = monotonic() + 10
        while monotonic() < deadline:
            rows = ledger_rows(database, feature="ai_dubbing")
            if rows and rows[0]["status"] == "running":
                break
            sleep(0.01)
        resumed = rows[0]
        assert resumed["status"] == "running"
        assert resumed["started_at"] == pytest.approx(100.0)
        assert resumed["ended_at"] == pytest.approx(102.55)
        assert resumed["duration_seconds"] == pytest.approx(0.25)

        clock[0] = 102.70
        second_release.set()
        second.join(timeout=10)
        assert not second.is_alive()
        rows = ledger_rows(database, feature="ai_dubbing")
        assert len(rows) == 1
        finished = rows[0]
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute("SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (job_id,)).fetchone())
        assert draft["state"] == "draft" and json.loads(draft["result"])["cues"] == 2
        assert finished["status"] == "draft" and finished["error"] is None
        assert finished["started_at"] == pytest.approx(100.0)
        assert finished["ended_at"] == pytest.approx(102.70)
        assert finished["duration_seconds"] == pytest.approx(0.40)
        assert finished["duration_seconds"] < 1.0
        assert finished["audio_seconds"] == pytest.approx(2.0)
        assert finished["tokens"] > interrupted["tokens"]
        assert finished["cues"] == 2
        assert finished["backend_provider"] == "Windows Speech"
        assert finished["backend_model"] == "Fixture Voice"
        assert json.loads(finished["metadata"]) == {
            "queued_at": 100.0, "voice": "Fixture Voice", "backend": "Windows Speech",
        }
        assert result["backend"] == "Windows Speech" and result["model"] == "Fixture Voice"
    finally:
        stopping.set()
        restart_stopping.set()
        second_release.set()
        for worker in workers:
            worker.join(timeout=10)
        stop_app(app)


def test_auto_caption_attempts_are_distinct_with_stable_result_and_actor(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        work = media_work(root, "auto-work", add_caption=False, media_language=None)
        media_digest = next(item["sha256"] for item in work["files"] if item["role"] == "playback")
        stable = f"auto-caption-{work['id']}-{media_digest}"
        attempts = 0

        def transcribe(collection, media, language=None, stopping=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise caption_adapter.CaptionError("Fixture auto-caption failure.")
            return VTT, TRANSCRIPT

        monkeypatch.setattr(caption_adapter, "transcribe_caption", transcribe)
        with db_tx(database) as con:
            con.execute("INSERT INTO team_member VALUES(?,?,?,?,?,?,NULL)",
                        ("member-1", "member@example.com", "Member One", "owner", "fixture-hash", time()))
        institution.auto_caption_work(tx, work, root, actor="team:member-1", member="member-1")
        institution.auto_caption_work(tx, work, root, actor="team:member-1", member="member-1")
        rows = ledger_rows(database, feature="auto_caption", work=work["id"])
        assert len(rows) == 2
        assert {row["status"] for row in rows} == {"failed", "completed"}
        assert len({row["job_id"] for row in rows}) == 2
        assert all(row["job_id"].startswith(stable + "-") for row in rows)
        assert all(row["actor"] == "team:member-1" and row["member_id"] == "member-1" for row in rows)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            results = con.execute(
                "SELECT * FROM team_ai_result WHERE workflow='auto_caption' AND work=?", (work["id"],)
            ).fetchall()
        assert len(results) == 1 and results[0]["id"] == stable

        monkeypatch.setattr(caption_adapter, "transcribe_caption", lambda *args, **kwargs: (VTT, TRANSCRIPT))
        derived = media_work(root, "derived-work", add_caption=False, media_language=None)
        with db_tx(database) as con:
            con.execute("INSERT INTO team_owned_work VALUES(?,?)", (derived["id"], "owned-member"))
        institution.auto_caption_work(tx, derived, root)
        derived_row = ledger_rows(database, feature="auto_caption", work=derived["id"])[-1]
        assert derived_row["actor"] == "team:owned-member" and derived_row["member_id"] == "owned-member"

        creator = media_work(root, "creator-work", add_caption=False, media_language=None)
        institution.auto_caption_work(tx, creator, root, actor="creator", member=None)
        creator_row = ledger_rows(database, feature="auto_caption", work=creator["id"])[-1]
        assert creator_row["actor"] == "creator" and creator_row["member_id"] is None

        with db_tx(database) as con:
            ai_usage.record(con, "auto-caption-dedup-1", "auto_caption", ("TextFlowKit", "fixture"),
                            status="completed", work="dedup", started_at=10, ended_at=11,
                            result_id="auto-caption-dedup")
            ai_usage.record(con, "auto-caption-dedup-2", "auto_caption", ("TextFlowKit", "fixture"),
                            status="completed", work="dedup", started_at=12, ended_at=13,
                            result_id="auto-caption-dedup")
            results = con.execute(
                "SELECT count(*) FROM team_ai_result WHERE id='auto-caption-dedup'"
            ).fetchone()[0]
        assert results == 1
        assert len(ledger_rows(database, feature="auto_caption", work="dedup")) == 2
    finally:
        stop_app(app)


def test_highlight_lifecycle_supersedes_drafts_tracks_rendering_and_preserves_saved_metrics(
        tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        work = media_work(root, "highlight-work")
        write_manifest(root, [work])
        version = video_version_key(work)
        caption_digest = next(item["sha256"] for item in work["files"] if item["role"] == "caption")
        now = time()
        monkeypatch.setattr(local_model, "runtime", lambda: ("http://127.0.0.1:11434", "fixture-local:latest"))
        monkeypatch.setattr(library_ai_highlights, "review", lambda root, work, candidate: {
            "clips": [{"start": 0, "end": 2000}], "duration": 2000,
        })
        monkeypatch.setattr(library_ai_highlights, "stage", lambda *args: ("reel-fixture", {"schema": 1}, 2500))
        monkeypatch.setattr(library_ai_highlights, "save", lambda *args, **kwargs: None)
        monkeypatch.setattr(library_ai_drafts, "timed_attachments", lambda *args, **kwargs: ())
        stale_result = json.dumps({"clips": [{"first": 1, "last": 1}], "duration": 2000})
        with db_tx(database) as con:
            insert_action(con, "highlight-old", "ai_highlights", {"work": work["id"]})
            con.execute(
                """INSERT INTO library_ai_draft(id,work,version,step,source_language,source_digest,
                    baseline,apply_now,requested_by,requested_member,created,state,result,error,prompt,
                    highlight_context) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("highlight-old", work["id"], version, "ai_highlights", "en", caption_digest, "", 0,
                 "operator", None, now - 60, "draft", stale_result, None, "Old highlight",
                 json.dumps({"sample_frames": False})),
            )
            ai_usage.record(con, "highlight-old", "ai_highlights", ("Ollama", "fixture-local:latest"),
                            status="draft", work=work["id"], language="en", cues=1,
                            started_at=now - 60, ended_at=now - 55, duration_seconds=5.0,
                            audio_seconds=2.0, tokens=20, actor="operator")
        client = app.test_client()
        queued = client.post(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(version=version, step="ai_highlights", source_language="en",
                      prompt="Best moment", apply=False, sample_frames=False),
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        new_id = queued.json["jobs"]["ai_highlights"]["id"]
        with db_tx(database) as con:
            old = con.execute("SELECT * FROM library_ai_draft WHERE id='highlight-old'").fetchone()
            old_action = con.execute("SELECT * FROM action WHERE id='highlight-old'").fetchone()
            old_ledger = con.execute("SELECT * FROM ai_usage_ledger WHERE job_id='highlight-old'").fetchone()
            con.execute("UPDATE library_ai_draft SET state='draft',result=? WHERE id=?",
                        (json.dumps({"clips": [{"start": 0, "end": 2000}], "duration": 2000}), new_id))
            ai_usage.record(con, new_id, "ai_highlights", ("Ollama", "fixture-local:latest"),
                            status="draft", work=work["id"], language="en", cues=2,
                            started_at=now - 30, ended_at=now - 20, duration_seconds=12.5,
                            audio_seconds=4.0, tokens=50, actor="operator")
        assert old["state"] == "superseded" and old["error"] == "Superseded by a new highlight request."
        assert old["result"] is None
        assert old_action["status"] == "rejected" and old_action["decision"] == "superseded"
        assert old_ledger["status"] == "superseded"
        assert old_ledger["error"] == "Superseded by a new highlight request."

        reviewed = client.put(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(id=new_id, version=version, step="ai_highlights",
                      result={"clips": [{"start": 0, "end": 2000}]}),
        )
        assert reviewed.status_code == 200, reviewed.get_data(as_text=True)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            rendering = dict(con.execute("SELECT * FROM library_ai_draft WHERE id=?", (new_id,)).fetchone())
            rendering_ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_highlights'", (new_id,)
            ).fetchone())
        assert rendering["state"] == "rendering"
        assert rendering_ledger["status"] == "rendering" and rendering_ledger["error"] is None
        assert rendering_ledger["duration_seconds"] == pytest.approx(12.5)
        assert rendering_ledger["audio_seconds"] == pytest.approx(4.0)
        assert rendering_ledger["tokens"] == 50 and rendering_ledger["cues"] == 2

        clock = [now + 100.0]
        monkeypatch.setattr(library_ai_drafts, "time", SimpleNamespace(time=lambda: clock[0]))

        def finish_highlight_stage(*args):
            clock[0] = now + 105.0
            return "reel-fixture", {"schema": 1}, 2500

        monkeypatch.setattr(library_ai_highlights, "stage", finish_highlight_stage)
        captured["CuePorch video draft worker"](Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            saved = dict(con.execute("SELECT * FROM library_ai_draft WHERE id=?", (new_id,)).fetchone())
            saved_ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_highlights'", (new_id,)
            ).fetchone())
        assert saved["state"] == "saved"
        assert json.loads(saved["result"]) == dict(work="reel-fixture", title="Review fixture · Highlights",
                                                   duration=2500)
        assert saved_ledger["status"] == "saved"
        assert saved_ledger["audio_seconds"] == pytest.approx(4.0)
        assert saved_ledger["tokens"] == 50 and saved_ledger["cues"] == 2
        assert saved_ledger["started_at"] == pytest.approx(now - 30)
        assert saved_ledger["ended_at"] == pytest.approx(now + 105.0)
        assert saved_ledger["duration_seconds"] == pytest.approx(17.5)
        assert saved_ledger["backend_provider"] == "Ollama"
        assert saved_ledger["backend_model"] == "fixture-local:latest"
        assert saved_ledger["actor"] == "operator"
    finally:
        stop_app(app)


@pytest.mark.parametrize("error_type, expected_error", [
    (ValueError, "Fixture highlight render failed."),
    (RuntimeError, "The AI draft could not be completed."),
])
def test_highlight_render_failure_accumulates_duration_and_preserves_backend(
        tmp_path, monkeypatch, error_type, expected_error):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    clock = [200.0]
    monkeypatch.setattr(library_ai_drafts, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [])
    try:
        seed_highlight_rendering(database, root, "highlight-fail")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "ai_highlights")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
        assert ai_usage.generation_backend("ai_highlights") == ("Fixture Cloud", "fixture-cloud-model")

        def fail_stage(*args):
            clock[0] = 210.0
            raise error_type("Fixture highlight render failed.")

        monkeypatch.setattr(library_ai_highlights, "stage", fail_stage)
        captured["CuePorch video draft worker"](Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id='highlight-fail'"
            ).fetchone())
            usage = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id='highlight-fail'"
            ).fetchone())
            results = con.execute(
                "SELECT count(*) FROM team_ai_result WHERE id='highlight-fail'"
            ).fetchone()[0]
        assert draft["state"] == "failed" and draft["error"] == expected_error
        assert usage["status"] == "failed" and usage["error"] == expected_error
        assert usage["started_at"] == pytest.approx(100.0)
        assert usage["ended_at"] == pytest.approx(210.0)
        assert usage["duration_seconds"] == pytest.approx(15.0)
        assert usage["audio_seconds"] == pytest.approx(2.0)
        assert usage["tokens"] == 20 and usage["cues"] == 2
        assert usage["backend_kind"] == "local"
        assert usage["backend_provider"] == "Ollama"
        assert usage["backend_model"] == "fixture-local:latest"
        assert json.loads(usage["metadata"]) == {"queued_at": 100.0, "captured": "generation"}
        assert results == 0
    finally:
        stop_app(app)


def test_highlight_render_preserves_captured_backend_after_cloud_switch(tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    clock = [110.0]
    monkeypatch.setattr(library_ai_drafts, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [])
    try:
        work = seed_highlight_rendering(database, root, "highlight-backend")

        def stage(*args):
            clock[0] = 120.0
            return "reel-backend", {"schema": 1}, 2500

        monkeypatch.setattr(library_ai_highlights, "stage", stage)
        monkeypatch.setattr(library_ai_highlights, "save", lambda *args, **kwargs: None)
        monkeypatch.setattr(library_ai_drafts, "timed_attachments", lambda *args, **kwargs: ())
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "ai_highlights")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
        assert ai_usage.generation_backend("ai_highlights") == ("Fixture Cloud", "fixture-cloud-model")

        captured["CuePorch video draft worker"](Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id='highlight-backend'"
            ).fetchone())
            usage = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id='highlight-backend'"
            ).fetchone())
            result = dict(con.execute(
                "SELECT * FROM team_ai_result WHERE id='highlight-backend'"
            ).fetchone())
        assert draft["state"] == "saved"
        assert json.loads(draft["result"])["work"] == "reel-backend"
        assert usage["status"] == "saved" and usage["error"] is None
        assert usage["started_at"] == pytest.approx(100.0)
        assert usage["ended_at"] == pytest.approx(120.0)
        assert usage["duration_seconds"] == pytest.approx(15.0)
        assert usage["audio_seconds"] == pytest.approx(2.0)
        assert usage["tokens"] == 20 and usage["cues"] == 2
        assert usage["backend_kind"] == "local"
        assert usage["backend_provider"] == "Ollama"
        assert usage["backend_model"] == "fixture-local:latest"
        assert usage["work_id"] == work["id"] and usage["actor"] == "operator"
        assert json.loads(usage["metadata"]) == {"queued_at": 100.0, "captured": "generation"}
        assert result["backend"] == "Ollama" and result["model"] == "fixture-local:latest"
    finally:
        stop_app(app)


def test_highlight_render_shutdown_and_resume_finalizes_interrupted_windows(tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    clock = [110.0]
    monkeypatch.setattr(library_ai_drafts, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [])
    stopping_first = Event()
    stopping_second = Event()
    stopping_third = Event()
    first_started = Event()
    second_started = Event()
    third_started = Event()
    save_calls = []
    workers = []
    calls = 0
    try:
        seed_highlight_rendering(database, root, "highlight-shutdown")
        monkeypatch.setattr(library_ai_highlights, "save",
                            lambda *args, **kwargs: save_calls.append(args))
        monkeypatch.setattr(library_ai_drafts, "timed_attachments", lambda *args, **kwargs: ())

        def stage(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_started.set()
                while not stopping_first.wait(0.005):
                    pass
                raise InterruptedError("Fixture highlight render interrupted.")
            if calls == 2:
                second_started.set()
                assert stopping_second.wait(10)
                return "reel-late", {"schema": 1}, 2000
            third_started.set()
            return "reel-resumed", {"schema": 1}, 2000

        monkeypatch.setattr(library_ai_highlights, "stage", stage)
        worker_process = captured["CuePorch video draft worker"]

        first = Thread(target=worker_process, args=(stopping_first,), daemon=True)
        workers.append(first)
        first.start()
        assert first_started.wait(10)
        clock[0] = 112.5
        stopping_first.set()
        first.join(timeout=10)
        assert not first.is_alive()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id='highlight-shutdown'"
            ).fetchone())
        rows = ledger_rows(database, feature="ai_highlights")
        assert len(rows) == 1
        paused = rows[0]
        assert draft["state"] == "rendering"
        assert json.loads(draft["result"])["clips"] == [{"start": 0, "end": 2000}]
        assert paused["status"] == "queued" and paused["error"] is None
        assert paused["started_at"] == pytest.approx(100.0)
        assert paused["ended_at"] == pytest.approx(112.5)
        assert paused["duration_seconds"] == pytest.approx(7.5)
        assert paused["audio_seconds"] == pytest.approx(2.0)
        assert paused["tokens"] == 20 and paused["cues"] == 2
        assert paused["backend_kind"] == "local"
        assert paused["backend_provider"] == "Ollama"
        assert paused["backend_model"] == "fixture-local:latest"
        assert save_calls == []

        clock[0] = 200.0
        second = Thread(target=worker_process, args=(stopping_second,), daemon=True)
        workers.append(second)
        second.start()
        assert second_started.wait(10)
        resumed = ledger_rows(database, feature="ai_highlights")[0]
        assert resumed["status"] == "rendering"
        assert resumed["duration_seconds"] == pytest.approx(7.5)
        assert resumed["backend_kind"] == "local"
        assert resumed["backend_provider"] == "Ollama"
        assert resumed["backend_model"] == "fixture-local:latest"
        clock[0] = 205.0
        stopping_second.set()
        second.join(timeout=10)
        assert not second.is_alive()
        stopped = ledger_rows(database, feature="ai_highlights")[0]
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id='highlight-shutdown'"
            ).fetchone())
        assert draft["state"] == "rendering"
        assert stopped["status"] == "queued"
        assert stopped["ended_at"] == pytest.approx(205.0)
        assert stopped["duration_seconds"] == pytest.approx(12.5)
        assert stopped["backend_kind"] == "local"
        assert save_calls == []

        monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "ai_highlights")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
        clock[0] = 500.0
        third = Thread(target=worker_process, args=(stopping_third,), daemon=True)
        workers.append(third)
        third.start()
        assert third_started.wait(10)
        third.join(timeout=10)
        assert not third.is_alive()
        rows = ledger_rows(database, feature="ai_highlights")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id='highlight-shutdown'"
            ).fetchone())
            result = dict(con.execute(
                "SELECT * FROM team_ai_result WHERE id='highlight-shutdown'"
            ).fetchone())
        assert draft["state"] == "saved"
        assert json.loads(draft["result"]) == dict(
            work="reel-resumed", title="Review fixture · Highlights", duration=2000
        )
        assert len(rows) == 1
        saved = rows[0]
        assert saved["status"] == "saved" and saved["error"] is None
        assert saved["started_at"] == pytest.approx(100.0)
        assert saved["ended_at"] == pytest.approx(500.0)
        assert saved["duration_seconds"] == pytest.approx(12.5)
        assert saved["audio_seconds"] == pytest.approx(2.0)
        assert saved["tokens"] == 20 and saved["cues"] == 2
        assert saved["backend_kind"] == "local"
        assert saved["backend_provider"] == "Ollama"
        assert saved["backend_model"] == "fixture-local:latest"
        assert json.loads(saved["metadata"]) == {"queued_at": 100.0, "captured": "generation"}
        assert result["backend"] == "Ollama" and result["model"] == "fixture-local:latest"
        assert calls == 3 and len(save_calls) == 1
    finally:
        stopping_first.set()
        stopping_second.set()
        stopping_third.set()
        for worker in workers:
            worker.join(timeout=10)
        stop_app(app)


def test_replay_replacement_terminalizes_old_attempt(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        client = app.test_client()
        event, opens = create_live_event(client, "replay-replace")
        now = time()
        old_approval = f"replay-captions-{event}-{opens}-oldrev"
        with db_tx(database) as con:
            con.execute("INSERT OR REPLACE INTO live_occurrence VALUES(?,?,?,?,?)",
                        (event, opens, "", "", "replay"))
            insert_action(con, f"live-replay-{event}-{opens}", "replay",
                          {"event": event, "occurrence": opens})
            insert_action(con, old_approval, "caption",
                          {"event": event, "occurrence": opens, "artifact": "replay captions"})
            con.execute("INSERT INTO live_replay_captions VALUES(?,?,?,?,?,?,NULL)",
                        (event, opens, "en", "running", "oldrev", old_approval))
            ai_usage.record(con, old_approval, "replay_caption", ("TextFlowKit", "fixture-asr"),
                            status="running", event=event, language="en",
                            started_at=now - 5, ended_at=now - 4, duration_seconds=4.0, tokens=10)
        response = client.post(
            f"/api/live-events/{event}/{opens}/replay-captions",
            headers=AUTH,
            data={"revision": "oldrev", "language": "en",
                  "track": (io.BytesIO(VTT), "captions.vtt")},
            content_type="multipart/form-data",
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.json["state"] == "ready" and response.json["has_track"] is True
        assert response.json["revision"] != "oldrev"
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            old_action = dict(con.execute("SELECT * FROM action WHERE id=?", (old_approval,)).fetchone())
            old_ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='replay_caption'", (old_approval,)
            ).fetchone())
            record = dict(con.execute("SELECT * FROM live_replay_captions WHERE event=? AND opens=?",
                                      (event, opens)).fetchone())
            new_gate = con.execute("SELECT * FROM action WHERE id=?", (record["approval"],)).fetchone()
        assert old_action["status"] == "rejected" and old_action["decision"] == "superseded"
        assert old_ledger["status"] == "superseded"
        assert old_ledger["error"] == "Replaced by new replay captions."
        assert old_ledger["started_at"] == pytest.approx(now - 5, abs=1e-6)
        assert old_ledger["ended_at"] >= now
        assert old_ledger["duration_seconds"] == pytest.approx(
            old_ledger["ended_at"] - old_ledger["started_at"], abs=1e-6
        )
        assert old_ledger["duration_seconds"] >= 4.9
        assert old_ledger["tokens"] == 10
        assert old_ledger["backend_provider"] == "TextFlowKit" and old_ledger["backend_model"] == "fixture-asr"
        assert record["state"] == "ready" and record["approval"] != old_approval
        assert len(json.loads(record["cues"])) == 1
        assert new_gate is not None and new_gate["status"] == "eligible"
    finally:
        stop_app(app)


def test_replay_running_ai_replacement_closes_real_execution_without_duplicate_rows(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    transcribe_started = Event()
    release = Event()
    worker = None
    try:
        client = app.test_client()
        event, opens = create_live_event(client, "replay-ai-replace")
        approval = f"replay-captions-{event}-{opens}-revai"
        queued_at = time() - 1.0
        with db_tx(database) as con:
            con.execute("INSERT OR REPLACE INTO live_occurrence VALUES(?,?,?,?,?)",
                        (event, opens, "", "", "replay"))
            insert_action(con, f"live-replay-{event}-{opens}", "replay",
                          {"event": event, "occurrence": opens})
            con.execute(
                "INSERT INTO action VALUES(?,?,?,?,?,?,?)",
                (approval, "caption",
                 json.dumps({"event": event, "occurrence": opens, "artifact": "replay captions"},
                            sort_keys=True),
                 "eligible", "automatic", None, queued_at),
            )
            con.execute("INSERT INTO live_replay_captions VALUES(?,?,?,?,?,?,NULL)",
                        (event, opens, "en", "queued", "revai", approval))
        assert ledger_rows(database, feature="replay_caption") == []

        jobs = event_replay_captions.ReplayCaptionJobs.__new__(event_replay_captions.ReplayCaptionJobs)
        jobs.app = app
        jobs.tx = tx
        jobs.media = None
        jobs.native_source = lambda con, event_arg, opens_arg, remote: tmp_path / "replay-source.mp4"
        jobs.directory = tmp_path / "replay-captions"
        jobs.directory.mkdir()
        jobs.replay_root = tmp_path / "interpreted-replays"
        jobs.stopping = Event()

        def blocking_transcribe(source, output, language=None, stopping=None):
            transcribe_started.set()
            release.wait(timeout=10)
            return VTT, TRANSCRIPT

        monkeypatch.setattr(caption_adapter, "transcribe_path", blocking_transcribe)
        worker = Thread(target=jobs.process, daemon=True)
        worker.start()
        deadline = monotonic() + 10
        rows = []
        while monotonic() < deadline:
            rows = ledger_rows(database, feature="replay_caption")
            if rows and rows[0]["status"] == "running" and transcribe_started.is_set():
                break
            sleep(0.01)
        assert worker.is_alive()
        assert transcribe_started.is_set()
        assert len(rows) == 1
        running = rows[0]
        assert running["job_id"] == approval and running["status"] == "running"
        assert running["backend_provider"] == "TextFlowKit" and running["backend_kind"] == "local"
        assert running["event_id"] == event and running["language"] == "en"
        assert running["audio_seconds"] == 0 and running["tokens"] == 0
        assert running["duration_seconds"] == 0
        assert running["started_at"] == pytest.approx(running["ended_at"], abs=1e-9)
        assert running["started_at"] > queued_at
        assert json.loads(running["metadata"])["queued_at"] == pytest.approx(queued_at, abs=1e-6)

        sleep(0.05)
        replace_requested = time()
        response = client.post(
            f"/api/live-events/{event}/{opens}/replay-captions",
            headers=AUTH,
            data={"revision": "revai", "language": "en",
                  "track": (io.BytesIO(VTT), "captions.vtt")},
            content_type="multipart/form-data",
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.json["state"] == "ready" and response.json["revision"] != "revai"
        release.set()
        worker.join(timeout=10)
        assert not worker.is_alive()

        rows = ledger_rows(database, feature="replay_caption")
        assert len(rows) == 1
        row = rows[0]
        assert row["job_id"] == approval and row["status"] == "superseded"
        assert row["error"] == "Replaced by new replay captions."
        assert row["started_at"] == pytest.approx(running["started_at"], abs=1e-9)
        assert row["ended_at"] >= replace_requested
        assert row["duration_seconds"] == pytest.approx(row["ended_at"] - row["started_at"], abs=1e-6)
        assert row["duration_seconds"] >= 0.04
        assert row["backend_provider"] == "TextFlowKit"
        assert row["audio_seconds"] == 0 and row["tokens"] == 0
        assert json.loads(row["metadata"])["queued_at"] == pytest.approx(queued_at, abs=1e-6)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            old_action = dict(con.execute("SELECT * FROM action WHERE id=?", (approval,)).fetchone())
            record = dict(con.execute("SELECT * FROM live_replay_captions WHERE event=? AND opens=?",
                                      (event, opens)).fetchone())
            new_gate = dict(con.execute("SELECT * FROM action WHERE id=?", (record["approval"],)).fetchone())
            new_ledger = con.execute("SELECT 1 FROM ai_usage_ledger WHERE job_id=?",
                                     (record["approval"],)).fetchone()
        assert old_action["status"] == "rejected" and old_action["decision"] == "superseded"
        assert record["state"] == "ready" and record["revision"] != "revai"
        assert record["approval"] != approval and len(json.loads(record["cues"])) == 1
        assert new_gate["status"] == "eligible"
        assert new_ledger is None
    finally:
        release.set()
        if worker is not None:
            worker.join(timeout=10)
        stop_app(app)


def test_replay_graceful_shutdown_excludes_downtime_and_resumes_cleanly(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    clock = [200.0]
    monkeypatch.setattr(event_replay_captions, "time", SimpleNamespace(time=lambda: clock[0]))
    first_started = Event()
    second_started = Event()
    second_release = Event()
    calls = 0
    workers = []
    jobs = None
    try:
        client = app.test_client()
        event, opens = create_live_event(client, "replay-graceful")
        approval = f"replay-captions-{event}-{opens}-revgrace"
        with db_tx(database) as con:
            con.execute("INSERT OR REPLACE INTO live_occurrence VALUES(?,?,?,?,?)",
                        (event, opens, "", "", "replay"))
            con.execute(
                "INSERT INTO action VALUES(?,?,?,?,?,?,?)",
                (approval, "caption",
                 json.dumps({"event": event, "occurrence": opens, "artifact": "replay captions"},
                            sort_keys=True),
                 "eligible", "automatic", None, 199.0),
            )
            con.execute("INSERT INTO live_replay_captions VALUES(?,?,?,?,?,?,NULL)",
                        (event, opens, "en", "queued", "revgrace", approval))

        jobs = event_replay_captions.ReplayCaptionJobs.__new__(event_replay_captions.ReplayCaptionJobs)
        jobs.app = app
        jobs.tx = tx
        jobs.media = None
        jobs.native_source = lambda con, event_arg, opens_arg, remote: tmp_path / "replay-source.mp4"
        jobs.directory = tmp_path / "replay-captions"
        jobs.directory.mkdir()
        jobs.replay_root = tmp_path / "interpreted-replays"
        jobs.stopping = Event()

        def transcribe(source, output, language=None, stopping=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_started.set()
                while not stopping.wait(0.005):
                    pass
                raise ValueError("The transcription was interrupted.")
            second_started.set()
            assert second_release.wait(10)
            return VTT, TRANSCRIPT

        monkeypatch.setattr(caption_adapter, "transcribe_path", transcribe)
        first = Thread(target=jobs.process, daemon=True)
        workers.append(first)
        first.start()
        assert first_started.wait(10)
        deadline = monotonic() + 10
        rows = []
        while monotonic() < deadline:
            rows = ledger_rows(database, feature="replay_caption")
            if rows and rows[0]["status"] == "running":
                break
            sleep(0.01)
        assert len(rows) == 1 and rows[0]["status"] == "running"

        clock[0] = 200.20
        jobs.stopping.set()
        first.join(timeout=10)
        assert not first.is_alive()
        rows = ledger_rows(database, feature="replay_caption")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            paused = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, opens)
            ).fetchone())
        assert len(rows) == 1
        interrupted = rows[0]
        assert paused["state"] == "queued"
        assert interrupted["status"] == "queued" and interrupted["error"] is None
        assert interrupted["started_at"] == pytest.approx(200.0)
        assert interrupted["ended_at"] == pytest.approx(200.20)
        assert interrupted["duration_seconds"] == pytest.approx(0.20)

        clock[0] = 202.50
        jobs.stopping = Event()
        second = Thread(target=jobs.process, daemon=True)
        workers.append(second)
        second.start()
        assert second_started.wait(10)
        deadline = monotonic() + 10
        while monotonic() < deadline:
            rows = ledger_rows(database, feature="replay_caption")
            if rows and rows[0]["status"] == "running":
                break
            sleep(0.01)
        resumed = rows[0]
        assert resumed["status"] == "running"
        assert resumed["started_at"] == pytest.approx(200.0)
        assert resumed["ended_at"] == pytest.approx(202.50)
        assert resumed["duration_seconds"] == pytest.approx(0.20)

        clock[0] = 202.55
        second_release.set()
        second.join(timeout=10)
        assert not second.is_alive()
        rows = ledger_rows(database, feature="replay_caption")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            record = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, opens)
            ).fetchone())
            result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (approval,)).fetchone())
        assert record["state"] == "ready" and len(json.loads(record["cues"])) == 1
        assert len(rows) == 1
        finished = rows[0]
        assert finished["status"] == "ready" and finished["error"] is None
        assert finished["started_at"] == pytest.approx(200.0)
        assert finished["ended_at"] == pytest.approx(202.55)
        assert finished["duration_seconds"] == pytest.approx(0.25)
        assert finished["duration_seconds"] < 1.0
        assert finished["audio_seconds"] == pytest.approx(2.0)
        assert finished["tokens"] > 0
        assert finished["backend_provider"] == "TextFlowKit"
        assert finished["backend_model"] == "fixture-asr"
        assert result["backend"] == "TextFlowKit" and result["model"] == "fixture-asr"
    finally:
        if jobs is not None:
            jobs.stopping.set()
        second_release.set()
        for worker in workers:
            worker.join(timeout=10)
        stop_app(app)


def test_manual_replay_replacement_rejects_old_action_without_ai_usage_row(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        client = app.test_client()
        event, opens = create_live_event(client, "replay-manual-replace")
        with db_tx(database) as con:
            con.execute("INSERT OR REPLACE INTO live_occurrence VALUES(?,?,?,?,?)",
                        (event, opens, "", "", "replay"))
            insert_action(con, f"live-replay-{event}-{opens}", "replay",
                          {"event": event, "occurrence": opens})
        first = client.post(
            f"/api/live-events/{event}/{opens}/replay-captions",
            headers=AUTH,
            data={"revision": "", "language": "en", "track": (io.BytesIO(VTT), "captions.vtt")},
            content_type="multipart/form-data",
        )
        assert first.status_code == 200, first.get_data(as_text=True)
        assert first.json["state"] == "ready" and first.json["has_track"] is True
        assert ledger_rows(database, feature="replay_caption") == []
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            first_record = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, opens)
            ).fetchone())
        second = client.post(
            f"/api/live-events/{event}/{opens}/replay-captions",
            headers=AUTH,
            data={"revision": first_record["revision"], "language": "en",
                  "track": (io.BytesIO(VTT), "captions.vtt")},
            content_type="multipart/form-data",
        )
        assert second.status_code == 200, second.get_data(as_text=True)
        assert second.json["state"] == "ready" and second.json["revision"] != first_record["revision"]
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            old_action = dict(con.execute("SELECT * FROM action WHERE id=?",
                                          (first_record["approval"],)).fetchone())
            record = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, opens)
            ).fetchone())
            new_action = dict(con.execute("SELECT * FROM action WHERE id=?",
                                          (record["approval"],)).fetchone())
        assert old_action["status"] == "rejected" and old_action["decision"] == "superseded"
        assert record["state"] == "ready" and record["approval"] != first_record["approval"]
        assert len(json.loads(record["cues"])) == 1
        assert new_action["status"] == "eligible"
        assert ledger_rows(database, feature="replay_caption") == []
    finally:
        stop_app(app)


def test_landing_stale_translation_supersession_is_persisted(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        client = app.test_client()
        event, _ = create_live_event(client, "landing-stale")
        now = time()
        job_id = "landing-stale-job"
        with db_tx(database) as con:
            con.execute("INSERT INTO live_event_landing VALUES(?,?,?)",
                        (event, "landing-r1", json.dumps({"enabled": True})))
            insert_action(con, job_id, "translation", {"title": "Review event", "language": "es"})
            con.execute(
                """INSERT INTO live_series_translation
                    (id,series,revision,language,member,apply_now,state,result,error,created)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (job_id, f"event:{event}", "stale-rev", "es", None, 1, "draft",
                 json.dumps({"title": "Evento", "published": False}), None, now - 50),
            )
            ai_usage.record(con, job_id, "event_landing_translation", ("TextFlowKit / Ollama", "fixture"),
                            status="draft", event=event, language="es",
                            started_at=now - 40, ended_at=now - 30, duration_seconds=10.0,
                            tokens=25, actor="operator")
        response = client.get(f"/api/live-events/{event}/landing/translation-jobs", headers=AUTH)
        assert response.status_code == 200, response.get_data(as_text=True)
        jobs = {item["id"]: item for item in response.json["jobs"]}
        assert jobs[job_id]["state"] == "superseded" and jobs[job_id]["revision"] is None
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            job = dict(con.execute("SELECT * FROM live_series_translation WHERE id=?", (job_id,)).fetchone())
            gate = dict(con.execute("SELECT * FROM action WHERE id=?", (job_id,)).fetchone())
            ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='event_landing_translation'", (job_id,)
            ).fetchone())
        assert job["state"] == "superseded" and job["error"] == "landing source changed"
        assert gate["status"] == "rejected" and gate["decision"] == "superseded"
        assert ledger["status"] == "superseded" and ledger["error"] == "landing source changed"
        assert ledger["tokens"] == 25
    finally:
        stop_app(app)


def test_replay_post_generation_block_preserves_audio_and_early_block_is_zero(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        jobs = event_replay_captions.ReplayCaptionJobs.__new__(event_replay_captions.ReplayCaptionJobs)
        jobs.app = app
        jobs.tx = tx
        jobs.media = None
        jobs.native_source = lambda con, event, opens, remote: tmp_path / "replay-source.mp4"
        jobs.directory = tmp_path / "replay-captions"
        jobs.directory.mkdir()
        jobs.replay_root = tmp_path / "interpreted-replays"
        jobs.stopping = Event()
        event = "event-replay-block"
        first_approval = f"replay-captions-{event}-100-r1"
        second_approval = f"replay-captions-{event}-101-r1"
        with db_tx(database) as con:
            for opens, revision, approval in (
                (100, "rev-100", first_approval),
                (101, "rev-101", second_approval),
            ):
                con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)",
                            (event, opens, "", "", "replay"))
                con.execute("INSERT INTO live_replay_captions VALUES(?,?,?,?,?,?,NULL)",
                            (event, opens, "en", "queued", revision, approval))
        monkeypatch.setattr(caption_adapter, "transcribe_path",
                            lambda source, output, language=None, stopping=None: (VTT, TRANSCRIPT))
        restrictions = iter([None, "Workspace AI policy changed during replay captioning.",
                             "Replay captions are disabled."])
        monkeypatch.setattr(event_captions, "generation_restriction",
                            lambda *args, **kwargs: next(restrictions))
        jobs.process()
        jobs.process()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            rows = {row["job_id"]: dict(row) for row in con.execute(
                "SELECT * FROM ai_usage_ledger WHERE feature='replay_caption'"
            )}
            states = {row["opens"]: row["state"] for row in con.execute(
                "SELECT opens,state FROM live_replay_captions WHERE event=?", (event,)
            )}
        assert states == {100: "blocked", 101: "blocked"}
        post = rows[first_approval]
        assert post["status"] == "blocked" and post["error"] == "Workspace AI policy changed during replay captioning."
        assert post["audio_seconds"] == pytest.approx(2.0)
        assert post["tokens"] > 0 and post["duration_seconds"] >= 0
        assert post["event_id"] == event and post["language"] == "en"
        early = rows[second_approval]
        assert early["status"] == "blocked" and early["error"] == "Replay captions are disabled."
        assert early["audio_seconds"] == 0 and early["tokens"] == 0
        assert early["duration_seconds"] == 0
    finally:
        stop_app(app)


def test_replay_early_block_finalizes_running_window_cumulatively(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        jobs = event_replay_captions.ReplayCaptionJobs.__new__(event_replay_captions.ReplayCaptionJobs)
        jobs.app = app
        jobs.tx = tx
        jobs.media = None
        jobs.native_source = None
        jobs.directory = tmp_path / "replay-captions"
        jobs.directory.mkdir()
        jobs.replay_root = tmp_path / "interpreted-replays"
        jobs.stopping = Event()
        event = "event-replay-window"
        approval = f"replay-captions-{event}-107-r1"
        with db_tx(database) as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)",
                        (event, 107, "", "", "replay"))
            con.execute("INSERT INTO live_replay_captions VALUES(?,?,?,?,?,?,NULL)",
                        (event, 107, "en", "running", "rev-window", approval))
            ai_usage.record(con, approval, "replay_caption", ("TextFlowKit", "fixture-asr"),
                            status="running", event=event, language="en",
                            started_at=100.0, ended_at=105.0, duration_seconds=1.0)
        monkeypatch.setattr(event_replay_captions, "time", SimpleNamespace(time=lambda: 107.0))
        monkeypatch.setattr(event_captions, "generation_restriction",
                            lambda *args, **kwargs: "Replay captions are disabled.")
        jobs.process()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            row = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='replay_caption'",
                (approval,),
            ).fetchone())
            record = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, 107)
            ).fetchone())
        assert record["state"] == "blocked"
        assert row["status"] == "blocked" and row["error"] == "Replay captions are disabled."
        assert row["started_at"] == pytest.approx(100.0)
        assert row["ended_at"] == pytest.approx(107.0)
        assert row["duration_seconds"] == pytest.approx(3.0)
        assert row["backend_kind"] == "local" and row["backend_provider"] == "TextFlowKit"
        assert row["backend_model"] == "fixture-asr"
    finally:
        stop_app(app)


def test_replay_early_block_cloud_switch_preserves_local_backend(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        jobs = event_replay_captions.ReplayCaptionJobs.__new__(event_replay_captions.ReplayCaptionJobs)
        jobs.app = app
        jobs.tx = tx
        jobs.media = None
        jobs.native_source = None
        jobs.directory = tmp_path / "replay-captions"
        jobs.directory.mkdir()
        jobs.replay_root = tmp_path / "interpreted-replays"
        jobs.stopping = Event()
        event = "event-replay-cloud-block"
        approval = f"replay-captions-{event}-107-r1"
        with db_tx(database) as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)",
                        (event, 107, "", "", "replay"))
            con.execute("INSERT INTO live_replay_captions VALUES(?,?,?,?,?,?,NULL)",
                        (event, 107, "en", "running", "rev-cloud-block", approval))
            ai_usage.record(con, approval, "replay_caption", ("TextFlowKit", "fixture-asr"),
                            status="running", event=event, language="en",
                            started_at=100.0, ended_at=105.0, duration_seconds=1.0)
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "replay_caption")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
        assert ai_usage.live_backend("replay_caption") == ("Fixture Cloud", "fixture-cloud-model")
        monkeypatch.setattr(event_replay_captions, "time", SimpleNamespace(time=lambda: 107.0))
        monkeypatch.setattr(event_captions, "generation_restriction",
                            lambda *args, **kwargs: "Replay captions are disabled.")
        jobs.process()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            row = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='replay_caption'",
                (approval,),
            ).fetchone())
            record = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, 107)
            ).fetchone())
            result = con.execute("SELECT * FROM team_ai_result WHERE id=?", (approval,)).fetchone()
        assert record["state"] == "blocked"
        assert row["status"] == "blocked" and row["error"] == "Replay captions are disabled."
        assert row["started_at"] == pytest.approx(100.0)
        assert row["ended_at"] == pytest.approx(107.0)
        assert row["duration_seconds"] == pytest.approx(3.0)
        assert row["backend_kind"] == "local"
        assert row["backend_provider"] == "TextFlowKit" and row["backend_model"] == "fixture-asr"
        assert result is None
    finally:
        stop_app(app)


def test_replay_failure_cloud_switch_preserves_local_backend(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        jobs = event_replay_captions.ReplayCaptionJobs.__new__(event_replay_captions.ReplayCaptionJobs)
        jobs.app = app
        jobs.tx = tx
        jobs.media = None
        jobs.native_source = lambda con, event_arg, opens_arg, remote: tmp_path / "replay-source.mp4"
        jobs.directory = tmp_path / "replay-captions"
        jobs.directory.mkdir()
        jobs.replay_root = tmp_path / "interpreted-replays"
        jobs.stopping = Event()
        event = "event-replay-cloud-fail"
        approval = f"replay-captions-{event}-200-r1"
        with db_tx(database) as con:
            con.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,?)",
                        (event, 200, "", "", "replay"))
            con.execute("INSERT INTO live_replay_captions VALUES(?,?,?,?,?,?,NULL)",
                        (event, 200, "en", "queued", "rev-cloud-fail", approval))
            ai_usage.record(con, approval, "replay_caption", ("TextFlowKit", "fixture-asr"),
                            status="queued", event=event, language="en",
                            started_at=200.0, ended_at=200.0, duration_seconds=0.0)
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "replay_caption")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
        assert ai_usage.live_backend("replay_caption") == ("Fixture Cloud", "fixture-cloud-model")
        clock = [201.0]
        monkeypatch.setattr(event_replay_captions, "time", SimpleNamespace(time=lambda: clock[0]))

        def fail_transcribe(source, output, language=None, stopping=None):
            clock[0] = 202.0
            raise ValueError("Fixture transcription failed.")

        monkeypatch.setattr(caption_adapter, "transcribe_path", fail_transcribe)
        jobs.process()
        rows = ledger_rows(database, feature="replay_caption")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            record = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, 200)
            ).fetchone())
            result = con.execute("SELECT * FROM team_ai_result WHERE id=?", (approval,)).fetchone()
        assert len(rows) == 1
        failed = rows[0]
        assert record["state"] == "failed"
        assert failed["status"] == "failed" and failed["error"] == "Fixture transcription failed."
        assert failed["started_at"] == pytest.approx(200.0)
        assert failed["ended_at"] == pytest.approx(202.0)
        assert failed["duration_seconds"] == pytest.approx(1.0)
        assert failed["backend_kind"] == "local"
        assert failed["backend_provider"] == "TextFlowKit" and failed["backend_model"] == "fixture-asr"
        assert result is None
    finally:
        stop_app(app)


def test_replay_shutdown_resume_cloud_switch_preserves_local_backend(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    clock = [200.0]
    monkeypatch.setattr(event_replay_captions, "time", SimpleNamespace(time=lambda: clock[0]))
    first_started = Event()
    second_started = Event()
    second_release = Event()
    calls = 0
    workers = []
    jobs = None
    try:
        client = app.test_client()
        event, opens = create_live_event(client, "replay-cloud-resume")
        approval = f"replay-captions-{event}-{opens}-revcloud"
        with db_tx(database) as con:
            con.execute("INSERT OR REPLACE INTO live_occurrence VALUES(?,?,?,?,?)",
                        (event, opens, "", "", "replay"))
            con.execute(
                "INSERT INTO action VALUES(?,?,?,?,?,?,?)",
                (approval, "caption",
                 json.dumps({"event": event, "occurrence": opens, "artifact": "replay captions"},
                            sort_keys=True),
                 "eligible", "automatic", None, 199.0),
            )
            con.execute("INSERT INTO live_replay_captions VALUES(?,?,?,?,?,?,NULL)",
                        (event, opens, "en", "queued", "revcloud", approval))
            ai_usage.record(con, approval, "replay_caption", ("TextFlowKit", "fixture-asr"),
                            status="queued", event=event, language="en",
                            started_at=200.0, ended_at=200.0, duration_seconds=0.0)
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "replay_caption")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
        monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
        assert ai_usage.live_backend("replay_caption") == ("Fixture Cloud", "fixture-cloud-model")
        assert ai_usage.caption_backend(TRANSCRIPT, "replay_caption") == (
            "Fixture Cloud", "fixture-cloud-model"
        )

        jobs = event_replay_captions.ReplayCaptionJobs.__new__(event_replay_captions.ReplayCaptionJobs)
        jobs.app = app
        jobs.tx = tx
        jobs.media = None
        jobs.native_source = lambda con, event_arg, opens_arg, remote: tmp_path / "replay-source.mp4"
        jobs.directory = tmp_path / "replay-captions"
        jobs.directory.mkdir()
        jobs.replay_root = tmp_path / "interpreted-replays"
        jobs.stopping = Event()

        def transcribe(source, output, language=None, stopping=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_started.set()
                while not stopping.wait(0.005):
                    pass
                raise ValueError("The transcription was interrupted.")
            second_started.set()
            assert second_release.wait(10)
            return VTT, TRANSCRIPT

        monkeypatch.setattr(caption_adapter, "transcribe_path", transcribe)
        first = Thread(target=jobs.process, daemon=True)
        workers.append(first)
        first.start()
        assert first_started.wait(10)
        deadline = monotonic() + 10
        rows = []
        while monotonic() < deadline:
            rows = ledger_rows(database, feature="replay_caption")
            if rows and rows[0]["status"] == "running":
                break
            sleep(0.01)
        assert len(rows) == 1 and rows[0]["status"] == "running"
        assert rows[0]["backend_kind"] == "local"
        assert rows[0]["backend_provider"] == "TextFlowKit" and rows[0]["backend_model"] == "fixture-asr"

        clock[0] = 200.20
        jobs.stopping.set()
        first.join(timeout=10)
        assert not first.is_alive()
        rows = ledger_rows(database, feature="replay_caption")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            paused = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, opens)
            ).fetchone())
        assert len(rows) == 1
        interrupted = rows[0]
        assert paused["state"] == "queued"
        assert interrupted["status"] == "queued" and interrupted["error"] is None
        assert interrupted["started_at"] == pytest.approx(200.0)
        assert interrupted["ended_at"] == pytest.approx(200.20)
        assert interrupted["duration_seconds"] == pytest.approx(0.20)
        assert interrupted["backend_kind"] == "local"
        assert interrupted["backend_provider"] == "TextFlowKit"
        assert interrupted["backend_model"] == "fixture-asr"

        clock[0] = 202.50
        jobs.stopping = Event()
        second = Thread(target=jobs.process, daemon=True)
        workers.append(second)
        second.start()
        assert second_started.wait(10)
        deadline = monotonic() + 10
        while monotonic() < deadline:
            rows = ledger_rows(database, feature="replay_caption")
            if rows and rows[0]["status"] == "running":
                break
            sleep(0.01)
        resumed = rows[0]
        assert resumed["status"] == "running"
        assert resumed["started_at"] == pytest.approx(200.0)
        assert resumed["ended_at"] == pytest.approx(202.50)
        assert resumed["duration_seconds"] == pytest.approx(0.20)
        assert resumed["backend_kind"] == "local"
        assert resumed["backend_provider"] == "TextFlowKit" and resumed["backend_model"] == "fixture-asr"

        clock[0] = 202.55
        second_release.set()
        second.join(timeout=10)
        assert not second.is_alive()
        rows = ledger_rows(database, feature="replay_caption")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            record = dict(con.execute(
                "SELECT * FROM live_replay_captions WHERE event=? AND opens=?", (event, opens)
            ).fetchone())
            result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (approval,)).fetchone())
        assert record["state"] == "ready" and len(json.loads(record["cues"])) == 1
        assert len(rows) == 1
        finished = rows[0]
        assert finished["status"] == "ready" and finished["error"] is None
        assert finished["started_at"] == pytest.approx(200.0)
        assert finished["ended_at"] == pytest.approx(202.55)
        assert finished["duration_seconds"] == pytest.approx(0.25)
        assert finished["backend_kind"] == "local"
        assert finished["backend_provider"] == "TextFlowKit" and finished["backend_model"] == "fixture-asr"
        assert result["backend"] == "TextFlowKit" and result["model"] == "fixture-asr"
    finally:
        if jobs is not None:
            jobs.stopping.set()
        second_release.set()
        for worker in workers:
            worker.join(timeout=10)
        stop_app(app)


def test_live_caption_failures_and_aggregate_success_coexist_and_stopped_flushes(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        event = "event-live-h4"
        scope = (event, 55)
        now = time()
        with db_tx(database) as con:
            con.execute("INSERT INTO team_member VALUES(?,?,?,?,?,?,NULL)",
                        ("member-live", "live@example.com", "Live Requester", "owner", "fixture-hash", now))
            con.execute("INSERT INTO live_event VALUES(?,?,?,?,?,?)",
                        (event, "live-caption-review", "rev", json.dumps({
                            "setup": {"captions": {"enabled": True, "language": "en"}}
                        }), None, "2026-01-01T00:00:00+00:00"))
            con.execute("INSERT INTO live_caption_setting VALUES(?,?,?,?)", (event, 55, 1, "en"))
            con.execute("INSERT INTO live_caption_requester VALUES(?,?,?)", (event, "55", "member-live"))

        def record_action(con, uid, step, payload):
            row = con.execute("SELECT status FROM action WHERE id=?", (uid,)).fetchone()
            if row:
                return row["status"]
            con.execute("INSERT INTO action VALUES(?,?,?,?,?,?,?)",
                        (uid, step, json.dumps(payload, sort_keys=True), "eligible", "automatic", None, time()))
            return "eligible"

        jobs = event_captions.LiveCaptionJobs.__new__(event_captions.LiveCaptionJobs)
        jobs.tx = tx
        jobs.action = record_action
        jobs.access = lambda con, event, opens: True
        jobs.stopping = Event()
        lines = b"".join(
            json.dumps({"type": "cue", "event": {
                "committed_delta": text, "words": [{"start": start, "end": end}],
            }}).encode("utf8") + b"\n"
            for text, start, end in (("First live caption", 0.0, 0.5), ("Second live caption", 0.6, 1.2))
        )
        stats = {"audio_seconds": 0.0, "cues": 0, "tokens": 0}
        jobs.ingest(io.BytesIO(lines), scope, 0.0, "en", stats=stats, stats_lock=Lock())
        key = event_captions.approval_key(*scope)
        aggregate_before = next(row for row in ledger_rows(database, feature="live_caption")
                                if row["job_id"] == key)
        assert aggregate_before["status"] == "completed" and aggregate_before["cues"] == 2
        assert aggregate_before["tokens"] > 0 and aggregate_before["actor"] == "team:member-live"
        assert aggregate_before["member_id"] == "member-live"

        jobs.ledger_failure(scope, "en", "First live caption failure.")
        jobs.ledger_failure(scope, "en", "Second live caption failure.")
        rows = [row for row in ledger_rows(database, feature="live_caption") if row["job_id"].startswith(key)]
        aggregate = next(row for row in rows if row["job_id"] == key)
        failures = [row for row in rows if row["job_id"] != key]
        assert aggregate["status"] == "completed" and aggregate["error"] is None
        assert aggregate["cues"] == 2 and aggregate["tokens"] == aggregate_before["tokens"]
        assert len(failures) == 2 and len({row["job_id"] for row in failures}) == 2
        assert {row["error"] for row in failures} == {"First live caption failure.", "Second live caption failure."}
        assert all(row["status"] == "failed" for row in failures)
        assert all(row["job_id"].startswith(key + "-attempt-") for row in failures)
        assert all(row["actor"] == "team:member-live" and row["member_id"] == "member-live" for row in failures)

        class FixtureProgram:
            identity = "fixture-clock-56"
            path = tmp_path

            def live(self):
                return True

        program = FixtureProgram()
        jobs.station_program = lambda *args: program
        jobs.read_program = lambda *args, **kwargs: None
        monkeypatch.setattr(event_captions, "live_runtime", lambda language: ("fixture-runtime", {}))
        jobs.run({"language": "en"}, (event, 56))
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            stopped_job = dict(con.execute(
                "SELECT * FROM live_caption_job WHERE event=? AND opens=?", (event, 56)
            ).fetchone())
            stopped_ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=?", (event_captions.approval_key(event, 56),)
            ).fetchone())
        assert stopped_job["state"] == "stopped"
        assert stopped_ledger["status"] == "completed" and stopped_ledger["cues"] == 0
        assert stopped_ledger["audio_seconds"] == 0 and stopped_ledger["tokens"] == 0
    finally:
        stop_app(app)


def test_live_caption_shutdown_flushes_run_audio_and_duration_once(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    jobs = None
    worker = None
    release = Event()
    try:
        event = "event-live-shutdown"
        scope = (event, 58)
        base = time()
        clock = [base]
        monkeypatch.setattr(event_captions, "time", lambda: clock[0])
        monkeypatch.setattr(event_captions, "live_runtime", lambda language: ("fixture-runtime", {}))
        now = time()
        with db_tx(database) as con:
            con.execute("INSERT INTO team_member VALUES(?,?,?,?,?,?,NULL)",
                        ("member-shutdown", "shutdown@example.com", "Shutdown Requester", "owner",
                         "fixture-hash", now))
            con.execute("INSERT INTO live_event VALUES(?,?,?,?,?,?)",
                        (event, "live-caption-shutdown", "rev", json.dumps({
                            "setup": {"captions": {"enabled": True, "language": "en"}}
                        }), None, "2026-01-01T00:00:00+00:00"))
            con.execute("INSERT INTO live_caption_setting VALUES(?,?,?,?)", (event, 58, 1, "en"))
            con.execute("INSERT INTO live_caption_requester VALUES(?,?,?)", (event, "58", "member-shutdown"))

        def record_action(con, uid, step, payload):
            row = con.execute("SELECT status FROM action WHERE id=?", (uid,)).fetchone()
            if row:
                return row["status"]
            con.execute("INSERT INTO action VALUES(?,?,?,?,?,?,?)",
                        (uid, step, json.dumps(payload, sort_keys=True), "eligible", "automatic", None, time()))
            return "eligible"

        class FixtureProgram:
            identity = "fixture-clock-58"
            path = tmp_path

            def live(self):
                return True

        program = FixtureProgram()
        jobs = event_captions.LiveCaptionJobs.__new__(event_captions.LiveCaptionJobs)
        jobs.tx = tx
        jobs.action = record_action
        jobs.access = lambda con, event_arg, opens_arg: True
        jobs.stopping = Event()
        jobs.station_program = lambda *args: program
        reader_started = Event()

        def read_program(scope_arg, audio, runtime, watermark, language, program=None, stats=None, stats_lock=None):
            line = json.dumps({"type": "cue", "event": {
                "committed_delta": "Shutdown live caption",
                "words": [{"start": 0.0, "end": 1.0}],
            }}).encode("utf8") + b"\n"
            jobs.ingest(io.BytesIO(line), scope_arg, 0.0, language, stats=stats, stats_lock=stats_lock)
            with stats_lock:
                stats["audio_seconds"] += 0.5
            reader_started.set()
            assert release.wait(10)

        jobs.read_program = read_program
        worker = Thread(target=jobs.run, args=({"language": "en"}, scope), daemon=True)
        worker.start()
        assert reader_started.wait(10)
        clock[0] = base + 0.75
        jobs.stopping.set()
        release.set()
        worker.join(timeout=10)
        assert not worker.is_alive()

        key = event_captions.approval_key(*scope)
        expected_tokens = ai_usage.estimate_tokens("Shutdown live caption")
        rows = ledger_rows(database, feature="live_caption")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            state = con.execute(
                "SELECT state FROM live_caption_job WHERE event=? AND opens=?", scope
            ).fetchone()["state"]
        assert state == "stopped"
        assert len(rows) == 1
        row = rows[0]
        assert row["job_id"] == key and row["status"] == "completed" and row["error"] is None
        assert row["cues"] == 1 and row["tokens"] == expected_tokens
        assert row["audio_seconds"] == pytest.approx(0.5)
        assert row["duration_seconds"] == pytest.approx(0.75)
        assert row["actor"] == "team:member-shutdown" and row["member_id"] == "member-shutdown"
        client = app.test_client()
        report = client.get("/api/ai/usage?range=all", headers=AUTH).json
        assert report["totals"]["jobs"] == 1
        assert report["totals"]["audio_seconds"] == pytest.approx(0.5)
        assert report["totals"]["duration_seconds"] == pytest.approx(0.75)
        assert report["totals"]["tokens"] == expected_tokens
        assert report["soft_limits"]["used"]["audio_seconds"] == pytest.approx(0.5)
    finally:
        if jobs is not None:
            jobs.stopping.set()
        release.set()
        if worker is not None:
            worker.join(timeout=10)
        stop_app(app)


def test_live_caption_cue_then_failure_owns_audio_and_duration_once(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        event = "event-live-mixed"
        scope = (event, 57)
        base = time()
        started_at, cue_time, failed_at = base - 0.25, base - 0.15, base
        clock = iter([started_at, cue_time, failed_at])
        monkeypatch.setattr(event_captions, "time", lambda: next(clock, failed_at))
        monkeypatch.setattr(event_captions, "live_runtime", lambda language: ("fixture-runtime", {}))
        with db_tx(database) as con:
            con.execute("INSERT INTO team_member VALUES(?,?,?,?,?,?,NULL)",
                        ("member-mixed", "mixed@example.com", "Mixed Requester", "owner", "fixture-hash", base))
            con.execute("INSERT INTO live_event VALUES(?,?,?,?,?,?)",
                        (event, "live-caption-mixed", "rev", json.dumps({
                            "setup": {"captions": {"enabled": True, "language": "en"}}
                        }), None, "2026-01-01T00:00:00+00:00"))
            con.execute("INSERT INTO live_caption_setting VALUES(?,?,?,?)", (event, 57, 1, "en"))
            con.execute("INSERT INTO live_caption_requester VALUES(?,?,?)", (event, "57", "member-mixed"))

        def record_action(con, uid, step, payload):
            row = con.execute("SELECT status FROM action WHERE id=?", (uid,)).fetchone()
            if row:
                return row["status"]
            con.execute("INSERT INTO action VALUES(?,?,?,?,?,?,?)",
                        (uid, step, json.dumps(payload, sort_keys=True), "eligible", "automatic", None, time()))
            return "eligible"

        class FixtureProgram:
            identity = "fixture-clock-57"
            path = tmp_path

            def live(self):
                return True

        program = FixtureProgram()
        jobs = event_captions.LiveCaptionJobs.__new__(event_captions.LiveCaptionJobs)
        jobs.tx = tx
        jobs.action = record_action
        jobs.access = lambda con, event, opens: True
        jobs.stopping = Event()
        jobs.station_program = lambda *args: program

        def read_program(scope_arg, audio, runtime, watermark, language, program=None, stats=None, stats_lock=None):
            line = json.dumps({"type": "cue", "event": {
                "committed_delta": "Mixed live caption",
                "words": [{"start": 0.0, "end": 1.0}],
            }}).encode("utf8") + b"\n"
            jobs.ingest(io.BytesIO(line), scope_arg, 0.0, language, stats=stats, stats_lock=stats_lock)
            with stats_lock:
                stats["audio_seconds"] += 0.5
            raise ValueError("Fixture live engine failed.")

        jobs.read_program = read_program
        jobs.run({"language": "en"}, scope)

        key = event_captions.approval_key(*scope)
        expected_tokens = ai_usage.estimate_tokens("Mixed live caption")
        rows = ledger_rows(database, feature="live_caption")
        assert len(rows) == 2
        aggregate = next(row for row in rows if row["job_id"] == key)
        failed = next(row for row in rows if row["job_id"] != key)
        assert aggregate["status"] == "completed" and aggregate["error"] is None
        assert aggregate["cues"] == 1 and aggregate["tokens"] == expected_tokens
        assert aggregate["audio_seconds"] == 0 and aggregate["duration_seconds"] == 0
        assert aggregate["actor"] == "team:member-mixed" and aggregate["member_id"] == "member-mixed"
        assert failed["job_id"].startswith(key + "-attempt-")
        assert failed["status"] == "failed"
        assert failed["error"] == "The live caption media or local engine was unavailable."
        assert failed["started_at"] == pytest.approx(started_at, abs=1e-6)
        assert failed["ended_at"] == pytest.approx(failed_at, abs=1e-6)
        assert failed["duration_seconds"] == pytest.approx(0.25, abs=1e-6)
        assert failed["audio_seconds"] == pytest.approx(0.5)
        assert failed["tokens"] == 0 and failed["cues"] is None
        assert failed["actor"] == "team:member-mixed" and failed["member_id"] == "member-mixed"

        assert sum(row["audio_seconds"] for row in rows) == pytest.approx(0.5)
        assert sum(row["duration_seconds"] for row in rows) == pytest.approx(0.25, abs=1e-6)
        assert sum(row["tokens"] for row in rows) == expected_tokens

        client = app.test_client()
        report = client.get("/api/ai/usage?range=all", headers=AUTH).json
        assert report["totals"]["jobs"] == 2
        assert report["totals"]["succeeded"] == 1 and report["totals"]["failed"] == 1
        assert report["totals"]["audio_seconds"] == pytest.approx(0.5)
        assert report["totals"]["duration_seconds"] == pytest.approx(0.25)
        assert report["totals"]["tokens"] == expected_tokens
        limits = report["soft_limits"]
        assert limits["used"]["jobs"] == 2
        assert limits["used"]["audio_seconds"] == pytest.approx(0.5)
        assert limits["used"]["tokens"] == expected_tokens
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            state = con.execute("SELECT state FROM live_caption_job WHERE event=? AND opens=?",
                                scope).fetchone()["state"]
        assert state == "media_or_engine_unavailable"
    finally:
        stop_app(app)


def test_auto_caption_failure_without_language_and_post_generation_block_accounting(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        real_transcribe_caption = caption_adapter.transcribe_caption
        failed_work = media_work(root, "timeout-work", add_caption=False, media_language=None,
                                 source_language=None)

        def timeout(collection, media, language=None, stopping=None):
            raise subprocess.TimeoutExpired("fixture-asr", 5)

        monkeypatch.setattr(caption_adapter, "transcribe_caption", timeout)
        with pytest.raises(subprocess.TimeoutExpired):
            institution.auto_caption_work(tx, failed_work, root, actor="operator", member=None)
        failed_rows = ledger_rows(database, feature="auto_caption", work="timeout-work")
        assert len(failed_rows) == 1
        assert failed_rows[0]["status"] == "failed" and failed_rows[0]["language"] is None
        assert "timed out" in failed_rows[0]["error"]

        policy_work = media_work(root, "policy-work", add_caption=False, media_language=None,
                                 source_language=None)
        policy_work["duration_seconds"] = 7.5
        monkeypatch.setattr(
            caption_adapter, "transcribe_caption",
            lambda collection, media, language=None, stopping=None: (
                VTT, b'{"language":"fr","engine":"fixture-asr"}'
            ),
        )
        calls = []
        reason = "Workspace AI policy changed during captioning."

        def restriction(con, feature, member, settings=None, *, job=None, check_capacity=True):
            calls.append((feature, member, job))
            return None if len(calls) == 1 else reason

        monkeypatch.setattr(team_ai_policy, "restriction", restriction)
        institution.auto_caption_work(tx, policy_work, root, actor="operator", member=None)
        assert len(calls) == 2
        assert not any(item.get("role") == "caption" for item in policy_work["files"])
        assert policy_work["caption_status"] == reason
        blocked_rows = ledger_rows(database, feature="auto_caption", work="policy-work")
        assert len(blocked_rows) == 1
        blocked = blocked_rows[0]
        assert blocked["status"] == "blocked" and blocked["error"] == reason
        assert blocked["language"] == "fr" and blocked["audio_seconds"] == pytest.approx(7.5)
        assert blocked["tokens"] > 0 and blocked["backend_model"] == "fixture-asr"

        with pytest.raises(caption_adapter.CaptionError):
            real_transcribe_caption(root, {})
        with pytest.raises(ValueError, match="no local playback copy"):
            library_ai_dubbing.render(
                root,
                {"id": "no-sha", "files": [{"role": "playback", "format": "mp4"}]},
                {"source_language": "en", "prompt": "fixture-voice"},
                tmp_path,
                Event(),
            )
    finally:
        stop_app(app)


def test_dubbing_failure_records_configured_backend_and_voice(tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        work = media_work(root, "dub-failure-work")
        write_manifest(root, [work])
        version = video_version_key(work)
        caption_digest = next(item["sha256"] for item in work["files"] if item["role"] == "caption")
        now = time()
        monkeypatch.setattr(library_ai_dubbing, "configured_engine", lambda: "sapi")
        monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [
            dict(id="fixture-voice", label="Fixture Voice", language="en")
        ])

        def fail_render(*args, **kwargs):
            raise ValueError("Fixture dubbing renderer failed.")

        monkeypatch.setattr(library_ai_dubbing, "render", fail_render)
        with db_tx(database) as con:
            insert_action(con, "dub-fail", "ai_dubbing", {"work": work["id"], "state": "queued"})
            con.execute(
                """INSERT INTO library_ai_draft(id,work,version,step,source_language,source_digest,
                    baseline,apply_now,requested_by,requested_member,created,state,result,error,prompt)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("dub-fail", work["id"], version, "ai_dubbing", "en", caption_digest, "", 0,
                 "operator", None, now, "queued", None, None, "fixture-voice"),
            )
        captured["CuePorch video draft worker"](Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute("SELECT * FROM library_ai_draft WHERE id='dub-fail'").fetchone())
            ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id='dub-fail' AND feature='ai_dubbing'"
            ).fetchone())
        assert draft["state"] == "failed" and draft["error"] == "Fixture dubbing renderer failed."
        assert ledger["status"] == "failed" and ledger["error"] == "Fixture dubbing renderer failed."
        assert ledger["backend_provider"] == "Windows Speech"
        assert ledger["backend_model"] == "Fixture Voice"
        assert ledger["audio_seconds"] == pytest.approx(2.0)
        assert ledger["tokens"] > 0 and ledger["duration_seconds"] >= 0
        assert json.loads(ledger["metadata"])["queued_at"] == pytest.approx(now)
    finally:
        stop_app(app)


def test_usage_date_filters_reject_out_of_range_values(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        client = app.test_client()
        for path in ("/api/ai/usage", "/api/ai/usage.csv"):
            for bad in ("1e300", "9999-12-31", "0001-01-01", "nan", "-1"):
                response = client.get(f"{path}?since={bad}", headers=AUTH)
                assert response.status_code == 400, (path, bad, response.get_data(as_text=True))
            for field in ("since", "until"):
                response = client.get(f"{path}?{field}=9999-12-31", headers=AUTH)
                assert response.status_code == 400, (path, field, response.get_data(as_text=True))
        assert client.get(f"/api/ai/usage?since={int(ai_usage.MAX_USAGE_EPOCH)}",
                          headers=AUTH).status_code == 200
        assert client.get(f"/api/ai/usage?since={int(ai_usage.MAX_USAGE_EPOCH) + 1}",
                          headers=AUTH).status_code == 400
        assert ai_usage.iso_utc(1e300) is None and ai_usage.iso_utc(float("nan")) is None
        assert team_ai_policy.utc_timestamp(1e300) == ""
        assert team_ai_policy.utc_timestamp(float("nan")) == ""
        assert team_ai_policy.utc_timestamp(ai_usage.MAX_USAGE_EPOCH).endswith("+00:00")
    finally:
        stop_app(app)


def test_event_series_rejected_and_post_generation_save_failure_terminalize(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        now = time()
        rejected_created = now - 100
        with db_tx(database) as con:
            insert_action(con, "series-rejected", "translation",
                          {"title": "Series", "language": "fr"}, status="rejected", decision="reject")
            con.execute(
                """INSERT INTO live_series_translation
                    (id,series,revision,language,member,apply_now,state,result,error,created)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("series-rejected", "series-rejected", "rev-rejected", "fr", None, 1,
                 "queued", None, None, rejected_created),
            )
        event_series_translation.process(tx, lambda *args: None, Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            rejected_job = dict(con.execute(
                "SELECT * FROM live_series_translation WHERE id='series-rejected'"
            ).fetchone())
            rejected_ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id='series-rejected'"
            ).fetchone())
        assert rejected_job["state"] == "rejected"
        assert rejected_ledger["status"] == "rejected"
        assert rejected_ledger["error"] == "The request was rejected before generation."
        assert rejected_ledger["duration_seconds"] == 0
        assert rejected_ledger["started_at"] > rejected_created
        assert json.loads(rejected_ledger["metadata"])["queued_at"] == pytest.approx(rejected_created)

        with db_tx(database) as con:
            con.execute("INSERT INTO live_series_page VALUES(?,?,?,?,?,?)",
                        ("series-fail", "series-fail", "series-rev",
                         json.dumps({"title": "Series", "description": "A series", "presentation": {}}),
                         None, "2026-01-01T00:00:00+00:00"))
            insert_action(con, "series-job", "translation", {"title": "Series", "language": "fr"})
            con.execute(
                """INSERT INTO live_series_translation
                    (id,series,revision,language,member,apply_now,state,result,error,created)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("series-job", "series-fail", "series-rev", "fr", None, 1,
                 "queued", None, None, now),
            )
        monkeypatch.setattr(
            caption_adapter, "translate_cues",
            lambda cues, language, stopping=None: [
                dict(text=f"{language}: " + cue["text"]) for cue in cues
            ],
        )

        def failing_save(*args):
            raise RuntimeError("Fixture save failure.")

        event_series_translation.process(tx, failing_save, Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            job = dict(con.execute("SELECT * FROM live_series_translation WHERE id='series-job'").fetchone())
            ledger = dict(con.execute("SELECT * FROM ai_usage_ledger WHERE job_id='series-job'").fetchone())
        assert job["state"] == "failed" and job["error"] == "Translation could not be saved."
        assert ledger["feature"] == "event_series_translation"
        assert ledger["status"] == "failed" and ledger["error"] == "Translation could not be saved."
        assert ledger["tokens"] > 0 and ledger["duration_seconds"] >= 0
        assert ledger["actor"] == "operator" and ledger["language"] == "fr"
        assert ledger["event_id"] == "series-fail"
    finally:
        stop_app(app)


def test_form_translation_responses_include_warnings_and_showcase_metadata(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        settings = library_registration.DEFAULT | dict(
            enabled=True,
            heading="Register now",
            description="Join the showcase.",
            fields=[dict(id="field_org", type="text", label="Organization", required=False, options=[])],
        )
        with db_tx(database) as con:
            con.execute("INSERT INTO viewer_form VALUES(?,?,?,?)",
                        ("showcase", "showcase-42", "form-rev", json.dumps(settings)))
        monkeypatch.setattr(caption_adapter, "translation_runtime", lambda: True)
        monkeypatch.setattr(
            caption_adapter, "translate_cues",
            lambda cues, language, stopping=None: [
                dict(text=f"{language}: " + cue["text"]) for cue in cues
            ],
        )
        client = app.test_client()
        response = client.post(
            "/api/showcases/showcase-42/registration/translation",
            headers=AUTH,
            json={"revision": "form-rev", "language": "fr"},
        )
        assert response.status_code == 202, response.get_data(as_text=True)
        queued = response.json
        assert queued["state"] == "queued"
        assert "soft_limits" in queued and "warnings" in queued
        job_id = queued["id"]

        def unexpected_save(*args):
            raise AssertionError("Form translation with apply_now off must not publish.")

        event_series_translation.process(tx, unexpected_save, Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            job = dict(con.execute("SELECT * FROM live_series_translation WHERE id=?", (job_id,)).fetchone())
            ledger = dict(con.execute("SELECT * FROM ai_usage_ledger WHERE job_id=?", (job_id,)).fetchone())
        assert job["state"] == "draft"
        assert ledger["feature"] == "form_localization" and ledger["status"] == "draft"
        assert ledger["actor"] == "operator" and ledger["language"] == "fr"
        assert ledger["tokens"] > 0
        metadata = json.loads(ledger["metadata"])
        assert metadata["form"] == "showcase"
        assert metadata["form_id"] == "showcase-42"
        assert metadata["showcase"] == "showcase-42"

        fetched = client.get(
            f"/api/showcases/showcase-42/registration/translation"
            f"?job={job_id}&revision=form-rev&language=fr",
            headers=AUTH,
        )
        assert fetched.status_code == 200, fetched.get_data(as_text=True)
        body = fetched.json
        assert body["state"] == "draft" and "soft_limits" in body and "warnings" in body
        assert body["result"]["fields"]["field_org"]["label"] == "fr: Organization"
    finally:
        stop_app(app)


def test_studio_script_records_backend_captured_before_generation(tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        client = app.test_client()
        brief = dict(brief="Explain the fixture.", template="", tone="Direct", length="Short", mode="fresh")
        calls = 0
        restrict_next = False
        original_restriction = team_ai_policy.restriction

        def restriction(con, feature, member, settings=None, *, job=None, check_capacity=True):
            if restrict_next and feature == studio_scripts.STEP:
                return "Workspace AI policy changed during script generation."
            return original_restriction(con, feature, member, settings, job=job,
                                        check_capacity=check_capacity)

        monkeypatch.setattr(team_ai_policy, "restriction", restriction)

        def generate(prompt, schema, stopping=None):
            nonlocal calls, restrict_next
            calls += 1
            assert ai_usage.generation_backend(studio_scripts.STEP) == ("Ollama", "fixture-local:latest")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", studio_scripts.STEP)
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
            if calls == 2:
                raise local_model.ModelError("Fixture script failure.")
            if calls == 3:
                restrict_next = True
            return {"script": "Captured local backend."}

        monkeypatch.setattr(local_model, "generate", generate)
        worker = captured["CuePorch studio script worker"]
        first = client.post("/api/studio/scripts", headers=AUTH, json=brief)
        assert first.status_code == 200, first.get_data(as_text=True)
        first_id = first.json["job"]["id"]
        worker(Event())
        assert os.environ["CUEPORCH_AI_CLOUD_FEATURES"] == studio_scripts.STEP
        first_row = next(row for row in ledger_rows(database, feature="ai_script") if row["job_id"] == first_id)
        assert first_row["status"] == "ready"
        assert first_row["backend_kind"] == "local"
        assert first_row["backend_provider"] == "Ollama"
        assert first_row["backend_model"] == "fixture-local:latest"
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            first_result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (first_id,)).fetchone())
        assert first_result["backend"] == "Ollama" and first_result["model"] == "fixture-local:latest"

        monkeypatch.delenv("CUEPORCH_AI_CLOUD_FEATURES")
        monkeypatch.delenv("CUEPORCH_AI_CLOUD_PROVIDER")
        monkeypatch.delenv("CUEPORCH_AI_CLOUD_MODEL")
        second = client.post("/api/studio/scripts", headers=AUTH, json=brief | {"brief": "Explain the failure."})
        assert second.status_code == 200, second.get_data(as_text=True)
        second_id = second.json["job"]["id"]
        worker(Event())
        second_row = next(row for row in ledger_rows(database, feature="ai_script") if row["job_id"] == second_id)
        assert second_row["status"] == "failed"
        assert second_row["backend_kind"] == "local"
        assert second_row["backend_provider"] == "Ollama"
        assert second_row["backend_model"] == "fixture-local:latest"
        assert second_row["error"] == "Fixture script failure."

        monkeypatch.delenv("CUEPORCH_AI_CLOUD_FEATURES")
        monkeypatch.delenv("CUEPORCH_AI_CLOUD_PROVIDER")
        monkeypatch.delenv("CUEPORCH_AI_CLOUD_MODEL")
        third = client.post("/api/studio/scripts", headers=AUTH, json=brief | {"brief": "Explain the block."})
        assert third.status_code == 200, third.get_data(as_text=True)
        third_id = third.json["job"]["id"]
        worker(Event())
        third_row = next(row for row in ledger_rows(database, feature="ai_script") if row["job_id"] == third_id)
        assert third_row["status"] == "blocked"
        assert third_row["backend_kind"] == "local"
        assert third_row["backend_provider"] == "Ollama"
        assert third_row["backend_model"] == "fixture-local:latest"
        assert third_row["error"] == "Workspace AI policy changed during script generation."
    finally:
        stop_app(app)


def test_studio_voice_worker_exit_and_user_cancellation_are_distinguished(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        exit_script = (
            "import json; print(json.dumps({'type': 'ready'}), flush=True); raise SystemExit(2)"
        )
        idle_script = (
            "import json, time; print(json.dumps({'type': 'ready'}), flush=True); time.sleep(60)"
        )
        runtimes = iter([
            ([sys.executable, "-c", exit_script], os.environ.copy()),
            ([sys.executable, "-c", idle_script], os.environ.copy()),
        ])
        monkeypatch.setattr(studio_voice, "live_runtime", lambda language: next(runtimes))
        client = app.test_client()

        first = client.post("/api/studio/teleprompter/voice", headers=AUTH)
        assert first.status_code == 201, first.get_data(as_text=True)
        crashed = wait_voice_ledger(database, first.json["session"])
        assert crashed["feature"] == "studio_voice"
        assert crashed["status"] == "failed"
        assert "exited unexpectedly" in crashed["error"]

        second = client.post("/api/studio/teleprompter/voice", headers=AUTH)
        assert second.status_code == 201, second.get_data(as_text=True)
        session = second.json["session"]
        cancelled = client.delete(f"/api/studio/teleprompter/voice/{session}", headers=AUTH)
        assert cancelled.status_code == 204
        row = wait_voice_ledger(database, session)
        assert row["status"] == "cancelled"
        assert row["error"] == "The microphone session ended before audio was processed."
        assert json.loads(row["metadata"])["cancelled_by_user"] is True
    finally:
        stop_app(app)


def test_studio_voice_shutdown_is_not_recorded_as_user_cancelled(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    stopped = False
    try:
        idle_script = (
            "import json, time; print(json.dumps({'type': 'ready'}), flush=True); time.sleep(60)"
        )
        monkeypatch.setattr(studio_voice, "live_runtime", lambda language: (
            [sys.executable, "-c", idle_script], os.environ.copy()
        ))
        client = app.test_client()
        started = client.post("/api/studio/teleprompter/voice", headers=AUTH)
        assert started.status_code == 201, started.get_data(as_text=True)
        session = started.json["session"]
        stop_app(app)
        stopped = True
        row = wait_voice_ledger(database, session)
        assert row["status"] == "cancelled"
        assert row["error"] == "The microphone session ended before audio was processed."
        assert row["metadata"] is None
    finally:
        if not stopped:
            stop_app(app)


def test_csv_control_guard_metadata_indexes_and_export_cap(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        assert team_ai_policy.spreadsheet_text("\x01=SUM(1,1)") == "'\x01=SUM(1,1)"
        assert team_ai_policy.spreadsheet_text("\x7f\x01 +cmd") == "'\x7f\x01 +cmd"
        assert team_ai_policy.spreadsheet_text("\x01hello") == "\x01hello"
        assert team_ai_policy.spreadsheet_text("\ufeff=1+1") == "'\ufeff=1+1"
        assert team_ai_policy.spreadsheet_text("\u200b=1+1") == "'\u200b=1+1"
        assert team_ai_policy.spreadsheet_text("\ufeff\u200b+cmd") == "'\ufeff\u200b+cmd"
        assert team_ai_policy.spreadsheet_text("\ufeffhello") == "\ufeffhello"
        now = time()
        with db_tx(database) as con:
            ai_usage.record(con, "=cmd|'/C calc'!A0", "ai_details", ("TextFlowKit", "fixture"),
                            status="failed", error="\x01=SUM(1,1)", started_at=now - 30,
                            ended_at=now - 20, duration_seconds=10, audio_seconds=1.0, tokens=5,
                            work="ledger-work", metadata={"queued_at": now - 30})
            ai_usage.record(con, "csv-two", "translation", ("Fixture Cloud", "fixture-cloud-model"),
                            status="complete", started_at=now - 20, ended_at=now - 10,
                            duration_seconds=10, audio_seconds=2.0, tokens=7, work="ledger-work")
            ai_usage.record(con, "csv-three", "ai_script", ("TextFlowKit", "fixture"),
                            status="ready", started_at=now - 10, ended_at=now,
                            duration_seconds=10, audio_seconds=0, tokens=3, work="ledger-work")
            indexes = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='ai_usage_ledger'"
            )}
        assert {
            "ai_usage_ledger_feature_started", "ai_usage_ledger_backend_started",
            "ai_usage_ledger_workspace_started", "ai_usage_ledger_started_id",
        } <= indexes

        client = app.test_client()
        response = client.get("/api/ai/usage.csv?range=all", headers=AUTH)
        assert response.status_code == 200, response.get_data(as_text=True)
        assert "X-CuePorch-Usage-Truncated" not in response.headers
        reader = csv.DictReader(io.StringIO(response.get_data(as_text=True)))
        assert "metadata" in reader.fieldnames
        rows = {row["feature"]: row for row in reader}
        assert len(rows) == 3
        dangerous = rows["ai_details"]
        assert dangerous["job_id"] == "'=cmd|'/C calc'!A0"
        assert dangerous["error"] == "'\x01=SUM(1,1)"
        assert json.loads(dangerous["metadata"])["queued_at"] == pytest.approx(now - 30)

        monkeypatch.setattr(ai_usage, "EXPORT_LIMIT", 2)
        capped = client.get("/api/ai/usage.csv?range=all", headers=AUTH)
        assert capped.status_code == 200
        assert capped.headers["X-CuePorch-Usage-Truncated"] == "1"
        assert len(list(csv.DictReader(io.StringIO(capped.get_data(as_text=True))))) == 2
    finally:
        stop_app(app)


def test_usage_backend_filter_uses_composite_index_and_canonicalizes_input(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        with db_tx(database) as con:
            ai_usage.record(con, "local-row", "ai_script", ("Ollama", "fixture"),
                            status="ready", started_at=10.0, ended_at=11.0, duration_seconds=1.0)
            ai_usage.record(con, "cloud-row", "ai_script", ("Fixture Cloud", "fixture-cloud-model"),
                            status="ready", started_at=12.0, ended_at=13.0, duration_seconds=1.0)
            where, params = ai_usage._ledger_filter(backend=" LOCAL ")
            assert where == " WHERE backend_kind=?" and params == ["local"]
            plan = [row[3] for row in con.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM ai_usage_ledger" + where +
                " ORDER BY started_at DESC,id DESC", params
            )]
            assert plan == ["SEARCH ai_usage_ledger USING INDEX ai_usage_ledger_backend_started (backend_kind=?)"]
            assert {row["job_id"] for row in ai_usage.ledger_rows(con, backend="Local")} == {"local-row"}
            assert {row["job_id"] for row in ai_usage.ledger_rows(con, backend=" Cloud ")} == {"cloud-row"}
        report = app.test_client().get("/api/ai/usage?range=all&backend=LOCAL", headers=AUTH).json
        assert report["totals"]["jobs"] == 1 and report["totals"]["succeeded"] == 1
        assert {item["backend_kind"] for item in report["breakdown"]} == {"local"}
    finally:
        stop_app(app)


def test_team_admin_cannot_read_or_export_owner_usage_and_owner_put_requires_csrf(
        tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        token = secrets.token_urlsafe(32)
        now = time()
        with db_tx(database) as con:
            con.execute("INSERT INTO team_member VALUES(?,?,?,?,?,?,NULL)",
                        ("admin-1", "admin@example.com", "Workspace Admin", "admin", "fixture-hash", now))
            con.execute(
                "INSERT INTO team_session(token_hash,member,expires,last_active) VALUES(?,?,?,?)",
                (hashlib.sha256(token.encode("ascii")).hexdigest(), "admin-1", now + 3600, now),
            )
        cookie = "cueporch-team-" + app.config["WORKSPACE_COOKIE_SCOPE"]
        team_headers = {"Authorization": "Bearer team-session"}
        client = app.test_client()
        client.set_cookie(cookie, token)
        account = client.get("/api/team/account", headers=team_headers)
        assert account.status_code == 200, account.get_data(as_text=True)
        assert account.json["role"] == "admin"
        for path in ("/api/team/ai", "/api/team/ai/usage", "/api/ai/usage", "/api/ai/usage.csv"):
            denied = client.get(path, headers=team_headers)
            assert denied.status_code == 403, (path, denied.get_data(as_text=True))

        policy = client.get("/api/team/ai", headers=AUTH)
        assert policy.status_code == 200
        payload = {"revision": policy.json["revision"], "settings": policy.json["settings"]}
        assert client.put("/api/team/ai", headers=AUTH, json=payload).status_code == 403
        assert client.put("/api/team/ai", headers=WRITE_AUTH | {"Origin": "https://evil.example"},
                          json=payload).status_code == 403
        assert client.put("/api/team/ai", headers=WRITE_AUTH, json=payload).status_code == 200
    finally:
        stop_app(app)


def test_soft_limit_exact_eighty_percent_boundary_warns(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        now = time()
        with db_tx(database) as con:
            ai_usage.record(con, "boundary-job", "ai_script", ("Ollama", "fixture"),
                            status="complete", started_at=now, ended_at=now + 1,
                            duration_seconds=1, tokens=100)
        client = app.test_client()
        policy = client.get("/api/team/ai", headers=AUTH).json
        policy["settings"]["soft_limits"] = dict(jobs=None, audio_seconds=None, tokens=125)
        updated = client.put("/api/team/ai", headers=WRITE_AUTH, json=policy)
        assert updated.status_code == 200, updated.get_data(as_text=True)
        limits = updated.json["soft_limits"]
        assert limits["items"]["tokens"] == dict(limit=125, used=100, remaining=25, percent=80.0,
                                                  status="warning")
        assert limits["status"] == "warning"
        assert any(
            "Approaching soft usage cap for 30-day tokens: 100 of 125 used (80.0%)." in warning
            for warning in updated.json["warnings"]
        )
    finally:
        stop_app(app)


def test_submission_auto_caption_attributes_creator(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        creator = "creator-fixture-credential"
        monkeypatch.setenv("CUEPORCH_CREATOR_KEY", creator)
        monkeypatch.setattr(
            caption_adapter, "transcribe_caption",
            lambda collection, media, language=None, stopping=None: (VTT, TRANSCRIPT),
        )
        fixture = Path(__file__).resolve().parent / "fixtures" / "dolby" / "profile-8-1.mp4"
        response = app.test_client().post(
            "/api/submissions",
            headers={"Authorization": "Bearer " + creator},
            data={
                "title": "Creator submission",
                "terms": "public",
                "master": (io.BytesIO(fixture.read_bytes()), "profile-8-1.mp4"),
            },
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        work_id = response.json["work"]
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
        work = next(item for item in manifest["works"] if item["id"] == work_id)
        assert work["title"] == "Creator submission"
        assert any(field.get("provenance") == "TextFlowKit machine-generated"
                   for field in work["files"])
        rows = ledger_rows(database, feature="auto_caption", work=work_id)
        assert len(rows) == 1
        row = rows[0]
        assert row["status"] == "completed" and row["actor"] == "creator"
        assert row["member_id"] is None and row["language"] == "en"
        assert row["backend_provider"] == "TextFlowKit" and row["backend_model"] == "fixture-asr"
        assert row["audio_seconds"] == pytest.approx(2.0)
    finally:
        stop_app(app)


def test_vimeo_transfer_cli_documents_exemption_and_does_not_caption(tmp_path, monkeypatch):
    clean_environment(monkeypatch)
    repo = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    helped = subprocess.run(
        [sys.executable, str(repo / "cueporch.py"), "vimeo-transfer", "--help"],
        capture_output=True, text=True, cwd=str(repo), env=environment, timeout=30,
    )
    assert helped.returncode == 0, helped.stderr
    normalized = " ".join(helped.stdout.split())
    assert "does not generate automatic captions" in normalized
    assert "workspace AI policy" in normalized and "usage ledger" in normalized

    fixture = tmp_path / "fixture"
    server = build_server(fixture)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        loopback = f"http://127.0.0.1:{server.server_address[1]}"

        def unexpected_caption(*args, **kwargs):
            pytest.fail("Standalone CLI transfer generated unaccounted captions.")

        monkeypatch.setattr(caption_adapter, "caption_work", unexpected_caption)
        destination = tmp_path / "library"
        count = migrate("station", destination, Source(loopback))
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)
    assert count > 0
    manifest = json.loads((destination / "manifest.json").read_text(encoding="utf8"))
    assert manifest["works"]
    assert not any(
        field.get("provenance") == "TextFlowKit machine-generated"
        for work in manifest["works"]
        for field in work.get("files", [])
    )


def test_dubbing_cloud_switch_during_render_preserves_local_backend(tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        work = media_work(root, "dub-cloud-switch")
        write_manifest(root, [work])
        version = video_version_key(work)
        monkeypatch.setattr(library_ai_dubbing, "configured_engine", lambda: "sapi")
        monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [
            dict(id="fixture-voice", label="Fixture Voice", language="en")
        ])
        render_capture = []

        def render(root_arg, work_arg, job_arg, scratch, cancellation):
            render_capture.append((
                ai_usage.resolve_backend("ai_dubbing", "Windows Speech", "Fixture Voice"),
                ai_usage.backend_kind("Windows Speech", "Fixture Voice", feature="ai_dubbing"),
            ))
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "ai_dubbing")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
            assert ai_usage.resolve_backend("ai_dubbing", "Windows Speech", "Fixture Voice") == (
                "Fixture Cloud", "fixture-cloud-model")
            source, rendition = scratch / "dub.wav", scratch / "dub.mp4"
            source.write_bytes(b"fixture-dub-wav")
            rendition.write_bytes(b"fixture-dub-mp4")
            return dict(
                source=dict(sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                            bytes=source.stat().st_size, format="wav"),
                rendition=dict(sha256=hashlib.sha256(rendition.read_bytes()).hexdigest(),
                               bytes=rendition.stat().st_size, format="mp4"),
                voice="Fixture Voice", backend="Windows Speech", cues=2,
            )

        monkeypatch.setattr(library_ai_dubbing, "render", render)
        client = app.test_client()
        queued = client.post(
            f"/api/library/work/{work['id']}/ai-drafts",
            headers=AUTH,
            json=dict(version=version, step="ai_dubbing", source_language="en",
                      voice="fixture-voice", revision="", apply=False),
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"]["ai_dubbing"]["id"]

        captured["CuePorch video draft worker"](Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft = dict(con.execute("SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            usage = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_dubbing'", (job_id,)
            ).fetchone())
            result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (job_id,)).fetchone())
        assert render_capture == [(("Windows Speech", "Fixture Voice"), "local")]
        assert ai_usage.cloud_enabled("ai_dubbing")
        assert draft["state"] == "draft" and draft["error"] is None
        assert usage["status"] == "draft" and usage["error"] is None
        assert usage["backend_kind"] == "local"
        assert usage["backend_provider"] == "Windows Speech"
        assert usage["backend_model"] == "Fixture Voice"
        assert json.loads(usage["metadata"])["backend"] == "Windows Speech"
        assert json.loads(usage["metadata"])["voice"] == "Fixture Voice"
        assert result["workflow"] == "ai_dubbing"
        assert result["backend"] == "Windows Speech" and result["model"] == "Fixture Voice"
    finally:
        stop_app(app)


@pytest.mark.parametrize("kind", ["series", "landing", "form"])
def test_translation_cloud_switch_preserves_local_backend_for_all_job_types(
        tmp_path, monkeypatch, kind):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        feature = {
            "series": "event_series_translation",
            "landing": "event_landing_translation",
            "form": "form_localization",
        }[kind]
        monkeypatch.setattr(caption_adapter, "translation_runtime", lambda: (
            ["fixture-python", "-c", "fixture"], {"TEXTFLOWKIT_TRANSLATE_MODEL": "fixture-translate"}
        ))
        client = app.test_client()
        now = time()
        if kind == "series":
            series = "series-cloud-switch"
            revision = "series-rev"
            title = "Review series"
            with db_tx(database) as con:
                con.execute(
                    "INSERT INTO live_series_page VALUES(?,?,?,?,?,?)",
                    (series, series, revision,
                     json.dumps({"title": title, "description": "A review series.",
                                 "presentation": {}}),
                     None, "2026-01-01T00:00:00+00:00"),
                )
        elif kind == "landing":
            event_id, _ = create_live_event(client, "translation-cloud-landing")
            with db_tx(database) as con:
                con.execute("INSERT INTO live_event_landing VALUES(?,?,?)",
                            (event_id, "landing-r1", json.dumps({"enabled": True})))
                revision = event_landing_translation.read_source(con, event_id)["revision"]
            series = "event:" + event_id
            title = "Review event"
        else:
            settings = library_registration.DEFAULT | dict(
                enabled=True,
                heading="Register now",
                description="Join the showcase.",
                fields=[dict(id="field_org", type="text", label="Organization", required=False, options=[])],
            )
            with db_tx(database) as con:
                con.execute("INSERT INTO viewer_form VALUES(?,?,?,?)",
                            ("showcase", "showcase-cloud", "form-rev", json.dumps(settings)))
            series = "form:showcase:showcase-cloud"
            revision = "form-rev"
            title = "Register now"
        job_id = f"{kind}-cloud-switch"
        with db_tx(database) as con:
            insert_action(con, job_id, "translation", {"title": title, "language": "fr"})
            con.execute(
                """INSERT INTO live_series_translation
                    (id,series,revision,language,member,apply_now,state,result,error,created)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (job_id, series, revision, "fr", None, 0, "queued", None, None, now),
            )
        translated_locally = []

        def translate_cues(cues, language, stopping=None):
            translated_locally.append(not ai_usage.cloud_enabled(feature))
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", feature)
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
            return [dict(text=f"{language}: " + cue["text"]) for cue in cues]

        monkeypatch.setattr(caption_adapter, "translate_cues", translate_cues)

        def unexpected_save(*args):
            raise AssertionError("Draft translation must not be applied.")

        event_series_translation.process(tx, unexpected_save, Event())
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            job = dict(con.execute("SELECT * FROM live_series_translation WHERE id=?", (job_id,)).fetchone())
            ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature=?", (job_id, feature)
            ).fetchone())
            result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (job_id,)).fetchone())
        assert translated_locally and translated_locally[0]
        assert ai_usage.cloud_enabled(feature)
        assert job["state"] == "draft" and job["error"] is None
        assert ledger["status"] == "draft" and ledger["error"] is None
        assert ledger["backend_kind"] == "local"
        assert ledger["backend_provider"] == "TextFlowKit / Ollama"
        assert ledger["backend_model"] == "fixture-translate"
        assert result["workflow"] == feature
        assert result["backend"] == "TextFlowKit / Ollama"
        assert result["model"] == "fixture-translate"
    finally:
        stop_app(app)


def test_library_caption_cloud_switch_preserves_local_backend(tmp_path, monkeypatch):
    real_caption_start = library_caption_jobs.start
    real_start_worker = local_model.start_worker
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    monkeypatch.setattr(local_model, "start_worker", real_start_worker)
    stop = None
    try:
        work = media_work(root, "caption-cloud-switch", add_caption=False)
        write_manifest(root, [work])
        version = video_version_key(work)
        monkeypatch.setattr(caption_adapter, "command", lambda: ("fixture-textflowkit", {}))

        def transcribe(collection, media, language=None, stopping=None):
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "caption")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
            return VTT, TRANSCRIPT

        monkeypatch.setattr(caption_adapter, "transcribe_caption", transcribe)
        client = app.test_client()
        queued = client.post(
            f"/api/library/work/{work['id']}/caption-jobs",
            headers=AUTH, json={"version": version},
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"][0]["id"]

        stop = real_caption_start(app, root, tx, lambda work: None)
        row = wait_ledger_row(database, job_id, "complete")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            job = dict(con.execute("SELECT * FROM caption_job WHERE id=?", (job_id,)).fetchone())
            result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (job_id,)).fetchone())
        assert ai_usage.cloud_enabled("caption")
        assert job["state"] == "complete" and job["error"] is None
        assert row["feature"] == "caption" and row["status"] == "complete"
        assert row["backend_kind"] == "local"
        assert row["backend_provider"] == "TextFlowKit"
        assert row["backend_model"] == "fixture-asr"
        assert row["cues"] == 1 and row["audio_seconds"] == pytest.approx(2.0)
        assert result["workflow"] == "caption"
        assert result["backend"] == "TextFlowKit" and result["model"] == "fixture-asr"
    finally:
        if stop is not None:
            stop()
        stop_app(app)


def test_auto_caption_cloud_switch_preserves_local_backend(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        def enable_cloud_in_transcribe(collection, media, language=None, stopping=None):
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "auto_caption")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
            return VTT, TRANSCRIPT

        monkeypatch.setattr(caption_adapter, "transcribe_caption", enable_cloud_in_transcribe)
        work = media_work(root, "auto-cloud", add_caption=False, media_language=None)
        institution.auto_caption_work(tx, work, root, actor="operator", member=None)
        rows = ledger_rows(database, feature="auto_caption", work=work["id"])
        assert len(rows) == 1
        row = rows[0]
        assert ai_usage.cloud_enabled("auto_caption")
        assert row["status"] == "completed" and row["error"] is None
        assert row["backend_kind"] == "local"
        assert row["backend_provider"] == "TextFlowKit" and row["backend_model"] == "fixture-asr"
        assert row["language"] == "en" and row["audio_seconds"] == pytest.approx(2.0)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            result = dict(con.execute(
                "SELECT * FROM team_ai_result WHERE workflow='auto_caption' AND work=?", (work["id"],)
            ).fetchone())
        assert result["backend"] == "TextFlowKit" and result["model"] == "fixture-asr"

        monkeypatch.delenv("CUEPORCH_AI_CLOUD_FEATURES")
        monkeypatch.delenv("CUEPORCH_AI_CLOUD_PROVIDER")
        monkeypatch.delenv("CUEPORCH_AI_CLOUD_MODEL")
        original_restriction = team_ai_policy.restriction
        calls = []
        reason = "Workspace AI policy changed during captioning."

        def restriction(con, feature, member, settings=None, *, job=None, check_capacity=True):
            if feature == "caption" and job and job.startswith("auto-caption-auto-cloud-blocked"):
                calls.append(job)
                if len(calls) >= 2:
                    return reason
            return original_restriction(con, feature, member, settings, job=job,
                                         check_capacity=check_capacity)

        monkeypatch.setattr(team_ai_policy, "restriction", restriction)
        blocked = media_work(root, "auto-cloud-blocked", add_caption=False, media_language=None)
        blocked["duration_seconds"] = 7.5
        institution.auto_caption_work(tx, blocked, root, actor="operator", member=None)
        assert len(calls) == 2
        assert not any(item.get("role") == "caption" for item in blocked["files"])
        assert blocked["caption_status"] == reason
        blocked_rows = ledger_rows(database, feature="auto_caption", work=blocked["id"])
        assert len(blocked_rows) == 1
        blocked_row = blocked_rows[0]
        assert blocked_row["status"] == "blocked" and blocked_row["error"] == reason
        assert blocked_row["backend_kind"] == "local"
        assert blocked_row["backend_provider"] == "TextFlowKit"
        assert blocked_row["backend_model"] == "fixture-asr"
        assert blocked_row["language"] == "en" and blocked_row["audio_seconds"] == pytest.approx(7.5)
        with sqlite3.connect(database) as con:
            blocked_result = con.execute(
                "SELECT * FROM team_ai_result WHERE workflow='auto_caption' AND work=?", (blocked["id"],)
            ).fetchone()
        assert blocked_result is None
    finally:
        stop_app(app)


@pytest.mark.parametrize("failure", [False, True])
def test_live_caption_cloud_switch_preserves_local_backend(tmp_path, monkeypatch, failure):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    try:
        event = "event-live-cloud-switch"
        opens = 81 if failure else 80
        scope = (event, opens)
        now = time()
        with db_tx(database) as con:
            con.execute("INSERT INTO team_member VALUES(?,?,?,?,?,?,NULL)",
                        ("member-cloud", "cloud@example.com", "Cloud Requester", "owner",
                         "fixture-hash", now))
            con.execute("INSERT INTO live_event VALUES(?,?,?,?,?,?)",
                        (event, "live-caption-cloud", "rev", json.dumps({
                            "setup": {"captions": {"enabled": True, "language": "en"}}
                        }), None, "2026-01-01T00:00:00+00:00"))
            con.execute("INSERT INTO live_caption_setting VALUES(?,?,?,?)", (event, opens, 1, "en"))
            con.execute("INSERT INTO live_caption_requester VALUES(?,?,?)",
                        (event, str(opens), "member-cloud"))

        def record_action(con, uid, step, payload):
            row = con.execute("SELECT status FROM action WHERE id=?", (uid,)).fetchone()
            if row:
                return row["status"]
            con.execute("INSERT INTO action VALUES(?,?,?,?,?,?,?)",
                        (uid, step, json.dumps(payload, sort_keys=True), "eligible", "automatic", None, time()))
            return "eligible"

        class FixtureProgram:
            identity = f"fixture-cloud-{opens}"
            path = tmp_path

            def live(self):
                return True

        program = FixtureProgram()
        jobs = event_captions.LiveCaptionJobs.__new__(event_captions.LiveCaptionJobs)
        jobs.tx = tx
        jobs.action = record_action
        jobs.access = lambda con, event_arg, opens_arg: True
        jobs.stopping = Event()
        jobs.station_program = lambda *args: program

        def live_runtime(language):
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "live_caption")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
            return "fixture-runtime", {}

        monkeypatch.setattr(event_captions, "live_runtime", live_runtime)

        def read_program(scope_arg, audio, runtime, watermark, language, program=None,
                         stats=None, stats_lock=None):
            line = json.dumps({"type": "cue", "event": {
                "committed_delta": "Cloud switch live caption",
                "words": [{"start": 0.0, "end": 1.0}],
            }}).encode("utf8") + b"\n"
            jobs.ingest(io.BytesIO(line), scope_arg, 0.0, language, stats=stats, stats_lock=stats_lock)
            with stats_lock:
                stats["audio_seconds"] += 0.5
            if failure:
                raise ValueError("Fixture live engine failed.")

        jobs.read_program = read_program
        jobs.run({"language": "en"}, scope)
        key = event_captions.approval_key(*scope)
        rows = ledger_rows(database, feature="live_caption")
        aggregate = next(row for row in rows if row["job_id"] == key)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (key,)).fetchone())
            state = con.execute(
                "SELECT state FROM live_caption_job WHERE event=? AND opens=?", scope
            ).fetchone()["state"]
        assert ai_usage.cloud_enabled("live_caption")
        assert aggregate["status"] == "completed" and aggregate["error"] is None
        assert aggregate["backend_kind"] == "local"
        assert aggregate["backend_provider"] == "TextFlowKit" and aggregate["backend_model"] == ""
        assert aggregate["cues"] == 1
        assert result["backend"] == "TextFlowKit" and result["model"] == ""
        if failure:
            assert state == "media_or_engine_unavailable"
            failed = next(row for row in rows if row["job_id"] != key)
            assert failed["status"] == "failed"
            assert failed["error"] == "The live caption media or local engine was unavailable."
            assert failed["backend_kind"] == "local"
            assert failed["backend_provider"] == "TextFlowKit" and failed["backend_model"] == ""
            assert failed["audio_seconds"] == pytest.approx(0.5)
            assert aggregate["audio_seconds"] == 0
        else:
            assert state == "stopped"
            assert len(rows) == 1
            assert aggregate["audio_seconds"] == pytest.approx(0.5)
    finally:
        stop_app(app)


def test_studio_voice_cloud_switch_preserves_local_backend(tmp_path, monkeypatch):
    app, root, database, _, _ = workspace_without_workers(tmp_path, monkeypatch)
    try:
        idle_script = (
            "import json, time; print(json.dumps({'type': 'ready'}), flush=True); time.sleep(60)"
        )

        def live_runtime(language):
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_FEATURES", "studio_voice")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_PROVIDER", "Fixture Cloud")
            monkeypatch.setenv("CUEPORCH_AI_CLOUD_MODEL", "fixture-cloud-model")
            return [sys.executable, "-c", idle_script], os.environ.copy()

        monkeypatch.setattr(studio_voice, "live_runtime", live_runtime)
        client = app.test_client()
        started = client.post("/api/studio/teleprompter/voice", headers=AUTH)
        assert started.status_code == 201, started.get_data(as_text=True)
        session = started.json["session"]
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            listening = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=?", (session,)
            ).fetchone())
        assert listening["status"] == "listening"
        assert listening["backend_kind"] == "local"
        assert listening["backend_provider"] == "TextFlowKit" and listening["backend_model"] == ""

        cancelled = client.delete(f"/api/studio/teleprompter/voice/{session}", headers=AUTH)
        assert cancelled.status_code == 204
        row = wait_voice_ledger(database, session)
        assert ai_usage.cloud_enabled("studio_voice")
        assert row["status"] == "cancelled"
        assert row["backend_kind"] == "local"
        assert row["backend_provider"] == "TextFlowKit" and row["backend_model"] == ""
    finally:
        stop_app(app)


def test_library_caption_graceful_shutdown_excludes_downtime_and_resumes_cleanly(tmp_path, monkeypatch):
    real_caption_start = library_caption_jobs.start
    real_start_worker = local_model.start_worker
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    monkeypatch.setattr(local_model, "start_worker", real_start_worker)
    clock = [100.0]
    monkeypatch.setattr(library_caption_jobs, "time", SimpleNamespace(time=lambda: clock[0]))
    first_entered = Event()
    second_entered = Event()
    second_release = Event()
    calls = 0
    stops = []
    try:
        work = media_work(root, "caption-graceful", add_caption=False)
        write_manifest(root, [work])
        version = video_version_key(work)
        monkeypatch.setattr(caption_adapter, "command", lambda: ("fixture-textflowkit", {}))

        def transcribe(collection, media, language=None, stopping=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_entered.set()
                assert stopping.wait(10)
                return VTT, TRANSCRIPT
            second_entered.set()
            assert second_release.wait(10)
            return VTT, TRANSCRIPT

        monkeypatch.setattr(caption_adapter, "transcribe_caption", transcribe)
        client = app.test_client()
        queued = client.post(
            f"/api/library/work/{work['id']}/caption-jobs",
            headers=AUTH, json={"version": version},
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"][0]["id"]

        first_stop = real_caption_start(app, root, tx, lambda work: None)
        stops.append(first_stop)
        assert first_entered.wait(10)
        running = wait_ledger_row(database, job_id, "running")
        assert running["backend_kind"] == "local"
        assert running["backend_provider"] == "TextFlowKit"

        clock[0] = 100.25
        first_stop()
        stops.remove(first_stop)
        paused = wait_ledger_row(database, job_id, "queued")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            paused_job = dict(con.execute(
                "SELECT * FROM caption_job WHERE id=?", (job_id,)
            ).fetchone())
        assert paused_job["state"] == "queued" and paused_job["error"] is None
        assert paused["status"] == "queued" and paused["error"] is None
        assert paused["started_at"] == pytest.approx(100.0)
        assert paused["ended_at"] == pytest.approx(100.25)
        assert paused["duration_seconds"] == pytest.approx(0.25)
        assert paused["backend_kind"] == "local"
        assert paused["backend_provider"] == "TextFlowKit"
        assert paused["backend_model"] == "fixture-asr"
        assert paused["audio_seconds"] == pytest.approx(2.0)
        assert paused["tokens"] > 0

        clock[0] = 102.5
        second_stop = real_caption_start(app, root, tx, lambda work: None)
        stops.append(second_stop)
        assert second_entered.wait(10)
        resumed = wait_ledger_row(database, job_id, "running")
        assert resumed["started_at"] == pytest.approx(100.0)
        assert resumed["ended_at"] == pytest.approx(102.5)
        assert resumed["duration_seconds"] == pytest.approx(0.25)
        assert resumed["backend_kind"] == "local"
        assert resumed["backend_provider"] == "TextFlowKit"
        assert resumed["backend_model"] == "fixture-asr"

        clock[0] = 102.7
        second_release.set()
        finished = wait_ledger_row(database, job_id, "complete")
        second_stop()
        stops.remove(second_stop)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            finished_job = dict(con.execute(
                "SELECT * FROM caption_job WHERE id=?", (job_id,)
            ).fetchone())
            result = dict(con.execute("SELECT * FROM team_ai_result WHERE id=?", (job_id,)).fetchone())
        assert finished_job["state"] == "complete" and finished_job["error"] is None
        assert finished["status"] == "complete" and finished["error"] is None
        assert finished["started_at"] == pytest.approx(100.0)
        assert finished["ended_at"] == pytest.approx(102.7)
        assert finished["duration_seconds"] == pytest.approx(0.45)
        assert finished["backend_kind"] == "local"
        assert finished["backend_provider"] == "TextFlowKit"
        assert finished["backend_model"] == "fixture-asr"
        assert finished["cues"] == 1
        assert result["backend"] == "TextFlowKit" and result["model"] == "fixture-asr"
    finally:
        second_release.set()
        for stop in stops:
            stop()
        stop_app(app)


def test_event_series_graceful_shutdown_excludes_downtime_and_resumes_cleanly(tmp_path, monkeypatch):
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    clock = [200.0]
    monkeypatch.setattr(event_series_translation, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(caption_adapter, "translation_runtime", lambda: (
        ["fixture-python", "-c", "fixture"], {"TEXTFLOWKIT_TRANSLATE_MODEL": "fixture-translate"}
    ))
    first_entered = Event()
    second_entered = Event()
    second_release = Event()
    stoppings = [Event(), Event()]
    calls = 0
    workers = []
    try:
        with db_tx(database) as con:
            con.execute("INSERT INTO live_series_page VALUES(?,?,?,?,?,?)",
                        ("series-graceful", "series-graceful", "series-rev",
                         json.dumps({"title": "Graceful series", "description": "A series.",
                                     "presentation": {}}),
                         None, "2026-01-01T00:00:00+00:00"))
            insert_action(con, "series-graceful-job", "translation",
                          {"title": "Graceful series", "language": "fr"})
            con.execute(
                """INSERT INTO live_series_translation
                    (id,series,revision,language,member,apply_now,state,result,error,created)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                ("series-graceful-job", "series-graceful", "series-rev", "fr", None, 0,
                 "queued", None, None, 199.0),
            )

        def translate_cues(cues, language, stopping=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_entered.set()
                assert stopping.wait(10)
                return [dict(text=f"{language}: " + cue["text"]) for cue in cues]
            second_entered.set()
            assert second_release.wait(10)
            return [dict(text=f"{language}: " + cue["text"]) for cue in cues]

        monkeypatch.setattr(caption_adapter, "translate_cues", translate_cues)
        first = Thread(target=event_series_translation.process,
                       args=(tx, lambda *args: None, stoppings[0]), daemon=True)
        workers.append(first)
        first.start()
        assert first_entered.wait(10)
        running = wait_ledger_row(database, "series-graceful-job", "running")
        assert running["backend_kind"] == "local"
        assert running["backend_provider"] == "TextFlowKit / Ollama"
        assert running["backend_model"] == "fixture-translate"

        clock[0] = 200.25
        stoppings[0].set()
        first.join(timeout=10)
        assert not first.is_alive()
        paused = wait_ledger_row(database, "series-graceful-job", "queued")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            paused_job = dict(con.execute(
                "SELECT * FROM live_series_translation WHERE id='series-graceful-job'"
            ).fetchone())
        assert paused_job["state"] == "queued" and paused_job["error"] is None
        assert paused["status"] == "queued" and paused["error"] is None
        assert paused["started_at"] == pytest.approx(200.0)
        assert paused["ended_at"] == pytest.approx(200.25)
        assert paused["duration_seconds"] == pytest.approx(0.25)
        assert paused["backend_kind"] == "local"
        assert paused["backend_provider"] == "TextFlowKit / Ollama"
        assert paused["backend_model"] == "fixture-translate"

        clock[0] = 202.5
        second = Thread(target=event_series_translation.process,
                        args=(tx, lambda *args: None, stoppings[1]), daemon=True)
        workers.append(second)
        second.start()
        assert second_entered.wait(10)
        resumed = wait_ledger_row(database, "series-graceful-job", "running")
        assert resumed["started_at"] == pytest.approx(200.0)
        assert resumed["ended_at"] == pytest.approx(202.5)
        assert resumed["duration_seconds"] == pytest.approx(0.25)
        assert resumed["backend_kind"] == "local"
        assert resumed["backend_provider"] == "TextFlowKit / Ollama"
        assert resumed["backend_model"] == "fixture-translate"

        clock[0] = 202.65
        second_release.set()
        second.join(timeout=10)
        assert not second.is_alive()
        finished = wait_ledger_row(database, "series-graceful-job", "draft")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            finished_job = dict(con.execute(
                "SELECT * FROM live_series_translation WHERE id='series-graceful-job'"
            ).fetchone())
            result = dict(con.execute(
                "SELECT * FROM team_ai_result WHERE id='series-graceful-job'"
            ).fetchone())
        assert finished_job["state"] == "draft" and finished_job["error"] is None
        assert finished["status"] == "draft" and finished["error"] is None
        assert finished["started_at"] == pytest.approx(200.0)
        assert finished["ended_at"] == pytest.approx(202.65)
        assert finished["duration_seconds"] == pytest.approx(0.40)
        assert finished["backend_kind"] == "local"
        assert finished["backend_provider"] == "TextFlowKit / Ollama"
        assert finished["backend_model"] == "fixture-translate"
        assert result["backend"] == "TextFlowKit / Ollama" and result["model"] == "fixture-translate"
    finally:
        for stopping in stoppings:
            stopping.set()
        second_release.set()
        for worker in workers:
            worker.join(timeout=10)
        stop_app(app)


def test_studio_script_graceful_shutdown_excludes_downtime_and_resumes_cleanly(tmp_path, monkeypatch):
    app, root, database, captured, _ = workspace_without_workers(tmp_path, monkeypatch)
    clock = [300.0]
    monkeypatch.setattr(studio_scripts, "time", SimpleNamespace(time=lambda: clock[0]))
    first_entered = Event()
    second_entered = Event()
    second_release = Event()
    stoppings = [Event(), Event()]
    calls = 0
    workers = []
    try:
        brief = dict(brief="Explain the graceful fixture.", template="", tone="Direct",
                     length="Short", mode="fresh")

        def generate(prompt, schema, stopping=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_entered.set()
                assert stoppings[0].wait(10)
                raise local_model.ModelError("Fixture interruption.")
            second_entered.set()
            assert second_release.wait(10)
            return {"script": "Resumed script."}

        monkeypatch.setattr(local_model, "generate", generate)
        worker = captured["CuePorch studio script worker"]
        client = app.test_client()
        queued = client.post("/api/studio/scripts", headers=AUTH, json=brief)
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["job"]["id"]

        first = Thread(target=worker, args=(stoppings[0],), daemon=True)
        workers.append(first)
        first.start()
        assert first_entered.wait(10)
        running = wait_ledger_row(database, job_id, "running")
        assert running["backend_kind"] == "local"
        assert running["backend_provider"] == "Ollama"
        assert running["backend_model"] == "fixture-local:latest"

        clock[0] = 300.2
        stoppings[0].set()
        first.join(timeout=10)
        assert not first.is_alive()
        paused = wait_ledger_row(database, job_id, "queued")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            paused_job = dict(con.execute(
                "SELECT * FROM studio_script_job WHERE id=?", (job_id,)
            ).fetchone())
            paused_results = con.execute(
                "SELECT count(*) FROM team_ai_result WHERE id=?", (job_id,)
            ).fetchone()[0]
        assert paused_job["state"] == "queued" and paused_job["error"] is None
        assert paused["status"] == "queued" and paused["error"] is None
        assert paused["started_at"] == pytest.approx(300.0)
        assert paused["ended_at"] == pytest.approx(300.2)
        assert paused["duration_seconds"] == pytest.approx(0.2)
        assert paused["backend_kind"] == "local"
        assert paused["backend_provider"] == "Ollama"
        assert paused["backend_model"] == "fixture-local:latest"
        assert paused_results == 0

        clock[0] = 302.5
        second = Thread(target=worker, args=(stoppings[1],), daemon=True)
        workers.append(second)
        second.start()
        assert second_entered.wait(10)
        resumed = wait_ledger_row(database, job_id, "running")
        assert resumed["started_at"] == pytest.approx(300.0)
        assert resumed["ended_at"] == pytest.approx(302.5)
        assert resumed["duration_seconds"] == pytest.approx(0.2)
        assert resumed["backend_kind"] == "local"
        assert resumed["backend_provider"] == "Ollama"
        assert resumed["backend_model"] == "fixture-local:latest"

        clock[0] = 302.7
        second_release.set()
        second.join(timeout=10)
        assert not second.is_alive()
        finished = wait_ledger_row(database, job_id, "ready")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            finished_job = dict(con.execute(
                "SELECT * FROM studio_script_job WHERE id=?", (job_id,)
            ).fetchone())
            result = dict(con.execute(
                "SELECT * FROM team_ai_result WHERE id=?", (job_id,)
            ).fetchone())
        assert finished_job["state"] == "ready" and finished_job["error"] is None
        assert finished_job["result"] == "Resumed script."
        assert finished["status"] == "ready" and finished["error"] is None
        assert finished["started_at"] == pytest.approx(300.0)
        assert finished["ended_at"] == pytest.approx(302.7)
        assert finished["duration_seconds"] == pytest.approx(0.4)
        assert finished["backend_kind"] == "local"
        assert finished["backend_provider"] == "Ollama"
        assert finished["backend_model"] == "fixture-local:latest"
        assert result["backend"] == "Ollama" and result["model"] == "fixture-local:latest"
    finally:
        for stopping in stoppings:
            stopping.set()
        second_release.set()
        for worker_thread in workers:
            worker_thread.join(timeout=10)
        stop_app(app)


class _BlockingModelHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _write_json(self, payload, *, chunked=False):
        data = json.dumps(payload).encode("utf8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n0\r\n\r\n")
        else:
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        self.wfile.flush()

    def _envelope(self, payload):
        required = set((payload.get("format") or {}).get("required") or [])
        if "script" in required:
            result = {"script": "Resumed script."}
        elif "title" in required:
            result = {"title": "Resumed title", "description": "Resumed description.", "tags": ["fixture"]}
        elif "clips" in required:
            result = {"clips": [{"first": 1, "last": 1}]}
        else:
            raise ValueError("Unexpected model schema in shutdown fixture.")
        return {"done": True, "done_reason": "stop", "response": json.dumps(result)}

    def do_GET(self):
        if self.path != "/api/tags":
            self.send_error(404)
            return
        try:
            self._write_json({"models": [{"name": self.server.model}]})
        except OSError:
            pass

    def do_POST(self):
        if self.path != "/api/generate":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length))
        self.server.requests.append(payload)
        block = self.server.block
        if block:
            self.server.block = False
        try:
            if block and self.server.block_stage == "body":
                data = json.dumps(self._envelope(payload)).encode("utf8")
                split = len(data) // 2
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(f"{split:X}\r\n".encode("ascii") + data[:split] + b"\r\n")
                self.wfile.flush()
                self.server.entered.set()
                self.server.release.wait(20)
                self.wfile.write(f"{len(data) - split:X}\r\n".encode("ascii")
                                 + data[split:] + b"\r\n0\r\n\r\n")
                self.wfile.flush()
                return
            if block:
                self.server.entered.set()
                self.server.release.wait(20)
            if self.server.delay:
                sleep(self.server.delay)
            self._write_json(self._envelope(payload), chunked=True)
        except OSError:
            pass
        finally:
            self.server.done.set()


@contextmanager
def blocking_model_server(monkeypatch, *, block_stage="headers"):
    model = "fixture-local:latest"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _BlockingModelHandler)
    server.daemon_threads = True
    server.model = model
    server.block = True
    server.block_stage = block_stage
    server.delay = 0.0
    server.requests = []
    server.entered = Event()
    server.release = Event()
    server.done = Event()
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("CUEPORCH_OLLAMA_HOST", origin)
    monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", model)
    try:
        yield server, origin
    finally:
        server.release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def workspace_with_real_model_workers(tmp_path, monkeypatch, origin, model="fixture-local:latest"):
    clean_environment(monkeypatch)
    monkeypatch.setenv("CUEPORCH_OLLAMA_HOST", origin)
    monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", model)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps(dict(schema=1, institution="station", works=[])), encoding="utf8")
    database = tmp_path / "workspace.sqlite"
    stops = {}
    real_start_worker = local_model.start_worker

    def start_worker(app, lock_path, label, process, *, ready=None, stopping=None):
        stop = real_start_worker(app, lock_path, label, process, ready=ready, stopping=stopping)
        stops[label] = stop
        return stop

    monkeypatch.setattr(local_model, "start_worker", start_worker)
    monkeypatch.setattr(institution.library_caption_jobs, "start", lambda *args, **kwargs: (lambda: None))
    monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: (lambda: None))
    monkeypatch.setattr(event_replay_captions.ReplayCaptionJobs, "scan", lambda self: None)
    monkeypatch.setattr(event_captions.LiveCaptionJobs, "scan", lambda self: None)
    app = create_app(root, database, OPERATOR, "station")
    return app, root, database, stops


def test_studio_script_real_worker_stop_cancels_blocked_ollama_and_resumes(tmp_path, monkeypatch):
    with blocking_model_server(monkeypatch, block_stage="headers") as (server, origin):
        prior_threads = {thread.ident for thread in threading.enumerate()}
        app, root, database, stops = workspace_with_real_model_workers(tmp_path, monkeypatch, origin)
        active_app = app
        try:
            client = app.test_client()
            brief = dict(brief="Explain the real shutdown fixture.", template="", tone="Direct",
                         length="Short", mode="fresh")
            queued = client.post("/api/studio/scripts", headers=AUTH, json=brief)
            assert queued.status_code == 200, queued.get_data(as_text=True)
            job_id = queued.json["job"]["id"]
            assert server.entered.wait(10), "Studio script worker never reached the blocked model request."
            running = wait_ledger_row(database, job_id, "running")
            assert running["backend_kind"] == "local"
            assert running["backend_provider"] == "Ollama"
            assert running["backend_model"] == "fixture-local:latest"
            worker = next(thread for thread in threading.enumerate()
                          if thread.name == "CuePorch studio script worker"
                          and thread.ident not in prior_threads)
            assert worker.is_alive()

            stop_scripts = stops["CuePorch studio script worker"]
            stop_started = time()
            stop_scripts()
            stop_finished = time()
            assert stop_finished - stop_started < 2.0
            assert not worker.is_alive()
            assert not server.release.is_set()

            paused = wait_ledger_row(database, job_id, "queued")
            with sqlite3.connect(database) as con:
                con.row_factory = sqlite3.Row
                paused_job = dict(con.execute(
                    "SELECT * FROM studio_script_job WHERE id=?", (job_id,)
                ).fetchone())
                results = con.execute(
                    "SELECT count(*) FROM team_ai_result WHERE id=?", (job_id,)
                ).fetchone()[0]
            assert paused_job["state"] == "queued" and paused_job["error"] is None and paused_job["result"] is None
            assert paused["status"] == "queued" and paused["error"] is None
            assert paused["started_at"] == pytest.approx(running["started_at"])
            assert stop_started - 0.05 <= paused["ended_at"] <= stop_finished + 0.05
            assert paused["duration_seconds"] == pytest.approx(paused["ended_at"] - paused["started_at"], abs=0.05)
            assert results == 0

            sleep(0.35)
            still_paused = wait_ledger_row(database, job_id, "queued")
            assert still_paused["duration_seconds"] == pytest.approx(paused["duration_seconds"], abs=1e-6)
            assert still_paused["duration_seconds"] < time() - still_paused["started_at"] - 0.2
            assert not worker.is_alive()

            server.release.set()
            assert server.done.wait(5)
            stop_app(app)
            active_app = None

            server.delay = 0.2
            active_app = create_app(root, database, OPERATOR, "station")
            finished = wait_ledger_row(database, job_id, "ready", timeout=12)
            with sqlite3.connect(database) as con:
                con.row_factory = sqlite3.Row
                finished_job = dict(con.execute(
                    "SELECT * FROM studio_script_job WHERE id=?", (job_id,)
                ).fetchone())
                result = dict(con.execute(
                    "SELECT * FROM team_ai_result WHERE id=?", (job_id,)
                ).fetchone())
            assert finished_job["state"] == "ready" and finished_job["error"] is None
            assert finished_job["result"] == "Resumed script."
            assert finished["status"] == "ready" and finished["error"] is None
            assert finished["started_at"] == pytest.approx(running["started_at"])
            resumed_duration = finished["duration_seconds"] - paused["duration_seconds"]
            assert 0.15 <= resumed_duration < 1.0
            assert (finished["ended_at"] - finished["started_at"]) - finished["duration_seconds"] > 0.3
            assert result["backend"] == "Ollama" and result["model"] == "fixture-local:latest"
        finally:
            server.release.set()
            if active_app is not None:
                stop_app(active_app)


@pytest.mark.parametrize("step", ["ai_details", library_ai_highlights.STEP])
def test_video_draft_real_worker_stop_cancels_blocked_ollama_and_requeues(tmp_path, monkeypatch, step):
    with blocking_model_server(monkeypatch, block_stage="body") as (server, origin):
        prior_threads = {thread.ident for thread in threading.enumerate()}
        app, root, database, stops = workspace_with_real_model_workers(tmp_path, monkeypatch, origin)
        try:
            work = media_work(root, f"{step}-shutdown-work")
            write_manifest(root, [work])
            version = video_version_key(work)
            if step == library_ai_highlights.STEP:
                media = root / "objects" / next(
                    item["sha256"] for item in work["files"] if item["role"] == "playback")
                monkeypatch.setattr(library_ai_highlights, "video_source", lambda root, cut, stopping=None: (
                    media, {"duration": 2.0, "width": 1280, "height": 720, "audio": True}))
            body = dict(version=version, step=step, source_language="en", apply=False)
            if step == library_ai_highlights.STEP:
                body.update(prompt="Best moment", sample_frames=False)
            response = app.test_client().post(
                f"/api/library/work/{work['id']}/ai-drafts", headers=AUTH, json=body)
            assert response.status_code == 200, response.get_data(as_text=True)
            job_id = response.json["jobs"][step]["id"]
            assert server.entered.wait(10), "Draft worker never reached the blocked model response."
            running = wait_ledger_row(database, job_id, "running")
            assert running["backend_kind"] == "local"
            assert running["backend_provider"] == "Ollama"
            assert running["backend_model"] == "fixture-local:latest"
            worker = next(thread for thread in threading.enumerate()
                          if thread.name == "CuePorch video draft worker"
                          and thread.ident not in prior_threads)
            assert worker.is_alive()

            stop_drafts = stops["CuePorch video draft worker"]
            stop_started = time()
            stop_drafts()
            stop_finished = time()
            assert stop_finished - stop_started < 2.0
            assert not worker.is_alive()
            assert not server.release.is_set()

            paused = wait_ledger_row(database, job_id, "queued")
            with sqlite3.connect(database) as con:
                con.row_factory = sqlite3.Row
                paused_job = dict(con.execute(
                    "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)
                ).fetchone())
                results = con.execute(
                    "SELECT count(*) FROM team_ai_result WHERE id=?", (job_id,)
                ).fetchone()[0]
            assert paused_job["state"] == "queued" and paused_job["error"] is None and paused_job["result"] is None
            assert paused["status"] == "queued" and paused["error"] is None
            assert paused["started_at"] == pytest.approx(running["started_at"])
            assert stop_started - 0.05 <= paused["ended_at"] <= stop_finished + 0.05
            assert paused["duration_seconds"] == pytest.approx(paused["ended_at"] - paused["started_at"], abs=0.05)
            assert results == 0

            sleep(0.3)
            still_paused = wait_ledger_row(database, job_id, "queued")
            assert still_paused["duration_seconds"] == pytest.approx(paused["duration_seconds"], abs=1e-6)
            assert still_paused["duration_seconds"] < time() - still_paused["started_at"] - 0.15
            assert not worker.is_alive()
            server.release.set()
            assert server.done.wait(5)
        finally:
            server.release.set()
            stop_app(app)


def test_worker_stop_times_out_for_unresponsive_handler(tmp_path, monkeypatch):
    label = "CuePorch unresponsive fixture worker"
    replacement_label = "CuePorch replacement fixture worker"
    lock_path = tmp_path / "unresponsive.lock"
    entered = Event()
    release = Event()
    exited = Event()
    blocked_write = Event()
    replacement_entered = Event()
    errors = []

    class Logger:
        def error(self, message, *args):
            errors.append(message % args if args else message)

        def exception(self, message, *args):
            errors.append(message % args if args else message)

    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)

    def unresponsive(stopping):
        entered.set()
        release.wait()
        try:
            local_model.check_worker_write()
        except local_model.WorkerInactive:
            blocked_write.set()
        finally:
            exited.set()

    stop = local_model.start_worker(
        SimpleNamespace(logger=Logger()), lock_path, label, unresponsive,
        ready=lambda: True,
    )
    worker = None
    try:
        assert entered.wait(5)
        worker = next(thread for thread in threading.enumerate() if thread.name == label)
        assert worker.daemon
        started = monotonic()
        status = stop()
        assert monotonic() - started < 2.0
        assert worker.is_alive() and not status.stopped
        assert status.state == "abandoned" and status.lock_held
        assert len(errors) == 1
        assert label in errors[0] and "did not stop" in errors[0]
        assert [item.label for item in local_model.unhealthy_workers()] == [label]
        with pytest.raises(LockTimeout):
            with FileLock(lock_path, timeout=0):
                pass
        with pytest.raises(local_model.WorkerUnavailable, match=label):
            local_model.start_worker(
                SimpleNamespace(logger=Logger()), lock_path, replacement_label,
                lambda stopping: replacement_entered.set(), ready=lambda: True,
            )
        assert not any(thread.name == replacement_label for thread in threading.enumerate())
        again = stop()
        assert not again.stopped and again.state == "abandoned"
        assert len(errors) == 1
        release.set()
        assert exited.wait(5)
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert blocked_write.is_set()
        stopped = stop()
        assert stopped.stopped and stopped.state == "stopped" and not stopped.lock_held
        assert local_model.unhealthy_workers() == []
        replacement_stop = local_model.start_worker(
            SimpleNamespace(logger=Logger()), lock_path, replacement_label,
            lambda stopping: replacement_entered.set(), ready=lambda: True,
        )
        assert replacement_entered.wait(5)
        final = replacement_stop()
        assert final.stopped and final.state == "stopped"
    finally:
        release.set()
        if worker is not None:
            worker.join(timeout=5)
            assert not worker.is_alive()


def test_same_process_workers_share_workspace_lock_and_hand_off(tmp_path):
    label = "CuePorch shared workspace fixture worker"
    lock_path = tmp_path / "shared.lock"
    errors = []

    class Logger:
        def error(self, message, *args):
            errors.append(message % args if args else message)

        def exception(self, message, *args):
            errors.append(message % args if args else message)

    entered = Event()
    release = Event()
    first_done = Event()
    second_entered = Event()

    def first(stopping):
        entered.set()
        assert release.wait(5)
        first_done.set()

    def second(stopping):
        second_entered.set()
        stopping.wait(5)

    first_stop = local_model.start_worker(
        SimpleNamespace(logger=Logger()), lock_path, label, first, ready=lambda: True,
    )
    second_stop = None
    try:
        assert entered.wait(5)
        second_stop = local_model.start_worker(
            SimpleNamespace(logger=Logger()), lock_path, label, second, ready=lambda: True,
        )
        sleep(1.3)
        workers = [thread for thread in threading.enumerate() if thread.name == label]
        assert len(workers) == 2 and all(thread.is_alive() for thread in workers)
        assert [item.label for item in local_model.active_workers()] == [label, label]
        assert local_model.unhealthy_workers() == []
        assert errors == []

        release.set()
        assert first_done.wait(5)
        first_status = first_stop()
        assert first_status.stopped and first_status.state == "stopped" and not first_status.lock_held
        assert second_entered.wait(5)
        second_status = second_stop()
        assert second_status.stopped and second_status.state == "stopped" and not second_status.lock_held
        assert label not in {item.label for item in local_model.active_workers()}
    finally:
        release.set()
        first_stop()
        if second_stop is not None:
            second_stop()


def test_highlight_frame_sampling_cancels_between_frames(tmp_path, monkeypatch):
    stopping = Event()
    seen = []

    def video_source(root, cut, *, stopping=None):
        seen.append(("source", stopping))
        return tmp_path / "source.mp4", {"duration": 2.0, "width": 1280, "height": 720, "audio": True}

    def run_media(args, timeout=None, stopping=None):
        seen.append(("frame", stopping))
        assert stopping is not None
        stopping.set()
        return subprocess.CompletedProcess(args, 0, b"jpeg", b"")

    monkeypatch.setattr(library_ai_highlights, "video_source", video_source)
    monkeypatch.setattr(library_ai_highlights, "run_media", run_media)
    monkeypatch.setattr(local_model, "generate",
                        lambda *args, **kwargs: pytest.fail("Model was called after cancellation."))
    cues = [{"start": 0, "end": 1800, "text": "First"}, {"start": 2000, "end": 3800, "text": "Second"}]
    job = {"prompt": "Choose one moment.", "highlight_context": json.dumps({"sample_frames": True})}
    with pytest.raises(InterruptedError):
        library_ai_highlights.generate(tmp_path, {"id": "fixture"}, job, cues, "[]", stopping=stopping)
    assert seen == [("source", stopping), ("frame", stopping)]


def test_highlight_frame_sampling_real_worker_stop_cancels_and_requeues(tmp_path, monkeypatch):
    prior_threads = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", "")
    app, root, database, stops = workspace_with_real_model_workers(
        tmp_path, monkeypatch, "http://127.0.0.1:11434")
    try:
        work = media_work(root, "highlight-frame-shutdown")
        write_manifest(root, [work])
        version = video_version_key(work)
        media = root / "objects" / next(
            item["sha256"] for item in work["files"] if item["role"] == "playback")
        sampling = Event()
        frames = []

        def video_source(root_arg, cut, *, stopping=None):
            assert stopping is not None
            return media, {"duration": 2.0, "width": 1280, "height": 720, "audio": True}

        def blocking_frame(args, timeout=None, stopping=None):
            assert stopping is not None
            frames.append(stopping)
            sampling.set()
            if not stopping.wait(10):
                raise AssertionError("Highlight frame sampling was not cancelled.")
            raise InterruptedError("The highlight frame sampling was interrupted.")

        monkeypatch.setattr(library_ai_highlights, "video_source", video_source)
        monkeypatch.setattr(library_ai_highlights, "run_media", blocking_frame)
        monkeypatch.setattr(local_model, "generate",
                            lambda *args, **kwargs: pytest.fail("Model was called after interruption."))
        response = app.test_client().post(
            f"/api/library/work/{work['id']}/ai-drafts", headers=AUTH,
            json=dict(version=version, step=library_ai_highlights.STEP, source_language="en",
                      prompt="Best moment", apply=False, sample_frames=True),
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        job_id = response.json["jobs"][library_ai_highlights.STEP]["id"]
        assert sampling.wait(10), "Highlight worker never began frame sampling."
        running = wait_ledger_row(database, job_id, "running")
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch video draft worker"
                      and thread.ident not in prior_threads)
        assert worker.is_alive() and len(frames) == 1
        stop_drafts = stops["CuePorch video draft worker"]
        stop_started = time()
        stop_drafts()
        stop_finished = time()
        assert stop_finished - stop_started < 2.0
        assert not worker.is_alive()
        paused = wait_ledger_row(database, job_id, "queued")
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            paused_job = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)
            ).fetchone())
            results = con.execute(
                "SELECT count(*) FROM team_ai_result WHERE id=?", (job_id,)
            ).fetchone()[0]
        assert paused_job["state"] == "queued" and paused_job["error"] is None and paused_job["result"] is None
        assert paused["status"] == "queued" and paused["error"] is None
        assert paused["started_at"] == pytest.approx(running["started_at"])
        assert stop_started - 0.05 <= paused["ended_at"] <= stop_finished + 0.05
        assert paused["duration_seconds"] == pytest.approx(paused["ended_at"] - paused["started_at"], abs=0.05)
        assert results == 0
    finally:
        stop_app(app)


def test_video_probe_cancellation_propagates_without_caching(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    content = b"fixture video"
    digest = hashlib.sha256(content).hexdigest()
    media = root / "objects" / digest
    media.write_bytes(content)
    cut = {"files": [{"role": "playback", "format": "mp4", "sha256": digest}]}
    stopping = Event()
    calls = []

    def run_media(args, timeout=None, stopping=None):
        calls.append(stopping)
        if len(calls) == 1:
            assert stopping is not None
            stopping.set()
            raise InterruptedError("The service is closing.")
        return subprocess.CompletedProcess(
            args, 0, b"",
            b"Duration: 00:00:02.000, start: 0.000000, bitrate: 1 kb/s\n"
            b"Stream #0:0: Video: h264 (High), yuv420p, 320x180, 30 fps, 30 tbr\n",
        )

    monkeypatch.setattr(media_tools, "run_media", run_media)
    with pytest.raises(InterruptedError):
        library_timeline.video_source(root, cut, stopping=stopping)
    assert calls[0] is stopping
    info = media_tools.video_properties(str(media))
    assert info["duration"] == pytest.approx(2.0)
    assert info["width"] == 320 and info["height"] == 180
    assert calls[1] is None


def test_dubbing_discovery_propagates_cancellation_without_caching(monkeypatch):
    stopping = Event()
    calls = []

    def cancel_media(args, timeout=None, stopping=None):
        calls.append(stopping)
        assert stopping is not None
        raise InterruptedError("The service is closing.")

    monkeypatch.setattr(library_ai_dubbing, "_FLITE_BACKEND_CACHE", {})
    monkeypatch.setattr(library_ai_dubbing, "_VOICE_CACHE", {})
    monkeypatch.setattr(library_ai_dubbing.shutil, "which", lambda *args, **kwargs: "ffmpeg")
    monkeypatch.setattr(library_ai_dubbing, "run_media", cancel_media)
    with pytest.raises(InterruptedError):
        library_ai_dubbing.flite_backend(stopping)
    with pytest.raises(InterruptedError):
        library_ai_dubbing.installed_voices("flite", stopping)
    with pytest.raises(InterruptedError):
        library_ai_dubbing.installed_voices("sapi", stopping)
    with pytest.raises(InterruptedError):
        library_ai_dubbing.installed_voices("say", stopping)
    assert library_ai_dubbing._FLITE_BACKEND_CACHE == {}
    assert library_ai_dubbing._VOICE_CACHE == {}
    assert calls == [stopping, stopping, stopping, stopping]

    def success_media(args, timeout=None, stopping=None):
        calls.append(stopping)
        return subprocess.CompletedProcess(args, 0, b"Samantha en_US # fixture\n", b"")

    monkeypatch.setattr(library_ai_dubbing, "run_media", success_media)
    found = library_ai_dubbing.installed_voices("say")
    assert found == [{"id": "say:Samantha", "label": "Samantha", "language": "en-us"}]
    assert calls[-1] is None
    count = len(calls)
    assert library_ai_dubbing.installed_voices("say") == found
    assert len(calls) == count


def test_dubbing_render_threads_stopping_to_probe_and_discovery(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    work = media_work(root, "dubbing-stop-work")
    caption_digest = next(item["sha256"] for item in work["files"] if item["role"] == "caption")
    stopping = Event()
    seen = []

    def properties(path, *, stopping=None):
        seen.append(("video", stopping))
        return {"duration": 2.0}

    def matching(language, stopping=None):
        seen.append(("voices", stopping))
        raise InterruptedError("Dubbing was interrupted.")

    monkeypatch.setattr(library_ai_dubbing, "video_properties", properties)
    monkeypatch.setattr(library_ai_dubbing, "matching_voices", matching)
    job = {"source_language": "en", "prompt": "fixture-voice", "source_digest": caption_digest}
    with pytest.raises(InterruptedError):
        library_ai_dubbing.render(root, work, job, tmp_path, stopping)
    assert seen == [("video", stopping), ("voices", stopping)]


def test_caption_translation_preserves_local_model_cancellation(monkeypatch):
    stopping = Event()
    observed = []

    def cancel_model(origin, model, *, stopping=None):
        observed.append((origin, model, stopping))
        raise local_model._Cancelled("The local model request was interrupted.")

    monkeypatch.setattr(caption_adapter, "translation_runtime", lambda: (
        ["textflowkit"], {"TEXTFLOWKIT_TRANSLATE_MODEL": "fixture-translate-model",
                          "TEXTFLOWKIT_OLLAMA_HOST": "http://127.0.0.1:11434"},
    ))
    monkeypatch.setattr(caption_adapter, "require_local_model", cancel_model)
    monkeypatch.setattr(
        caption_adapter, "wait_for_transcription",
        lambda *args, **kwargs: pytest.fail("Translation continued after model verification was interrupted."),
    )
    with pytest.raises(local_model._Cancelled):
        caption_adapter.translate_cues([{"text": "Hello"}], "es", stopping)
    assert observed == [("http://127.0.0.1:11434", "fixture-translate-model", stopping)]


def test_abandoned_worker_cannot_write_after_stop_returns(tmp_path, monkeypatch):
    prior_threads = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", "")
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    app, root, database, stops = workspace_with_real_model_workers(
        tmp_path, monkeypatch, "http://127.0.0.1:11434")
    release = Event()
    try:
        work = media_work(root, "abandoned-draft-write")
        write_manifest(root, [work])
        version = video_version_key(work)
        entered = Event()

        def stalled_draft(root_arg, work_arg, job, stopping=None):
            entered.set()
            release.wait(10)
            return {"title": "Stale title", "description": "Stale description", "tags": []}

        monkeypatch.setattr(library_ai_drafts, "draft_from_track", stalled_draft)
        response = app.test_client().post(
            f"/api/library/work/{work['id']}/ai-drafts", headers=AUTH,
            json=dict(version=version, step="ai_details", source_language="en", apply=False),
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        job_id = response.json["jobs"]["ai_details"]["id"]
        assert entered.wait(10), "Draft worker never reached the stalled handler."
        wait_ledger_row(database, job_id, "running")
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch video draft worker"
                      and thread.ident not in prior_threads)
        stop_drafts = stops["CuePorch video draft worker"]
        status = stop_drafts()
        assert not status.stopped and status.state == "abandoned" and status.lock_held
        assert set(status.as_dict()) == {"label", "state", "stopped", "lock_held"}
        ready = app.test_client().get("/ready")
        assert_sanitized_ready(
            ready, label="CuePorch video draft worker",
            forbidden=(str(root), json.dumps(str(root))[1:-1],
                       str(tmp_path), json.dumps(str(tmp_path))[1:-1]),
        )
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_before = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_before = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_details'",
                (job_id,)).fetchone())
            results_before = con.execute(
                "SELECT count(*) FROM team_ai_result WHERE id=?", (job_id,)).fetchone()[0]
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_after = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_after = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_details'",
                (job_id,)).fetchone())
            results_after = con.execute(
                "SELECT count(*) FROM team_ai_result WHERE id=?", (job_id,)).fetchone()[0]
        assert draft_after == draft_before
        assert ledger_after == ledger_before
        assert draft_after["state"] == "running" and draft_after["result"] is None
        assert ledger_after["status"] == "running"
        assert results_before == results_after == 0
        final = stop_drafts()
        assert final.stopped and final.state == "stopped" and not final.lock_held
        assert app.test_client().get("/ready").status_code == 200
    finally:
        release.set()
        stop_app(app)


def test_sealed_highlight_worker_discards_staged_collection(tmp_path, monkeypatch):
    prior_threads = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", "")
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    app, root, database, stops = workspace_with_real_model_workers(
        tmp_path, monkeypatch, "http://127.0.0.1:11434")
    release = Event()
    staged = Event()
    real_save = library_ai_highlights.save
    try:
        work = media_work(root, "sealed-highlight")
        work["provider"] = "cueporch-upload"
        work["source_url"] = ""
        write_manifest(root, [work])
        version = video_version_key(work)
        caption_digest = next(
            item["sha256"] for item in work["files"] if item["role"] == "caption")
        media = root / "objects" / next(
            item["sha256"] for item in work["files"] if item["role"] == "playback")
        job_id = "highlight-sealed"
        with db_tx(database) as con:
            insert_action(con, job_id, "ai_highlights", {"work": work["id"]})
            con.execute(
                """INSERT INTO library_ai_draft(id,work,version,step,source_language,source_digest,
                    baseline,apply_now,requested_by,requested_member,created,state,result,error,prompt,
                    highlight_context) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job_id, work["id"], version, "ai_highlights", "en", caption_digest, "", 1,
                 "operator", None, 100.0, "rendering",
                 json.dumps({"clips": [{"start": 0, "end": 2000}], "duration": 2000}),
                 None, "Best moment", json.dumps({"sample_frames": False})),
            )
            ai_usage.record(con, job_id, "ai_highlights", ("Ollama", "fixture-local:latest"),
                            status="rendering", work=work["id"], language="en", cues=2,
                            started_at=100.0, ended_at=105.0, duration_seconds=5.0,
                            audio_seconds=2.0, tokens=20, actor="operator",
                            metadata={"queued_at": 100.0, "captured": "generation"})
        monkeypatch.setattr(
            library_ai_highlights, "video_source",
            lambda root_arg, work_arg, *, stopping=None: (
                media, {"duration": 2.0, "width": 1280, "height": 720, "audio": True}),
        )

        def fake_render(target, clips, size, color, music=None, stopping=None, *, credit_metadata=None):
            Path(target).write_bytes(b"highlight video")
            return 2.0

        def fake_screening(original, screening, stopping=None, *, credit_metadata=None):
            Path(screening).write_bytes(b"highlight screening")

        monkeypatch.setattr(library_ai_highlights, "render", fake_render)
        monkeypatch.setattr(library_ai_highlights, "prepare_screening", fake_screening)

        def stalled_save(*args, **kwargs):
            outcome = real_save(*args, **kwargs)
            staged.set()
            assert release.wait(10)
            return outcome

        monkeypatch.setattr(library_ai_highlights, "save", stalled_save)
        manifest_before = (root / "manifest.json").read_bytes()
        objects_before = {path.name for path in (root / "objects").iterdir() if path.is_file()}
        assert staged.wait(10), "Highlight worker never staged its collection publication."
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch video draft worker"
                      and thread.ident not in prior_threads)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_before = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_before = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_highlights'",
                (job_id,)).fetchone())
        stop_drafts = stops["CuePorch video draft worker"]
        status = stop_drafts()
        assert not status.stopped and status.state == "abandoned" and status.lock_held
        assert_sanitized_ready(
            app.test_client().get("/ready"), label="CuePorch video draft worker",
            forbidden=(str(root), json.dumps(str(root))[1:-1],
                       str(tmp_path), json.dumps(str(tmp_path))[1:-1]),
        )
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert (root / "manifest.json").read_bytes() == manifest_before
        assert {path.name for path in (root / "objects").iterdir() if path.is_file()} == objects_before
        assert not [path for path in (root / "objects").iterdir() if path.is_dir()]
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_after = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_after = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_highlights'",
                (job_id,)).fetchone())
            placement = con.execute(
                "SELECT 1 FROM library_placement WHERE work=?",
                (library_ai_highlights.work_id("station", "cueporch-upload", job_id),)
            ).fetchone()
            details = con.execute(
                "SELECT 1 FROM library_video_details WHERE work=?",
                (library_ai_highlights.work_id("station", "cueporch-upload", job_id),)
            ).fetchone()
        assert draft_after == draft_before and draft_after["state"] == "rendering"
        assert ledger_after == ledger_before and ledger_after["status"] == "rendering"
        assert placement is None and details is None
        new_uid = library_ai_highlights.work_id("station", "cueporch-upload", job_id)
        assert app.test_client().get(f"/api/library/work/{new_uid}", headers=AUTH).status_code == 404
        probe = FileLock(root / ".catalog.lock")
        probe.acquire(timeout=0)
        probe.release()
        final = stop_drafts()
        assert final.stopped and final.state == "stopped" and not final.lock_held
    finally:
        release.set()
        stop_app(app)


def test_timeline_worker_timeout_blocks_post_stop_job_update(tmp_path, monkeypatch):
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    work = media_work(root, "timeline-timeout")
    write_manifest(root, [work])
    version = video_version_key(work)
    media = root / "objects" / next(
        item["sha256"] for item in work["files"] if item["role"] == "playback")
    database = tmp_path / "timeline.sqlite"
    with sqlite3.connect(database) as con:
        con.executescript(
            timeline_jobs.SCHEMA
            + "CREATE TABLE timeline_project(id TEXT PRIMARY KEY, actor TEXT, title TEXT,"
              " added TEXT, published INTEGER);"
        )

    def tx(*, write=True):
        return db_tx(database, write=write)

    contents = json.dumps({
        "ratio": "16:9", "color": "182629", "music": None, "brand": None,
        "clips": [{"work": work["id"], "cut": version, "start": 0, "end": 1000}],
    })
    with tx() as con:
        con.execute(
            "INSERT INTO video_editor_job VALUES(?,?,?,?,?,?,'queued',NULL,NULL)",
            ("job-1", work["id"], "operator", "revision-1", version, contents),
        )
    entered = Event()
    release = Event()
    manifest_before = (root / "manifest.json").read_bytes()
    objects_before = {path.name for path in (root / "objects").iterdir() if path.is_file()}

    def video_source(root_arg, cut, *, stopping=None):
        return media, {"duration": 1.0, "width": 1280, "height": 720, "audio": False}

    def blocked_render(target, clips, size, color, music=None, stopping=None, *, credit_metadata=None):
        assert stopping is not None
        entered.set()
        assert release.wait(10)
        Path(target).write_bytes(b"timeline render")
        return 1.0

    def fake_screening(original, screening, stopping=None, *, credit_metadata=None):
        Path(screening).write_bytes(b"timeline screening")

    monkeypatch.setattr(timeline_jobs, "video_source", video_source)
    monkeypatch.setattr(timeline_jobs, "render", blocked_render)
    monkeypatch.setattr(timeline_jobs, "prepare_screening", fake_screening)
    prior_threads = {thread.ident for thread in threading.enumerate()}
    start = timeline_jobs.register(
        Flask("timeline-timeout"), tx, lambda: "operator", lambda con, uid: work,
        root, lambda updated: None,
    )
    stop = start()
    try:
        assert entered.wait(10)
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch editor" and thread.ident not in prior_threads)
        status = stop()
        assert not status.stopped and status.state == "abandoned" and status.lock_held
        assert worker.is_alive()
        assert "CuePorch editor" in {item.label for item in local_model.active_workers()}
        assert [item.label for item in local_model.unhealthy_workers()] == ["CuePorch editor"]
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        with tx(write=False) as con:
            row = con.execute(
                "SELECT state,result,error FROM video_editor_job WHERE id='job-1'").fetchone()
        assert dict(row) == {"state": "rendering", "result": None, "error": None}
        assert (root / "manifest.json").read_bytes() == manifest_before
        assert {path.name for path in (root / "objects").iterdir() if path.is_file()} == objects_before
        assert "CuePorch editor" not in {item.label for item in local_model.unhealthy_workers()}
        final = stop()
        assert final.stopped and final.state == "stopped" and not final.lock_held
    finally:
        release.set()
        stop()


def test_file_link_worker_timeout_blocks_post_stop_rendition_and_state(tmp_path, monkeypatch):
    prior_threads = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", "")
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    app, root, database, stops = workspace_with_real_model_workers(
        tmp_path, monkeypatch, "http://127.0.0.1:11434")
    release = Event()
    entered = Event()
    first_probe = [True]
    try:
        work = media_work(root, str(uuid.uuid4()), add_caption=False)
        work["provider"] = "cueporch-upload"
        work["source_url"] = ""
        write_manifest(root, [work])
        version = video_version_key(work)
        source_digest = next(
            item["sha256"] for item in work["files"] if item["role"] == "playback")
        client = app.test_client()
        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}
        updated = client.put(
            f"/api/library/work/{work['id']}/privacy", headers=AUTH, json=privacy)
        assert updated.status_code == 200, updated.get_data(as_text=True)
        probe_output = (
            b"Duration: 00:00:02.000, start: 0.000000, bitrate: 1 kb/s\n"
            b"Stream #0:0: Video: h264 (High), yuv420p, 1280x720, 30 fps, 30 tbr\n"
            b"Stream #0:1: Audio: aac, 48000 Hz, stereo, fltp\n"
        )

        def run_media(args, timeout=None, stopping=None):
            if "-hide_banner" in args:
                if first_probe[0]:
                    first_probe[0] = False
                    entered.set()
                    assert release.wait(10)
                return subprocess.CompletedProcess(args, 0, b"", probe_output)
            if "-c:v" in args:
                Path(args[-1]).write_bytes(b"rendition")
                return subprocess.CompletedProcess(args, 0, b"", b"")
            output = Path(args[-1])
            output.parent.joinpath("dash.mpd").write_bytes(b"dash")
            output.parent.joinpath("hls.m3u8").write_bytes(b"hls")
            return subprocess.CompletedProcess(args, 0, b"", b"")

        monkeypatch.setattr(media_tools, "run_media", run_media)
        monkeypatch.setattr(file_link_media, "run_media", run_media)
        media_tools._video_properties.cache_clear()
        manifest_before = (root / "manifest.json").read_bytes()
        posted = client.post(
            f"/api/library/work/{work['id']}/file-links", headers=AUTH,
            json={"version": version},
        )
        assert posted.status_code == 202, posted.get_data(as_text=True)
        assert entered.wait(10), "File link worker never reached the media probe."
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch file links"
                      and thread.ident not in prior_threads)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            row_before = dict(con.execute(
                "SELECT * FROM video_file_link WHERE work=?", (work["id"],)).fetchone())
        assert row_before["state"] == "rendering"
        stop_links = stops["CuePorch file links"]
        status = stop_links()
        assert not status.stopped and status.state == "abandoned" and status.lock_held
        assert worker.is_alive()
        assert "CuePorch file links" in {item.label for item in local_model.active_workers()}
        assert [item.label for item in local_model.unhealthy_workers()] == ["CuePorch file links"]
        assert_sanitized_ready(
            client.get("/ready"), label="CuePorch file links",
            forbidden=(str(root), json.dumps(str(root))[1:-1],
                       str(tmp_path), json.dumps(str(tmp_path))[1:-1]),
        )
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        destination = root / "renditions" / f"{file_link_media.RECIPE}-{source_digest}"
        assert not destination.exists()
        renditions = root / "renditions"
        assert not list(renditions.glob(".render-*")) if renditions.exists() else True
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            row_after = dict(con.execute(
                "SELECT * FROM video_file_link WHERE work=?", (work["id"],)).fetchone())
        assert row_after == row_before
        assert row_after["state"] == "rendering"
        assert row_after["renditions"] is None and row_after["error"] is None
        assert (root / "manifest.json").read_bytes() == manifest_before
        final = stop_links()
        assert final.stopped and final.state == "stopped" and not final.lock_held
        assert "CuePorch file links" not in {item.label for item in local_model.active_workers()}
        assert client.get("/ready").status_code == 200
    finally:
        release.set()
        media_tools._video_properties.cache_clear()
        stop_app(app)


def test_caption_worker_timeout_blocks_post_stop_requeue_and_caption(tmp_path, monkeypatch):
    real_caption_start = library_caption_jobs.start
    real_start_worker = local_model.start_worker
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    app, root, database, _, tx = workspace_without_workers(tmp_path, monkeypatch)
    monkeypatch.setattr(local_model, "start_worker", real_start_worker)
    prior_threads = {thread.ident for thread in threading.enumerate()}
    release = Event()
    entered = Event()
    stop = None
    try:
        work = media_work(root, "caption-timeout", add_caption=False)
        write_manifest(root, [work])
        version = video_version_key(work)
        monkeypatch.setattr(caption_adapter, "command", lambda: ("fixture-textflowkit", {}))

        def blocked_transcribe(collection, media, language=None, stopping=None):
            entered.set()
            assert release.wait(10)
            return VTT, TRANSCRIPT

        monkeypatch.setattr(caption_adapter, "transcribe_caption", blocked_transcribe)
        client = app.test_client()
        queued = client.post(
            f"/api/library/work/{work['id']}/caption-jobs", headers=AUTH,
            json={"version": version},
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"][0]["id"]
        stop = real_caption_start(app, root, tx, lambda work: None)
        assert entered.wait(10), "Caption worker never reached transcription."
        wait_ledger_row(database, job_id, "running")
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch caption worker"
                      and thread.ident not in prior_threads)
        manifest_before = (root / "manifest.json").read_bytes()
        objects_before = {path.name for path in (root / "objects").iterdir() if path.is_file()}
        tracks_before = client.get(
            f"/api/library/work/{work['id']}/audio-tracks", headers=AUTH).json
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            job_before = dict(con.execute(
                "SELECT * FROM caption_job WHERE id=?", (job_id,)).fetchone())
            ledger_before = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=?", (job_id,)).fetchone())
        assert job_before["state"] == "running" and job_before["error"] is None
        assert ledger_before["status"] == "running"
        status = stop()
        assert not status.stopped and status.state == "abandoned" and status.lock_held
        assert worker.is_alive()
        assert "CuePorch caption worker" in {item.label for item in local_model.active_workers()}
        assert [item.label for item in local_model.unhealthy_workers()] == ["CuePorch caption worker"]
        assert_sanitized_ready(
            client.get("/ready"), label="CuePorch caption worker",
            forbidden=(str(root), json.dumps(str(root))[1:-1],
                       str(tmp_path), json.dumps(str(tmp_path))[1:-1]),
        )
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            job_after = dict(con.execute(
                "SELECT * FROM caption_job WHERE id=?", (job_id,)).fetchone())
            ledger_after = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=?", (job_id,)).fetchone())
        assert job_after == job_before
        assert ledger_after == ledger_before
        assert job_after["state"] == "running" and job_after["error"] is None
        assert ledger_after["status"] == "running"
        assert (root / "manifest.json").read_bytes() == manifest_before
        assert {path.name for path in (root / "objects").iterdir() if path.is_file()} == objects_before
        assert client.get(
            f"/api/library/work/{work['id']}/audio-tracks", headers=AUTH).json == tracks_before
        final = stop()
        assert final.stopped and final.state == "stopped" and not final.lock_held
        assert client.get("/ready").status_code == 200
    finally:
        release.set()
        if stop is not None:
            stop()
        stop_app(app)


def test_event_program_worker_timeout_blocks_post_stop_output_and_state(tmp_path, monkeypatch):
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    work = media_work(root, "program-timeout")
    write_manifest(root, [work])
    version = video_version_key(work)
    media = root / "objects" / next(
        item["sha256"] for item in work["files"] if item["role"] == "playback")
    database = tmp_path / "program-timeout.sqlite"
    with sqlite3.connect(database) as con:
        con.executescript(
            event_program.SCHEMA
            + "CREATE TABLE live_event(id TEXT PRIMARY KEY, settings TEXT);"
        )

    def tx(*, write=True):
        return db_tx(database, write=write)

    revision = secrets.token_hex(16)
    opens = int(time()) + 3600
    with tx() as con:
        con.execute(
            "INSERT INTO live_event VALUES('event-1',?)",
            (json.dumps({"visibility": "private"}),),
        )
        con.execute(
            "INSERT INTO live_program VALUES('event-1',?,?,?,'queued',NULL)",
            (opens, revision, json.dumps([{"work": work["id"], "cut": version}])),
        )
    programs = event_program.Programs(
        Flask("program-timeout"), tx, root, database, lambda: [work], SimpleNamespace())
    monkeypatch.setattr(programs, "load", lambda con, sources, visibility: [work])
    entered = Event()
    release = Event()

    def video_source(root_arg, cut, *, stopping=None):
        assert stopping is programs.stopping
        return media, {"duration": 2.0, "audio": False}

    def blocked_render(output, clips, size, color, stopping):
        assert stopping is programs.stopping
        entered.set()
        assert release.wait(10)
        Path(output).write_bytes(b"program output")

    monkeypatch.setattr(event_program, "video_source", video_source)
    monkeypatch.setattr(event_program, "render", blocked_render)
    prior_threads = {thread.ident for thread in threading.enumerate()}
    programs.start(lambda uid: nullcontext(), lambda *args: False, lambda *args, **kwargs: None)
    try:
        assert entered.wait(10)
        workers = {thread.name: thread for thread in threading.enumerate()
                   if thread.name.startswith("CuePorch program ")
                   and thread.ident not in prior_threads}
        assert "CuePorch program render" in workers
        statuses = programs.close()
        renderer = next(item for item in statuses if item.label == "CuePorch program render")
        assert not renderer.stopped and renderer.state == "abandoned" and renderer.lock_held
        assert "CuePorch program render" in {item.label for item in local_model.active_workers()}
        assert [item.label for item in local_model.unhealthy_workers()] == ["CuePorch program render"]
        release.set()
        workers["CuePorch program render"].join(timeout=5)
        assert not workers["CuePorch program render"].is_alive()
        assert not programs.path({"revision": revision}).exists()
        assert not [path for path in programs.directory.iterdir() if path.name.startswith("prepare-")]
        with tx(write=False) as con:
            row = con.execute(
                "SELECT state,error FROM live_program WHERE revision=?", (revision,)).fetchone()
        assert dict(row) == {"state": "preparing", "error": None}
        final = programs.close()
        assert all(item.stopped and item.state == "stopped" for item in final)
    finally:
        release.set()
        programs.close()


def test_nested_lock_timeout_keeps_worker_registered_and_retrying(tmp_path, monkeypatch):
    label = "CuePorch nested timeout fixture worker"
    errors = []

    class Logger:
        def error(self, message, *args):
            errors.append(message % args if args else message)

        def exception(self, message, *args):
            errors.append(message % args if args else message)

    attempted = Event()
    processed = Event()
    calls = []

    def process(stopping):
        calls.append(stopping)
        if len(calls) == 1:
            attempted.set()
            raise LockTimeout(str(tmp_path / "nested.lock"))
        processed.set()
        stopping.wait(5)

    stop = local_model.start_worker(
        SimpleNamespace(logger=Logger()), tmp_path / "worker.lock", label, process,
        ready=lambda: True,
    )
    try:
        assert attempted.wait(5)
        assert processed.wait(5), "Worker exited after a nested lock timeout instead of retrying."
        assert len(calls) == 2
        worker = next(thread for thread in threading.enumerate() if thread.name == label)
        assert worker.is_alive()
        assert label in {item.label for item in local_model.active_workers()}
        assert local_model.unhealthy_workers() == []
        assert any(label in item and "could not process its queue" in item for item in errors), errors
        status = stop()
        assert status.stopped and status.state == "stopped" and not status.lock_held
        assert label not in {item.label for item in local_model.active_workers()}
    finally:
        stop()


def test_ai_draft_chapter_probe_passes_stopping_without_caching(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    work = media_work(root, "chapter-probe-stop")
    caption = next(item["sha256"] for item in work["files"] if item["role"] == "caption")
    media = next(item["sha256"] for item in work["files"] if item["role"] == "playback")
    stopping = Event()
    calls = []
    media_tools._video_properties.cache_clear()

    def run_media(args, timeout=None, stopping=None):
        calls.append(stopping)
        if len(calls) == 1:
            assert stopping is not None
            stopping.set()
            raise InterruptedError("The service is closing.")
        return subprocess.CompletedProcess(
            args, 0, b"",
            b"Duration: 00:00:02.000, start: 0.000000, bitrate: 1 kb/s\n"
            b"Stream #0:0: Video: h264 (High), yuv420p, 320x180, 30 fps, 30 tbr\n",
        )

    monkeypatch.setattr(media_tools, "run_media", run_media)
    monkeypatch.setattr(local_model, "generate",
                        lambda *args, **kwargs: {"chapters": [{"title": "Opening", "cue": 1}]})
    job = {"step": "ai_chapters", "source_digest": caption}
    with pytest.raises(InterruptedError):
        library_ai_drafts.draft_from_track(root, work, job, stopping)
    assert calls == [stopping]
    info = media_tools.video_properties(str(root / "objects" / media))
    assert calls[1] is None
    assert info["width"] == 320 and info["height"] == 180
    media_tools._video_properties.cache_clear()


def test_ai_draft_backend_discovery_passes_stopping_without_caching(monkeypatch):
    stopping = Event()
    calls = []

    def cancel_media(args, timeout=None, stopping=None):
        calls.append(stopping)
        assert stopping is not None
        raise InterruptedError("The service is closing.")

    monkeypatch.setattr(library_ai_dubbing, "_FLITE_BACKEND_CACHE", {})
    monkeypatch.setattr(library_ai_dubbing, "_VOICE_CACHE", {})
    monkeypatch.setattr(library_ai_dubbing, "configured_engine", lambda: "flite")
    monkeypatch.setattr(library_ai_dubbing.shutil, "which", lambda *args, **kwargs: "ffmpeg")
    monkeypatch.setattr(library_ai_dubbing, "run_media", cancel_media)
    job = {"step": library_ai_dubbing.STEP, "source_language": "en", "prompt": "flite:kal"}
    with pytest.raises(InterruptedError):
        library_ai_drafts._backend_for_job(job, stopping)
    assert calls == [stopping]
    assert library_ai_dubbing._FLITE_BACKEND_CACHE == {}
    assert library_ai_dubbing._VOICE_CACHE == {}


def test_file_link_media_passes_stopping_to_every_probe(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    destination = tmp_path / "renditions" / "h264-aac-1-source"
    stopping = Event()
    calls = []
    probe_output = (
        b"Duration: 00:00:02.000, start: 0.000000, bitrate: 1 kb/s\n"
        b"Stream #0:0: Video: h264 (High), yuv420p, 1280x720, 30 fps, 30 tbr\n"
        b"Stream #0:1: Audio: aac, 48000 Hz, stereo, fltp\n"
    )

    def run_media(args, timeout=None, stopping=None):
        calls.append((list(args), stopping))
        if "-hide_banner" in args:
            return subprocess.CompletedProcess(args, 0, b"", probe_output)
        if "-c:v" in args:
            Path(args[-1]).write_bytes(b"rendition")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        output = Path(args[-1])
        output.parent.joinpath("dash.mpd").write_bytes(b"dash")
        output.parent.joinpath("hls.m3u8").write_bytes(b"hls")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(media_tools, "run_media", run_media)
    monkeypatch.setattr(file_link_media, "run_media", run_media)
    rendered = file_link_media.variants(source, destination, stopping)
    assert [item["name"] for item in rendered] == ["720p.mp4", "540p.mp4", "360p.mp4", "240p.mp4"]
    assert (destination / "renditions.json").is_file()
    probes = [entry for entry in calls if "-hide_banner" in entry[0]]
    assert len(probes) == 6
    assert all(seen is stopping for _, seen in probes)
    assert all(seen is stopping for _, seen in calls)


def test_file_link_media_cancelled_probe_is_not_cached(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    stopping = Event()
    calls = []

    def run_media(args, timeout=None, stopping=None):
        calls.append(stopping)
        if len(calls) == 1:
            assert stopping is not None
            stopping.set()
            raise InterruptedError("The service is closing.")
        return subprocess.CompletedProcess(
            args, 0, b"",
            b"Duration: 00:00:02.000, start: 0.000000, bitrate: 1 kb/s\n"
            b"Stream #0:0: Video: h264 (High), yuv420p, 320x180, 30 fps, 30 tbr\n",
        )

    monkeypatch.setattr(media_tools, "run_media", run_media)
    destination = tmp_path / "renditions" / "cancelled"
    with pytest.raises(InterruptedError):
        file_link_media.variants(source, destination, stopping)
    assert not destination.exists()
    info = media_tools.video_properties(str(source))
    assert calls == [stopping, None]
    assert info["width"] == 320 and info["height"] == 180
    media_tools._video_properties.cache_clear()


def test_timeline_worker_passes_stopping_to_source_probe(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    work = media_work(root, "timeline-cancel-source")
    write_manifest(root, [work])
    version = video_version_key(work)
    database = tmp_path / "timeline.sqlite"
    with sqlite3.connect(database) as con:
        con.executescript(
            timeline_jobs.SCHEMA
            + "CREATE TABLE timeline_project(id TEXT PRIMARY KEY, actor TEXT, title TEXT,"
              " added TEXT, published INTEGER);"
        )

    def tx(*, write=True):
        return db_tx(database, write=write)

    contents = json.dumps({
        "ratio": "16:9", "color": "182629", "music": None, "brand": None,
        "clips": [{"work": work["id"], "cut": version, "start": 0, "end": 1000}],
    })
    with tx() as con:
        con.execute(
            "INSERT INTO video_editor_job VALUES(?,?,?,?,?,?,'queued',NULL,NULL)",
            ("job-1", work["id"], "operator", "revision-1", version, contents),
        )
    entered = Event()
    seen = []

    def video_source(root_arg, cut, *, stopping=None):
        seen.append(stopping)
        assert stopping is not None
        entered.set()
        if not stopping.wait(10):
            raise AssertionError("Timeline source probe was not cancelled.")
        raise InterruptedError("The timeline render was interrupted.")

    monkeypatch.setattr(timeline_jobs, "video_source", video_source)
    prior_threads = {thread.ident for thread in threading.enumerate()}
    start = timeline_jobs.register(
        Flask("timeline-cancel"), tx, lambda: "operator", lambda con, uid: work,
        root, lambda updated: None,
    )
    stop = start()
    try:
        assert entered.wait(5)
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch editor" and thread.ident not in prior_threads)
        started = monotonic()
        stop()
        assert monotonic() - started < 2.0
        assert not worker.is_alive()
        assert len(seen) == 1 and seen[0].is_set()
        with tx(write=False) as con:
            row = con.execute(
                "SELECT state,result,error FROM video_editor_job WHERE id='job-1'").fetchone()
        assert dict(row) == {"state": "rendering", "result": None, "error": None}
    finally:
        stop()


def test_event_program_worker_passes_stopping_to_source_probe(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    work = media_work(root, "program-cancel-source")
    write_manifest(root, [work])
    version = video_version_key(work)
    database = tmp_path / "program.sqlite"
    with sqlite3.connect(database) as con:
        con.executescript(
            event_program.SCHEMA
            + "CREATE TABLE live_event(id TEXT PRIMARY KEY, settings TEXT);"
        )

    def tx(*, write=True):
        return db_tx(database, write=write)

    revision = secrets.token_hex(16)
    opens = int(time()) + 3600
    with tx() as con:
        con.execute("INSERT INTO live_event VALUES('event-1',?)", (json.dumps({"visibility": "private"}),))
        con.execute(
            "INSERT INTO live_program VALUES('event-1',?,?,?, 'queued',NULL)",
            (opens, revision, json.dumps([{"work": work["id"], "cut": version}])),
        )
    programs = event_program.Programs(
        Flask("program-cancel"), tx, root, database, lambda: [work], SimpleNamespace())
    monkeypatch.setattr(programs, "load", lambda con, sources, visibility: [work])
    entered = Event()
    seen = []

    def video_source(root_arg, cut, *, stopping=None):
        seen.append(stopping)
        assert stopping is programs.stopping
        entered.set()
        if not stopping.wait(10):
            raise AssertionError("Event program source probe was not cancelled.")
        raise InterruptedError("Event program preparation was interrupted.")

    monkeypatch.setattr(event_program, "video_source", video_source)
    prior_threads = {thread.ident for thread in threading.enumerate()}
    programs.start(lambda uid: nullcontext(), lambda *args: False, lambda *args, **kwargs: None)
    try:
        assert entered.wait(5)
        workers = [thread for thread in threading.enumerate()
                   if thread.name.startswith("CuePorch program ")
                   and thread.ident not in prior_threads]
        assert workers
        started = monotonic()
        programs.close()
        assert monotonic() - started < 2.0
        assert all(not thread.is_alive() for thread in workers)
        assert len(seen) == 1 and seen[0] is programs.stopping
        with tx(write=False) as con:
            row = con.execute(
                "SELECT state,error FROM live_program WHERE revision=?", (revision,)).fetchone()
        assert dict(row) == {"state": "preparing", "error": None}
    finally:
        programs.close()


def test_sealed_chapter_worker_discards_staged_manifest_and_cache(tmp_path, monkeypatch):
    prior_threads = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", "")
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    app, root, database, stops = workspace_with_real_model_workers(
        tmp_path, monkeypatch, "http://127.0.0.1:11434")
    release = Event()
    staged = Event()
    remembered = []
    real_save_result = library_ai_drafts.save_result
    try:
        work = media_work(root, "sealed-chapters")
        write_manifest(root, [work])
        version = video_version_key(work)
        client = app.test_client()
        chapters_before = client.get(
            f"/api/library/work/{work['id']}/chapters", headers=AUTH).json
        manifest_before = (root / "manifest.json").read_bytes()
        objects_before = {path.name for path in (root / "objects").iterdir()}
        monkeypatch.setattr(
            library_ai_drafts, "draft_from_track",
            lambda *args, **kwargs: {"chapters": [{"title": "Staged chapter", "timecode": 0}]},
        )

        def stalled_save_result(*args, **kwargs):
            remember = args[-1]

            def spy(work):
                remembered.append(work["id"])
                remember(work)

            outcome = real_save_result(*args[:-1], spy)
            staged.set()
            assert release.wait(10)
            return outcome

        monkeypatch.setattr(library_ai_drafts, "save_result", stalled_save_result)
        queued = client.post(
            f"/api/library/work/{work['id']}/ai-drafts", headers=AUTH,
            json=dict(version=version, step="ai_chapters", source_language="en", apply=True),
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"]["ai_chapters"]["id"]
        assert staged.wait(10), "Worker never staged the chapter manifest update."
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch video draft worker"
                      and thread.ident not in prior_threads)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_before = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_before = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_chapters'",
                (job_id,)).fetchone())
        assert draft_before["state"] == "running" and draft_before["result"] is None
        assert ledger_before["status"] == "running"

        stop_drafts = stops["CuePorch video draft worker"]
        status = stop_drafts()
        assert not status.stopped and status.state == "abandoned" and status.lock_held
        assert worker.is_alive()
        assert "CuePorch video draft worker" in {item.label for item in local_model.active_workers()}
        assert_sanitized_ready(
            client.get("/ready"), label="CuePorch video draft worker",
            forbidden=(str(root), json.dumps(str(root))[1:-1],
                       str(tmp_path), json.dumps(str(tmp_path))[1:-1]),
        )
        assert (root / "manifest.json").read_bytes() == manifest_before

        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert (root / "manifest.json").read_bytes() == manifest_before
        assert client.get(
            f"/api/library/work/{work['id']}/chapters", headers=AUTH).json == chapters_before
        assert {path.name for path in (root / "objects").iterdir()} == objects_before
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_after = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_after = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_chapters'",
                (job_id,)).fetchone())
        assert draft_after == draft_before
        assert ledger_after == ledger_before
        assert remembered == []
        probe = FileLock(root / ".catalog.lock")
        probe.acquire(timeout=0)
        probe.release()
        final = stop_drafts()
        assert final.stopped and final.state == "stopped" and not final.lock_held
        assert client.get("/ready").status_code == 200
    finally:
        release.set()
        stop_app(app)


def test_chapter_worker_aborts_catalog_lock_wait_on_stop_and_requeues(tmp_path, monkeypatch):
    prior_threads = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", "")
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 1.0)
    app, root, database, stops = workspace_with_real_model_workers(
        tmp_path, monkeypatch, "http://127.0.0.1:11434")
    held = FileLock(root / ".catalog.lock")
    held.acquire(timeout=0)
    held_released = False
    real_catalog_lock = local_model.catalog_lock
    waiting = Event()
    try:
        work = media_work(root, "chapters-lock-wait")
        write_manifest(root, [work])
        version = video_version_key(work)
        manifest_before = (root / "manifest.json").read_bytes()
        monkeypatch.setattr(
            library_ai_drafts, "draft_from_track",
            lambda *args, **kwargs: {"chapters": [{"title": "Blocked chapter", "timecode": 0}]},
        )

        def signaling_catalog_lock(root_arg, timeout=30.0):
            waiting.set()
            return real_catalog_lock(root_arg, timeout=timeout)

        monkeypatch.setattr(local_model, "catalog_lock", signaling_catalog_lock)
        queued = app.test_client().post(
            f"/api/library/work/{work['id']}/ai-drafts", headers=AUTH,
            json=dict(version=version, step="ai_chapters", source_language="en", apply=True),
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"]["ai_chapters"]["id"]
        assert waiting.wait(10), "Chapter worker never attempted the catalog lock."
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch video draft worker"
                      and thread.ident not in prior_threads)
        status = stops["CuePorch video draft worker"]()
        assert status.stopped and status.state == "stopped" and not status.lock_held
        assert not worker.is_alive()
        held.release()
        held_released = True
        probe = FileLock(root / ".catalog.lock")
        probe.acquire(timeout=0)
        probe.release()
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            job = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_chapters'",
                (job_id,)).fetchone())
        assert job["state"] == "queued" and job["error"] is None and job["result"] is None
        assert ledger["status"] == "queued" and ledger["error"] is None
        assert (root / "manifest.json").read_bytes() == manifest_before
    finally:
        if not held_released:
            held.release()
        stop_app(app)


def test_sealed_chapter_worker_discards_staged_manifest_before_publication(tmp_path, monkeypatch):
    prior_threads = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", "")
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    app, root, database, stops = workspace_with_real_model_workers(
        tmp_path, monkeypatch, "http://127.0.0.1:11434")
    release = Event()
    locked = Event()
    real_catalog_lock = local_model.catalog_lock
    try:
        work = media_work(root, "chapters-before-publish")
        write_manifest(root, [work])
        version = video_version_key(work)
        client = app.test_client()
        chapters_before = client.get(
            f"/api/library/work/{work['id']}/chapters", headers=AUTH).json
        manifest_before = (root / "manifest.json").read_bytes()
        objects_before = {path.name for path in (root / "objects").iterdir()}
        monkeypatch.setattr(
            library_ai_drafts, "draft_from_track",
            lambda *args, **kwargs: {"chapters": [{"title": "Unpublished chapter", "timecode": 0}]},
        )

        def paused_catalog_lock(root_arg, timeout=30.0):
            lock = real_catalog_lock(root_arg, timeout=timeout)
            locked.set()
            assert release.wait(10)
            return lock

        monkeypatch.setattr(local_model, "catalog_lock", paused_catalog_lock)
        queued = client.post(
            f"/api/library/work/{work['id']}/ai-drafts", headers=AUTH,
            json=dict(version=version, step="ai_chapters", source_language="en", apply=True),
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"]["ai_chapters"]["id"]
        assert locked.wait(10), "Chapter worker never acquired the catalog lock."
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch video draft worker"
                      and thread.ident not in prior_threads)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_before = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_before = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_chapters'",
                (job_id,)).fetchone())
        stop_drafts = stops["CuePorch video draft worker"]
        status = stop_drafts()
        assert not status.stopped and status.state == "abandoned" and status.lock_held
        assert_sanitized_ready(
            client.get("/ready"), label="CuePorch video draft worker",
            forbidden=(str(root), json.dumps(str(root))[1:-1],
                       str(tmp_path), json.dumps(str(tmp_path))[1:-1]),
        )
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert (root / "manifest.json").read_bytes() == manifest_before
        assert client.get(
            f"/api/library/work/{work['id']}/chapters", headers=AUTH).json == chapters_before
        assert {path.name for path in (root / "objects").iterdir()} == objects_before
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_after = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_after = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature='ai_chapters'",
                (job_id,)).fetchone())
        assert draft_after == draft_before and draft_after["state"] == "running"
        assert ledger_after == ledger_before and ledger_after["status"] == "running"
        probe = FileLock(root / ".catalog.lock")
        probe.acquire(timeout=0)
        probe.release()
        final = stop_drafts()
        assert final.stopped and final.state == "stopped" and not final.lock_held
    finally:
        release.set()
        stop_app(app)


def test_sealed_dubbing_worker_discards_staged_objects_and_manifest(tmp_path, monkeypatch):
    prior_threads = {thread.ident for thread in threading.enumerate()}
    monkeypatch.setenv("CUEPORCH_LOCAL_DUBBING", "")
    monkeypatch.setattr(local_model, "WORKER_STOP_TIMEOUT", 0.2)
    app, root, database, stops = workspace_with_real_model_workers(
        tmp_path, monkeypatch, "http://127.0.0.1:11434")
    release = Event()
    staged = Event()
    real_save = library_ai_dubbing.save
    try:
        work = media_work(root, "sealed-dubbing")
        write_manifest(root, [work])
        version = video_version_key(work)
        client = app.test_client()
        monkeypatch.setattr(library_ai_dubbing, "configured_engine", lambda: "sapi")
        monkeypatch.setattr(library_ai_dubbing, "voices", lambda *args, **kwargs: [
            dict(id="fixture-voice", label="Fixture Voice", language="en")
        ])
        wav_data, mp4_data = b"sealed dub wav", b"sealed dub mp4"

        def fake_render(root_arg, work_arg, job, scratch, stopping):
            (scratch / "dub.wav").write_bytes(wav_data)
            (scratch / "dub.mp4").write_bytes(mp4_data)
            return dict(
                source=dict(sha256=hashlib.sha256(wav_data).hexdigest(), bytes=len(wav_data), format="wav"),
                rendition=dict(sha256=hashlib.sha256(mp4_data).hexdigest(), bytes=len(mp4_data), format="mp4"),
                voice="Fixture Voice", backend="Windows Speech", cues=1,
            )

        monkeypatch.setattr(library_ai_dubbing, "render", fake_render)

        def stalled_save(*args, **kwargs):
            outcome = real_save(*args, **kwargs)
            staged.set()
            assert release.wait(10)
            return outcome

        monkeypatch.setattr(library_ai_dubbing, "save", stalled_save)
        manifest_before = (root / "manifest.json").read_bytes()
        objects_before = {path.name for path in (root / "objects").iterdir()}
        tracks_before = client.get(
            f"/api/library/work/{work['id']}/audio-tracks", headers=AUTH).json
        queued = client.post(
            f"/api/library/work/{work['id']}/ai-drafts", headers=AUTH,
            json=dict(version=version, step=library_ai_dubbing.STEP, source_language="en",
                      voice="fixture-voice", apply=True, revision=""),
        )
        assert queued.status_code == 200, queued.get_data(as_text=True)
        job_id = queued.json["jobs"][library_ai_dubbing.STEP]["id"]
        assert staged.wait(10), "Dubbing worker never staged its object and manifest publications."
        worker = next(thread for thread in threading.enumerate()
                      if thread.name == "CuePorch video draft worker"
                      and thread.ident not in prior_threads)
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_before = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_before = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature=?",
                (job_id, library_ai_dubbing.STEP)).fetchone())
        stop_drafts = stops["CuePorch video draft worker"]
        status = stop_drafts()
        assert not status.stopped and status.state == "abandoned" and status.lock_held
        assert_sanitized_ready(
            client.get("/ready"), label="CuePorch video draft worker",
            forbidden=(str(root), json.dumps(str(root))[1:-1],
                       str(tmp_path), json.dumps(str(tmp_path))[1:-1]),
        )
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert (root / "manifest.json").read_bytes() == manifest_before
        assert {path.name for path in (root / "objects").iterdir()} == objects_before
        assert not (root / "objects" / hashlib.sha256(wav_data).hexdigest()).exists()
        assert not (root / "objects" / hashlib.sha256(mp4_data).hexdigest()).exists()
        assert client.get(
            f"/api/library/work/{work['id']}/audio-tracks", headers=AUTH).json == tracks_before
        with sqlite3.connect(database) as con:
            con.row_factory = sqlite3.Row
            draft_after = dict(con.execute(
                "SELECT * FROM library_ai_draft WHERE id=?", (job_id,)).fetchone())
            ledger_after = dict(con.execute(
                "SELECT * FROM ai_usage_ledger WHERE job_id=? AND feature=?",
                (job_id, library_ai_dubbing.STEP)).fetchone())
        assert draft_after == draft_before and draft_after["state"] == "running"
        assert ledger_after == ledger_before and ledger_after["status"] == "running"
        probe = FileLock(root / ".catalog.lock")
        probe.acquire(timeout=0)
        probe.release()
        final = stop_drafts()
        assert final.stopped and final.state == "stopped" and not final.lock_held
    finally:
        release.set()
        stop_app(app)
