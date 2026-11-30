import json
import secrets
from contextlib import ExitStack

from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright, expect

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

            page.goto(f'{base_url}/operator')
            page.get_by_label('Operator credential').fill(operator)
            page.get_by_role('button', name='Open workspace overview').click()

            home = page.locator('#homeNoRecent')
            expect(home).to_be_visible()
            expect(home).to_contain_text('Upload or import to add your first work.')

            video = home.locator('video')
            expect(video).to_be_visible()
            expect(video).to_have_attribute('controls', '')
            expect(video).to_have_attribute('preload', 'none')
            assert video.evaluate('v => v.autoplay') is False

            video.evaluate('v => { v.muted = true; return v.play(); }')
            page.wait_for_function(
                '''() => {
                    const v = document.querySelector('#homeNoRecent video');
                    return !!v
                        && v.readyState >= 2
                        && v.error === null
                        && !v.paused
                        && v.videoWidth === 320
                        && v.videoHeight === 180
                        && v.duration > 2.8
                        && v.duration < 3.2
                        && v.currentTime > 0.05;
                }'''
            )

            first_time = video.evaluate('v => v.currentTime')
            page.wait_for_function(
                '''(previous) => {
                    const v = document.querySelector('#homeNoRecent video');
                    return !!v && v.currentTime > previous + 0.05;
                }''',
                arg=first_time,
            )
            assert video.evaluate('v => v.error') is None
            video.evaluate('v => v.pause()')

            assert_library_empty()
