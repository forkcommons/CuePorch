"""Desktop operator's independently stored local workspaces."""

import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from uuid import UUID
from threading import Lock
from concurrent.futures import ThreadPoolExecutor, TimeoutError

import requests
from flask import abort, request


SESSION_URL = re.compile(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/desktop#[A-Za-z0-9_-]{43}")
OWNER_HEADER = "X-CuePorch-Operator"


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
            if re.fullmatch("[a-f0-9]{32}", directory.name) and (directory / "operator.json").is_file():
                record = json.loads((directory / "operator.json").read_text(encoding="utf8"))
                entries.append(dict(id=str(UUID(directory.name)), name=record["institution"]))
        return sorted(entries, key=lambda row: row["name"].casefold())

    @shell.get("/desktop/api/workspaces")
    def local_workspaces():
        authorized()
        return dict(workspaces=list_entries())

    @shell.put("/desktop/api/workspaces/<uuid:workspace>")
    def create_workspace(workspace):
        same_origin(False)
        authorized()
        if not initialized():
            abort(409, "Set up the primary workspace first.")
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
                os.rename(staging, directory)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
            return dict(id=str(workspace), name=name), 201

    @shell.post("/desktop/api/workspaces/<uuid:workspace>/open")
    def open_workspace(workspace):
        same_origin(False)
        authorized()
        directory = root / workspace.hex
        with lock:
            if not (directory / "operator.json").is_file():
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
