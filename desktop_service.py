"""Local desktop onboarding and runtime for the packaged institution service."""

import argparse
import base64
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import subprocess
import threading
from pathlib import Path

from filelock import FileLock, Timeout
from flask import Flask, abort, jsonify, render_template, request
from waitress import create_server, wasyncore

import desktop_workspaces
import local_model
import network_runtime
import organization
import dash_transmitter
import team_branding
from browser_account_security import same_origin
from institution import create_app
from peertube_destination import PeerTube


def save(path, values):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as f:
        json.dump(values, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


LOCK_FILE = "desktop.lock"


def _stop_app(app):
    extensions = getattr(app, "extensions", {}) or {}
    hooks = [
        (name, hook)
        for name, hook in extensions.items()
        if isinstance(name, str) and name.startswith("stop_") and callable(hook)
    ]
    preferred = (
        "stop_editor",
        "stop_caption_jobs",
        "stop_ai_drafts",
        "stop_file_links",
        "stop_event_capture",
        "stop_integration_watches",
        "stop_folder_slack",
        "stop_social_publication",
    )
    ordered = []
    remaining = list(hooks)
    for name in preferred:
        for index, (hook_name, hook) in enumerate(remaining):
            if hook_name == name:
                ordered.append((hook_name, hook))
                del remaining[index]
                break
    ordered.extend(remaining)
    first_error = None
    for _name, hook in ordered:
        try:
            hook()
        except Exception as exc:
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


def main():
    if getattr(sys, "frozen", False):
        tools = Path(sys._MEIPASS) / "media-tools"
        os.environ["PATH"] = str(tools) + os.pathsep + os.environ.get("PATH", "")
    if len(sys.argv) > 1 and sys.argv[1] == "--dash-transmitter":
        raise SystemExit(dash_transmitter.main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "--lan-edge":
        import lan_edge
        raise SystemExit(lan_edge.main(sys.argv[2:]))
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True, type=Path)
    archive = parser.add_mutually_exclusive_group()
    archive.add_argument("--export-archive", type=Path)
    archive.add_argument("--restore-live-bindings", type=Path)
    archive.add_argument("--restore-translation-history", type=Path)
    archive.add_argument("--restore-governance", type=Path)
    args = parser.parse_args()
    home = args.data.resolve()
    if any(path is not None for path in (args.export_archive, args.restore_live_bindings,
                                         args.restore_translation_history, args.restore_governance)):
        if not (home / "institution.sqlite").is_file():
            parser.error("Choose an initialized CuePorch workspace with --data.")
        try:
            with FileLock(home / LOCK_FILE, timeout=0):
                if args.export_archive is not None:
                    from export_institution import export
                    export(home / "collection", home / "institution.sqlite", args.export_archive)
                elif args.restore_live_bindings is not None:
                    from portable_live_bindings import restore
                    print(json.dumps(restore(args.restore_live_bindings, home / "institution.sqlite")))
                elif args.restore_translation_history is not None:
                    from subtitle_translation_batches import restore_history
                    print(json.dumps(restore_history(args.restore_translation_history, home / "institution.sqlite")))
                else:
                    from portable_governance import restore_governance
                    print(json.dumps(restore_governance(args.restore_governance, home / "institution.sqlite")))
        except Timeout:
            parser.error("Shut down CuePorch before exporting or restoring the workspace.")
        return
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = home / "desktop-session.json"
    lock = FileLock(home / LOCK_FILE)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        if handle.exists():
            print(read(handle)["url"], flush=True)
            return
        raise RuntimeError("CuePorch is starting. Try again in a moment.")
    owner = home / "operator.json"
    config = home / "desktop-settings.json"
    token = secrets.token_urlsafe(32)
    port = int(os.environ.get("CUEPORCH_DESKTOP_PORT", "19001"))
    base = "http://127.0.0.1:" + str(port)
    shell = Flask(__name__)
    mutation = threading.Lock()
    stopping = threading.Event()
    institution = None
    organization_root = home.parent.parent if desktop_workspaces.nested(home) else home
    settings = read(config) if config.exists() else {}

    def activate():
        keys = read(owner)
        pending = keys.get("first_run_branding")
        destination = settings.get("origin") or os.environ.get(
            "CUEPORCH_PEERTUBE_ORIGIN"
        )
        if destination:
            os.environ["CUEPORCH_PEERTUBE_ORIGIN"] = destination
            if settings.get("origin"):
                os.environ.update(
                    PEERTUBE_USERNAME=settings["username"],
                    PEERTUBE_PASSWORD=settings["password"],
                )
        os.environ.update(
            CUEPORCH_STATION_KEY=keys["station"], CUEPORCH_CREATOR_KEY=keys["creator"]
        )
        collection = home / "collection"
        if not (collection / "manifest.json").exists():
            (collection / "objects").mkdir(parents=True, exist_ok=True)
            save(
                collection / "manifest.json",
                {"schema": 1, "institution": keys["institution"], "works": []},
            )
        options = {}
        if pending:
            logo = pending.get("logo")
            image = (logo["mime"], base64.b64decode(logo["data"])) if logo else None
            options["initial_branding"] = (pending["accent"], image)
        def organization_policy():
            identity = desktop_workspaces.workspace_identity(home)
            if identity is None:
                return None
            return organization.WorkspaceSharingPolicy(
                organization_root, identity["id"],
            )

        app = create_app(
            collection,
            home / "institution.sqlite",
            keys["operator"],
            keys["institution"],
            os.environ.get("CUEPORCH_SIMULATOR"),
            organization_policy=organization_policy,
            server=False,
            **options,
        )
        organization.register_claim(app, organization_root, same_origin, home)
        if pending:
            keys.pop("first_run_branding")
            try:
                save(owner, keys)
            except OSError:
                _stop_app(app)
                raise
        return app

    if owner.exists():
        institution = activate()
        # Existing installations gain a stable identity on restart. This is not
        # enrollment; the workspace still has to be added to the directory explicitly.
        try:
            desktop_workspaces.workspace_identity(home, save, create=True)
        except OSError:
            pass

    @shell.before_request
    def local_access():
        if request.host != "127.0.0.1:" + str(port):
            abort(403)
        if request.path.startswith("/desktop/api/"):
            header_ok = hmac.compare_digest(
                request.headers.get("Authorization", ""), "Bearer " + token
            )
            cookie_ok = hmac.compare_digest(
                request.cookies.get("cueporch_desktop", ""), token
            )
            if not (header_ok or cookie_ok):
                abort(403)

    @shell.get("/healthz")
    def desktop_healthz():
        return (
            jsonify(ok=True, service="cueporch-desktop", version=network_runtime.app_version()),
            200,
            {"Cache-Control": "no-store"},
        )

    @shell.get("/ready")
    def desktop_ready():
        unhealthy = local_model.unhealthy_workers()
        if unhealthy:
            return (
                jsonify(
                    ok=False, ready=False, configured=institution is not None,
                    version=network_runtime.app_version(),
                    unhealthy_workers=[item.as_dict() for item in unhealthy],
                ),
                503,
                {"Cache-Control": "no-store"},
            )
        return (
            jsonify(ok=True, ready=True, configured=institution is not None, version=network_runtime.app_version()),
            200,
            {"Cache-Control": "no-store"},
        )

    @shell.get("/desktop")
    def desktop():
        return render_template("desktop.html", logo_bytes=team_branding.LOGO_BYTES,
                               logo_mb=team_branding.LOGO_BYTES // 1_000_000,
                               can_create=desktop_workspaces.can_create(home))

    @shell.get("/desktop/api/status")
    def status():
        keys = read(owner) if institution is not None else {}
        institution_name = keys.get("institution")
        name = (desktop_workspaces.workspace_name(home, institution_name)
                if isinstance(institution_name, str) and institution_name else None)
        response = jsonify(
            institution=institution_name,
            workspace_name=name,
            operator=keys.get("operator"),
            can_create=desktop_workspaces.can_create(home),
            origin=settings.get("origin") or os.environ.get("CUEPORCH_PEERTUBE_ORIGIN"),
            data=str(home),
            version=network_runtime.app_version(),
        )
        response.set_cookie(
            "cueporch_desktop",
            token,
            httponly=True,
            samesite="Strict",
            path="/desktop",
        )
        return response

    @shell.get("/desktop/api/diagnostics")
    def diagnostics():
        db_path = home / "institution.sqlite"
        wal_mode = None
        foreign_keys = None
        schema_version = None
        if db_path.is_file():
            try:
                con = sqlite3.connect(db_path, timeout=5)
                try:
                    wal_mode = con.execute("PRAGMA journal_mode").fetchone()[0]
                    foreign_keys = con.execute("PRAGMA foreign_keys").fetchone()[0]
                    schema_version = con.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    con.close()
            except sqlite3.Error:
                pass
        log_lines = []
        log_path = home / "service.log"
        if log_path.is_file():
            try:
                raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-100:]
                for line in raw_lines:
                    scrubbed = re.sub(r"Bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]", line)
                    scrubbed = re.sub(r"/desktop#[A-Za-z0-9._~+/-]+", "/desktop#[REDACTED]", scrubbed)
                    log_lines.append(scrubbed)
            except OSError:
                pass
        return (
            jsonify(
                version=network_runtime.app_version(),
                python=sys.version.split()[0],
                data=str(home),
                configured=institution is not None,
                wal_mode=wal_mode,
                foreign_keys=foreign_keys,
                schema_version=schema_version,
                recent_log_lines=log_lines,
            ),
            200,
            {"Cache-Control": "no-store"},
        )

    @shell.post("/desktop/api/setup")
    def setup():
        nonlocal institution, settings
        same_origin(False)
        request.max_content_length = team_branding.LOGO_BYTES + 65_536
        with mutation:
            if request.mimetype == "multipart/form-data":
                body = request.form
                local_host = body.get("localHost") == "yes"
                upload = request.files.get("logo")
            else:
                body = request.get_json()
                if not isinstance(body, dict):
                    abort(400, "Enter workspace setup details.")
                local_host = body.get("localHost") is True
                upload = None
            name = body.get("institution", "")
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 150:
                abort(400, "Enter the institution name.")
            name = name.strip()
            keys = read(owner) if owner.exists() else None
            if keys and keys["institution"] != name:
                abort(409, "The existing institution name must be preserved.")
            if institution and os.environ.get("CUEPORCH_PEERTUBE_ORIGIN"):
                abort(409, "A publishing host is already configured.")
            origin = str(body.get("origin", "")).strip().rstrip("/")
            new = {}
            if not keys:
                if (home / "institution.sqlite").exists() or (
                    home / "collection/manifest.json"
                ).exists():
                    abort(
                        409,
                        "Existing data requires its original operator.json. Restore that file first.",
                    )
                keys = dict(
                    institution=name,
                    **{k: secrets.token_urlsafe(32) for k in ("operator", "creator", "station", "publisher")},
                )
            first_run = institution is None
            if first_run:
                previous = keys.get("first_run_branding") or {}
                name, accent = team_branding.identity_fields(
                    name, body.get("accent", previous.get("accent", team_branding.DEFAULT_ACCENT)),
                )
                logo = previous.get("logo")
                if upload and upload.filename:
                    mime, content = team_branding.logo_bytes(upload)
                    logo = dict(mime=mime, data=base64.b64encode(content).decode("ascii"))
                keys["first_run_branding"] = dict(accent=accent, logo=logo)
                save(owner, keys)
            elif upload or "accent" in body:
                abort(409, "Edit an existing workspace’s branding in Team settings.")
            if local_host:
                from deploy.bootstrap import provision as provision_host
                from provision_publisher import provision as provision_account

                if not shutil.which("docker"):
                    abort(
                        400,
                        "Start a Docker-compatible Linux container engine or connect an existing PeerTube host.",
                    )
                host = home / "host"
                try:
                    provision_host(host, 19000, 11935)
                    values = dict(
                        line.split("=", 1)
                        for line in (host / ".env").read_text().splitlines()
                        if "=" in line
                    )
                    if values.get("PUBLIC_HTTPS") == "true":
                        origin = "https://" + values["PUBLIC_HOST"]
                        if values.get("PUBLIC_PORT", "443") != "443":
                            origin += ":" + values["PUBLIC_PORT"]
                    else:
                        origin = "http://localhost:" + values.get(
                            "PUBLIC_PORT", "19000"
                        )
                    username = provision_account(
                        origin, keys, values["OPERATOR_PASSWORD"]
                    )
                    new = dict(
                        origin=origin, username=username, password=keys["publisher"]
                    )
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    abort(
                        400,
                        "Could not start the private video host. Check the container engine and its storage, then retry.",
                    )
            elif origin:
                new = dict(
                    origin=origin,
                    username=str(body.get("username", "")),
                    password=str(body.get("password", "")),
                )
                try:
                    PeerTube(origin, new["username"], new["password"])
                except Exception:
                    abort(
                        400,
                        "Could not sign in to the video host. Check its address and publishing account.",
                    )
            settings = new
            save(config, settings)
            if institution:
                old = institution
                institution = None
                _stop_app(old)
            remaining = local_model.active_workers()
            if remaining:
                labels = ", ".join(item.label for item in remaining)
                abort(
                    503,
                    f"CuePorch could not switch workspaces because {labels} did not stop. "
                    "Restart CuePorch and try again.",
                )
            try:
                institution = activate()
            except local_model.WorkerUnavailable as error:
                abort(503, str(error))
            if desktop_workspaces.workspace_identity(home, save, create=True) is None:
                abort(503, "Could not save this workspace's identity. Try again.")
            return jsonify(ok=True)

    def workspace_owner():
        try:
            keys = read(owner)
        except (OSError, ValueError):
            return False
        stored = keys.get("operator") if isinstance(keys, dict) else None
        supplied = request.headers.get(desktop_workspaces.OWNER_HEADER, "")
        if not isinstance(stored, str) or not stored or not isinstance(supplied, str):
            return False
        try:
            return hmac.compare_digest(supplied.encode("utf8"), stored.encode("utf8"))
        except UnicodeError:
            return False

    stop_workspaces = desktop_workspaces.register(
        shell, home, lambda: institution is not None, workspace_owner, save, same_origin,
    )
    organization.register(
        shell, organization_root, home, lambda: institution is not None,
        workspace_owner, save, same_origin,
    )

    @shell.post("/desktop/api/quit")
    def quit_app():
        threading.Timer(0.3, stopping.set).start()
        return jsonify(ok=True)

    def dispatch(env, start):
        path = env["PATH_INFO"]
        if (
            institution is None
            or path.startswith("/desktop")
            or path == "/static/ui/desktop.js"
        ):
            return shell(env, start)
        return institution(env, start)

    server = create_server(
        dispatch,
        host="127.0.0.1",
        port=port,
        threads=network_runtime.http_threads(default=8),
        max_request_body_size=int(
            os.environ.get("CUEPORCH_MAX_UPLOAD_BYTES", 8 * 1024**3)
        ),
    )
    try:
        if port == 0:
            port = int(server.effective_port)
            base = "http://127.0.0.1:" + str(port)
        url = base + "/desktop#" + token
        save(handle, {"url": url})
        print(url, flush=True)
        while not stopping.is_set():
            wasyncore.loop(timeout=0.2, count=1, map=server._map)
    finally:
        try:
            server.task_dispatcher.shutdown()
            wasyncore.close_all(server._map)
        finally:
            try:
                try:
                    stop_workspaces()
                finally:
                    if institution:
                        _stop_app(institution)
            finally:
                try:
                    handle.unlink(missing_ok=True)
                finally:
                    lock.release()


if __name__ == "__main__":
    main()
