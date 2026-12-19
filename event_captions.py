"""Record timed live captions from a connected event's actual outgoing program."""

from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
from threading import Event, Lock, Thread, current_thread
from time import monotonic, time
from uuid import uuid4

from filelock import FileLock, Timeout
from flask import abort, make_response, request, url_for
import requests

import ai_usage
from browser_account_security import TOKEN, private, same_origin, secure_site, token_hash
import event_peer
from governance_errors import PolicyIntegrityError
from event_audio import LiveAudio, SEGMENT_MAX, caption_pcm
from event_interpreter_timing import read_timeline
import subtitles
import team_ai_policy


SCHEMA = """
CREATE TABLE IF NOT EXISTS live_caption_setting(
 event TEXT NOT NULL, opens INTEGER NOT NULL, enabled INTEGER NOT NULL, language TEXT NOT NULL,
 PRIMARY KEY(event,opens));
CREATE TABLE IF NOT EXISTS live_caption_vocabulary(
 event TEXT NOT NULL, opens INTEGER NOT NULL, entries TEXT NOT NULL,
 PRIMARY KEY(event,opens));
CREATE TABLE IF NOT EXISTS live_caption_requester(
 event TEXT NOT NULL, occurrence TEXT NOT NULL, member TEXT,
 PRIMARY KEY(event,occurrence));
CREATE TABLE IF NOT EXISTS live_caption_job(
 event TEXT NOT NULL, opens INTEGER NOT NULL, language TEXT NOT NULL, state TEXT NOT NULL,
 processed REAL NOT NULL DEFAULT 0, PRIMARY KEY(event,opens));
CREATE TABLE IF NOT EXISTS live_caption_cue(
 event TEXT NOT NULL, opens INTEGER NOT NULL, starts INTEGER NOT NULL, ends INTEGER NOT NULL, text TEXT NOT NULL,
 PRIMARY KEY(event,opens,starts));
CREATE TABLE IF NOT EXISTS live_caption_station_progress(
 event TEXT NOT NULL, opens INTEGER NOT NULL, clock TEXT NOT NULL, processed REAL NOT NULL,
 PRIMARY KEY(event,opens,clock));
CREATE TABLE IF NOT EXISTS live_caption_station_cue(
 event TEXT NOT NULL, opens INTEGER NOT NULL, clock TEXT NOT NULL,
 starts INTEGER NOT NULL, ends INTEGER NOT NULL, text TEXT NOT NULL,
 PRIMARY KEY(event,opens,clock,starts));
CREATE TABLE IF NOT EXISTS live_caption_contributor(
 event TEXT NOT NULL, opens INTEGER NOT NULL, digest TEXT, language TEXT NOT NULL,
 PRIMARY KEY(event,opens));
"""
LANGUAGES = ("en", "de", "fr", "es", "it", "nl", "pl")
MAX_VOCABULARY = 50
MAX_PREVIEW_CHARS = 2000
BAD_TIMES = (ValueError, TypeError, KeyError, OverflowError)
DEFAULTS = dict(enabled=False, language="en")
FEATURE = "live_caption"
MAX_INPUT_BYTES = 64 * 1024
MAX_INPUT_CUES = 100


def contributor(con, event, opens):
    return con.execute("SELECT digest,language FROM live_caption_contributor WHERE event=? AND opens=?",
                       (event, opens)).fetchone()


def require_generation(con, actor):
    _, member = actor(con)
    message = team_ai_policy.restriction(con, FEATURE, member)
    if message:
        abort(403, message)
    return member


def set_requester(con, event, opens, member):
    scope = "" if opens is None else str(opens)
    con.execute("INSERT OR REPLACE INTO live_caption_requester VALUES(?,?,?)", (event, scope, member))


def generation_restriction(con, event, opens, policy=None, *, job=None):
    occurrence = con.execute("SELECT 1 FROM live_caption_setting WHERE event=? AND opens=?", (event, opens)).fetchone()
    scope = str(opens) if occurrence else ""
    row = con.execute("SELECT member FROM live_caption_requester WHERE event=? AND occurrence=?", (event, scope)).fetchone()
    return team_ai_policy.restriction(con, FEATURE, row["member"] if row else None, policy, job=job)


def live_runtime(language):
    env = os.environ.copy()
    configured = env.get("CUEPORCH_TEXTFLOWKIT_PYTHON")
    if not configured:
        if os.name != "nt" or not env.get("LOCALAPPDATA"):
            return None
        root = Path(env["LOCALAPPDATA"]) / "Programs" / "TextFlowKit"
        configured = str(root / "runtime" / "python.exe")
        env["PATH"] = str(root / "bin") + os.pathsep + env["PATH"]
        env.setdefault("TEXTFLOWKIT_MODELS_DIR", str(root / "models"))
    if not Path(configured).is_file():
        return None
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["TEXTFLOWKIT_OFFLINE"] = "1"
    return [configured, str(Path(__file__).with_name("live_caption_worker.py")), language], env


def settings(con, event, opens):
    row = con.execute("""SELECT json_extract(e.settings,'$.setup.captions') AS defaults,s.enabled,s.language,v.entries
                         FROM live_event e
                         LEFT JOIN live_caption_setting s ON s.event=e.id AND s.opens=?
                         LEFT JOIN live_caption_vocabulary v ON v.event=e.id AND v.opens=?
                         WHERE e.id=?""", (opens, opens, event)).fetchone()
    value = json.loads(row["defaults"]) if row and row["defaults"] else DEFAULTS.copy()
    if row and row["enabled"] is not None:
        value.update(enabled=bool(row["enabled"]), language=row["language"])
    if row and row["entries"] is not None:
        value["vocabulary"] = json.loads(row["entries"])
    if contributor(con, event, opens):
        value["enabled"] = False
    return value


def validate_vocabulary(entries, language):
    if not isinstance(entries, list) or len(entries) > MAX_VOCABULARY:
        abort(422, f"Use up to {MAX_VOCABULARY} caption vocabulary entries.")
    if any(not isinstance(entry, dict) or entry.keys() != {"source", "preferred"}
           or any(not isinstance(phrase, str) or "=>" in phrase for phrase in entry.values()) for entry in entries):
        abort(422, "Each vocabulary entry needs an original phrase and a preferred phrase.")
    terms = team_ai_policy.validate_dictionary([dict(entry, language=language) for entry in entries],
                                               limit=MAX_VOCABULARY, status=422)
    return [dict(source=entry["source"], preferred=entry["preferred"]) for entry in terms]


def correct(cues, language, policy, configured):
    vocabulary = [dict(entry, language=language) for entry in configured.get("vocabulary", ())
                  if entry["source"] != entry["preferred"]]
    return team_ai_policy.apply_dictionary(cues, language, policy["dictionary"] + vocabulary)


def preview_vocabulary(text, language, policy, vocabulary):
    revised, = correct([{"text": text}], language, policy, {"vocabulary": vocabulary})
    entries = []
    for entry in vocabulary:
        alone, = team_ai_policy.apply_dictionary([{"text": text}], language,
                                                 [dict(entry, language=language)])
        entries.append(dict(entry, changes=alone["text"] != text))
    return dict(original=text, text=revised["text"], language=language,
                changed=revised["text"] != text, entries=entries,
                application="after_transcription", recognition_hints=False)


def automatic_track(con, event, opens):
    if not opens:
        return False
    row = settings(con, event, opens)
    present = con.execute("SELECT 1 FROM live_caption_job WHERE event=? AND opens=?", (event, opens)).fetchone()
    return bool((row and row["enabled"]) or present)


def active_track(con, event, opens):
    return bool(opens and (contributor(con, event, opens) or automatic_track(con, event, opens)))


def approval_key(event, opens):
    return f"live-captions-{event}-{opens}"


class StationProgramAudio:
    def __init__(self, program):
        self.directory = program.path

    def fragments(self):
        return read_timeline(self.directory, 0, allow_discontinuity=True)[1]

    def pcm(self, fragment):
        with (self.directory / fragment.name).open("rb") as stream:
            payload = stream.read(SEGMENT_MAX + 1)
        if len(payload) > SEGMENT_MAX:
            raise ValueError("The station program segment exceeded the decoder limit.")
        return caption_pcm(payload, fragment)


class LiveCaptionJobs:
    def __init__(self, tx, action, media, access, database, station_program):
        self.tx = tx
        self.action = action
        self.media = media
        self.access = access
        self.station_program = station_program
        self.lease_root = database.parent / "event-captions"
        self.stopping = Event()
        self.jobs = {}
        self.thread = Thread(target=self.scan, name="CuePorch live caption scheduler", daemon=True)
        self.thread.start()

    def scan(self):
        while not self.stopping.wait(2):
            if self.stopping.is_set():
                return
            with self.tx(write=False) as con:
                rows = con.execute("""SELECT o.event,o.opens,o.origin,o.remote,e.settings,
                    COALESCE(s.language,json_extract(e.settings,'$.setup.captions.language')) AS language
                    FROM live_occurrence o JOIN live_event e ON o.event=e.id
                    LEFT JOIN live_caption_setting s ON s.event=o.event AND s.opens=o.opens
                    WHERE COALESCE(s.enabled,json_extract(e.settings,'$.setup.captions.enabled'),0)=1
                      AND o.delivery='ready' AND o.opens<=?
                      AND NOT EXISTS(SELECT 1 FROM live_caption_contributor c
                                     WHERE c.event=o.event AND c.opens=o.opens)""", (int(time()),)).fetchall()
            if self.stopping.is_set():
                return
            self.jobs = {scope: job for scope, job in self.jobs.items() if job.is_alive()}
            for row in rows:
                if self.stopping.is_set():
                    return
                scope = (row["event"], row["opens"])
                if scope not in self.jobs and len(self.jobs) < 4 and self.allowed(scope):
                    job = Thread(target=self.process, args=(row,), name="CuePorch local live captions", daemon=True)
                    self.jobs[scope] = job
                    job.start()

    def allowed(self, scope):
        with self.tx(write=False) as con:
            row = settings(con, *scope)
            return bool(row and row["enabled"] and not generation_restriction(con, *scope, job=approval_key(*scope))
                        and self.access(con, *scope))

    def update(self, scope, language, state):
        with self.tx() as con:
            con.execute("""INSERT INTO live_caption_job(event,opens,language,state) VALUES(?,?,?,?)
                           ON CONFLICT(event,opens) DO UPDATE SET state=excluded.state""", (*scope, language, state))
            return con.execute("SELECT processed FROM live_caption_job WHERE event=? AND opens=?", scope).fetchone()["processed"]

    def ledger_failure(self, scope, language, error, *, attempt=None, started_at=None, ended_at=None,
                       audio_seconds=0.0, metadata=None, backend=None, backend_kind=None):
        if backend is None:
            backend = ai_usage.live_backend(FEATURE)
        if backend_kind is None:
            backend_kind = ai_usage.backend_kind(
                *ai_usage.normalize_backend(backend), feature=FEATURE)
        with self.tx() as con:
            row = con.execute("SELECT member FROM live_caption_requester WHERE event=? AND occurrence=?",
                              (scope[0], str(scope[1]))).fetchone()
            member = row["member"] if row else None
            now = time() if ended_at is None else ended_at
            started = now if started_at is None else started_at
            job_id = attempt or f"{approval_key(*scope)}-attempt-{uuid4().hex}"
            meta = {"occurrence": str(scope[1]), "attempt": job_id}
            if metadata:
                meta.update(metadata)
            ai_usage.record_failure(con, job_id, FEATURE, backend,
                                    status="failed", error=error, event=scope[0], language=language,
                                    started_at=started, ended_at=now, duration_seconds=max(0.0, now - started),
                                    audio_seconds=audio_seconds,
                                    actor=("team:" + member) if member else "operator", member_id=member,
                                    metadata=meta, backend_kind=backend_kind)

    def ledger_success(self, scope, language, *, started_at, ended_at, duration_seconds=0.0,
                       audio_seconds=0.0, cues=0, tokens=0, attempt=None,
                       backend=None, backend_kind=None):
        if backend is None:
            backend = ai_usage.live_backend(FEATURE)
        if backend_kind is None:
            backend_kind = ai_usage.backend_kind(
                *ai_usage.normalize_backend(backend), feature=FEATURE)
        with self.tx() as con:
            row = con.execute("SELECT member FROM live_caption_requester WHERE event=? AND occurrence=?",
                              (scope[0], str(scope[1]))).fetchone()
            member = row["member"] if row else None
            meta = {"occurrence": str(scope[1])}
            if attempt:
                meta["attempt"] = attempt
            ai_usage.record(con, approval_key(*scope), FEATURE, backend,
                            event=scope[0], language=language, cues=cues, status="completed",
                            started_at=started_at, ended_at=ended_at, duration_seconds=duration_seconds,
                            audio_seconds=audio_seconds, tokens=tokens,
                            actor=("team:" + member) if member else "operator", member_id=member,
                            metadata=meta, aggregate=True, backend_kind=backend_kind)

    def ingest(self, stream, scope, first, language, clock=None, stats=None, stats_lock=None):
        owned = stats is None
        if owned:
            stats = {"audio_seconds": 0.0, "cues": 0, "tokens": 0}
            stats_lock = Lock()
        elif stats_lock is None:
            stats_lock = Lock()
        backend = stats.get("_backend")
        backend_kind = stats.get("_backend_kind")
        if backend is None:
            backend = ai_usage.live_backend(FEATURE)
        if backend_kind is None:
            backend_kind = ai_usage.backend_kind(
                *ai_usage.normalize_backend(backend), feature=FEATURE)
        with stream:
            for line in stream:
                try:
                    message = json.loads(line)
                    if message.get("type") != "cue":
                        continue
                    cue = message["event"]
                    text, words = cue["committed_delta"].strip(), cue["words"]
                    if not text or not words:
                        continue
                    start = round((first + words[0]["start"]) * 1000)
                    end = max(start + 800, round((first + words[-1]["end"]) * 1000))
                except BAD_TIMES:
                    continue
                with self.tx() as con:
                    try:
                        policy = team_ai_policy.load(con)[1]
                    except PolicyIntegrityError:
                        return
                    configured = settings(con, *scope)
                    if (configured["enabled"] and self.access(con, *scope)
                            and not generation_restriction(con, *scope, policy, job=approval_key(*scope))):
                        revised, = correct([{"text": text}], language, policy, configured)
                        self.action(con, approval_key(*scope), "caption", dict(event=scope[0], occurrence=scope[1]))
                        if clock is None:
                            inserted = con.execute("INSERT OR IGNORE INTO live_caption_cue VALUES(?,?,?,?,?)",
                                                   (*scope, start, end, revised["text"][:400])).rowcount
                        else:
                            inserted = con.execute("INSERT OR IGNORE INTO live_caption_station_cue VALUES(?,?,?,?,?,?)",
                                                   (*scope, clock, start, end, revised["text"][:400])).rowcount
                        if inserted:
                            now = time()
                            estimate = ai_usage.estimate_tokens(revised["text"])
                            with stats_lock:
                                stats["cues"] += 1
                                stats["tokens"] += estimate
                            ai_usage.record(con, approval_key(*scope), FEATURE, backend,
                                            event=scope[0], language=language, cues=1, status="completed",
                                            started_at=now, ended_at=now, duration_seconds=0,
                                            audio_seconds=0, tokens=estimate, aggregate=True,
                                            metadata={"occurrence": str(scope[1])},
                                            backend_kind=backend_kind)
        if owned:
            now = time()
            with stats_lock:
                audio = stats["audio_seconds"]
                cues = stats["cues"]
                tokens = stats["tokens"]
            if cues or audio > 0:
                self.ledger_success(scope, language, started_at=now, ended_at=now,
                                    audio_seconds=audio, cues=0, tokens=0,
                                    backend=backend, backend_kind=backend_kind)

    def process(self, row):
        scope = (row["event"], row["opens"])
        self.lease_root.mkdir(exist_ok=True)
        try:
            with FileLock(self.lease_root / f"{scope[0]}-{scope[1]}.lock", timeout=0):
                self.run(row, scope)
        except Timeout:
            return

    def run(self, row, scope):
        language = row["language"]
        backend = ai_usage.live_backend(FEATURE)
        backend_kind = ai_usage.backend_kind(
            *ai_usage.normalize_backend(backend), feature=FEATURE)
        started = time()
        attempt = f"{approval_key(*scope)}-attempt-{uuid4().hex}"
        stats = {"audio_seconds": 0.0, "cues": 0, "tokens": 0,
                 "_backend": backend, "_backend_kind": backend_kind}
        stats_lock = Lock()
        stopped = False
        failed = False
        listening = False
        try:
            runtime = live_runtime(language)
            if not runtime:
                failed = True
                self.update(scope, language, "engine_unavailable")
                self.ledger_failure(scope, language, "The local live caption runtime is unavailable.",
                                    attempt=attempt, started_at=started, ended_at=time(),
                                    backend=backend, backend_kind=backend_kind)
                return
            program = self.station_program(*scope)
            if program is not None:
                if not program.live():
                    return
                audio = StationProgramAudio(program)
            else:
                raw = self.media.metadata(row["origin"], row["remote"])
                if event_peer.status(raw)["state"] != "live":
                    return
                playlist = next(entry["playlistUrl"] for entry in raw["streamingPlaylists"] if entry["type"] == 1)
                audio = LiveAudio(self.media, row["origin"], row["remote"], playlist)
            watermark = self.update(scope, language, "listening")
            listening = True
            if program is not None:
                with self.tx() as con:
                    last = con.execute("SELECT processed FROM live_caption_station_progress WHERE event=? AND opens=? AND clock=?",
                                       (*scope, program.identity)).fetchone()
                watermark = last["processed"] if last else 0
            self.read_program(scope, audio, runtime, watermark, language, program, stats, stats_lock)
            if not self.stopping.is_set():
                self.update(scope, language, "stopped")
                stopped = True
        except (StopIteration, OSError, ValueError, KeyError, subprocess.TimeoutExpired, requests.RequestException):
            if not self.stopping.is_set():
                failed = True
                self.update(scope, language, "media_or_engine_unavailable")
                with stats_lock:
                    audio = stats["audio_seconds"]
                self.ledger_failure(scope, language, "The live caption media or local engine was unavailable.",
                                    attempt=attempt, started_at=started, ended_at=time(), audio_seconds=audio,
                                    backend=backend, backend_kind=backend_kind)
        except Exception:
            if not self.stopping.is_set():
                failed = True
                logging.getLogger(__name__).exception("Live caption generation failed for %s", scope[0])
                self.update(scope, language, "media_or_engine_unavailable")
                with stats_lock:
                    audio = stats["audio_seconds"]
                self.ledger_failure(scope, language, "The live caption worker could not continue.",
                                    attempt=attempt, started_at=started, ended_at=time(), audio_seconds=audio,
                                    backend=backend, backend_kind=backend_kind)
        finally:
            if not failed:
                with stats_lock:
                    audio = stats["audio_seconds"]
                    cues = stats["cues"]
                if self.stopping.is_set() and listening and not stopped:
                    self.update(scope, language, "stopped")
                    stopped = True
                if cues > 0 or stopped:
                    ended = time()
                    self.ledger_success(scope, language, started_at=started, ended_at=ended,
                                        duration_seconds=max(0.0, ended - started),
                                        audio_seconds=audio, cues=0, tokens=0, attempt=attempt,
                                        backend=backend, backend_kind=backend_kind)

    def read_program(self, scope, audio, runtime, watermark, language, program=None, stats=None,
                     stats_lock=None):
        worker = reader = None
        clock = program.identity if program is not None else None
        last_end = None
        activity = monotonic()
        try:
            while not self.stopping.is_set() and self.allowed(scope) and self.station_program(*scope) is program:
                done = False
                for chunk in audio.fragments():
                    if chunk.start < watermark - 0.05:
                        continue
                    if (self.stopping.is_set() or self.station_program(*scope) is not program
                            or not self.allowed(scope)):
                        return
                    if last_end is not None and abs(chunk.start - last_end) > 0.2:
                        return  # A different HLS discontinuity needs a new sample-clock anchor.
                    pcm = audio.pcm(chunk)
                    if not pcm:
                        continue
                    if stats is not None:
                        with stats_lock:
                            stats["audio_seconds"] += float(chunk.duration or 0)
                    if worker is None:
                        args, env = runtime
                        worker = subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                  stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                        reader = Thread(target=self.ingest,
                                        args=(worker.stdout, scope, chunk.start, language, clock, stats, stats_lock),
                                        daemon=True)
                        reader.start()
                    worker.stdin.write(pcm)
                    worker.stdin.flush()
                    watermark = last_end = chunk.start + chunk.duration
                    with self.tx() as con:
                        if clock is None:
                            con.execute("UPDATE live_caption_job SET processed=? WHERE event=? AND opens=?", (watermark, *scope))
                        else:
                            con.execute("INSERT OR REPLACE INTO live_caption_station_progress VALUES(?,?,?,?)",
                                        (*scope, clock, watermark))
                    activity = monotonic()
                    done = True
                if not done:
                    if monotonic() - activity > 24:
                        return
                    self.stopping.wait(1.5)
        finally:
            if worker is not None:
                with suppress(OSError):
                    worker.stdin.close()
                try:
                    code = worker.wait(timeout=20)
                    if code:
                        raise ValueError("The native live transcription worker exited unexpectedly.")
                except subprocess.TimeoutExpired:
                    worker.terminate()
                    try:
                        worker.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        worker.kill()
                        worker.wait(timeout=4)
                    raise
                finally:
                    if reader is not None:
                        reader.join(timeout=2)

    def close(self):
        self.stopping.set()
        current = current_thread()
        if self.thread is not current:
            self.thread.join()
        for thread in list(self.jobs.values()):
            if thread is not current:
                thread.join()


def register(app, tx, staff, operator_access, audience_access, ai_actor, action, caption_slot, operator_close, origin,
             station_program):
    @app.route("/api/live-events/<event>/<int:opens>/captions", methods=["GET", "PUT"])
    def event_caption_settings(event, opens):
        staff()
        with tx() as con:
            operator_access(con, event, opens)
            prior = settings(con, event, opens)
            state = con.execute("SELECT state,language FROM live_caption_job WHERE event=? AND opens=?", (event, opens)).fetchone()
            if request.method == "PUT":
                body = request.get_json()
                if not isinstance(body, dict) or type(body.get("enabled")) is not bool or body.get("language") not in LANGUAGES:
                    abort(422, "Choose whether to caption the event and select a language.")
                if body["enabled"] and contributor(con, event, opens):
                    abort(409, "This occurrence is using external live captions.")
                member = require_generation(con, ai_actor) if body["enabled"] else None
                if state and state["language"] != body["language"]:
                    abort(409, "Choose the language before the first live caption is generated.")
                if "vocabulary" in body:
                    vocabulary = validate_vocabulary(body["vocabulary"], body["language"])
                    con.execute("INSERT OR REPLACE INTO live_caption_vocabulary VALUES(?,?,?)",
                                (event, opens, json.dumps(vocabulary)))
                con.execute("INSERT OR REPLACE INTO live_caption_setting VALUES(?,?,?,?)", (event, opens, body["enabled"], body["language"]))
                set_requester(con, event, opens, member)
                prior = settings(con, event, opens)
            available = con.execute("""SELECT (SELECT count(*) FROM live_caption_cue WHERE event=? AND opens=?) +
                                               (SELECT count(*) FROM live_caption_station_cue WHERE event=? AND opens=?)""",
                                    (event, opens, event, opens)).fetchone()[0]
            blocked = generation_restriction(con, event, opens, job=approval_key(event, opens)) is not None
            return dict(enabled=bool(prior and prior["enabled"]), language=prior["language"] if prior else "en",
                        status="blocked" if blocked else state["state"] if state else "waiting_for_stream",
                        cue_count=available, vocabulary=prior.get("vocabulary", []))

    @app.post("/api/live-events/<event>/<int:opens>/captions/vocabulary-preview")
    def event_caption_vocabulary_preview(event, opens):
        staff()
        same_origin(secure_site(origin))
        with tx() as con:
            operator_access(con, event, opens)
            prior = settings(con, event, opens)
            body = request.get_json()
            if not isinstance(body, dict) or not isinstance(body.get("text"), str):
                abort(422, "Enter a phrase to preview.")
            text = body["text"].strip()
            if not text or len(text) > MAX_PREVIEW_CHARS:
                abort(422, f"Enter a phrase of up to {MAX_PREVIEW_CHARS} characters to preview.")
            language = body.get("language", prior["language"])
            if language not in LANGUAGES:
                abort(422, "Choose a listed caption language.")
            configured = body.get("vocabulary", prior.get("vocabulary", []))
            vocabulary = validate_vocabulary(configured, language)
            try:
                policy = team_ai_policy.load(con)[1]
            except PolicyIntegrityError:
                abort(503, "The workspace AI settings are unreadable. Restore valid settings before continuing.")
            return preview_vocabulary(text, language, policy, vocabulary)

    @app.route("/api/live-events/<event>/<int:opens>/caption-contributor", methods=["GET", "POST", "DELETE"])
    def event_caption_contributor(event, opens):
        staff()
        if request.method != "GET":
            same_origin(secure_site(origin))
        with tx() as con:
            close = operator_close(con, event, opens)
            row = contributor(con, event, opens)
            gate = con.execute("SELECT status FROM action WHERE id=?", (approval_key(event, opens),)).fetchone()
            if request.method == "DELETE":
                if gate:
                    con.execute("UPDATE live_caption_contributor SET digest=NULL WHERE event=? AND opens=?", (event, opens))
                else:
                    con.execute("DELETE FROM live_caption_contributor WHERE event=? AND opens=?", (event, opens))
                return private("", 204)
            result = dict(active=bool(row and row["digest"] and close > time()), language=row["language"] if row else "en",
                          endpoint=url_for("event_caption_input", event=event, opens=opens),
                          approval=gate["status"] if gate and row else None)
            if request.method == "POST":
                body = request.get_json()
                language = body.get("language") if isinstance(body, dict) else None
                if not isinstance(language, str) or not subtitles.LANGUAGE.fullmatch(language):
                    abort(422, "Enter a caption language code, such as en or es-MX.")
                language = language.lower()
                if close <= time():
                    abort(409, "This occurrence has ended or was withdrawn.")
                if not row and (automatic_track(con, event, opens) or gate):
                    abort(409, "External captions require automatic captions to be off and no automatic track to exist.")
                if row and gate and row["language"] != language:
                    abort(409, "Keep the caption language after the first lines are submitted.")
                token = secrets.token_urlsafe(32)
                con.execute("INSERT OR REPLACE INTO live_caption_contributor VALUES(?,?,?,?)",
                            (event, opens, token_hash(token), language))
                result.update(active=True, language=language, token=token)
            return private(result, 201 if request.method == "POST" else 200)

    @app.post("/api/live-events/<event>/<int:opens>/caption-input")
    def event_caption_input(event, opens):
        secure_site(origin)
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not TOKEN.fullmatch(token):
            abort(404)
        digest = token_hash(token)

        def permitted(con):
            row = contributor(con, event, opens)
            if not row or not row["digest"] or not secrets.compare_digest(row["digest"], digest):
                abort(404)
            close = caption_slot(con, event, opens)
            if close is None or not opens <= time() < close:
                abort(404)
            return close

        with tx() as con:
            permitted(con)
        if request.mimetype != "text/vtt":
            abort(415)
        request.max_content_length = MAX_INPUT_BYTES
        try:
            cues = subtitles.parse(request.get_data(), "vtt")
        except ValueError as error:
            abort(422, str(error))
        if not 1 <= len(cues) <= MAX_INPUT_CUES:
            abort(422, f"Submit between 1 and {MAX_INPUT_CUES} WebVTT cues.")
        now = time()
        with tx() as con:
            close = permitted(con)
            # Keep the viewer's incremental watermark valid. An exact retry is safe.
            latest = con.execute("SELECT max(starts) FROM live_caption_cue WHERE event=? AND opens=?",
                                 (event, opens)).fetchone()[0]
            inserted = 0
            for cue in cues:
                start, end = opens * 1000 + cue["start"], opens * 1000 + cue["end"]
                if end > close * 1000 or start > (now + 30) * 1000:
                    abort(422, "Cue timestamps must be within this occurrence and at most 30 seconds ahead.")
                if latest is not None and start <= latest:
                    prior = con.execute("SELECT ends,text FROM live_caption_cue WHERE event=? AND opens=? AND starts=?",
                                        (event, opens, start)).fetchone()
                    if prior and (prior["ends"], prior["text"]) == (end, cue["text"]):
                        continue
                    abort(409, "Submit new cues in chronological order with distinct start times.")
                con.execute("INSERT INTO live_caption_cue VALUES(?,?,?,?,?)", (event, opens, start, end, cue["text"]))
                latest = start
                inserted += 1
            state = action(con, approval_key(event, opens), "caption", dict(event=event, occurrence=opens))
            return private(dict(accepted=inserted, approval=state))

    @app.get("/events/<slug>/<int:opens>/captions")
    def viewer_event_captions(slug, opens):
        with tx() as con:
            scope, _ = audience_access(con, slug, opens)
            uid = scope[0]
            row = settings(con, uid, opens)
            external = contributor(con, uid, opens)
            enabled = bool(external or row["enabled"])
            clock = request.args.get("clock") if external is None else None
            if clock:
                program = station_program(uid, opens)
                if program is None or program.identity != clock:
                    abort(404)
            gate = con.execute("SELECT status FROM action WHERE id=?", (approval_key(uid, opens),)).fetchone()
            rows = []
            if gate and gate["status"] == "eligible" and enabled:
                since = request.args.get("since", 0, type=int)
                if clock:
                    query = con.execute("""SELECT starts,ends,text FROM live_caption_station_cue
                                           WHERE event=? AND opens=? AND clock=? AND starts>?
                                           ORDER BY starts LIMIT 1000""", (uid, opens, clock, since))
                else:
                    query = con.execute("""SELECT starts,ends,text FROM live_caption_cue WHERE event=? AND opens=?
                                           AND starts>? ORDER BY starts LIMIT 1000""", (uid, opens, since))
                rows = [dict(cue) for cue in query]
        value = dict(cues=rows, enabled=enabled, language=external["language"] if external else row["language"])
        if external:
            value["source"] = "external"
        response = make_response(value)
        response.cache_control.no_store = True
        return response
