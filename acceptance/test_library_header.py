import json
import sqlite3
import secrets
import time
from contextlib import ExitStack

import pytest
import requests
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright, expect

import institution
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from browser import chromium


@pytest.fixture
def library_server(tmp_path, monkeypatch):
    root = tmp_path / 'collection'
    objects = root / 'objects'
    objects.mkdir(parents=True)
    (root / 'manifest.json').write_text(
        json.dumps({'institution': 'station', 'schema': 1, 'works': []}),
        encoding='utf-8',
    )
    db = tmp_path / 'workspace.sqlite'
    operator = secrets.token_urlsafe(32)
    monkeypatch.setattr(institution.library_worker, 'start', lambda *args, **kwargs: None)
    app = create_app(root, db, operator, 'station')
    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith('stop_'):
                stack.callback(callback)
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        with service_worker(server):
            yield {'base_url': f'http://127.0.0.1:{server.server_port}', 'db': db, 'operator': operator}


def seed_members(db):
    now = time.time()
    with sqlite3.connect(str(db)) as con:
        con.executemany(
            'INSERT INTO team_member(id,email,name,role,password_hash,joined,removed) VALUES(?,?,?,?,?,?,?)',
            [
                ('m1', 'alice@example.test', 'Alice A', 'viewer', 'x', now, None),
                ('m2', 'bob@example.test', 'Bob B', 'viewer', 'x', now, None),
                ('m3', 'dave@example.test', 'Dave D', 'viewer', 'x', now, None),
                ('m4', 'eve@example.test', 'Eve E', 'viewer', 'x', now, None),
                ('m5', 'blank@example.test', '', 'viewer', 'x', now, None),
                ('m6', 'carol@example.test', 'carol@example.test', 'viewer', 'x', now, None),
                ('m7', 'removed@example.test', 'Removed R', 'viewer', 'x', now, now),
            ],
        )
        con.execute(
            'INSERT INTO team_invitation(id,email,role,token_hash,expires) VALUES(?,?,?,?,?)',
            ('inv1', 'invited@example.test', 'viewer', secrets.token_hex(16), now + 3600),
        )


def test_library_header(library_server):
    base_url = library_server['base_url']
    operator = library_server['operator']
    seed_members(library_server['db'])
    auth = {'Authorization': 'Bearer ' + operator}
    expected = ['Alice A', 'Bob B', 'Dave D', 'Eve E', 'Member']

    response = requests.get(base_url + '/api/library/header', headers=auth)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {'members', 'total'}
    assert body['members'] == expected
    assert body['total'] == 6
    assert '@' not in response.text
    assert 'Removed R' not in response.text
    assert 'removed@example.test' not in response.text

    anonymous = requests.get(base_url + '/api/library/header')
    assert anonymous.status_code in (401, 403)
    assert 'Alice A' not in anonymous.text
    assert '@' not in anonymous.text

    with sync_playwright() as pw, chromium(pw) as browser:
        page = browser.new_page()
        page.goto(base_url + '/operator/library')
        page.fill('#key', operator)
        page.click('#load')
        expect(page.locator('#library')).to_be_visible()
        expect(page.locator('#libraryHeaderMembers')).to_have_attribute('role', 'list')

        wrappers = page.locator('#libraryHeaderMembers .library-avatar-wrapper')
        expect(wrappers).to_have_count(6)
        labels = [wrappers.nth(i).get_attribute('aria-label') for i in range(6)]
        assert labels[:5] == expected
        assert labels[5] == '1 more member'
        initials = [wrappers.nth(i).locator('.library-avatar').inner_text() for i in range(5)]
        assert initials == ['AA', 'BB', 'DD', 'EE', 'ME']
        expect(wrappers.nth(5).locator('.library-avatar-more')).to_have_text('+1')

        expect(page.locator('.library-workspace-header .library-header-nav a', has_text='Analytics')).to_have_attribute('href', '/operator/analytics')
        expect(page.locator('.library-workspace-header #uploadLibrary')).to_be_enabled()
        expect(page.locator('.library-workspace-header #newFolder')).to_be_visible()

        page.click('#newFolder')
        expect(page.locator('#folderEditor')).to_be_visible()
        page.fill('#folderName', 'Outer')
        page.click('#saveFolder')
        expect(page.locator('#folderEditor')).to_be_hidden()
        expect(page.locator('#folderTree')).to_contain_text('Outer')

        page.click('#newFolder')
        expect(page.locator('#folderEditor')).to_be_visible()
        expect(page.locator('#folderParent option', has_text='Outer')).to_have_count(1)
        outer_value = page.locator('#folderParent option', has_text='Outer').first.get_attribute('value')
        page.fill('#folderName', 'Inner')
        page.select_option('#folderParent', outer_value)
        page.click('#saveFolder')
        expect(page.locator('#folderEditor')).to_be_hidden()
        expect(page.locator('#folderTree')).to_contain_text('Inner')

        anon_page = browser.new_page()
        anon_page.goto(base_url + '/operator/library')
        anon_text = anon_page.locator('#libraryHeaderMembers').inner_text()
        assert 'Alice A' not in anon_text
        assert '@' not in anon_text
        anon_page.close()
