"""Open a 25,002-record offline catalog and exercise the installed Library and reports."""

import json
import time

import requests
from playwright.sync_api import expect

from cueporch import work_id


def prepare_scale_catalog(home):
    path = home / 'collection' / 'manifest.json'
    manifest = json.loads(path.read_text(encoding='utf8'))
    ids = []
    for index in range(25_002):
        source = str(950000000 + index)
        uid = work_id(manifest['institution'], 'vimeo', source)
        ids.append(uid)
        manifest['works'].append(dict(id=uid, provider='vimeo', source_id=source, title=f'Scale reel {index:05d}',
                                      source_url='', source_privacy='private', disposition='owner file needed',
                                      duration_seconds=index + 1, files=[]))
    path.write_text(json.dumps(manifest), encoding='utf8')
    return ids


def check_catalog_scale(page, base, auth, ids):
    timings = []
    for number in (1, 126, 251):
        start = time.monotonic()
        response = requests.get(base + '/api/library/page', headers=auth, timeout=60,
                                params=dict(q='Scale reel', scope='workspace', page=number))
        response.raise_for_status()
        result = response.json()
        size = result['page_size']
        offset = (number - 1) * size
        assert result['total'] == len(ids) and result['page'] == number
        assert [row['id'] for row in result['items']] == ids[offset:offset + size]
        timings.append(round(time.monotonic() - start, 3))
    page.goto(base + '/operator/library?q=Scale+reel+25001')
    expect(page.locator('#items .work-title')).to_have_text(['Scale reel 25001'], timeout=30000)
    assert requests.get(base + '/watch/work/' + ids[-1], timeout=10).status_code == 404
    endpoint = base + '/api/analytics/video-report'
    report = requests.post(endpoint, headers=auth, json={'videos': ids[:10000]}, timeout=120)
    report.raise_for_status()
    assert report.json()['filters']['videos'] == ids[:10000] and report.json()['totals']['views'] == 0
    assert requests.post(endpoint, headers=auth, json={'videos': ids[:10001]}, timeout=30).status_code == 422
    return dict(offline_catalog_records=len(ids), selected_in_report=10000, refused_report_size=10001,
                observed_pages=[1, 126, 251], page_request_seconds=timings, private_watch_denied=True)
