"""Exercise organization-scoped member sign-in, scope and revocation."""

from contextlib import ExitStack, closing
import sqlite3
import time
from uuid import uuid4

from cueporch import dump
from institution import create_app
import organization
from test_organization_directory import _app, _events, _headers, _workspace


OWNER = "primary-owner-sign-in-000000000000000"
CHILD_OWNER = "child-owner-sign-in-0000000000000000"
PASSWORD = "synthetic organization sign-in password"


def _create(home):
    client = _app(home, OWNER).test_client()
    created = client.post(
        "/desktop/api/organization", headers=_headers(OWNER), json={"name": "North Shore"},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    return client, created.json


def _invite(client, name):
    response = client.post(
        "/desktop/api/organization/members", headers=_headers(OWNER), json={"name": name},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response


def _token(response):
    return response.json["path"].split("#", 1)[1]


def _claim(home, token, *, name="Sam", login="sam", password=PASSWORD):
    return _app(home, OWNER).test_client().post(
        "/api/organization/join",
        json={"token": token, "name": name, "login": login, "password": password},
    )


def _sign_in(home, login="sam", password=PASSWORD):
    return _app(home, OWNER).test_client().post(
        "/api/organization/session",
        headers={"X-CuePorch-Organization": "1"},
        json={"login": login, "password": password},
    )


def _cookie(response):
    value = response.headers.get("Set-Cookie", "")
    assert value
    return value.split(";", 1)[0].split("=", 1)[1]


def _reset(client, member_id, operator=OWNER):
    return client.post(
        "/desktop/api/organization/members/" + member_id + "/sign-in/reset",
        headers=_headers(operator),
    )


def _cancel_reset(client, member_id, operator=OWNER):
    return client.delete(
        "/desktop/api/organization/members/" + member_id + "/sign-in/reset",
        headers=_headers(operator),
    )


def _signed_in(home, login="sam", password=PASSWORD):
    response = _sign_in(home, login=login, password=password)
    assert response.status_code == 200, response.get_data(as_text=True)
    client = _app(home, OWNER).test_client()
    client.set_cookie("cueporch-org", _cookie(response))
    return client


def test_owner_reset_replaces_one_member_credential_and_ends_only_their_sessions(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, created = _create(home)
    owner_id = created["members"][0]["id"]

    invited = _invite(client, "Sam")
    member_id = invited.json["member"]["id"]
    assert _claim(home, _token(invited)).status_code == 200
    alex = _invite(client, "Alex")
    alex_id = alex.json["member"]["id"]
    assert _claim(home, _token(alex), name="Alex", login="alex").status_code == 200
    members_before = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER),
    ).json["members"]
    joined_before = next(
        row["joined"] for row in members_before if row["id"] == member_id
    )

    assert _reset(client, owner_id).status_code == 409
    assert _reset(client, member_id, operator=CHILD_OWNER).status_code == 403

    first = _reset(client, member_id)
    assert first.status_code == 200, first.get_data(as_text=True)
    assert "purpose" not in first.json
    assert first.json["path"].startswith("/organization/join?setup=1&reset=1#")
    first_token = _token(first)

    sam_session = _signed_in(home)
    alex_session = _signed_in(home, login="alex")
    assert sam_session.get("/api/organization/me").status_code == 200
    assert alex_session.get("/api/organization/me").status_code == 200

    second = _reset(client, member_id)
    assert second.status_code == 200, second.get_data(as_text=True)
    second_token = _token(second)
    assert second_token != first_token
    assert _claim(home, first_token).status_code == 404
    assert sam_session.get("/api/organization/me").status_code == 200
    assert alex_session.get("/api/organization/me").status_code == 200

    reset = _claim(
        home, second_token, name="Ignored", login="sam.new", password="new synthetic password",
    )
    assert reset.status_code == 200, reset.get_data(as_text=True)
    assert reset.headers.getlist("Set-Cookie") == []
    assert _claim(home, second_token).status_code == 404
    assert sam_session.get("/api/organization/me").status_code == 401
    assert alex_session.get("/api/organization/me").status_code == 200
    assert _sign_in(home, login="sam", password=PASSWORD).status_code == 401
    assert _sign_in(
        home, login="sam.new", password="new synthetic password",
    ).status_code == 200

    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER),
    ).json["members"]
    member = next(row for row in members if row["id"] == member_id)
    assert member["name"] == "Sam"
    assert member["role"] == "member"
    assert member["state"] == "active"
    assert member["joined"] == joined_before
    assert member["login"] == "sam.new"
    assert member["sign_in_ready"] is True
    third = _reset(client, member_id)
    assert third.status_code == 200
    with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
        con.execute(
            "UPDATE organization_invitation SET expires=? WHERE member=?",
            (time.time() - 1, member_id),
        )
    assert _claim(home, _token(third)).status_code == 404
    assert client.post(
        "/desktop/api/organization/members/" + member_id + "/suspend",
        headers=_headers(OWNER),
    ).status_code == 200
    assert _reset(client, member_id).status_code == 409

    actions = [event[0] for event in _events(home)]
    assert actions.count("sign_in_reset_issued") == 3
    assert actions.count("sign_in_reset") == 1

    assert "invitation_claimed" in actions
    with closing(sqlite3.connect(home / organization.DATABASE)) as con:
        assert con.execute(
            "SELECT COUNT(*) FROM organization_session WHERE member=?", (member_id,)
        ).fetchone()[0] == 0
        assert con.execute(
            "SELECT COUNT(*) FROM organization_session WHERE member=?", (alex_id,)
        ).fetchone()[0] == 1


def test_owner_cancels_pending_reset_without_touching_credential_or_session(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, created = _create(home)
    owner_id = created["members"][0]["id"]

    invited = _invite(client, "Sam")
    member_id = invited.json["member"]["id"]
    assert _claim(home, _token(invited)).status_code == 200
    alex = _invite(client, "Alex")
    alex_id = alex.json["member"]["id"]
    assert _claim(home, _token(alex), name="Alex", login="alex").status_code == 200

    first = _reset(client, member_id)
    assert first.status_code == 200, first.get_data(as_text=True)
    first_token = _token(first)
    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER),
    ).json["members"]
    assert next(row for row in members if row["id"] == member_id)["reset_pending"] is True
    sam_session = _signed_in(home)
    assert sam_session.get("/api/organization/me").status_code == 200

    assert _cancel_reset(client, member_id, operator=CHILD_OWNER).status_code == 403
    assert _cancel_reset(client, owner_id).status_code == 409
    assert _cancel_reset(client, alex_id).status_code == 409
    canceled = _cancel_reset(client, member_id)
    assert canceled.status_code == 204
    assert canceled.get_data() == b""

    assert _claim(home, first_token).status_code == 404
    assert sam_session.get("/api/organization/me").status_code == 200
    assert _sign_in(home, login="sam", password=PASSWORD).status_code == 200
    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER),
    ).json["members"]
    assert next(row for row in members if row["id"] == member_id)["reset_pending"] is False

    second = _reset(client, member_id)
    assert second.status_code == 200, second.get_data(as_text=True)
    second_token = _token(second)
    assert second_token != first_token
    assert _claim(home, first_token).status_code == 404
    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER),
    ).json["members"]
    assert next(row for row in members if row["id"] == member_id)["reset_pending"] is True

    actions = [event[0] for event in _events(home)]
    assert actions.count("sign_in_reset_issued") == 2
    assert actions.count("sign_in_reset_canceled") == 1
    assert actions.count("sign_in_reset") == 0
    events = repr(_events(home))
    assert first_token not in events
    assert second_token not in events


def test_suspension_invalidates_only_pending_reset_across_reactivation(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, _created = _create(home)

    sam = _invite(client, "Sam")
    sam_id = sam.json["member"]["id"]
    assert _claim(home, _token(sam)).status_code == 200

    reset = _reset(client, sam_id)
    assert reset.status_code == 200, reset.get_data(as_text=True)
    reset_token = _token(reset)
    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER),
    ).json["members"]
    assert next(row for row in members if row["id"] == sam_id)["reset_pending"] is True

    assert client.post(
        "/desktop/api/organization/members/" + sam_id + "/suspend",
        headers=_headers(OWNER),
    ).status_code == 200
    assert client.post(
        "/desktop/api/organization/members/" + sam_id + "/reactivate",
        headers=_headers(OWNER),
    ).status_code == 200
    assert _claim(home, reset_token).status_code == 404
    assert _sign_in(home, login="sam", password=PASSWORD).status_code == 200
    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER),
    ).json["members"]
    assert next(row for row in members if row["id"] == sam_id)["reset_pending"] is False

    fresh = _reset(client, sam_id)
    assert fresh.status_code == 200, fresh.get_data(as_text=True)
    fresh_token = _token(fresh)
    assert fresh_token != reset_token
    assert _claim(
        home, reset_token, name="Ignored", login="sam.new",
        password="new synthetic password",
    ).status_code == 404
    assert _claim(
        home, fresh_token, name="Ignored", login="sam.new",
        password="new synthetic password",
    ).status_code == 200
    actions = [event[0] for event in _events(home)]
    assert actions.count("member_suspended") == 1
    assert actions.count("member_reactivated") == 1
    assert actions.count("sign_in_reset") == 1


def test_reset_does_not_change_workspace_accounts_sessions_or_files(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, _created = _create(home)
    invited = _invite(client, "Sam")
    member_id = invited.json["member"]["id"]
    assert _claim(home, _token(invited)).status_code == 200
    child = home / "workspaces" / uuid4().hex
    _workspace(child, "Studio", CHILD_OWNER)
    (child / "collection" / "objects").mkdir(parents=True)
    dump(
        child / "collection" / "manifest.json",
        {"schema": 1, "institution": "Studio", "works": []},
    )
    sentinel = child / "sentinel.txt"
    sentinel.write_text("workspace data stays unchanged", encoding="utf8")
    child_app = create_app(
        child / "collection", child / "institution.sqlite", CHILD_OWNER, "Studio",
    )
    with ExitStack() as cleanup:
        for key, stop in list(child_app.extensions.items()):
            if key.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        child_client = child_app.test_client()
        admin = {
            "Authorization": "Bearer " + CHILD_OWNER,
            "X-CuePorch-Team": "1",
        }
        team_invite = child_client.post(
            "/api/team/invitations",
            headers=admin,
            json={"email": "sam@example.test", "role": "viewer", "send_email": False},
        )
        assert team_invite.status_code == 201, team_invite.get_data(as_text=True)
        joined = child_client.post(
            "/api/team/join",
            headers={"X-CuePorch-Team": "1"},
            json={
                "invitation": team_invite.json["path"].split("#", 1)[1],
                "name": "Sam",
                "password": PASSWORD,
            },
        )
        assert joined.status_code == 201, joined.get_data(as_text=True)
        team_cookie = joined.headers["Set-Cookie"].split(";", 1)[0]
        team_name, team_value = team_cookie.split("=", 1)
        with closing(sqlite3.connect(child / "institution.sqlite")) as con:
            accounts = con.execute(
                "SELECT id,email,name,role FROM team_member ORDER BY id"
            ).fetchall()
            sessions = con.execute(
                "SELECT token_hash,member,expires FROM team_session ORDER BY token_hash"
            ).fetchall()
        child_client.set_cookie(team_name, team_value)
        assert child_client.get("/api/team/account").status_code == 200

        first = _reset(client, member_id)
        assert first.status_code == 200, first.get_data(as_text=True)
        assert _claim(
            home, _token(first), name="Ignored", login="sam.new",
            password="new synthetic password",
        ).status_code == 200
        assert child_client.get("/api/team/account").status_code == 200
        assert sentinel.read_text(encoding="utf8") == "workspace data stays unchanged"
        with closing(sqlite3.connect(child / "institution.sqlite")) as con:
            assert con.execute(
                "SELECT id,email,name,role FROM team_member ORDER BY id"
            ).fetchall() == accounts
            assert con.execute(
                "SELECT token_hash,member,expires FROM team_session ORDER BY token_hash"
            ).fetchall() == sessions


def test_claim_sets_credential_but_no_session_and_setup_is_single_use(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, created = _create(home)
    owner_id = created["members"][0]["id"]

    invited = _invite(client, "Sam")
    member_id = invited.json["member"]["id"]
    token = _token(invited)
    claimed = _claim(home, token)
    assert claimed.status_code == 200, claimed.get_data(as_text=True)
    assert claimed.headers.getlist("Set-Cookie") == []

    fresh = _app(home, OWNER).test_client()
    assert fresh.get("/api/organization/me").status_code == 401
    assert client.post(
        "/desktop/api/organization/members/" + member_id + "/sign-in",
        headers=_headers(OWNER),
    ).status_code == 409
    assert _claim(home, token, name="Sam again").status_code == 404

    owner_setup = client.post(
        "/desktop/api/organization/members/" + owner_id + "/sign-in",
        headers=_headers(OWNER),
    )
    assert owner_setup.status_code == 200, owner_setup.get_data(as_text=True)
    assert "purpose" not in owner_setup.json
    assert owner_setup.json["path"].startswith("/organization/join?setup=1#")
    owner_token = _token(owner_setup)
    assert _claim(
        home, owner_token, name="Ignored", login="owner", password=PASSWORD,
    ).status_code == 200
    members = client.get(
        "/desktop/api/organization/members", headers=_headers(OWNER),
    ).json["members"]
    owner = next(row for row in members if row["id"] == owner_id)
    assert owner["name"] == "Primary station"
    assert owner["login"] == "owner"
    assert owner["sign_in_ready"] is True
    assert _claim(
        home, owner_token, name="Ignored", login="owner", password=PASSWORD,
    ).status_code == 404
    assert client.post(
        "/desktop/api/organization/members/" + owner_id + "/sign-in",
        headers=_headers(OWNER),
    ).status_code == 409

    other = _invite(client, "Alex")
    assert _claim(
        home, _token(other), name="Alex", login="owner", password=PASSWORD,
    ).status_code == 409
    assert _claim(
        home, _token(other), name="Alex", login="alex", password=PASSWORD,
    ).status_code == 200

    with closing(sqlite3.connect(home / organization.DATABASE)) as con:
        assert con.execute("SELECT COUNT(*) FROM organization_session").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM organization_invitation").fetchone()[0] == 0


def test_existing_name_only_roster_is_not_auto_bound_and_gets_explicit_setup(tmp_path):
    home = tmp_path / "primary"
    identity = _workspace(home, "Primary station", OWNER)
    with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
        con.executescript(
            """CREATE TABLE organization(
                 id TEXT PRIMARY KEY,name TEXT NOT NULL,anchor_workspace TEXT NOT NULL UNIQUE,
                 state TEXT NOT NULL,revision TEXT NOT NULL,created REAL NOT NULL,
                 created_by TEXT NOT NULL);
               CREATE TABLE organization_member(
                 id TEXT PRIMARY KEY,
                 organization TEXT NOT NULL REFERENCES organization(id) ON DELETE CASCADE,
                 name TEXT NOT NULL,role TEXT NOT NULL,state TEXT NOT NULL,
                 joined REAL,removed REAL,revision TEXT NOT NULL);"""
        )
        con.execute(
            "INSERT INTO organization VALUES(?,?,?,'active',?,?,?)",
            (uuid4().hex, "North Shore", identity["id"], uuid4().hex, time.time(), "test"),
        )
        organization_id = con.execute("SELECT id FROM organization").fetchone()[0]
        owner_id = uuid4().hex
        con.execute(
            "INSERT INTO organization_member VALUES(?,?,?,'owner','active',?,NULL,?)",
            (owner_id, organization_id, "Primary station", time.time(), uuid4().hex),
        )
    organization._connect(home).close()

    members = _app(home, OWNER).test_client().get(
        "/desktop/api/organization", headers=_headers(OWNER),
    ).json["members"]
    owner = next(row for row in members if row["id"] == owner_id)
    assert owner["login"] == ""
    assert owner["sign_in_ready"] is False

    client = _app(home, OWNER).test_client()
    setup = client.post(
        "/desktop/api/organization/members/" + owner_id + "/sign-in",
        headers=_headers(OWNER),
    )
    assert setup.status_code == 200, setup.get_data(as_text=True)
    assert setup.json["path"].startswith("/organization/join?setup=1#")
    claimed = _claim(
        home, _token(setup), name="", login="owner", password=PASSWORD,
    )
    assert claimed.status_code == 200, claimed.get_data(as_text=True)
    assert claimed.json["member"]["name"] == "Primary station"
    assert _sign_in(home, login="owner").status_code == 200


def test_sign_in_cookie_is_organization_scoped_and_me_is_only_own_membership(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, _created = _create(home)
    _claim(home, _token(_invite(client, "Sam")))

    assert _sign_in(home, password="wrong password").status_code == 401
    signed_in = _sign_in(home)
    assert signed_in.status_code == 200, signed_in.get_data(as_text=True)
    cookies = signed_in.headers.getlist("Set-Cookie")
    assert len(cookies) == 1
    assert cookies[0].startswith("cueporch-org=")
    assert "HttpOnly" in cookies[0]
    assert "SameSite=Lax" in cookies[0]
    assert "cueporch-team" not in cookies[0]
    assert "cueporch-owner" not in cookies[0]

    client = _app(home, OWNER).test_client()
    client.set_cookie("cueporch-org", _cookie(signed_in))
    me = client.get("/api/organization/me")
    assert me.status_code == 200, me.get_data(as_text=True)
    body = me.json
    assert set(body) == {"organization", "member"}
    assert body["organization"] == {"name": "North Shore"}
    assert set(body["member"]) == {"id", "name", "login", "role", "state", "joined"}
    assert body["member"]["name"] == "Sam"
    assert body["member"]["login"] == "sam"
    assert body["member"]["role"] == "member"
    assert body["member"]["state"] == "active"

    assert _app(home, OWNER).test_client().get(
        "/api/organization/me",
        headers={"Authorization": "Bearer " + OWNER, "X-CuePorch-Operator": OWNER},
    ).status_code == 401
    assert _app(home, OWNER).test_client().get(
        "/api/organization/me",
        headers={"X-CuePorch-Operator": OWNER},
    ).status_code == 401

    with closing(sqlite3.connect(home / organization.DATABASE)) as con, con:
        con.execute("UPDATE organization_session SET expires=?", (time.time() - 1,))
    assert client.get("/api/organization/me").status_code == 401
    with closing(sqlite3.connect(home / organization.DATABASE)) as con:
        assert con.execute("SELECT COUNT(*) FROM organization_session").fetchone()[0] == 0

    second = _sign_in(home)
    assert second.status_code == 200
    client = _app(home, OWNER).test_client()
    client.set_cookie("cueporch-org", _cookie(second))
    assert client.get("/api/organization/me").status_code == 200
    assert client.get("/desktop/api/organization").status_code == 403
    assert client.get("/desktop/api/organization/members").status_code == 403
    assert client.delete(
        "/api/organization/session", headers={"X-CuePorch-Organization": "1"},
    ).status_code == 204
    assert client.get("/api/organization/me").status_code == 401


def test_anchor_only_routes_reject_child_workspace(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, _created = _create(home)
    _claim(home, _token(_invite(client, "Sam")))
    child = home / "workspaces" / uuid4().hex
    _workspace(child, "Studio", CHILD_OWNER)

    other = _app(child, CHILD_OWNER).test_client()
    assert other.get("/organization/join").status_code == 404
    assert other.get("/organization").status_code == 404
    assert other.get("/api/organization/me").status_code == 404
    assert other.post(
        "/api/organization/join",
        json={"token": "x" * 43, "name": "Sam", "login": "sam", "password": PASSWORD},
    ).status_code == 404
    assert other.post(
        "/api/organization/session",
        headers={"X-CuePorch-Organization": "1"},
        json={"login": "sam", "password": PASSWORD},
    ).status_code == 404


def test_suspend_and_remove_end_organization_access_only(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, _created = _create(home)
    invited = _invite(client, "Sam")
    member_id = invited.json["member"]["id"]
    _claim(home, _token(invited))

    child = home / "workspaces" / uuid4().hex
    _workspace(child, "Studio", CHILD_OWNER)
    (child / "collection" / "objects").mkdir(parents=True)
    dump(
        child / "collection" / "manifest.json",
        {"schema": 1, "institution": "Studio", "works": []},
    )
    child_app = create_app(
        child / "collection", child / "institution.sqlite", CHILD_OWNER, "Studio",
    )
    with ExitStack() as cleanup:
        for key, stop in list(child_app.extensions.items()):
            if key.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        child_client = child_app.test_client()
        admin = {
            "Authorization": "Bearer " + CHILD_OWNER,
            "X-CuePorch-Team": "1",
        }
        team_invite = child_client.post(
            "/api/team/invitations",
            headers=admin,
            json={"email": "sam@example.test", "role": "viewer", "send_email": False},
        )
        assert team_invite.status_code == 201, team_invite.get_data(as_text=True)
        joined = child_client.post(
            "/api/team/join",
            headers={"X-CuePorch-Team": "1"},
            json={
                "invitation": team_invite.json["path"].split("#", 1)[1],
                "name": "Sam",
                "password": PASSWORD,
            },
        )
        assert joined.status_code == 201, joined.get_data(as_text=True)
        assert child_client.get("/api/team/account").status_code == 200
        team_cookie = joined.headers["Set-Cookie"].split(";", 1)[0]
        team_name, team_value = team_cookie.split("=", 1)

        with closing(sqlite3.connect(child / "institution.sqlite")) as con:
            accounts = con.execute(
                "SELECT id,email,name,role FROM team_member ORDER BY id"
            ).fetchall()
            sessions = con.execute(
                "SELECT token_hash,member,expires FROM team_session ORDER BY token_hash"
            ).fetchall()

        signed_in = _sign_in(home)
        assert signed_in.status_code == 200
        member = _app(home, OWNER).test_client()
        member.set_cookie("cueporch-org", _cookie(signed_in))
        member.set_cookie(team_name, team_value)
        assert member.get("/api/organization/me").status_code == 200
        workspace_client = child_app.test_client()
        workspace_client.set_cookie("cueporch-org", _cookie(signed_in))
        assert workspace_client.get("/api/team/account").status_code == 401

        assert client.post(
            "/desktop/api/organization/members/" + member_id + "/suspend",
            headers=_headers(OWNER),
        ).status_code == 200
        assert member.get("/api/organization/me").status_code == 401
        assert _sign_in(home).status_code == 401
        assert child_client.get("/api/team/account").status_code == 200
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT COUNT(*) FROM organization_session WHERE member=?", (member_id,)
            ).fetchone()[0] == 0

        assert client.post(
            "/desktop/api/organization/members/" + member_id + "/reactivate",
            headers=_headers(OWNER),
        ).status_code == 200
        assert _sign_in(home).status_code == 200
        signed_in = _sign_in(home)
        member = _app(home, OWNER).test_client()
        member.set_cookie("cueporch-org", _cookie(signed_in))
        assert member.get("/api/organization/me").status_code == 200

        assert client.delete(
            "/desktop/api/organization/members/" + member_id,
            headers=_headers(OWNER),
        ).status_code == 200
        assert member.get("/api/organization/me").status_code == 401
        assert _sign_in(home).status_code == 401
        assert child_client.get("/api/team/account").status_code == 200
        with closing(sqlite3.connect(child / "institution.sqlite")) as con:
            assert con.execute(
                "SELECT id,email,name,role FROM team_member ORDER BY id"
            ).fetchall() == accounts
            assert con.execute(
                "SELECT token_hash,member,expires FROM team_session ORDER BY token_hash"
            ).fetchall() == sessions
        with closing(sqlite3.connect(home / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT COUNT(*) FROM organization_session WHERE member=?", (member_id,)
            ).fetchone()[0] == 0


def test_sign_in_rate_limit_is_per_sign_in_name(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client, _created = _create(home)
    _claim(home, _token(_invite(client, "Sam")))
    for _ in range(12):
        assert _sign_in(home, password="wrong password").status_code == 401
    assert _sign_in(home, password="wrong password").status_code == 429
