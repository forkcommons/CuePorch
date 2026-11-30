import secrets
from contextlib import ExitStack

import institution
import installed_editing
import json
from browser import chromium
from institution import create_app
from playwright.sync_api import sync_playwright
from test_drive_import import QuietHandler, service_worker
from werkzeug.serving import make_server


def _install_operator(page, operator):
    page.add_init_script(
        'try { sessionStorage.setItem(%s, %s); } catch (e) {}'
        % (json.dumps('cueporchOperator'), json.dumps(operator))
    )


def test_email_gifs(tmp_path, monkeypatch):
    root = tmp_path / 'collection'
    (root / 'objects').mkdir(parents=True)
    (root / 'manifest.json').write_text(
        json.dumps({'institution': 'station', 'schema': 1, 'works': []}),
        encoding='utf-8',
    )
    db = tmp_path / 'workspace.sqlite'
    operator = secrets.token_urlsafe(32)
    monkeypatch.setattr(institution.library_worker, 'start', lambda *a, **k: None)
    app = create_app(root, db, operator, 'station')
    master = tmp_path / 'fixture.mp4'
    installed_editing.fixture(master)
    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith('stop_'):
                stack.callback(callback)
        server = make_server(
            '127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler
        )
        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            base = f'http://127.0.0.1:{server.server_port}'
            auth = {'Authorization': 'Bearer ' + operator}
            page = browser.new_page()
            _install_operator(page, operator)
            installed_editing.check_editing(
                page, browser, base, auth, root, master
            )
