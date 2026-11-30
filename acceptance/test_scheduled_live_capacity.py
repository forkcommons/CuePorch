"""Verify station input admission against real event APIs and a headless Studio."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import json
import secrets
import sqlite3
from threading import Barrier, Event
from time import monotonic, sleep
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import requests
from browser import chromium
from flask import Flask
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from event_capture import SCHEMA, Studio
import event_program
from institution import create_app
from test_drive_import import QuietHandler, service_worker


def start_window(zone, start, *, repeat="none", count=None):
    return {
        "timezone": zone, "repeat": repeat, "count": count,
        "start": start.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%dT%H:%M"),
        "end": (start + timedelta(minutes=20)).astimezone(ZoneInfo(zone)).strftime("%Y-%m-%dT%H:%M"),
    }


def test_overlapping_occurrences_race_for_one_live_input(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_MAX_LIVE_INPUTS", "1")
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    monkeypatch.setattr("event_capture.IDLE_SECONDS", 60)
    (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    db = tmp_path / "station.sqlite"
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    peer = Mock(origin="https://peer.example")
    peer.call.return_value.json.return_value = {"privacy": {"id": 3}}
    staged = []
    preparing, unblock = Event(), Event()

    def stage(host, marker, event):
        staged.append(marker)
        if len(staged) == 1:
            preparing.set()
            assert unblock.wait(10)
        return "hosted-" + str(len(staged))

    monkeypatch.setattr("event_peer.connected_host", lambda expected=None: nullcontext(peer))
    monkeypatch.setattr("event_peer.stage_remote", stage)
    monkeypatch.setattr("event_peer.release_remote", lambda *args: None)
    monkeypatch.setattr("event_peer.observe", lambda *args: {"state": "waiting_for_encoder"})
    monkeypatch.setattr("event_peer.encoder", lambda *args: {
        "server": "rtmp://127.0.0.1:1/live", "key": "fixture-encoder",
    })

    with ExitStack() as cleanup:
        def serve():
            app = create_app(tmp_path, db, operator, "station")
            for name, hook in app.extensions.items():
                if name.startswith("stop_") and callable(hook):
                    cleanup.callback(hook)
            server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
            cleanup.enter_context(service_worker(server))
            return f"http://127.0.0.1:{server.server_port}"

        first, second = serve(), serve()
        start = (datetime.now(timezone.utc) - timedelta(minutes=2)).replace(second=0, microsecond=0)

        def create(slug, schedule):
            payload = dict(slug=slug, title=slug, visibility="private", type="live",
                           latency="standard", save_replay=False, schedule=schedule)
            reply = requests.post(first + "/api/live-events", headers=auth, json=payload, timeout=8)
            assert reply.status_code == 201, reply.text
            return payload, reply.json()

        _, recurring = create("weekly-denver", start_window("America/Denver", start, repeat="weeks", count=2))
        _, overlap = create("london-live", start_window("Europe/London", start))
        changed, move = create("moved-date", start_window("America/New_York", start))
        recurring_id, overlap_id = recurring["id"], overlap["id"]
        opens, following = [item["id"] for item in recurring["occurrences"]]
        assert overlap["occurrences"][0]["id"] == opens

        def calendar():
            reply = requests.get(first + "/api/live-events", headers=auth, timeout=8)
            assert reply.ok
            return reply.json()

        assert set(calendar()["overlaps"]) == {recurring_id, overlap_id, move["id"]}
        edit = requests.put(first + "/api/live-events/" + move["id"], headers=auth, timeout=8,
                            json=changed | {"revision": move["revision"],
                                            "schedule": start_window("America/New_York", start + timedelta(days=1))})
        assert edit.status_code == 200, edit.text
        assert move["id"] not in calendar()["overlaps"]

        def endpoint(uid, opening=opens):
            return f"/api/live-events/{uid}/{opening}"

        assert requests.post(first + endpoint(move["id"]) + "/browser", headers=auth, timeout=8).status_code == 404
        cancelled = requests.delete(first + endpoint(recurring_id, following) + "/delivery", headers=auth, timeout=8)
        assert cancelled.status_code == 204 and not staged
        exception = requests.post(first + endpoint(recurring_id, following) + "/browser", headers=auth, timeout=8)
        assert exception.status_code == 409 and "withdrawn" in exception.text and not staged
        refreshed = requests.get(first + "/api/live-events/" + recurring_id, headers=auth, timeout=8).json()
        assert [item["delivery"] for item in refreshed["occurrences"]] == ["scheduled", "withdrawn"]

        barrier = Barrier(2)

        def race(base, uid):
            barrier.wait(5)
            return requests.post(base + endpoint(uid) + "/browser", headers=auth, timeout=12)

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = {pool.submit(race, base, uid): (base, uid)
                        for base, uid in ((first, recurring_id), (second, overlap_id))}
            try:
                assert preparing.wait(5)
                finished, pending = wait(attempts, return_when=FIRST_COMPLETED, timeout=6)
                assert len(finished) == len(pending) == 1
                lost, won = next(iter(finished)), next(iter(pending))
                assert lost.result().status_code == 409 and "Stop a live input" in lost.result().text
                assert len(staged) == 1
            finally:
                unblock.set()
            assert won.result().status_code == 201, won.result().text

        winner_url, winner_id = attempts[won]
        loser_url, loser_id = attempts[lost]
        flags = ["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"]
        with sync_playwright() as pw, chromium(pw, flags) as browser:
            context = browser.new_context(permissions=["camera", "microphone"])
            context.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
            page = context.new_page()
            page.goto(f"{loser_url}/operator/live-events/{loser_id}/{opens}/studio")
            page.get_by_role("button", name="Connect camera and microphone").click(timeout=5000)
            page.get_by_role("button", name="Go live", exact=True).click(timeout=5000)
            expect(page.locator("#recordStatus")).to_contain_text("The station has reached its live input limit of 1")
            context.close()
        assert len(staged) == 1
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("SELECT event,delivery FROM live_occurrence WHERE opens=?", (opens,)).fetchall() == [
                (winner_id, "ready"),
            ]
        peer.set_public.assert_not_called()
        token = won.result().json()["token"]
        stopped = requests.delete(winner_url + endpoint(winner_id) + "/browser/" + token, headers=auth, timeout=8)
        assert stopped.status_code == 204

        def retry(base, uid):
            until = monotonic() + 8
            while monotonic() < until:
                result = requests.post(base + endpoint(uid) + "/browser", headers=auth, timeout=8)
                if result.status_code != 409:
                    return result
                sleep(.1)
            return result

        assert retry(loser_url, loser_id).status_code == 201
        assert len(staged) == 2
        drained = requests.delete(loser_url + endpoint(loser_id) + "/delivery", headers=auth, timeout=8)
        assert drained.status_code == 204
        assert retry(winner_url, winner_id).status_code == 201
        assert len(staged) == 2
        assert loser_id not in calendar()["overlaps"]


def test_automatic_program_waits_then_uses_released_input(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_MAX_LIVE_INPUTS", "1")
    db = tmp_path / "station.sqlite"
    with closing(sqlite3.connect(db)) as con:
        con.executescript(SCHEMA + event_program.SCHEMA + "CREATE TABLE live_event(id TEXT, settings TEXT);")

    @contextmanager
    def tx():
        with closing(sqlite3.connect(db)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("BEGIN IMMEDIATE")
            yield con

    studio = Studio(db, tx)
    programs = event_program.Programs(Flask("scheduled-live-capacity"), tx, tmp_path, db, lambda: [], studio)
    monkeypatch.setattr(programs, "load", lambda *args: [])
    opens, revision = 1000, secrets.token_hex(16)
    monkeypatch.setattr("event_program.time.time", lambda: opens + 1)
    with tx() as con:
        con.execute("INSERT INTO live_event VALUES('scheduled','{\"visibility\":\"private\"}')")
        con.execute("INSERT INTO live_program VALUES('scheduled',?,?,'[]','scheduled',NULL)", (opens, revision))
    programs.path({"revision": revision}).touch()
    room = Mock(done=Event(), stop=Event())
    prepare_host = Mock()
    claim = []

    def start_program(uid, opening, slot, encoder, path):
        claim.append(slot.lease)
        slot.retained = True
        return room

    monkeypatch.setattr(studio, "program", start_program)
    running = {}
    programs.run_due(lambda uid: nullcontext(), lambda *args: False, prepare_host, running)
    prepare_host.assert_not_called()
    with studio.reserve("other", opens):
        programs.run_due(lambda uid: nullcontext(), lambda *args: True, prepare_host, running)
        prepare_host.assert_not_called()
        with tx() as con:
            waiting = event_program.program(con, "scheduled", opens)
            assert waiting["state"] == "scheduled" and "Stop a live input" in waiting["error"]
    try:
        programs.run_due(lambda uid: nullcontext(), lambda *args: True, prepare_host, running)
        prepare_host.assert_called_once_with("scheduled", opens, browser=True, automatic=True)
        with tx() as con:
            assert event_program.program(con, "scheduled", opens)["state"] == "broadcasting"
    finally:
        for lease in claim:
            lease.release()
