"""Exercise a second real SAML provider over local TLS and Chromium."""

from base64 import b64decode, b64encode
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import secrets
import subprocess
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from flask import Flask, Response, request
from playwright.sync_api import expect, sync_playwright
import pytest
import requests
from werkzeug.serving import make_server

from browser import chromium
from cueporch import import_collection
from installed_simulcast import free_port, tls_certificate, wait_until
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from test_keycloak_saml import DS, MD


POST = "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"
ASSERTION = "{urn:oasis:names:tc:SAML:2.0:assertion}"
NAME_ID = "urn:oasis:names:tc:SAML:1.1:nameid-format:unspecified"
EMAIL = "crew@station.example"
GROUP = "Programming"


def php_config(path, variable, value, *, extend_default=None):
    encoded = b64encode(json.dumps(value).encode()).decode()
    merge = ""
    if extend_default:
        default_path = b64encode(extend_default.as_posix().encode()).decode()
        merge = f"require base64_decode('{default_path}');\n"
    new = f"json_decode(base64_decode('{encoded}'), true, 512, JSON_THROW_ON_ERROR)"
    assigned = f"array_replace(${variable}, {new})" if extend_default else new
    path.write_text(f"<?php\n{merge}${variable} = {assigned};\n", encoding="utf8")


def serve_provider(stack, root, provider, php, tls, entity, acs, password):
    config, private_port, public_port = root / "idp", free_port(), free_port()
    config.mkdir()
    origin = f"https://127.0.0.1:{public_port}"
    issuer = origin + "/station-idp"
    for name in ("cache", "sessions", "cert"):
        (config / name).mkdir()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "CuePorch test IdP")])
    now = datetime.now(UTC)
    certificate = (x509.CertificateBuilder().issuer_name(name).subject_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
                   .not_valid_after(now + timedelta(hours=1)).sign(key, hashes.SHA256()))
    (config / "cert/idp.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (config / "cert/idp.crt").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    php_config(config / "config.php", "config", {
        "baseurlpath": origin + "/", "enable.saml20-idp": True, "secretsalt": secrets.token_hex(32),
        "auth.adminpassword": secrets.token_urlsafe(32), "module.enable": {"exampleauth": True},
        "cachedir": (config / "cache").as_posix(), "certdir": (config / "cert").as_posix(),
        "metadata.sources": [{"type": "flatfile", "directory": config.as_posix()}],
        "session.phpsession.savepath": (config / "sessions").as_posix(),
        "session.cookie.secure": True, "trusted.url.domains": ["127.0.0.1", "localhost"],
    }, extend_default=provider / "config/config.php.dist")
    php_config(config / "saml20-idp-hosted.php", "metadata", {issuer: {
        "host": "__DEFAULT__", "privatekey": "idp.key", "certificate": "idp.crt", "auth": "station-members",
        "NameIDFormat": NAME_ID,
        "authproc": {"10": {"class": "saml:AttributeNameID", "Format": NAME_ID, "identifyingAttribute": "uid"}},
    }})
    php_config(config / "saml20-sp-remote.php", "metadata", {entity: {
        "AssertionConsumerService": [{"Binding": POST, "Location": acs, "index": 0}],
        "NameIDFormat": NAME_ID, "ForceAuthn": True, "saml20.sign.assertion": True,
    }})

    def set_account(active, groups):
        crew = {"uid": ["station-crew"], "email": [EMAIL], "groups": groups,
                "firstName": ["Station"], "lastName": ["Crew"]}
        users = {f"station-crew:{password}": crew} if active else {}
        php_config(config / "authsources.php", "config", {"station-members": {
            "0": "exampleauth:UserPass", "users": users,
        }})

    set_account(True, [GROUP])
    log = stack.enter_context((root / "simplesamlphp.log").open("w+b"))
    extensions = []
    if os.name == "nt":
        extensions = ["-d", f"extension_dir={Path(php).parent / 'ext'}"]
        for extension in ("mbstring", "openssl", "sodium"):
            extensions.extend(("-d", f"extension={extension}"))
    process = stack.enter_context(subprocess.Popen(
        [php, *extensions, "-d", "display_errors=0", "-d", "log_errors=1", "-d", "opcache.enable=0",
         "-S", f"127.0.0.1:{private_port}", "-t", str(provider / "public")],
        env=dict(os.environ, SIMPLESAMLPHP_CONFIG_DIR=str(config)), stdout=log, stderr=subprocess.STDOUT,
    ))
    stack.callback(process.wait, 8)
    stack.callback(process.terminate)
    proxy = Flask("isolated-simplesamlphp-upstream")

    @proxy.route("/", defaults={"path": ""}, methods=("GET", "POST"))
    @proxy.route("/<path:path>", methods=("GET", "POST"))
    def forward(path):
        upstream = f"http://127.0.0.1:{private_port}/{path}"
        headers = {key: request.headers[key] for key in ("Host", "Cookie", "Content-Type") if key in request.headers}
        with requests.Session() as session:
            session.trust_env = False
            response = session.request(request.method, upstream, params=request.args,
                                       headers=headers, data=request.get_data(), allow_redirects=False, timeout=20)
        outgoing = Response(response.content, status=response.status_code)
        for name in ("Content-Type", "Set-Cookie", "Location", "Cache-Control"):
            for value in response.raw.headers.getlist(name):
                if name != "Set-Cookie":
                    outgoing.headers.pop(name, None)
                outgoing.headers.add(name, value)
        return outgoing

    server = make_server("127.0.0.1", public_port, proxy, threaded=True, ssl_context=tls, request_handler=QuietHandler)
    stack.enter_context(service_worker(server))
    location = origin + "/saml2/idp/metadata.php"

    def descriptor():
        if process.poll() is not None:
            log.seek(0)
            pytest.fail(log.read().decode(errors="replace")[-3000:])
        try:
            response = requests.get(location, verify=str(tls[0]), allow_redirects=False, timeout=22)
        except requests.RequestException:
            return None
        return response.content if response.ok and response.content.startswith(b"<?xml") else None

    def diagnostic():
        log.seek(0)
        return log.read().decode(errors="replace")[-3000:]

    wait_until(descriptor, 25, diagnostic)
    xml = ElementTree.fromstring(descriptor())
    assert xml.get("entityID") == issuer
    cert = xml.findtext(f".//{MD}KeyDescriptor[@use='signing']//{DS}X509Certificate")
    if cert is None:
        cert = xml.findtext(f".//{MD}KeyDescriptor//{DS}X509Certificate")
    login = next(item.get("Location") for item in xml.iter(MD + "SingleSignOnService")
                 if item.get("Binding").endswith(":HTTP-Redirect"))
    return issuer, login, f"-----BEGIN CERTIFICATE-----\n{cert}\n-----END CERTIFICATE-----", set_account


@pytest.mark.skipif(not os.getenv("CUEPORCH_TEST_SIMPLESAMLPHP"), reason="requires the isolated SimpleSAMLphp distribution")
def test_simplesamlphp_workspace_group_revocation_and_sign_out(tmp_path, monkeypatch, record_property):
    provider = Path(os.environ["CUEPORCH_TEST_SIMPLESAMLPHP"]).resolve()
    php = os.getenv("CUEPORCH_TEST_PHP", "php")
    port = free_port()
    origin = f"https://localhost:{port}"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    operator, password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    auth = {"Authorization": f"Bearer {operator}", "X-CuePorch-Team": "1"}
    clip, intake, collection = (tmp_path / name for name in ("clip.mp4", "intake.json", "collection"))
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=8:d=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=15)
    intake.write_text(json.dumps({"institution": "station", "works": [{"title": "Station film",
                                  "provider": "fixture", "source_id": "film", "source_url": "",
                                  "files": [{"role": "playback", "format": "mp4", "path": clip.name}]}]}), encoding="utf8")
    import_collection(intake, collection)
    work = json.loads((collection / "manifest.json").read_text(encoding="utf8"))["works"][0]["id"]
    with ExitStack() as stack:
        tls = tls_certificate(tmp_path)
        app = create_app(collection, tmp_path / "station.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        server = make_server("127.0.0.1", port, app, threaded=True, ssl_context=tls, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        browser = stack.enter_context(chromium(stack.enter_context(sync_playwright())))
        admin, member, refreshed, denied = [
            stack.enter_context(browser.new_context(ignore_https_errors=True)) for _ in range(4)
        ]
        setup = admin.new_page()
        setup.goto(origin + "/team/identity")
        setup.get_by_label("Installation credential").fill(operator)
        setup.get_by_role("button", name="Open single sign-on settings").click()
        entity = setup.get_by_label("Service provider entity ID and metadata").input_value()
        acs = setup.get_by_label("Assertion consumer URL").input_value()
        issuer, login, certificate, set_account = serve_provider(stack, tmp_path, provider, php, tls, entity, acs, password)
        setup.get_by_label("Allow team members to sign in with SAML").check()
        setup.get_by_label("Identity provider entity ID").fill(issuer)
        setup.get_by_label("Identity provider sign-in URL").fill(login)
        setup.get_by_label("Identity provider signing certificate").fill(certificate)
        setup.get_by_label("Authorized email domains, one per line", exact=True).fill("station.example")
        setup.get_by_label("Create accounts for new members", exact=False).check()
        setup.get_by_label("Synchronize groups from signed SAML assertions").check()
        setup.get_by_role("button", name="Save single sign-on settings").click()
        expect(setup.locator("#teamIdentityStatus")).to_have_text("Single sign-on is enabled.")

        def authenticate(context, active=True, expected_groups=None):
            page = context.new_page()
            page.goto(origin + "/team")
            page.get_by_role("link", name="Sign in with your organization").click()
            user = page.locator("#username")
            expect(user).to_be_visible()
            assert urlsplit(page.url).netloc == urlsplit(login).netloc
            user.fill("station-crew")
            page.locator("#password").fill(password)
            submit = page.locator("form").filter(has=user).locator("button[type=submit], input[type=submit]")
            if active:
                with page.expect_response(lambda response: response.url == acs) as callback:
                    submit.click()
                assert callback.value.status == 303
                payload = parse_qs(callback.value.request.post_data)["SAMLResponse"][0]
                document = ElementTree.fromstring(b64decode(payload))
                attributes = document.findall(f".//{ASSERTION}Attribute[@Name='groups']/{ASSERTION}AttributeValue")
                assert [attribute.text for attribute in attributes] == expected_groups
                expect(page).to_have_url(origin + "/team")
            else:
                submit.click()
                expect(page.get_by_text("Incorrect username or password", exact=False)).to_be_visible()
            return page

        member_page = authenticate(member, expected_groups=[GROUP])
        account = origin + "/api/team/account"
        media = origin + f"/team/video/{work}/media"
        groups = origin + "/api/team/groups"
        uid = member.request.get(account).json()["id"]
        assert member.request.get(account).json()["role"] == "viewer"
        assert member.request.get(media).status == 404
        group, = admin.request.get(groups, headers=auth).json()["groups"]
        assert group["managed"] and group["name"] == GROUP
        folder = admin.request.post(origin + "/api/library/folders", headers=auth,
                                    data={"name": "Station work", "color": "#22555a"})
        assert folder.ok
        folder_id = folder.json()["id"]
        assert admin.request.put(origin + "/api/library/placement", headers=auth,
                                 data={"works": [work], "folder": folder_id}).ok
        assert admin.request.put(groups + "/" + group["id"], headers=auth,
                                 data=dict(group, default_role="contributor_plus", folders=[folder_id])).ok
        assert member.request.get(media).body() == clip.read_bytes()
        set_account(True, [])
        authenticate(refreshed, expected_groups=[])
        for context in (member, refreshed):
            assert context.request.get(account).json()["role"] == "viewer"
            assert context.request.get(media).status == 404
        member_page.get_by_role("button", name="Sign out").click()
        expect(member_page.get_by_role("link", name="Sign in with your organization")).to_be_visible()
        assert member.request.get(account).status == 401 and refreshed.request.get(account).ok

        set_account(False, [])
        authenticate(denied, active=False)
        assert denied.request.get(account).status == 401
        removed = admin.request.delete(origin + f"/api/team/members/{uid}", headers=auth, data={})
        assert removed.status == 204, removed.text()
        assert refreshed.request.get(account).status == 401
        assert refreshed.request.get(media).status in (401, 403, 404)
        record_property("identity_provider", "SimpleSAMLphp 2.4.13")
        record_property("verified", "signed SAML sign-in, managed groups and protected media, group withdrawal, "
                                    "workspace browser logout, provider login deactivation and workspace session revocation")
