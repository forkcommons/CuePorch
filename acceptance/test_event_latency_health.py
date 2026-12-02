"""Verify scoped API production settings and which delivery path health reports."""

from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
import secrets
import sqlite3
from contextlib import closing
import event_analytics
from types import SimpleNamespace
import uuid

import requests

from institution import create_app


def test_event_health_tracks_local_playback_and_host_separately(monkeypatch, tmp_path):
    (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "http://localhost")
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        monkeypatch.setattr(f"institution.{worker}.start", lambda *args, **kwargs: None)
    operator = secrets.token_urlsafe(32)
    app = create_app(tmp_path, tmp_path / "station.sqlite", operator, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        _check_modes(client, monkeypatch, operator, tmp_path / "station.sqlite")


def _check_modes(client, monkeypatch, operator, database):
    origin = "http://localhost"
    api = "/api/v1/live-events"

    def call(method, path, token, status=200, **data):
        response = client.open(path, method=method, base_url=origin,
                               headers={"Authorization": "Bearer " + token}, **data)
        assert response.status_code == status, response.get_data(as_text=True)
        return response.json

    def issue(scope):
        return call("POST", "/api/operator/live-api/credentials", operator, 201,
                    json={"name": scope, "scopes": [scope], "expires_in_days": 1})["token"]

    schedule, produce, read = (issue(scope) for scope in ("schedule", "produce", "read"))
    remote_events = {}
    peer_online = True

    def peer_call(method, path, **kwargs):
        if not peer_online:
            raise requests.ConnectionError("Loopback fixture host unavailable.")
        if path == "/api/v1/users/me/videos":
            payload = {"data": [], "total": 0}
        elif method == "POST" and path == "/api/v1/videos/live":
            uid = str(uuid.uuid4())
            remote_events[uid] = kwargs["json"]
            payload = {"video": {"uuid": uid}}
        elif path.startswith("/api/v1/videos/live/"):
            uid = path.rsplit("/", 1)[1]
            payload = remote_events[uid] | {"rtmpUrl": "rtmp://127.0.0.1:1/live", "streamKey": "fixture-input"}
        else:
            assert path.startswith("/api/v1/videos/")
            payload = {"isLive": True, "privacy": {"id": 3}, "state": {"id": 4}}
        return SimpleNamespace(json=lambda: payload)

    peer = SimpleNamespace(origin="http://127.0.0.1:1", user={"videoChannels": [{"id": 1}]}, call=peer_call)
    monkeypatch.setattr("event_peer.connected_host", lambda expected=None: nullcontext(peer))
    direct = SimpleNamespace(identity="fixture-live-source", window=120)
    monkeypatch.setattr("event_capture.Studio.playback", lambda *args: direct)
    monkeypatch.setattr("event_capture.Studio.dash_contribution",
                        lambda *args: SimpleNamespace(playback=SimpleNamespace(audience_finished=lambda: False)))
    monkeypatch.setattr("event_captions.active_track", lambda *args: None)
    now = datetime.now(timezone.utc)
    event = dict(title="Latency rehearsal", latency="standard", type="live", visibility="public", save_replay=False,
                 schedule=dict(timezone="UTC", repeat="none",
                               start=(now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M"),
                               end=(now + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M")))
    for mode, mode_id in (("standard", 1), ("low", 3), ("fail-safe", 2)):
        entry = call("POST", api, schedule, 201, json=event | {"slug": mode + "-latency"})
        target = api + "/" + entry["id"]
        entry = call("PUT", target, schedule, json=event | {"slug": mode + "-latency",
                    "latency": mode, "revision": entry["revision"]})
        assert call("GET", target, read)["event"]["latency"] == mode
        occurrence = target + "/" + str(entry["occurrences"][0]["id"])
        assert call("POST", occurrence + "/encoder", produce)["key"] == "fixture-input"
        assert list(remote_events.values())[-1]["latencyMode"] == mode_id
        assert call("GET", occurrence + "/health", read)["delivery_settings"]["latency"] == mode
        assert call("GET", occurrence + "/health?source=relay", read)["program_delay_ms"] is None
        if mode == "low":
            opens = entry["occurrences"][0]["id"]
            with closing(sqlite3.connect(database)) as db, db:
                db.row_factory = sqlite3.Row
                sample = dict(played=True, playing=True, watched=1000, sequence=2, program_delay_ms=4400)
                event_analytics.record(db, entry["id"], opens, "live", "health-observer", sample)
                event_analytics.record(db, entry["id"], opens, "live", "health-observer",
                                       sample | dict(sequence=1, program_delay_ms=18))
                db.execute("""INSERT INTO live_speaker(id,event,opens,name,expires,last_seen,on_air)
                              VALUES('synthetic',?,?,'Private speaker',?,?,1)""",
                           (entry["id"], opens, now.timestamp()+180, int(now.timestamp())))
            health = call("GET", occurrence + "/health?source=relay", read)
            assert health["program_delay_ms"] == 4400
            assert health["speakers"] == dict(connected=1, on_air=1)
            assert "Private speaker" not in str(health)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("UPDATE live_program_delay SET observed=0")
                db.execute("UPDATE live_speaker SET last_seen=0")
            health = call("GET", occurrence + "/health?source=relay", read)
            assert health["program_delay_ms"] is None and health["speakers"]["connected"] == 0
        if mode == "standard":
            assert call("GET", occurrence + "/health", read)["state"] == "waiting_for_encoder"
            peer_online = False
            call("GET", occurrence + "/health", read, 502)
        else:
            streaming = call("GET", occurrence + "/health", read)
            assert (streaming["state"], streaming["hosted_state"], streaming["transport"]) == (
                "live", "waiting_for_encoder", "local")
            peer_online = False
            streaming = call("GET", occurrence + "/health", read)
            assert (streaming["state"], streaming["hosted_state"], streaming["delivery_settings"]) == (
                "live", "unavailable", {"latency": mode, "dvr_seconds": 120})
        peer_online = True
