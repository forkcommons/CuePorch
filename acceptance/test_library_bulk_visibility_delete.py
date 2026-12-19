"""Acceptance coverage for bulk Library visibility and delete operations."""

import hashlib
import json
import secrets
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import work_id
from institution import create_app
from test_drive_import import QuietHandler, service_worker


INSTITUTION = "station"
TEAM = {"Authorization": "Bearer team-session", "X-CuePorch-Team": "1"}
PASSWORD = "Bulk operations fixture password 2026!"
PRIVACY = "/api/library/privacy"
TRASH = "/api/library/recently-deleted"


def _work(index, *, editable=True):
    provider = "cueporch-upload" if editable else "upload"
    source_id = f"bulk-{index:03d}"
    files = [] if not editable else [{
        "role": "playback",
        "format": "mp4",
        "sha256": f"{index + 1:064x}",
        "bytes": 2048,
        "name": f"bulk-{index:03d}.mp4",
    }]
    return {
        "id": work_id(INSTITUTION, provider, source_id),
        "source_id": source_id,
        "title": f"Bulk item {index:03d}",
        "provider": provider,
        "disposition": "owner file needed",
        "source_url": f"https://media.example/works/{index:03d}.mp4",
        "source_privacy": "private",
        "source_embed_policy": "private",
        "duration_seconds": 30 + index,
        "files": files,
    }


@contextmanager
def _inventory(tmp_path, works):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    for work in works:
        for item in work.get("files", []):
            content = f"fixture-{work['source_id']}-{item['name']}".encode()
            digest = hashlib.sha256(content).hexdigest()
            item["sha256"] = digest
            item["bytes"] = len(content)
            (root / "objects" / digest).write_bytes(content)
    raw = json.dumps(
        {"schema": 1, "institution": INSTITUTION, "works": works},
        separators=(",", ":"),
    ).encode("utf-8")
    (root / "manifest.json").write_bytes(raw)
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    with patch.dict("os.environ", {
        "CUEPORCH_PUBLIC_URL": "",
        "CUEPORCH_PEERTUBE_ORIGIN": "",
    }), patch("institution.library_worker.start", return_value=lambda: None), ExitStack() as cleanup:
        app = create_app(root, database, operator, INSTITUTION)
        for name, stop in list(app.extensions.items()):
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        yield {
            "app": app,
            "client": app.test_client(),
            "root": root,
            "database": database,
            "operator": operator,
            "auth": {
                "Authorization": "Bearer " + operator,
                "X-CuePorch-Team": "1",
            },
        }


def _member(app, operator_client, auth, name, role):
    invite = operator_client.post("/api/team/invitations", headers=auth, json={
        "email": f"{name.lower()}@fixture.test", "role": role, "send_email": False,
    })
    assert invite.status_code == 201, invite.get_data(as_text=True)
    client = app.test_client()
    joined = client.post("/api/team/join", headers=TEAM, json={
        "invitation": urlsplit(invite.json["path"]).fragment,
        "name": name,
        "password": PASSWORD,
    })
    assert joined.status_code == 201, joined.get_data(as_text=True)
    return client


def _privacy_rows(database):
    with closing(sqlite3.connect(database)) as con:
        return {
            work: json.loads(settings)
            for work, settings in con.execute(
                "SELECT work,settings FROM library_privacy"
            )
        }


def _deletion_counts(database):
    with closing(sqlite3.connect(database)) as con:
        return (
            con.execute("SELECT COUNT(*) FROM library_deletion").fetchone()[0],
            con.execute("SELECT COUNT(*) FROM library_deleted_item").fetchone()[0],
        )


def _public_record(client, auth, uid):
    response = client.put(
        f"/api/routes/meeting/{uid}",
        headers=auth,
        json={
            "revision": "protected",
            "destination": "https://media.example/videos/embed/fixture",
            "public_authorized": True,
            "public_record": True,
        },
    )
    assert response.status_code == 200, response.get_data(as_text=True)


def _restrict_team_sharing(client, auth):
    current = client.get("/api/team/sharing-policy", headers=auth)
    assert current.status_code == 200, current.get_data(as_text=True)
    restricted = {
        "modes": ["private"],
        "domains": False,
        "outbound": False,
        "file_links": False,
    }
    saved = client.put(
        "/api/team/sharing-policy",
        headers=auth,
        json={
            "revision": current.json["revision"],
            "rules": {"admin": restricted, "contributor": restricted},
        },
    )
    assert saved.status_code == 200, saved.get_data(as_text=True)


def test_bulk_privacy_permissions_policy_and_atomicity(tmp_path):
    works = [_work(index, editable=index != 9) for index in range(10)]
    ids = [work["id"] for work in works]
    with _inventory(tmp_path, works) as env:
        client, auth, app, database = (
            env["client"], env["auth"], env["app"], env["database"]
        )
        anonymous = app.test_client()
        viewer = _member(app, client, auth, "Viewer", "viewer")
        contributor = _member(app, client, auth, "Contributor", "contributor")
        admin = _member(app, client, auth, "Administrator", "admin")
        valid = {
            "works": [ids[0]],
            "visibility": "public",
            "embed": "anywhere",
            "download": False,
        }
        assert anonymous.put(PRIVACY, json=valid).status_code == 403
        assert viewer.put(PRIVACY, headers=TEAM, json=valid).status_code in (403, 404)
        assert contributor.put(PRIVACY, headers=TEAM, json=valid).status_code in (403, 404)
        assert _privacy_rows(database) == {}

        updated = client.put(
            PRIVACY,
            headers=auth,
            json=valid | {"works": [ids[0], ids[1], ids[2], ids[0]]},
        )
        assert updated.status_code == 200, updated.get_data(as_text=True)
        assert updated.json == {"updated": 3, "pending": 0}
        rows = _privacy_rows(database)
        assert set(rows) == {ids[0], ids[1], ids[2]}
        assert all(row["visibility"] == "public" for row in rows.values())

        missing = client.put(
            PRIVACY,
            headers=auth,
            json=valid | {"works": [ids[0], "missing-work"], "visibility": "unlisted"},
        )
        assert missing.status_code == 404, missing.get_data(as_text=True)
        assert _privacy_rows(database)[ids[0]]["visibility"] == "public"

        non_editable = client.put(
            PRIVACY,
            headers=auth,
            json=valid | {"works": [ids[0], ids[9]], "visibility": "unlisted"},
        )
        assert non_editable.status_code == 409, non_editable.get_data(as_text=True)
        rows = _privacy_rows(database)
        assert rows[ids[0]]["visibility"] == "public"
        assert ids[9] not in rows

        _public_record(client, auth, ids[8])
        protected = client.put(
            PRIVACY,
            headers=auth,
            json=valid | {"works": [ids[0], ids[8]], "visibility": "unlisted"},
        )
        assert protected.status_code == 409, protected.get_data(as_text=True)
        rows = _privacy_rows(database)
        assert rows[ids[0]]["visibility"] == "public"
        assert ids[8] not in rows

        _restrict_team_sharing(client, auth)
        denied = admin.put(
            PRIVACY,
            headers=TEAM,
            json=valid | {"works": [ids[3], ids[4]]},
        )
        assert denied.status_code == 403, denied.get_data(as_text=True)
        assert "restricted by the workspace sharing policy" in denied.get_data(as_text=True)
        rows = _privacy_rows(database)
        assert ids[3] not in rows and ids[4] not in rows
        assert all(rows[item]["visibility"] == "private" for item in ids[:3])

        private = admin.put(
            PRIVACY,
            headers=TEAM,
            json={
                "works": [ids[0], ids[1], ids[2]],
                "visibility": "private",
                "embed": "disabled",
                "download": False,
            },
        )
        assert private.status_code == 200, private.get_data(as_text=True)
        assert private.json == {"updated": 3, "pending": 0}
        rows = _privacy_rows(database)
        assert all(rows[item]["visibility"] == "private" for item in ids[:3])

        members = client.get("/api/team/members", headers=auth)
        assert members.status_code == 200, members.get_data(as_text=True)
        admin_member = next(
            member for member in members.json["members"]
            if member["email"] == "administrator@fixture.test"
        )
        previous_owner = members.json["ownership"]["owner"]
        transfer = client.put(
            f"/api/team/owner/{admin_member['id']}",
            headers=auth,
            json={"previous": previous_owner},
        )
        assert transfer.status_code == 204, transfer.get_data(as_text=True)
        assert admin.get("/api/team/account", headers=TEAM).json["role"] == "owner"
        owner_update = admin.put(
            PRIVACY,
            headers=TEAM,
            json=valid | {"works": [ids[3], ids[4]]},
        )
        assert owner_update.status_code == 200, owner_update.get_data(as_text=True)
        assert owner_update.json == {"updated": 2, "pending": 0}
        rows = _privacy_rows(database)
        assert rows[ids[3]]["visibility"] == "public"
        assert rows[ids[4]]["visibility"] == "public"
        assert client.put(
            PRIVACY,
            headers=auth,
            json=valid | {"works": [ids[5]]},
        ).json == {"updated": 1, "pending": 0}


def test_bulk_visibility_high_volume_and_no_truncation(tmp_path):
    works = [_work(index) for index in range(55)]
    ids = [work["id"] for work in works]
    with _inventory(tmp_path, works) as env:
        client, auth, database = env["client"], env["auth"], env["database"]
        bulk = client.put(
            PRIVACY,
            headers=auth,
            json={
                "works": ids,
                "visibility": "public",
                "embed": "anywhere",
                "download": False,
            },
        )
        assert bulk.status_code == 200, bulk.get_data(as_text=True)
        assert bulk.json == {"updated": 55, "pending": 0}
        rows = _privacy_rows(database)
        assert len(rows) == 55
        assert all(rows[item]["visibility"] == "public" for item in ids)

        payload = {
            "works": [ids[0]] * 3000,
            "visibility": "unlisted",
            "embed": "anywhere",
            "download": False,
        }
        assert len(json.dumps(payload)) > 65536
        deduped = client.put(PRIVACY, headers=auth, json=payload)
        assert deduped.status_code == 200, deduped.get_data(as_text=True)
        assert deduped.json == {"updated": 1, "pending": 0}
        rows = _privacy_rows(database)
        assert len(rows) == 55
        assert rows[ids[0]]["visibility"] == "unlisted"
        assert all(rows[item]["visibility"] == "public" for item in ids[1:])


def test_bulk_delete_permissions_atomicity_and_high_volume(tmp_path):
    works = [_work(index, editable=False) for index in range(60)]
    ids = [work["id"] for work in works]
    with _inventory(tmp_path, works) as env:
        client, auth, app, database = (
            env["client"], env["auth"], env["app"], env["database"]
        )
        anonymous = app.test_client()
        viewer = _member(app, client, auth, "Viewer", "viewer")
        contributor = _member(app, client, auth, "Contributor", "contributor")
        admin = _member(app, client, auth, "Administrator", "admin")
        valid = {"kind": "work", "items": [ids[0]]}
        assert anonymous.post(TRASH, json=valid).status_code == 403
        assert viewer.post(TRASH, headers=TEAM, json=valid).status_code == 403
        assert contributor.post(TRASH, headers=TEAM, json=valid).status_code == 403
        assert _deletion_counts(database) == (0, 0)

        missing = client.post(
            TRASH,
            headers=auth,
            json={"kind": "work", "items": [ids[0], "missing-work"]},
        )
        assert missing.status_code == 404, missing.get_data(as_text=True)
        assert _deletion_counts(database) == (0, 0)
        assert len(client.get("/api/library", headers=auth).json) == 60

        _public_record(client, auth, ids[1])
        protected = client.post(
            TRASH,
            headers=auth,
            json={"kind": "work", "items": [ids[0], ids[1]]},
        )
        assert protected.status_code == 409, protected.get_data(as_text=True)
        assert "designated public record" in protected.get_data(as_text=True)
        assert _deletion_counts(database) == (0, 0)
        assert len(client.get("/api/library", headers=auth).json) == 60

        duplicate_payload = {"kind": "work", "items": [ids[0]] * 3000}
        assert len(json.dumps(duplicate_payload)) > 65536
        deduped = client.post(TRASH, headers=auth, json=duplicate_payload)
        assert deduped.status_code == 202, deduped.get_data(as_text=True)
        assert deduped.json == {"queued": 1}
        assert _deletion_counts(database) == (1, 1)
        with closing(sqlite3.connect(database)) as con:
            assert con.execute(
                "SELECT item FROM library_deleted_item WHERE kind='work'"
            ).fetchall() == [(ids[0],)]

        _restrict_team_sharing(client, auth)
        admin_delete = admin.post(
            TRASH,
            headers=TEAM,
            json={"kind": "work", "items": [ids[2]]},
        )
        assert admin_delete.status_code == 202, admin_delete.get_data(as_text=True)
        assert admin_delete.json == {"queued": 1}
        assert _deletion_counts(database) == (2, 2)

        already_deleted = client.post(
            TRASH,
            headers=auth,
            json={"kind": "work", "items": [ids[0], ids[59]]},
        )
        assert already_deleted.status_code == 404
        assert _deletion_counts(database) == (2, 2)
        assert ids[59] in {row["id"] for row in client.get("/api/library", headers=auth).json}

        bulk_ids = ids[3:58]
        assert len(bulk_ids) == 55
        bulk = client.post(
            TRASH,
            headers=auth,
            json={"kind": "work", "items": bulk_ids},
        )
        assert bulk.status_code == 202, bulk.get_data(as_text=True)
        assert bulk.json == {"queued": 55}
        assert _deletion_counts(database) == (57, 57)
        remaining = client.get("/api/library", headers=auth).json
        assert {row["id"] for row in remaining} == {ids[1], ids[58], ids[59]}
        records = client.get(TRASH, headers=auth).json
        assert len(records) == 57
        assert all(row["state"] == "withdrawing" for row in records)
        assert client.get(
            f"/api/library/page?work={ids[0]}", headers=auth
        ).status_code == 404


def test_bulk_visibility_and_delete_ui_refresh(tmp_path):
    works = [_work(index) for index in range(55)]
    ids = [work["id"] for work in works]
    with _inventory(tmp_path, works) as env:
        client, auth, app, operator = (
            env["client"], env["auth"], env["app"], env["operator"]
        )
        server = make_server(
            "127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler
        )
        base = f"http://127.0.0.1:{server.server_port}"
        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            page = browser.new_page()
            page.set_default_timeout(10_000)
            page.goto(base + "/operator/library")
            page.get_by_label("Operator credential").fill(operator)
            page.get_by_role("button", name="Load library").click()
            expect(page.locator("#items tr")).to_have_count(55)
            boxes = page.locator("#items input[type=checkbox]")
            expect(boxes).to_have_count(55)
            for index in range(55):
                boxes.nth(index).check()
            privacy_button = page.get_by_role(
                "button", name="Privacy for selected", exact=True
            )
            delete_button = page.get_by_role(
                "button", name="Delete selected", exact=True
            )
            expect(privacy_button).to_be_enabled()
            expect(delete_button).to_be_enabled()

            privacy_button.click()
            dialog = page.get_by_role(
                "dialog", name="Apply privacy to selected videos"
            )
            expect(dialog).to_be_visible()
            dialog.locator("select[name=visibility]").select_option("public")
            dialog.locator("select[name=embed]").select_option("anywhere")
            dialog.get_by_role("button", name="Save privacy").click()
            expect(dialog.get_by_role("status")).to_have_text("Privacy saved.")
            expect(page.locator("#privacySelected")).to_be_disabled()
            expect(page.locator("#deleteWorks")).to_be_disabled()
            expect(
                page.locator("#items input[type=checkbox]:checked")
            ).to_have_count(0)
            privacy_cells = page.locator(
                "#items button[aria-label^='Change privacy for']"
            )
            expect(privacy_cells).to_have_count(55)
            expect(privacy_cells.first).to_have_text("Public")
            expect(privacy_cells.last).to_have_text("Public")
            assert set(privacy_cells.all_text_contents()) == {"Public"}
            dialog.get_by_role("button", name="Close").click()
            expect(dialog).to_be_hidden()

            for index in range(55):
                boxes.nth(index).check()
            expect(delete_button).to_be_enabled()
            dismissed = []

            def dismiss(dialog):
                dismissed.append(dialog.message)
                dialog.dismiss()

            page.once("dialog", dismiss)
            delete_button.click()
            page.wait_for_timeout(250)
            assert dismissed == [
                "Move 55 selected items to Recently deleted? "
                "You can restore them for 30 days."
            ]
            assert client.get(TRASH, headers=auth).json == []
            expect(page.locator("#items tr")).to_have_count(55)
            expect(
                page.locator("#items input[type=checkbox]:checked")
            ).to_have_count(55)
            expect(delete_button).to_be_enabled()

            accepted = []

            def accept(dialog):
                accepted.append((dialog.type, dialog.message))
                dialog.accept()

            page.once("dialog", accept)
            with page.expect_response(
                lambda response: response.url == base + TRASH
                and response.request.method == "POST"
            ) as deleted:
                delete_button.click()
            assert deleted.value.status == 202
            posted = deleted.value.request.post_data_json
            assert len(posted["items"]) == 55
            assert set(posted["items"]) == set(ids)
            assert accepted == [(
                "confirm",
                "Move 55 selected items to Recently deleted? "
                "You can restore them for 30 days.",
            )]
            expect(page.locator("#result")).to_have_text(
                "Items moved to Recently deleted. Hosted withdrawal may still be in progress."
            )
            expect(page.locator("#items tr")).to_have_count(0)
            expect(page.locator("#deleteWorks")).to_be_disabled()
            expect(page.locator("#privacySelected")).to_be_disabled()
            page.get_by_role("navigation", name="Folders").get_by_role(
                "button", name="Recently deleted", exact=True
            ).click()
            expect(page.locator("#trashItems tr")).to_have_count(55)
            assert len(client.get(TRASH, headers=auth).json) == 55
