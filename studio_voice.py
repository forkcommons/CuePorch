"""Transient microphone recognition for the Studio teleprompter."""

from collections import deque
from contextlib import suppress
import json
import logging
from queue import Empty, Full, Queue
import subprocess
from threading import Event, Lock, Thread
from time import monotonic, time
from uuid import uuid4

from flask import abort, make_response, request

import ai_usage
from event_captions import live_runtime


PCM_BYTES = 16000  # Half a second of signed 16-bit, 16 kHz mono audio.
IDLE_SECONDS = 20
MAX_RECORDERS = 8


class Recognition:
    def __init__(self, actor, runtime, *, ledger=None, job_id=None, started_at=None,
                 backend=None, backend_kind=None):
        self.actor = actor
        self.ledger = ledger
        self.job_id = job_id
        self.backend = backend
        self.backend_kind = backend_kind
        self.started_at = time() if started_at is None else started_at
        self.pcm = Queue(maxsize=8)
        self.lines = deque(maxlen=16)
        self.spoken = []
        self.bytes_received = 0
        self.cues = 0
        self.error = None
        self.finalized = False
        self.lock = Lock()
        self.done = Event()
        self.ending = Event()
        self.user_cancelled = False
        self.cancel_requested = False
        self.returncode = None
        self.state = "starting"
        self.last_activity = monotonic()
        args, env = runtime
        self.process = subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.reader = Thread(target=self.collect, name="CuePorch prompter results", daemon=True)
        self.writer = Thread(target=self.feed, name="CuePorch prompter microphone", daemon=True)
        self.reader.start()
        self.writer.start()

    def collect(self):
        with self.process.stdout as stream:
            for raw in stream:
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                with self.lock:
                    if message["type"] == "ready":
                        self.state = "listening"
                    elif message["type"] == "cue":
                        cue = message["event"]
                        if cue["committed_delta"]:
                            self.lines.append({"sequence": cue["seq"], "text": cue["committed_delta"]})
                            self.spoken.append(cue["committed_delta"])
                            self.cues += 1
                    elif message["type"] == "error":
                        self.state = "unavailable"
                        self.error = str(message.get("code") or "Speech recognition failed.")

    def feed(self):
        try:
            while not self.ending.is_set() and self.process.poll() is None:
                try:
                    data = self.pcm.get(timeout=0.25)
                except Empty:
                    continue
                self.process.stdin.write(data)
                self.process.stdin.flush()
        except OSError:
            pass
        finally:
            if self.process.poll() is None:
                self.ending.set()
                with suppress(OSError):
                    self.process.terminate()
            with suppress(OSError):
                self.process.stdin.close()
            timed_out = False
            returncode = None
            try:
                returncode = self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                timed_out = True
                self.process.kill()
                returncode = self.process.wait()
            self.returncode = returncode
            if not self.cancel_requested:
                if timed_out:
                    self.error = self.error or "The local speech worker did not stop in time."
                elif returncode not in (0, None):
                    self.error = self.error or "The local speech worker exited unexpectedly."
            self.reader.join(timeout=2)
            self.finish()

    def finish(self):
        with self.lock:
            if self.finalized:
                return
            self.finalized = True
            cues = self.cues
            spoken = " ".join(self.spoken)
            received = self.bytes_received
            user_cancelled = self.user_cancelled
        if self.error:
            status, error = "failed", self.error
        elif cues or received:
            status, error = "completed", None
        else:
            status, error = "cancelled", "The microphone session ended before audio was processed."
        metadata = {"cancelled_by_user": True} if user_cancelled else None
        try:
            if self.ledger is not None and self.job_id is not None:
                ended = time()
                self.ledger(self.job_id, self.actor, status=status, error=error,
                            started_at=self.started_at, ended_at=ended,
                            duration_seconds=max(0.0, ended - self.started_at),
                            audio_seconds=round(received / 32000.0, 3),
                            tokens=ai_usage.estimate_tokens(spoken), cues=cues, metadata=metadata,
                            backend=self.backend, backend_kind=self.backend_kind)
        finally:
            self.done.set()

    def cancel(self, *, user=True):
        self.cancel_requested = True
        if user:
            self.user_cancelled = True
        self.ending.set()
        if self.process.poll() is None:
            with suppress(OSError):
                self.process.terminate()

    def submit(self, data, after):
        if self.ending.is_set() or self.done.is_set():
            abort(410, "The microphone session has ended.")
        try:
            self.pcm.put_nowait(data)
        except Full:
            abort(503, "Local speech recognition is catching up.")
        with self.lock:
            self.last_activity = monotonic()
            self.bytes_received += len(data)
            return {"state": self.state, "lines": [line for line in self.lines if line["sequence"] > after]}


def register(app, staff, tx=None):
    sessions = {}
    lock = Lock()
    closed = Event()
    keeper = None

    def ledger_actor(actor):
        if actor.startswith("speaker:"):
            guest = actor.split(":", 2)[1] if actor.count(":") >= 2 else ""
            return (("speaker:" + guest) if guest else "speaker"), None
        if actor.startswith("team:"):
            return actor, actor[5:]
        return actor, None

    def write_ledger(job_id, actor, *, status, error=None, started_at, ended_at=None,
                     duration_seconds=None, audio_seconds=0.0, tokens=0, cues=None, metadata=None,
                     backend=None, backend_kind=None):
        if tx is None:
            return
        if backend is None:
            backend = ai_usage.live_backend("studio_voice")
        if backend_kind is None:
            backend_kind = ai_usage.backend_kind(
                *ai_usage.normalize_backend(backend), feature="studio_voice")
        actor_value, member = ledger_actor(actor)
        try:
            with tx() as con:
                ai_usage.record(con, job_id, "studio_voice", backend,
                                status=status, error=error, started_at=started_at, ended_at=ended_at,
                                duration_seconds=duration_seconds, audio_seconds=audio_seconds,
                                tokens=tokens, cues=cues, actor=actor_value, member_id=member,
                                metadata=metadata, backend_kind=backend_kind)
        except Exception:
            logging.getLogger(__name__).exception("Could not record studio voice session %s", job_id)

    def reap():
        while not closed.wait(1):
            with lock:
                for key, session in list(sessions.items()):
                    if session.done.is_set():
                        sessions.pop(key)
                    elif monotonic() - session.last_activity >= IDLE_SECONDS:
                        session.cancel(user=False)

    def start_for(actor):
        nonlocal keeper
        backend = ai_usage.live_backend("studio_voice")
        backend_kind = ai_usage.backend_kind(
            *ai_usage.normalize_backend(backend), feature="studio_voice")
        runtime = live_runtime("en")
        if not runtime:
            abort(503, "Install the local TextFlowKit voice runtime to use Auto.")
        session_id = uuid4().hex
        started_at = time()
        failed = False
        with lock:
            if closed.is_set():
                abort(503)
            for key in [key for key, session in sessions.items() if session.done.is_set()]:
                sessions.pop(key)
            if len(sessions) >= MAX_RECORDERS:
                abort(503, "There are already active voice sessions. Pause one and try again.")
            for session in sessions.values():
                if session.actor == actor:
                    session.cancel()
            write_ledger(session_id, actor, status="listening", started_at=started_at,
                         backend=backend, backend_kind=backend_kind)
            try:
                sessions[session_id] = Recognition(actor, runtime, ledger=write_ledger,
                                                   job_id=session_id, started_at=started_at,
                                                   backend=backend, backend_kind=backend_kind)
            except OSError:
                failed = True
            else:
                if keeper is None:
                    keeper = Thread(target=reap, name="CuePorch prompter cleanup", daemon=True)
                    keeper.start()
        if failed:
            write_ledger(session_id, actor, status="failed",
                         error="CuePorch could not start local speech recognition.",
                         started_at=started_at, ended_at=time(),
                         backend=backend, backend_kind=backend_kind)
            abort(503, "CuePorch could not start local speech recognition.")
        response = make_response({"session": session_id}, 201)
        response.cache_control.no_store = True
        return response

    def exchange(actor, key):
        with lock:
            session = sessions.get(key)
            if not session or session.actor != actor:
                abort(404)
            if request.method == "DELETE":
                session.cancel()
                return "", 204
        if request.mimetype != "application/octet-stream" or request.content_length != PCM_BYTES:
            abort(400, "Send a single half-second PCM buffer.")
        data = request.stream.read(PCM_BYTES)
        if len(data) != PCM_BYTES:
            abort(400)
        response = make_response(session.submit(data, request.args.get("after", 0, type=int)))
        response.cache_control.no_store = True
        return response

    @app.post("/api/studio/teleprompter/voice")
    def start_prompt_voice():
        return start_for(staff())

    @app.route("/api/studio/teleprompter/voice/<key>", methods=("POST", "DELETE"))
    def prompt_voice(key):
        return exchange(staff(), key)

    def stop():
        closed.set()
        with lock:
            active = list(sessions.values())
            sessions.clear()
        for session in active:
            session.cancel(user=False)
        for session in active:
            session.writer.join(timeout=5)
        if keeper:
            keeper.join(timeout=2)

    return stop, start_for, exchange
