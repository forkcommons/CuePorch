import json
import os
import random
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest
import requests
from filelock import FileLock
from flask import Flask
from PIL import Image
from playwright.sync_api import expect, sync_playwright

import desktop_service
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

def test_operator_opens_isolated_workspace_and_reopens_after_restart(tmp_path):
    from uuid import UUID, uuid4
    home = tmp_path / "owner"
    with sync_playwright() as playwright, chromium(playwright) as browser:
        with launch_desktop(home) as (base, url, headers):
            page = browser.new_page()
            page.goto(url)
            page.get_by_label("Institution name").fill("Primary station")
            page.get_by_role("button", name="Save setup").click()
            page.get_by_text("More workspaces on this computer").click()
            page.get_by_label("New workspace name").fill("Arts collective")
            page.get_by_role("button", name="Create workspace").click()
            open_button = page.get_by_role("button", name="Open Arts collective")
            expect(open_button).to_be_visible()
            api = base + "/desktop/api/workspaces"
            assert requests.get(api, timeout=5).status_code == 403
            entries = requests.get(api, headers=headers, timeout=5).json()["workspaces"]
            assert len(entries) == 1
            workspace = entries[0]["id"]
            directory = home / "workspaces" / UUID(workspace).hex
            name = {"name": "Arts collective"}
            assert requests.put(api + "/" + workspace, headers=headers, json=name, timeout=5).status_code == 200
            assert requests.put(api + "/" + str(uuid4()), headers=headers, json=name, timeout=5).status_code == 409
            open_button.click()
            page.wait_for_url(lambda u: not u.startswith(base + "/"), timeout=60000)
            child_url = json.loads((directory / "desktop-session.json").read_text())["url"]
            child_status = child_url.split("#")[0] + "/api/status"
            child_auth = {"Authorization": "Bearer " + child_url.split("#")[1]}
            assert requests.get(child_status, headers=headers, timeout=5).status_code == 403
            assert requests.get(base + "/desktop/api/status", headers=child_auth, timeout=5).status_code == 403
            page.get_by_role("link", name="Open operator console").click()
            expect(page.get_by_role("heading", name="Arts collective · CuePorch")).to_be_visible()
            keys = json.loads((directory / "operator.json").read_text())
            primary = json.loads((home / "operator.json").read_text())
            assert all(keys[role] != primary[role] for role in ("operator", "creator", "station", "publisher"))
        assert not (directory / "desktop-session.json").exists()
        with launch_desktop(home) as (base, url, headers):
            page.goto(url)
            page.get_by_text("More workspaces on this computer").click()
            page.get_by_role("button", name="Open Arts collective").click()
            page.wait_for_url(lambda u: not u.startswith(base + "/"), timeout=60000)
            page.get_by_role("link", name="Open operator console").click()
            expect(page.get_by_role("heading", name="Arts collective · CuePorch")).to_be_visible()
            assert keys == json.loads((directory / "operator.json").read_text())
