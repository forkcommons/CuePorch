"""Loopback SRT and viewer registration drivers for the combined production rehearsal."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import csv
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import io
import secrets
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import requests
from installed_rtmp_relay import CHECK_COLOUR
from test_live_interpreter_input import prepare_program


def _create_public_low_latency_srt_event(base, auth, title, slug, remote_id):
    now = datetime.now(timezone.utc)
    payload = {
        "title": title,
        "slug": slug,
        "visibility": "public",
        "type": "live",
        "latency": "low",
        "dvr_seconds": 30,
        "save_replay": False,
        "archive_replay": False,
        "schedule": {
            "timezone": "UTC",
            "repeat": "none",
            "start": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M"),
            "end": (now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M"),
        },
    }
    peer = SimpleNamespace(origin="https://peer.example")
    with (
        patch("event_peer.connected_host", side_effect=lambda *_: nullcontext(peer)),
        patch("event_peer.stage_remote", return_value=remote_id),
        patch("event_peer.release_remote"),
        patch("event_peer.observe", return_value={"state": "waiting_for_encoder"}),
        patch(
            "event_peer.encoder",
            return_value={"server": "rtmp://127.0.0.1:1/live", "key": "synthetic-primary"},
        ),
    ):
        response = requests.post(base + "/api/live-events", headers=auth, timeout=8, json=payload)
        assert response.status_code == 201, response.status_code
        event = response.json()
        path = f"{base}/api/live-events/{event['id']}/{event['occurrences'][0]['id']}"
        program = prepare_program(path, auth, False, True)
        assert program.status_code == 200, program.status_code
        encoder = program.json()
    return event, encoder


def _open_live_view(page, stable):
    page.goto(stable)
    page.wait_for_function(
        "document.querySelector('#eventPlayer video')?.readyState >= 2",
        timeout=30000,
    )
    page.evaluate(
        """async () => {
            const video = document.querySelector('#eventPlayer video');
            video.muted = true;
            await video.play();
        }"""
    )


def _wait_colour(page, index):
    page.wait_for_function(CHECK_COLOUR, arg=index, timeout=30000)


def _current_time(page):
    return page.evaluate("document.querySelector('#eventPlayer video').currentTime")


class _RegistrationForm(HTMLParser):
    """Pull hidden inputs plus the list of named fields out of the gate HTML."""

    def __init__(self):
        super().__init__()
        self.hidden: dict[str, str] = {}
        self.fields: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "input":
            return
        attrs = {key: (value or "") for key, value in attrs}
        name = attrs.get("name")
        if not name:
            return
        kind = (attrs.get("type") or "text").lower()
        if kind == "hidden":
            self.hidden[name] = attrs.get("value", "")
        else:
            self.fields.append({
                "name": name,
                "type": kind,
                "required": "required" in attrs,
            })

    handle_startendtag = handle_starttag


class _NoRedirectSession(requests.Session):
    """Session that never follows redirects; callers inspect Location directly."""

    def request(self, method, url, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


class RegistrationScenario(TestCase):
    def _create_event(self, *, slug, title, repeat="none"):
        start = datetime.now(timezone.utc) + timedelta(minutes=10)
        end = start + timedelta(minutes=50)
        payload = {
            "title": title,
            "slug": slug,
            "visibility": "public",
            "type": "webinar",
            "latency": "standard",
            "save_replay": False,
            "schedule": {
                "timezone": "UTC",
                "repeat": repeat,
                "start": start.strftime("%Y-%m-%dT%H:%M"),
                "end": end.strftime("%Y-%m-%dT%H:%M"),
            },
        }
        with self.app.test_client() as client:
            response = client.post("/api/live-events", headers=self.auth, json=payload)
            self.assertIn(response.status_code, (200, 201), response.get_data(as_text=True))
            return response.get_json()

    def _enable_registration(self, event_id):
        with self.app.test_client() as client:
            url = f"/api/live-events/{event_id}/registration"
            options = client.get(url, headers=self.auth).get_json()
            options["settings"]["enabled"] = True
            options["settings"]["attendance_analytics"] = True
            response = client.put(url, headers=self.auth, json=options)
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

    def _export_url(self, event_id):
        return f"{self.base}/api/live-events/{event_id}/registration/export"

    def _session(self):
        return _NoRedirectSession()

    def _watch_url(self, slug, occurrence_id):
        return f"{self.base}/events/{slug}?occurrence={occurrence_id}"

    def _fetch_form(self, session, url):
        response = session.get(url, timeout=30)
        self.assertTrue(
            response.ok,
            f"GET {url} -> {response.status_code}: {response.text[:300]}",
        )
        parser = _RegistrationForm()
        parser.feed(response.text)
        self.assertIn("enrollment", parser.hidden, "enrollment token missing from form")
        return parser

    def _submit(self, session, url, email, parser):
        data = {"email": email}
        data.update(parser.hidden)
        for field in parser.fields:
            if field["name"] == "email":
                continue
            if not field["required"]:
                continue
            if field["name"] in ("first_name", "last_name"):
                data[field["name"]] = "Load Test"
            elif field["type"] == "checkbox":
                data[field["name"]] = "yes"
            else:
                data[field["name"]] = "load"
        return session.post(url, data=data, timeout=30, allow_redirects=False)

    def _register_one(self, email, url, results, lock):
        try:
            session = self._session()
            try:
                parser = self._fetch_form(session, url)
                response = self._submit(session, url, email, parser)
                ok = response.status_code in (200, 201, 202, 302, 303)
                detail = "" if ok else response.text[:200]
                if ok and 300 <= response.status_code < 400:
                    location = response.headers.get("Location", "")
                    if not (location.startswith("/") and not location.startswith("//")):
                        ok = False
                        detail = f"non-local redirect Location: {location!r}"
                with lock:
                    results.append((ok, response.status_code, detail))
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001
            with lock:
                results.append((False, "exception", repr(exc)))

    def _read_csv(self, text):
        return list(csv.DictReader(io.StringIO(text)))

    def _assert_export_contains_each_once(self, emails):
        with self._session() as session:
            response = session.get(
                self._export_url(self.event_id),
                headers=self.auth,
                timeout=60,
            )
        self.assertTrue(response.ok, response.text[:300])
        rows = self._read_csv(response.text)
        seen = [(row.get("email") or "").strip() for row in rows]
        for index, email in enumerate(emails):
            self.assertEqual(
                seen.count(email), 1,
                f"CSV entry #{index} appears {seen.count(email)} times instead of once",
            )
        unexpected = sum(
            1 for entry in seen
            if entry.endswith("@example.invalid") and entry not in emails
        )
        self.assertEqual(unexpected, 0, f"unexpected example.invalid registrants: {unexpected}")

    def _assert_anonymous_denied(self):
        with self._session() as session:
            response = session.get(
                self._export_url(self.event_id),
                timeout=30,
            )
        self.assertIn(response.status_code, (401, 403), response.text[:200])

    def _assert_second_event_empty(self):
        created = self._create_event(
            slug=f"second-load-event-{secrets.token_hex(3)}",
            title="Second load event",
        )
        second = created
        second_id = second["id"]
        self.assertNotEqual(second_id, self.event_id)
        self._enable_registration(second_id)
        with self._session() as session:
            response = session.get(
                self._export_url(second_id),
                headers=self.auth,
                timeout=30,
            )
        self.assertTrue(response.ok, response.text[:300])
        for row in self._read_csv(response.text):
            email = (row.get("email") or "").strip()
            if email:
                self.assertNotIn(
                    "example.invalid", email,
                    "second event inherited a registrant from the first event",
                )
