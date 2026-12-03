import json
import secrets
from contextlib import ExitStack

from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright
from installed_discovery import check_empty_operator_home

import institution
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from browser import chromium


def test_first_use_sample_video(tmp_path, monkeypatch):
    root = tmp_path / 'collection'
    objects = root / 'objects'
    objects.mkdir(parents=True)
    manifest = root / 'manifest.json'
    manifest.write_text(
        json.dumps({'institution': 'station', 'schema': 1, 'works': []}),
        encoding='utf-8',
    )
    db = tmp_path / 'workspace.sqlite'
    operator = secrets.token_urlsafe(32)

    monkeypatch.setattr(institution.library_worker, 'start', lambda *args, **kwargs: None)
    app = create_app(root, db, operator, 'station')

    def assert_library_empty():
        assert json.loads(manifest.read_text(encoding='utf-8')) == {'institution': 'station', 'schema': 1, 'works': []}
        assert list(objects.iterdir()) == []

    assert_library_empty()

    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith('stop_'):
                stack.callback(callback)

        server = make_server(
            '127.0.0.1',
            0,
            app,
            threaded=True,
            request_handler=QuietHandler,
        )

        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            base_url = f'http://127.0.0.1:{server.server_port}'
            page = browser.new_page()

            check_empty_operator_home(page, base_url, operator)
            assert_library_empty()
