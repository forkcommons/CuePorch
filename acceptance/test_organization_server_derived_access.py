"""Explicit organization-derived grants on the operator's HTTPS server."""

from contextlib import closing
import hashlib
import json
import sqlite3
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from browser import chromium
from cueporch import dump
from institution import create_app
import organization

from test_organization_server_access import (
    MEMBER_PASSWORD, ORIGIN, TEAM_PASSWORD, OWNER, _app, _claim, _create_organization,
    _invite, _operator, _org_headers, _owner_client, _running, _sign_in, _workspace,
)
from test_organization_server_account_link import _member_account, _link_states
from test_organization_server_browser import (
    OPERATOR, _certificate, _port, _served, _stop, _owner_session,
)


TEAM = {"X-CuePorch-Team": "1"}


def _add_work(directory, title, media):
    digest = hashlib.sha256(media).hexdigest()
    (directory / "collection" / "objects" / digest).write_bytes(media)
    manifest_path = directory / "collection" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    uid = str(uuid4())
    manifest["works"].append(dict(
        id=uid,
        title=title,
        provider="fixture",
        source_id=title,
        source_url="",
        files=[dict(role="playback", format="mp4", sha256=digest, bytes=len(media))],
    ))
    dump(manifest_path, manifest)
    return uid


def _make_public(home, uid):
    with closing(sqlite3.connect(home / "institution.sqlite")) as con:
        con.execute(
            "INSERT INTO library_privacy(work,settings,revision) VALUES(?,?,?)",
            (uid, json.dumps(dict(
                visibility="public", embed="anywhere", domains=[], download=False,
            )), uuid4().hex),
        )
        con.commit()


def _fixture(tmp_path, monkeypatch):
    home = tmp_path / "server"
    identity = _workspace(home)
    app = _app(monkeypatch, home)
    granted = _add_work(home, "Private grant target", b"granted")
    independent = _add_work(home, "Independent target", b"independent")
    public = _add_work(home, "Public target", b"public")
    _make_public(home, public)
    owner = _owner_client(app, home)
    _create_organization(owner)
    invitation = _invite(owner)
    member_id = invitation["member"]["id"]
    _claim(app, invitation["path"].split("#", 1)[1])
    account, _ = _member_account(app, home)
    member, signed = _sign_in(app, base=ORIGIN)
    assert signed.status_code == 200, signed.get_data(as_text=True)
    team_login = member.post(
        "/api/team/session", base_url=ORIGIN, headers=TEAM,
        json={"email": "sam@example.test", "password": TEAM_PASSWORD},
    )
    assert team_login.status_code == 200, team_login.get_data(as_text=True)
    return dict(
        home=home, identity=identity, app=app, owner=owner, member=member,
        member_id=member_id, account=account, granted=granted,
        independent=independent, public=public,
    )


def _propose(member):
    status = member.get("/api/team/account-link", base_url=ORIGIN)
    assert status.status_code == 200, status.get_data(as_text=True)
    proposed = member.post(
        "/api/team/account-link", base_url=ORIGIN, headers=TEAM,
        json={"revision": status.json["workspace"]["revision"], "confirm": True},
    )
    assert proposed.status_code == 201, proposed.get_data(as_text=True)
    return proposed.json["link"]


def _approve(owner, link):
    approved = owner.post(
        "/api/team/account-links/" + link["id"] + "/approve", base_url=ORIGIN,
        headers=_org_headers(), json={"revision": link["revision"], "confirm": True},
    )
    assert approved.status_code == 200, approved.get_data(as_text=True)
    assert approved.json["link"]["state"] == "active"
    return approved.json["link"]


def _link(owner, member):
    return _approve(owner, _propose(member))


def _member_login(app):
    member, signed = _sign_in(app, base=ORIGIN)
    assert signed.status_code == 200, signed.get_data(as_text=True)
    team_login = member.post(
        "/api/team/session", base_url=ORIGIN, headers=TEAM,
        json={"email": "sam@example.test", "password": TEAM_PASSWORD},
    )
    assert team_login.status_code == 200, team_login.get_data(as_text=True)
    return member


def _status(client):
    response = client.get("/api/team/account-grants", base_url=ORIGIN)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def _create(client, link, work):
    return client.post(
        "/api/team/account-grants", base_url=ORIGIN, headers=TEAM,
        json={"link": link, "work": work, "confirm": True},
    )


def _withdraw(client, grant, revision=None):
    return client.post(
        "/api/team/account-grants/" + grant["id"] + "/withdraw", base_url=ORIGIN,
        headers=TEAM, json={"revision": revision or grant["revision"], "confirm": True},
    )


def _library_ids(client):
    response = client.get("/api/team/library", base_url=ORIGIN)
    assert response.status_code == 200, response.get_data(as_text=True)
    return {item["id"] for item in response.json["works"]}


def test_server_grants_require_exact_owner_link_private_work_and_live_session(tmp_path, monkeypatch):
    fx = _fixture(tmp_path, monkeypatch)
    with _running(fx["app"]):
        owner, member = fx["owner"], fx["member"]
        private, public, independent = fx["granted"], fx["public"], fx["independent"]

        # The desktop link and grant paths stay absent on the configured
        # server. The server page and API use their own explicit paths.
        assert owner.get("/team/account-link", base_url=ORIGIN).status_code == 200
        assert owner.get("/api/team/account-grants", base_url=ORIGIN).status_code == 200
        assert owner.get("/api/team/organization-grants", base_url=ORIGIN).status_code == 404
        assert owner.get("/team/organization-link", base_url=ORIGIN).status_code == 404
        assert owner.get("/api/team/organization-link", base_url=ORIGIN).status_code == 404
        assert owner.get(
            "/api/team/account-grants", base_url="https://other.example.test",
        ).status_code == 403

        # A pending link is not an active target: the Owner is offered no link
        # and cannot create against its revision.
        status = _status(owner)
        assert status["owner"] is True
        assert status["available"] is False
        assert status["links"] == []
        assert public not in {item["id"] for item in status["works"]}
        proposed = member.post(
            "/api/team/account-link", base_url=ORIGIN, headers=TEAM,
            json={"revision": member.get(
                "/api/team/account-link", base_url=ORIGIN,
            ).json["workspace"]["revision"], "confirm": True},
        )
        assert proposed.status_code == 201, proposed.get_data(as_text=True)
        pending = proposed.json["link"]
        assert _create(owner, pending["id"], private).status_code == 409
        assert _status(owner)["available"] is False

        link = _approve(owner, pending)
        assert link["id"] == pending["id"]
        status = _status(owner)
        assert status["available"] is True
        assert [item["id"] for item in status["links"]] == [link["id"]]
        assert private in {item["id"] for item in status["works"]}
        assert public not in {item["id"] for item in status["works"]}

        # The approved link alone grants no read and does not loosen media.
        assert private not in _library_ids(member)
        assert member.get(
            "/team/video/" + private + "/media", base_url=ORIGIN,
        ).status_code == 404
        cross_origin = owner.post(
            "/api/team/account-grants", base_url=ORIGIN,
            headers={**TEAM, "Origin": "https://other.example.test"},
            json={"link": link["id"], "work": private, "confirm": True},
        )
        assert cross_origin.status_code == 403, cross_origin.get_data(as_text=True)

        # The grant authority is the live workspace Owner session. The
        # organization cookie, a viewer session or the desktop operator bearer
        # cannot substitute for it.
        org_only, _ = _sign_in(fx["app"], base=ORIGIN)
        assert org_only.get("/api/team/account-grants", base_url=ORIGIN).status_code == 401
        assert _create(member, link["id"], private).status_code == 403
        bearer = fx["app"].test_client().post(
            "/api/team/account-grants", base_url=ORIGIN,
            headers={"Authorization": "Bearer " + OWNER, **TEAM},
            json={"link": link["id"], "work": private, "confirm": True},
        )
        assert bearer.status_code == 401, bearer.get_data(as_text=True)
        assert _create(owner, link["id"], public).status_code == 409
        assert _create(owner, "unknown-link", private).status_code == 409
        assert owner.post(
            "/api/team/account-grants", base_url=ORIGIN, headers=TEAM,
            json={"link": link["id"], "work": private},
        ).status_code == 400

        created = _create(owner, link["id"], private)
        assert created.status_code == 201, created.get_data(as_text=True)
        grant = created.json["grant"]
        assert grant["work"]["id"] == private
        assert grant["member"]["id"] == fx["member_id"]
        assert grant["effective"] is True
        assert grant["reason"] == "active"
        assert _create(owner, link["id"], private).status_code == 409

        # The linked viewer gets the granted private read and only that read.
        assert private in _library_ids(member)
        assert member.get("/team/video/" + private, base_url=ORIGIN).status_code == 200
        play = member.get("/team/video/" + private + "/media", base_url=ORIGIN)
        assert play.status_code == 200
        assert "attachment" not in play.headers.get("Content-Disposition", "").lower()
        assert member.get(
            "/team/video/" + private + "/details", base_url=ORIGIN,
        ).status_code == 404
        assert member.get(
            "/team/video/" + private + "/analytics", base_url=ORIGIN,
        ).status_code == 404
        assert member.get(
            "/team/video/" + private + "/interactivity", base_url=ORIGIN,
        ).status_code == 404
        assert member.get(
            "/team/video/" + private + "/comments/current", base_url=ORIGIN,
        ).status_code == 404

        # An unlinked workspace session and an unauthenticated request cannot
        # read the same media; the grant did not weaken protected delivery.
        assert fx["app"].test_client().get(
            "/team/video/" + private + "/media", base_url=ORIGIN,
        ).status_code == 401
        assert _library_ids(owner) == {private, independent, public}

        # An ordinary team grant remains separate from the derived grant.
        assert owner.put(
            "/api/team/members/" + fx["account"]["id"] + "/works/" + independent,
            base_url=ORIGIN, headers={"Authorization": "Bearer " + OWNER, **TEAM},
            json={"permission": "view"},
        ).status_code == 204
        assert _library_ids(member) == {private, independent}
        before = _status(owner)["grants"][0]
        assert before["id"] == grant["id"]
        assert _withdraw(owner, before, "stale").status_code == 409
        withdrawn = _withdraw(owner, before)
        assert withdrawn.status_code == 204, withdrawn.get_data(as_text=True)

        # Withdrawal removes only the derived read. The independent team grant,
        # workspace role, session and files remain.
        assert private not in _library_ids(member)
        assert member.get("/team/video/" + private, base_url=ORIGIN).status_code == 404
        assert member.get(
            "/team/video/" + private + "/media", base_url=ORIGIN,
        ).status_code == 404
        assert member.get(
            "/team/video/" + independent + "/media", base_url=ORIGIN,
        ).status_code == 200
        assert member.get("/api/team/account", base_url=ORIGIN).status_code == 200
        assert member.get("/api/team/account", base_url=ORIGIN).json["role"] == "viewer"
        assert _status(owner)["grants"] == []
        assert (fx["home"] / "collection" / "manifest.json").is_file()
        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            events = con.execute(
                "SELECT action,workspace,detail FROM organization_event "
                "WHERE action IN ('access_granted','access_withdrawn') ORDER BY sequence"
            ).fetchall()
        assert events == [
            ("access_granted", fx["identity"]["id"], private),
            ("access_withdrawn", fx["identity"]["id"], private),
        ]


def test_server_suspend_and_unlink_do_not_offer_or_restore_grants(tmp_path, monkeypatch):
    fx = _fixture(tmp_path, monkeypatch)
    with _running(fx["app"]):
        owner, member = fx["owner"], fx["member"]
        link = _link(owner, member)
        private = fx["granted"]
        created = _create(owner, link["id"], private)
        assert created.status_code == 201, created.get_data(as_text=True)
        grant = created.json["grant"]
        assert private in _library_ids(member)

        # A real organization-member suspension revokes the link. The grant
        # stops granting, but remains withdrawable by exact revision.
        suspended = owner.post(
            "/api/team/organization/members/" + fx["member_id"] + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert suspended.status_code == 200, suspended.get_data(as_text=True)
        assert private not in _library_ids(member)
        assert member.get(
            "/team/video/" + private + "/media", base_url=ORIGIN,
        ).status_code == 404
        assert member.get("/api/team/account", base_url=ORIGIN).json["role"] == "viewer"
        status = _status(owner)
        assert status["available"] is False
        assert status["links"] == []
        assert private not in {item["id"] for item in status["works"]}
        stale = status["grants"][0]
        assert stale["id"] == grant["id"]
        assert stale["effective"] is False
        assert stale["reason"] == "member_inactive"
        assert _create(owner, link["id"], private).status_code == 409

        # Reactivation restores the roster, not the link or the grant.
        reactivated = owner.post(
            "/api/team/organization/members/" + fx["member_id"] + "/reactivate",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert reactivated.status_code == 200, reactivated.get_data(as_text=True)
        assert _link_states(fx["home"]) == ["revoked"]
        status = _status(owner)
        assert status["available"] is False
        assert status["links"] == []
        assert private not in {item["id"] for item in status["works"]}
        assert status["grants"][0]["reason"] == "link_inactive"
        assert private not in _library_ids(member)

        # A fresh link does not revive the inert grant; the Owner must withdraw
        # the exact stale row before issuing a replacement.
        member = _member_login(fx["app"])
        fresh = _link(owner, member)
        assert fresh["id"] != link["id"]
        status = _status(owner)
        assert status["available"] is True
        assert [item["id"] for item in status["links"]] == [fresh["id"]]
        assert private not in {item["id"] for item in status["works"]}
        assert _create(owner, fresh["id"], private).status_code == 409
        stale = _status(owner)["grants"][0]
        assert _withdraw(owner, stale).status_code == 204
        replacement = _create(owner, fresh["id"], private)
        assert replacement.status_code == 201, replacement.get_data(as_text=True)
        assert private in _library_ids(member)


def test_desktop_grant_path_stays_separate_from_configured_server(tmp_path, monkeypatch):
    desktop_home = tmp_path / "desktop"
    _workspace(desktop_home)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", ORIGIN)
    desktop = create_app(
        desktop_home / "collection", desktop_home / "institution.sqlite",
        _operator(desktop_home), "Studio", server=False,
    )
    with _running(desktop):
        owner = _owner_client(desktop, desktop_home)
        assert owner.get("/api/team/organization-grants", base_url=ORIGIN).status_code == 200
        assert owner.get("/api/team/account-grants", base_url=ORIGIN).status_code == 404

    server_home = tmp_path / "server"
    _workspace(server_home)
    server = _app(monkeypatch, server_home)
    with _running(server):
        owner = _owner_client(server, server_home)
        assert owner.get("/api/team/account-grants", base_url=ORIGIN).status_code == 200
        assert owner.get("/api/team/organization-grants", base_url=ORIGIN).status_code == 404


def test_split_browser_owner_grants_and_withdraws_on_https_server(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home, operator=OPERATOR)
    proxy_port = _port()
    origin = f"https://studio.example.test:{proxy_port}"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    app = create_app(
        home / "collection", home / "institution.sqlite", OPERATOR, "Studio",
    )
    private = _add_work(home, "Private grant target", b"browser grant")
    owner_name, owner_value = _owner_session(app, origin)
    member_name, member_value = _member_account(app, home, origin)[1].split("=", 1)
    app_port = _port()
    cert, cert_key = _certificate(home)

    try:
        with _served(app, app_port, proxy_port, cert, cert_key):
            with sync_playwright() as playwright:
                browser = chromium(
                    playwright,
                    args=["--host-resolver-rules=MAP studio.example.test 127.0.0.1"],
                )
                owner = browser.new_context(ignore_https_errors=True)
                owner.add_cookies([{
                    "name": owner_name, "value": owner_value, "url": origin,
                    "secure": True, "httpOnly": True, "sameSite": "Lax",
                }])
                page = owner.new_page()
                page.set_default_timeout(20000)
                page.goto(origin + "/team/organization")
                expect(page.locator("#organizationCreate")).to_be_visible()
                page.locator("#organizationCreateForm input[name=name]").fill("North Shore")
                page.get_by_role("button", name="Create organization").click()
                expect(page.locator("#organizationAdmin")).to_be_visible(timeout=20000)
                page.locator("#organizationInviteForm input[name=name]").fill("Sam")
                page.get_by_role("button", name="Create single-use invitation").click()
                expect(page.locator("#organizationInvitation")).to_be_visible()
                invitation = page.locator("#organizationInvitation input").input_value()

                member = browser.new_context(ignore_https_errors=True)
                member.add_cookies([{
                    "name": member_name, "value": member_value, "url": origin,
                    "secure": True, "httpOnly": True, "sameSite": "Lax",
                }])
                remote = member.new_page()
                remote.set_default_timeout(20000)
                remote.goto(invitation)
                remote.locator("#joinName").fill("Sam")
                remote.locator("#joinLogin").fill("sam")
                remote.locator("#joinPassword").fill(MEMBER_PASSWORD)
                remote.locator("#joinConfirm").fill(MEMBER_PASSWORD)
                remote.get_by_role("button", name="Claim organization membership").click()
                expect(remote.locator("#joinDone")).to_be_visible()

                remote.goto(origin + "/organization")
                remote.locator("#organizationLogin").fill("sam")
                remote.locator("#organizationPassword").fill(MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMemberView")).to_be_visible()

                # The member proposes the exact link from the server page.
                remote.goto(origin + "/team/account-link")
                expect(remote.locator("#organizationLinkReady")).to_be_visible()
                remote.get_by_role("button", name="Link this workspace account").click()
                expect(remote.locator("#organizationLinkState")).to_contain_text(
                    "Waiting for the workspace Owner to approve it."
                )

                # The Owner approves it in the separate browser. The server
                # page then exposes the separate account-grant controls only.
                page.goto(origin + "/team/account-link")
                expect(page.locator("#organizationLinkApprovals")).to_contain_text("Sam")
                page.get_by_role("button", name="Approve").click()
                expect(page.locator("#organizationLinkApprovals")).to_contain_text(
                    "Active since"
                )
                expect(page.locator("#organizationGrant")).to_be_visible()
                assert page.locator("#organizationLink").get_attribute(
                    "data-grant-api"
                ) == "/api/team/account-grants"

                page.select_option("#organizationGrantLink", index=0)
                page.select_option("#organizationGrantWork", value=private)
                with page.expect_request(
                    lambda request: request.url.endswith("/api/team/account-grants")
                ):
                    page.get_by_role("button", name="Grant view access").click()
                expect(page.locator("#organizationGrantList")).to_contain_text(
                    "View-only for Sam"
                )
                assert page.locator("#organizationLink").get_attribute(
                    "data-grant-api"
                ) == "/api/team/account-grants"

                # The linked viewer can play the granted private video through
                # the ordinary team player, with no download attachment.
                library = remote.evaluate(
                    "async () => (await fetch('/api/team/library')).json()"
                )
                assert private in {item["id"] for item in library["works"]}
                media = remote.evaluate(
                    "async () => { const r = await fetch('/team/video/%s/media');"
                    "return {status: r.status, disposition: r.headers.get('Content-Disposition')}; }"
                    % private
                )
                assert media["status"] == 200
                assert not (media["disposition"] or "").lower().startswith("attachment")

                # Withdrawal from the server page removes only the grant.
                with page.expect_request(
                    lambda request: request.url.endswith("/withdraw")
                ):
                    page.get_by_role("button", name="Withdraw").click()
                expect(page.locator("#organizationGrantList")).to_have_text("")
                library = remote.evaluate(
                    "async () => (await fetch('/api/team/library')).json()"
                )
                assert private not in {item["id"] for item in library["works"]}
                assert remote.evaluate(
                    "async () => (await fetch('/team/video/%s/media')).status" % private
                ) == 404

                # The desktop grant path remains absent, and another Host is
                # not the configured origin.
                assert remote.goto(origin + "/api/team/organization-grants").status == 404
                assert remote.goto(
                    f"https://127.0.0.1:{proxy_port}/api/team/account-grants"
                ).status == 403
                browser.close()
    finally:
        _stop(app)
