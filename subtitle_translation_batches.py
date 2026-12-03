"""Keep track of subtitle translation requests across selected videos and folder trees."""

from contextlib import closing
import json
import math
import re
import sqlite3
from time import time
from uuid import UUID, uuid4

from flask import abort, request
from werkzeug.exceptions import Conflict, HTTPException

import caption_adapter
import library_caption_jobs
import library_languages
from browser_account_security import private
from cueporch import checksum
from library_trash import hidden
from live_slide_recovery import has_table
from team_ai_policy import restriction


SCHEMA = """
CREATE TABLE IF NOT EXISTS subtitle_translation_batch(
 id TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL, folder TEXT, created REAL NOT NULL,
 selection TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS subtitle_translation_item(
 batch TEXT NOT NULL REFERENCES subtitle_translation_batch(id), work TEXT NOT NULL, title TEXT NOT NULL,
 job TEXT REFERENCES caption_job(id), reason TEXT, PRIMARY KEY(batch,work));
CREATE TABLE IF NOT EXISTS subtitle_translation_archive(
 id TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL, created REAL NOT NULL, record TEXT NOT NULL);
"""
LIMIT = 500
RETRYABLE = {"blocked", "failed", "superseded", "rejected", "skipped"}
REPORT = """SELECT i.work,i.title,i.job,
    CASE WHEN a.status='waiting' AND j.state='queued' THEN 'waiting'
         WHEN a.status='rejected' THEN 'rejected' ELSE coalesce(j.state,'skipped') END AS state,
    coalesce(j.error,i.reason) AS reason
    FROM subtitle_translation_item i LEFT JOIN caption_job j ON j.id=i.job
    LEFT JOIN action a ON a.id=j.id WHERE i.batch=? ORDER BY i.title COLLATE NOCASE,i.work"""


def ids_in_folder(con, folder):
    exists = con.execute("SELECT 1 FROM library_folder WHERE id=?", (folder,)).fetchone()
    if not exists or hidden(con, "folder", folder):
        abort(404, "The selected folder is unavailable.")
    rows = con.execute("""WITH RECURSIVE branch(id) AS (
        SELECT id FROM library_folder WHERE id=?
        UNION
        SELECT f.id FROM library_folder f JOIN branch b ON b.id=f.parent
        WHERE NOT EXISTS (SELECT 1 FROM library_deleted_item d WHERE d.kind='folder' AND d.item=f.id)
    ) SELECT p.work FROM library_placement p JOIN branch ON branch.id=p.folder
      ORDER BY p.work LIMIT ?""", (folder, LIMIT + 1))
    return [row[0] for row in rows]


def report(con, batch):
    return {key: batch[key] for key in ("id", "source", "target", "folder", "created")} | {
        "items": [dict(row) for row in con.execute(REPORT, (batch["id"],))],
    }


def export_history(con):
    archived = []
    if has_table(con, "subtitle_translation_archive"):
        archived = [json.loads(row[0]) for row in con.execute("SELECT record FROM subtitle_translation_archive")]
    active = [report(con, batch) for batch in con.execute("SELECT * FROM subtitle_translation_batch")]
    return sorted(archived + active, key=lambda value: (value["created"], value["id"]))


def archived_report(value):
    uid = str(UUID(value["id"]))
    source = library_languages.language_tag(value["source"])
    target = library_languages.language_tag(value["target"])
    folder, created, items = value["folder"], value["created"], value["items"]
    if (source == target or type(created) not in (int, float) or not math.isfinite(created)
            or (folder is not None and not re.fullmatch(r"[a-f0-9]{32}", folder))
            or not isinstance(items, list) or not 1 <= len(items) <= LIMIT):
        raise ValueError("Invalid archived subtitle translation batch")
    states = RETRYABLE | {"complete", "queued", "running", "waiting"}
    results = []
    seen = set()
    for item in items:
        work = str(UUID(item["work"]))
        title, state, job, reason = (item[key] for key in ("title", "state", "job", "reason"))
        if (work in seen or not isinstance(title, str) or state not in states
                or (job is not None and not re.fullmatch(r"caption-[a-f0-9]{32}", job))
                or (reason is not None and not isinstance(reason, str))):
            raise ValueError("Invalid archived subtitle translation result")
        seen.add(work)
        results.append(dict(work=work, title=title, state=state, job=job, reason=reason))
    return dict(id=uid, source=source, target=target, folder=folder, created=created, items=results)


def restore_history(archive, database):
    rights = archive / "rights-and-routes.json"
    hashes = json.loads((archive / "SHA256.json").read_text(encoding="utf8"))
    if hashes.get(rights.name) != checksum(rights):
        raise ValueError("Portable rights and routes checksum does not match")
    document = json.loads(rights.read_text(encoding="utf8"))
    if not isinstance(document, dict) or document.get("schema") != 1:
        raise ValueError("This archive contains no usable portable subtitle translation history")
    # Archives written before translation history was exported have no such key; they restore nothing.
    history = document.get("subtitle_translation_batches", [])
    if not isinstance(history, list):
        raise ValueError("This archive contains no usable portable subtitle translation history")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)) as con, con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        owner = con.execute("SELECT institution FROM owner").fetchone()
        if owner is None or owner[0] != document.get("institution"):
            raise ValueError("Portable archive and destination institutions do not match")
        restored = 0
        try:
            for value in history:
                record = archived_report(value)
                uid = record["id"]
                active = con.execute("SELECT * FROM subtitle_translation_batch WHERE id=?", (uid,)).fetchone()
                prior = con.execute("SELECT record FROM subtitle_translation_archive WHERE id=?", (uid,)).fetchone()
                if active is not None or prior is not None:
                    saved = report(con, active) if active is not None else json.loads(prior[0])
                    if saved != record:
                        raise ValueError("Subtitle translation history conflicts with a destination batch")
                    continue
                con.execute("INSERT INTO subtitle_translation_archive VALUES(?,?,?,?,?)",
                            (uid, record["source"], record["target"], record["created"], json.dumps(record)))
                restored += 1
        except (HTTPException, TypeError, KeyError, AttributeError, OverflowError) as exc:
            raise ValueError("Invalid portable subtitle translation history") from exc
    return {"restored_batches": restored}


def selection(body):
    works, folder = body.get("works", []), body.get("folder")
    if (not isinstance(works, list) or len(works) > LIMIT
            or any(not isinstance(work, str) or len(work) != 36 for work in works)
            or (folder is not None and (not isinstance(folder, str) or len(folder) != 32))
            or bool(works) == bool(folder)):
        abort(400, f"Choose a folder or up to {LIMIT} selected videos.")
    return sorted(set(works)), folder


def batch_id(value):
    if value is None:
        return str(uuid4())
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        abort(400, "Use a valid subtitle translation request ID.")


def queue_items(con, action, read_works, batch, selected, actor):
    works = {work["id"]: work for work in read_works()}
    for uid in selected:
        work = works.get(uid)
        job, reason = None, None
        if not work or hidden(con, "work", uid) or work.get("asset_type", "video") != "video":
            reason = "This video is unavailable."
        elif not library_caption_jobs.translation_source(work, batch["source"]):
            reason = "This cut has no subtitle track in the source language."
        else:
            try:
                job = library_caption_jobs.queue(con, action, work, actor, source_language=batch["source"],
                                                 target_language=batch["target"])
            except Conflict as error:
                reason = error.description
        con.execute("""INSERT INTO subtitle_translation_item(batch,work,title,job,reason) VALUES(?,?,?,?,?)
            ON CONFLICT(batch,work) DO UPDATE SET title=excluded.title,job=excluded.job,reason=excluded.reason""",
            (batch["id"], uid, work["title"] if work else uid, job, reason))


def register(app, tx, read_works, action, request_actor):
    def require_translation(con, actor):
        denied = restriction(con, "translation", actor[1])
        if denied:
            abort(403, denied)
        if not caption_adapter.translation_runtime():
            abort(409, "Configure TextFlowKit and a local translation model first.")

    @app.route("/api/library/subtitle-translations", methods=("GET", "POST"))
    def subtitle_translations():
        if request.method in ("GET", "HEAD"):
            with tx() as con:
                request_actor(con)
                recent = [dict(row) for row in con.execute("""SELECT * FROM (
                    SELECT b.id,b.source,b.target,b.created,count(i.work) AS items,0 AS restored
                    FROM subtitle_translation_batch b LEFT JOIN subtitle_translation_item i ON i.batch=b.id GROUP BY b.id
                    UNION ALL
                    SELECT id,source,target,created,json_array_length(record,'$.items'),1 FROM subtitle_translation_archive
                    ) ORDER BY created DESC,id LIMIT 30""")]
                for row in recent:
                    if row.pop("restored"):
                        row["restored"] = True
            return private(dict(batches=recent))
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            abort(400, "Specify selected videos and subtitle languages.")
        source = library_languages.language_tag(body.get("source_language"))
        target = library_languages.language_tag(body.get("target_language"))
        if source == target:
            abort(400, "Choose a different target language.")
        works, folder = selection(body)
        uid = batch_id(body.get("id"))
        saved_selection = json.dumps(works)
        with tx() as con:
            actor = request_actor(con)
            existing = con.execute("SELECT * FROM subtitle_translation_batch WHERE id=?", (uid,)).fetchone()
            if existing:
                if (source, target, folder, saved_selection) != (
                    existing["source"], existing["target"], existing["folder"], existing["selection"],
                ):
                    abort(409, "This request ID already belongs to a different subtitle translation batch.")
                return private(report(con, existing))
            if con.execute("SELECT 1 FROM subtitle_translation_archive WHERE id=?", (uid,)).fetchone():
                abort(409, "This request ID belongs to restored subtitle translation history.")
            require_translation(con, actor)
            selected = ids_in_folder(con, folder) if folder else works
            if not 1 <= len(selected) <= LIMIT:
                abort(409, f"Choose a folder with one to {LIMIT} library items.")
            batch = dict(id=uid, source=source, target=target, folder=folder, created=time())
            con.execute("INSERT INTO subtitle_translation_batch VALUES(?,?,?,?,?,?)",
                        (uid, source, target, folder, batch["created"], saved_selection))
            queue_items(con, action, read_works, batch, selected, actor)
            return private(report(con, batch), 201)

    @app.route("/api/library/subtitle-translations/<uuid:batch_id>", methods=("GET", "PUT"))
    def subtitle_translation_batch(batch_id):
        with tx() as con:
            actor = request_actor(con)
            batch = con.execute("SELECT * FROM subtitle_translation_batch WHERE id=?", (str(batch_id),)).fetchone()
            if batch is None:
                archived = con.execute("SELECT record FROM subtitle_translation_archive WHERE id=?", (str(batch_id),)).fetchone()
                if archived is None:
                    abort(404)
                if request.method == "PUT":
                    abort(409, "Restored history is read-only. Start a new translation batch to run these jobs.")
                return private(json.loads(archived[0]) | {"restored": True})
            if request.method == "PUT":
                require_translation(con, actor)
                retry = [row["work"] for row in con.execute(REPORT, (str(batch_id),)) if row["state"] in RETRYABLE]
                queue_items(con, action, read_works, batch, retry, actor)
            return private(report(con, batch))
