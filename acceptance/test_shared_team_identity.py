"""One organization directory, two independent CuePorch workspaces."""

from contextlib import ExitStack
import json
import secrets
import subprocess
from threading import Thread
from urllib.parse import urlsplit

from flask import Flask, abort, render_template_string, request
from lxml import etree
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import import_collection
from installed_simulcast import free_port, tls_certificate
from institution import create_app
from test_team_saml import ISSUER, TEAM, SAML, Toolkit, saml_document, signing_material
from team_workspaces import GROUP_POLICY, OWNER_POLICY


CREW = "crew@station.example"
OBSERVER = "observer@station.example"
DIRECTORY_GROUP = "organization-crew"
PASSWORD = "Synthetic local owner passphrase"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def serve(cleanup, host, port, app, tls):
    server = cleanup.enter_context(make_server(host, port, app, ssl_context=tls))
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    cleanup.callback(worker.join, 5)
    cleanup.callback(server.shutdown)


def workspace(cleanup, monkeypatch, root, host, artwork, tls):
    root.mkdir()
    port = free_port()
    origin = f"https://{host}:{port}"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    source = root / "intake.json"
    title = root.name + " private film"
    source.write_text(json.dumps(dict(institution=root.name, works=[dict(
        title=title, provider="fixture", source_id=root.name, source_url="",
        files=[dict(role="playback", format="mp4", path="../" + artwork.name)],
    )])), encoding="utf-8")
    collection = root / "collection"
    import_collection(source, collection)
    operator = secrets.token_urlsafe(32)
    app = create_app(collection, root / "workspace.sqlite", operator, root.name)
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)
    serve(cleanup, host, port, app, tls)
    work = json.loads((collection / "manifest.json").read_text(encoding="utf-8"))["works"][0]["id"]
    return origin, operator, title, work


def signed_provider(origins, key, certificate, observed):
    app = Flask("organization-fixture")

    @app.get("/authorize")
    def authorize():
        incoming = etree.fromstring(Toolkit.decode_base64_and_inflate(request.args["SAMLRequest"]))
        audiences = {origin + "/team/sso/metadata": origin for origin in origins}
        origin = audiences.get(incoming.find("saml:Issuer", SAML.NSMAP).text)
        if not origin or incoming.get("AssertionConsumerServiceURL") != origin + "/team/sso/acs":
            abort(400)
        callback = origin + "/team/sso/acs"
        state = request.args["RelayState"]
        observed.append((origin, set(request.args), request.headers.get("Cookie"), request.headers.get("Authorization")))
        users = [(email, saml_document(origin, incoming.get("ID"), email, identity, key, certificate))
                 for email, identity in ((CREW, "directory-crew"), (OBSERVER, "directory-observer"))]
        return render_template_string("""
          {% for email, assertion in users %}
          <form method="post" action="{{ callback }}">
            <input type="hidden" name="SAMLResponse" value="{{ assertion }}">
            <input type="hidden" name="RelayState" value="{{ state }}">
            <button>Continue as {{ email }}</button>
          </form>
          {% endfor %}
        """, callback=callback, users=users, state=state)

    return app


def configure_workspace(admin, origin, operator, provider, certificate):
    headers = TEAM | {"Authorization": "Bearer " + operator}
    page = admin.new_page()
    page.goto(origin + "/team/identity")
    page.get_by_label("Installation credential").fill(operator)
    page.get_by_role("button", name="Open single sign-on settings").click()
    expect(page.locator("#teamIdentityStatus")).to_have_text("Single sign-on is off.")
    expect(page.get_by_label("Service provider entity ID and metadata")).to_have_value(origin + "/team/sso/metadata")
    page.get_by_label("Allow team members to sign in with SAML").check()
    page.get_by_label("Identity provider entity ID").fill(ISSUER)
    page.get_by_label("Identity provider sign-in URL").fill(provider + "/authorize")
    page.get_by_label("Identity provider signing certificate").fill(certificate)
    page.get_by_label("Authorized email domains, one per line").fill("station.example")
    page.get_by_label("Require SAML for team members on authorized email domains").check()
    with page.expect_response(lambda response: response.url == origin + "/api/team/identity"
                              and response.request.method == "PUT") as save:
        page.get_by_role("button", name="Save single sign-on settings").click()
    assert save.value.ok, save.value.text()
    page.get_by_role("button", name="Create provisioning token").click()
    expect(page.locator("#teamProvisioningStatus")).to_have_text("Provisioning is enabled.")
    token = page.locator("#newProvisioningToken input").input_value()
    assert token and page.get_by_label("Provisioning base URL").input_value() == origin + "/scim/v2"
    page.close()
    return headers, {"Authorization": "Bearer " + token, "Content-Type": "application/scim+json"}


def provision(api, station, tokens, role):
    origin, _, _, work = station
    local, scim = tokens
    base = origin + "/scim/v2"
    user_ids = {}
    for email, external in ((CREW, "directory-crew"), (OBSERVER, "directory-observer")):
        member = api.post(base + "/Users", headers=scim, data={"userName": email, "externalId": external})
        assert member.status == 201, member.text()
        assert member.json()["externalId"] == external
        user_ids[email] = member.json()["id"]
    group = api.post(base + "/Groups", headers=scim, data={
        "displayName": "Organization crew", "externalId": DIRECTORY_GROUP,
        "members": [{"value": user_ids[CREW]}],
    })
    assert group.status == 201, group.text()
    gid = group.json()["id"]
    folder = api.post(origin + "/api/library/folders", headers=local, data={"name": "Private films", "color": "#22555a"})
    assert folder.ok, folder.text()
    folder_id = folder.json()["id"]
    placement = api.put(origin + "/api/library/placement", headers=local, data={"works": [work], "folder": folder_id})
    assert placement.ok, placement.text()
    groups = api.get(origin + "/api/team/groups", headers=local).json()["groups"]
    row = next(group for group in groups if group["id"] == gid)
    assert row["managed"] and row["members"] == [user_ids[CREW]]
    saved = api.put(origin + "/api/team/groups/" + gid, headers=local,
                    data={"revision": row["revision"], "default_role": role, "folders": [folder_id]})
    assert saved.ok, saved.text()
    return user_ids[CREW], gid


def sign_in(page, provider, email, origin):
    page.get_by_role("link", name="Sign in with your organization").click()
    assert page.url.startswith(provider + "/authorize?")
    page.get_by_role("button", name="Continue as " + email).click()
    expect(page).to_have_url(origin + "/team")


def local_owner(admin, owner, origin, headers, address):
    invited = admin.request.post(origin + "/api/team/invitations", headers=headers,
                                 data={"email": address, "role": "admin"})
    assert invited.status == 201
    joined = owner.request.post(origin + "/api/team/join", headers=TEAM, data={
        "invitation": urlsplit(invited.json()["path"]).fragment, "name": address, "password": PASSWORD,
    })
    assert joined.status == 201
    result = admin.request.put(origin + "/api/team/owner/" + joined.json()["id"], headers=headers,
                               data={"previous": None})
    assert result.status == 204


def test_shared_directory_scoped_switch_and_offboarding(tmp_path, monkeypatch):
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        monkeypatch.setattr(f"institution.{worker}.start", lambda *args, **kwargs: None)
    clip = tmp_path / "film.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=12:d=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True)
    tls = tls_certificate(tmp_path, addresses=("127.0.0.1", "127.0.0.2"))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tls[0]))
    key, certificate = signing_material()
    observed = []
    with ExitStack() as cleanup:
        first = workspace(cleanup, monkeypatch, tmp_path / "Archive", "127.0.0.1", clip, tls)
        second = workspace(cleanup, monkeypatch, tmp_path / "Museum", "127.0.0.2", clip, tls)
        a, b = first[0], second[0]
        monkeypatch.setenv("CUEPORCH_ORGANIZATION_POLICY_ORIGINS", b)
        idp_port = free_port()
        provider = f"https://localhost:{idp_port}"
        serve(cleanup, "127.0.0.1", idp_port, signed_provider((a, b), key, certificate, observed), tls)
        playwright = cleanup.enter_context(sync_playwright())
        browser = cleanup.enter_context(chromium(playwright))
        admin, owner, crew, observer = [cleanup.enter_context(browser.new_context(ignore_https_errors=True))
                                        for _ in range(4)]
        api = admin.request
        for station, address in ((first, "owner-a@station.example"), (second, "owner-b@station.example")):
            local_owner(admin, owner, station[0], TEAM | {"Authorization": "Bearer " + station[1]}, address)
        first_auth = configure_workspace(admin, a, first[1], provider, certificate)
        second_auth = configure_workspace(admin, b, second[1], provider, certificate)
        first_member, first_group = provision(api, first, first_auth, "contributor_plus")
        second_member, _ = provision(api, second, second_auth, "viewer")
        assert first_member != second_member
        for source_auth, destination in ((first_auth, b), (second_auth, a)):
            assert api.get(destination + "/api/library", headers=source_auth[0]).status == 403
            assert api.get(destination + "/scim/v2/Users", headers=source_auth[1]).status == 401
        assert api.post(a + "/api/team/workspace-links", headers=first_auth[0],
                        data={"name": "Invalid", "origin": b + "/team?next=https://elsewhere.example",
                              "groups": [first_group]}).status == 400
        created = api.post(a + "/api/team/workspace-links", headers=first_auth[0],
                           data={"name": "Museum workspace", "origin": b, "groups": [first_group]})
        assert created.status == 201, created.text()

        outsider = observer.new_page()
        outsider.goto(a + "/team")
        sign_in(outsider, provider, OBSERVER, a)
        assert observer.request.get(a + "/api/team/library").json()["workspaces"] == []
        assert observer.request.get(a + f"/team/video/{first[3]}/media").status == 404

        screen = crew.new_page()
        screen.goto(a + "/team")
        sign_in(screen, provider, CREW, a)
        expect(screen.locator("#teamIdentity")).to_contain_text("Contributor Plus")
        screen.get_by_role("link", name="Account security").click()
        link = screen.get_by_role("navigation", name="Switch workspace").get_by_role("link", name="Museum workspace")
        expect(link).to_have_attribute("href", b + "/team")
        expect(outsider.get_by_role("navigation", name="Switch workspace")).to_be_hidden()
        with screen.expect_request(lambda entry: entry.url == b + "/team") as switched:
            link.click()
        headers = switched.value.all_headers()
        assert not {"cookie", "authorization", "referer"} & headers.keys()
        expect(screen).to_have_url(b + "/team")
        assert crew.request.get(b + "/api/team/account").status == 401
        sign_in(screen, provider, CREW, b)
        expect(screen.locator("#teamIdentity")).to_contain_text("Viewer")
        assert crew.request.get(a + "/api/team/account").json()["role"] == "contributor_plus"
        assert crew.request.get(b + "/api/team/account").json()["role"] == "viewer"
        for station in (first, second):
            screen.goto(station[0] + "/team")
            screen.get_by_role("link", name=station[2]).click()
            assert screen.locator("video").evaluate(
                "async video => { video.muted = true; await video.play(); return video.videoWidth; }") == 160
        assert crew.request.get(b + f"/team/video/{first[3]}/media").status == 404
        assert set(origin for origin, _, _, _ in observed) == {a, b}
        assert all(params == {"SAMLRequest", "RelayState"} and cookie is None and auth is None
                   for _, params, cookie, auth in observed)

        # The destination delegates one local group's membership, retaining its own permission policy.
        private_folder = api.post(b + "/api/library/folders", headers=second_auth[0],
                                  data={"name": "Organization material", "color": "#22555a"})
        assert private_folder.ok, private_folder.text()
        folder_id = private_folder.json()["id"]
        placement = api.put(b + "/api/library/placement", headers=second_auth[0],
                            data={"works": [second[3]], "folder": folder_id})
        assert placement.ok, placement.text()
        target_media = b + f"/team/video/{second[3]}/media"
        assert crew.request.get(target_media).status == 404
        local_policy = {"name": "Delegated organization crew", "members": [], "folders": [folder_id],
                        "default_role": "contributor"}
        target = api.post(b + "/api/team/groups", headers=second_auth[0], data=local_policy)
        assert target.status == 201, target.text()
        target_id = target.json()["id"]
        grant_path = OWNER_POLICY + "/grants/" + target_id
        assert crew.request.post(b + grant_path, headers=TEAM, data={"revision": target.json()["revision"]}).status == 403
        target_page = admin.new_page()
        target_page.goto(b + "/team/workspaces")
        target_page.get_by_label("Operator credential").fill(second[1])
        target_page.get_by_role("button", name="Open workspace links").click()
        target_page.get_by_label("Empty local group").select_option(target_id)
        target_page.get_by_role("button", name="Issue destination group grant").click()
        token_field = target_page.get_by_label("Copy the new group grant")
        expect(token_field).to_be_visible()
        expect(token_field).not_to_have_value("")
        token = token_field.input_value()
        secret_header = {"Authorization": "Bearer " + token}
        initial = api.get(b + GROUP_POLICY, headers=secret_header)
        assert initial.ok, initial.status
        assert set(initial.json()) == {"revision", "issuer"}
        assert api.get(b + OWNER_POLICY, headers=secret_header).status == 403
        assert api.get(b + GROUP_POLICY, headers=second_auth[1]).status == 401
        assert api.get(a + GROUP_POLICY, headers=secret_header).status == 401

        source_page = admin.new_page()
        source_page.goto(a + "/team/workspaces")
        source_page.get_by_label("Operator credential").fill(first[1])
        source_page.get_by_role("button", name="Open workspace links").click()
        source_page.get_by_label("Source directory group").select_option(first_group)
        source_page.get_by_label("Destination workspace").select_option(created.json()["id"])
        source_token = source_page.get_by_label("Destination group grant", exact=True)
        source_token.fill(token)
        source_page.get_by_role("button", name="Apply group membership").click()
        expect(source_page.locator("#workspaceGroupPolicyStatus")).to_contain_text("1 matching members assigned")
        expect(source_token).to_have_value("")
        assert crew.request.get(b + "/api/team/account").json()["role"] == "contributor"
        assert crew.request.get(target_media, headers={"Range": "bytes=0-31"}).status == 206
        assert api.put(b + GROUP_POLICY, headers=secret_header, data=initial.json() | {"members": []}).status == 409

        removed = api.patch(a + "/scim/v2/Groups/" + first_group, headers=first_auth[1], data={
            "schemas": [PATCH], "Operations": [{"op": "Replace", "path": "members", "value": []}],
        })
        assert removed.ok, removed.text()
        payload = {"workspace": created.json()["id"], "group": first_group, "token": token}
        resync = api.post(a + OWNER_POLICY + "/apply", headers=first_auth[0], data=payload)
        assert resync.ok and resync.json() == {"applied": 0, "unmatched": 0}, resync.text()
        assert crew.request.get(b + "/api/team/account").json()["role"] == "viewer"
        assert crew.request.get(target_media).status == 404

        restored = api.patch(a + "/scim/v2/Groups/" + first_group, headers=first_auth[1], data={
            "schemas": [PATCH], "Operations": [{"op": "Replace", "path": "members", "value": [{"value": first_member}]}],
        })
        assert restored.ok, restored.text()
        assert api.post(a + OWNER_POLICY + "/apply", headers=first_auth[0], data=payload).json()["applied"] == 1
        assert crew.request.get(b + "/api/team/account").json()["role"] == "contributor"
        target_page.reload()
        target_page.get_by_role("button", name="Revoke grant for Delegated organization crew").click()
        expect(target_page.locator("#workspaceGroupPolicyStatus")).to_contain_text("Group grant revoked")
        assert crew.request.get(b + "/api/team/account").json()["role"] == "viewer"
        assert crew.request.get(target_media).status == 404
        assert api.get(b + GROUP_POLICY, headers=secret_header).status == 401
        assert api.post(a + OWNER_POLICY + "/apply", headers=first_auth[0], data=payload).status == 403

        # The shared directory dispatches the same disable to each independent SCIM app.
        for station, tokens, member in ((first, first_auth, first_member), (second, second_auth, second_member)):
            origin, _, _, work = station
            changed = api.patch(origin + "/scim/v2/Users/" + member, headers=tokens[1], data={
                "schemas": [PATCH], "Operations": [{"op": "Replace", "path": "active", "value": False}],
            })
            assert changed.ok and changed.json()["active"] is False
            assert crew.request.get(origin + "/api/team/account").status == 401
            assert crew.request.get(origin + f"/team/video/{work}/media").status == 401
            if station == first:
                assert crew.request.get(b + "/api/team/account").ok

        for station, address in ((first, "owner-a@station.example"), (second, "owner-b@station.example")):
            origin = station[0]
            screen.goto(origin + "/team")
            screen.get_by_role("link", name="Sign in with your organization").click()
            screen.get_by_role("button", name="Continue as " + CREW).click()
            expect(screen.get_by_role("heading", name="Forbidden")).to_be_visible()
            local = owner.request.post(origin + "/api/team/session", headers=TEAM,
                                       data={"email": address, "password": PASSWORD})
            assert local.ok and local.json()["role"] == "owner"
