"""Desktop operator's independently stored local workspaces."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from uuid import UUID, uuid4
from threading import Lock
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing

import requests
from flask import abort, request

import team_branding


SESSION_URL = re.compile(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/desktop#[A-Za-z0-9_-]{43}")
OWNER_HEADER = "X-CuePorch-Operator"
WORKSPACE_ID = re.compile("[a-f0-9]{32}")
WORKSPACE_FILE = "workspace.json"


def workspace_identity(directory, save=None, create=False):
    """Return this workspace's stable identity, optionally creating it once."""
    path = directory / WORKSPACE_FILE
    if path.is_symlink() or (path.exists() and not path.is_file()):
        return None
    if path.is_file():
        try:
            record = json.loads(path.read_text(encoding="utf8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or record.get("schema") != 1:
            return None
        identifier = record.get("id")
        if not isinstance(identifier, str):
            return None
        identifier = identifier.lower()
        if WORKSPACE_ID.fullmatch(identifier) is None:
            return None
        created = record.get("created")
        if not isinstance(created, str) or not created:
            return None
        return dict(id=identifier, created=created)
    if not create or not directory.is_dir() or directory.is_symlink():
        return None
    record = dict(
        schema=1,
        id=uuid4().hex,
        created=datetime.now(timezone.utc).isoformat(),
    )
    try:
        if save is None:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False
            ) as f:
                json.dump(record, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(f.name, path)
        else:
            save(path, record)
    except OSError:
        return None
    return record


def nested(home):
    """Whether this shell is itself a workspace below a primary data directory."""
    return (home.parent.name == "workspaces"
            and WORKSPACE_ID.fullmatch(home.name) is not None)


def can_create(home):
    return not nested(home)


def workspace_name(directory, fallback):
    """The display name saved by Team settings, or the stored institution name."""
    database = directory / "institution.sqlite"
    try:
        with closing(sqlite3.connect(
                database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
            row = con.execute("SELECT label FROM team_branding WHERE id=1").fetchone()
    except (OSError, sqlite3.Error):
        return fallback
    return row[0] if row and isinstance(row[0], str) and row[0] else fallback


def register(shell, home, initialized, owner, save, same_origin):
    root = home / "workspaces"
    service = Path(__file__).with_name("desktop_service.py")
    children = {}
    lock = Lock()

    def authorized():
        if not owner():
            abort(403, "Only the owner of this workspace can manage workspaces on this computer.")

    def list_entries():
        if not root.is_dir():
            return []
        entries = []
        for directory in root.iterdir():
            if not WORKSPACE_ID.fullmatch(directory.name):
                continue
            if directory.is_symlink() or not directory.is_dir():
                continue
            credential = directory / "operator.json"
            if credential.is_symlink() or not credential.is_file():
                continue
            try:
                record = json.loads(credential.read_text(encoding="utf8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            institution = record.get("institution")
            if not isinstance(institution, str) or not institution.strip():
                continue
            entries.append(dict(id=str(UUID(directory.name)),
                                name=workspace_name(directory, institution)))
        return sorted(entries, key=lambda row: row["name"].casefold())

    @shell.get("/desktop/api/workspaces")
    def local_workspaces():
        same_origin(False)
        authorized()
        return dict(workspaces=list_entries())

    @shell.put("/desktop/api/workspaces/<uuid:workspace>")
    def create_workspace(workspace):
        same_origin(False)
        authorized()
        if not initialized():
            abort(409, "Set up the primary workspace first.")
        if not can_create(home):
            abort(409, "Create another workspace from the primary workspace.")
        body = request.get_json()
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 32:
            abort(400, "Enter a workspace name of up to 32 characters.")
        name = name.strip()
        with lock:
            for entry in list_entries():
                if entry["id"] == str(workspace) and entry["name"] == name:
                    return entry
                if entry["id"] == str(workspace) or entry["name"].casefold() == name.casefold():
                    abort(409, "That workspace already exists.")
            directory = root / workspace.hex
            if directory.is_symlink():
                abort(409, "This workspace directory is unavailable.")
            if directory.exists():
                if not directory.is_dir() or any(directory.iterdir()):
                    abort(409, "This workspace directory already contains data.")
                directory.rmdir()
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=".create-", dir=root))
            try:
                os.chmod(staging, 0o700)
                keys = {key: secrets.token_urlsafe(32)
                        for key in ("operator", "creator", "station", "publisher")}
                save(staging / "operator.json", keys | dict(institution=name))
                if workspace_identity(staging, save, create=True) is None:
                    raise OSError("Could not create the workspace identity.")
                os.rename(staging, directory)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
            return dict(id=str(workspace), name=name), 201

    @shell.patch("/desktop/api/workspace")
    def rename_workspace():
        same_origin(False)
        authorized()
        if not initialized():
            abort(409, "Set up the workspace before renaming it.")
        body = request.get_json()
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 32:
            abort(400, "Enter a workspace name of up to 32 characters.")
        name = name.strip()
        with lock:
            try:
                record = json.loads((home / "operator.json").read_text(encoding="utf8"))
            except (OSError, ValueError):
                abort(409, "This workspace is unavailable.")
            institution = record.get("institution") if isinstance(record, dict) else None
            if not isinstance(institution, str) or not institution.strip():
                abort(409, "This workspace is unavailable.")
            current = workspace_name(home, institution)
            if name == current:
                return dict(name=name)
            for entry in list_entries():
                if entry["name"].casefold() == name.casefold():
                    abort(409, "That workspace name is already in use.")
            database = home / "institution.sqlite"
            if not database.is_file():
                abort(409, "Open this workspace before renaming it.")
            try:
                with closing(sqlite3.connect(database, timeout=30)) as con, con:
                    row = con.execute("SELECT label FROM team_branding WHERE id=1").fetchone()
                    if row is None:
                        con.execute("INSERT INTO team_branding VALUES(1,?,?,?,?)",
                                    (name, team_branding.DEFAULT_ACCENT, None, uuid4().hex))
                    else:
                        con.execute("UPDATE team_branding SET label=?, revision=? WHERE id=1",
                                    (name, uuid4().hex))
            except sqlite3.Error:
                abort(503, "Could not rename this workspace. Try again.")
            return dict(name=name)

    @shell.post("/desktop/api/workspaces/<uuid:workspace>/open")
    def open_workspace(workspace):
        same_origin(False)
        authorized()
        directory = root / workspace.hex
        with lock:
            credential = directory / "operator.json"
            if directory.is_symlink() or credential.is_symlink():
                abort(409, "This workspace directory is unavailable.")
            if not credential.is_file():
                abort(404)
            child = children.get(workspace.hex)
            if child and child[0].poll() is None:
                return dict(url=child[1])
            # The child publishes its own freshly authenticated session URL on stdout.
            # A pre-existing instance of the same workspace returns its current URL.
            command = [sys.executable]
            if not getattr(sys, "frozen", False):
                command.append(str(service))
            environment = {k: v for k, v in os.environ.items()
                           if not k.upper().startswith(("CUEPORCH_", "PEERTUBE_"))}
            environment.update(CUEPORCH_DESKTOP_PORT="0", PYINSTALLER_RESET_ENVIRONMENT="1")
            child = subprocess.Popen(command + ["--data", str(directory)], env=environment,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with ThreadPoolExecutor(max_workers=1) as reader:
                try:
                    line = reader.submit(child.stdout.readline).result(timeout=45)
                    url = line.decode("utf8").strip()
                    if not SESSION_URL.fullmatch(url):
                        raise ValueError("Invalid workspace startup response")
                except (OSError, ValueError, TimeoutError):
                    child.terminate()
                    child.wait(timeout=10)
                    abort(503, "Could not start the workspace. Its library is preserved.")
                finally:
                    child.stdout.close()
            children[workspace.hex] = child, url
            return dict(url=url)

    def stop():
        for process, url in children.values():
            if process.poll() is not None:
                continue
            base, token = url.split("#")
            try:
                with requests.Session() as client:
                    client.trust_env = False
                    client.post(base + "/api/quit", headers={"Authorization": "Bearer " + token},
                                timeout=2, allow_redirects=False)
                process.wait(timeout=8)
            except (requests.RequestException, subprocess.TimeoutExpired):
                process.terminate()
                process.wait(timeout=8)
    return stop
