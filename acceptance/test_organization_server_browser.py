"""Split-browser organization claim through a TLS reverse proxy fixture."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import http.client
import http.server
import json
import socket
import socketserver
import ssl
import threading

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from playwright.sync_api import expect, sync_playwright
from waitress import create_server

from browser import chromium
from cueporch import dump
import desktop_workspaces
from institution import create_app


TEAM_PASSWORD = "synthetic workspace account password"
MEMBER_PASSWORD = "synthetic organization member password"
NEW_MEMBER_PASSWORD = "new synthetic organization member password"
OPERATOR = "server-browser-owner-00000000000"


def _port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _workspace(home):
    home.mkdir(parents=True, exist_ok=True)
    (home / "collection" / "objects").mkdir(parents=True, exist_ok=True)
    dump(home / "operator.json", {"institution": "Studio", "operator": OPERATOR})
    dump(home / "collection" / "manifest.json",
         {"schema": 1, "institution": "Studio", "works": []})
    identity = desktop_workspaces.workspace_identity(
        home, lambda path, values: path.write_text(json.dumps(values), encoding="utf8"),
        create=True,
    )
    assert identity is not None


def _certificate(directory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "studio.example.test")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("studio.example.test")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert = directory / "proxy.pem"
    cert_key = directory / "proxy.key"
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    cert_key.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    return cert, cert_key


class _Proxy(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    app_port = 0

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        connection = http.client.HTTPConnection("127.0.0.1", self.app_port, timeout=30)
        headers = {
            key: value for key, value in self.headers.items()
            if key.lower() not in ("connection", "proxy-connection")
        }
        connection.request(self.command, self.path, body=body, headers=headers)
        response = connection.getresponse()
        payload = response.read()
        self.send_response(response.status, response.reason)
        for key, value in response.getheaders():
            if key.lower() in ("connection", "transfer-encoding", "content-length"):
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        connection.close()

    do_GET = do_POST = do_DELETE = do_PUT = _forward

    def log_message(self, *args):
        pass


@contextmanager
def _served(app, app_port, proxy_port, cert, cert_key):
    server = create_server(app, host="127.0.0.1", port=app_port)
    threading.Thread(target=server.run, daemon=True).start()
    handler = type("OrganizationProxyHandler", (_ProxyHandler,), {"app_port": app_port})
    proxy = _Proxy(("127.0.0.1", proxy_port), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, cert_key)
    proxy.socket = context.wrap_socket(proxy.socket, server_side=True)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        yield
    finally:
        proxy.shutdown()
        proxy.server_close()
        server.close()


def _owner_session(app, origin):
    client = app.test_client()
    invited = client.post(
        "/api/team/invitations", base_url=origin,
        headers={"Authorization": "Bearer " + OPERATOR, "X-CuePorch-Team": "1"},
        json={"email": "owner@example.test", "role": "admin", "send_email": False},
    )
    assert invited.status_code == 201, invited.get_data(as_text=True)
    joined = client.post(
        "/api/team/join", base_url=origin, headers={"X-CuePorch-Team": "1"},
        json={"invitation": invited.json["path"].split("#", 1)[1],
              "name": "Workspace Owner", "password": TEAM_PASSWORD},
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    promoted = client.put(
        "/api/team/owner/" + joined.json["id"], base_url=origin,
        headers={"Authorization": "Bearer " + OPERATOR, "X-CuePorch-Team": "1"},
        json={"previous": None},
    )
    assert promoted.status_code == 204, promoted.get_data(as_text=True)
    header = joined.headers["Set-Cookie"]
    name, value = header.split(";", 1)[0].split("=", 1)
    return name, value


def _stop(app):
    for key, stop in list(app.extensions.items()):
        if key.startswith("stop_") and callable(stop):
            stop()


def test_split_browser_claims_remote_organization_invitation(tmp_path, monkeypatch):
    home = tmp_path / "server"
    _workspace(home)
    proxy_port = _port()
    origin = f"https://studio.example.test:{proxy_port}"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    app = create_app(
        home / "collection", home / "institution.sqlite", OPERATOR, "Studio",
    )
    cookie_name, cookie_value = _owner_session(app, origin)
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
                    "name": cookie_name, "value": cookie_value, "url": origin,
                    "secure": True, "httpOnly": True, "sameSite": "Lax",
                }])
                page = owner.new_page()
                page.set_default_timeout(20000)
                page.goto(origin + "/team/organization")
                expect(page.locator("#organizationCreate")).to_be_visible()
                page.locator("#organizationCreateForm input[name=name]").fill("North Shore")
                page.get_by_role("button", name="Create organization").click()
                expect(page.locator("#organizationAdmin")).to_be_visible(timeout=20000)
                expect(page.locator("#organizationAdminName")).to_have_text("North Shore")
                page.locator("#organizationInviteForm input[name=name]").fill("Sam")
                page.get_by_role("button", name="Create single-use invitation").click()
                expect(page.locator("#organizationInvitation")).to_be_visible()
                invitation = page.locator("#organizationInvitation input").input_value()
                assert invitation.startswith(origin + "/organization/join#")

                # A clean second browser context has no workspace or organization
                # session and opens the invitation from another device.
                member = browser.new_context(ignore_https_errors=True)
                remote = member.new_page()
                remote.set_default_timeout(20000)
                remote.goto(invitation)
                remote.locator("#joinName").fill("Sam")
                remote.locator("#joinLogin").fill("sam")
                remote.locator("#joinPassword").fill(MEMBER_PASSWORD)
                remote.locator("#joinConfirm").fill(MEMBER_PASSWORD)
                remote.get_by_role("button", name="Claim organization membership").click()
                expect(remote.locator("#joinDone")).to_be_visible()
                expect(remote.locator("#joinOrganization")).to_have_text("North Shore")

                remote.goto(origin + "/organization")
                remote.locator("#organizationLogin").fill("sam")
                remote.locator("#organizationPassword").fill(MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMemberView")).to_be_visible()
                expect(remote.locator("#organizationMemberName")).to_have_text("Sam")
                expect(remote.locator("#organizationMemberOrganization")).to_have_text("North Shore")
                expect(remote.locator("#organizationLinks")).to_have_count(0)

                # The Owner issues and cancels a reset link without ending the
                # member's current organization session.
                page.reload()
                sam = page.locator("#organizationRoster li", has_text="Sam")
                page.once("dialog", lambda dialog: dialog.accept())
                sam.get_by_role("button", name="Reset organization sign-in").click()
                expect(page.locator("#organizationInvitation")).to_be_visible()
                expect(page.locator("#organizationInvitationLabel")).to_have_text(
                    "Organization sign-in reset link"
                )
                expect(page.locator("#organizationAdminMessage")).to_have_text(
                    "Created a single-use organization sign-in reset link for Sam."
                )
                first_reset = page.locator("#organizationInvitation input").input_value()
                assert first_reset.startswith(
                    origin + "/organization/join?setup=1&reset=1#"
                )
                remote.goto(origin + "/organization")
                expect(remote.locator("#organizationMemberView")).to_be_visible()

                page.once("dialog", lambda dialog: dialog.accept())
                sam.get_by_role("button", name="Cancel reset link").click()
                expect(page.locator("#organizationAdminMessage")).to_have_text(
                    "Reset link canceled. The older link no longer works."
                )
                expect(page.locator("#organizationInvitation")).to_be_hidden()
                remote.goto(origin + "/organization")
                expect(remote.locator("#organizationMemberView")).to_be_visible()

                page.once("dialog", lambda dialog: dialog.accept())
                sam.get_by_role("button", name="Reset organization sign-in").click()
                expect(page.locator("#organizationInvitation")).to_be_visible()
                reset_link = page.locator("#organizationInvitation input").input_value()
                assert reset_link != first_reset

                # The member redeems the replacement link. The old credential
                # and the member's existing organization session stop working.
                remote.goto(reset_link)
                expect(remote.locator("#joinHeading")).to_have_text(
                    "Reset organization sign-in"
                )
                expect(remote.locator("#joinNameLabel")).to_be_hidden()
                remote.locator("#joinLogin").fill("sam.new")
                remote.locator("#joinPassword").fill(NEW_MEMBER_PASSWORD)
                remote.locator("#joinConfirm").fill(NEW_MEMBER_PASSWORD)
                remote.get_by_role(
                    "button", name="Save new organization sign-in"
                ).click()
                expect(remote.locator("#joinDone")).to_be_visible()
                expect(remote.locator("#joinDoneText")).to_contain_text(
                    "Every previous organization session for this member was ended."
                )

                remote.goto(origin + "/organization")
                expect(remote.locator("#organizationMemberView")).to_be_hidden()
                remote.locator("#organizationLogin").fill("sam")
                remote.locator("#organizationPassword").fill(MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMessage")).to_have_text(
                    "That sign-in name or password did not match an active organization member."
                )
                remote.locator("#organizationLogin").fill("sam.new")
                remote.locator("#organizationPassword").fill(NEW_MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMemberView")).to_be_visible()
                expect(remote.locator("#organizationMemberLogin")).to_have_text("sam.new")

                page.reload()
                expect(page.locator(
                    "#organizationRoster li", has_text="Sam"
                ).get_by_role("button", name="Cancel reset link")).to_have_count(0)

                remote.get_by_role("button", name="Sign out of the organization").click()
                expect(remote.locator("#organizationMessage")).to_have_text(
                    "Signed out of the organization."
                )

                # The Owner reloads to see the claimed member, suspends Sam,
                # the member signs in and is refused, then reactivation
                # restores eligibility without the old session. Removal hides
                # the roster row and refuses sign-in.
                page.reload()
                sam = page.locator("#organizationRoster li", has_text="Sam")
                page.once("dialog", lambda dialog: dialog.accept())
                sam.get_by_role("button", name="Suspend").click()
                expect(page.locator("#organizationAdminMessage")).to_have_text(
                    "Member suspended."
                )
                remote.goto(origin + "/organization")
                remote.locator("#organizationLogin").fill("sam.new")
                remote.locator("#organizationPassword").fill(NEW_MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMessage")).to_have_text(
                    "That sign-in name or password did not match an active organization member."
                )

                page.once("dialog", lambda dialog: dialog.accept())
                sam.get_by_role("button", name="Reactivate").click()
                expect(page.locator("#organizationAdminMessage")).to_have_text(
                    "Member reactivated."
                )
                remote.locator("#organizationLogin").fill("sam.new")
                remote.locator("#organizationPassword").fill(NEW_MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMemberView")).to_be_visible()
                remote.get_by_role("button", name="Sign out of the organization").click()

                page.once("dialog", lambda dialog: dialog.accept())
                sam.get_by_role("button", name="Remove").click()
                expect(page.locator("#organizationAdminMessage")).to_have_text(
                    "Member removed from the roster. Their workspace accounts and work are unchanged."
                )
                expect(page.locator("#organizationRoster li", has_text="Sam")).to_have_count(0)
                remote.goto(origin + "/organization")
                remote.locator("#organizationLogin").fill("sam.new")
                remote.locator("#organizationPassword").fill(NEW_MEMBER_PASSWORD)
                remote.get_by_role("button", name="Sign in to the organization").click()
                expect(remote.locator("#organizationMessage")).to_have_text(
                    "That sign-in name or password did not match an active organization member."
                )

                forbidden = member.new_page()
                response = forbidden.goto(origin + "/team/organization")
                assert response is not None and response.status in (401, 403)
                browser.close()
    finally:
        _stop(app)
