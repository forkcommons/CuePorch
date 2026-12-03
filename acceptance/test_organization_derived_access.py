"""One independently revocable access grant derived from an organization link."""

from contextlib import ExitStack, closing
import hashlib
import json
import sqlite3
from uuid import uuid4

from cueporch import dump
import organization

from test_organization_account_link import (
    CHILD_OWNER,
    OWNER,
    _create_organization,
    _enroll,
    _invite_and_claim,
    _link_status,
    _make_member,
    _make_owner,
    _organization_cookie,
    _workspace_app,
)
from test_organization_directory import _app, _headers, _workspace


TEAM = {"X-CuePorch-Team": "1"}
OPERATOR = {"Authorization": "Bearer " + CHILD_OWNER, "X-CuePorch-Team": "1"}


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


def _library_ids(client):
    response = client.get("/api/team/library")
    assert response.status_code == 200, response.get_data(as_text=True)
    return {item["id"] for item in response.json["works"]}


def _link(app, owner, member, org_cookie):
    member.set_cookie("cueporch-org", org_cookie)
    status = _link_status(member)
    proposed = member.post(
        "/api/team/organization-link",
        headers=TEAM,
        json={"revision": status["workspace"]["revision"], "confirm": True},
    )
    assert proposed.status_code == 201, proposed.get_data(as_text=True)
    link = proposed.json["link"]
    approved = owner.post(
        "/api/team/organization-links/" + link["id"] + "/approve",
        headers=TEAM,
        json={"revision": link["revision"], "confirm": True},
    )
    assert approved.status_code == 200, approved.get_data(as_text=True)
    return approved.json["link"]


def _grant_status(client):
    response = client.get("/api/team/organization-grants")
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def _withdraw(client, grant, revision=None):
    return client.post(
        "/api/team/organization-grants/" + grant["id"] + "/withdraw",
        headers=TEAM,
        json={"revision": revision or grant["revision"], "confirm": True},
    )


def _member_action(home, member_id, action):
    client = _app(home, OWNER).test_client()
    response = client.post(
        "/desktop/api/organization/members/" + member_id + "/" + action,
        headers=_headers(OWNER),
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return response


def _remove_member(home, member_id):
    client = _app(home, OWNER).test_client()
    response = client.delete(
        "/desktop/api/organization/members/" + member_id,
        headers=_headers(OWNER),
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return response


def _unenroll(child, identity):
    client = _app(child, CHILD_OWNER).test_client()
    response = client.delete(
        "/desktop/api/organization/workspaces/" + identity["id"],
        headers=_headers(CHILD_OWNER),
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return response


def _fixture(tmp_path):
    home = tmp_path / "primary"
    _workspace(home, "Primary station", OWNER)
    client = _create_organization(home)
    member_id, _ = _invite_and_claim(home, client)
    org_cookie = _organization_cookie(home)
    child = home / "workspaces" / uuid4().hex
    identity = _workspace(child, "Studio", CHILD_OWNER)
    _enroll(home, child, CHILD_OWNER)
    app = _workspace_app(home, child, CHILD_OWNER)
    cleanup = ExitStack()
    for key, stop in list(app.extensions.items()):
        if key.startswith("stop_") and callable(stop):
            cleanup.callback(stop)
    owner = app.test_client()
    owner_join = _make_owner(owner, CHILD_OWNER)
    member = app.test_client()
    member_join = _make_member(member, CHILD_OWNER)
    return dict(
        home=home,
        child=child,
        identity=identity,
        app=app,
        cleanup=cleanup,
        member_id=member_id,
        org_cookie=org_cookie,
        owner=owner,
        owner_join=owner_join,
        member=member,
        member_join=member_join,
    )


def test_owner_grant_and_withdrawal_are_separate_from_independent_access(tmp_path):
    fx = _fixture(tmp_path)
    with fx["cleanup"]:
        owner, member = fx["owner"], fx["member"]
        link = _link(fx["app"], owner, member, fx["org_cookie"])
        derived_work = _add_work(fx["child"], "Private grant target", b"derived")
        independent_work = _add_work(fx["child"], "Independent target", b"independent")

        # The link alone grants nothing, and a non-Owner cannot create the grant.
        assert _library_ids(member) == set()
        assert member.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": link["id"], "work": derived_work, "confirm": True},
        ).status_code == 403
        status = _grant_status(owner)
        assert status["available"] is True
        assert status["owner"] is True
        assert status["links"][0]["member"]["id"] == fx["member_id"]
        assert derived_work in {item["id"] for item in status["works"]}

        # An ordinary team grant remains independently owned by the member.
        shared = owner.put(
            "/api/team/members/" + fx["member_join"].json["id"] + "/works/" + independent_work,
            headers=OPERATOR,
            json={"permission": "view"},
        )
        assert shared.status_code == 204, shared.get_data(as_text=True)
        assert independent_work in _library_ids(member)
        assert derived_work not in _library_ids(member)

        created = owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": link["id"], "work": derived_work, "confirm": True},
        )
        assert created.status_code == 201, created.get_data(as_text=True)
        grant = created.json["grant"]
        assert grant["work"]["id"] == derived_work
        assert _library_ids(member) == {derived_work, independent_work}
        assert member.get("/team/video/" + derived_work).status_code == 200
        assert member.get("/team/video/" + derived_work + "/media").status_code == 200

        # Withdrawal removes only the derived read, not the independent grant,
        # account, role, session or files.
        before = _grant_status(owner)["grants"][0]
        assert before["effective"] is True
        assert before["reason"] == "active"
        assert _withdraw(owner, before, "stale").status_code == 409
        withdrawn = _withdraw(owner, before)
        assert withdrawn.status_code == 204, withdrawn.get_data(as_text=True)
        assert _library_ids(member) == {independent_work}
        assert member.get("/team/video/" + derived_work).status_code == 404
        assert member.get("/team/video/" + derived_work + "/media").status_code == 404
        assert member.get("/team/video/" + independent_work + "/media").status_code == 200
        assert member.get("/api/team/account").json["role"] == "viewer"
        assert (fx["child"] / "collection" / "manifest.json").is_file()
        assert _grant_status(owner)["grants"] == []
        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            events = con.execute(
                "SELECT action,workspace,detail FROM organization_event "
                "WHERE action IN ('access_granted','access_withdrawn') ORDER BY sequence"
            ).fetchall()
        assert events == [
            ("access_granted", fx["identity"]["id"], derived_work),
            ("access_withdrawn", fx["identity"]["id"], derived_work),
        ]


def test_real_suspend_and_unenroll_lifecycle_withdraws_stale_grants(tmp_path):
    fx = _fixture(tmp_path)
    with fx["cleanup"]:
        owner, member = fx["owner"], fx["member"]
        link = _link(fx["app"], owner, member, fx["org_cookie"])
        derived_work = _add_work(fx["child"], "Private grant target", b"derived")
        independent_work = _add_work(fx["child"], "Independent target", b"independent")
        assert owner.put(
            "/api/team/members/" + fx["member_join"].json["id"] + "/works/" + independent_work,
            headers=OPERATOR,
            json={"permission": "view"},
        ).status_code == 204
        created = owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": link["id"], "work": derived_work, "confirm": True},
        )
        assert created.status_code == 201, created.get_data(as_text=True)
        original = created.json["grant"]
        assert original["effective"] is True
        assert original["reason"] == "active"

        def derived_visible():
            return derived_work in _library_ids(member)

        def media_status(uid):
            return member.get("/team/video/" + uid + "/media").status_code

        def only_grant():
            grants = _grant_status(owner)["grants"]
            assert len(grants) == 1
            return grants[0]

        assert derived_visible()
        assert media_status(derived_work) == 200
        assert media_status(independent_work) == 200

        # A real suspension revokes the link. The grant is immediately inert
        # but remains visible so the Owner can withdraw its exact revision.
        _member_action(fx["home"], fx["member_id"], "suspend")
        assert not derived_visible()
        assert media_status(derived_work) == 404
        assert media_status(independent_work) == 200
        assert member.get("/api/team/account").json["role"] == "viewer"
        status = _grant_status(owner)
        assert status["available"] is False
        assert derived_work not in {item["id"] for item in status["works"]}
        stale = only_grant()
        assert stale["id"] == original["id"]
        assert stale["effective"] is False
        assert stale["reason"] == "member_inactive"

        # Reactivation does not restore the revoked link or the inert grant.
        _member_action(fx["home"], fx["member_id"], "reactivate")
        assert not derived_visible()
        status = _grant_status(owner)
        assert status["links"] == []
        assert derived_work not in {item["id"] for item in status["works"]}
        stale = only_grant()
        assert stale["reason"] == "link_inactive"
        assert owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": link["id"], "work": derived_work, "confirm": True},
        ).status_code == 409

        # A fresh link still sees the video reserved until the stale grant is
        # explicitly withdrawn, then the Owner can issue a replacement.
        fresh = _link(fx["app"], owner, member, _organization_cookie(fx["home"]))
        assert fresh["id"] != link["id"]
        status = _grant_status(owner)
        assert [item["id"] for item in status["links"]] == [fresh["id"]]
        assert derived_work not in {item["id"] for item in status["works"]}
        assert owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": fresh["id"], "work": derived_work, "confirm": True},
        ).status_code == 409
        stale = only_grant()
        assert _withdraw(owner, stale).status_code == 204
        assert _grant_status(owner)["grants"] == []
        assert derived_work in {item["id"] for item in _grant_status(owner)["works"]}
        replaced = owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": fresh["id"], "work": derived_work, "confirm": True},
        )
        assert replaced.status_code == 201, replaced.get_data(as_text=True)
        replacement = replaced.json["grant"]
        assert replacement["effective"] is True
        assert replacement["reason"] == "active"
        assert derived_visible()
        assert media_status(derived_work) == 200
        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            rows = dict(con.execute(
                "SELECT id,state FROM organization_derived_access"
            ).fetchall())
        assert rows == {original["id"]: "withdrawn", replacement["id"]: "active"}

        # A real unenrollment revokes the replacement link too. Re-enrollment
        # restores the workspace record, not the link or the inert grant.
        _unenroll(fx["child"], fx["identity"])
        assert not derived_visible()
        assert media_status(derived_work) == 404
        assert media_status(independent_work) == 200
        assert member.get("/api/team/account").json["role"] == "viewer"
        status = _grant_status(owner)
        assert status["available"] is False
        assert derived_work not in {item["id"] for item in status["works"]}
        stale = only_grant()
        assert stale["id"] == replacement["id"]
        assert stale["effective"] is False
        assert stale["reason"] == "workspace_inactive"
        _enroll(fx["home"], fx["child"], CHILD_OWNER)
        assert not derived_visible()
        status = _grant_status(owner)
        assert status["links"] == []
        stale = only_grant()
        assert stale["reason"] == "link_inactive"
        assert _withdraw(owner, stale).status_code == 204
        assert _grant_status(owner)["grants"] == []

        fresh_again = _link(fx["app"], owner, member, _organization_cookie(fx["home"]))
        replacement_again = owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": fresh_again["id"], "work": derived_work, "confirm": True},
        )
        assert replacement_again.status_code == 201, replacement_again.get_data(as_text=True)
        assert replacement_again.json["grant"]["effective"] is True
        assert derived_visible()
        assert media_status(derived_work) == 200
        assert media_status(independent_work) == 200
        assert replacement["id"] not in {
            item["id"] for item in _grant_status(owner)["grants"]
        }


def test_real_unlink_and_removal_leave_stale_grants_withdrawable(tmp_path):
    fx = _fixture(tmp_path)
    with fx["cleanup"]:
        owner, member = fx["owner"], fx["member"]
        link = _link(fx["app"], owner, member, fx["org_cookie"])
        derived_work = _add_work(fx["child"], "Private grant target", b"derived")
        independent_work = _add_work(fx["child"], "Independent target", b"independent")
        assert owner.put(
            "/api/team/members/" + fx["member_join"].json["id"] + "/works/" + independent_work,
            headers=OPERATOR,
            json={"permission": "view"},
        ).status_code == 204
        created = owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": link["id"], "work": derived_work, "confirm": True},
        )
        assert created.status_code == 201, created.get_data(as_text=True)
        replacement = created.json["grant"]

        unlink = member.post(
            "/api/team/organization-links/" + link["id"] + "/unlink",
            headers=TEAM,
            json={"revision": link["revision"], "confirm": True},
        )
        assert unlink.status_code == 204, unlink.get_data(as_text=True)
        assert derived_work not in _library_ids(member)
        assert member.get("/team/video/" + derived_work + "/media").status_code == 404
        assert member.get("/team/video/" + independent_work + "/media").status_code == 200
        status = _grant_status(owner)
        assert status["available"] is False
        assert derived_work not in {item["id"] for item in status["works"]}
        stale = status["grants"][0]
        assert stale["id"] == replacement["id"]
        assert stale["effective"] is False
        assert stale["reason"] == "link_inactive"

        fresh = _link(fx["app"], owner, member, _organization_cookie(fx["home"]))
        assert owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": fresh["id"], "work": derived_work, "confirm": True},
        ).status_code == 409
        assert _withdraw(owner, stale).status_code == 204
        replaced = owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": fresh["id"], "work": derived_work, "confirm": True},
        )
        assert replaced.status_code == 201, replaced.get_data(as_text=True)
        replacement = replaced.json["grant"]
        assert replacement["effective"] is True
        assert derived_work in _library_ids(member)

        # Real member removal ends organization membership and revokes the
        # link. The independent team grant and workspace account remain.
        _remove_member(fx["home"], fx["member_id"])
        assert derived_work not in _library_ids(member)
        assert member.get("/team/video/" + derived_work + "/media").status_code == 404
        assert member.get("/team/video/" + independent_work + "/media").status_code == 200
        assert member.get("/api/team/account").json["role"] == "viewer"
        status = _grant_status(owner)
        assert status["available"] is False
        assert derived_work not in {item["id"] for item in status["works"]}
        stale = status["grants"][0]
        assert stale["id"] == replacement["id"]
        assert stale["effective"] is False
        assert stale["reason"] == "member_inactive"
        assert _withdraw(owner, stale).status_code == 204
        assert _grant_status(owner)["grants"] == []
