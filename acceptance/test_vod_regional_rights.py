import json
import re
import secrets
import sqlite3
import uuid
from contextlib import ExitStack
from urllib.parse import urlparse

import installed_editing
from institution import create_app


def test_regional_policy_allows_denies_and_corrupt_denies(tmp_path, monkeypatch):
    root = tmp_path / 'collection'
    (root / 'objects').mkdir(parents=True)
    (root / 'manifest.json').write_text(
        json.dumps({'institution': 'station', 'schema': 1, 'works': []}),
        encoding='utf-8',
    )
    db = tmp_path / 'workspace.sqlite'
    operator = secrets.token_urlsafe(32)
    monkeypatch.setattr('institution.library_worker.start', lambda *a, **k: None)
    monkeypatch.setenv('CUEPORCH_ANALYTICS_PROXIES', '127.0.0.2')
    app = create_app(root, db, operator, 'station')
    master = tmp_path / 'fixture.mp4'
    installed_editing.fixture(master)
    auth = {'Authorization': 'Bearer ' + operator}
    privacy = {
        'visibility': 'public',
        'embed': 'anywhere',
        'domains': [],
        'download': False,
    }

    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith('stop_'):
                stack.callback(callback)
        client = app.test_client()
        with master.open('rb') as stream:
            upload = client.post(
                '/api/library/uploads',
                headers=auth,
                data={
                    'file': (stream, 'Regional.mp4', 'video/mp4'),
                    'upload_id': uuid.uuid4().hex,
                    'privacy': json.dumps(privacy),
                },
                content_type='multipart/form-data',
            )
        assert upload.status_code in (200, 201, 202), upload.data
        uid = upload.get_json()['id']

        put = client.put(
            f'/api/library/work/{uid}/privacy',
            headers=auth,
            data=json.dumps(privacy),
            content_type='application/json',
        )
        assert put.status_code == 200, put.data
        info = put.get_json(silent=True) or {}
        assert isinstance(info.get('watch'), str) and info['watch'], info
        watch_path = info['watch']
        if watch_path.startswith('http'):
            watch_path = urlparse(watch_path).path

        with sqlite3.connect(db) as con:
            con.execute(
                'INSERT OR REPLACE INTO library_regional_availability(work, policy) '
                'VALUES (?, ?)',
                (uid, json.dumps({'mode': 'allow', 'areas': ['US-CO']})),
            )
            con.commit()

        allowed = client.get(
            watch_path,
            environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
            headers={'X-CuePorch-Region': 'US-CO'},
        )
        assert allowed.status_code == 200, allowed.data

        media_match = re.search(
            rb'''<video[^>]+src=["'](/shared-video/[^"']+)["']''',
            allowed.data,
        )
        assert media_match, f'no /shared-video source in watch page: {allowed.data[:512]!r}'
        media_url = media_match.group(1).decode()

        allowed_media = client.get(
            media_url,
            environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
            headers={
                'X-CuePorch-Region': 'US-CO',
                'Range': 'bytes=0-255',
            },
        )
        assert allowed_media.status_code == 206, allowed_media.data
        assert allowed_media.data, 'expected allowed byte range body'

        denied = client.get(
            watch_path,
            environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
            headers={'X-CuePorch-Region': 'CA-ON'},
        )
        assert denied.status_code in (403, 404), denied.data

        media_denials = [
            client.get(
                media_url,
                environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
                headers={'Range': 'bytes=0-255'},
            ),
            client.get(
                media_url,
                environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
                headers={
                    'X-CuePorch-Region': 'CA-ON',
                    'Range': 'bytes=0-255',
                },
            ),
            client.get(
                media_url,
                environ_overrides={'REMOTE_ADDR': '198.51.100.10'},
                headers={
                    'X-CuePorch-Region': 'US-CO',
                    'Range': 'bytes=0-255',
                },
            ),
        ]
        for media_denied in media_denials:
            assert media_denied.status_code in (403, 404), media_denied.data

        with sqlite3.connect(db) as con:
            con.execute(
                'INSERT OR REPLACE INTO library_regional_availability(work, policy) '
                'VALUES (?, ?)',
                (uid, ''),
            )
            con.commit()

        corrupt = client.get(
            watch_path,
            environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
            headers={'X-CuePorch-Region': 'US-CO'},
        )
        assert corrupt.status_code in (403, 404), corrupt.data
