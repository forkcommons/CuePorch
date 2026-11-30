"""Durable accounting for completed workspace generation results."""

import json
import time

import caption_adapter
import local_model


SCHEMA = """
CREATE TABLE IF NOT EXISTS team_ai_result(
    id TEXT PRIMARY KEY, workflow TEXT NOT NULL, backend TEXT NOT NULL, model TEXT NOT NULL,
    completed REAL NOT NULL, work TEXT, event TEXT, language TEXT, cues INTEGER);
CREATE INDEX IF NOT EXISTS team_ai_result_completed ON team_ai_result(completed);
"""
WINDOW = 30 * 86400
LIMIT_REACHED = "The workspace's 30-day AI result limit has been reached. Ask the Owner to review AI settings."
LIVE_BACKEND = ("TextFlowKit", "")


def generation_backend():
    runtime = local_model.runtime()
    return "Ollama", runtime[1] if runtime else ""


def translation_backend():
    runtime = caption_adapter.translation_runtime()
    return "TextFlowKit / Ollama", runtime[1]["TEXTFLOWKIT_TRANSLATE_MODEL"].strip() if isinstance(runtime, tuple) else ""


def caption_backend(transcript):
    try:
        metadata = json.loads(transcript) if isinstance(transcript, bytes) else transcript
    except ValueError:
        metadata = None
    engine = metadata.get("engine") if isinstance(metadata, dict) else None
    return "TextFlowKit", engine if isinstance(engine, str) else ""


def limit_reason(con, limit, job=None):
    if limit is None or (job and con.execute("SELECT 1 FROM team_ai_result WHERE id=?", (job,)).fetchone()):
        return None
    used = con.execute("SELECT count(*) FROM team_ai_result WHERE completed>?", (time.time() - WINDOW,)).fetchone()[0]
    return LIMIT_REACHED if used >= limit else None


def record(con, job, workflow, backend, *, work=None, event=None, language=None, cues=None):
    con.execute("""INSERT INTO team_ai_result VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                (job, workflow, *backend, time.time(), work, event, language, cues))


def summary(con, limit):
    breakdown = [dict(row) for row in con.execute("""SELECT backend,model,count(*) AS completed
        FROM team_ai_result WHERE completed>? GROUP BY backend,model ORDER BY backend,model""",
        (time.time() - WINDOW,))]
    return dict(limit=limit, completed=sum(row["completed"] for row in breakdown), backends=breakdown)
