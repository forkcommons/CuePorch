"""Optional real Keycloak SAML interoperability check against an isolated workspace.

With the browser acceptance dependencies, FFmpeg, and local Docker available:

    docker pull quay.io/keycloak/keycloak:26.6.4
    CUEPORCH_TEST_KEYCLOAK=1 python -m pytest -q acceptance/test_keycloak_saml.py

For Windows with Docker in WSL, set CUEPORCH_KEYCLOAK_WSL to the distribution
name and use the same opt-in flag in PowerShell. Pull into that Docker cache.
For signed SOAP logout, also set CUEPORCH_TEST_KEYCLOAK_SLO=1 and run the
test inside the Linux host with Docker host networking and local Chromium.
"""

from base64 import b64encode
from contextlib import ExitStack, contextmanager
import json
import os
import secrets
import subprocess
from threading import Thread
from time import monotonic, sleep
from urllib.parse import urlsplit
from xml.etree import ElementTree

from playwright.sync_api import expect, sync_playwright
import pytest
import requests
from werkzeug.serving import make_server

from browser import chromium
from cueporch import import_collection
from installed_simulcast import free_port, tls_certificate
from institution import create_app


IMAGE = "quay.io/keycloak/keycloak:26.6.4@sha256:0aae0de7fca85525f727d3354df17896092de8bb26ae4c12d89c77e5df8cbce4"
REALM = "cueporch-test"
MD = "{urn:oasis:names:tc:SAML:2.0:metadata}"
DS = "{http://www.w3.org/2000/09/xmldsig#}"


@contextmanager
def keycloak(root, tls, *, host_network=False):
    distro = os.getenv("CUEPORCH_KEYCLOAK_WSL")
    docker = (["wsl", "-d", distro, "--"] if distro else []) + ["docker"]
    name = "cueporch-saml-" + secrets.token_hex(6)
    port = free_port()
    origin = f"https://127.0.0.1:{port}"
    password = secrets.token_urlsafe(32)
    # Feed disposable secrets over stdin. The test realm and TLS material in
    # the container are in memory and the container is removed on exit.
    start = """\
IFS= read -r KC_BOOTSTRAP_ADMIN_PASSWORD
export KC_BOOTSTRAP_ADMIN_PASSWORD KC_BOOTSTRAP_ADMIN_USERNAME=acceptance-admin
IFS= read -r tls_certificate
IFS= read -r tls_key
printf '%s' "$tls_certificate" | base64 -d > /tmp/certificate.pem
printf '%s' "$tls_key" | base64 -d > /tmp/key.pem
exec /opt/keycloak/bin/kc.sh start-dev --hostname "$1" --https-port "$2" --http-port "$3" --http-host "$4" --https-certificate-file=/tmp/certificate.pem --https-certificate-key-file=/tmp/key.pem --truststore-paths=/tmp/certificate.pem
"""
    bootstrap = root / "keycloak-bootstrap.sh"
    bootstrap.write_text(start, encoding="utf-8", newline="\n")
    script = subprocess.check_output(
        ["wsl", "-d", distro, "--", "wslpath", "-a", bootstrap.as_posix()], text=True,
    ).strip() if distro else str(bootstrap)
    with (root / "keycloak.log").open("w+b") as log:
        process = subprocess.Popen(
            [*docker, "run", "--pull=never", "--rm", "-i", "--name", name,
             *(["--network", "host"] if host_network else ["-p", f"127.0.0.1:{port}:8443"]),
             "--memory", "1536m", "--tmpfs", "/tmp:rw,uid=1000,gid=0",
             "--tmpfs", "/opt/keycloak/data:rw,uid=1000,gid=0", "--entrypoint", "/bin/bash",
             "--mount", f"type=bind,source={script},target=/tmp/keycloak-bootstrap.sh,readonly",
             IMAGE, "-e", "/tmp/keycloak-bootstrap.sh", origin, str(port if host_network else 8443),
             str(free_port() if host_network else 8080), "127.0.0.1" if host_network else "0.0.0.0"],
            stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            process.stdin.write(b"\n".join([password.encode(), *(b64encode(item.read_bytes()) for item in tls)]) + b"\n")
            process.stdin.close()
            ready = origin + "/realms/master/.well-known/openid-configuration"
            deadline = monotonic() + 90
            while monotonic() < deadline and process.poll() is None:
                try:
                    if requests.get(ready, verify=str(tls[0]), timeout=2).ok:
                        break
                except requests.ConnectionError:
                    pass
                sleep(1)
            else:
                log.seek(0)
                pytest.fail("Keycloak did not start:\n" + log.read().decode(errors="replace")[-4000:])
            with requests.Session() as api:
                api.verify = str(tls[0])
                token = api.post(origin + "/realms/master/protocol/openid-connect/token", timeout=10, data={
                    "grant_type": "password", "client_id": "admin-cli", "username": "acceptance-admin", "password": password,
                })
                token.raise_for_status()
                api.headers.update(Authorization="Bearer " + token.json()["access_token"])
                yield origin, api
        finally:
            subprocess.run([*docker, "rm", "-f", name], timeout=20, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False)
            process.wait(timeout=20)


def configure_realm(idp, api, entity, acs, logout_url=None):
    def mapper(name, mapper_id, **config):
        return dict(name=name, protocol="saml", protocolMapper=mapper_id, config=config)

    password = secrets.token_urlsafe(32)
    group_name = "Programming"
    result = api.post(idp + "/admin/realms", timeout=10, json={
        "realm": REALM, "enabled": True, "groups": [{"name": group_name}],
        "users": [{"username": "station-crew", "email": "crew@station.example", "emailVerified": True,
                   "firstName": "Test", "lastName": "Crew", "enabled": True, "groups": ["/" + group_name],
                   "credentials": [{"type": "password", "value": password, "temporary": False}]}],
        "clients": [{"clientId": entity, "protocol": "saml", "enabled": True, "redirectUris": [acs],
                     "attributes": {"saml_assertion_consumer_url_post": acs, "saml.force.post.binding": "true",
                                    "saml.client.signature": "false", "saml.server.signature": "true",
                                    "saml.assertion.signature": "true", "saml.signature.algorithm": "RSA_SHA256",
                                    "saml.authnstatement": "true",
                                    **({"saml_single_logout_service_url_soap": logout_url} if logout_url else {}),
                                    "saml.force.name.id.format": "true", "saml_name_id_format": "persistent"},
                     "protocolMappers": [
                         mapper("Email", "saml-user-property-mapper",
                                **{"user.attribute": "email", "attribute.name": "email", "attribute.nameformat": "Basic"}),
                         mapper("Groups", "saml-group-membership-mapper",
                                **{"attribute.name": "groups", "attribute.nameformat": "Basic",
                                   "single": "true", "full.path": "false"}),
                     ]}],
    })
    result.raise_for_status()
    realm = idp + "/realms/" + REALM
    metadata = api.get(realm + "/protocol/saml/descriptor", timeout=10)
    metadata.raise_for_status()
    descriptor = ElementTree.fromstring(metadata.content)
    certificate = descriptor.findtext(f".//{MD}KeyDescriptor[@use='signing']//{DS}X509Certificate")
    login = next(item.get("Location") for item in descriptor.iter(MD + "SingleSignOnService")
                 if item.get("Binding").endswith(":HTTP-Redirect"))
    return descriptor.get("entityID"), login, f"-----BEGIN CERTIFICATE-----\n{certificate}\n-----END CERTIFICATE-----", password


@pytest.mark.skipif(os.getenv("CUEPORCH_TEST_KEYCLOAK") != "1", reason="requires the pinned local Keycloak image")
def test_keycloak_workspace_group_and_revocation(tmp_path, monkeypatch):
    port = free_port()
    signed_logout = os.getenv("CUEPORCH_TEST_KEYCLOAK_SLO") == "1"
    origin = f"https://{'127.0.0.1' if signed_logout else 'localhost'}:{port}"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=8:d=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True)
    intake, collection = tmp_path / "intake.json", tmp_path / "collection"
    intake.write_text(json.dumps(dict(institution="station", works=[dict(title="Station film", provider="fixture",
                      source_id="film", source_url="", files=[dict(role="playback", format="mp4", path=clip.name)])])),
                      encoding="utf-8")
    import_collection(intake, collection)
    work = json.loads((collection / "manifest.json").read_text(encoding="utf-8"))["works"][0]["id"]
    with ExitStack() as stack:
        tls = tls_certificate(tmp_path)
        for artifact in tls:
            stack.callback(artifact.unlink)
        app = create_app(collection, tmp_path / "station.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        server = stack.enter_context(make_server("127.0.0.1", port, app, ssl_context=tls))
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        stack.callback(worker.join, 5)
        stack.callback(server.shutdown)
        idp, api = stack.enter_context(keycloak(tmp_path, tls, host_network=signed_logout))
        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(chromium(playwright))
        admin, member, refreshed = [stack.enter_context(browser.new_context(ignore_https_errors=True)) for _ in range(3)]
        setup = admin.new_page()
        setup.goto(origin + "/team/identity")
        setup.get_by_label("Installation credential").fill(operator)
        setup.get_by_role("button", name="Open single sign-on settings").click()
        entity = setup.get_by_label("Service provider entity ID and metadata").input_value()
        acs = setup.get_by_label("Assertion consumer URL").input_value()
        logout = setup.get_by_label("SOAP single logout URL").input_value() if signed_logout else None
        issuer, login, certificate, password = configure_realm(idp, api, entity, acs, logout_url=logout)
        setup.get_by_label("Allow team members to sign in with SAML").check()
        setup.get_by_label("Identity provider entity ID").fill(issuer)
        setup.get_by_label("Identity provider sign-in URL").fill(login)
        setup.get_by_label("Identity provider signing certificate").fill(certificate)
        setup.get_by_label("Authorized email domains, one per line", exact=True).fill("station.example")
        setup.get_by_label("Create accounts for new members", exact=False).check()
        setup.get_by_label("Synchronize groups from signed SAML assertions").check()
        if signed_logout:
            setup.get_by_label("Accept signed SOAP logout from the identity provider").check()
        save = setup.get_by_role("button", name="Save single sign-on settings")
        save.click()
        status = setup.locator("#teamIdentityStatus")
        expect(status).to_have_text("Single sign-on is enabled.")

        def sign_in(context):
            page = context.new_page()
            page.goto(origin + "/team")
            page.get_by_role("link", name="Sign in with your organization").click()
            username = page.locator("#username")
            expect(username).to_be_visible()
            assert urlsplit(page.url)._replace(query="", fragment="").geturl() == login
            username.fill("station-crew")
            page.locator("#password").fill(password)
            with page.expect_response(lambda response: response.url == acs) as callback:
                page.locator("#kc-login").click()
            assert callback.value.status == 303
            expect(page).to_have_url(origin + "/team")

        sign_in(member)
        account = origin + "/api/team/account"
        media = origin + f"/team/video/{work}/media"
        groups = origin + "/api/team/groups"
        assert member.request.get(account).json()["role"] == "viewer"
        assert member.request.get(media).status == 404
        assert member.request.get(origin + "/api/team/identity", headers={"Authorization": "Bearer team-session"}).status == 403
        group, = admin.request.get(groups, headers=auth).json()["groups"]
        assert group["managed"] and group["name"] == "Programming"
        folder = admin.request.post(origin + "/api/library/folders", headers=auth,
                                    data={"name": "Station work", "color": "#22555a"})
        assert folder.ok
        folder_id = folder.json()["id"]
        assert admin.request.put(origin + "/api/library/placement", headers=auth,
                                 data={"works": [work], "folder": folder_id}).ok
        assert admin.request.put(groups + "/" + group["id"], headers=auth,
                                 data=dict(group, default_role="contributor_plus", folders=[folder_id])).ok
        assert member.request.get(account).json()["role"] == "contributor_plus"
        assert member.request.get(media).body() == clip.read_bytes()

        admin_realm = idp + "/admin/realms/" + REALM
        users = api.get(admin_realm + "/users", params={"username": "station-crew", "exact": "true"}, timeout=10)
        idp_groups = api.get(admin_realm + "/groups", timeout=10)
        users.raise_for_status()
        idp_groups.raise_for_status()
        user, = users.json()
        idp_group, = idp_groups.json()
        if signed_logout:
            sessions = api.get(admin_realm + f"/users/{user['id']}/sessions", timeout=10)
            sessions.raise_for_status()
            first_session, = sessions.json()
        api.delete(admin_realm + f"/users/{user['id']}/groups/{idp_group['id']}", timeout=10).raise_for_status()
        sign_in(refreshed)
        for context in (member, refreshed):
            assert context.request.get(account).json()["role"] == "viewer"
            assert context.request.get(media).status == 404
        if signed_logout:
            with browser.new_context(ignore_https_errors=True) as local:
                invitation = admin.request.post(origin + "/api/team/invitations", headers=auth,
                                                 data={"email": "local@station.example", "role": "viewer"})
                assert invitation.ok
                joined = local.request.post(origin + "/api/team/join", headers={"X-CuePorch-Team": "1"}, data={
                    "invitation": invitation.json()["path"].split("#", 1)[1], "name": "Local member",
                    "password": secrets.token_urlsafe(32),
                })
                assert joined.status == 201
                metadata = ElementTree.fromstring(admin.request.get(entity).body())
                service = metadata.find(f".//{MD}SingleLogoutService")
                assert service.get("Location") == logout and service.get("Binding").endswith(":SOAP")
                response = api.delete(admin_realm + f"/sessions/{first_session['id']}", timeout=10)
                response.raise_for_status()
                assert member.request.get(account).status == 401
                assert refreshed.request.get(account).ok and local.request.get(account).ok
        setup.get_by_label("Allow team members to sign in with SAML").uncheck()
        save.click()
        expect(status).to_have_text("Single sign-on is off.")
        for context in (member, refreshed):
            assert context.request.get(account).status == 401
