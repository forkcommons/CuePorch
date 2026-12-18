"""Durable PeerTube delivery of catalog entries with operator-controlled gates."""

import hashlib
import json
import os
import threading
import time

from filelock import FileLock, Timeout
from peertube_destination import PeerTube, SourceReplacementUnavailable
import library_trash
import library_peer_handoff
from library_protected_media import managed as protected_media_managed
import library_events
from library_languages import tracks_for
from library_actions import sync_edits, title_for
from library_privacy import manages_sharing
from library_thumbnail import selected_thumbnail

SCHEMA = """
CREATE TABLE IF NOT EXISTS publication_job(
 id TEXT PRIMARY KEY,work TEXT NOT NULL,revision TEXT NOT NULL,want_public INTEGER NOT NULL,
 scheduled REAL NOT NULL,status TEXT NOT NULL,remote TEXT,error TEXT,kind TEXT NOT NULL);
"""

# Allow an in-flight publish to complete under PeerTube's existing operation
# timeouts before stop() gives up and reports that the worker is still running.
_STOP_JOIN_TIMEOUT = 60.0


def check_delivery_rights(con, work, public):
    if work.get("asset_type", "video") != "video":
        raise ValueError("Only videos can be delivered to PeerTube")
    if public and manages_sharing(con, work["id"]):
        raise ValueError("This video uses CuePorch viewer links. Its hosted copy stays private.")
    if public and (
        work.get("source_privacy") not in ("public", "anybody")
        or work.get("source_embed_policy") not in ("anywhere", "public")
    ):
        raise ValueError("This work's viewing terms require private delivery")
    if not public and library_trash.designated_public_record(con, work["id"]):
        raise ValueError("Designated public records require a public route")


def enqueue(con, work, public, scheduled=0, kind="work"):
    check_delivery_rights(con, work, public)
    rev = hashlib.sha256(json.dumps(work, sort_keys=True).encode()).hexdigest()
    last = con.execute(
        "SELECT id,revision,want_public,scheduled,kind FROM publication_job WHERE work=? ORDER BY rowid DESC LIMIT 1",
        (work["id"],),
    ).fetchone()
    intent = (rev, int(public), scheduled, kind)
    if last and tuple(last)[1:] == intent:
        return last[0]
    job = hashlib.sha256(
        json.dumps([work["id"], *intent, last[0] if last else None]).encode()
    ).hexdigest()
    con.execute(
        "UPDATE publication_job SET status='superseded' WHERE work=? AND status IN ('queued','waiting')",
        (work["id"],),
    )
    con.execute(
        "INSERT OR IGNORE INTO publication_job VALUES(?,?,?,?,?,'queued',NULL,NULL,?)",
        (job, work["id"], rev, public, scheduled, kind),
    )
    return job


def start(app, root, db, tx, action, apply_routes):
    receipts = db.parent / (db.stem + "-receipts")
    receipts.mkdir(exist_ok=True)
    manifest_path = root / "manifest.json"
    connection = None
    credentials = None
    stop_event = threading.Event()
    worker_thread = None

    def connect(origin):
        nonlocal connection, credentials
        current = (origin, os.environ["PEERTUBE_USERNAME"], os.environ["PEERTUBE_PASSWORD"])
        if connection is None or credentials != current or time.monotonic() >= connection.expires_at:
            if connection is not None:
                connection.session.close()
                connection = None
            connection = PeerTube(*current)
            credentials = current
        return connection

    def run():
        nonlocal connection
        # One active delivery loop per database across server processes.
        observed = None
        next_replay_check = 0
        try:
            with app.app_context():
                while not stop_event.is_set() and receipts.is_dir():
                    try:
                        with FileLock(str(receipts / "worker.lock"), timeout=0):
                            origin = os.environ.get("CUEPORCH_PEERTUBE_ORIGIN")
                            library_peer_handoff.process(tx, receipts, origin, connect, apply_routes)
                            library_trash.process(tx, receipts, origin, root, connect)
                            if origin:
                                stamp = manifest_path.stat().st_mtime_ns
                                if stamp != observed:
                                    reconcile_versions()
                                    observed = stamp
                                process(origin)
                                sync_edits(tx, receipts, origin, root, connect)
                                if time.monotonic() >= next_replay_check:
                                    library_events.observe_delivery(tx, db, origin, connect)
                                    library_events.publish_replays(tx, db, origin, connect, action)
                                    next_replay_check = time.monotonic() + 5
                    except Timeout:
                        pass
                    except Exception:
                        app.logger.exception(
                            "Delivery worker could not read the local queue"
                        )
                    # Interruptible idle wait; exit promptly when stop is signalled.
                    if stop_event.wait(1):
                        break
        finally:
            # The worker owns its PeerTube session; close it on this thread only.
            if connection is not None:
                try:
                    connection.session.close()
                except Exception:
                    app.logger.exception("Could not close PeerTube session")
                connection = None

    def reconcile_versions():
        """Recover hosted delivery if the service stopped after saving the new cut."""
        works = json.loads(manifest_path.read_text(encoding="utf8"))["works"]
        with tx() as con:
            for work in works:
                if not any(field in work for field in ("library_version_changed", "language_edits", "chapter_edits")):
                    continue
                if protected_media_managed(con, work["id"]):
                    continue
                prior = con.execute(
                    """SELECT want_public,scheduled,kind,status FROM publication_job
                       WHERE work=? ORDER BY rowid DESC LIMIT 1""",
                    (work["id"],),
                ).fetchone()
                if prior and prior["status"] != "rejected":
                    public = (
                        bool(prior["want_public"])
                        and work.get("source_privacy") in ("public", "anybody")
                        and work.get("source_embed_policy") in ("public", "anywhere")
                        and not manages_sharing(con, work["id"])
                    )
                    enqueue(con, work, public, prior["scheduled"], prior["kind"])

    def process(origin):
        with tx() as con:
            jobs = con.execute(
                """SELECT * FROM publication_job WHERE status IN ('queued','waiting','processing') AND scheduled<=?
                   AND NOT EXISTS(SELECT 1 FROM library_deleted_item d
                                  WHERE d.kind='work' AND d.item=publication_job.work) ORDER BY rowid""",
                (time.time(),),
            ).fetchall()
        if not jobs:
            return
        manifest = json.loads(manifest_path.read_text(encoding="utf8"))
        works = {w["id"]: w for w in manifest["works"]}
        for job in jobs:
            uid = job["id"]
            try:
                work = works[job["work"]]
                rev = hashlib.sha256(
                    json.dumps(work, sort_keys=True).encode()
                ).hexdigest()
                steps = ["intake"]
                if tracks_for(work, vtt_only=False):
                    steps.append("caption")
                steps += ["publication"]
                if job["kind"] == "meeting":
                    steps.append("replay")
                if job["want_public"]:
                    steps.append("catalog")
                with tx() as con:
                    if protected_media_managed(con, work["id"]):
                        con.execute("""UPDATE publication_job SET status=CASE WHEN status='processing'
                            THEN 'failed' ELSE 'superseded' END WHERE id=?
                            AND status IN ('queued','waiting','processing')""", (uid,))
                        continue
                    if rev != job["revision"]:
                        con.execute("UPDATE publication_job SET status='superseded' WHERE id=?", (uid,))
                        continue
                    if library_trash.hidden(con, "work", work["id"]):
                        continue
                    if (
                        con.execute(
                            "SELECT status FROM publication_job WHERE id=?", (uid,)
                        ).fetchone()[0]
                        == "superseded"
                    ):
                        continue
                    label = title_for(con, work)
                    thumbnail = selected_thumbnail(con, work)
                    status = "processing"
                    for step in steps:
                        result = action(
                            con,
                            uid + "-" + step,
                            step,
                            {
                                "work": work["id"],
                                "title": work["title"],
                                "revision": rev,
                            },
                        )
                        if result != "eligible":
                            status = result
                            break
                    con.execute(
                        "UPDATE publication_job SET status=? WHERE id=?", (status, uid)
                    )
                if status != "processing":
                    continue
                peer = connect(origin)
                auxiliary_audio = os.environ.get(
                    "CUEPORCH_PEERTUBE_AUXILIARY_AUDIO", ""
                ).strip().lower() in ("1", "true", "yes", "on")
                video = peer.publish(
                    root,
                    dict(work, title=label),
                    receipts / (work["id"] + ".json"),
                    bool(job["want_public"]),
                    thumbnail=thumbnail,
                    auxiliary_audio=auxiliary_audio,
                )
                with tx() as con:
                    if job["want_public"]:
                        dest = peer.origin + "/videos/embed/" + video
                        con.execute(
                            """INSERT INTO route VALUES(?,?,?,?,0,?)
                            ON CONFLICT(kind,slug) DO UPDATE SET destination=excluded.destination,
                            description=excluded.description,current_action=excluded.current_action""",
                            (job["kind"], work["id"], dest, title_for(con, work), uid),
                        )
                    else:
                        con.execute(
                            "DELETE FROM route WHERE slug=? AND public_record=0",
                            (work["id"],),
                        )
                    con.execute(
                        "UPDATE publication_job SET status='playable',remote=?,error=? WHERE id=?",
                        (
                            video,
                            " ".join(
                                json.loads(
                                    (receipts / (work["id"] + ".json")).read_text()
                                ).get("warnings", [])
                            )
                            or None,
                            uid,
                        ),
                    )
            except Exception as exc:
                with tx() as con:
                    con.execute(
                        "UPDATE publication_job SET status='failed',error=? WHERE id=?",
                        (str(exc) if isinstance(exc, SourceReplacementUnavailable) else type(exc).__name__, uid),
                    )

    def stop():
        """Idempotent shutdown: signal the worker and join it (never self-join).

        The in-flight turn is allowed to complete under PeerTube's existing
        operation timeouts; only then does the worker exit and close its own
        session. Returns True iff the worker is no longer running.
        """
        stop_event.set()
        if worker_thread is None or threading.current_thread() is worker_thread:
            return True
        if not worker_thread.is_alive():
            return True
        worker_thread.join(_STOP_JOIN_TIMEOUT)
        if worker_thread.is_alive():
            app.logger.warning(
                "Delivery worker still running after %.0fs stop timeout",
                _STOP_JOIN_TIMEOUT,
            )
            return False
        return True

    worker_thread = threading.Thread(
        target=run, name="CuePorch delivery", daemon=True
    )
    app.extensions["stop_library_publication"] = stop
    worker_thread.start()
