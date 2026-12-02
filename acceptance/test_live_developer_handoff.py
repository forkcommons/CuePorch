"""Exercise a migrating webinar client and signed delivery over loopback HTTPS."""

from contextlib import ExitStack
from hashlib import sha256
import hmac
import json
import secrets

from installed_event_webhooks import webhook_receiver
from test_event_recording_api import _call, _create_credential, _create_event

from institution import create_app


def test_webhook_rotation_preserves_migrating_clients_pending_delivery(monkeypatch, tmp_path):
    origin = "https://events.test"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        monkeypatch.setattr(f"institution.{worker}.start", lambda *a, **k: None)
    site = tmp_path / "site"
    site.mkdir()
    (site / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
    operator = secrets.token_urlsafe(32)

    with ExitStack() as stack:
        config, messages = stack.enter_context(webhook_receiver(tmp_path))
        for key, value in config.items():
            monkeypatch.setenv(key, value)
        app = create_app(site, site / "institution.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        owner = {"Authorization": "Bearer " + operator}

        def call(method, path, headers, **kwargs):
            return _call(client, origin, method, path, headers=headers, **kwargs)

        def signature(secret, headers, body):
            stamp = headers["X-CuePorch-Timestamp"].encode("ascii")
            return "v1=" + hmac.new(secret.encode("ascii"), stamp + b"." + body, sha256).hexdigest()

        callbacks = "/api/operator/live-api/webhooks"
        created = call("POST", callbacks, owner, json=dict(
            endpoint=config["CUEPORCH_EVENT_WEBHOOK_ORIGINS"] + "/receive",
            topics=["live-event-updated", "live-event-deleted"],
        ))
        assert created.status_code == 201
        subscription = created.get_json()
        details = callbacks + "/" + subscription["id"]
        rotation = details + "/rotate"

        scheduler = _create_credential(client, origin, operator, ["read", "schedule"])
        client_auth = {"Authorization": "Bearer " + scheduler["token"]}
        event = _create_event(client, origin, scheduler["token"], "migrating-webinar", recurring=True)
        event_path = "/api/v1/live-events/" + event["id"]
        current = call("GET", event_path, client_auth).get_json()
        assert len(current["occurrences"]) == 2
        opens = current["occurrences"][0]["id"]
        denied = call("POST", f"{event_path}/{opens}/srt", client_auth, json={"port": 32001})
        assert denied.status_code == 403 and "produce" in denied.get_json()["error"]["message"]
        assert call("POST", rotation, client_auth).status_code in (401, 403)

        first_headers, original_body, status = messages.get(timeout=15)
        assert status == 503
        assert first_headers["X-CuePorch-Signature"] == signature(
            subscription["signing_secret"], first_headers, original_body)
        callback = json.loads(original_body)
        assert callback["event"] == event["id"] and callback["data"]["change"] == "created"

        rotated = call("POST", rotation, owner)
        assert rotated.status_code == 200
        assert "no-store" in rotated.headers["Cache-Control"]
        new = rotated.get_json()
        assert new["id"] == subscription["id"] and new["signing_secret"] != subscription["signing_secret"]
        listing = call("GET", callbacks, owner).get_json()["webhooks"]
        assert len(listing) == 1 and "signing_secret" not in listing[0]

        retry_headers, retry_body, status = messages.get(timeout=15)
        assert status == 204 and retry_body == original_body
        delivery = retry_headers["X-CuePorch-Delivery"]
        assert delivery == callback["id"] == first_headers["X-CuePorch-Delivery"]
        assert retry_headers["X-CuePorch-Signature"] == signature(new["signing_secret"], retry_headers, retry_body)
        assert retry_headers["X-CuePorch-Signature"] != signature(
            subscription["signing_secret"], retry_headers, retry_body)

        assert call("DELETE", event_path, client_auth).status_code == 204
        assert call("DELETE", event_path, client_auth).status_code == 204
        assert call("GET", event_path, client_auth).status_code == 404
        deleted_headers, deleted_body, status = messages.get(timeout=15)
        assert status == 204 and json.loads(deleted_body)["type"] == "live-event-deleted"
        assert deleted_headers["X-CuePorch-Signature"] == signature(
            new["signing_secret"], deleted_headers, deleted_body)
        deliveries = call("GET", details, owner).get_json()["deliveries"]
        assert len(deliveries) == 2
        retried = next(item for item in deliveries if item["id"] == delivery)
        assert retried["state"] == "delivered" and retried["attempts"] == 2 and retried["result"] == 204
        assert call("DELETE", details, owner).status_code == 204
        assert call("POST", rotation, owner).status_code == 404
