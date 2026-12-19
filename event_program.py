"""Prepare retained cuts and start scheduled broadcasts from the institution host."""

from contextlib import suppress
import json
import os
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from threading import Event
import time
import uuid

from filelock import Timeout
import requests
from werkzeug.exceptions import HTTPException

from catalog import video_version_key
import creator_private_mode
from event_capture import BusyError, CapacityError
import event_settings
from library_privacy import blocked, decode_settings, get_privacy, protected_route
from library_protected_media import managed as protected_media_managed
from library_timeline import find_cut, video_source
import local_model
import safe_json
from timeline_render import Clip, render


SCHEMA = """
CREATE TABLE IF NOT EXISTS live_program(
 event TEXT NOT NULL, opens INTEGER NOT NULL, revision TEXT NOT NULL, sources TEXT NOT NULL,
 state TEXT NOT NULL, error TEXT, PRIMARY KEY(event,opens));
"""
ACTIVE = ("starting", "broadcasting")
PENDING = ("queued", "preparing", "scheduled")
MAX_SOURCES = 20
LATE_SECONDS = 30


def program(con, uid, opens):
    return con.execute("SELECT * FROM live_program WHERE event=? AND opens=?", (uid, opens)).fetchone()


def decode_sources(raw):
    sources = safe_json.loads(raw)
    if (not isinstance(sources, list) or len(sources) > MAX_SOURCES or any(
            not isinstance(item, dict) or set(item) != {"work", "cut"} or
            any(not isinstance(value, str) or len(value) > 128 for value in item.values())
            for item in sources)):
        return None
    return sources


def stored_sources(row):
    sources = decode_sources(row["sources"])
    if sources is None:
        raise ValueError("The prepared program's sources are unavailable.")
    return sources


def export(row):
    if row is None:
        return dict(revision=None, state="manual", sources=[], error=None)
    sources = decode_sources(row["sources"])
    return dict(revision=row["revision"], state=row["state"], sources=sources or [], error=row["error"])


def permitted(con, work, visibility):
    uid = work["id"]
    if (work.get("asset_type", "video") != "video" or blocked(con, uid) or protected_media_managed(con, uid)
            or not any(file["role"] in ("original", "playback") for file in work["files"])):
        return False
    if visibility == "private":
        return True
    if creator_private_mode.restricted(con, uid):
        return False
    if work["provider"] == "vimeo" and work.get("source_privacy") not in ("anybody", "public"):
        return False
    policy = get_privacy(con, uid)
    if policy:
        settings = decode_settings(policy["settings"])
        return settings is not None and settings["visibility"] == "public"
    return protected_route(con, uid) or work.get("source_privacy") in ("public", "anybody")


class Programs:
    def __init__(self, app, tx, root, database, read_works, studio):
        self.app, self.tx, self.root, self.read_works, self.studio = app, tx, root, read_works, studio
        self.directory = database.parent / "event-programs"
        self.directory.mkdir(exist_ok=True)
        self.stopping = Event()
        self.stops = []

    def path(self, row):
        return self.directory / (uuid.UUID(row["revision"]).hex + ".mp4")

    def clean(self, row):
        path = self.path(row)

        def remove():
            with suppress(FileNotFoundError, PermissionError):
                path.unlink()

        local_model.defer_publication(remove)

    def load(self, con, sources, visibility):
        works = {work["id"]: work for work in self.read_works()}
        result = []
        for item in sources:
            work = works.get(item["work"])
            if not work or not permitted(con, work, visibility):
                raise ValueError("A source video is unavailable for this event's audience.")
            result.append(find_cut(work, item["cut"]))
        return result

    def save(self, con, uid, opens, revision, sources, visibility):
        row = program(con, uid, opens)
        if (row["revision"] if row else None) != revision:
            raise ValueError("The program changed. Reopen it before saving.")
        if (not isinstance(sources, list) or len(sources) > MAX_SOURCES or any(
                not isinstance(item, dict) or set(item) != {"work", "cut"} or
                any(not isinstance(value, str) or len(value) > 128 for value in item.values()) for item in sources)):
            raise ValueError(f"Choose up to {MAX_SOURCES} retained videos in playback order.")
        if row and row["state"] in PENDING and decode_sources(row["sources"]) == sources:
            return export(row), None
        if sources:
            self.load(con, sources, visibility)
            con.execute("INSERT OR REPLACE INTO live_program VALUES(?,?,?,?,'queued',NULL)",
                        (uid, opens, uuid.uuid4().hex, json.dumps(sources)))
        else:
            con.execute("DELETE FROM live_program WHERE event=? AND opens=?", (uid, opens))
        return export(program(con, uid, opens)), row

    def set_state(self, row, state, error=None, *, previous=None):
        with self.tx() as con:
            return con.execute(
                "UPDATE live_program SET state=?,error=? WHERE revision=? AND state=?",
                (state, error, row["revision"], previous or row["state"]),
            ).rowcount == 1

    def prepare_one(self):
        with self.tx() as con:
            row = con.execute("""SELECT p.*,e.settings FROM live_program p JOIN live_event e ON e.id=p.event
                WHERE p.state IN ('queued','preparing') ORDER BY p.opens,p.event LIMIT 1""").fetchone()
            if not row:
                return
            con.execute("UPDATE live_program SET state='preparing' WHERE revision=?", (row["revision"],))
        try:
            with self.tx() as con:
                event = event_settings.decode(row["settings"])
                if event is None:
                    raise ValueError("The event settings are unavailable.")
                cuts = self.load(con, stored_sources(row), event["visibility"])
            clips = []
            for cut in cuts:
                source, info = video_source(self.root, cut, stopping=self.stopping)
                clips.append(Clip(source, 0, round(info["duration"] * 1000), bool(info["audio"])))
            with TemporaryDirectory(dir=self.directory, prefix="prepare-") as name:
                output = Path(name) / "program.mp4"
                render(output, clips, (1280, 720), "182629", stopping=self.stopping)
                with local_model.worker_publication():
                    local_model.check_worker_write()
                    with local_model.worker_finalize():
                        os.replace(output, self.path(row))
                        try:
                            scheduled = self.set_state(row, "scheduled", previous="preparing")
                        except BaseException:
                            self.clean(row)
                            raise
                        if not scheduled:
                            self.clean(row)
        except InterruptedError:
            return
        except (ValueError, HTTPException) as error:
            self.set_state(row, "failed", error.description if isinstance(error, HTTPException) else str(error),
                           previous="preparing")
        except (OSError, TimeoutExpired):
            self.set_state(row, "failed", "CuePorch could not prepare the program's media.", previous="preparing")

    def run_due(self, lock, qualify, prepare_host, running):
        for revision, (row, room) in list(running.items()):
            if room.done.is_set():
                complete = room.process.returncode == 0 and not room.stop.is_set()
                self.set_state(row, "finished" if complete else "interrupted",
                               None if complete else "The program stopped before completing.", previous="broadcasting")
                self.clean(row)
                del running[revision]
        with self.tx() as con:
            rows = con.execute("""SELECT * FROM live_program WHERE opens<=? AND state IN
                ('queued','preparing','scheduled','starting','broadcasting') ORDER BY opens,event""", (time.time(),)).fetchall()
        for row in rows:
            if self.stopping.is_set():
                return
            uid, opens, revision = row["event"], row["opens"], row["revision"]
            if revision in running:
                continue
            try:
                with lock(uid):
                    with self.tx() as con:
                        held = program(con, uid, opens)
                        if held is None or held["revision"] != revision or held["state"] != row["state"]:
                            continue
                        if row["state"] in ACTIVE:
                            con.execute("UPDATE live_program SET state='interrupted',error=? WHERE revision=?",
                                        ("CuePorch restarted during this one-time broadcast.", revision))
                            self.clean(row)
                            continue
                        if time.time() >= opens + LATE_SECONDS:
                            con.execute("UPDATE live_program SET state='missed',error=? WHERE revision=?",
                                        (row["error"] or "The program was not ready to broadcast at its scheduled time.", revision))
                            self.clean(row)
                            continue
                        if row["state"] != "scheduled" or not qualify(con, uid, opens):
                            continue
                        settings = con.execute("SELECT settings FROM live_event WHERE id=?", (uid,)).fetchone()[0]
                        event = event_settings.decode(settings)
                        if event is None:
                            raise ValueError("The event settings are unavailable.")
                        sources = stored_sources(row)
                        self.load(con, sources, event["visibility"])
                    if not self.path(row).is_file():
                        self.set_state(row, "queued")
                        continue
                    with self.studio.reserve(uid, opens) as slot:
                        encoder = prepare_host(uid, opens, browser=True, automatic=True)
                        if self.stopping.is_set():
                            return
                        with self.tx() as con:
                            self.load(con, sources, event["visibility"])
                        if not self.set_state(row, "starting"):
                            continue
                        room = self.studio.program(uid, opens, slot, encoder, self.path(row))
                        running[revision] = (row, room)
                        self.set_state(row, "broadcasting", previous="starting")
            except CapacityError as error:
                self.set_state(row, "scheduled", str(error), previous="scheduled")
            except (Timeout, BusyError, requests.RequestException):
                self.set_state(row, "scheduled", previous="starting")
            except (ValueError, HTTPException, OSError) as error:
                if isinstance(error, HTTPException) and error.code == 502:
                    continue
                issue = error.description if isinstance(error, HTTPException) else str(error)
                for prior in (row["state"], "starting"):
                    if self.set_state(row, "failed", issue, previous=prior):
                        self.clean(row)
                        break

    def start(self, lock, qualify, prepare_host):
        running = {}

        def render_process(stopping):
            with self.app.app_context():
                self.prepare_one()

        def broadcast_process(stopping):
            with self.app.app_context():
                self.run_due(lock, qualify, prepare_host, running)

        self.stops = [
            local_model.start_worker(
                self.app, self.directory / "render.lock", "CuePorch program render",
                render_process, ready=lambda: True, stopping=self.stopping),
            local_model.start_worker(
                self.app, self.directory / "broadcast.lock", "CuePorch program broadcast",
                broadcast_process, ready=lambda: True, stopping=self.stopping),
        ]

    def close(self):
        self.stopping.set()
        return [stop() for stop in list(self.stops)]
