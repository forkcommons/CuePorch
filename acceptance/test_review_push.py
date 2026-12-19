"""Verify live Web Push subscriptions, encrypted delivery, retries, and cleanup."""

import base64
from contextlib import ExitStack, contextmanager
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sqlite3
from threading import Thread
import time
from uuid import uuid4

import http_ece
import pytest
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from py_vapid import Vapid, VapidException

from institution import create_app
from installed_versions import generate_replacement
import review_push


def encoded(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


@contextmanager
def push_receiver():
    state = {"status": 201, "requests": []}

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            state["requests"].append(
                {
                    "path": self.path,
                    "headers": {
                        name.lower(): value for name, value in self.headers.items()
                    },
                    "body": body,
                }
            )
            self.send_response(state["status"])
            self.end_headers()

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@contextmanager
def transaction(database):
    con = sqlite3.connect(database, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA busy_timeout=30000")
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


@pytest.fixture
def site(tmp_path, monkeypatch):
    receiver_key = ec.generate_private_key(ec.SECP256R1())
    auth_secret = os.urandom(16)
    with ExitStack() as cleanup:
        origin, state = cleanup.enter_context(push_receiver())
        monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
        monkeypatch.setenv("CUEPORCH_PUSH_CONTACT", "mailto:push-test@example.invalid")
        monkeypatch.setenv("CUEPORCH_PUSH_SERVICE_ORIGINS", origin)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        monkeypatch.setattr("institution.library_worker.start", lambda *a, **k: None)
        monkeypatch.setattr("institution.review_push.start", lambda *a, **k: None)
        root = tmp_path / "collection"
        (root / "objects").mkdir(parents=True)
        (root / "manifest.json").write_text(
            '{"institution":"station","schema":1,"works":[]}', encoding="utf-8"
        )
        database = tmp_path / "station.sqlite"
        operator = "p" * 40
        app = create_app(root, database, operator, "station")
        clip = generate_replacement(tmp_path / "clip.mp4", width=160, seconds=4)
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        subscription = {
            "endpoint": origin + "/subscription",
            "keys": {
                "p256dh": encoded(
                    receiver_key.public_key().public_bytes(
                        serialization.Encoding.X962,
                        serialization.PublicFormat.UncompressedPoint,
                    )
                ),
                "auth": encoded(auth_secret),
            },
        }
        yield {
            "app": app,
            "database": database,
            "operator": operator,
            "clip": clip,
            "origin": origin,
            "state": state,
            "receiver_key": receiver_key,
            "auth_secret": auth_secret,
            "subscription": subscription,
        }


def staff_headers(site):
    return {"Authorization": "Bearer " + site["operator"]}


def rows(site, sql, params=()):
    with transaction(site["database"]) as con:
        return [dict(row) for row in con.execute(sql, params)]


def tx_for(site):
    return lambda: transaction(site["database"])


def upload_work(site, title="Push review"):
    client = site["app"].test_client()
    with site["clip"].open("rb") as source:
        response = client.post(
            "/api/library/uploads",
            headers=staff_headers(site),
            data={
                "file": (source, title + ".mp4"),
                "upload_id": str(uuid4()),
                "privacy": json.dumps(
                    {
                        "visibility": "public",
                        "embed": "anywhere",
                        "domains": [],
                        "download": False,
                    }
                ),
            },
        )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json["id"]


def feedback_details(uid, markup):
    match = re.search(r'data-feedback="([^"]+)"', markup)
    assert match, markup[:500]
    feedback = unescape(match.group(1))
    assert feedback.startswith(f"/review/{uid}/feedback/"), feedback
    return feedback, feedback.rsplit("/", 1)[1]


def open_link(site, link):
    recipient = site["app"].test_client()
    page = recipient.get(link["path"])
    assert page.status_code == 200, page.get_data(as_text=True)
    feedback, version = feedback_details(link["id"], page.get_data(as_text=True))
    sender = site["app"].test_client()
    return recipient, sender, feedback, version


def open_review(site, work):
    created = site["app"].test_client().post(
        f"/api/library/work/{work}/review-links",
        headers=staff_headers(site),
        json={"name": "Push review", "allow_comment": True},
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    link = created.json
    recipient, sender, feedback, version = open_link(site, link)
    return link, recipient, sender, feedback, version


def subscribe(site, recipient, feedback):
    assert recipient.put(f"{feedback}/notices", json={"mode": "all"}).status_code == 204
    response = recipient.put(f"{feedback}/push", json=site["subscription"])
    assert response.status_code == 204, response.get_data(as_text=True)


def post_comment(site, sender, feedback, body="Please review."):
    response = sender.post(
        feedback,
        json={"author": "Sender", "body": body, "seconds": 0},
    )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json["id"]


def vapid_claims(authorization):
    assert authorization.startswith("vapid ")
    params = {}
    for item in authorization[6:].split(","):
        name, _, value = item.strip().partition("=")
        params[name] = value
    assert params.get("k")
    payload = params["t"].split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


def assert_delivery(site, entry, uid, version, comment_id):
    assert entry["path"] == "/subscription"
    assert entry["headers"]["content-encoding"] == "aes128gcm"
    assert entry["headers"]["ttl"] == "900"
    authorization = entry["headers"]["authorization"]
    assert Vapid.verify(authorization)
    claims = vapid_claims(authorization)
    assert claims["aud"] == site["origin"]
    assert claims["sub"] == "mailto:push-test@example.invalid"
    assert claims["exp"] > time.time()
    cleartext = http_ece.decrypt(
        entry["body"],
        private_key=site["receiver_key"],
        auth_secret=site["auth_secret"],
        version="aes128gcm",
    )
    assert json.loads(cleartext) == {
        "path": f"/review/{uid}?version={version}#comment-{comment_id}"
    }


def test_live_push_subscription_delivery_and_expiry_cleanup(site):
    work = upload_work(site)
    link, recipient, sender, feedback, version = open_review(site, work)
    uid = link["id"]
    anonymous = site["app"].test_client()
    tx = tx_for(site)

    settings = recipient.get(f"{feedback}/push")
    assert settings.status_code == 200
    assert settings.json["enabled"] is True
    assert settings.json["subscribed"] is False
    public_key = review_push.decoded(settings.json["key"])
    assert len(public_key) == 65 and public_key[0] == 4

    invalid = [
        site["subscription"] | {"endpoint": "https://example.invalid/push"},
        site["subscription"] | {"keys": {"p256dh": "bad", "auth": "bad"}},
        site["subscription"] | {"keys": "not-a-dict"},
    ]
    for payload in invalid:
        response = recipient.put(f"{feedback}/push", json=payload)
        assert response.status_code == 400, response.get_data(as_text=True)
    assert recipient.get(f"{feedback}/push").json["subscribed"] is False
    assert anonymous.put(f"{feedback}/push", json=site["subscription"]).status_code == 403

    post_comment(site, sender, feedback, "Before subscription")
    assert rows(site, "SELECT * FROM review_push_job") == []
    assert site["state"]["requests"] == []

    subscribe(site, recipient, feedback)
    assert recipient.get(f"{feedback}/push").json["subscribed"] is True
    subscription = rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,))
    assert len(subscription) == 1
    actor = subscription[0]["actor"]
    assert subscription[0]["endpoint"] == site["subscription"]["endpoint"]

    comment_id = post_comment(site, sender, feedback, "Deliver this comment")
    jobs = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))
    assert len(jobs) == 1
    assert jobs[0]["actor"] == actor and jobs[0]["comment"] == comment_id
    assert jobs[0]["attempts"] == 0
    assert abs(jobs[0]["due"] - time.time()) < 10

    assert review_push.process_job(tx, now=time.time() + 1) is True
    assert len(site["state"]["requests"]) == 1
    assert_delivery(site, site["state"]["requests"][0], uid, version, comment_id)
    assert rows(site, "SELECT * FROM review_push_job") == []
    assert len(rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,))) == 1

    for status in (404, 410):
        site["state"]["status"] = status
        if not recipient.get(f"{feedback}/push").json["subscribed"]:
            subscribe(site, recipient, feedback)
        post_comment(site, sender, feedback, f"Expired {status}")
        assert review_push.process_job(tx, now=time.time() + 1) is True
        assert rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,)) == []
        assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []
        assert recipient.get(f"{feedback}/push").json["subscribed"] is False

    site["state"]["status"] = 201
    subscribe(site, recipient, feedback)
    delivered_id = post_comment(site, sender, feedback, "Delivered after cleanup")
    before = len(site["state"]["requests"])
    assert review_push.process_job(tx, now=time.time() + 1) is True
    assert len(site["state"]["requests"]) == before + 1
    assert_delivery(site, site["state"]["requests"][-1], uid, version, delivered_id)

    assert recipient.delete(f"{feedback}/push").status_code == 204
    assert recipient.get(f"{feedback}/push").json["subscribed"] is False
    assert rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,)) == []
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []


def test_push_expired_endpoint_keeps_resubscribed_endpoint(site, monkeypatch):
    work = upload_work(site)
    link, recipient, sender, feedback, _ = open_review(site, work)
    uid = link["id"]
    subscribe(site, recipient, feedback)
    actor = rows(
        site, "SELECT actor FROM review_push_subscription WHERE link=?", (uid,)
    )[0]["actor"]
    old_endpoint = site["subscription"]["endpoint"]
    new_endpoint = site["origin"] + "/resubscribed"
    post_comment(site, sender, feedback, "Resubscribed during delivery")

    def expires_after_resubscribe(item, *args, **kwargs):
        assert item["endpoint"] == old_endpoint
        with transaction(site["database"]) as con:
            con.execute(
                "UPDATE review_push_subscription SET endpoint=? WHERE link=? AND actor=?",
                (new_endpoint, uid, actor),
            )
        return 410

    monkeypatch.setattr(review_push, "deliver", expires_after_resubscribe)
    assert review_push.process_job(tx_for(site), now=time.time() + 1) is True
    assert rows(
        site, "SELECT endpoint FROM review_push_subscription WHERE link=?", (uid,)
    ) == [{"endpoint": new_endpoint}]
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []
    assert recipient.get(f"{feedback}/push").json["subscribed"] is True


def test_push_retry_backoff_network_and_crypto_failures(site, monkeypatch):
    work = upload_work(site)
    link, recipient, sender, feedback, _ = open_review(site, work)
    uid = link["id"]
    subscribe(site, recipient, feedback)
    tx = tx_for(site)

    site["state"]["status"] = 503
    post_comment(site, sender, feedback, "Retry me")
    job = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))[0]
    due = job["due"]
    before = len(site["state"]["requests"])
    for attempt in range(4):
        assert review_push.process_job(tx, now=due) is True
        jobs = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))
        assert len(jobs) == 1
        assert jobs[0]["attempts"] == attempt + 1
        expected = due + 15 * (2 ** attempt)
        assert abs(jobs[0]["due"] - expected) < 0.001
        due = jobs[0]["due"]
        assert len(site["state"]["requests"]) == before + attempt + 1
    assert review_push.process_job(tx, now=due + 1) is True
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []
    assert len(site["state"]["requests"]) == before + 5
    assert len(rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,))) == 1

    site["state"]["status"] = 429
    post_comment(site, sender, feedback, "Rate limited")
    job = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))[0]
    assert review_push.process_job(tx, now=job["due"] + 1) is True
    retried = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))
    assert len(retried) == 1 and retried[0]["attempts"] == 1
    site["state"]["status"] = 201
    before = len(site["state"]["requests"])
    assert review_push.process_job(tx, now=retried[0]["due"] + 1) is True
    assert len(site["state"]["requests"]) == before + 1
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []

    original_deliver = review_push.deliver

    def offline(*args, **kwargs):
        raise requests.ConnectionError("push service offline")

    monkeypatch.setattr(review_push, "deliver", offline)
    post_comment(site, sender, feedback, "Offline")
    job = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))[0]
    before = len(site["state"]["requests"])
    assert review_push.process_job(tx, now=job["due"] + 1) is True
    queued = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))
    assert len(queued) == 1 and queued[0]["attempts"] == 1
    assert queued[0]["due"] == pytest.approx(job["due"] + 16)
    assert len(site["state"]["requests"]) == before
    assert len(rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,))) == 1
    monkeypatch.setattr(review_push, "deliver", original_deliver)
    assert review_push.process_job(tx, now=queued[0]["due"] + 1) is True
    assert len(site["state"]["requests"]) == before + 1
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []

    def vapid_failure(*args, **kwargs):
        raise VapidException("invalid VAPID key")

    monkeypatch.setattr(review_push, "deliver", vapid_failure)
    post_comment(site, sender, feedback, "VAPID failure")
    job = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))[0]
    assert review_push.process_job(tx, now=job["due"] + 1) is True
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []
    assert len(rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,))) == 1

    def ece_failure(*args, **kwargs):
        raise http_ece.ECEException("invalid ciphertext")

    monkeypatch.setattr(review_push, "deliver", ece_failure)
    post_comment(site, sender, feedback, "ECE failure")
    job = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))[0]
    assert review_push.process_job(tx, now=job["due"] + 1) is True
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []
    assert len(rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,))) == 1
    monkeypatch.setattr(review_push, "deliver", original_deliver)

    with transaction(site["database"]) as con:
        stored = con.execute("SELECT private FROM review_push_key WHERE id=1").fetchone()["private"]
        actor = con.execute(
            "SELECT actor FROM review_push_subscription WHERE link=?", (uid,)
        ).fetchone()["actor"]
        con.execute("UPDATE review_push_key SET private='not-a-key' WHERE id=1")
    with transaction(site["database"]) as con:
        assert review_push.settings(con, uid, actor) == {"enabled": False}
    post_comment(site, sender, feedback, "Corrupt key")
    job = rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))[0]
    assert review_push.process_job(tx, now=job["due"] + 1) is True
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []
    assert len(rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,))) == 1
    with transaction(site["database"]) as con:
        con.execute("UPDATE review_push_key SET private=? WHERE id=1", (stored,))
        assert review_push.settings(con, uid, actor)["enabled"] is True


def test_push_prune_and_revocation(site):
    work = upload_work(site)
    link, recipient, sender, feedback, _ = open_review(site, work)
    uid = link["id"]
    subscribe(site, recipient, feedback)
    actor = rows(
        site, "SELECT actor FROM review_push_subscription WHERE link=?", (uid,)
    )[0]["actor"]
    client = site["app"].test_client()

    disabled = client.post(
        f"/api/library/work/{work}/review-links",
        headers=staff_headers(site),
        json={"name": "Disabled link", "allow_comment": True},
    ).json["id"]
    expired = client.post(
        f"/api/library/work/{work}/review-links",
        headers=staff_headers(site),
        json={"name": "Expired link", "allow_comment": True},
    ).json["id"]
    inactive_child = client.post(
        f"/api/library/work/{work}/review-links",
        headers=staff_headers(site),
        json={"name": "Inactive folder child", "allow_comment": True},
    ).json["id"]
    with transaction(site["database"]) as con:
        con.execute("UPDATE review_link SET enabled=0 WHERE id=?", (disabled,))
        con.execute("UPDATE review_link SET expires=1 WHERE id=?", (expired,))
        con.execute(
            "INSERT INTO review_folder_item(parent,work,link) VALUES(?,?,?)",
            ("missing-parent", work, inactive_child),
        )
        for target in (disabled, expired, inactive_child, "missing-link"):
            con.execute(
                "INSERT INTO review_push_subscription VALUES(?,?,?,?,?)",
                (target, actor, site["subscription"]["endpoint"], "p", "a"),
            )
            con.execute(
                "INSERT INTO review_push_job VALUES(?,?,?,?,?,?)",
                (target, "v", actor, "c", 0, 0),
            )
        con.execute(
            "INSERT INTO review_push_job VALUES(?,?,?,?,?,?)",
            (uid, "valid", actor, "c", 0, 0),
        )
        con.execute(
            "INSERT INTO review_push_job VALUES(?,?,?,?,?,?)",
            (uid, "orphan", "orphan-actor", "c", 0, 0),
        )
        review_push.prune(con, now=time.time())
        remaining_subs = [
            row["link"]
            for row in con.execute("SELECT link FROM review_push_subscription ORDER BY link")
        ]
        remaining_jobs = [
            (row["link"], row["actor"])
            for row in con.execute("SELECT link,actor FROM review_push_job ORDER BY link,actor")
        ]
    assert remaining_subs == [uid]
    assert remaining_jobs == [(uid, actor)]

    second = client.post(
        f"/api/library/work/{work}/review-links",
        headers=staff_headers(site),
        json={"name": "Disable me", "allow_comment": True},
    ).json
    second_recipient, _, second_feedback, _ = open_link(site, second)
    subscribe(site, second_recipient, second_feedback)
    with transaction(site["database"]) as con:
        con.execute(
            "INSERT INTO review_push_job VALUES(?,?,?,?,?,?)",
            (second["id"], "v", "a", "c", 0, 0),
        )
    response = client.put(
        f"/api/library/work/{work}/review-links/{second['id']}",
        headers=staff_headers(site),
        json={"enabled": False},
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    assert rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (second["id"],)) == []
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (second["id"],)) == []

    third = client.post(
        f"/api/library/work/{work}/review-links",
        headers=staff_headers(site),
        json={"name": "Delete me", "allow_comment": True},
    ).json
    third_recipient, _, third_feedback, _ = open_link(site, third)
    subscribe(site, third_recipient, third_feedback)
    with transaction(site["database"]) as con:
        con.execute(
            "INSERT INTO review_push_job VALUES(?,?,?,?,?,?)",
            (third["id"], "v", "a", "c", 0, 0),
        )
    response = client.delete(
        f"/api/library/work/{work}/review-links/{third['id']}",
        headers=staff_headers(site),
    )
    assert response.status_code == 204
    assert rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (third["id"],)) == []
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (third["id"],)) == []


def test_password_rotation_forgets_push_subscription(site):
    work = upload_work(site)
    link, recipient, sender, feedback, _ = open_review(site, work)
    uid = link["id"]
    subscribe(site, recipient, feedback)
    post_comment(site, sender, feedback, "Queued before password rotation")
    assert len(rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,))) == 1
    assert len(rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,))) == 1
    client = site["app"].test_client()
    current = next(
        item for item in client.get(
            f"/api/library/work/{work}/review-links", headers=staff_headers(site)
        ).json if item["id"] == uid
    )
    updated = client.put(
        f"/api/library/work/{work}/review-links/{uid}",
        headers=staff_headers(site),
        json={
            "name": current["name"],
            "expires": current["expires"],
            "allow_download": bool(current["allow_download"]),
            "allow_versions": bool(current["allow_versions"]),
            "allow_comment": current["allow_comment"],
            "allow_status": current["allow_status"],
            "allow_resolved": current["allow_resolved"],
            "dark": current["dark"],
            "show_other_videos": current["show_other_videos"],
            "logo": current["logo"],
            "password": "rotated-review-passphrase",
        },
    )
    assert updated.status_code == 200, updated.get_data(as_text=True)
    assert updated.json["password"] is True
    assert rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (uid,)) == []
    assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (uid,)) == []


def test_folder_review_disable_forgets_parent_and_child_push(site):
    client = site["app"].test_client()
    folder = client.post(
        "/api/library/folders",
        headers=staff_headers(site),
        json={"name": "Push folder", "color": "#112233"},
    )
    assert folder.status_code == 201, folder.get_data(as_text=True)
    folder_id = folder.json["id"]
    work = upload_work(site, "Folder push work")
    placed = client.put(
        "/api/library/placement",
        headers=staff_headers(site),
        json={"works": [work], "folder": folder_id},
    )
    assert placed.status_code == 204, placed.get_data(as_text=True)
    parent = client.post(
        f"/api/library/folders/{folder_id}/review-links",
        headers=staff_headers(site),
        json={"name": "Folder push review", "allow_comment": True},
    )
    assert parent.status_code == 201, parent.get_data(as_text=True)
    parent_id = parent.json["id"]

    visitor = site["app"].test_client()
    assert visitor.get(f"/review/{parent_id}").status_code == 200
    item = visitor.get(f"/review/{parent_id}/item/{work}")
    assert item.status_code == 303, item.get_data(as_text=True)
    location = item.headers["Location"]
    child_id = location.rsplit("/", 1)[1]
    assert location == f"/review/{child_id}"
    page = visitor.get(location)
    assert page.status_code == 200
    child_feedback, _ = feedback_details(child_id, page.get_data(as_text=True))
    subscribe(site, visitor, child_feedback)
    actor = rows(
        site, "SELECT actor FROM review_push_subscription WHERE link=?", (child_id,)
    )[0]["actor"]
    with transaction(site["database"]) as con:
        con.execute(
            "INSERT INTO review_push_subscription VALUES(?,?,?,?,?)",
            (parent_id, actor, site["subscription"]["endpoint"], "p", "a"),
        )
        con.execute(
            "INSERT INTO review_push_job VALUES(?,?,?,?,?,?)",
            (parent_id, "v", actor, "c", 0, 0),
        )
    sender = site["app"].test_client()
    assert sender.get(f"/review/{parent_id}").status_code == 200
    post_comment(site, sender, child_feedback, "Child comment")
    assert len(rows(site, "SELECT * FROM review_push_job WHERE link=?", (child_id,))) == 1

    disabled = client.put(
        f"/api/library/folders/{folder_id}/review-links/{parent_id}",
        headers=staff_headers(site),
        json={"enabled": False},
    )
    assert disabled.status_code == 200, disabled.get_data(as_text=True)
    for target in (parent_id, child_id):
        assert rows(site, "SELECT * FROM review_push_subscription WHERE link=?", (target,)) == []
        assert rows(site, "SELECT * FROM review_push_job WHERE link=?", (target,)) == []
    assert visitor.get(location).status_code == 404


def test_endpoint_origin_policy(monkeypatch):
    monkeypatch.setenv(
        "CUEPORCH_PUSH_SERVICE_ORIGINS",
        "https://push.example/ https://push.example:443 http://127.0.0.1:9000/ "
        "https://bad.example/path http://localhost:9000",
    )
    assert review_push.endpoint_origin("https://push.example/send/1") == "https://push.example"
    assert review_push.endpoint_origin("https://push.example:443/send/1") == "https://push.example"
    assert review_push.endpoint_origin("HTTPS://PUSH.EXAMPLE:443/send/1") == "https://push.example"
    assert review_push.endpoint_origin("http://127.0.0.1:9000/send/1") == "http://127.0.0.1:9000"
    assert review_push.endpoint_origin("http://localhost:9000/send/1") == "http://localhost:9000"
    for host in (
        "fcm.googleapis.com",
        "updates.push.services.mozilla.com",
        "web.push.apple.com",
        "abc.notify.windows.com",
    ):
        assert review_push.endpoint_origin(f"https://{host}/send/abc") == f"https://{host}"
        assert review_push.endpoint_origin(f"https://{host}:443/send/abc") == f"https://{host}"
    for bad in (
        "https://push.example:8443/send/1",
        "https://sub.push.example/send/1",
        "https://other.example/send/1",
        "https://bad.example/send/1",
        "https://fcm.googleapis.com:8443/send/1",
        "http://127.0.0.1:9001/send/1",
        "http://192.0.2.10:9000/send/1",
        "http://[::1]:9000/send/1",
        "http://127.0.0.1.evil.example:9000/send/1",
        "https://fcm.googleapis.com./send/1",
        "https://evil.com\\.push.apple.com/x",
        "https://evil.com\\.notify.windows.com/x",
        "https://evil.com%5c.push.apple.com/x",
        "https://evil.com%2f.push.apple.com/x",
        "https://bad_host.push.apple.com/send/1",
        "https://-bad.push.apple.com/send/1",
        "https://bad-.push.apple.com/send/1",
        "https://bad..push.apple.com/send/1",
        "https://p\u00fcsh.push.apple.com/send/1",
        "https://fcm.googleapis.com/send/caf\u00e9",
        "ftp://fcm.googleapis.com/send/1",
        "https://user:pass@fcm.googleapis.com/send/1",
        "https://fcm.googleapis.com/send/1#frag",
        "https://fcm.googleapis.com:99999/send/1",
        "https:///send/1",
        "https://a",
        "https://fcm.googleapis.com/send/1\n",
        "https://fcm.googleapis.com/send/" + "a" * 2048,
        None,
        123,
        "",
    ):
        with pytest.raises(ValueError):
            review_push.endpoint_origin(bad)


def test_configured_origin_rejects_backslash_and_invalid_hosts(monkeypatch):
    assert review_push.configured_origin("https://push.example/") == "https://push.example"
    assert review_push.configured_origin("http://localhost:9000") == "http://localhost:9000"
    assert (
        review_push.configured_origin("https://[2001:db8::1]:8443")
        == "https://[2001:db8::1]:8443"
    )
    for bad in (
        "https://evil.com\\.push.apple.com",
        "https://evil.com\\.notify.windows.com",
        "https://evil.com%5c.push.apple.com",
        "https://push_bad.example",
        "https://-push.example",
        "https://push-.example",
        "https://push..example",
        "https://push.example./",
        "https://p\u00fcsh.example",
        "https://push.example/send",
        "https://push.example?query=1",
        "https://push.example#fragment",
        "https://user:pass@push.example",
    ):
        assert review_push.configured_origin(bad) is None
    monkeypatch.setenv(
        "CUEPORCH_PUSH_SERVICE_ORIGINS", "https://evil.com\\.push.apple.com"
    )
    with pytest.raises(ValueError):
        review_push.endpoint_origin("https://evil.com\\.push.apple.com/send/1")
