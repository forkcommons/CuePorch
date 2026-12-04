"""Organization roster and member access on the operator's own HTTPS server."""

from contextlib import closing, contextmanager
import json
import sqlite3
import time

from cueporch import dump
import desktop_workspaces
from institution import create_app
import organization


ORIGIN = "https://studio.example.test"
PLAIN = "http://studio.example.test"
TEAM_PASSWORD = "synthetic workspace account password"
MEMBER_PASSWORD = "synthetic organization member password"
OWNER = "server-owner-account-000000000000"


def _workspace(home, name="Studio", operator=OWNER):
    home.mkdir(parents=True, exist_ok=True)
    (home / "collection" / "objects").mkdir(parents=True, exist_ok=True)
    dump(home / "operator.json", {"institution": name, "operator": operator})
    dump(home / "collection" / "manifest.json",
         {"schema": 1, "institution": name, "works": []})
    identity = desktop_workspaces.workspace_identity(
        home, lambda path, values: path.write_text(json.dumps(values), encoding="utf8"),
        create=True,
    )
    assert identity is not None
    return identity


def _operator(home):
    return json.loads((home / "operator.json").read_text(encoding="utf8"))["operator"]


def _app(monkeypatch, home, origin=ORIGIN):
    if origin is None:
        monkeypatch.delenv("CUEPORCH_PUBLIC_URL", raising=False)
    else:
        monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    return create_app(
        home / "collection", home / "institution.sqlite", _operator(home), "Studio",
    )


@contextmanager
def _running(app):
    try:
        yield app
    finally:
        for key, stop in list(app.extensions.items()):
            if key.startswith("stop_") and callable(stop):
                stop()


def _team_headers(operator):
    return {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}


def _owner_client(app, home):
    operator = _operator(home)
    client = app.test_client()
    invited = client.post(
        "/api/team/invitations", base_url=ORIGIN, headers=_team_headers(operator),
        json={"email": "owner@example.test", "role": "admin", "send_email": False},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    joined = client.post(
        "/api/team/join", base_url=ORIGIN, headers={"X-CuePorch-Team": "1"},
        json={"invitation": invited.json["path"].split("#", 1)[1],
              "name": "Workspace Owner", "password": TEAM_PASSWORD},
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    promoted = client.put(
        "/api/team/owner/" + joined.json["id"], base_url=ORIGIN,
        headers=_team_headers(operator), json={"previous": None},
    )
    assert promoted.status_code == 204, promoted.get_data(as_text=True)
    return client


def _org_headers():
    return {"X-CuePorch-Team": "1"}


def _member_headers():
    return {"X-CuePorch-Organization": "1"}


def _create_organization(client, name="North Shore"):
    created = client.post(
        "/api/team/organization", base_url=ORIGIN, headers=_org_headers(),
        json={"name": name},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    return created.json


def _invite(client, name="Sam"):
    invited = client.post(
        "/api/team/organization/members", base_url=ORIGIN, headers=_org_headers(),
        json={"name": name, "role": "member"},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    body = invited.json
    assert body["url"].startswith(ORIGIN + "/organization/join#")
    return body


def _claim(app, token, name="Sam", login="sam"):
    client = app.test_client()
    claimed = client.post(
        "/api/organization/join", base_url=PLAIN,
        json={"token": token, "name": name, "login": login,
              "password": MEMBER_PASSWORD},
    )
    assert claimed.status_code == 200, claimed.get_data(as_text=True)
    return claimed


def _claim_status(app, token):
    return app.test_client().post(
        "/api/organization/join", base_url=PLAIN,
        json={"token": token, "name": "Ignored", "login": "ignored",
              "password": MEMBER_PASSWORD},
    ).status_code


def _reset(client, member_id, **kwargs):
    return client.post(
        "/api/team/organization/members/" + member_id + "/sign-in/reset",
        base_url=kwargs.pop("base_url", ORIGIN), headers=_org_headers(),
        json=kwargs.pop("json", {}), **kwargs,
    )


def _cancel_reset(client, member_id, **kwargs):
    return client.delete(
        "/api/team/organization/members/" + member_id + "/sign-in/reset",
        base_url=kwargs.pop("base_url", ORIGIN), headers=_org_headers(),
        json=kwargs.pop("json", {}), **kwargs,
    )


def _sign_in(app, login="sam", base=PLAIN, password=MEMBER_PASSWORD):
    client = app.test_client()
    response = client.post(
        "/api/organization/session", base_url=base, headers=_member_headers(),
        json={"login": login, "password": password},
    )
    return client, response


def _cookie(response):
    header = response.headers["Set-Cookie"]
    assert "__Host-cueporch-org=" in header and "Secure" in header
    return header.split(";", 1)[0]


def _team_counts(home):
    with closing(sqlite3.connect(home / "institution.sqlite")) as con:
        return (
            con.execute("SELECT COUNT(*) FROM team_member").fetchone()[0],
            con.execute("SELECT COUNT(*) FROM team_session").fetchone()[0],
        )


def test_member_claims_and_signs_in_from_another_browser(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    # The Owner promotes a workspace account through the ordinary team route.
    with _running(app):
        owner = _owner_client(app, home)
        assert owner.get("/team/organization", base_url=ORIGIN).status_code == 200
        before = _team_counts(home)
        _create_organization(owner)
        invitation = _invite(owner)
        token = invitation["path"].split("#", 1)[1]

        # A separate browser on another device claims the invitation over the
        # configured HTTPS origin. No workspace session or account is used.
        member = _claim(app, token)
        second_claim = app.test_client().post(
            "/api/organization/join", base_url=PLAIN,
            json={"token": token, "name": "Sam", "login": "sam2",
                  "password": MEMBER_PASSWORD},
        )
        assert second_claim.status_code == 404

        signed_client, signed = _sign_in(app, base=ORIGIN)
        assert signed.status_code == 200, signed.get_data(as_text=True)
        _cookie(signed)
        me = signed_client.get("/api/organization/me", base_url=ORIGIN)
        assert me.status_code == 200, me.get_data(as_text=True)
        assert me.json["member"]["login"] == "sam"
        assert me.json["member"]["name"] == "Sam"
        assert me.json["organization"]["name"] == "North Shore"

        # The remote member sees only its own membership. Workspace-account
        # links stay a desktop flow and are not mounted here.
        assert signed_client.get("/api/organization/links", base_url=ORIGIN).status_code == 404
        assert signed_client.get(
            "/team/organization-link", base_url=ORIGIN,
        ).status_code == 404
        for action in ("approve", "decline", "cancel", "unlink"):
            assert signed_client.post(
                "/api/team/organization-links/example/" + action,
                base_url=ORIGIN, headers=_org_headers(), json={},
            ).status_code == 404, action

        signed_off = signed_client.delete(
            "/api/organization/session", base_url=ORIGIN, headers=_member_headers(),
        )
        assert signed_off.status_code == 204
        assert signed_client.get("/api/organization/me", base_url=ORIGIN).status_code == 401

        # Claiming and signing in created no workspace account or session.
        assert _team_counts(home) == before
        assert app.test_client().get(
            "/desktop/api/organization", base_url=ORIGIN,
        ).status_code == 404


def test_server_roster_is_owner_only_and_isolated(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    with _running(app):
        owner = _owner_client(app, home)
        _create_organization(owner)
        invitation = _invite(owner, "Sam")
        replaced = owner.post(
            "/api/team/organization/members/" + invitation["member"]["id"] + "/invite",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert replaced.status_code == 200, replaced.get_data(as_text=True)
        assert replaced.json["url"] != invitation["url"]
        # A pending invitation is only canceled through the DELETE contract;
        # explicit removal and suspension refuse it.
        assert owner.post(
            "/api/team/organization/members/"
            + invitation["member"]["id"] + "/remove",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 409
        assert owner.post(
            "/api/team/organization/members/"
            + invitation["member"]["id"] + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 409
        canceled = owner.delete(
            "/api/team/organization/members/" + invitation["member"]["id"],
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert canceled.status_code == 204, canceled.get_data(as_text=True)
        roster = owner.get("/api/team/organization", base_url=ORIGIN).json["members"]
        assert [member["role"] for member in roster] == ["owner"]
        _invite(owner, "Sam")

        operator = _operator(home)
        viewer = app.test_client()
        invited = viewer.post(
            "/api/team/invitations", base_url=ORIGIN, headers=_team_headers(operator),
            json={"email": "viewer@example.test", "role": "viewer", "send_email": False},
        )
        assert invited.status_code == 201, invited.get_data(as_text=True)
        joined = viewer.post(
            "/api/team/join", base_url=ORIGIN, headers={"X-CuePorch-Team": "1"},
            json={"invitation": invited.json["path"].split("#", 1)[1],
                  "name": "Viewer", "password": TEAM_PASSWORD},
        )
        assert joined.status_code == 201, joined.get_data(as_text=True)
        viewer.environ_base["HTTP_AUTHORIZATION"] = "Bearer team-session"

        assert viewer.get("/team/organization", base_url=ORIGIN).status_code == 403
        assert viewer.get("/api/team/organization", base_url=ORIGIN).status_code == 403
        assert viewer.post(
            "/api/team/organization/members", base_url=ORIGIN, headers=_org_headers(),
            json={"name": "Other"},
        ).status_code == 403
        assert viewer.post(
            "/api/team/organization/members/" + invitation["member"]["id"] + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 403
        assert viewer.delete(
            "/api/team/organization/members/" + invitation["member"]["id"],
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 403
        assert _reset(viewer, invitation["member"]["id"]).status_code == 403
        assert _cancel_reset(viewer, invitation["member"]["id"]).status_code == 403
        operator_bearer = {
            "Authorization": "Bearer " + operator, "X-CuePorch-Team": "1",
        }
        assert app.test_client().post(
            "/api/team/organization/members/" + invitation["member"]["id"] + "/sign-in/reset",
            base_url=ORIGIN, headers=operator_bearer, json={},
        ).status_code == 401
        assert app.test_client().get("/api/team/organization", base_url=ORIGIN).status_code == 401

        snapshot = owner.get("/api/team/organization", base_url=ORIGIN)
        assert snapshot.status_code == 200, snapshot.get_data(as_text=True)
        members = snapshot.json["members"]
        assert [member["role"] for member in members] == ["owner", "member"]
        assert snapshot.json["workspace"]["enrolled"] is True

        # The page names the configured origin and hides the local-only link page.
        page = owner.get("/team", base_url=ORIGIN).get_data(as_text=True)
        assert "Organization members" in page
        assert "Organization identity" not in page


def test_configured_origin_drives_urls_cookies_and_csrf(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    with _running(app):
        owner = _owner_client(app, home)
        _create_organization(owner)
        invitation = _invite(owner)
        token = invitation["path"].split("#", 1)[1]
        _claim(app, token)

        # Invitation URLs come from configuration, not from the request Host.
        assert invitation["url"].startswith(ORIGIN + "/organization/join#")
        assert "studio.example.test" in invitation["url"]

        # Another Host is refused even over TLS: only the configured origin is
        # accepted for the server organization surface.
        wrong_host = owner.get(
            "/api/team/organization", base_url="https://other.example.test",
        )
        assert wrong_host.status_code == 403
        member_id = invitation["member"]["id"]
        assert _reset(
            owner, member_id, base_url="https://other.example.test",
        ).status_code == 403
        assert _reset(
            owner, member_id,
            environ_overrides={"HTTP_ORIGIN": "https://other.example.test"},
        ).status_code == 403
        assert owner.post(
            "/api/team/organization/members/" + member_id + "/sign-in/reset",
            base_url=ORIGIN, json={},
        ).status_code == 403
        assert owner.delete(
            "/api/team/organization/members/" + member_id + "/sign-in/reset",
            base_url=ORIGIN, json={},
        ).status_code == 403
        assert _cancel_reset(
            owner, member_id,
            environ_overrides={"HTTP_ORIGIN": "https://other.example.test"},
        ).status_code == 403

        client, response = _sign_in(app)
        assert response.status_code == 200, response.get_data(as_text=True)
        _cookie(response)

        cross_origin = app.test_client().post(
            "/api/organization/session", base_url=PLAIN, headers=_member_headers(),
            json={"login": "sam", "password": MEMBER_PASSWORD},
            environ_overrides={"HTTP_ORIGIN": "http://studio.example.test"},
        )
        assert cross_origin.status_code == 403
        cross_site = app.test_client().post(
            "/api/organization/session", base_url=PLAIN, headers=_member_headers(),
            json={"login": "sam", "password": MEMBER_PASSWORD},
            environ_overrides={"HTTP_SEC_FETCH_SITE": "cross-site"},
        )
        assert cross_site.status_code == 403
        assert app.test_client().post(
            "/api/organization/session", base_url=PLAIN,
            json={"login": "sam", "password": MEMBER_PASSWORD},
        ).status_code == 403


def _seed_member_capabilities(home, organization_id, member_id, workspace_id, token):
    """Seed the server-side authority that a suspension must retire."""
    now = time.time()
    with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(
            """INSERT INTO organization_invitation
               (id,organization,member,token_hash,expires,invited_by,created,purpose,reset)
               VALUES(?,?,?,?,?,?,?,'credential',1)""",
            ("reset-" + member_id, organization_id, member_id,
             organization._token_hash(token), now + 3600, "member:owner", now),
        )
        con.execute(
            """INSERT INTO organization_access
               (id,organization,workspace,member,role,state,invitation,
                proposed_by,decided_by,created,decided,revision)
               VALUES(?,?,?,?,?,'proposed',NULL,?,NULL,?,NULL,?)""",
            ("access-" + member_id, organization_id, workspace_id, member_id,
             "viewer", "member:owner", now, "access-revision"),
        )
        con.execute(
            """INSERT INTO organization_link
               (id,organization,member,workspace,team_account,state,
                workspace_revision,requested,expires,decided,decided_by,revision)
               VALUES(?,?,?,?,?,'active',?,?,?,NULL,'','link-revision')""",
            ("link-" + member_id, organization_id, member_id, workspace_id,
             "team-account", "workspace-revision", now - 60, now + 1800),
        )


def _seeded_authority(home, member_id):
    with closing(sqlite3.connect(home / organization.DATABASE)) as con:
        state = con.execute(
            "SELECT state FROM organization_member WHERE id=?", (member_id,),
        ).fetchone()[0]
        sessions = con.execute(
            "SELECT COUNT(*) FROM organization_session WHERE member=?", (member_id,),
        ).fetchone()[0]
        invitations = con.execute(
            "SELECT COUNT(*) FROM organization_invitation WHERE member=?", (member_id,),
        ).fetchone()[0]
        access = con.execute(
            "SELECT state FROM organization_access WHERE member=?", (member_id,),
        ).fetchone()[0]
        link = con.execute(
            "SELECT state FROM organization_link WHERE member=?", (member_id,),
        ).fetchone()[0]
    return state, sessions, invitations, access, link


def test_server_owner_suspends_reactivates_and_removes_member(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    with _running(app):
        owner = _owner_client(app, home)
        created = _create_organization(owner)
        owner_id = created["members"][0]["id"]
        organization_id = created["organization"]["id"]
        workspace_id = created["workspace"]["id"]
        invitation = _invite(owner)
        member_id = invitation["member"]["id"]
        token = invitation["path"].split("#", 1)[1]
        _claim(app, token)

        member, signed = _sign_in(app, base=ORIGIN)
        assert signed.status_code == 200, signed.get_data(as_text=True)
        assert member.get("/api/organization/me", base_url=ORIGIN).status_code == 200

        # A desktop-era reset row, proposed access request and active account
        # link are organization-only authority and must not survive suspension.
        reset_token = "r" * 43
        _seed_member_capabilities(
            home, organization_id, member_id, workspace_id, reset_token,
        )

        assert owner.post(
            "/api/team/organization/members/" + owner_id + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 409
        assert app.test_client().post(
            "/api/team/organization/members/" + member_id + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 401
        suspended = owner.post(
            "/api/team/organization/members/" + member_id + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert suspended.status_code == 200, suspended.get_data(as_text=True)
        assert next(
            row for row in suspended.json["members"] if row["id"] == member_id
        )["state"] == "suspended"
        assert member.get("/api/organization/me", base_url=ORIGIN).status_code == 401
        assert _sign_in(app, base=ORIGIN)[1].status_code == 401
        assert _claim_status(app, reset_token) == 404
        assert _seeded_authority(home, member_id) == (
            "suspended", 0, 0, "canceled", "revoked",
        )
        assert owner.post(
            "/api/team/organization/members/" + member_id + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 409

        reactivated = owner.post(
            "/api/team/organization/members/" + member_id + "/reactivate",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert reactivated.status_code == 200, reactivated.get_data(as_text=True)
        assert next(
            row for row in reactivated.json["members"] if row["id"] == member_id
        )["state"] == "active"
        # Reactivation restores eligibility, not the old session, reset token,
        # access request or link.
        assert member.get("/api/organization/me", base_url=ORIGIN).status_code == 401
        assert _claim_status(app, reset_token) == 404
        assert _seeded_authority(home, member_id) == (
            "active", 0, 0, "canceled", "revoked",
        )
        fresh, fresh_sign_in = _sign_in(app, base=ORIGIN)
        assert fresh_sign_in.status_code == 200, fresh_sign_in.get_data(as_text=True)
        assert fresh.get("/api/organization/me", base_url=ORIGIN).status_code == 200

        assert owner.post(
            "/api/team/organization/members/" + owner_id + "/remove",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 409
        assert owner.post(
            "/api/team/organization/members/" + owner_id + "/reactivate",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 409
        # A second suspension ends the fresh session, and a suspended member
        # can then be removed without their old authority returning.
        suspended_again = owner.post(
            "/api/team/organization/members/" + member_id + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert suspended_again.status_code == 200, (
            suspended_again.get_data(as_text=True)
        )
        assert fresh.get("/api/organization/me", base_url=ORIGIN).status_code == 401
        assert _sign_in(app, base=ORIGIN)[1].status_code == 401
        assert _seeded_authority(home, member_id) == (
            "suspended", 0, 0, "canceled", "revoked",
        )
        removed = owner.post(
            "/api/team/organization/members/" + member_id + "/remove",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert removed.status_code == 200, removed.get_data(as_text=True)
        assert [row["id"] for row in removed.json["members"]] == [owner_id]
        assert fresh.get("/api/organization/me", base_url=ORIGIN).status_code == 401
        assert _sign_in(app, base=ORIGIN)[1].status_code == 401
        assert _claim_status(app, reset_token) == 404
        assert _seeded_authority(home, member_id) == (
            "removed", 0, 0, "canceled", "revoked",
        )
        assert owner.post(
            "/api/team/organization/members/" + member_id + "/remove",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 404
        assert owner.delete(
            "/api/team/organization/members/" + member_id,
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 404
        assert owner.post(
            "/api/team/organization/members/" + member_id + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 404

        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT removed FROM organization_member WHERE id=?", (member_id,),
            ).fetchone()[0] is not None
            actions = [
                row[0] for row in con.execute(
                    "SELECT action FROM organization_event ORDER BY sequence"
                )
            ]
        assert actions.count("member_suspended") == 2
        assert actions.count("member_reactivated") == 1
        assert actions.count("member_removed") == 1


def test_stale_invitation_cancel_cannot_remove_claimed_member(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    with _running(app):
        owner = _owner_client(app, home)
        created = _create_organization(owner)
        owner_id = created["members"][0]["id"]
        invitation = _invite(owner)
        member_id = invitation["member"]["id"]
        token = invitation["path"].split("#", 1)[1]

        # The Owner page loaded while this roster row was still an invitation.
        before = owner.get("/api/team/organization", base_url=ORIGIN)
        assert before.status_code == 200, before.get_data(as_text=True)
        assert next(
            row for row in before.json["members"] if row["id"] == member_id
        )["state"] == "invited"

        # The member independently claims the invitation and signs in before the
        # Owner refreshes. The old Cancel invitation request must now fail closed
        # instead of removing the active member.
        _claim(app, token)
        member, signed = _sign_in(app, base=ORIGIN)
        assert signed.status_code == 200, signed.get_data(as_text=True)
        stale_cancel = owner.delete(
            "/api/team/organization/members/" + member_id,
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert stale_cancel.status_code == 409, stale_cancel.get_data(as_text=True)

        # The exact active member and organization session survive intact.
        after = owner.get("/api/team/organization", base_url=ORIGIN)
        assert after.status_code == 200, after.get_data(as_text=True)
        assert next(
            row for row in after.json["members"] if row["id"] == member_id
        )["state"] == "active"
        me = member.get("/api/organization/me", base_url=ORIGIN)
        assert me.status_code == 200, me.get_data(as_text=True)
        assert me.json["member"]["id"] == member_id

        # The consumed invitation stays consumed and the refusal created no new
        # credential, access request or account link.
        assert _claim_status(app, token) == 404
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT state FROM organization_member WHERE id=?", (member_id,),
            ).fetchone()[0] == "active"
            assert con.execute(
                "SELECT COUNT(*) FROM organization_invitation WHERE member=?",
                (member_id,),
            ).fetchone()[0] == 0
            assert con.execute(
                "SELECT COUNT(*) FROM organization_session WHERE member=?",
                (member_id,),
            ).fetchone()[0] == 1
            assert con.execute(
                "SELECT COUNT(*) FROM organization_access WHERE member=?",
                (member_id,),
            ).fetchone()[0] == 0
            assert con.execute(
                "SELECT COUNT(*) FROM organization_link WHERE member=?",
                (member_id,),
            ).fetchone()[0] == 0

        # After the intended refresh, explicit removal works on the active row
        # and ends that organization session.
        removed = owner.post(
            "/api/team/organization/members/" + member_id + "/remove",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert removed.status_code == 200, removed.get_data(as_text=True)
        assert [row["id"] for row in removed.json["members"]] == [owner_id]
        assert member.get("/api/organization/me", base_url=ORIGIN).status_code == 401


def test_owner_issues_cancels_and_redeems_one_member_reset(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    with _running(app):
        owner = _owner_client(app, home)
        created = _create_organization(owner)
        owner_id = created["members"][0]["id"]
        sam = _invite(owner, "Sam")
        sam_id = sam["member"]["id"]
        alex = _invite(owner, "Alex")
        alex_id = alex["member"]["id"]
        pending = _invite(owner, "Pending")
        _claim(app, sam["path"].split("#", 1)[1])
        _claim(app, alex["path"].split("#", 1)[1], name="Alex", login="alex")
        members_before = owner.get(
            "/api/team/organization", base_url=ORIGIN,
        ).json["members"]
        sam_before = next(row for row in members_before if row["id"] == sam_id)

        sam_client, sam_signed = _sign_in(app, base=ORIGIN)
        alex_client, alex_signed = _sign_in(app, login="alex", base=ORIGIN)
        assert sam_signed.status_code == 200, sam_signed.get_data(as_text=True)
        assert alex_signed.status_code == 200, alex_signed.get_data(as_text=True)
        team_counts = _team_counts(home)

        assert _reset(owner, owner_id).status_code == 409
        assert _reset(owner, pending["member"]["id"]).status_code == 409
        assert _cancel_reset(owner, pending["member"]["id"]).status_code == 409
        assert app.test_client().post(
            "/api/team/organization/members/" + sam_id + "/sign-in/reset",
            base_url=ORIGIN, headers=_org_headers(), json={},
        ).status_code == 401

        first = _reset(owner, sam_id)
        assert first.status_code == 200, first.get_data(as_text=True)
        assert first.headers.getlist("Set-Cookie") == []
        first_url = first.json["url"]
        assert first_url.startswith(ORIGIN + "/organization/join?setup=1&reset=1#")
        first_path = first.json["path"]
        assert first_path.startswith("/organization/join?setup=1&reset=1#")
        first_token = first_url.split("#", 1)[1]
        assert len(first_token) == 43
        # Issuing a reset does not end any current organization session.
        assert sam_client.get("/api/organization/me", base_url=ORIGIN).status_code == 200
        assert alex_client.get("/api/organization/me", base_url=ORIGIN).status_code == 200
        snapshot = owner.get("/api/team/organization", base_url=ORIGIN)
        assert next(
            row for row in snapshot.json["members"] if row["id"] == sam_id
        )["reset_pending"] is True
        assert first_token not in snapshot.get_data(as_text=True)
        assert first_token not in owner.get(
            "/team/organization", base_url=ORIGIN,
        ).get_data(as_text=True)
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            details = [
                row[0] or "" for row in con.execute(
                    "SELECT detail FROM organization_event ORDER BY sequence"
                )
            ]
            stored = con.execute(
                "SELECT token_hash,expires FROM organization_invitation WHERE member=?",
                (sam_id,),
            ).fetchone()
        assert all(first_token not in value for value in details)
        assert stored[0] == organization._token_hash(first_token)
        assert 6.9 * 24 * 60 * 60 < stored[1] - time.time() <= 7 * 24 * 60 * 60

        second = _reset(owner, sam_id)
        assert second.status_code == 200, second.get_data(as_text=True)
        second_token = second.json["url"].split("#", 1)[1]
        assert second_token != first_token
        assert _claim_status(app, first_token) == 404
        assert sam_client.get("/api/organization/me", base_url=ORIGIN).status_code == 200

        canceled = _cancel_reset(owner, sam_id)
        assert canceled.status_code == 204
        assert canceled.get_data() == b""
        assert _claim_status(app, second_token) == 404
        assert sam_client.get("/api/organization/me", base_url=ORIGIN).status_code == 200
        assert _cancel_reset(owner, sam_id).status_code == 409

        third = _reset(owner, sam_id)
        assert third.status_code == 200, third.get_data(as_text=True)
        third_token = third.json["url"].split("#", 1)[1]
        reset = app.test_client().post(
            "/api/organization/join", base_url=ORIGIN,
            json={"token": third_token, "name": "Ignored", "login": "sam.new",
                  "password": "new synthetic organization password"},
        )
        assert reset.status_code == 200, reset.get_data(as_text=True)
        assert reset.headers.getlist("Set-Cookie") == []
        assert _claim_status(app, third_token) == 404
        assert sam_client.get("/api/organization/me", base_url=ORIGIN).status_code == 401
        assert alex_client.get("/api/organization/me", base_url=ORIGIN).status_code == 200
        assert _sign_in(app, base=ORIGIN)[1].status_code == 401
        assert _sign_in(
            app, login="sam.new", base=ORIGIN,
            password="new synthetic organization password",
        )[1].status_code == 200

        members = owner.get(
            "/api/team/organization", base_url=ORIGIN,
        ).json["members"]
        sam_after = next(row for row in members if row["id"] == sam_id)
        assert sam_after["id"] == sam_id
        assert sam_after["name"] == sam_before["name"]
        assert sam_after["role"] == "member"
        assert sam_after["state"] == "active"
        assert sam_after["joined"] == sam_before["joined"]
        assert sam_after["login"] == "sam.new"
        assert sam_after["sign_in_ready"] is True
        assert sam_after["reset_pending"] is False

        # The organization reset changes no workspace account or workspace
        # session, including the Owner account that manages the roster.
        assert _team_counts(home) == team_counts
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            actions = [
                row[0] for row in con.execute(
                    "SELECT action FROM organization_event ORDER BY sequence"
                )
            ]
        assert actions.count("sign_in_reset_issued") == 3
        assert actions.count("sign_in_reset_canceled") == 1
        assert actions.count("sign_in_reset") == 1

        # A changed workspace identity no longer matches the organization
        # anchor, so both recovery mutations fail closed.
        dump(home / "workspace.json",
             {"schema": 1, "id": "0" * 32,
              "created": "2026-12-03T00:00:00+00:00"})
        assert _reset(owner, sam_id).status_code == 409
        assert _cancel_reset(owner, sam_id).status_code == 409


def test_pending_sign_in_reset_does_not_survive_suspension_or_removal(
    tmp_path, monkeypatch,
):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    with _running(app):
        owner = _owner_client(app, home)
        created = _create_organization(owner)
        owner_id = created["members"][0]["id"]
        sam = _invite(owner, "Sam")
        sam_id = sam["member"]["id"]
        _claim(app, sam["path"].split("#", 1)[1])
        member, signed = _sign_in(app, base=ORIGIN)
        assert signed.status_code == 200, signed.get_data(as_text=True)
        team_counts = _team_counts(home)

        first = _reset(owner, sam_id)
        assert first.status_code == 200, first.get_data(as_text=True)
        first_token = first.json["url"].split("#", 1)[1]

        # Suspension ends sessions and deletes the pending reset, not just
        # blocks redemption while the member is suspended.
        suspended = owner.post(
            "/api/team/organization/members/" + sam_id + "/suspend",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert suspended.status_code == 200, suspended.get_data(as_text=True)
        assert member.get("/api/organization/me", base_url=ORIGIN).status_code == 401
        assert _claim_status(app, first_token) == 404
        row = next(
            row for row in suspended.json["members"] if row["id"] == sam_id
        )
        assert row["state"] == "suspended"
        assert row["reset_pending"] is False
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT COUNT(*) FROM organization_invitation "
                "WHERE member=? AND reset=1", (sam_id,),
            ).fetchone()[0] == 0

        # Reactivation restores eligibility, not the reset link. The existing
        # credential still works and creates a fresh session.
        reactivated = owner.post(
            "/api/team/organization/members/" + sam_id + "/reactivate",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert reactivated.status_code == 200, reactivated.get_data(as_text=True)
        assert _claim_status(app, first_token) == 404
        assert _sign_in(app, base=ORIGIN)[1].status_code == 200

        second = _reset(owner, sam_id)
        assert second.status_code == 200, second.get_data(as_text=True)
        second_token = second.json["url"].split("#", 1)[1]

        # Removal also deletes the pending reset and ends the member's fresh
        # organization session.
        removed = owner.post(
            "/api/team/organization/members/" + sam_id + "/remove",
            base_url=ORIGIN, headers=_org_headers(), json={},
        )
        assert removed.status_code == 200, removed.get_data(as_text=True)
        assert [row["id"] for row in removed.json["members"]] == [owner_id]
        assert _claim_status(app, second_token) == 404
        assert _sign_in(app, base=ORIGIN)[1].status_code == 401
        assert _reset(owner, sam_id).status_code == 404
        assert _cancel_reset(owner, sam_id).status_code == 404
        assert _team_counts(home) == team_counts

        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            actions = [
                row[0] for row in con.execute(
                    "SELECT action FROM organization_event ORDER BY sequence"
                )
            ]
        assert actions.count("sign_in_reset_issued") == 2
        assert actions.count("member_suspended") == 1
        assert actions.count("member_reactivated") == 1
        assert actions.count("member_removed") == 1


def test_no_server_organization_routes_without_configuration(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home, origin=None)
    with _running(app):
        client = app.test_client()
        for path in ("/organization/join", "/organization", "/team/organization",
                     "/api/team/organization", "/api/organization/session"):
            assert client.get(path, base_url=PLAIN).status_code == 404, path
        page = client.get("/team", base_url=PLAIN).get_data(as_text=True)
        assert "Organization members" not in page

    for origin in ("http://studio.example.test", ORIGIN + "/cueporch"):
        monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
        refused = create_app(
            home / "collection", home / "institution.sqlite", _operator(home), "Studio",
        )
        with _running(refused):
            assert refused.test_client().get(
                "/team/organization", base_url=ORIGIN,
            ).status_code == 404, origin


def test_desktop_app_does_not_mount_the_server_organization_surface(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", ORIGIN)
    app = create_app(
        home / "collection", home / "institution.sqlite", _operator(home), "Studio",
        server=False,
    )
    with _running(app):
        client = app.test_client()
        assert client.get("/team/organization", base_url=ORIGIN).status_code == 404
        assert client.get("/api/team/organization", base_url=ORIGIN).status_code == 404
        page = client.get("/team", base_url=ORIGIN).get_data(as_text=True)
        assert "Organization members" not in page


def test_server_identity_mismatch_fails_closed(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    app = _app(monkeypatch, home)
    with _running(app):
        owner = _owner_client(app, home)
        _create_organization(owner)
        # Replacing the workspace identity leaves the organization anchored to
        # the identity it was created with.
        dump(home / "workspace.json",
             {"schema": 1, "id": "0" * 32, "created": "2026-12-03T00:00:00+00:00"})
        snapshot = owner.get("/api/team/organization", base_url=ORIGIN)
        assert snapshot.status_code == 200, snapshot.get_data(as_text=True)
        assert snapshot.json["mismatch"] is True
        assert snapshot.json["members"] == []
        refused = owner.post(
            "/api/team/organization/members", base_url=ORIGIN, headers=_org_headers(),
            json={"name": "Sam"},
        )
        assert refused.status_code == 409
        assert app.test_client().get("/organization", base_url=PLAIN).status_code == 404
