"""Exercise real TLS mail, the production settings panel and event attendance links."""

from contextlib import ExitStack, closing, contextmanager
import csv
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import secrets
from socketserver import TCPServer
import sqlite3
import ssl
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep, time
from unittest.mock import patch
from urllib.parse import urljoin
import unittest

from PIL import Image
from playwright.sync_api import expect, sync_playwright
import requests
from werkzeug.serving import make_server

from browser import chromium
from installed_event_webhooks import webhook_receiver
from installed_simulcast import free_port, tls_certificate
from test_team_invitation_delivery import Relay

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import create_app


@contextmanager
def service_worker(service):
    worker = Thread(target=service.serve_forever, daemon=True)
    worker.start()
    try:
        yield
    finally:
        service.shutdown()
        worker.join(5)
        service.server_close()


def wait_until(check, seconds=12):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if check():
            return
        sleep(.1)
    raise AssertionError("A scheduled delivery or state change did not arrive.")


def check_csv(origin, api, client, certificate, operator, relay, clock, create, receiver):
    clock[0] = None
    origins, messages = receiver
    subscription = client.post(origin + "/api/operator/live-api/webhooks", timeout=8, json=dict(
        endpoint=origins["CUEPORCH_EVENT_WEBHOOK_ORIGINS"] + "/hook",
        topics=["registration-created", "registration-updated"]))
    subscription.raise_for_status()
    subscription_url = origin + "/api/operator/live-api/webhooks/" + subscription.json()["id"]

    def receive(topic, occurs):
        _, raw, status = messages.get(timeout=12)
        payload = json.loads(raw)
        assert status == 204 and payload["type"] == topic and payload["occurrence"] == occurs
        assert b"@example.invalid" not in raw
        return payload["data"]["registrant"]

    event, email_settings = create("csv-webinar", "CSV webinar", recurring=True)
    uid = event["id"]
    first_opens = event["occurrences"][0]["id"]
    opens = event["occurrences"][1]["id"]
    registration = f"{api}/{uid}/registration"
    form = client.get(registration, timeout=8).json()
    form["settings"]["first_name"] = "required"
    client.put(registration, json=form, timeout=8).raise_for_status()
    client.put(email_settings, json=dict(revision=None, settings=dict(
        confirmation=True, reminder_minutes=[1], follow_up_hours=None)), timeout=8).raise_for_status()
    endpoint = f"{api}/{uid}/{opens}/registration/import"

    def import_csv(data, fields=None, address=endpoint, session=client):
        return session.post(address, data=fields, files={"attendees": ("attendees.csv", data, "text/csv")}, timeout=15)

    bad = import_csv(b"Email,First name\r\nvalid@example.invalid,Valid\r\ninvalid,Bad\r\n")
    assert bad.status_code == 422 and "CSV line 3" in bad.text
    assert client.get(registration, timeout=8).json()["registrants"] == []
    assert import_csv(b"Email,First name\r\none@example.invalid,Name\r\n", {"revision": "stale"}).status_code == 409
    content = '\ufeffRecipient,Preferred name,Source\r\nlia@example.invalid,First,old\r\n' \
              'LIA@example.invalid,"Lia, D’Ávila",current\r\nlee@example.invalid,李,current\r\n'
    with sync_playwright() as pw, chromium(pw) as browser:
        organizer = browser.new_page(ignore_https_errors=True)
        organizer.goto(origin + "/operator/live-events")
        organizer.get_by_label("Operator credential").fill(operator)
        organizer.get_by_role("button", name="Open live events").click()
        organizer.get_by_role("button", name="Open production for CSV webinar", exact=False).nth(1).click()
        panel = organizer.locator("#eventCsvSettings")
        panel.get_by_text("Import attendee CSV", exact=True).click()
        panel.get_by_label("Attendee CSV").set_input_files(
            dict(name="attendees.csv", mimeType="text/csv", buffer=content.encode("utf-8")))
        expect(panel.locator("#eventCsvStatus")).to_contain_text("3 attendee rows")
        panel.locator('select[name="email"]').select_option(label="Recipient")
        panel.locator('select[name="first_name"]').select_option(label="Preferred name")
        panel.get_by_role("button", name="Import attendees").click()
        expect(panel.locator("#eventCsvStatus")).to_have_text("2 added, 0 already registered, 1 duplicate row combined.")
        panel.get_by_role("button", name="Import attendees").click()
        expect(panel.locator("#eventCsvStatus")).to_have_text("0 added, 2 already registered, 1 duplicate row combined.")
        organizer.get_by_text("Attendees for this occurrence", exact=True).click()
        roster = organizer.locator("#eventRoster")
        expect(roster.get_by_text("Lia, D’Ávila", exact=True)).to_be_visible()
        roster.get_by_role("searchbox", name="Filter by email").fill("LEE@")
        roster.get_by_role("button", name="Filter", exact=True).click()
        expect(roster.get_by_text("李", exact=True)).to_be_visible()
        expect(roster.get_by_text("Lia, D’Ávila", exact=True)).to_have_count(0)
        with organizer.expect_download() as pending:
            roster.get_by_role("button", name="Download occurrence CSV").click()
        downloaded = pending.value
        assert downloaded.suggested_filename == f"cueporch-attendees-{opens}.csv"
        exported = list(csv.DictReader(StringIO(downloaded.path().read_text(encoding="utf-8"))))
        assert len(exported) == 2 and {row["occurrence"] for row in exported} == {str(opens)}
        assert {row["registration_source"] for row in exported} == {"csv"}
        organizer.get_by_role("button", name="Open production for CSV webinar", exact=False).first.click()
        organizer.get_by_text("Attendees for this occurrence", exact=True).click()
        expect(roster.locator("#eventRosterStatus")).to_have_text("No matching attendees.")
    assert len(relay.deliveries) == 8
    registered = {receive("registration-created", opens), receive("registration-created", opens)}
    assert len(registered) == 2
    stored = client.get(registration, timeout=8).json()["registrants"]
    assert {row["answers"]["first_name"] for row in stored} == {"Lia, D’Ávila", "李"}
    clock[0] = opens - 59
    wait_until(lambda: len(relay.deliveries) >= 10)
    imported = relay.deliveries[8:]
    assert len(imported) == 2 and all(mail["Subject"] == "Reminder about CSV webinar" for mail in imported)
    assert {str(mail["To"]).casefold() for mail in imported} == {"lia@example.invalid", "lee@example.invalid"}
    clock[0] = None
    mail = client.get(email_settings, timeout=8).json()
    mail["settings"]["confirmation"] = False
    client.put(email_settings, json=mail, timeout=8).raise_for_status()
    in_first = f"{api}/{uid}/{first_opens}/registrants"
    contact = dict(email="lia@example.invalid", first_name="First occurrence")
    assert client.post(in_first, json=contact, timeout=8).status_code == 201
    created_id = receive("registration-created", first_opens)
    assert created_id not in registered
    contact["first_name"] = "=1+1"
    assert client.post(in_first, json=contact, timeout=8).status_code == 200
    assert receive("registration-updated", first_opens) == created_id
    assert messages.empty()
    first_csv = client.get(f"{api}/{uid}/{first_opens}/registration/export", timeout=8)
    first_csv.raise_for_status()
    (first_row,) = csv.DictReader(StringIO(first_csv.text))
    assert first_row["first_name"] == "'=1+1" and first_row["registration_source"] == "api"
    second_roster = client.get(f"{api}/{uid}/{opens}/registrants", timeout=8).json()["attendees"]
    assert {record["answers"]["first_name"] for record in second_roster} == {"Lia, D’Ávila", "李"}
    client.delete(subscription_url, timeout=12).raise_for_status()

    bulk, _ = create("bulk-webinar", "Bulk webinar")
    bulk_opens = bulk["occurrences"][0]["id"]
    versioned = f"{origin}/api/v1/live-events/{bulk['id']}/{bulk_opens}/registration/import"
    for scope in ("read", "registrations"):
        token = client.post(origin + "/api/operator/live-api/credentials", json=dict(name=scope, scopes=[scope]), timeout=8)
        token.raise_for_status()
        with requests.Session() as integration:
            integration.verify = str(certificate)
            integration.headers.update(Authorization="Bearer " + token.json()["token"])
            content = "Email address,Given name\r\n" + "".join(f"attendee-{i}@example.invalid,Guest {i}\r\n" for i in range(1000))
            result = import_csv(content, address=versioned, session=integration)
            if scope == "read":
                assert result.status_code == 403
            else:
                result.raise_for_status()
                assert result.json() == dict(added=1000, existing=0, duplicates=0, occurrence=bulk_opens)
                data_url = versioned.removesuffix("registration/import") + "registrants"
                page = integration.get(data_url, params={"offset": 950}, timeout=8).json()
                assert page["total"] == 1000 and page["offset"] == 950 and len(page["attendees"]) == 50
                largest = import_csv(content + "extra@example.invalid,Guest\r\n", address=versioned, session=integration)
                assert largest.status_code == 422 and "1000 attendee rows" in largest.json()["error"]["message"]
    print("Verified mapped UTF-8 CSV in the browser, rollback, idempotent import, no confirmation, target occurrence reminder, scopes, and the 1000-row limit.")
    print("Verified private occurrence rosters and downloads, paging, formula-safe CSV, independent attendee answers, and per-occurrence create/update webhooks.")


class WebinarEmail(unittest.TestCase):
    def test_webinar_email(self):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory(prefix="cueporch-webinar-mail-")))
            certificate, keyfile = tls_certificate(root)
            relay = TCPServer(("127.0.0.1", 0), Relay)
            relay.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            relay.tls.load_cert_chain(certificate, keyfile)
            relay.deliveries = []
            relay.delivered = Event()
            cleanup.enter_context(service_worker(relay))
            hook_root = root / "hook"
            hook_root.mkdir()
            receiver = cleanup.enter_context(webhook_receiver(hook_root))
            bundle = root / "ca-bundle.pem"
            bundle.write_bytes(certificate.read_bytes() + Path(receiver[0]["REQUESTS_CA_BUNDLE"]).read_bytes())
            port = free_port()
            origin = f"https://127.0.0.1:{port}"
            cleanup.enter_context(patch.dict(os.environ, {
                "CUEPORCH_PUBLIC_URL": origin, "CUEPORCH_SMTP_HOST": "127.0.0.1",
                "CUEPORCH_SMTP_PORT": str(relay.server_address[1]), "CUEPORCH_SMTP_FROM": "station@example.invalid",
                "CUEPORCH_SMTP_USER": "fixture", "CUEPORCH_SMTP_PASSWORD": "mail-credential",
                "SSL_CERT_FILE": str(certificate),
            } | receiver[0] | {"REQUESTS_CA_BUNDLE": str(bundle)}))
            clock = [None]

            def simulated_time():
                return clock[0] if clock[0] is not None else time()

            for target in ("event_mail.time", "event_attendance.time"):
                cleanup.enter_context(patch(target, simulated_time))
            for worker in ("library_worker", "library_caption_jobs", "review_push"):
                cleanup.enter_context(patch(f"institution.{worker}.start"))
            (root / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
            operator = secrets.token_urlsafe(32)
            database = root / "institution.sqlite"
            app = create_app(root, database, operator, "station")
            for name, stop in app.extensions.items():
                if name.startswith("stop_") and callable(stop):
                    cleanup.callback(stop)
            site = make_server("127.0.0.1", port, app, ssl_context=(str(certificate), str(keyfile)))
            cleanup.enter_context(service_worker(site))
            client = cleanup.enter_context(requests.Session())
            client.verify = str(certificate)
            client.headers.update(Authorization="Bearer " + operator)
            api = origin + "/api/live-events"
            when = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=6)
            end = when + timedelta(minutes=4)

            def create(slug, title, recurring=False, reference=None):
                picked = client.post(api, json=dict(title=title, slug=slug, type="webinar", visibility="public",
                                     latency="standard", save_replay=False, schedule=dict(timezone="UTC",
                                     start=when.strftime("%Y-%m-%dT%H:%M"), end=end.strftime("%Y-%m-%dT%H:%M"),
                                     repeat="days" if recurring else "none", count=2 if recurring else None))
                                     | ({"reuse_event": reference} if reference else {}), timeout=8)
                picked.raise_for_status()
                event = picked.json()
                form_url = f"{api}/{event['id']}/registration"
                form = client.get(form_url, timeout=8).json()
                form["settings"]["enabled"] = True
                client.put(form_url, json=form, timeout=8).raise_for_status()
                return event, form_url + "/email"

            def register(event, contact):
                opens = event["occurrences"][0]["id"]
                response = client.post(f"{api}/{event['id']}/{opens}/registrants", json={"email": contact}, timeout=8)
                response.raise_for_status()
                return response

            quiet, quiet_url = create("silent-webinar", "Silent webinar")
            assert client.get(quiet_url, timeout=8).json()["settings"] == dict(
                confirmation=False, reminder_minutes=[], follow_up_hours=None)
            register(quiet, "no-mail@example.invalid")
            event, settings_url = create("mail-webinar", "Mail webinar")
            assert requests.get(settings_url, verify=str(certificate), timeout=8).status_code == 403
            logo = BytesIO()
            Image.new("RGB", (32, 16), "teal").save(logo, format="PNG")
            uploaded = client.post(origin + "/api/review-logos", timeout=8,
                                   files={"logo": ("arts.png", logo.getvalue(), "image/png")})
            uploaded.raise_for_status()
            client.put(f"{api}/{event['id']}/player", json={"logo": uploaded.json()["logo"]}, timeout=8).raise_for_status()
            with sync_playwright() as pw, chromium(pw) as browser:
                organizer = browser.new_page(ignore_https_errors=True)
                organizer.goto(origin + "/operator/live-events")
                organizer.get_by_label("Operator credential").fill(operator)
                organizer.get_by_role("button", name="Open live events").click()
                organizer.get_by_role("button", name="Open production for Mail webinar", exact=False).click()
                panel = organizer.locator("#eventMailSettings")
                panel.get_by_text("Webinar emails", exact=True).click()
                confirmation = panel.get_by_label("Send registration confirmations")
                expect(confirmation).to_be_enabled()
                expect(confirmation).not_to_be_checked()
                confirmation.check()
                panel.get_by_label("Minutes before start", exact=False).fill("1, 1")
                panel.get_by_role("button", name="Save webinar emails").click()
                expect(panel.locator("#eventMailStatus")).to_contain_text("distinct reminders")
                panel.get_by_label("Minutes before start", exact=False).fill("1")
                panel.get_by_label("Hours after the end", exact=False).fill("0")
                panel.get_by_label("Sender display name").fill("Atelier local")
                panel.get_by_label("Email footer").fill("From the arts program team.")
                panel.get_by_label("Email logo", exact=True).select_option("event")
                panel.get_by_label("Email accent color").fill("#146A72")
                panel.get_by_label("Email type").select_option("reminder")
                panel.get_by_label("Email language").select_option("es")
                panel.get_by_label("Custom email subject").fill("Nos vemos en el webinar")
                panel.get_by_label("Custom email message").fill("El programa comienza pronto. <em>Reserva tu sitio.</em>")
                panel.get_by_role("button", name="Preview email").click()
                preview = panel.get_by_role("region", name="Email preview")
                expect(preview.get_by_role("heading", name="Nos vemos en el webinar")).to_be_visible()
                expect(preview.locator("[data-preview-body]")).to_contain_text("[Personal link appears here]")
                expect(preview.locator("[data-preview-body]")).to_contain_text("<em>Reserva tu sitio.</em>")
                expect(preview.locator("em")).to_have_count(0)
                expect(preview.get_by_role("img", name="Email logo")).to_be_visible()
                expect(preview).to_have_css("border-top-color", "rgb(20, 106, 114)")
                assert not relay.deliveries
                panel.get_by_role("button", name="Save webinar emails").click()
                expect(panel.locator("#eventMailStatus")).to_have_text("Webinar email settings saved.")
                _, reused_url = create("reused-webinar", "Reused event", reference=event["id"])
                copied = client.get(reused_url, timeout=8).json()
                assert copied["deliveries"] == {}
                assert copied["settings"] == dict(
                    confirmation=False, reminder_minutes=[], follow_up_hours=None, from_name="Atelier local",
                    footer="From the arts program team.", accent="#146a72", logo_source="event", messages={"es": {
                        "reminder": {"subject": "Nos vemos en el webinar",
                                     "body": "El programa comienza pronto. <em>Reserva tu sitio.</em>"},
                    }},
                )
                assert client.put(settings_url, json=dict(revision=None, settings=dict(
                    confirmation=False, reminder_minutes=[], follow_up_hours=None)), timeout=8).status_code == 409
                guest = browser.new_page(ignore_https_errors=True, locale="es-ES")
                guest.goto(urljoin(origin, event["watch"]))
                guest.get_by_label("Email").fill("browser-attendee@example.invalid")
                guest.get_by_role("button", name="Register and watch").click()
                first = register(event, "api-attendee@example.invalid")
                repeat = register(event, "api-attendee@example.invalid")
                assert first.status_code == 201 and repeat.status_code == 200 and first.json()["join"] == repeat.json()["join"]
                revoke = register(event, "revoked-attendee@example.invalid").json()
                wait_until(lambda: len(relay.deliveries) >= 3)
                assert len(relay.deliveries) == 3
                delivered = {str(mail["To"]): mail for mail in relay.deliveries}
                assert "no-mail@example.invalid" not in delivered
                mail = delivered["browser-attendee@example.invalid"]
                assert mail["Subject"] == "Te has registrado para Mail webinar"
                plain = mail.get_body(preferencelist=("plain",)).get_content()
                assert "Tu enlace personal de acceso" in plain
                assert mail["From"].addresses[0].display_name == "Atelier local"
                assert mail["From"].addresses[0].addr_spec == delivered["api-attendee@example.invalid"]["From"].addresses[0].addr_spec
                assert "From the arts program team." in plain
                html = mail.get_body(preferencelist=("html",)).get_content()
                assert 'src="cid:cueporch-logo"' in html and "6px solid #146a72" in html
                (inline,) = [part for part in mail.walk() if part.get_content_maintype() == "image"]
                assert inline["Content-ID"] == "<cueporch-logo>" and inline.get_content_type() == "image/png"
                with Image.open(BytesIO(inline.get_content())) as artwork:
                    assert artwork.size == (32, 16) and artwork.getpixel((0, 0))[:3] == (0, 128, 128)
                current = client.get(settings_url, timeout=8).json()
                assert current["settings"]["from_name"] == "Atelier local"
                injected = current["settings"] | {"from_name": "Arts\nBcc: injection@example.invalid"}
                assert client.put(settings_url, json={"revision": current["revision"], "settings": injected},
                                  timeout=8).status_code == 422
                injected = current["settings"] | {"messages": {"es": {
                    "reminder": {"subject": "Arts\r\nBcc: injection@example.invalid"},
                }}}
                assert client.put(settings_url, json={"revision": current["revision"], "settings": injected},
                                  timeout=8).status_code == 422
                assert requests.post(settings_url + "/preview", verify=str(certificate), timeout=8, json={
                    "language": "es", "kind": "reminder", "settings": current["settings"],
                }).status_code == 403
                href = next(line for line in plain.splitlines() if line.startswith("https://"))
                assert href.startswith(origin + "/events/mail-webinar/join#")
                assert f'href="{href}"' in html
                assert "browser-attendee@example.invalid" not in href
                personal = browser.new_page(ignore_https_errors=True)
                personal.goto(href)
                personal.wait_for_url(origin + "/events/mail-webinar?occurrence=*")
                expect(personal.get_by_role("button", name="Register and watch")).to_have_count(0)
                opens = event["occurrences"][0]["id"]
                client.delete(f"{api}/{event['id']}/{opens}/registrants/{revoke['id']}/join", timeout=8).raise_for_status()
                clock[0] = opens - 59
                wait_until(lambda: len(relay.deliveries) >= 5)
                reminders = relay.deliveries[3:]
                assert len(reminders) == 2
                assert {str(mail["Subject"]) for mail in reminders} == {
                    "Reminder about Mail webinar", "Nos vemos en el webinar",
                }
                assert {str(mail["To"]) for mail in reminders} == {"api-attendee@example.invalid", "browser-attendee@example.invalid"}
                localized_mail = next(mail for mail in reminders if str(mail["To"]).startswith("browser-"))
                localized = localized_mail.get_body(preferencelist=("plain",)).get_content()
                assert href in localized and "El programa comienza pronto." in localized
                localized_html = localized_mail.get_body(preferencelist=("html",)).get_content()
                assert "&lt;em&gt;Reserva tu sitio.&lt;/em&gt;" in localized_html
                clock[0] = int(end.timestamp()) + 1
                expired = browser.new_page(ignore_https_errors=True)
                expired.goto(href)
                expect(expired.get_by_role("status")).to_contain_text("This personal link is unavailable")
                wait_until(lambda: len(relay.deliveries) >= 7)
                assert len(relay.deliveries) == 7
                followups = relay.deliveries[5:]
                assert {str(mail["Subject"]) for mail in followups} == {
                    "Thank you for registering for Mail webinar", "Gracias por registrarte para Mail webinar",
                }
                followup_text = [mail.get_body(preferencelist=("plain",)).get_content() for mail in followups]
                assert all("/join#" not in body and "From the arts program team." in body for body in followup_text)
                wait_until(lambda: client.get(settings_url, timeout=8).json()["deliveries"] == dict(accepted=7, canceled=2))
            clock[0] = None
            policy = origin + "/api/policy/publication"
            client.put(policy, json={"required": True}, timeout=8).raise_for_status()
            held, held_url = create("held-webinar", "Held webinar")
            assert held["publication"] == "waiting" and held["watch"] is None
            client.put(held_url, json=dict(revision=None, settings=dict(
                confirmation=True, reminder_minutes=[], follow_up_hours=None)), timeout=8).raise_for_status()
            held_id = register(held, "waiting-attendee@example.invalid").json()["id"]

            def held_by_worker():
                with closing(sqlite3.connect(database)) as db:
                    job = db.execute("SELECT due,state,attempts FROM live_event_mail_job WHERE link=?", (held_id,)).fetchone()
                    return job and job[0] > time() and job[1:] == ("queued", 0)

            wait_until(held_by_worker)
            assert len(relay.deliveries) == 7
            client.put(policy, json={"required": False}, timeout=8).raise_for_status()
            clock[0] = int(time()) + 16
            wait_until(lambda: len(relay.deliveries) == 8)
            assert relay.deliveries[-1]["Subject"] == "You're registered for Held webinar"
            print("Verified 8 messages over TLS, default-off and revocation, expiry, and release after disabling optional approval.")
            check_csv(origin, api, client, certificate, operator, relay, clock, create, receiver)


if __name__ == "__main__":
    unittest.main()
