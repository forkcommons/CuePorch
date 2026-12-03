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
from test_organization_directory import _workspace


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


def test_unlink_suspension_and_unenrollment_deny_only_derived_access(tmp_path):
    fx = _fixture(tmp_path)
    with fx["cleanup"]:
        owner, member = fx["owner"], fx["member"]
        link = _link(fx["app"], owner, member, fx["org_cookie"])
        derived_work = _add_work(fx["child"], "Private grant target", b"derived")
        independent_work = _add_work(fx["child"], "Independent target", b"independent")
        public_work = _add_work(fx["child"], "Public target", b"public")
        with closing(sqlite3.connect(fx["child"] / "institution.sqlite")) as con:
            con.execute(
                "INSERT INTO library_privacy(work,settings,revision) VALUES(?,?,?)",
                (public_work, json.dumps({
                    "visibility": "public", "embed": "disabled", "domains": [], "download": False,
                }), "public-revision"),
            )
            con.commit()
        assert owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": link["id"], "work": public_work, "confirm": True},
        ).status_code == 409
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

        def derived_visible():
            return derived_work in _library_ids(member)

        def media_status(uid):
            return member.get("/team/video/" + uid + "/media").status_code

        assert derived_visible()
        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            con.execute("UPDATE organization_member SET state='suspended' WHERE id=?", (fx["member_id"],))
            con.commit()
        assert not derived_visible()
        assert media_status(derived_work) == 404
        assert media_status(independent_work) == 200
        assert member.get("/api/team/account").json["role"] == "viewer"
        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            con.execute("UPDATE organization_member SET state='active' WHERE id=?", (fx["member_id"],))
            con.commit()
        assert derived_visible()

        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            con.execute(
                "UPDATE organization_workspace SET state='unenrolled' WHERE workspace=?",
                (fx["identity"]["id"],),
            )
            con.commit()
        assert not derived_visible()
        assert media_status(derived_work) == 404
        assert media_status(independent_work) == 200
        assert member.get("/api/team/account").status_code == 200
        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            con.execute(
                "UPDATE organization_workspace SET state='active' WHERE workspace=?",
                (fx["identity"]["id"],),
            )
            con.commit()
        assert derived_visible()

        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            con.execute("UPDATE organization_member SET state='removed' WHERE id=?", (fx["member_id"],))
            con.commit()
        assert not derived_visible()
        assert media_status(derived_work) == 404
        assert media_status(independent_work) == 200
        assert member.get("/api/team/account").status_code == 200
        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            con.execute("UPDATE organization_member SET state='active' WHERE id=?", (fx["member_id"],))
            con.commit()
        assert derived_visible()

        # Unlinking keeps the independent grant and session, and leaves the
        # derived row inert because its link is no longer active.
        unlink = member.post(
            "/api/team/organization-links/" + link["id"] + "/unlink",
            headers=TEAM,
            json={"revision": link["revision"], "confirm": True},
        )
        assert unlink.status_code == 204, unlink.get_data(as_text=True)
        assert not derived_visible()
        assert media_status(derived_work) == 404
        assert media_status(independent_work) == 200
        assert member.get("/api/team/account").json["role"] == "viewer"
        assert _grant_status(owner)["available"] is False
        assert owner.post(
            "/api/team/organization-grants",
            headers=TEAM,
            json={"link": link["id"], "work": derived_work, "confirm": True},
        ).status_code == 409
        with closing(sqlite3.connect(fx["home"] / organization.DATABASE)) as con:
            assert con.execute(
                "SELECT state FROM organization_derived_access WHERE work=?",
                (derived_work,),
            ).fetchone()[0] == "active"
