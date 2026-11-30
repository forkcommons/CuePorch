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

        regions = {'mode': 'allow', 'areas': ['US-CO']}
        guest_regions = client.put(
            f'/api/library/work/{uid}/regions',
            data=json.dumps(regions),
            content_type='application/json',
        )
        assert guest_regions.status_code in (401, 403), guest_regions.data

        regional = client.put(
            f'/api/library/work/{uid}/regions',
            headers=auth,
            data=json.dumps(regions),
            content_type='application/json',
        )
        assert regional.status_code == 200, regional.data
        regional_info = regional.get_json(silent=True) or {}
        current_policy = regional_info.get('current') or {}
        assert current_policy.get('mode') == regions['mode'], regional_info
        assert set(current_policy.get('areas') or []) == set(regions['areas']), regional_info
        assert not regional_info.get('pending'), regional_info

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

        review_on = client.put(
            '/api/policy/publication',
            headers=auth,
            data=json.dumps({'required': True}),
            content_type='application/json',
        )
        assert review_on.status_code == 200, review_on.data

        new_region = 'US-MA'
        pending_regions = {'mode': 'allow', 'areas': ['US-CO', new_region]}
        pending_resp = client.put(
            f'/api/library/work/{uid}/regions',
            headers=auth,
            data=json.dumps(pending_regions),
            content_type='application/json',
        )
        assert pending_resp.status_code == 200, pending_resp.data
        pending_info = pending_resp.get_json(silent=True) or {}
        current_policy = pending_info.get('current') or {}
        assert current_policy.get('mode') == regions['mode'], pending_info
        assert set(current_policy.get('areas') or []) == set(regions['areas']), pending_info
        pending_policy = pending_info.get('pending') or {}
        assert pending_policy.get('mode') == pending_regions['mode'], pending_info
        assert set(pending_policy.get('areas') or []) == set(pending_regions['areas']), pending_info

        prior_allowed = client.get(
            watch_path,
            environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
            headers={'X-CuePorch-Region': 'US-CO'},
        )
        assert prior_allowed.status_code == 200, prior_allowed.data

        pending_denied = client.get(
            watch_path,
            environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
            headers={'X-CuePorch-Region': new_region},
        )
        assert pending_denied.status_code in (403, 404), pending_denied.data

        actions_resp = client.get('/api/actions', headers=auth)
        assert actions_resp.status_code == 200, actions_resp.data
        approve_id = None
        for action in actions_resp.get_json(silent=True) or []:
            raw = action.get('payload')
            if not raw:
                continue
            try:
                payload = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict) or payload.get('work') != uid:
                continue
            proposed = (
                payload.get('regions')
                or payload.get('policy')
                or payload.get('regional')
                or payload.get('regional_availability')
                or payload.get('availability')
            )
            if not isinstance(proposed, dict):
                continue
            if proposed.get('mode') == pending_regions['mode'] and new_region in (proposed.get('areas') or []):
                approve_id = action.get('id')
                break
        if not approve_id:
            try:
                with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as con:
                    row = con.execute(
                        'SELECT action FROM library_regional_availability_change WHERE work = ? '
                        'ORDER BY rowid DESC LIMIT 1',
                        (uid,),
                    ).fetchone()
                if row:
                    approve_id = row[0]
            except sqlite3.Error:
                pass
        assert approve_id, actions_resp.get_json(silent=True)

        approve = client.post(
            f'/api/actions/{approve_id}/decision',
            headers=auth,
            data=json.dumps({'decision': 'approve'}),
            content_type='application/json',
        )
        assert approve.status_code == 204, approve.data

        approved_allowed = client.get(
            watch_path,
            environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
            headers={'X-CuePorch-Region': new_region},
        )
        assert approved_allowed.status_code == 200, approved_allowed.data

        review_off = client.put(
            '/api/policy/publication',
            headers=auth,
            data=json.dumps({'required': False}),
            content_type='application/json',
        )
        assert review_off.status_code == 200, review_off.data

        cleared = client.put(
            f'/api/library/work/{uid}/regions',
            headers=auth,
            data=json.dumps({'mode': 'anywhere'}),
            content_type='application/json',
        )
        assert cleared.status_code == 200, cleared.data

        default_allowed = client.get(
            watch_path,
            environ_overrides={'REMOTE_ADDR': '127.0.0.2'},
            headers={'X-CuePorch-Region': 'CA-ON'},
        )
        assert default_allowed.status_code == 200, default_allowed.data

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
