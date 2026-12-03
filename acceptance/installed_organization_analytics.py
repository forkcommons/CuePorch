"""Exercise a packaged organization dashboard against controlled HTTPS workspaces."""

from contextlib import contextmanager
import csv
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from secrets import token_urlsafe
import ssl
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import expect
import requests

from installed_simulcast import tls_certificate
from test_webinar_email import service_worker


WORKSPACES = "/api/operator/live-api/reporting-workspaces"
REPORT = "/api/v1/live-analytics/organization"
PRIVATE_VALUE = "private-attendee@example.invalid"


class AggregateEndpoint(BaseHTTPRequestHandler):
    def do_GET(self):
        target = urlsplit(self.path)
        period = parse_qs(target.query)
        authorized = self.headers.get("Authorization") == "Bearer " + self.server.grant
        if not authorized or not self.server.active:
            self.send_error(403)
            return
        if target.path != "/api/v1/live-analytics/workspace" or set(period) != {"from", "to"}:
            self.send_error(404)
            return
        content = json.dumps({
            "from": period["from"][0], "to": period["to"][0], "attendee": PRIVATE_VALUE,
            "metrics": {
                "live": {"loads": 3, "plays": 2, "watched_ms": 5500, "email": PRIVATE_VALUE},
                "replay": {"loads": 1, "plays": 1, "watched_ms": 2000},
            },
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


@contextmanager
def reporting_workspace(root):
    certificate, key = tls_certificate(root)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    remote = ThreadingHTTPServer(("127.0.0.1", 0), AggregateEndpoint)
    remote.socket = context.wrap_socket(remote.socket, server_side=True)
    remote.active = True
    remote.grant = f"cp_event_{uuid4().hex}.{token_urlsafe(32)}"
    address = f"https://127.0.0.1:{remote.server_port}"
    with service_worker(remote):
        yield {"CUEPORCH_ORGANIZATION_REPORT_ORIGINS": address, "REQUESTS_CA_BUNDLE": str(certificate)}, remote


def check_organization_analytics(browser, base, operator, remote):
    date = datetime.now(timezone.utc).date().isoformat()
    params = {"from": date, "to": date}
    address = f"https://127.0.0.1:{remote.server_port}"
    with requests.Session() as client:
        client.headers.update({"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"})
        wrong_source = client.post(base + WORKSPACES, json={
            "name": "Unapproved workspace", "origin": "https://unapproved.invalid", "token": remote.grant,
        }, timeout=8)
        assert wrong_source.status_code == 422 and "approved destination" in wrong_source.text

        page = browser.new_page(accept_downloads=True)
        page.goto(base + "/operator/live-events")
        page.get_by_label("Operator credential").fill(operator)
        page.get_by_role("button", name="Open live events").click()
        page.get_by_text("Organization live analytics", exact=True).click()
        panel = page.locator("#organizationLiveAnalytics")
        panel.get_by_label("Workspace name").fill("Arts studio")
        panel.get_by_label("Reporting workspace HTTPS origin").fill(address)
        panel.get_by_label("Workspace aggregate sharing token").fill(remote.grant)
        panel.get_by_role("button", name="Save workspace reporting grant").click()
        expect(panel.get_by_role("status")).to_have_text("Workspace reporting grant saved.")
        expect(panel.get_by_label("Workspace aggregate sharing token")).to_have_value("")
        for label in ("Occurrence start date", "Occurrence end date"):
            panel.get_by_label(label).fill(date)
        panel.get_by_role("button", name="Load organization report", exact=True).click()
        expect(panel.get_by_role("row", name="Organization live Complete 3 2 5.5")).to_be_visible()
        with page.expect_download() as completed:
            panel.get_by_role("button", name="Download organization report CSV").click()
        content = completed.value.path().read_text(encoding="utf-8")
        rows = list(csv.DictReader(content.splitlines()))
        assert rows[0]["watched_ms"] == "5500" and rows[0]["state"] == "complete"
        assert PRIVATE_VALUE not in content and remote.grant not in content

        credentials = base + "/api/operator/live-api/credentials"
        for scope in ("read", "organization_analytics"):
            issued = client.post(credentials, json={"name": scope, "scopes": [scope]}, timeout=8)
            issued.raise_for_status()
            grant = {"Authorization": "Bearer " + issued.json()["token"]}
            response = requests.get(base + REPORT, params=params, headers=grant, timeout=8)
            if scope == "read":
                assert response.status_code == 403
            else:
                response.raise_for_status()
                assert response.json()["totals"]["replay"]["watched_ms"] == 2000
                assert PRIVATE_VALUE not in response.text and remote.grant not in response.text
                assert requests.get(base + WORKSPACES, headers=grant, timeout=8).status_code == 403
        remote.active = False
        panel.get_by_role("button", name="Load organization report", exact=True).click()
        expect(panel.get_by_role("row", name="Organization live Partial 0 0 0")).to_be_visible()
    return dict(approved_https_source=True, browser_and_csv=True, aggregate_only=True,
                scoped_grants=True, prior_totals_removed_when_refused=True, usable_live_watched_ms=5500)
