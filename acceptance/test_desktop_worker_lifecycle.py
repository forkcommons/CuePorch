import json
import os
import random
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests
from filelock import FileLock, Timeout as LockTimeout
from flask import Flask, request
from PIL import Image
from playwright.sync_api import expect, sync_playwright

import desktop_service
import desktop_workspaces
import local_model
import team_branding
from browser import chromium
from test_transfer_restart import wait_for

KNOWN = (
    'stop_editor',
    'stop_caption_jobs',
    'stop_ai_drafts',
    'stop_file_links',
    'stop_event_capture',
    'stop_integration_watches',
    'stop_folder_slack',
    'stop_social_publication',
)


def _owner(home):
    (home / 'operator.json').write_text(
        json.dumps(
            {
                'institution': 'Inst',
                'operator': 'op',
                'creator': 'cr',
                'station': 'st',
                'publisher': 'pub',
            }
        ),
        encoding='utf-8',
    )


def _token(home):
    session = json.loads((home / 'desktop-session.json').read_text(encoding='utf-8'))
    return session['url'].split('#', 1)[1]


def _make_app(calls, label, extras=(), raise_name=None):
    app = Flask(label)

    def hook(name):
        def stop():
            calls.append((label, name))
            if name == raise_name:
                raise RuntimeError('boom ' + name)

        return stop

    for name in extras:
        app.extensions[name] = hook(name)
    for name in reversed(KNOWN):
        app.extensions[name] = hook(name)
    return app


def _install_main(monkeypatch, home, apps, loop):
    monkeypatch.setenv('CUEPORCH_DESKTOP_PORT', '19001')
    monkeypatch.delenv('CUEPORCH_PEERTUBE_ORIGIN', raising=False)
    monkeypatch.setattr(sys, 'argv', ['desktop_service', '--data', str(home)])

    shell_holder = {}
    real_flask = Flask

    def capture_flask(*args, **kwargs):
        app = real_flask(*args, **kwargs)
        shell_holder.setdefault('app', app)
        return app

    monkeypatch.setattr(desktop_service, 'Flask', capture_flask)

    def fake_create_app(*args, **kwargs):
        return apps.pop(0)

    monkeypatch.setattr(desktop_service, 'create_app', fake_create_app)

    class FakeDispatcher:
        def shutdown(self):
            pass

    class FakeServer:
        def __init__(self):
            self.task_dispatcher = FakeDispatcher()
            self._map = {}

    monkeypatch.setattr(desktop_service, 'create_server', lambda *a, **k: FakeServer())

    class FakeWasyncore:
        @staticmethod
        def loop(timeout, count, map=None):
            shell_holder['app'].testing = True
            loop(shell_holder['app'], home)

        @staticmethod
        def close_all(mapping):
            pass

    monkeypatch.setattr(desktop_service, 'wasyncore', FakeWasyncore)


def _post(client, token, path, json_body=None):
    kwargs = {
        'headers': {'Authorization': 'Bearer ' + token},
        'base_url': 'http://127.0.0.1:19001',
    }
    if json_body is not None:
        kwargs['json'] = json_body
    return client.post(path, **kwargs)


def test_reconfigure_order_and_quit_cleanup(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    _owner(home)
    calls = []
    apps = [
        _make_app(calls, 'old', extras=('stop_extra_a',)),
        _make_app(calls, 'new', extras=('stop_extra_b', 'stop_extra_c')),
    ]
    state = {'phase': 0}

    def loop(shell, home):
        if state['phase'] == 0:
            token = _token(home)
            resp = _post(
                shell.test_client(),
                token,
                '/desktop/api/setup',
                {'institution': 'Inst', 'origin': ''},
            )
            assert resp.status_code == 200, resp.data
            state['phase'] = 1
        elif state['phase'] == 1:
            token = _token(home)
            resp = _post(shell.test_client(), token, '/desktop/api/quit')
            assert resp.status_code == 200, resp.data
            state['phase'] = 2
        else:
            time.sleep(0.05)

    _install_main(monkeypatch, home, apps, loop)
    desktop_service.main()

    old_calls = [name for label, name in calls if label == 'old']
    new_calls = [name for label, name in calls if label == 'new']
    assert old_calls == list(KNOWN) + ['stop_extra_a']
    assert new_calls == list(KNOWN) + ['stop_extra_b', 'stop_extra_c']
    assert not (home / 'desktop-session.json').exists()

    lock = FileLock(home / desktop_service.LOCK_FILE)
    lock.acquire(timeout=0)
    lock.release()


def test_setup_stop_error_does_not_orphan_old_app(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    _owner(home)
    calls = []
    apps = [
        _make_app(
            calls,
            'old',
            extras=('stop_extra_a',),
            raise_name='stop_editor',
        )
    ]
    state = {'phase': 0, 'error': None}

    def loop(shell, home):
        if state['phase'] == 0:
            token = _token(home)
            with pytest.raises(RuntimeError, match='boom stop_editor') as excinfo:
                _post(
                    shell.test_client(),
                    token,
                    '/desktop/api/setup',
                    {'institution': 'Inst', 'origin': ''},
                )
            state['error'] = excinfo.value
            state['phase'] = 1
        elif state['phase'] == 1:
            token = _token(home)
            resp = _post(shell.test_client(), token, '/desktop/api/quit')
            assert resp.status_code == 200, resp.data
            state['phase'] = 2
        else:
            time.sleep(0.05)

    _install_main(monkeypatch, home, apps, loop)
    desktop_service.main()

    assert state['error'] is not None
    old_calls = [name for label, name in calls if label == 'old']
    assert old_calls == list(KNOWN) + ['stop_extra_a']
    assert len(old_calls) == len(KNOWN) + 1
    assert not (home / 'desktop-session.json').exists()

    lock = FileLock(home / desktop_service.LOCK_FILE)
    lock.acquire(timeout=0)
    lock.release()


def test_setup_fails_closed_while_worker_abandoned_then_recovers(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    _owner(home)
    calls = []
    old = _make_app(calls, 'old')
    new = _make_app(calls, 'new')
    apps = [old, new]
    entered, release = Event(), Event()
    errors = []

    class Logger:
        def error(self, message, *args):
            errors.append(message % args if args else message)

        def exception(self, message, *args):
            errors.append(message % args if args else message)

    monkeypatch.setattr(local_model, 'WORKER_STOP_TIMEOUT', 0.1)

    def unresponsive(stopping):
        entered.set()
        release.wait(10)

    stop_worker = local_model.start_worker(
        SimpleNamespace(logger=Logger()), home / '.ai-draft-run.lock',
        'CuePorch lifecycle fixture worker', unresponsive, ready=lambda: True,
    )

    def stop_old_ai():
        calls.append(('old', 'stop_ai_drafts'))
        stop_worker()

    old.extensions['stop_ai_drafts'] = stop_old_ai
    assert entered.wait(5)
    with pytest.raises(LockTimeout):
        with FileLock(home / '.ai-draft-run.lock', timeout=0):
            pass

    state = {'phase': 0}

    def loop(shell, home):
        if state['phase'] == 0:
            token = _token(home)
            resp = _post(
                shell.test_client(), token, '/desktop/api/setup',
                {'institution': 'Inst', 'origin': ''},
            )
            assert resp.status_code == 503, resp.data
            assert b'could not switch workspaces' in resp.data
            assert b'lifecycle fixture worker' in resp.data
            assert apps == [new]
            state['phase'] = 1
        elif state['phase'] == 1:
            ready = shell.test_client().get('/ready', base_url='http://127.0.0.1:19001')
            assert ready.status_code == 503
            unhealthy = ready.json['unhealthy_workers']
            assert [item['label'] for item in unhealthy] == ['CuePorch lifecycle fixture worker']
            assert set(unhealthy[0]) == {'label', 'state', 'stopped', 'lock_held'}
            assert unhealthy[0]['state'] == 'abandoned' and unhealthy[0]['lock_held'] is True
            assert unhealthy[0]['stopped'] is False
            body = ready.get_data(as_text=True)
            for secret in (
                str(home), json.dumps(str(home))[1:-1], str(tmp_path),
                json.dumps(str(tmp_path))[1:-1], '.ai-draft-run.lock',
                'lock_path', 'detail', 'did not stop',
            ):
                assert secret not in body
            release.set()
            deadline = time.monotonic() + 5
            while local_model.active_workers() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert local_model.active_workers() == []
            token = _token(home)
            resp = _post(
                shell.test_client(), token, '/desktop/api/setup',
                {'institution': 'Inst', 'origin': ''},
            )
            assert resp.status_code == 200, resp.data
            assert apps == []
            state['phase'] = 2
        elif state['phase'] == 2:
            token = _token(home)
            resp = _post(shell.test_client(), token, '/desktop/api/quit')
            assert resp.status_code == 200, resp.data
            state['phase'] = 3
        else:
            time.sleep(0.05)

    _install_main(monkeypatch, home, apps, loop)
    try:
        desktop_service.main()
    finally:
        release.set()
    assert stop_worker().stopped
    assert state['phase'] == 3
    assert len(errors) == 1 and 'lifecycle fixture worker' in errors[0]
    lock = FileLock(home / desktop_service.LOCK_FILE)
    lock.acquire(timeout=0)
    lock.release()


def test_unlink_failure_still_releases_lock(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    _owner(home)
    calls = []
    apps = [_make_app(calls, 'old'), _make_app(calls, 'new')]
    state = {'phase': 0}

    def loop(shell, home):
        if state['phase'] == 0:
            token = _token(home)
            resp = _post(
                shell.test_client(),
                token,
                '/desktop/api/setup',
                {'institution': 'Inst', 'origin': ''},
            )
            assert resp.status_code == 200, resp.data
            state['phase'] = 1
        elif state['phase'] == 1:
            token = _token(home)
            resp = _post(shell.test_client(), token, '/desktop/api/quit')
            assert resp.status_code == 200, resp.data
            state['phase'] = 2
        else:
            time.sleep(0.05)

    _install_main(monkeypatch, home, apps, loop)
    real_unlink = Path.unlink

    def flaky_unlink(self, *args, **kwargs):
        if self.name == 'desktop-session.json':
            raise OSError('unlink failed')
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', flaky_unlink)
    with pytest.raises(OSError, match='unlink failed'):
        desktop_service.main()

    assert (home / 'desktop-session.json').exists()
    lock = FileLock(home / desktop_service.LOCK_FILE)
    lock.acquire(timeout=0)
    lock.release()


@contextmanager
def launch_desktop(home):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = dict(os.environ, CUEPORCH_DESKTOP_PORT=str(port), CUEPORCH_PUBLIC_URL="")
    for variable in ("CUEPORCH_PEERTUBE_ORIGIN", "CUEPORCH_SIMULATOR"):
        env.pop(variable, None)
    process = subprocess.Popen(
        [sys.executable, desktop_service.__file__, "--data", str(home)],
        env=env, stdout=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        def session():
            assert process.poll() is None, "Desktop service exited during startup"
            marker = home / "desktop-session.json"
            return json.loads(marker.read_text(encoding="utf8")) if marker.exists() else None

        url = wait_for(session, "desktop workspace")["url"]
        headers = {"Authorization": "Bearer " + url.split("#", 1)[1]}
        yield base, url, headers
        requests.post(base + "/desktop/api/quit", headers=headers, timeout=5).raise_for_status()
        assert process.wait(timeout=20) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)


def test_first_run_workspace_branding_in_desktop_browser(tmp_path):
    name = "North Shore Community Television"
    assert len(name) == 32
    logo = tmp_path / "logo.png"
    pixels = random.Random(42).randbytes(900 * 900 * 3)
    Image.frombytes("RGB", (900, 900), pixels).save(logo)
    assert 2_000_000 < logo.stat().st_size < 5_000_000
    oversized = tmp_path / "large-logo.png"
    with oversized.open("wb") as stream:
        stream.truncate(5_000_001)

    with ExitStack() as cleanup, sync_playwright() as playwright, chromium(playwright) as browser:
        home = tmp_path / "primary"
        base, url, headers = cleanup.enter_context(launch_desktop(home))
        other_home = tmp_path / "second"
        other_base, other_url, _ = cleanup.enter_context(launch_desktop(other_home))
        page = browser.new_page()
        assert page.goto(url).ok
        page.get_by_label("Institution name").fill(name)
        page.get_by_label("Accent color").fill("#aa2266")
        pick_logo = page.get_by_label("Workspace logo", exact=False)
        save = page.get_by_role("button", name="Save setup")
        pick_logo.set_input_files(oversized)
        save.click()
        expect(page.get_by_role("status")).to_have_text("Use a JPEG or PNG image up to 5 MB.")
        endpoint = base + "/desktop/api/setup"
        fields = {"institution": name, "accent": "#aa2266"}
        with oversized.open("rb") as stream:
            assert requests.post(endpoint, headers=headers, data=fields, files={
                "logo": ("large.png", stream, "image/png"),
            }, timeout=10).status_code == 413
        assert requests.post(endpoint, headers=headers, data=fields | {"institution": name + "x"},
                             files={"logo": ("", b"")}, timeout=5).status_code == 400
        assert requests.post(endpoint, json=fields, timeout=5).status_code == 403
        assert requests.post(endpoint, json=fields, headers=headers | {"Origin": "https://elsewhere.test"},
                             timeout=5).status_code == 403
        assert not (home / "operator.json").exists()
        assert not (home / "institution.sqlite").exists()
        pick_logo.set_input_files(logo)
        save.click()
        expect(page.get_by_role("status")).to_have_text("Setup saved.")
        expect(page.get_by_label("Accent color")).to_be_hidden()
        page.get_by_role("link", name="Open operator console").click()
        expect(page.get_by_role("heading", name=name + " · CuePorch")).to_be_visible()
        brand = page.locator(".workspace-mark")
        assert brand.evaluate("(node) => getComputedStyle(node).getPropertyValue('--workspace-accent').trim()") == "#aa2266"
        assert brand.locator("img").evaluate("async image => { await image.decode(); return image.naturalHeight; }") == 900
        credentials = json.loads((home / "operator.json").read_text(encoding="utf8"))
        assert "first_run_branding" not in credentials
        assert requests.post(endpoint, json=fields, headers=headers, timeout=5).status_code == 409

        # The second installation has its own first-run token and brand.
        assert requests.get(other_base + "/desktop/api/status", headers=headers, timeout=5).status_code == 403
        assert page.goto(other_url).ok
        page.get_by_label("Institution name").fill("Harbor Arts")
        page.get_by_label("Accent color").fill("#777799")
        save.click()
        expect(page.get_by_role("status")).to_have_text("Setup saved.")
        page.get_by_role("link", name="Open operator console").click()
        expect(page.get_by_role("heading", name="Harbor Arts · CuePorch")).to_be_visible()
        assert brand.locator("img").count() == 0
        assert brand.evaluate("(node) => getComputedStyle(node).getPropertyValue('--workspace-accent').trim()") == "#777799"

        assert page.goto(base + "/team/settings").ok
        expect(page.get_by_label("Workspace name")).to_have_value(name)
        expect(page.get_by_label("Accent color")).to_have_value("#aa2266")
        upload = page.get_by_label("Upload workspace logo")
        save_branding = page.get_by_role("button", name="Save workspace branding")
        upload.set_input_files(oversized)
        save_branding.click()
        expect(page.locator("#teamSettingsStatus")).to_have_text("Use a JPEG or PNG image up to 5 MB.")
        replacement = tmp_path / "replacement.png"
        Image.frombytes("RGB", (810, 1000), pixels).save(replacement)
        assert 2_000_000 < replacement.stat().st_size < 5_000_000
        upload.set_input_files(replacement)
        save_branding.click()
        expect(page.locator("#teamSettingsStatus")).to_have_text("Workspace branding saved.")
        assert page.get_by_alt_text("Current workspace logo").evaluate(
            "async image => { await image.decode(); return image.naturalWidth; }") == 810

def test_workspace_creation_commits_atomically(tmp_path):
    from uuid import uuid4

    home = tmp_path / "owner"
    home.mkdir()
    app = Flask("workspace-owner")
    app.testing = True

    def save(path, values):
        if values.get("institution") == "Fail":
            raise OSError("disk full")
        path.write_text(json.dumps(values), encoding="utf8")

    desktop_workspaces.register(app, home, lambda: True, lambda: True, save, lambda secure: None)
    client = app.test_client()
    failed = uuid4()
    with pytest.raises(OSError, match="disk full"):
        client.put(f"/desktop/api/workspaces/{failed}", json={"name": "Fail"})
    assert not (home / "workspaces" / failed.hex).exists()
    assert not list((home / "workspaces").glob(".create-*"))

    blocked = uuid4()
    blocked_directory = home / "workspaces" / blocked.hex
    blocked_directory.mkdir(parents=True)
    (blocked_directory / "keep.txt").write_text("keep", encoding="utf8")
    assert client.put(f"/desktop/api/workspaces/{blocked}", json={"name": "Blocked"}).status_code == 409
    assert (blocked_directory / "keep.txt").read_text(encoding="utf8") == "keep"

    created = uuid4()
    response = client.put(f"/desktop/api/workspaces/{created}", json={"name": "Archive"})
    assert response.status_code == 201
    created_directory = home / "workspaces" / created.hex
    assert {item.name for item in created_directory.iterdir()} == {"operator.json", "workspace.json"}
    record = json.loads((created_directory / "operator.json").read_text(encoding="utf8"))
    assert record["institution"] == "Archive"
    assert all(len(record[role]) == 43 for role in ("operator", "creator", "station", "publisher"))
    assert json.loads((created_directory / "workspace.json").read_text(encoding="utf8"))["schema"] == 1
    assert not list((home / "workspaces").glob(".create-*"))
    assert client.put(f"/desktop/api/workspaces/{uuid4()}", json={"name": "archive"}).status_code == 409


def test_workspace_rename_preserves_identity_and_rejects_duplicates(tmp_path):
    from uuid import UUID, uuid4

    home = tmp_path / "owner"
    home.mkdir()
    keys = {
        "institution": "Original",
        "operator": "op",
        "creator": "cr",
        "station": "st",
        "publisher": "pub",
    }
    operator = home / "operator.json"
    operator.write_text(json.dumps(keys), encoding="utf8")
    with sqlite3.connect(home / "institution.sqlite") as con:
        con.executescript(team_branding.SCHEMA)
        con.execute(
            "INSERT INTO team_branding VALUES(1,?,?,?,?)",
            ("Original", team_branding.DEFAULT_ACCENT, None, uuid4().hex),
        )

    app = Flask("workspace-rename")
    app.testing = True

    def owner():
        return request.headers.get("X-CuePorch-Operator") == "op"

    desktop_workspaces.register(app, home, lambda: True, owner,
                                lambda path, values: None, lambda secure: None)
    client = app.test_client()
    endpoint = "/desktop/api/workspace"
    original = operator.read_bytes()

    assert client.patch(endpoint, json={"name": "Renamed"}).status_code == 403
    assert client.patch(endpoint, headers={"X-CuePorch-Operator": "wrong"},
                        json={"name": "Renamed"}).status_code == 403
    assert client.patch(endpoint, headers={"X-CuePorch-Operator": "op"},
                        json={"name": " "}).status_code == 400
    assert client.patch(endpoint, headers={"X-CuePorch-Operator": "op"},
                        json={"name": "x" * 33}).status_code == 400

    renamed = client.patch(endpoint, headers={"X-CuePorch-Operator": "op"},
                           json={"name": " Renamed "})
    assert renamed.status_code == 200
    assert renamed.json == {"name": "Renamed"}
    assert operator.read_bytes() == original
    assert json.loads(operator.read_text(encoding="utf8")) == keys
    with sqlite3.connect(home / "institution.sqlite") as con:
        assert con.execute("SELECT label FROM team_branding WHERE id=1").fetchone()[0] == "Renamed"
    assert desktop_workspaces.workspace_name(home, "Original") == "Renamed"

    child = home / "workspaces" / uuid4().hex
    child.mkdir(parents=True)
    (child / "operator.json").write_text(json.dumps({"institution": "Other"}), encoding="utf8")
    assert client.patch(endpoint, headers={"X-CuePorch-Operator": "op"},
                        json={"name": " other "}).status_code == 409

    target = tmp_path / "linked"
    target.mkdir()
    (target / "operator.json").write_text(json.dumps({"institution": "Linked"}), encoding="utf8")
    link = home / "workspaces" / uuid4().hex
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pass
    else:
        listed = client.get("/desktop/api/workspaces",
                            headers={"X-CuePorch-Operator": "op"}).get_json()["workspaces"]
        assert [row["name"] for row in listed] == ["Other"]
        assert client.post(f"/desktop/api/workspaces/{UUID(link.name)}/open",
                           headers={"X-CuePorch-Operator": "op"}).status_code == 409


def test_nested_workspace_is_listed_but_cannot_create(tmp_path):
    from uuid import uuid4

    home = tmp_path / "primary" / "workspaces" / ("a" * 32)
    nested = home / "workspaces" / ("b" * 32)
    nested.mkdir(parents=True)
    (home / "operator.json").write_text(json.dumps({"institution": "Parent"}), encoding="utf8")
    (nested / "operator.json").write_text(json.dumps({"institution": "Existing nested"}), encoding="utf8")

    app = Flask("workspace-nested")
    app.testing = True
    desktop_workspaces.register(app, home, lambda: True, lambda: True,
                                lambda path, values: None, lambda secure: None)
    client = app.test_client()

    assert desktop_workspaces.can_create(tmp_path / "primary") is True
    assert desktop_workspaces.can_create(home) is False
    listed = client.get("/desktop/api/workspaces").get_json()["workspaces"]
    assert [row["name"] for row in listed] == ["Existing nested"]
    assert client.put(f"/desktop/api/workspaces/{uuid4()}",
                      json={"name": "Grandchild"}).status_code == 409


def test_operator_opens_isolated_workspace_and_reopens_after_restart(tmp_path):
    from uuid import UUID, uuid4

    home = tmp_path / "owner"

    def clip(path, color):
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", f"color=c={color}:s=160x90:r=4:d=1", "-c:v", "libx264",
             "-threads", "1", str(path)],
            capture_output=True,
        )
        assert result.returncode == 0, result.stderr

    with sync_playwright() as playwright, chromium(playwright) as browser:
        with launch_desktop(home) as (base, url, headers):
            page = browser.new_page()
            page.goto(url)
            page.get_by_label("Institution name").fill("Primary station")
            page.get_by_role("button", name="Save setup").click()
            expect(page.get_by_role("status")).to_have_text("Setup saved.")
            expect(page.locator("#org")).to_have_text("Primary station")
            page.wait_for_function("sessionStorage.getItem('cueporchOperator')")
            owner = json.loads((home / "operator.json").read_text())["operator"]
            owner_headers = headers | {"X-CuePorch-Operator": owner}
            owner_auth = {"Authorization": "Bearer " + owner}
            api = base + "/desktop/api/workspaces"
            assert requests.get(api, timeout=5).status_code == 403
            assert requests.get(api, headers=headers, timeout=5).status_code == 403
            assert requests.get(api, headers=owner_headers | {
                "X-CuePorch-Operator": "not-the-owner",
            }, timeout=5).status_code == 403
            assert requests.get(api, headers=owner_headers | {
                "X-CuePorch-Operator": "caf\u00e9",
            }, timeout=5).status_code == 403
            assert requests.get(api, headers=owner_headers | {
                "X-CuePorch-Operator": "\u00ff",
            }, timeout=5).status_code == 403
            assert requests.get(api, headers=owner_headers | {
                "Origin": "https://elsewhere.test",
            }, timeout=5).status_code == 403
            assert requests.put(api + "/" + str(uuid4()), headers=headers,
                                json={"name": "Unauthorized"}, timeout=5).status_code == 403
            assert requests.put(api + "/" + str(uuid4()), headers=owner_headers | {
                "Origin": "https://elsewhere.test",
            }, json={"name": "Foreign"}, timeout=5).status_code == 403
            assert requests.patch(base + "/desktop/api/workspace", headers=headers,
                                  json={"name": "Renamed"}, timeout=5).status_code == 403
            assert requests.patch(base + "/desktop/api/workspace",
                                  headers=owner_headers | {"Origin": "https://elsewhere.test"},
                                  json={"name": "Renamed"}, timeout=5).status_code == 403

            invitation = requests.post(
                base + "/api/team/invitations",
                headers=owner_auth | {"X-CuePorch-Team": "1"}, timeout=10,
                json={"email": "primary-only@example.test", "role": "viewer"},
            )
            assert invitation.status_code == 201, invitation.text
            primary_operator = (home / "operator.json").read_bytes()
            page.get_by_text("Rename this workspace").click()
            page.get_by_label("Workspace name", exact=True).fill("Primary renamed")
            page.get_by_role("button", name="Rename workspace").click()
            expect(page.get_by_role("status")).to_have_text("Workspace renamed.")
            expect(page.locator("#org")).to_have_text("Primary renamed")
            assert (home / "operator.json").read_bytes() == primary_operator
            page.get_by_label("Workspace name", exact=True).fill("Primary station")
            page.get_by_role("button", name="Rename workspace").click()
            expect(page.get_by_role("status")).to_have_text("Workspace renamed.")
            expect(page.locator("#org")).to_have_text("Primary station")
            assert [row["email"] for row in requests.get(
                base + "/api/team/members", headers=owner_auth, timeout=10,
            ).json()["invitations"]] == ["primary-only@example.test"]

            primary_clip = tmp_path / "primary.mp4"
            clip(primary_clip, "black")
            with primary_clip.open("rb") as stream:
                primary_upload = requests.post(
                    base + "/api/library/uploads", headers=owner_auth, timeout=30,
                    data={"upload_id": uuid4().hex},
                    files={"file": ("Primary program.mp4", stream, "video/mp4")},
                )
            assert primary_upload.status_code == 201, primary_upload.text
            primary_work = primary_upload.json()["id"]

            page.get_by_text("More workspaces on this computer").click()
            page.get_by_label("New workspace name").fill("Arts collective")
            page.get_by_role("button", name="Create workspace").click()
            open_button = page.get_by_role("button", name="Open Arts collective")
            expect(open_button).to_be_visible()
            entries = requests.get(api, headers=owner_headers, timeout=5).json()["workspaces"]
            assert len(entries) == 1
            workspace = entries[0]["id"]
            directory = home / "workspaces" / UUID(workspace).hex
            name = {"name": "Arts collective"}
            assert requests.put(api + "/" + workspace, headers=owner_headers,
                                json=name, timeout=5).status_code == 200
            assert requests.put(api + "/" + str(uuid4()), headers=owner_headers,
                                json=name, timeout=5).status_code == 409
            assert requests.post(api + "/" + workspace + "/open", headers=owner_headers | {
                "X-CuePorch-Operator": "not-the-owner",
            }, timeout=5).status_code == 403
            open_button.click()
            page.wait_for_url(lambda u: not u.startswith(base + "/"), timeout=60000)
            child_url = json.loads((directory / "desktop-session.json").read_text())["url"]
            child_parts = urlsplit(child_url)
            child_base = f"{child_parts.scheme}://{child_parts.netloc}"
            child_status = child_base + "/desktop/api/status"
            child_auth = {"Authorization": "Bearer " + child_parts.fragment}
            assert requests.get(child_status, headers=headers, timeout=5).status_code == 403
            assert requests.get(base + "/desktop/api/status", headers=child_auth, timeout=5).status_code == 403
            expect(page.locator("#newWorkspace")).to_be_hidden()
            child_operator = (directory / "operator.json").read_bytes()
            page.get_by_text("Rename this workspace").click()
            page.get_by_label("Workspace name", exact=True).fill("Arts renamed")
            page.get_by_role("button", name="Rename workspace").click()
            expect(page.get_by_role("status")).to_have_text("Workspace renamed.")
            expect(page.locator("#org")).to_have_text("Arts renamed")
            assert (directory / "operator.json").read_bytes() == child_operator
            page.get_by_role("link", name="Open operator console").click()
            expect(page.get_by_role("heading", name="Arts renamed · CuePorch")).to_be_visible()

            keys = json.loads((directory / "operator.json").read_text())
            primary = json.loads((home / "operator.json").read_text())
            assert all(keys[role] != primary[role] for role in ("operator", "creator", "station", "publisher"))
            child_owner = keys["operator"]
            child_auth = {"Authorization": "Bearer " + child_owner}
            child_desktop = {"Authorization": "Bearer " + child_parts.fragment,
                             "X-CuePorch-Operator": child_owner}
            assert requests.get(child_base + "/desktop/api/workspaces",
                                headers=child_desktop, timeout=5).json()["workspaces"] == []
            assert requests.put(child_base + "/desktop/api/workspaces/" + str(uuid4()),
                                headers=child_desktop, json={"name": "Nested"},
                                timeout=5).status_code == 409
            assert requests.get(child_base + "/api/library", headers=child_auth, timeout=10).json() == []
            child_roster = requests.get(child_base + "/api/team/members", headers=child_auth, timeout=10).json()
            assert child_roster["members"] == [] and child_roster["invitations"] == []
            assert requests.get(base + "/api/library", headers=child_auth, timeout=10).status_code == 403

            child_clip = tmp_path / "arts.mp4"
            clip(child_clip, "white")
            with child_clip.open("rb") as stream:
                child_upload = requests.post(
                    child_base + "/api/library/uploads", headers=child_auth, timeout=30,
                    data={"upload_id": uuid4().hex},
                    files={"file": ("Arts program.mp4", stream, "video/mp4")},
                )
            assert child_upload.status_code == 201, child_upload.text
            child_work = child_upload.json()["id"]
            child_library = requests.get(child_base + "/api/library", headers=child_auth, timeout=10).json()
            assert [work["id"] for work in child_library] == [child_work]
            primary_library = requests.get(base + "/api/library", headers=owner_auth, timeout=10).json()
            assert [work["id"] for work in primary_library] == [primary_work]
            primary_roster = requests.get(base + "/api/team/members", headers=owner_auth, timeout=10).json()
            assert [row["email"] for row in primary_roster["invitations"]] == ["primary-only@example.test"]

        assert not (directory / "desktop-session.json").exists()
        with launch_desktop(home) as (base, url, headers):
            page.goto(url)
            expect(page.locator("#org")).to_have_text("Primary station")
            page.wait_for_function("sessionStorage.getItem('cueporchOperator')")
            page.get_by_text("More workspaces on this computer").click()
            page.get_by_role("button", name="Open Arts renamed").click()
            page.wait_for_url(lambda u: not u.startswith(base + "/"), timeout=60000)
            page.get_by_role("link", name="Open operator console").click()
            expect(page.get_by_role("heading", name="Arts renamed · CuePorch")).to_be_visible()
            assert keys == json.loads((directory / "operator.json").read_text())
            reopened = urlsplit(json.loads((directory / "desktop-session.json").read_text())["url"])
            reopened_base = f"{reopened.scheme}://{reopened.netloc}"
            persisted = requests.get(reopened_base + "/api/library",
                                     headers={"Authorization": "Bearer " + child_owner}, timeout=10).json()
            assert [work["id"] for work in persisted] == [child_work]
