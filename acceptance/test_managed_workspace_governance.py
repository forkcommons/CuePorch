"""Independent team accounts exercise managed names, addresses and retained private uploads."""

from contextlib import ExitStack, closing
import io
import json
import re
import secrets
import sqlite3
import uuid

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import checksum, dump
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_drive_import import QuietHandler, service_worker
from test_library_recording_audio import make_fixture


def test_managed_account_control_and_deactivated_library(tmp_path, monkeypatch):
    origin = "https://governance.test"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    monkeypatch.setenv("CUEPORCH_SMTP_HOST", "mail.example.test")
    monkeypatch.setenv("CUEPORCH_SMTP_FROM", "archive@example.test")
    monkeypatch.setenv("CUEPORCH_SMTP_USER", "")
    monkeypatch.setenv("CUEPORCH_SMTP_PASSWORD", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *_: None)
    sent = []

    def receive(_config, address, subject, body):
        sent.append((address, subject, body))
        return True

    monkeypatch.setattr("mail_relay.deliver", receive)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    dump(root / "manifest.json", dict(institution="station", schema=1, works=[]))
    database = tmp_path / "institution.sqlite"
    key = secrets.token_urlsafe(32)
    app = create_app(root, database, key, "station")
    operator = app.test_client()
    team = {"X-CuePorch-Team": "1"}
    auth = team | {"Authorization": "Bearer " + key}
    session = team | {"Authorization": "Bearer team-session"}
    password = "An independent fixture password"

    def request(client, method, path, status=200, headers=team, **kwargs):
        response = client.open(path, method=method, base_url=origin, headers=headers, **kwargs)
        assert response.status_code == status, response.get_data(as_text=True)
        return response.get_json() if response.is_json else response

    def issue(name):
        email = name + "@example.test"
        invite = request(operator, "POST", "/api/team/invitations", 201, auth,
                         json=dict(email=email, role="contributor", send_email=False))
        client = app.test_client()
        account = request(client, "POST", "/api/team/join", 201,
                          json=dict(invitation=invite["path"].split("#")[1], name=name, password=password))
        return client, account

    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        former, member = issue("former")
        colleague, _ = issue("colleague")
        policy, account = "/api/team/sharing-policy", "/api/team/account-editing"
        current = request(operator, "GET", policy, headers=auth)
        assert not current["limit_account_editing"]
        changed = request(former, "PUT", account, json={"name": "Retiring producer"})
        assert changed["name"] == "Retiring producer"
        assert request(colleague, "GET", account)["name"] == "colleague"

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        playwright = cleanup.enter_context(sync_playwright())
        browser = cleanup.enter_context(chromium(playwright))
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(key)})")
        base = f"http://127.0.0.1:{server.server_port}"
        page.goto(base + "/team/sharing-policy")
        form = page.locator("#sharingPolicy")
        form.locator('[name="limit_account_editing"]').check()
        form.get_by_role("button", name="Save sharing restrictions").click()
        expect(page.locator("#sharingPolicyStatus")).to_have_text("Sharing restrictions saved.")

        assert request(former, "GET", account)["reason"]
        request(former, "PUT", account, 403, json={"name": "Blocked during lock"})
        email = account + "/email"
        address = {"email": "new-former@example.test", "password": password}
        request(former, "POST", email, 403, json=address)
        request(former, "PUT", email, 403, json=address | {"code": "12345678"})
        assert not sent

        member_page = browser.new_page()
        member_page.goto(base + "/team")
        member_page.get_by_label("Team email").fill(member["email"])
        member_page.get_by_label("Password", exact=True).fill(password)
        member_page.get_by_role("button", name="Sign in to team").click()
        member_page.get_by_text("Team account details", exact=True).click()
        expect(member_page.locator("#teamAccountEditingStatus")).to_contain_text("limits changes")
        expect(member_page.get_by_role("button", name="Save account name")).to_be_hidden()
        request(colleague, "PUT", policy, 403, session, json=current | {"limit_account_editing": False})

        form.locator('[name="limit_account_editing"]').uncheck()
        with page.expect_response(lambda result: result.url.endswith(policy) and result.request.method == "PUT") as updated:
            form.get_by_role("button", name="Save sharing restrictions").click()
        assert not updated.value.json()["limit_account_editing"]
        other_session = app.test_client()
        request(other_session, "POST", "/api/team/session", json={"email": member["email"], "password": password})
        request(former, "POST", email, 202, json=address)
        [outbound] = sent
        assert outbound[0] == address["email"]
        code = re.search(r"\b[0-9]{8}\b", outbound[2]).group()
        request(colleague, "PUT", email, 422, json=address | {"code": code})
        verified = request(former, "PUT", email, json=address | {"code": code})
        assert verified["email"] == address["email"]
        request(other_session, "GET", "/api/team/account", 401)
        assert request(colleague, "GET", account)["email"] == "colleague@example.test"

        fixture = tmp_path / "video.mp4"
        make_fixture(fixture)

        def upload(client, name):
            response = client.post("/api/team/uploads", base_url=origin, headers=session,
                                   data={"file": (io.BytesIO(fixture.read_bytes()), name + ".mp4"),
                                         "upload_id": str(uuid.uuid4())})
            assert response.status_code == 201, response.get_data(as_text=True)
            return response.get_json()["id"]

        private = upload(former, "Unfiled contribution")
        placed = upload(former, "Filed contribution")
        other_work = upload(colleague, "Another member's contribution")
        folder = request(operator, "POST", "/api/library/folders", 201, auth,
                         json=dict(name="Program folder", parent=None, color="#223344"))["id"]
        request(operator, "PUT", "/api/library/placement", 204, auth, json=dict(folder=folder, works=[placed]))
        with closing(sqlite3.connect(database)) as db:
            prior = dict(db.execute("SELECT work,folder FROM library_placement"))
        work_media = f"/team/video/{private}/media"
        assert request(former, "GET", work_media).status_code == 200
        request(operator, "GET", f"/api/team/members/{member['id']}/retained-library", 404, auth)
        request(operator, "DELETE", f"/api/team/members/{member['id']}", 204, auth, json={})
        request(former, "GET", "/api/team/account", 401)
        assert former.get(work_media, base_url=origin).status_code != 200
        assert colleague.get(work_media, base_url=origin).status_code != 200
        retained = f"/api/team/members/{member['id']}/retained-library"
        request(colleague, "GET", retained, 403, session)
        records = request(operator, "GET", retained, headers=auth)["works"]
        assert {record["id"] for record in records} == {private, placed}
        assert next(record for record in records if record["id"] == placed)["folder"] == "Program folder"

        page.goto(base + "/team/members")
        page.get_by_role("button", name="Open retained My Library").click()
        expect(page.get_by_role("heading", name="Retained My Library for Retiring producer")).to_be_visible()
        page.get_by_role("button", name="Collect unfiled private uploads into a folder").click()
        expect(page.locator("#teamMembersStatus")).to_have_text("Collected private uploads: 1.")
        second = request(operator, "POST", retained, headers=auth, json={})
        assert second["collected"] == 0
        with closing(sqlite3.connect(database)) as db:
            retention = dict(db.execute("SELECT work,folder FROM library_placement"))
            assert retention[placed] == folder and retention[other_work] == prior[other_work]
            recovery = retention[private]
            assert recovery and recovery != folder
            assert not db.execute("SELECT 1 FROM team_folder_grant WHERE folder=?", (recovery,)).fetchone()
            assert db.execute("SELECT member FROM team_owned_work WHERE work=?", (private,)).fetchone() == (member["id"],)
        assert colleague.get(work_media, base_url=origin).status_code != 200
        video = request(operator, "GET", f"/api/library/work/{private}", headers=auth)
        assert video["watch"] is None
        asset = next(item for item in video["files"] if item["role"] == "playback")
        media = root / "objects" / asset["sha256"]
        assert checksum(media) == asset["sha256"]
        decoded = run_media([*LOCAL_FFMPEG, "-v", "error", "-i", str(media), "-map", "0:v:0",
                             "-f", "null", "-"], timeout=15)
        assert decoded.returncode == 0, decoded.stderr
