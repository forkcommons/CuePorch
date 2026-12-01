import html
import json
import re
import sqlite3
from contextlib import ExitStack, closing
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import library_list_registration as forms
import marketo_crm
import test_constant_contact_forms as constant_contact
import workspace_oauth
from institution import create_app
from test_constant_contact_forms import OPERATOR
from test_hubspot_crm import Provider as HubSpotProvider
from test_marketo_connection import _resp
from test_marketo_registration import MarketoProvider


class FakeHubSpot(HubSpotProvider):
    def __init__(self):
        super().__init__()
        self.contact_list_type = "MANUAL"
        self.lost_add_response = False

    def crm(self, method, path, **kwargs):
        result = super().crm(method, path, **kwargs)
        if (method == "PUT" and path == "/crm/lists/2026-09/10/memberships/add"
                and not self.lost_add_response):
            self.lost_add_response = True
            return self.response({"error": "upstream response lost"}, status=502)
        return result


class FakeMarketo(MarketoProvider):
    def lead(self, method, kwargs):
        if method == "GET":
            return super().lead(method, kwargs)
        payload = kwargs["json"]
        assert payload["action"] == "createOnly"
        assert payload["lookupField"] == "email"
        row, = payload["input"]
        assert set(row) == {"email", "firstName", "lastName"}
        email = row["email"]
        assert email not in self.leads
        self.writes.append(row)
        self.leads[email] = dict(row, id=17)
        return _resp({"success": True, "result": [{"status": "created", "id": 17}]})


class LibraryForms:
    enable_video = constant_contact.ConstantContactFormsTest.enable_video
    enable_showcase = constant_contact.ConstantContactFormsTest.enable_showcase
    submit = constant_contact.ConstantContactFormsTest.submit
    play_in_browser = constant_contact.ConstantContactFormsTest.play_in_browser

    @staticmethod
    def assertEqual(left, right):
        assert left == right

    @staticmethod
    def assertIn(value, values):
        assert value in values


def test_scoped_crm_forms(tmp_path, monkeypatch):
    from browser import chromium
    from playwright.sync_api import expect, sync_playwright
    from test_drive_import import QuietHandler, service_worker
    from werkzeug.serving import make_server

    fixture = LibraryForms()
    fixture.database = tmp_path / "database.sqlite3"
    (tmp_path / "objects").mkdir()
    (tmp_path / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []})
    )
    for key, value in {
        "CUEPORCH_PUBLIC_URL": "",
        "CUEPORCH_HUBSPOT_CLIENT_ID": "fixture-client",
        "CUEPORCH_HUBSPOT_CLIENT_SECRET": "fixture-secret",
        "CUEPORCH_HUBSPOT_OUTBOUND": "1",
        "CUEPORCH_MARKETO_ORIGIN": "https://mock.mktorest.com",
        "CUEPORCH_MARKETO_CLIENT_ID": "cid",
        "CUEPORCH_MARKETO_CLIENT_SECRET": "sec",
    }.items():
        monkeypatch.setenv(key, value)
    hubspot = FakeHubSpot()
    marketo = FakeMarketo()
    monkeypatch.setattr(workspace_oauth, "provider_request", hubspot.request)
    monkeypatch.setattr(marketo_crm, "provider_request", marketo.request)
    monkeypatch.setattr("institution.library_worker.start", lambda *_: lambda: None)
    runners = {}

    def capture(app, tx, database, connection, validate, provider=forms.CONSTANT_CONTACT):
        runners[provider] = tx, connection, validate
        return lambda: None

    monkeypatch.setattr(forms, "start", capture)
    clock = 1000
    monkeypatch.setattr(forms, "time", SimpleNamespace(time=lambda: clock))
    stop = Event()

    def tick(provider):
        return forms.run_one(*runners[provider], stop, clock=lambda: clock, provider=provider)

    with ExitStack() as stack:
        app = create_app(tmp_path, fixture.database, OPERATOR, "station")
        for name, extension in app.extensions.items():
            if name.startswith("stop_") and callable(extension):
                stack.callback(extension)
        fixture.client = app.test_client()
        fixture.auth = {"Authorization": f"Bearer {OPERATOR}", "X-CuePorch-Integration": "1"}
        response = fixture.client.post("/api/integrations/hubspot/connect", json={}, headers=fixture.auth)
        assert response.status_code == 200
        state = parse_qs(urlsplit(response.get_json()["authorization_url"]).query)["state"][0]
        response = fixture.client.get(
            "/integration/oauth/hubspot/callback", query_string={"state": state, "code": "fixture-code"}
        )
        assert response.status_code == 303

        embed, old_url = fixture.enable_video(configure_delivery=False)
        video_id = embed.rsplit("/", 1)[-1]
        sid = fixture.enable_showcase()
        gallery = "/showcases/constant-contact-gallery"
        hubspot_url = old_url.replace("constant-contact", "hubspot")
        marketo_url = f"/api/showcases/{sid}/registration/marketo/outbound"

        for url, body in (
            (hubspot_url, {"list_id": "10", "subscription": "44"}),
            (marketo_url, {"list_id": "52"}),
        ):
            assert fixture.client.put(url, json=body).status_code == 403

        server = make_server("127.0.0.1", 0, app, request_handler=QuietHandler, threaded=True)
        base = f"http://127.0.0.1:{server.server_port}"
        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            staff = browser.new_page()
            staff.add_init_script("sessionStorage.setItem('cueporchOperator', %s)" % json.dumps(OPERATOR))
            staff.goto(f"{base}/operator/videos/{video_id}/interactivity")
            staff.click("#registrationHubSpotLoad")
            staff.select_option("#registrationHubSpotList", "10")
            staff.select_option("#registrationHubSpotSubscription", "44")
            staff.click("#registrationHubSpotSave")
            expect(staff.locator("#registrationHubSpotStatus")).to_have_text("HubSpot delivery is enabled.")
            staff.reload()
            expect(staff.locator("#registrationHubSpotSubscription")).to_have_value("44")

            staff.goto(f"{base}/operator/showcases?select={sid}")
            staff.click("#showcaseRegistration")
            staff.click("#registrationMarketoLoad")
            staff.select_option("#registrationMarketoList", "52")
            staff.click("#registrationMarketoSave")
            expect(staff.locator("#registrationMarketoStatus")).to_have_text("Marketo delivery is enabled.")
            staff.reload()
            staff.click("#showcaseRegistration")
            expect(staff.locator("#registrationMarketoList")).to_have_value("52")

            fixture.play_in_browser(
                browser, base, gallery, "gallery@example.test", True, consent_field="marketo_form_consent"
            )

        def receipt(url):
            response = fixture.client.get(url, headers=fixture.auth)
            assert response.status_code == 200
            assert "example." not in response.get_data(as_text=True)
            assert "fixture-" not in response.get_data(as_text=True)
            return response.get_json()["states"]

        def video(email, consent=True):
            fixture.submit(embed, email, consent, consent_field="hubspot_form_consent")

        def showcase(email, consent=True):
            fixture.submit(gallery, email, consent, consent_field="marketo_form_consent")

        assert receipt(marketo_url) == {"queued": 1}
        result = fixture.client.put(marketo_url, json={"list_id": 52}, headers=fixture.auth)
        assert result.status_code == 200
        assert result.get_json()["states"] == {"queued": 1}
        showcase_hubspot = marketo_url.replace("marketo", "hubspot")
        result = fixture.client.put(showcase_hubspot, json={"list_id": "10", "subscription": "44"},
                                    headers=fixture.auth)
        assert result.status_code == 200

        headers = {"Sec-Fetch-Dest": "iframe"}

        def field(path, name):
            page = fixture.client.get(path, headers=headers).get_data(as_text=True)
            return html.unescape(re.search(rf'name="{name}" value="([^"]+)"', page).group(1))

        old_hubspot_consent = field(embed, "hubspot_form_consent")
        response = fixture.client.post(gallery, headers=headers, data={
            "enrollment": field(gallery, "enrollment"),
            "email": "wrong-form@example.test",
            "first_name": "Test",
            "last_name": "Viewer",
            "hubspot_form_consent": old_hubspot_consent,
        })
        assert response.status_code == 200
        assert "<video" in response.get_data(as_text=True)
        assert receipt(hubspot_url) == {}
        assert receipt(showcase_hubspot) == {}
        assert receipt(marketo_url) == {"queued": 1}
        video("declined@example.test", False)
        assert receipt(hubspot_url) == {}
        video("blocked@example.invalid")
        video("video@example.test")
        video("VIDEO@example.test")
        assert receipt(hubspot_url) == {"queued": 2}
        assert tick(forms.HUBSPOT)
        assert tick(forms.HUBSPOT)
        assert receipt(hubspot_url) == {"skipped": 1, "queued": 1}
        assert not tick(forms.HUBSPOT)

        assert tick(forms.MARKETO)
        assert receipt(marketo_url) == {"queued": 1}
        assert not tick(forms.MARKETO)

        clock += 120
        assert tick(forms.HUBSPOT)
        assert receipt(hubspot_url) == {"skipped": 1, "sent": 1}
        assert hubspot.outbound_writes == [("create", "video@example.test"), ("add", "1")]
        assert tick(forms.MARKETO)
        assert receipt(marketo_url) == {"sent": 1}
        assert len(marketo.writes) == 1
        assert marketo.members == [{"statusName": "Registered", "input": [{"leadId": 17}]}]

        showcase("opted-out@example.test")
        assert tick(forms.MARKETO)
        assert receipt(marketo_url) == {"sent": 1, "skipped": 1}
        assert len(marketo.writes) == 1
        assert marketo.membership_attempts == 2

        video("canceled@example.test")
        assert fixture.client.delete(hubspot_url, json={}, headers=fixture.auth).status_code == 200
        assert not tick(forms.HUBSPOT)
        assert fixture.client.put(hubspot_url, json={"list_id": "10", "subscription": "44"},
                                  headers=fixture.auth).status_code == 200
        response = fixture.client.post(embed, headers=headers, data={
            "enrollment": field(embed, "enrollment"),
            "email": "stale-consent@example.test",
            "first_name": "Test",
            "last_name": "Viewer",
            "hubspot_form_consent": old_hubspot_consent,
        })
        assert response.status_code == 200
        assert "<video" in response.get_data(as_text=True)
        assert receipt(hubspot_url) == {}
        assert not tick(forms.HUBSPOT)

        showcase("credential-revoked@example.test")
        assert receipt(marketo_url) == {"sent": 1, "skipped": 1, "queued": 1}
        marketo_tx, _, _ = runners[forms.MARKETO]
        monkeypatch.setenv("CUEPORCH_MARKETO_CLIENT_SECRET", "rotated")
        replacement = forms.MarketoFormConnection(marketo_crm.configured_connection(), OPERATOR)
        with marketo_tx() as conn:
            forms.reconcile_marketo_credentials(conn, replacement)
        assert receipt(marketo_url) == {}
        assert not tick(forms.MARKETO)

        with closing(sqlite3.connect(fixture.database)) as conn:
            for provider in (forms.HUBSPOT, forms.MARKETO):
                assert conn.execute(
                    f"SELECT COUNT(*) FROM {provider.delivery} "
                    "WHERE email IS NOT NULL OR first_name IS NOT NULL OR last_name IS NOT NULL OR activity_id IS NOT NULL"
                ).fetchone() == (0,)
