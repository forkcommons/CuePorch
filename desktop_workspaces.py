"""Desktop operator's independently stored local workspaces."""

import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from uuid import UUID
from threading import Lock
from concurrent.futures import ThreadPoolExecutor, TimeoutError

import requests
from flask import abort, request


SESSION_URL = re.compile(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/desktop#[A-Za-z0-9_-]{43}")


def register(shell, home, initialized, save, same_origin):
    root = home / "workspaces"
    service = Path(__file__).with_name("desktop_service.py")
    children = {}
    lock = Lock()

    def list_entries():
        if not root.is_dir():
            return []
        entries = []
        for directory in root.iterdir():
            if re.fullmatch("[a-f0-9]{32}", directory.name) and (directory / "operator.json").is_file():
                owner = json.loads((directory / "operator.json").read_text(encoding="utf8"))
                entries.append(dict(id=str(UUID(directory.name)), name=owner["institution"]))
        return sorted(entries, key=lambda row: row["name"].casefold())

    @shell.get("/desktop/api/workspaces")
    def local_workspaces():
        return dict(workspaces=list_entries())

    @shell.put("/desktop/api/workspaces/<uuid:workspace>")
    def create_workspace(workspace):
        same_origin(False)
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
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if any(directory.iterdir()):
                abort(409, "This workspace directory already contains data.")
            keys = {key: secrets.token_urlsafe(32) for key in ("operator", "creator", "station", "publisher")}
            save(directory / "operator.json", keys | dict(institution=name))
            return dict(id=str(workspace), name=name), 201

    @shell.post("/desktop/api/workspaces/<uuid:workspace>/open")
    def open_workspace(workspace):
        same_origin(False)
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
