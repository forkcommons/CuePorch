import re
import secrets
import urllib.parse
from contextlib import ExitStack

import pytest
import requests
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright, expect

import institution
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from browser import chromium
from vimeo_team_roster import preview


def test_preview():
    csv = (
        "Email address,Name,Organization role,Workspace name,Workspace role,Status\n"
        "alice@example.test,Alice,Member,Studio,Contributor,Accepted\n"
        "alice@example.test,Alice,Member,Other,Admin,Accepted\n"
        "bob@example.test,Bob,Member,Studio,Viewer,Accepted\n"
        "carol@example.test,Carol,Member,Studio,Viewer,Accepted\n"
        "carol@example.test,Carol,Member,Studio,Contributor,Accepted\n"
        "dave@example.test,Dave,Owner,Studio,Viewer,Accepted\n"
        "erin@example.test,Erin,Member,Studio,Viewer,SomethingElse\n"
        "frank@example.test,Frank,Member,Studio2,Viewer,Accepted\n"
        "old@example.test,Old,Member,Studio,Viewer,Accepted\n"
        "pending@example.test,Pending,Member,Studio,Viewer,Accepted\n"
    )

    assert preview(csv, "", [], [])["rows"] == []
    with pytest.raises(ValueError):
        preview(csv, None, [], [])

    existing = [{"email": "old@example.test", "effective_role": "viewer", "removed": 123.0}]
    pending = [{"email": "pending@example.test", "role": "viewer", "expires": 1.0}]

    rows = preview(csv, "Studio", existing, pending)["rows"]
    for row in rows:
        assert set(row.keys()) == {"email", "name", "status", "role"}
    by_email = {row["email"].casefold(): row for row in rows}

    assert by_email["alice@example.test"]["role"] == "contributor"
    assert by_email["carol@example.test"]["status"] != "invite"
    assert by_email["dave@example.test"]["role"] == "viewer"
    assert by_email["dave@example.test"]["status"] == "invite"
    assert by_email["bob@example.test"]["status"] == "invite"
    assert by_email["bob@example.test"]["role"] == "viewer"
    assert by_email["erin@example.test"]["status"] != "invite"
    assert by_email["old@example.test"]["status"] != "invite"
    assert by_email["pending@example.test"]["status"] != "invite"
    assert "frank@example.test" not in by_email

    with pytest.raises(ValueError):
        preview("not a csv", "Studio", [], [])
    with pytest.raises(ValueError):
        preview("Name,Organization role,Workspace name,Workspace role,Status\nA,M,Studio,Viewer,Accepted\n", "Studio", [], [])
    with pytest.raises(ValueError):
        preview(
            "Email address,Email address,Name,Organization role,Workspace name,Workspace role,Status\n"
            "a@b.test,A,A,Owner,Studio,Viewer,Accepted\n",
            "Studio", [], [],
        )


def test_preview_org_sso_identity_setup():
    csv = (
        "Email address,Name,Organization role,Workspace name,Workspace role,Status,SSO\n"
        "sso@example.test,SSO,Member,Studio,Viewer,Accepted,enabled\n"
    )
    by_email = {row["email"].casefold(): row for row in preview(csv, "Studio", [], [])["rows"]}
    assert by_email["sso@example.test"]["status"] == "identity_setup"


def test_preview_unsupported_status_not_invited():
    csv = (
        "Email address,Name,Organization role,Workspace name,Workspace role,Status\n"
        "bogus@example.test,Bogus,Member,Studio,Viewer,Not accepted\n"
    )
    by_email = {row["email"].casefold(): row for row in preview(csv, "Studio", [], [])["rows"]}
    assert by_email.get("bogus@example.test", {}).get("status") != "invite"


def test_roster_browser(tmp_path, monkeypatch):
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
            base_url = f"http://127.0.0.1:{server.server_port}"
            page = browser.new_page()

            page.goto(base_url + "/team/members")
            page.locator("#teamOperatorRecoveryDisclosure summary").click()
            page.fill("#teamManagementKey", operator)
            page.click("#teamManagementAccess button")

            page.click("#vimeo-roster summary")
            csv_text = (
                "Email address,Name,Workspace role,Status\n"
                "artist@example.test,Artist,Viewer,Accepted\n"
            )
            page.locator('#vimeo-roster input[type="file"]').set_input_files(
                files=[{"name": "workspace.csv", "mimeType": "text/csv", "buffer": csv_text.encode()}]
            )

            page.click("#vimeo-roster-compare")
            expect(page.locator("#vimeo-roster-apply")).to_be_enabled()

            with page.expect_response(
                lambda r: r.url.endswith("/api/team/invitations") and r.request.method == "POST"
            ) as resp_info:
                page.click("#vimeo-roster-apply")
            assert resp_info.value.ok

            readonly = page.locator("#vimeo-roster-rows input[readonly]")
            expect(readonly.first).to_be_visible()
            invitation_url = readonly.first.input_value()
            issued = resp_info.value.json()
            assert invitation_url == urllib.parse.urljoin(base_url, issued["url"] or issued["path"])

            members_response = requests.get(
                base_url + "/api/team/members",
                headers={"Authorization": "Bearer " + operator},
            )
            assert members_response.status_code == 200
            body = members_response.json()
            assert set(body.keys()) == {"members", "invitations", "ownership"}
            assert body["members"] == []
            assert len(body["invitations"]) == 1
            invitation = body["invitations"][0]
            assert invitation["email"] == "artist@example.test"
            assert invitation["role"] == "viewer"

            page.click("#vimeo-roster-compare")
            expect(page.locator("#vimeo-roster-rows")).to_contain_text(re.compile("pending", re.I))
            expect(page.locator("#vimeo-roster-apply")).to_be_disabled()

            anonymous = requests.post(
                base_url + "/api/team/invitations",
                json={"email": "artist@example.test", "role": "viewer"},
            )
            assert anonymous.status_code == 403

            guard = requests.post(
                base_url + "/api/team/invitations",
                json={"email": "artist@example.test", "role": "admin", "only_if_unlisted": True},
                headers={
                    "Authorization": "Bearer " + operator,
                    "Origin": base_url,
                    "X-CuePorch-Team": "1",
                },
            )
            assert guard.status_code == 409
            fresh_members = requests.get(
                base_url + "/api/team/members",
                headers={"Authorization": "Bearer " + operator},
            )
            assert fresh_members.status_code == 200
            fresh_invitation = fresh_members.json()["invitations"][0]
            assert fresh_invitation["id"] == invitation["id"]
            assert fresh_invitation["role"] == "viewer"
