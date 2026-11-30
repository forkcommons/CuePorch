import json
import sys
import time
from pathlib import Path

import pytest
from filelock import FileLock
from flask import Flask

import desktop_service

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
