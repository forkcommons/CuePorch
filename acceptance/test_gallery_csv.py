import csv
import io
import json
import re
import secrets
import sqlite3
import subprocess
import uuid
from contextlib import ExitStack, closing

import requests
from PIL import Image
from playwright.sync_api import sync_playwright, expect
from werkzeug.serving import make_server

import institution
import library_registration
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from browser import chromium


CSV_HEADER = ["email", "first_name", "last_name"]


def _build_csv(rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_HEADER)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


def _emails_from_csv(text):
    reader = csv.reader(io.StringIO(text))
    header = next(reader)
    email_index = None
    for index, cell in enumerate(header):
        if cell.strip().lower() == "email":
            email_index = index
            break
    if email_index is None:
        raise AssertionError(f"export has no Email column: {header!r}")
    return [row[email_index] for row in reader if len(row) > email_index]


def _install_operator(page, operator):
    # sessionStorage is (re)installed before every navigation so each operator
    # page loads with the token already present.
    page.add_init_script(
        "try { sessionStorage.setItem('cueporchOperator', %s); } catch (e) {}"
        % json.dumps(operator)
    )


def _open_settings(page):
    page.locator("#eventCsvSettings summary").click()


def _file_input(page):
    return page.locator("#eventCsvForm input[name=attendees]")


def _import_button(page):
    expect(page.locator("#eventCsvColumns")).to_be_visible()
    return page.locator("#eventCsvForm").get_by_role("button", name="Import attendees")


def _upload(base, auth, clip, title, privacy):
    with clip.open("rb") as video:
        response = requests.post(
            base + "/api/library/uploads",
            headers=auth,
            timeout=25,
            files={"file": (title + ".mp4", video, "video/mp4")},
            data={"upload_id": uuid.uuid4().hex, "privacy": json.dumps(privacy)},
        )
    response.raise_for_status()
    return response.json()["id"]


def test_gallery_csv(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    objects = root / "objects"
    objects.mkdir(parents=True)
    (root / "manifest.json").write_text(
        '{"institution":"station","schema":1,"works":[]}',
        encoding="utf-8",
    )
    db = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)

    monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: None)
    app = create_app(root, db, operator, "station")

    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith("stop_"):
                stack.callback(callback)

        server = make_server(
            "127.0.0.1",
            0,
            app,
            threaded=True,
            request_handler=QuietHandler,
        )

        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            base = f"http://127.0.0.1:{server.server_port}"
            auth = {"Authorization": "Bearer " + operator}

            page = browser.new_page()

            # --- 403 anonymous ---
            assert page.request.get(f"{base}/api/library/storage").status == 403
            assert page.request.post(f"{base}/api/showcases", data={}).status == 403

            # --- Fixture media (owned by pytest tmp_path) ---
            clip = root / "fixture.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
                    "-t", "1", "-c:v", "libx264", str(clip),
                ],
                check=True,
                capture_output=True,
            )
            Image.new("RGB", (41, 21), "#268378").save(root / "logo.png")
            Image.new("RGB", (80, 45), "#6b226a").save(root / "backdrop.png")

            video_id = _upload(
                base, auth, clip, "Private arts film",
                dict(visibility="password", password="hunter2", embed="anywhere"),
            )
            _upload(
                base, auth, clip, "Showcase film",
                dict(visibility="public", embed="anywhere"),
            )

            # --- Create showcase ---
            created = requests.post(
                base + "/api/showcases",
                headers=auth,
                timeout=25,
            )
            created.raise_for_status()
            showcase_id = created.json()["id"]

            _install_operator(page, operator)

            # --- Interactivity: two imports (new then existing) ---
            page.goto(f"{base}/operator/videos/{video_id}/interactivity")
            _open_settings(page)

            interactivity_csv = _build_csv([
                ["Alice@Example.com", "Alice", "One"],
                ["alice@EXAMPLE.com", "Alice", "One"],
                ["bob@example.com", "Bob", "Two"],
            ])

            _file_input(page).set_input_files({
                "name": "attendees.csv",
                "mimeType": "text/csv",
                "buffer": interactivity_csv.encode(),
            })
            _import_button(page).click()
            expect(page.locator("body")).to_contain_text(
                "2 added, 0 already registered, 1 duplicate row combined"
            )

            _file_input(page).set_input_files({
                "name": "attendees.csv",
                "mimeType": "text/csv",
                "buffer": interactivity_csv.encode(),
            })
            _import_button(page).click()
            expect(page.locator("body")).to_contain_text(
                "0 added, 2 already registered"
            )

            # --- Showcase: different addresses, no leakage ---
            page.goto(f"{base}/operator/showcases?select={showcase_id}")
            page.click("#showcaseRegistration")
            expect(page.locator("#eventCsvSettings")).to_be_visible()

            _open_settings(page)
            showcase_csv = _build_csv([
                ["Carol@Test.org", "Carol", "Three"],
                ["carol@TEST.org", "Carol", "Three"],
                ["dave@test.org", "Dave", "Four"],
            ])

            _file_input(page).set_input_files({
                "name": "attendees.csv",
                "mimeType": "text/csv",
                "buffer": showcase_csv.encode(),
            })
            _import_button(page).click()
            expect(page.locator("body")).to_contain_text(
                "2 added, 0 already registered, 1 duplicate row combined"
            )

            # --- Export as owner, compare casefolded unique emails ---
            export = requests.get(
                base + f"/api/showcases/{showcase_id}/registration/export",
                headers=auth,
                timeout=25,
            )
            export.raise_for_status()
            unique = {addr.strip().casefold() for addr in _emails_from_csv(export.text)}
            assert unique == {"carol@test.org", "dave@test.org"}, unique

            # no leakage from the interactivity subject
            assert not any(address.startswith(("alice", "bob")) for address in unique)

            # --- Backend POST multipart: 403 anonymous ---
            anonymous = requests.post(
                base + f"/api/showcases/{showcase_id}/registration/import",
                files={"attendees": ("attendees.csv", showcase_csv, "text/csv")},
                timeout=25,
            )
            assert anonymous.status_code == 403, anonymous.status_code

            # --- Backend POST multipart: stale revision 409 ---
            current = requests.get(
                base + f"/api/showcases/{showcase_id}/registration",
                headers=auth,
                timeout=25,
            )
            current.raise_for_status()
            current_revision = current.json().get("revision")

            stale = requests.post(
                base + f"/api/showcases/{showcase_id}/registration/import",
                headers=auth,
                data={"revision": "stale-revision"},
                files={"attendees": ("attendees.csv", _build_csv([
                    ["eve@test.org", "Eve", "Five"],
                ]), "text/csv")},
                timeout=25,
            )
            assert stale.status_code == 409, stale.status_code

            # --- Backend POST multipart: malformed second row rolls back ---
            def current_count():
                resp = requests.get(
                    base + f"/api/showcases/{showcase_id}/registration/export",
                    headers=auth,
                    timeout=25,
                )
                resp.raise_for_status()
                return len(_emails_from_csv(resp.text))

            before = current_count()
            malformed = _build_csv([
                ["frank@test.org", "Frank", "Six"],
                ["not-an-email", "Bad", "Row"],
            ])
            bad = requests.post(
                base + f"/api/showcases/{showcase_id}/registration/import",
                headers=auth,
                data={"revision": current_revision or ""},
                files={"attendees": ("attendees.csv", malformed, "text/csv")},
                timeout=25,
            )
            assert bad.status_code == 422, bad.text
            assert "CSV line 3" in bad.text, bad.text

            after = current_count()
            assert after == before, f"malformed import must roll back: {before} -> {after}"
            # --- Undo token: only newly added row is removed, idempotently ---
            latest = requests.get(
                base + f'/api/showcases/{showcase_id}/registration',
                headers=auth,
                timeout=25,
            )
            latest.raise_for_status()
            undo_revision = latest.json().get('revision')

            existing_email = 'carol@test.org'
            new_email = 'grace@test.org'
            undo_csv = _build_csv([
                [existing_email, 'Carol', 'Three'],
                [new_email, 'Grace', 'Seven'],
            ])
            undo_import = requests.post(
                base + f'/api/showcases/{showcase_id}/registration/import',
                headers=auth,
                data={
                    'revision': undo_revision or '',
                    'mapping': json.dumps({'email': 0, 'first_name': 1, 'last_name': 2}),
                },
                files={'attendees': ('attendees.csv', undo_csv, 'text/csv')},
                timeout=25,
            )
            assert undo_import.status_code == 200, undo_import.text
            undo_payload = undo_import.json()
            undo_token = undo_payload.get('undo_token')
            assert isinstance(undo_token, str) and undo_token, undo_payload

            def roster():
                resp = requests.get(
                    base + f'/api/showcases/{showcase_id}/registration/export',
                    headers=auth,
                    timeout=25,
                )
                resp.raise_for_status()
                return {addr.strip().casefold() for addr in _emails_from_csv(resp.text)}

            with_new = roster()
            assert existing_email in with_new
            assert new_email in with_new

            anonymous_undo = requests.post(
                base + f'/api/showcases/{showcase_id}/registration/import',
                data={'undo_token': undo_token},
                files={'attendees': ('attendees.csv', b'', 'text/csv')},
                timeout=25,
            )
            assert anonymous_undo.status_code == 403, anonymous_undo.text

            other_showcase = requests.post(base + '/api/showcases', headers=auth, json={}, timeout=25)
            other_showcase.raise_for_status()
            other_showcase_id = other_showcase.json()['id']
            wrong_subject = requests.post(
                base + f'/api/showcases/{other_showcase_id}/registration/import',
                headers=auth,
                data={'undo_token': undo_token},
                files={'attendees': ('attendees.csv', b'', 'text/csv')},
                timeout=25,
            )
            assert wrong_subject.status_code == 404, wrong_subject.text

            undone = requests.post(
                base + f'/api/showcases/{showcase_id}/registration/import',
                headers=auth,
                data={'undo_token': undo_token},
                files={'attendees': ('attendees.csv', b'', 'text/csv')},
                timeout=25,
            )
            assert undone.status_code == 200, undone.text
            assert undone.json().get('removed') == 1, undone.text
            after_undo = roster()
            assert existing_email in after_undo
            assert new_email not in after_undo
            assert after_undo == {'carol@test.org', 'dave@test.org'}, after_undo

            retried = requests.post(
                base + f'/api/showcases/{showcase_id}/registration/import',
                headers=auth,
                data={'undo_token': undo_token},
                files={'attendees': ('attendees.csv', b'', 'text/csv')},
                timeout=25,
            )
            assert retried.status_code == 200, retried.text
            assert retried.json().get('removed') == 0, retried.text
            assert roster() == after_undo

            # --- Browser Undo this import on a fresh cohort ---
            page.goto(f"{base}/operator/showcases?select={showcase_id}")
            page.click("#showcaseRegistration")
            expect(page.locator("#eventCsvSettings")).to_be_visible()
            _open_settings(page)

            browser_csv = _build_csv([
                ["iris@test.org", "Iris", "Eight"],
                ["jack@test.org", "Jack", "Nine"],
            ])
            _file_input(page).set_input_files({
                "name": "attendees.csv",
                "mimeType": "text/csv",
                "buffer": browser_csv.encode(),
            })
            _import_button(page).click()
            expect(page.locator("body")).to_contain_text(
                "2 added, 0 already registered"
            )
            with page.expect_response(
                lambda response: response.url.endswith(
                    f"/api/showcases/{showcase_id}/registration/import"
                )
                and response.request.method == "POST"
            ) as undo_response:
                page.get_by_role("button", name="Undo this import").click()
            assert undo_response.value.status == 200, undo_response.value.text()

            final = requests.get(
                base + f"/api/showcases/{showcase_id}/registration/export",
                headers=auth,
                timeout=25,
            )
            final.raise_for_status()
            final_roster = {
                addr.strip().casefold() for addr in _emails_from_csv(final.text)
            }
            assert final_roster == after_undo, final_roster

            bulk_rows = [[f"bulk-{number}@test.org", "Bulk", "Visitor"] for number in range(1000)]
            import_url = base + f"/api/showcases/{showcase_id}/registration/import"
            bulk_receipt = None
            for rows, expected in ((bulk_rows, 200), (bulk_rows + [["extra@test.org", "One", "More"]], 422)):
                imported = requests.post(import_url, headers=auth, data={"revision": current_revision or ""},
                    files={"attendees": ("attendees.csv", _build_csv(rows), "text/csv")}, timeout=25)
                assert imported.status_code == expected, imported.text
                if imported.ok:
                    assert imported.json()["added"] == 1000
                    bulk_receipt = imported.json()["undo_token"]
            assert roster() == after_undo | {row[0] for row in bulk_rows}
            with closing(sqlite3.connect(db)) as con, con:
                permission = library_registration.showcase_watch_permission(con, showcase_id, bulk_rows[0][0], True)
            imported_undo = requests.post(import_url, headers=auth, data={"undo_token": bulk_receipt},
                files={"attendees": ("attendees.csv", b"", "text/csv")}, timeout=25)
            assert imported_undo.ok and imported_undo.json()["removed"] == 1000
            assert roster() == after_undo
            with closing(sqlite3.connect(db)) as con:
                assert con.execute("SELECT 1 FROM viewer_showcase_watch_permission WHERE id=?",
                                   (permission,)).fetchone() is None
