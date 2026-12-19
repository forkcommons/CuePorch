"""Structured generation using a workspace's configured loopback Ollama runtime."""

import http.client
import io
import json
import os
import select
import socket
import ssl
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock, RLock, Thread, local
from time import monotonic, sleep
from urllib.parse import urlsplit

from filelock import FileLock, Timeout


POLL_INTERVAL = 0.1
WORKER_STOP_TIMEOUT = 5.0


class ModelError(ValueError):
    pass


class _Cancelled(ModelError):
    pass


class WorkerUnavailable(RuntimeError):
    pass


class WorkerInactive(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkerStatus:
    label: str
    lock_path: str
    state: str
    stopped: bool
    lock_held: bool
    detail: str | None = None

    def __bool__(self):
        return self.stopped

    def as_dict(self):
        return dict(
            label=self.label,
            state=self.state,
            stopped=self.stopped,
            lock_held=self.lock_held,
        )


_WORKER_LOCK = RLock()
_WORKER_REGISTRY = {}
_WORKER_CONTEXT = local()


class _Worker:
    def __init__(self, lock_path, label, stopping):
        self.lock_path = str(lock_path)
        self.lock_key = os.path.normcase(os.path.abspath(self.lock_path))
        self.label = label
        self.stopping = stopping
        self.gate = RLock()
        self.thread = None
        self.state = "starting"
        self.sealed = False
        self.superseded = False
        self.detail = None


def _lock_is_held(lock_path):
    probe = FileLock(lock_path, timeout=0)
    try:
        probe.acquire()
    except (Timeout, OSError):
        return True
    try:
        probe.release()
    except OSError:
        pass
    return False


def _worker_status(handle):
    with _WORKER_LOCK:
        alive = handle.thread is not None and handle.thread.is_alive()
        state = "stopped" if handle.thread is not None and not alive else handle.state
        label, lock_path, detail = handle.label, handle.lock_path, handle.detail
    held = _lock_is_held(lock_path) if alive else False
    return WorkerStatus(label, lock_path, state, not alive, held, detail)


def _active_handles():
    with _WORKER_LOCK:
        handles = [
            handle
            for group in _WORKER_REGISTRY.values()
            for handle in group
        ]
    return [
        handle for handle in handles
        if handle.thread is not None and handle.thread.is_alive()
    ]


def _discard_worker(handle):
    with _WORKER_LOCK:
        handles = _WORKER_REGISTRY.get(handle.lock_key)
        if not handles:
            return
        try:
            handles.remove(handle)
        except ValueError:
            return
        if not handles:
            del _WORKER_REGISTRY[handle.lock_key]


def active_workers():
    return [_worker_status(handle) for handle in _active_handles()]


def unhealthy_workers():
    handles = _active_handles()
    with _WORKER_LOCK:
        unhealthy = [handle for handle in handles if handle.sealed]
    return [_worker_status(handle) for handle in unhealthy]


def check_worker_write():
    handle = getattr(_WORKER_CONTEXT, "handle", None)
    if handle is None:
        return
    finalizing = bool(getattr(_WORKER_CONTEXT, "finalizing", False))
    with _WORKER_LOCK:
        inactive = handle.sealed or handle.superseded or (
            handle.stopping.is_set() and not finalizing
        )
    if inactive:
        raise WorkerInactive(f"{handle.label} is no longer active for this workspace.")


@contextmanager
def worker_finalize():
    previous = bool(getattr(_WORKER_CONTEXT, "finalizing", False))
    _WORKER_CONTEXT.finalizing = True
    try:
        yield
    finally:
        _WORKER_CONTEXT.finalizing = previous


class PreparedPublication:
    """External side effects staged in memory until the owning transaction commits."""

    def __init__(self, commit, abort=None):
        self._commit = commit
        self._abort = abort
        self._finished = False

    def commit(self):
        if self._finished:
            return
        self._finished = True
        self._commit()

    def abort(self):
        if self._finished:
            return
        self._finished = True
        if self._abort is not None:
            self._abort()


_TX_PUBLICATIONS = local()


def _as_publication(publication):
    if hasattr(publication, "commit") and hasattr(publication, "abort"):
        return publication
    return PreparedPublication(publication)


def begin_publications():
    stack = getattr(_TX_PUBLICATIONS, "stack", None)
    if stack is None:
        stack = []
        _TX_PUBLICATIONS.stack = stack
    frame = []
    stack.append(frame)
    return frame


def defer_publication(publication):
    publication = _as_publication(publication)
    stack = getattr(_TX_PUBLICATIONS, "stack", None)
    if stack:
        stack[-1].append(publication)
        return
    with worker_publication():
        publication.commit()


def commit_publications(frame):
    stack = getattr(_TX_PUBLICATIONS, "stack", None)
    if stack and stack[-1] is frame:
        stack.pop()
    if stack:
        stack[-1].extend(frame)
        return
    index = 0
    try:
        for index, publication in enumerate(frame):
            publication.commit()
    except BaseException:
        for pending in reversed(frame[index + 1:]):
            pending.abort()
        raise


def abort_publications(frame):
    stack = getattr(_TX_PUBLICATIONS, "stack", None)
    if stack and stack[-1] is frame:
        stack.pop()
    for publication in reversed(frame):
        publication.abort()


@contextmanager
def worker_publication():
    """Serialize worker side effects with stop() closing the gate before returning."""
    handle = getattr(_WORKER_CONTEXT, "handle", None)
    if handle is None:
        yield
        return
    with handle.gate:
        with _WORKER_LOCK:
            inactive = handle.sealed or handle.superseded
        if inactive:
            raise WorkerInactive(f"{handle.label} is no longer active for this workspace.")
        check_worker_write()
        yield


def catalog_lock(root, timeout=30.0):
    """Acquire the catalog lock while honoring worker ownership and stop requests."""
    lock = FileLock(str(Path(root) / ".catalog.lock"), timeout=0)
    deadline = monotonic() + timeout
    while True:
        check_worker_write()
        try:
            lock.acquire(timeout=0)
        except Timeout:
            if monotonic() >= deadline:
                raise
            sleep(0.05)
            continue
        try:
            check_worker_write()
        except BaseException:
            lock.release()
            raise
        return lock


def _cancelled(stopping):
    if stopping is None:
        return False
    return bool(stopping() if callable(stopping) else stopping.is_set())


def _check_cancelled(stopping):
    if _cancelled(stopping):
        raise _Cancelled("The local model request was interrupted.")


def _connect(host, port, timeout, stopping):
    deadline = monotonic() + timeout
    while True:
        _check_cancelled(stopping)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out connecting to the local model server.")
        try:
            sock = socket.create_connection((host, port), timeout=min(POLL_INTERVAL, remaining))
            break
        except TimeoutError:
            continue
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    return sock


def _secure(sock, host, timeout, stopping):
    try:
        wrapped = ssl.create_default_context().wrap_socket(
            sock, server_hostname=host, do_handshake_on_connect=False)
    except BaseException:
        sock.close()
        raise
    deadline = monotonic() + timeout
    try:
        wrapped.setblocking(False)
        while True:
            _check_cancelled(stopping)
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out securing the connection to the local model server.")
            try:
                wrapped.do_handshake()
                break
            except ssl.SSLWantReadError:
                select.select([wrapped], [], [], min(POLL_INTERVAL, remaining))
            except ssl.SSLWantWriteError:
                select.select([], [wrapped], [], min(POLL_INTERVAL, remaining))
    except BaseException:
        wrapped.close()
        raise
    wrapped.setblocking(True)
    return wrapped


class _CancellableRaw(io.RawIOBase):
    def __init__(self, sock, stopping, timeout):
        super().__init__()
        self.sock = sock
        self.stopping = stopping
        self.timeout = timeout
        self.deadline = monotonic() + timeout

    def readable(self):
        return True

    def readinto(self, buffer):
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        view = memoryview(buffer).cast("B")
        if not view:
            return 0
        while True:
            _check_cancelled(self.stopping)
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out reading from the local model server.")
            self.sock.settimeout(min(POLL_INTERVAL, remaining))
            try:
                count = self.sock.recv_into(view)
            except (TimeoutError, BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                continue
            if count:
                self.deadline = monotonic() + self.timeout
            return count

    def close(self):
        if not self.closed:
            try:
                self.sock.close()
            finally:
                super().close()


class _CancellableSocket:
    def __init__(self, sock, stopping, read_timeout, write_timeout):
        self.sock = sock
        self.stopping = stopping
        self.read_timeout = read_timeout
        self.write_timeout = write_timeout
        self.reader = None

    def makefile(self, mode="rb", buffering=None):
        if self.reader is None:
            raw = _CancellableRaw(self.sock, self.stopping, self.read_timeout)
            self.reader = io.BufferedReader(raw, buffer_size=8192)
        return self.reader

    def sendall(self, data):
        view = memoryview(data).cast("B")
        deadline = monotonic() + self.write_timeout
        while view:
            _check_cancelled(self.stopping)
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out sending to the local model server.")
            self.sock.settimeout(min(POLL_INTERVAL, remaining))
            try:
                sent = self.sock.send(view[:65536])
            except (TimeoutError, BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                continue
            if not sent:
                raise ConnectionError("The local model server closed the connection.")
            view = view[sent:]
            deadline = monotonic() + self.write_timeout

    def close(self):
        if self.reader is None:
            self.sock.close()


def loopback_origin(value):
    try:
        origin = urlsplit(value)
        if (origin.scheme not in ("http", "https") or origin.hostname not in ("localhost", "127.0.0.1", "::1")
                or origin.username is not None or origin.password is not None or origin.path not in ("", "/")
                or origin.query or origin.fragment or origin.port == 0):
            return None
        return origin._replace(path="").geturl()
    except ValueError:
        return None


def local_model_name(name):
    return bool(name) and not name.casefold().endswith((":cloud", "-cloud"))


def canonical_name(name):
    name = name.casefold().removeprefix("registry.ollama.ai/").removeprefix("library/")
    return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"


def read_json(response, limit, *, stopping=None):
    data = bytearray()
    read = getattr(response, "read1", None) or response.read
    while True:
        _check_cancelled(stopping)
        chunk = read(8192)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > limit:
            raise ModelError("The configured local model server returned too much data.")
        _check_cancelled(stopping)
    return json.loads(data)


def _request_json(origin, method, path, *, payload=None, stopping=None, connect_timeout,
                  read_timeout, write_timeout, limit):
    parsed = urlsplit(origin)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    sock = _connect(host, port, connect_timeout, stopping)
    if parsed.scheme == "https":
        sock = _secure(sock, host, connect_timeout, stopping)
    connection = http.client.HTTPConnection(host, port, timeout=connect_timeout)
    connection.sock = _CancellableSocket(sock, stopping, read_timeout, write_timeout)
    response = None
    try:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            return response.status, None
        return response.status, read_json(response, limit, stopping=stopping)
    finally:
        if response is not None:
            response.close()
        connection.close()


def require_local_model(origin, model, *, stopping=None):
    if not origin or not loopback_origin(origin) or not local_model_name(model):
        raise ModelError("Choose an installed model on a loopback Ollama server.")
    try:
        status, inventory = _request_json(
            origin, "GET", "/api/tags", stopping=stopping, connect_timeout=3, read_timeout=5,
            write_timeout=5, limit=2 * 1024 * 1024)
        if status != 200:
            inventory = None
    except _Cancelled:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise ModelError("CuePorch could not verify the installed local Ollama models.") from exc
    models = inventory.get("models") if isinstance(inventory, dict) else None
    if not isinstance(models, list):
        raise ModelError("CuePorch could not verify the installed local Ollama models.")
    expected = canonical_name(model)
    for entry in models:
        name = (entry.get("model") or entry.get("name")) if isinstance(entry, dict) else None
        if isinstance(name, str) and canonical_name(name) == expected:
            if entry.get("remote_host") or entry.get("remote_model"):
                raise ModelError("The configured Ollama model is a cloud alias. Choose an installed local model.")
            return
    raise ModelError("The configured Ollama model is missing from the local server's inventory.")


def runtime():
    model = os.environ.get("CUEPORCH_OLLAMA_MODEL", "").strip()
    origin = loopback_origin(os.environ.get("CUEPORCH_OLLAMA_HOST", "http://127.0.0.1:11434"))
    return (origin, model) if origin and local_model_name(model) else None


def generate(prompt, schema, *, images=None, stopping=None):
    _check_cancelled(stopping)
    configured = runtime()
    if not configured:
        raise ModelError("Configure a local Ollama model before using generation or video questions.")
    origin, model = configured
    require_local_model(origin, model, stopping=stopping)
    _check_cancelled(stopping)
    try:
        status, body = _request_json(
            origin, "POST", "/api/generate", payload={
                "model": model, "prompt": prompt, "format": schema, "stream": False,
                **({"images": images} if images else {}),
                "options": {"temperature": 0, "num_predict": 2400},
            }, stopping=stopping, connect_timeout=4, read_timeout=120, write_timeout=120,
            limit=128 * 1024)
        if status != 200:
            raise ModelError("The configured local model could not generate a result.")
        if not isinstance(body, dict) or body.get("done") is not True or body.get("done_reason") == "length":
            raise ModelError("The configured local model returned an incomplete result.")
        return json.loads(body["response"])
    except _Cancelled:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise ModelError("The configured local model is unavailable. Start it and retry.") from exc
    except (json.JSONDecodeError, UnicodeError, KeyError, TypeError) as exc:
        raise ModelError("The configured local model returned invalid JSON.") from exc


def start_worker(app, lock_path, label, process, *, ready=None, stopping=None):
    if not (ready or runtime)():
        return lambda: WorkerStatus(label, str(lock_path), "stopped", True, False)
    if stopping is None:
        stopping = Event()
    handle = _Worker(lock_path, label, stopping)
    with _WORKER_LOCK:
        registered = _WORKER_REGISTRY.get(handle.lock_key, [])
        alive = [
            item for item in registered
            if item.thread is not None and item.thread.is_alive()
        ]
        if alive:
            _WORKER_REGISTRY[handle.lock_key] = alive
        elif registered:
            del _WORKER_REGISTRY[handle.lock_key]
        sealed = next((item for item in alive if item.sealed), None)
        if sealed is not None:
            raise WorkerUnavailable(
                f"{label} cannot start because {sealed.label} is still {sealed.state} "
                "for this workspace. Wait for it to stop or restart CuePorch."
            )
        if not alive and _lock_is_held(handle.lock_path):
            raise WorkerUnavailable(
                f"{label} cannot start because another worker holds this workspace's lock."
            )

    def run():
        _WORKER_CONTEXT.handle = handle
        _WORKER_CONTEXT.finalizing = False
        lock = FileLock(handle.lock_path, timeout=0)
        try:
            while not stopping.wait(1):
                try:
                    lock.acquire(timeout=0)
                except Timeout:
                    if stopping.is_set():
                        return
                    with _WORKER_LOCK:
                        siblings = [
                            item for item in _WORKER_REGISTRY.get(handle.lock_key, ())
                            if item is not handle
                            and item.thread is not None
                            and item.thread.is_alive()
                            and not item.sealed
                        ]
                    if siblings:
                        continue
                    with _WORKER_LOCK:
                        handle.state = "blocked"
                        handle.detail = f"{label} could not acquire {handle.lock_path}."
                    app.logger.error(
                        "%s could not acquire %s; another worker holds this workspace.",
                        label, handle.lock_path,
                    )
                    return
                except Exception:
                    with _WORKER_LOCK:
                        sealed = handle.sealed
                    if sealed or stopping.is_set():
                        return
                    app.logger.exception("%s could not acquire its workspace lock", label)
                    continue
                try:
                    if stopping.is_set():
                        return
                    with _WORKER_LOCK:
                        if handle.sealed:
                            return
                        if handle.state == "starting":
                            handle.state = "running"
                    process(stopping)
                except (WorkerInactive, InterruptedError):
                    if stopping.is_set():
                        return
                    app.logger.exception("%s could not process its queue", label)
                except Exception:
                    with _WORKER_LOCK:
                        sealed = handle.sealed
                    if sealed:
                        return
                    app.logger.exception("%s could not process its queue", label)
                finally:
                    lock.release()
        finally:
            _WORKER_CONTEXT.handle = None
            _WORKER_CONTEXT.finalizing = False
            with _WORKER_LOCK:
                handle.state = "stopped"
                handle.detail = None
            _discard_worker(handle)

    worker = Thread(target=run, name=label, daemon=True)
    with _WORKER_LOCK:
        handle.thread = worker
        handle.state = "running"
        _WORKER_REGISTRY.setdefault(handle.lock_key, []).append(handle)
    try:
        worker.start()
    except BaseException:
        _discard_worker(handle)
        raise
    stop_lock = Lock()

    def stop():
        stopping.set()
        with stop_lock:
            with _WORKER_LOCK:
                if worker.is_alive() and not handle.sealed:
                    handle.state = "stopping"
            worker.join(timeout=WORKER_STOP_TIMEOUT)
            if worker.is_alive():
                with handle.gate:
                    if worker.is_alive():
                        with _WORKER_LOCK:
                            first_timeout = not handle.sealed
                            handle.sealed = True
                            handle.state = "abandoned"
                            handle.detail = (
                                f"{label} did not stop within {WORKER_STOP_TIMEOUT:.1f} seconds; "
                                "its daemon thread may still hold the workspace lock."
                            )
                        if first_timeout:
                            app.logger.error(
                                "%s did not stop within %.1f seconds; abandoning its daemon thread "
                                "and blocking workspace restart until it exits.",
                                label, WORKER_STOP_TIMEOUT,
                            )
                    else:
                        with _WORKER_LOCK:
                            handle.state = "stopped"
                        _discard_worker(handle)
            else:
                with _WORKER_LOCK:
                    handle.state = "stopped"
                _discard_worker(handle)
        return _worker_status(handle)

    return stop
