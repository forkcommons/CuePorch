import json
import secrets
import time
import uuid
from contextlib import ExitStack
from urllib.parse import urljoin

import installed_editing
from institution import create_app


def test_direct_file_links_regional_policy(tmp_path, monkeypatch):
    """Region policy regression on direct MP4/HLS/DASH file links.

    Uses the real CuePorch app with a real temp collection and SQLite db,
    creates a public synthetic video via multipart, prepares direct file
    links (GET state, POST version, poll ready), then flips the work's
    region policy to a US-CO allow-list via
    ``PUT /api/library/work/<uid>/regions`` and re-uses the *same* links:

    * A viewer from the trusted proxy reporting US-CO can pull every URL,
      including a byte range and child HLS/DASH segments.
    * A Canadian viewer (same trusted proxy) is denied with 403/404 and
      no ``video/*`` content, including on byte-ranged requests.
    * A US-CO claim from an untrusted peer (127.0.0.1) is ignored because
      only ``CUEPORCH_ANALYTICS_PROXIES='127.0.0.2'`` is trusted; the
      request is denied even though it spoofs the country header.
    """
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
        'download': True,
    }
    # Header the trusted proxy uses to declare the real client area.
    country_header = 'HTTP_X_CUEPORCH_REGION'
    trusted_proxy = '127.0.0.2'
    untrusted_peer = '127.0.0.1'

    def is_video(headers):
        return 'video/' in headers.get('Content-Type', '')

    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith('stop_'):
                stack.callback(callback)
        client = app.test_client()

        # 1. Public upload via real multipart.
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

        # 2. Confirm privacy so the work is publicly embeddable.
        put = client.put(
            f'/api/library/work/{uid}/privacy',
            headers=auth,
            data=json.dumps(privacy),
            content_type='application/json',
        )
        assert put.status_code == 200, put.data

        # 3. GET state, POST version, poll until ready.
        state = client.get(
            f'/api/library/work/{uid}/file-links', headers=auth
        ).get_json()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and state.get('state') != 'available':
            time.sleep(0.5)
            state = client.get(
                f'/api/library/work/{uid}/file-links', headers=auth
            ).get_json()
        assert state.get('state') == 'available', state

        post = client.post(
            f'/api/library/work/{uid}/file-links',
            headers=auth,
            data=json.dumps({'version': state['version']}),
            content_type='application/json',
        )
        assert post.status_code in (200, 202), post.data

        ready = None
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            current = client.get(
                f'/api/library/work/{uid}/file-links', headers=auth
            ).get_json()
            if current.get('state') == 'ready':
                ready = current
                break
            assert current.get('state') != 'failed', current
            time.sleep(0.5)
        assert ready is not None, current

        hls_url = ready['hls']
        dash_url = ready['dash']
        files = ready['files']
        assert files and hls_url and dash_url
        mp4_url = files[0]['play']

        # 4. Allow-list US-CO for this work. Same URLs must keep working
        #    and be re-checked against the live policy.
        regions = {'mode': 'allow', 'areas': ['US-CO']}
        put_regions = client.put(
            f'/api/library/work/{uid}/regions',
            headers=auth,
            data=json.dumps(regions),
            content_type='application/json',
        )
        assert put_regions.status_code == 200, put_regions.data
        current = (put_regions.get_json() or {}).get('current') or {}
        assert current.get('mode') == 'allow'
        areas = current.get('areas')
        if isinstance(areas, str):
            areas = json.loads(areas)
        assert areas == ['US-CO'], current

        # ---- Authorized viewer: US-CO via trusted proxy ----
        us = {'REMOTE_ADDR': trusted_proxy, country_header: 'US-CO'}

        # HLS root manifest returns bytes; walk to a leaf segment.
        hls_resp = client.get(hls_url, environ_overrides=us)
        assert hls_resp.status_code == 200, (hls_url, hls_resp.status_code)
        hls_body = hls_resp.get_data()
        assert hls_body and b'#EXTM3U' in hls_body, hls_body[:80]

        def leaf_hls_segment(url, text):
            refs = [
                line.strip()
                for line in text.splitlines()
                if line.strip() and not line.startswith('#')
            ]
            assert refs, text[:200]
            resolved = urljoin(url, refs[0])
            if refs[0].endswith('.m3u8'):
                sub = client.get(resolved, environ_overrides=us)
                assert sub.status_code == 200, (resolved, sub.status_code)
                return leaf_hls_segment(resolved, sub.get_data().decode())
            return resolved

        hls_segment_url = leaf_hls_segment(hls_url, hls_body.decode())
        seg_resp = client.get(hls_segment_url, environ_overrides=us)
        assert seg_resp.status_code in (200, 206), (
            hls_segment_url,
            seg_resp.status_code,
        )
        assert seg_resp.get_data()

        # DASH root manifest returns bytes; use the known validated child
        # segment paths emitted by installed_file_links.py.
        dash_resp = client.get(dash_url, environ_overrides=us)
        assert dash_resp.status_code == 200, (dash_url, dash_resp.status_code)
        dash_body = dash_resp.get_data()
        assert dash_body and b'<MPD' in dash_body, dash_body[:120]

        dash_init_url = urljoin(dash_url, 'init-stream0.m4s')
        dash_segment_url = urljoin(dash_url, 'chunk-stream0-00001.m4s')
        for known_url in (dash_init_url, dash_segment_url):
            known = client.get(known_url, environ_overrides=us)
            assert known.status_code in (200, 206), (
                known_url,
                known.status_code,
            )
            assert known.get_data()

        # Progressive MP4: full bytes, then two byte ranges.
        full = client.get(mp4_url, environ_overrides=us)
        assert full.status_code == 200
        assert full.get_data()
        r1 = client.get(
            mp4_url, environ_overrides={**us, 'HTTP_RANGE': 'bytes=0-63'}
        )
        assert r1.status_code == 206
        assert len(r1.get_data()) == 64
        r2 = client.get(
            mp4_url, environ_overrides={**us, 'HTTP_RANGE': 'bytes=500-599'}
        )
        assert r2.status_code == 206
        assert len(r2.get_data()) == 100

        # ---- Denied viewer: Canada via the same trusted proxy ----
        ca = {'REMOTE_ADDR': trusted_proxy, country_header: 'CA'}
        denied = [
            u
            for u in (
                hls_url,
                dash_url,
                mp4_url,
                hls_segment_url,
                dash_init_url,
                dash_segment_url,
            )
            if u
        ]
        for url in denied:
            plain = client.get(url, environ_overrides=ca)
            assert plain.status_code in (403, 404), (
                url,
                plain.status_code,
                plain.data[:64],
            )
            assert not is_video(plain.headers), (url, plain.headers)
            ranged = client.get(
                url, environ_overrides={**ca, 'HTTP_RANGE': 'bytes=0-63'}
            )
            assert ranged.status_code in (403, 404), (
                url,
                ranged.status_code,
            )
            assert not is_video(ranged.headers), (url, ranged.headers)

        # ---- Spoofed viewer: untrusted peer claiming US-CO ----
        # 127.0.0.1 is not in CUEPORCH_ANALYTICS_PROXIES, so the country
        # header it sends must be ignored and the request denied.
        spoof = {'REMOTE_ADDR': untrusted_peer, country_header: 'US-CO'}
        for url in denied:
            resp = client.get(url, environ_overrides=spoof)
            assert resp.status_code in (403, 404), (
                url,
                resp.status_code,
                resp.data[:64],
            )
            assert not is_video(resp.headers), (url, resp.headers)

        # ---- Re-use the same URLs from an authorized viewer: still fine ----
        again = client.get(
            mp4_url, environ_overrides={**us, 'HTTP_RANGE': 'bytes=100-199'}
        )
        assert again.status_code == 206
        assert len(again.get_data()) == 100
        assert client.get(hls_url, environ_overrides=us).status_code == 200
        assert (
            client.get(hls_segment_url, environ_overrides=us).status_code
            in (200, 206)
        )
