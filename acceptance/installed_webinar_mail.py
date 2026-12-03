"""Check the installed webinar worker with an isolated, credentialed TLS relay."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from socketserver import TCPServer
import ssl
from threading import Event
from urllib.parse import urlsplit

from PIL import Image
from playwright.sync_api import expect
import requests

from installed_simulcast import tls_certificate
from test_team_invitation_delivery import Relay
from test_webinar_email import service_worker, wait_until


ORIGIN = "https://cueporch-mail.example.invalid"
SENDER = "station@example.invalid"


@contextmanager
def webinar_relay(root):
    certificate, key = tls_certificate(root)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    with TCPServer(("127.0.0.1", 0), Relay) as relay:
        relay.tls = context
        relay.deliveries = []
        relay.delivered = Event()
        env = dict(
            CUEPORCH_PUBLIC_URL=ORIGIN, CUEPORCH_SMTP_HOST="127.0.0.1",
            CUEPORCH_SMTP_PORT=str(relay.server_address[1]), CUEPORCH_SMTP_FROM=SENDER,
            CUEPORCH_SMTP_USER="fixture", CUEPORCH_SMTP_PASSWORD="mail-credential",
            SSL_CERT_FILE=str(certificate),
        )
        with service_worker(relay):
            yield env, relay


def check_webinar_mail(browser, base, operator, relay):
    starts = datetime.now(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=6)
    ends = starts + timedelta(minutes=4)
    with requests.Session() as client:
        client.headers.update(Authorization="Bearer " + operator)
        created = client.post(base + "/api/live-events", json=dict(
            title="Arts webinar", slug="arts-webinar", type="webinar", visibility="public",
            latency="standard", save_replay=False, schedule=dict(
                timezone="UTC", start=starts.isoformat(timespec="minutes")[:16],
                end=ends.isoformat(timespec="minutes")[:16], repeat="none", count=None,
            ),
        ), timeout=8)
        created.raise_for_status()
        event = created.json()
        form_url = f"{base}/api/live-events/{event['id']}/registration"
        form = client.get(form_url, timeout=8).json()
        form["settings"]["enabled"] = True
        client.put(form_url, json=form, timeout=8).raise_for_status()
        logo = BytesIO()
        Image.new("RGB", (36, 18), "teal").save(logo, format="PNG")
        uploaded = client.post(base + "/api/review-logos", timeout=8,
                               files={"logo": ("station.png", logo.getvalue(), "image/png")})
        uploaded.raise_for_status()
        client.put(f"{base}/api/live-events/{event['id']}/player",
                   json={"logo": uploaded.json()["logo"]}, timeout=8).raise_for_status()

        organizer = browser.new_page()
        organizer.goto(base + "/operator/live-events")
        organizer.get_by_label("Operator credential").fill(operator)
        organizer.get_by_role("button", name="Open live events").click()
        organizer.get_by_role("button", name="Open production for Arts webinar", exact=False).click()
        panel = organizer.locator("#eventMailSettings")
        panel.get_by_text("Webinar emails", exact=True).click()
        confirmation = panel.get_by_label("Send registration confirmations")
        expect(confirmation).not_to_be_checked()
        confirmation.check()
        panel.get_by_label("Sender display name").fill("Arts program")
        panel.get_by_label("Email footer").fill("See you at the screening.")
        panel.get_by_label("Email logo", exact=True).select_option("event")
        panel.get_by_label("Email accent color").fill("#146a72")
        panel.get_by_label("Email language").select_option("es")
        panel.get_by_label("Custom email subject").fill("Inscripción de Artes")
        panel.get_by_role("button", name="Preview email").click()
        preview = panel.get_by_role("region", name="Email preview")
        expect(preview.get_by_role("heading", name="Inscripción de Artes")).to_be_visible()
        expect(preview.get_by_role("img", name="Email logo")).to_be_visible()
        expect(preview).to_have_css("border-top-color", "rgb(20, 106, 114)")
        panel.get_by_role("button", name="Save webinar emails").click()
        expect(panel.locator("#eventMailStatus")).to_have_text("Webinar email settings saved.")

        guest = browser.new_page(locale="es-ES")
        guest.goto(base + urlsplit(event["watch"]).path)
        guest.get_by_label("Email").fill("attendee@example.invalid")
        guest.get_by_role("button", name="Register and watch").click()
        wait_until(lambda: len(relay.deliveries) == 1)
        delivered, = relay.deliveries
        assert delivered["Subject"] == "Inscripción de Artes"
        assert delivered["To"].addresses[0].addr_spec == "attendee@example.invalid"
        sender, = delivered["From"].addresses
        assert (sender.display_name, sender.addr_spec) == ("Arts program", SENDER)
        content = delivered.get_body(preferencelist=("plain",)).get_content()
        assert "Tu enlace personal de acceso" in content
        assert "See you at the screening." in content
        link = next(line for line in content.splitlines() if line.startswith("https://"))
        assert link.startswith(ORIGIN + "/events/arts-webinar/join#")
        assert "attendee@example.invalid" not in link
        html = delivered.get_body(preferencelist=("html",)).get_content()
        assert f'href="{link}"' in html and 'src="cid:cueporch-logo"' in html and "6px solid #146a72" in html
        inline, = (part for part in delivered.walk() if part.get_content_type() == "image/png")
        assert inline["Content-ID"] == "<cueporch-logo>"
        with Image.open(BytesIO(inline.get_content())) as artwork:
            assert artwork.size == (36, 18) and artwork.getpixel((0, 0))[:3] == (0, 128, 128)
        settings_url = form_url + "/email"
        wait_until(lambda: client.get(settings_url, timeout=8).json()["deliveries"]["accepted"] == 1)
        assert requests.get(settings_url, timeout=8).status_code == 403
    return dict(tls_relay=True, default_off=True, locale="es", sender_and_footer=True,
                private_join_link=True, settings_require_operator=True, accepted=1,
                custom_subject_preview=True, branded_html_and_plain_text=True)
